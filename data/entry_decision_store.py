"""Durable log of every main_pipeline paper BUY candidate, taken or skipped.

Why this exists (``.claude/abc_rule_testing_implementation_plan.md`` Phase 1):
to judge whether an entry rule (a gate, a veto, a sizing floor) helps, we need
to compare the forward returns of candidates the pipeline TOOK against those it
SKIPPED, and why. Each cycle records one row per candidate symbol with its
outcome (``taken``/``skipped``), a reason, the rule value vs threshold that
decided it, and the decision price. A separate fill job later writes the 5/10/20
trading-day forward returns (and SPY's over the same window) into the fill
columns, which stay NULL until measured.

Table ``entry_decisions``, unique on ``(cycle_id, symbol, strategy_id)``.

* ``EntryDecisionRecorder`` is an in-memory per-cycle collector that never
  raises; the cycle persists it once with ``EntryDecisionStore.write_cycle``.
* The entry rules short-circuit, so every rule's verdict is logged in its own
  column (``rule_runup``, ``rule_earnings``, ``rule_cooldown``, ``rule_caps``)
  plus the ``roc_20`` the run-up rule read. Encoding of each ``rule_*``:
  NULL = rule passed, the rule's skip-reason string = rule would withhold,
  ``"off"`` = rule disabled, ``"error"`` = could not be evaluated.
* ``kelly_target`` is the RAW dashboard Kelly Target (None when missing or
  NaN); ``effective_weight`` is the weight the order was actually sized at
  (Kelly or the probe weight); ``regime_multiplier`` is the dashboard row's
  Regime_Multiplier. Studies stratify on ``kelly_target`` only.
* Columns added after the table first shipped (``_ADDED_REAL_COLUMNS``) are
  added to an existing table on (write-mode) store init by an idempotent
  ``ALTER TABLE ADD COLUMN``; reads select only the columns the table has
  and return the rest as None.
* Fill columns follow COALESCE(existing, new): a stored horizon value is
  never overwritten, and None never replaces a value.
* Floats are stored only when finite; a missing/NaN/inf value is NULL, never
  0.0 (CONSTRAINT #4).
* Resolved through ``db_config.py`` like every other store. Read methods
  degrade to an empty frame on any DB error (CONSTRAINT #6); write methods
  raise so the caller decides (the pipeline wraps them).
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import Column, DateTime, Float, Integer, String, UniqueConstraint, func, inspect, text, update
from sqlalchemy import null as sqlalchemy_null
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

OUTCOME_TAKEN = "taken"
OUTCOME_SKIPPED = "skipped"
REASON_SUBMITTED = "submitted"
HORIZONS = (5, 10, 20)

_ET = ZoneInfo("America/New_York")
_DETAIL_MAX = 256
_FINAL_STATUS_NULL = (None, "pending")

FWD_COLUMNS = [f"fwd_ret_{h}d" for h in HORIZONS]
SPY_COLUMNS = [f"spy_ret_{h}d" for h in HORIZONS]
FRAME_COLUMNS = [
    "id", "cycle_id", "decided_at", "trading_date", "symbol", "strategy_id",
    "sector", "signal", "outcome", "reason", "detail", "rule_value", "threshold",
    "kelly_target", "effective_weight", "regime_multiplier", "sizing_source", "decision_price", "price_source", "fill_price",
    "roc_20", "rule_runup", "rule_earnings", "rule_cooldown", "rule_caps",
    "rule_regime", "hmm_risk_on_probability", "would_be_weight", "session", "ext_spread_bps", "sizing_path",
    *FWD_COLUMNS, *SPY_COLUMNS, "fill_status", "filled_at", "written_at",
]
# Nullable REAL columns added after the table first shipped; migrated on init.
_ADDED_REAL_COLUMNS = ("effective_weight", "regime_multiplier", "hmm_risk_on_probability", "would_be_weight",
                       "ext_spread_bps")
# Nullable VARCHAR columns added the same way (name -> SQL type).
_ADDED_STRING_COLUMNS = {"rule_regime": "VARCHAR(64)", "session": "VARCHAR(16)", "sizing_path": "VARCHAR(48)"}
#: :meth:`EntryDecisionStore.taken_decisions`'s columns (rule studies S4 and
#: S6: S6's arm A weight is the matched row's ``effective_weight``).
TAKEN_COLUMNS = ["id", "cycle_id", "decided_at", "trading_date", "symbol", "outcome", "session",
                 "decision_price", "price_source", "ext_spread_bps",
                 "kelly_target", "effective_weight", "sizing_source", "regime_multiplier", "sizing_path"]
PENDING_COLUMNS = ["id", "trading_date", "symbol", "decision_price", "outcome", *FWD_COLUMNS, *SPY_COLUMNS]


class EntryDecisionRow(Base):
    __tablename__ = "entry_decisions"
    __table_args__ = (
        UniqueConstraint("cycle_id", "symbol", "strategy_id", name="uq_entry_decisions_cycle_symbol"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    cycle_id = Column(String(64), nullable=False)
    decided_at = Column(DateTime, nullable=False)  # naive UTC
    trading_date = Column(String(10), nullable=True, index=True)  # ET session date
    symbol = Column(String(32), nullable=True, index=True)
    strategy_id = Column(String(64), default="main_pipeline")
    sector = Column(String(64), nullable=True)
    signal = Column(String(32), nullable=True)
    outcome = Column(String(16), nullable=False)
    reason = Column(String(96), nullable=False)
    detail = Column(String(256), nullable=True)
    rule_value = Column(Float, nullable=True)
    threshold = Column(Float, nullable=True)
    kelly_target = Column(Float, nullable=True)  # raw dashboard Kelly Target
    effective_weight = Column(Float, nullable=True)  # weight actually sized (Kelly or probe)
    regime_multiplier = Column(Float, nullable=True)  # dashboard Regime_Multiplier
    sizing_source = Column(String(16), nullable=True)
    decision_price = Column(Float, nullable=True)
    price_source = Column(String(32), nullable=True)
    fill_price = Column(Float, nullable=True)
    roc_20 = Column(Float, nullable=True)
    rule_runup = Column(String(64), nullable=True)
    rule_earnings = Column(String(64), nullable=True)
    rule_cooldown = Column(String(64), nullable=True)
    rule_caps = Column(String(64), nullable=True)
    rule_regime = Column(String(64), nullable=True)  # regime veto verdict (S3 arm F)
    hmm_risk_on_probability = Column(Float, nullable=True)  # HMM P(risk-on) the cycle sized with
    would_be_weight = Column(Float, nullable=True)  # weight a rule-withheld BUY would have had (S3)
    session = Column(String(16), nullable=True)  # paper session: regular / pre / post (None = before 2026-11-25)
    ext_spread_bps = Column(Float, nullable=True)  # extended-session ask spread at decision (bps); NULL otherwise
    sizing_path = Column(String(48), nullable=True)  # StrategyEngine's sizing path (tag before "("); log only
    fwd_ret_5d = Column(Float, nullable=True)
    fwd_ret_10d = Column(Float, nullable=True)
    fwd_ret_20d = Column(Float, nullable=True)
    spy_ret_5d = Column(Float, nullable=True)
    spy_ret_10d = Column(Float, nullable=True)
    spy_ret_20d = Column(Float, nullable=True)
    fill_status = Column(String(32), nullable=True)
    filled_at = Column(DateTime, nullable=True)
    written_at = Column(DateTime, nullable=False)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _clip(value: Any, n: int) -> Optional[str]:
    if value is None:
        return None
    s = str(value)
    return s[:n]


def _naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _trading_date(decided_at: datetime) -> str:
    """ET session date of ``decided_at`` (naive datetimes are taken as UTC)."""
    aware = decided_at if decided_at.tzinfo is not None else decided_at.replace(tzinfo=timezone.utc)
    return aware.astimezone(_ET).date().isoformat()


@dataclass
class EntryDecision:
    symbol: str
    outcome: str
    reason: str
    sector: Optional[str] = None
    signal: Optional[str] = None
    detail: Optional[str] = None
    rule_value: Optional[float] = None
    threshold: Optional[float] = None
    kelly_target: Optional[float] = None
    effective_weight: Optional[float] = None
    regime_multiplier: Optional[float] = None
    sizing_source: Optional[str] = None
    decision_price: Optional[float] = None
    price_source: Optional[str] = None
    fill_price: Optional[float] = None
    roc_20: Optional[float] = None
    rule_runup: Optional[str] = None
    rule_earnings: Optional[str] = None
    rule_cooldown: Optional[str] = None
    rule_caps: Optional[str] = None
    #: The regime vetoes' verdict for this candidate (entry-rule study S3 arm F):
    #: None = no regime veto would apply, "macro_kill_switch" / "hmm_regime" =
    #: that veto would have blocked it had the paper path not skipped the
    #: regime gates, "unavailable" = could not be judged (no HMM reading /
    #: macro DTO). Same vocabulary rules as the other ``rule_*`` verdicts.
    rule_regime: Optional[str] = None
    #: HMM risk-on probability the cycle sized with (None when unmeasured), so
    #: an arm can recompute max(floor, p) at its own regime floor.
    hmm_risk_on_probability: Optional[float] = None
    #: The weight a rule-withheld BUY would have been sized at (Kelly Target,
    #: else the probe), so the S3 entry arms that relax that rule can size it
    #: and the arm's leg weight can be reproduced later. None when not computable.
    would_be_weight: Optional[float] = None
    #: The paper session the decision was made in: "regular", "pre" or "post"
    #: (shared/market_hours.py::paper_session). In "pre"/"post" the
    #: decision_price is the extended-hours ask (price_source "ext_ask") and a
    #: candidate with no usable quote is skipped with the quote book's reason
    #: (execution/extended_quotes.py, e.g. "ext_spread_too_wide"). None on rows
    #: written before extended-hours paper trading (2026-11-25).
    session: Optional[str] = None
    #: Extended sessions only: the spread, in basis points of the mid, of the
    #: ask the decision was priced at (``ExtQuote.spread_bps``). None in the
    #: regular session, when no ask was served, and on rows written before
    #: 2026-11-28. Log only (rule study S4's exploratory spread split).
    ext_spread_bps: Optional[float] = None
    #: Which sizing path produced the dashboard Kelly Target: the
    #: ``sizing_path_tag`` of ``StrategyEngine._calculate_kelly_sizing_detailed``
    #: up to its first ``(`` (e.g. ``aggregate_kelly_lower_bound`` vs
    #: ``vol_target_postcut_ramp``), from the row's ``Sizing_Path``. None when
    #: unknown and on rows written before 2026-11-28. Log only (rule study S6's
    #: exploratory sizing-path split, operator answer 5).
    sizing_path: Optional[str] = None


_DECISION_FIELDS = frozenset(EntryDecision.__dataclass_fields__)


class EntryDecisionRecorder:
    """In-memory per-cycle collector. Never raises."""

    def __init__(self, cycle_id: str, decided_at: datetime, strategy_id: str = "main_pipeline") -> None:
        self.cycle_id = cycle_id
        self.decided_at = decided_at
        self.strategy_id = strategy_id
        self._by_symbol: Dict[str, EntryDecision] = {}

    def record(self, decision: Optional[EntryDecision] = None, **fields: Any) -> None:
        """One entry per (upper-cased) symbol; a later record replaces the earlier.

        Pass an ``EntryDecision``, or its fields as keywords
        (``record(symbol=..., outcome=..., reason=..., effective_weight=...)``),
        or both (keywords override the decision's attributes). Keywords that
        ``EntryDecision`` does not define are ignored. Never raises.
        """
        try:
            known = {k: v for k, v in fields.items() if k in _DECISION_FIELDS}
            if decision is None:
                decision = EntryDecision(**known)
            else:
                for k, v in known.items():
                    setattr(decision, k, v)
            sym = str(decision.symbol or "").strip().upper()
            if not sym:
                return
            decision.symbol = sym
            self._by_symbol[sym] = decision  # dict keeps first-sighting order on replace
        except Exception as exc:  # noqa: BLE001 -- never break the cycle
            logger.debug("EntryDecisionRecorder.record ignored bad input: %s", exc)

    def __len__(self) -> int:
        return len(self._by_symbol)

    def decisions(self) -> List[EntryDecision]:
        return list(self._by_symbol.values())

    def counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        try:
            for d in self._by_symbol.values():
                key = OUTCOME_TAKEN if d.outcome == OUTCOME_TAKEN else f"{d.outcome}:{d.reason}"
                out[key] = out.get(key, 0) + 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("EntryDecisionRecorder.counts failed: %s", exc)
        return out


class EntryDecisionStore:
    """First-write-wins store for per-cycle entry decisions plus fill columns."""

    def __init__(self, db_url: Optional[str] = None, readonly: bool = False) -> None:
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        if readonly:
            from db_config import create_readonly_db_engine

            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
            self._migrate_added_columns()
        self.Session = sessionmaker(bind=self.engine)

    def _table_columns(self) -> Optional[set]:
        """Column names of the existing table; None when it can't be inspected."""
        try:
            insp = inspect(self.engine)
            if not insp.has_table(EntryDecisionRow.__tablename__):
                return None
            return {c["name"] for c in insp.get_columns(EntryDecisionRow.__tablename__)}
        except Exception as exc:  # noqa: BLE001
            logger.warning("EntryDecisionStore: could not inspect table: %s", exc)
            return None

    def _migrate_added_columns(self) -> None:
        """Idempotent: ``ALTER TABLE ADD COLUMN`` each ``_ADDED_REAL_COLUMNS``
        entry the existing table lacks (``create_all`` never adds columns).
        A concurrent writer adding the same column between our inspect and
        our ALTER ("duplicate column") is fine once a re-inspect shows it."""
        have = self._table_columns()
        if have is None:
            return
        wanted = {**{c: "REAL" for c in _ADDED_REAL_COLUMNS}, **_ADDED_STRING_COLUMNS}
        missing = [c for c in wanted if c not in have]
        if not missing:
            return
        added = []
        for col in missing:
            try:
                with self.engine.begin() as conn:
                    conn.execute(text(
                        f"ALTER TABLE {EntryDecisionRow.__tablename__} ADD COLUMN {col} {wanted[col]}"
                    ))
                added.append(col)
            except OperationalError as exc:
                msg = str(getattr(exc, "orig", None) or exc).lower()
                dup = "duplicate column" in msg or "already exists" in msg
                if not dup or col not in (self._table_columns() or set()):
                    raise
        if added:
            logger.info("EntryDecisionStore: added columns %s to entry_decisions.", added)

    # -- writes ---------------------------------------------------------------
    def write_cycle(self, recorder: EntryDecisionRecorder) -> int:
        """Insert the recorder's decisions; existing (cycle, symbol, strategy)
        rows are skipped. Returns rows inserted. Raises on a DB error."""
        if self._readonly:
            raise RuntimeError("EntryDecisionStore is read-only; cannot write.")
        decisions = recorder.decisions()
        if not decisions:
            return 0
        decided_at = _naive_utc(recorder.decided_at)
        tdate = _trading_date(recorder.decided_at)
        cycle_id = str(recorder.cycle_id)[:64]
        strategy_id = str(recorder.strategy_id)[:64]
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with session_scope(self.Session) as session:
            existing = {
                s for (s,) in session.query(EntryDecisionRow.symbol).filter(
                    EntryDecisionRow.cycle_id == cycle_id,
                    EntryDecisionRow.strategy_id == strategy_id,
                ).all()
            }
            new = []
            for d in decisions:
                if d.symbol in existing:
                    continue
                new.append(EntryDecisionRow(
                    cycle_id=cycle_id, decided_at=decided_at, trading_date=tdate,
                    symbol=_clip(d.symbol, 32), strategy_id=strategy_id,
                    sector=_clip(d.sector, 64), signal=_clip(d.signal, 32),
                    outcome=_clip(d.outcome, 16), reason=_clip(d.reason, 96),
                    detail=_clip(d.detail, _DETAIL_MAX),
                    rule_value=_finite(d.rule_value), threshold=_finite(d.threshold),
                    kelly_target=_finite(d.kelly_target),
                    effective_weight=_finite(d.effective_weight),
                    regime_multiplier=_finite(d.regime_multiplier),
                    sizing_source=_clip(d.sizing_source, 16),
                    decision_price=_finite(d.decision_price),
                    price_source=_clip(d.price_source, 32),
                    fill_price=_finite(d.fill_price),
                    roc_20=_finite(d.roc_20),
                    rule_runup=_clip(d.rule_runup, 64),
                    rule_earnings=_clip(d.rule_earnings, 64),
                    rule_cooldown=_clip(d.rule_cooldown, 64),
                    rule_caps=_clip(d.rule_caps, 64),
                    rule_regime=_clip(d.rule_regime, 64),
                    hmm_risk_on_probability=_finite(d.hmm_risk_on_probability),
                    would_be_weight=_finite(d.would_be_weight),
                    session=_clip(d.session, 16),
                    ext_spread_bps=_finite(d.ext_spread_bps),
                    sizing_path=_clip(d.sizing_path, 48),
                    written_at=now,
                ))
            session.add_all(new)
        return len(new)

    def update_fill(
        self,
        row_id: int,
        *,
        fwd: Dict[int, Optional[float]],
        spy: Dict[int, Optional[float]],
        fill_status: str,
        filled_at: datetime,
    ) -> None:
        """Fill the given horizons' returns with COALESCE(existing, new) per
        column: an already non-null value is never overwritten, and a
        None/NaN/inf value never writes. One atomic UPDATE."""
        if self._readonly:
            raise RuntimeError("EntryDecisionStore is read-only; cannot write.")
        values: Dict[str, Any] = {}
        for prefix, vals in (("fwd_ret_", fwd or {}), ("spy_ret_", spy or {})):
            for h, v in vals.items():
                col = f"{prefix}{int(h)}d"
                if col not in FWD_COLUMNS and col not in SPY_COLUMNS:
                    continue
                f = _finite(v)
                if f is None:
                    continue
                attr = getattr(EntryDecisionRow, col)
                values[col] = func.coalesce(attr, f)
        values["fill_status"] = _clip(fill_status, 32)
        values["filled_at"] = _naive_utc(filled_at)
        with session_scope(self.Session) as session:
            session.execute(
                update(EntryDecisionRow).where(EntryDecisionRow.id == int(row_id)).values(**values)
            )

    # -- reads ----------------------------------------------------------------
    def _frame(self, q_builder, columns: List[str], strict: bool = False) -> pd.DataFrame:
        """Rows as a frame. A DB error degrades to an empty frame, unless
        ``strict`` (then it raises, so a caller can tell "unreadable" from
        "empty": the Pilots API read and the rule-study report)."""
        try:
            session = self.Session()
            try:
                rows = q_builder(session)
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 -- dead-letter read
            logger.warning("EntryDecisionStore read failed: %s", exc)
            if strict:
                raise
            return pd.DataFrame(columns=columns)
        if not rows:
            return pd.DataFrame(columns=columns)
        return pd.DataFrame(rows, columns=columns)

    def _select(self, columns: List[str]):
        """ORM attributes for ``columns`` the table has; a column an old,
        unmigrated table (e.g. read-only access) lacks reads as NULL."""
        have = self._table_columns()
        out = []
        for c in columns:
            if have is not None and c not in have:
                out.append(sqlalchemy_null().label(c))
            else:
                out.append(getattr(EntryDecisionRow, c))
        return out

    def read_frame(
        self,
        since_trading_date: Optional[str] = None,
        strategy_id: Optional[str] = "main_pipeline",
        strict: bool = False,
    ) -> pd.DataFrame:
        """Decision rows. A DB error returns an empty frame unless ``strict``,
        which re-raises so a reader (the rule-study report) can tell an
        unreadable log from an empty one."""
        def _q(session):
            q = session.query(*self._select(FRAME_COLUMNS))
            if since_trading_date is not None:
                q = q.filter(EntryDecisionRow.trading_date >= str(since_trading_date))
            if strategy_id is not None:
                q = q.filter(EntryDecisionRow.strategy_id == strategy_id)
            return q.order_by(EntryDecisionRow.id).all()

        return self._frame(_q, FRAME_COLUMNS, strict=strict)

    def taken_decisions(self, trading_date: Any, symbols: Any, *, strict: bool = True,
                        strategy_id: str = "main_pipeline") -> pd.DataFrame:
        """``taken`` rows of ``strategy_id`` on ET ``trading_date``
        (``YYYY-MM-DD``) for ``symbols`` (upper-cased), ordered by
        ``decided_at`` then id: ONE query on the indexed ``trading_date``.
        Columns :data:`TAKEN_COLUMNS`, ``decided_at`` as UTC-aware timestamps.
        Empty for no symbols. ``strict`` (default True) raises on a DB error so
        a caller can tell "no decision" from "unreadable" (rule study S4)."""
        syms = sorted({str(s).strip().upper() for s in (symbols or ()) if str(s).strip()})
        tdate = str(trading_date)[:10]
        if not syms:
            return pd.DataFrame(columns=TAKEN_COLUMNS)

        def _q(session):
            return (
                session.query(*self._select(TAKEN_COLUMNS))
                .filter(
                    EntryDecisionRow.trading_date == tdate,
                    EntryDecisionRow.symbol.in_(syms),
                    EntryDecisionRow.outcome == OUTCOME_TAKEN,
                    EntryDecisionRow.strategy_id == strategy_id,
                )
                .order_by(EntryDecisionRow.decided_at, EntryDecisionRow.id)
                .all()
            )

        df = self._frame(_q, TAKEN_COLUMNS, strict=strict)
        if not df.empty:
            df["decided_at"] = pd.to_datetime(df["decided_at"], utc=True, errors="coerce")
        return df

    def pending_fills(self) -> pd.DataFrame:
        """Rows whose fill_status is NULL or "pending" (not yet final), every
        horizon included (the fill job decides per horizon what is due)."""

        def _q(session):
            return (
                session.query(*self._select(PENDING_COLUMNS))
                .filter(
                    (EntryDecisionRow.fill_status.is_(None))
                    | (EntryDecisionRow.fill_status == "pending")
                )
                .order_by(EntryDecisionRow.id)
                .all()
            )

        return self._frame(_q, PENDING_COLUMNS)
