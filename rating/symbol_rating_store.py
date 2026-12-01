"""SQLAlchemy-backed durable log of every symbol's per-cycle rating
(``rating.symbol_rating.classify_tier``'s GOOD/BAD verdict on that cycle's
``final_score``, plus whether the symbol was held at the time).

Why this exists: the platform already computes a per-symbol 0-100
``final_score`` and a 4-tier Action Signal every cycle
(``strategy_engine.py::evaluate_security()``), but that number is transient
-- overwritten every cycle in ``dashboard_df`` / ``state_snapshot.json``,
with no history a later cycle (or an operator) can query. This module gives
every rating event a durable, timestamped home so:

  1. A downstream pipeline-wiring task can ask "how many consecutive BAD
     cycles has this symbol had" (``get_consecutive_bad_cycles``) and, when
     ``settings.SYMBOL_RATING_AUTO_DROP_ENABLED`` is on, subtract a
     long-BAD, non-held symbol from the resolved tracked universe
     (``get_excluded_symbols``) -- exactly the ``sizing/cap_audit_store.py``
     precedent for ``SIZING_CAP_ESCALATION_ENABLED``, applied to rating
     history instead of sizing-cap history.
  2. An operator (or a later API/webapp surface) can inspect a symbol's
     rating history (``get_recent``) and manually clear a bad streak
     (``reinclude``) without losing the audit trail of why it was excluded.

This module itself performs no classification and holds no opinion on
``settings.SYMBOL_RATING_ENABLED`` (the write-gating flag, mirroring
``SIZING_CAP_AUDIT_ENABLED``'s role for ``sizing/cap_audit_store.py``) or
``settings.SYMBOL_RATING_AUTO_DROP_ENABLED``/``SYMBOL_RATING_DROP_THRESHOLD_CYCLES``
(the auto-drop behavior flags) -- it just persists and reads back whatever
it's asked to. Checking those flags before writing, and acting on
``get_excluded_symbols``'s result, is a downstream caller's job
(``pipeline/production_steps.py``, ``data/portfolio_sync.py`` -- both
explicitly out of scope for this module).

The backend is resolved through ``db_config.py`` (SQLite by default,
Postgres when ``DATABASE_URL`` is set), matching
``sizing/cap_audit_store.py`` / ``transactions_store.py`` /
``desktop/run_history_store.py``'s convention exactly (own ``Base``, own
table, ``session_scope`` for writes, a ``readonly=True`` database-level
engine for read-only consumers that skips ``Base.metadata.create_all``).

Write methods (``record_ratings``, ``reinclude``) intentionally still raise
on failure (CONSTRAINT #4 -- never silently no-op a write); the caller is
expected to wrap them in its own best-effort try/except, exactly like
``CapAuditStore.record_cap_events``'s documented contract, so a DB hiccup
can never affect the run's own scoring/sizing decisions -- only the durable
rating history lags. Read methods (``get_consecutive_bad_cycles``,
``get_excluded_symbols``, ``get_recent``) degrade to ``0``/``set()``/``[]``
and never raise (CONSTRAINT #6; the one exception is an explicit
``get_excluded_symbols(raise_on_error=True)``) -- ``get_excluded_symbols`` in particular
sits on the universe-resolution hot path a downstream task will build, and a
DB outage there must fail OPEN (return an empty exclusion set, i.e. exclude
nobody) rather than fail closed and silently shrink the tracked universe.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, func, inspect, literal, or_, text
from sqlalchemy.orm import declarative_base, deferred, sessionmaker, undefer

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

_VALID_TIERS = ("GOOD", "BAD")
# cycle_id that reinclude() writes; not a rating cycle.
_MANUAL_REINCLUDE_CYCLE_ID = "manual_reinclude"

# Safety bound for the per-symbol history scan in get_consecutive_bad_cycles
# / get_excluded_symbols -- this should never realistically be hit (a
# consecutive-BAD streak this long would already have triggered auto-drop
# many cycles earlier whenever that feature is enabled), but it avoids an
# unbounded table scan against a pathological/never-pruned history.
_MAX_STREAK_SCAN_ROWS = 500


class SymbolRatingEvent(Base):
    __tablename__ = "symbol_rating_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, nullable=False)
    # Identifies the run cycle this event belongs to, mirroring
    # SizingCapEvent.cycle_id -- nullable so a caller that doesn't track
    # cycle identity can still log an individual rating.
    cycle_id = Column(String(64), nullable=True)
    symbol = Column(String(20), nullable=False, index=True)
    score = Column(Float, nullable=False)
    # Descriptive only -- the STRONG BUY/BUY/HOLD/RISK REDUCE label from
    # strategy_engine.py, carried along for context. NOT used for
    # classification; `tier` (below) is the authoritative GOOD/BAD verdict,
    # produced by rating.symbol_rating.classify_tier from `score` alone.
    action_signal = Column(String(20), nullable=True)
    tier = Column(String(10), nullable=False)  # "GOOD" | "BAD"
    is_held = Column(Boolean, nullable=False, default=False)
    # Whether ``is_held`` was MEASURED (2026-11, backlog B5). ``False`` = the
    # Robinhood snapshot was unknown that cycle, so ``is_held`` (NOT NULL, so
    # stored False) is not a fact and readers must treat the holding as
    # unknown. ``True`` = measured. ``NULL`` = a row written before this
    # column existed (read as measured, the old meaning). Added to existing
    # tables by ``_ensure_held_known_column`` (additive ``ADD COLUMN``).
    # ``deferred`` so a full-row SELECT on a not-yet-migrated table (a
    # readonly store opened before any write-mode store) never names it.
    held_known = deferred(Column(Boolean, nullable=True))


class SymbolRatingStore:
    """Durable per-symbol rating history.

    ``readonly=True`` builds a DATABASE-LEVEL read-only engine (see
    ``db_config.create_readonly_db_engine``) and skips
    ``Base.metadata.create_all`` -- a readonly instance assumes the table
    already exists (true once any write-mode store has run at least once).
    """

    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False) -> None:
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        if readonly:
            from db_config import create_readonly_db_engine

            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
            _ensure_held_known_column(self.engine)
        self.Session = sessionmaker(bind=self.engine)
        # Whether the table has ``held_known`` (always, once any write-mode
        # store has run since the upgrade). Readers only name the column when
        # it exists; without it every row reads as measured (old behaviour).
        self._has_held_known = _table_has_held_known(self.engine)

    def record_ratings(self, events: List[Dict[str, Any]], *, cycle_id: Optional[str] = None) -> None:
        """Persist a whole cycle's rating events in ONE transaction.

        Each item in ``events`` is a dict with keys: ``symbol`` (required),
        ``score`` (required float), ``action_signal`` (optional str),
        ``tier`` (required, must be exactly ``"GOOD"`` or ``"BAD"`` --
        raises ``ValueError`` rather than silently coercing an unexpected
        value, since a mis-typed tier would corrupt the consecutive-BAD
        streak this table exists to answer correctly), ``is_held`` (required:
        ``True``/``False``, or ``None`` when the holding is UNKNOWN -- stored as
        ``is_held=False, held_known=False``, never as a measured "not held"),
        ``timestamp`` (defaults to ``datetime.now(timezone.utc)``,
        stripped to naive-UTC before storage -- same convention as
        ``CapAuditStore.record_cap_events``).

        ``cycle_id`` is applied to every event that doesn't supply its own
        (matching ``record_cap_events``'s per-event-override behavior).

        Raises ``RuntimeError`` if this store is ``readonly=True``. No-ops
        on an empty ``events`` list. Write methods intentionally still raise
        on failure (CONSTRAINT #4) -- the caller wraps this in its own
        best-effort try/except so a DB hiccup can never affect the run's own
        scoring decisions, only the durable rating history.
        """
        if self._readonly:
            raise RuntimeError("SymbolRatingStore is read-only; cannot record ratings.")
        if not events:
            return

        with session_scope(self.Session) as session:
            for ev in events:
                symbol = ev["symbol"]
                score = float(ev["score"])
                tier = ev["tier"]
                if tier not in _VALID_TIERS:
                    raise ValueError(f"tier must be one of {_VALID_TIERS!r}, got {tier!r}")
                is_held = ev["is_held"]
                held_known = is_held is not None
                ts = ev.get("timestamp") or datetime.now(timezone.utc)
                if hasattr(ts, "tzinfo") and ts.tzinfo is not None:
                    ts = ts.astimezone(timezone.utc).replace(tzinfo=None)
                row = SymbolRatingEvent(
                    timestamp=ts,
                    cycle_id=ev.get("cycle_id", cycle_id),
                    symbol=str(symbol).upper(),
                    score=score,
                    action_signal=ev.get("action_signal"),
                    tier=tier,
                    is_held=bool(is_held),
                )
                if self._has_held_known:
                    row.held_known = held_known
                elif not held_known:
                    logger.warning(
                        "SymbolRatingStore: held_known column missing; %s recorded "
                        "with is_held=False although its holding is unknown.", symbol,
                    )
                session.add(row)

    def has_cycle_since(self, utc_start: datetime) -> bool:
        """True when any rating cycle row has ``timestamp >= utc_start``.

        ``manual_reinclude`` rows (``reinclude()``) are not rating cycles and
        never count. ``utc_start`` may be aware (converted) or naive UTC,
        matching how ``record_ratings`` stores timestamps. Used by the
        daemon's once-per-trading-day write gate
        (``pipeline.production_steps._daemon_should_record_ratings``).

        Unlike the streak readers this RAISES on a DB error: the caller
        treats an error as "don't write", so a read failure can never lead
        to a duplicate cycle being recorded.
        """
        if utc_start.tzinfo is not None:
            utc_start = utc_start.astimezone(timezone.utc).replace(tzinfo=None)
        session = self.Session()
        try:
            row = (
                session.query(SymbolRatingEvent.id)
                .filter(SymbolRatingEvent.timestamp >= utc_start)
                .filter(or_(
                    SymbolRatingEvent.cycle_id.is_(None),
                    SymbolRatingEvent.cycle_id != _MANUAL_REINCLUDE_CYCLE_ID,
                ))
                .first()
            )
            return row is not None
        finally:
            session.close()

    def get_consecutive_bad_cycles(self, symbol: str) -> int:
        """How many of the symbol's MOST RECENT rating events are BAD,
        counted back-to-back from the newest until the first GOOD row (or
        exhaustion of history).

        Ordered by ``id`` DESC, not ``timestamp`` DESC -- ``id`` is
        autoincrement and therefore an unambiguous write order, whereas
        timestamps are caller-supplied and could theoretically collide or
        skew (e.g. two events recorded with the same wall-clock second, or a
        backfill script writing historical timestamps out of insertion
        order). ``id`` order is authoritative for "most recent" throughout
        this module.

        Returns 0 when the most recent row is GOOD, or when the symbol has
        no rating history at all. Scan is capped at the most recent
        ``_MAX_STREAK_SCAN_ROWS`` rows for the symbol (see that constant's
        comment). Degrades to 0 -- never raises -- on any DB read failure
        (CONSTRAINT #6), logged via ``logger.warning``.
        """
        try:
            session = self.Session()
            try:
                rows = (
                    session.query(SymbolRatingEvent)
                    .filter(SymbolRatingEvent.symbol == str(symbol).upper())
                    .order_by(SymbolRatingEvent.id.desc())
                    .limit(_MAX_STREAK_SCAN_ROWS)
                    .all()
                )
                consecutive = 0
                for row in rows:
                    if row.tier != "BAD":
                        break
                    consecutive += 1
                return consecutive
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 - dead-letter: DB errors degrade to 0
            logger.warning("SymbolRatingStore.get_consecutive_bad_cycles(%s): %s", symbol, exc)
            return 0

    def get_excluded_symbols(
        self, *, threshold_cycles: int, known_symbols: Optional[Iterable[str]] = None,
        raise_on_error: bool = False,
    ) -> "set[str]":
        """The set of symbols currently eligible for auto-drop: a
        consecutive-BAD streak of at least ``threshold_cycles`` AND a most
        recent rating event with a MEASURED ``is_held=False``. A most recent
        row whose holding is unknown (``held_known=False``: the Robinhood
        snapshot failed that cycle) is never excluded -- "don't know" means
        keep tracking, the same fail-open rule as a DB error below.

        Pass ``known_symbols`` (the caller's already-resolved universe) to
        avoid a full distinct-symbol table scan; when omitted, every
        distinct symbol ever rated is considered.

        This is read on the universe-resolution hot path a downstream task
        will build, so it degrades to ``set()`` -- never raises -- on ANY
        failure (CONSTRAINT #6): a DB hiccup here must fail OPEN (exclude
        nobody) rather than fail closed and silently shrink the tracked
        universe. Note this is the mirror image of ``sizing.kelly``-style
        risk controls, where failing open would be the *unsafe* direction --
        here, "don't know" must default to "keep tracking it", exactly the
        same CONSTRAINT #4/#6 reasoning ``rating.symbol_rating.classify_tier``
        applies to a NaN score.

        ``raise_on_error=True`` re-raises instead (a missing database or table
        included), for a caller whose action on "nobody is excluded" cannot be
        undone: the discovery auto-watch, which trims ``watchlist.txt``.

        Issues exactly ONE query (a ``ROW_NUMBER() OVER (PARTITION BY
        symbol ORDER BY id DESC)`` window function, filtered server-side to
        ``rn <= _MAX_STREAK_SCAN_ROWS``) instead of one query per symbol --
        this both avoids the N+1 round-trip pattern of the naive per-symbol
        loop AND keeps the per-symbol row cap enforced in SQL, so the
        number of rows transferred from the DB stays bounded by
        ``_MAX_STREAK_SCAN_ROWS * len(symbols)`` regardless of how much
        history has accumulated for any one symbol.
        """
        try:
            has_held_known = self._has_held_known
            if raise_on_error and not has_held_known:
                # The __init__ probe reads any failure as "no column", which
                # would drop the holding-unknown guard: look again, raising.
                has_held_known = any(
                    c["name"] == "held_known"
                    for c in inspect(self.engine).get_columns(SymbolRatingEvent.__tablename__)
                )
            session = self.Session()
            try:
                if known_symbols is not None:
                    symbols_filter = {str(s).upper() for s in known_symbols}
                    if not symbols_filter:
                        return set()
                else:
                    symbols_filter = None

                rank = (
                    func.row_number()
                    .over(
                        partition_by=SymbolRatingEvent.symbol,
                        order_by=SymbolRatingEvent.id.desc(),
                    )
                    .label("rn")
                )
                held_known_col = (
                    SymbolRatingEvent.held_known if has_held_known
                    else literal(None)
                ).label("held_known")
                ranked_query = session.query(
                    SymbolRatingEvent.symbol,
                    SymbolRatingEvent.tier,
                    SymbolRatingEvent.is_held,
                    held_known_col,
                    rank,
                )
                if symbols_filter is not None:
                    ranked_query = ranked_query.filter(
                        SymbolRatingEvent.symbol.in_(symbols_filter)
                    )
                ranked = ranked_query.subquery()

                capped_rows = (
                    session.query(
                        ranked.c.symbol, ranked.c.tier, ranked.c.is_held, ranked.c.held_known,
                    )
                    .filter(ranked.c.rn <= _MAX_STREAK_SCAN_ROWS)
                    .order_by(ranked.c.symbol, ranked.c.rn)
                    .all()
                )

                grouped_rows: dict = defaultdict(list)
                for symbol, tier, is_held, held_known in capped_rows:
                    grouped_rows[symbol].append((tier, is_held, held_known))

                excluded: "set[str]" = set()
                unknown_holding = 0
                for symbol, rows in grouped_rows.items():
                    if not rows:
                        continue
                    if rows[0][1]:
                        continue  # currently held -- never excluded, see rating.symbol_rating.should_exclude
                    if rows[0][2] is not None and not rows[0][2]:
                        unknown_holding += 1
                        continue  # holding unknown (held_known=False) -- fail open, keep tracking
                    consecutive = 0
                    for tier, _is_held, _held_known in rows:
                        if tier != "BAD":
                            break
                        consecutive += 1
                    if consecutive >= threshold_cycles:
                        excluded.add(symbol)
                if unknown_holding:
                    # One line per call: a long Robinhood outage silently
                    # disabling auto-drop must be visible in the logs.
                    logger.warning(
                        "auto-drop: %d symbol(s) skipped, holding unknown", unknown_holding,
                    )
                return excluded
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 - dead-letter: DB errors degrade to set() (fail open)
            if raise_on_error:
                raise
            logger.warning("SymbolRatingStore.get_excluded_symbols: %s", exc)
            return set()

    def get_consecutive_bad_cycles_bulk(
        self, symbols: Iterable[str],
    ) -> "dict[str, int]":
        """Bulk sibling of ``get_consecutive_bad_cycles`` -- the same
        consecutive-BAD-streak count, per symbol, for an entire universe in
        ONE query instead of one query per symbol.

        Added for the diagnostic ``Symbol_Rating_Consecutive_Bad_Cycles``
        dashboard/report column (``pipeline/production_steps.py``), which
        previously called ``get_consecutive_bad_cycles`` once per ticker via
        ``dashboard_df['Symbol'].map(...)`` -- an N+1 query pattern (one
        SELECT + one session open/close per ticker, every pipeline cycle)
        that ``get_excluded_symbols`` already avoided for the auto-drop
        decision via the same windowed-query technique used here. See
        docs/module_efficiency_redundancy_audit.md's F5.

        Unlike ``get_excluded_symbols``, this does NOT filter by
        ``is_held`` or by a threshold -- it returns the raw count for every
        requested symbol that has any rating history, so the caller can
        still distinguish "0 bad cycles" from "no history at all" if it
        ever needs to (today's caller treats both as 0, matching
        ``get_consecutive_bad_cycles``'s own per-symbol default).

        A symbol with no rating history is simply absent from the returned
        dict -- the caller is expected to default a missing key to 0, the
        same floor ``get_consecutive_bad_cycles`` returns for "no history".
        Degrades to ``{}`` -- never raises -- on any DB read failure
        (CONSTRAINT #6), matching every other method on this class.
        """
        symbols_filter = {str(s).upper() for s in symbols}
        if not symbols_filter:
            return {}
        try:
            session = self.Session()
            try:
                rank = (
                    func.row_number()
                    .over(
                        partition_by=SymbolRatingEvent.symbol,
                        order_by=SymbolRatingEvent.id.desc(),
                    )
                    .label("rn")
                )
                ranked_query = session.query(
                    SymbolRatingEvent.symbol,
                    SymbolRatingEvent.tier,
                    rank,
                ).filter(SymbolRatingEvent.symbol.in_(symbols_filter))
                ranked = ranked_query.subquery()

                capped_rows = (
                    session.query(ranked.c.symbol, ranked.c.tier)
                    .filter(ranked.c.rn <= _MAX_STREAK_SCAN_ROWS)
                    .order_by(ranked.c.symbol, ranked.c.rn)
                    .all()
                )

                grouped_rows: dict = defaultdict(list)
                for symbol, tier in capped_rows:
                    grouped_rows[symbol].append(tier)

                counts: "dict[str, int]" = {}
                for symbol, tiers in grouped_rows.items():
                    consecutive = 0
                    for tier in tiers:
                        if tier != "BAD":
                            break
                        consecutive += 1
                    counts[symbol] = consecutive
                return counts
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 - dead-letter: DB errors degrade to {} (fail open)
            logger.warning("SymbolRatingStore.get_consecutive_bad_cycles_bulk: %s", exc)
            return {}

    def reinclude(self, symbol: str) -> None:
        """Manual-override escape hatch: immediately break a symbol's
        consecutive-BAD streak without deleting its rating history.

        Inserts one synthetic ``SymbolRatingEvent`` row with
        ``tier="GOOD"``, ``score=50.0`` (neutral -- not a fabricated real
        score, CONSTRAINT #4 note: this value is explicitly synthetic and
        identifiable as such via ``cycle_id="manual_reinclude"``), and
        ``is_held=False``. The next ``get_consecutive_bad_cycles`` call for
        this symbol sees this row first (highest ``id``) and returns 0.

        Deliberately does NOT delete or edit any prior row: the real history
        of why the symbol was excluded stays intact for audit purposes --
        only a new event masking it forward is added.

        Raises ``RuntimeError`` if this store is ``readonly=True`` (mirrors
        ``record_ratings``).
        """
        if self._readonly:
            raise RuntimeError("SymbolRatingStore is read-only; cannot reinclude.")

        with session_scope(self.Session) as session:
            session.add(SymbolRatingEvent(
                timestamp=datetime.now(timezone.utc).replace(tzinfo=None),
                cycle_id=_MANUAL_REINCLUDE_CYCLE_ID,
                symbol=str(symbol).upper(),
                score=50.0,
                action_signal=None,
                tier="GOOD",
                is_held=False,
            ))

    def get_recent(self, symbol: Optional[str] = None, limit: int = 200) -> List[Dict[str, Any]]:
        """Most-recent-first (by ``id`` DESC -- see ``get_consecutive_bad_cycles``'s
        docstring for why ``id``, not ``timestamp``, is this module's
        authoritative recency order) list of JSON-safe rating-event dicts,
        optionally filtered to one symbol.

        Degrades to ``[]`` -- never raises -- on any read failure
        (CONSTRAINT #6), mirroring ``CapAuditStore.get_recent`` exactly.
        """
        try:
            session = self.Session()
            try:
                query = session.query(SymbolRatingEvent)
                if self._has_held_known:
                    query = query.options(undefer(SymbolRatingEvent.held_known))
                if symbol is not None:
                    query = query.filter(SymbolRatingEvent.symbol == str(symbol).upper())
                rows = query.order_by(SymbolRatingEvent.id.desc()).limit(limit).all()
                return [_row_to_dict(r) for r in rows]
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 - dead-letter: DB errors degrade to []
            logger.warning("SymbolRatingStore.get_recent: %s", exc)
            return []


def _row_to_dict(row: SymbolRatingEvent) -> Dict[str, Any]:
    # Read from __dict__: a deferred column not loaded (table not migrated)
    # must never trigger a lazy SELECT of a missing column.
    held_known = row.__dict__.get("held_known")
    unknown = held_known is not None and not held_known
    return {
        "id": row.id,
        "timestamp": row.timestamp.isoformat() if row.timestamp else None,
        "cycle_id": row.cycle_id,
        "symbol": row.symbol,
        "score": row.score,
        "action_signal": row.action_signal,
        "tier": row.tier,
        # None = the holding was unknown when rated (never a fake False).
        "is_held": None if unknown else bool(row.is_held),
    }


def _table_has_held_known(engine: Any) -> bool:
    """Whether ``symbol_rating_events`` has the ``held_known`` column. Never
    raises: an unreadable schema reads as "no" (the old behaviour)."""
    try:
        cols = {c["name"] for c in inspect(engine).get_columns(SymbolRatingEvent.__tablename__)}
        return "held_known" in cols
    except Exception as exc:  # noqa: BLE001 - schema probe degrades to the old behaviour
        logger.warning("SymbolRatingStore: held_known column probe failed: %s", exc)
        return False


def _ensure_held_known_column(engine: Any) -> None:
    """Additive migration (2026-11, backlog B5): add the nullable
    ``held_known`` column to a ``symbol_rating_events`` table that predates
    it. Existing rows get NULL (read as measured, their old meaning).
    Idempotent (checked against the live schema first), and never raises: on
    failure the store keeps working on the old columns and only warns
    (CONSTRAINT #6). Same pattern as
    ``forecasting/forecast_tracker.py::_migrate_add_bound_columns``."""
    if _table_has_held_known(engine):
        return
    try:
        with engine.begin() as conn:
            conn.execute(text(
                f"ALTER TABLE {SymbolRatingEvent.__tablename__} ADD COLUMN held_known BOOLEAN"
            ))
        logger.info("SymbolRatingStore: added held_known column to %s.", SymbolRatingEvent.__tablename__)
    except Exception as exc:  # noqa: BLE001 - migration failure must not break the store
        logger.warning("SymbolRatingStore: could not add held_known column: %s", exc)
