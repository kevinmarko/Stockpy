"""SQLAlchemy-backed transactions database for tracking active and closed trades. The backend is resolved through db_config.py (SQLite by default, Postgres when DATABASE_URL is set). On a DB-outage it substitutes a read-only offline stub so a connectivity failure can't dead-letter the advisory pipeline."""

import logging
import math
import pandas as pd
from datetime import datetime, timezone
from typing import Optional, Union
from sqlalchemy import Column, Integer, String, Float, DateTime, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import resolve_database_url, create_db_engine, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

class Trade(Base):
    __tablename__ = 'trades'
    
    trade_id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(10), nullable=False)
    side = Column(String(10), nullable=False)  # 'long' or 'short'
    entry_ts = Column(DateTime, nullable=False, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    entry_price = Column(Float, nullable=False)
    exit_ts = Column(DateTime, nullable=True)
    exit_price = Column(Float, nullable=True)
    shares = Column(Float, nullable=False)
    strategy = Column(String(50), nullable=True)
    notes = Column(String(255), nullable=True)
    conviction = Column(Float, nullable=True)  # advisory signal conviction [0,1] at entry


class TradeCorrection(Base):
    """Audit trail for the one sanctioned rewrite of an existing ``trades``
    row: a paper close re-booked after a late stock split
    (``data/paper_account_store.py::_correct_old_basis_closes``, operator
    decision 2026-11-26). One row per corrected field, old and new value."""
    __tablename__ = 'trade_corrections'

    id = Column(Integer, primary_key=True, autoincrement=True)
    trade_id = Column(Integer, nullable=False, index=True)
    field = Column(String(30), nullable=False)
    old_value = Column(Float, nullable=True)
    new_value = Column(Float, nullable=True)
    reason = Column(String(255), nullable=False)
    corrected_at = Column(DateTime, nullable=False,
                          default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


def _normalize_symbol(symbol) -> str:
    """Uppercase/stripped symbol key, or ``""`` for anything that isn't a
    real non-blank string (e.g. a NaN/None cell) -- never raises, so a
    single malformed symbol degrades to "no match" instead of crashing a
    per-row/batch trade-history lookup."""
    if not isinstance(symbol, str):
        return ""
    return symbol.strip().upper()


def _require_positive_finite_price(value, field_name: str) -> float:
    """``float(value)`` when it is a finite number > 0, else ``ValueError``.

    The ``trades`` ledger feeds production Kelly sizing (``sizing/kelly.py``):
    one row with a 0.0/NaN/inf price turns a per-trade return into +/-inf
    and poisons the payoff ratio. Refusing the write (raising, like every
    other write failure in this store) keeps such a row out entirely.
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a finite number > 0, got {value!r}") from None
    if not (math.isfinite(f) and f > 0):
        raise ValueError(f"{field_name} must be a finite number > 0, got {value!r}")
    return f


class TransactionsStore:
    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False):
        """
        readonly:
            When True, builds a DATABASE-LEVEL read-only engine
            (``db_config.create_readonly_db_engine``) and skips
            ``Base.metadata.create_all`` / ``_ensure_conviction_column`` (both
            are writes; a readonly instance assumes the ``trades`` table already
            exists — true in practice once any write-mode store has run, which
            happens before any read-only consumer is reachable). Read methods
            degrade to an empty DataFrame (matching ``_OfflineTransactionsStore``'s
            shape) if the schema genuinely doesn't exist yet — CONSTRAINT #6.
            Write methods (``record_trade``/``close_trade``) still raise on a
            readonly instance (CONSTRAINT #4 — never silently no-op a write).
        """
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        if readonly:
            from db_config import create_readonly_db_engine
            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
            self._ensure_conviction_column()
        self.Session = sessionmaker(bind=self.engine)

    def _ensure_conviction_column(self) -> None:
        """Add conviction column to existing DBs that predate this feature."""
        try:
            insp = inspect(self.engine)
            existing = {c["name"] for c in insp.get_columns("trades")}
            if "conviction" not in existing:
                with self.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE trades ADD COLUMN conviction REAL"))
        except Exception as exc:
            logger.debug("_ensure_conviction_column: %s", exc)

    def record_trade(
        self,
        symbol: str,
        side: str,
        entry_ts: datetime,
        entry_price: float,
        shares: float,
        strategy: Optional[str] = None,
        notes: Optional[str] = None,
        conviction: Optional[float] = None,
        *,
        session=None,
    ) -> int:
        """Records a new open trade. Returns the trade_id.

        ``session`` (PR 872 remediation, Task 1): optional externally-managed
        SQLAlchemy ``Session`` to write through instead of opening a fresh one
        via ``session_scope(self.Session)``. When provided, the CALLER owns the
        transaction boundary (commit/rollback/close) -- this method only
        ``add``s the row and ``flush``es to populate the autoincrement PK, it
        never commits. This exists so a caller that is itself mid-transaction
        on the SAME physical database (e.g.
        ``data/paper_account_store.py::_record_closed_trade``, bridging a
        closed paper trade into this ledger) can write through its OWN
        session/connection instead of opening a second, independent
        ``TransactionsStore()`` against the same file-backed SQLite DB while
        the first transaction is still open -- see that call site's own
        comment for the full incident writeup (WAL single-writer contention,
        plus the two writes no longer being atomic with each other on a
        rollback). ``self.engine``/``self.Session`` are unused on this path;
        the row lands wherever the passed-in ``session`` is bound, which the
        caller is responsible for pointing at the same database this
        ``TransactionsStore`` was constructed against (schema creation for
        ``trades`` must have already happened on that bind -- see
        ``PaperAccountStore``'s bridge-init comment).

        Raises ``ValueError`` (writing nothing) when ``entry_price`` is not a
        finite number > 0: such a row would poison Kelly sizing.
        """
        # Refuse a price Kelly cannot use (raises ValueError, writes nothing).
        entry_price = _require_positive_finite_price(entry_price, "entry_price")
        # Ensure naive datetime for SQL consistency
        naive_entry_ts = entry_ts.replace(tzinfo=None) if entry_ts else datetime.now(timezone.utc).replace(tzinfo=None)
        trade = Trade(
            symbol=symbol.upper().strip(),
            side=side.lower().strip(),
            entry_ts=naive_entry_ts,
            entry_price=float(entry_price),
            shares=float(shares),
            strategy=strategy,
            notes=notes,
            conviction=float(conviction) if conviction is not None else None,
        )
        if session is not None:
            session.add(trade)
            session.flush()  # populate the autoincrement PK; caller commits
            return int(trade.trade_id)
        with session_scope(self.Session) as session:
            session.add(trade)
            session.flush()  # populate the autoincrement PK before the session closes
            trade_id = int(trade.trade_id)
        return trade_id

    def close_trade(self, trade_id: int, exit_ts: datetime, exit_price: float, *, session=None) -> None:
        """Closes an open trade by trade_id.

        ``session``: see ``record_trade``'s docstring -- same externally-
        managed-session contract (caller owns commit/rollback/close).

        Raises ``ValueError`` (writing nothing) for an ``exit_price`` that is
        not a finite number > 0, for the same Kelly-poisoning reason as
        ``record_trade``'s entry-price check.
        """
        exit_price = _require_positive_finite_price(exit_price, "exit_price")

        def _apply(s):
            trade = s.query(Trade).filter(Trade.trade_id == trade_id).first()
            if not trade:
                raise ValueError(f"Trade ID {trade_id} not found.")
            # Ensure naive datetime for SQL consistency
            naive_exit_ts = exit_ts.replace(tzinfo=None) if exit_ts else datetime.now(timezone.utc).replace(tzinfo=None)
            trade.exit_ts = naive_exit_ts
            trade.exit_price = float(exit_price)

        if session is not None:
            _apply(session)
            return
        with session_scope(self.Session) as session:
            _apply(session)

    def correct_split_rebooked_entry(
        self,
        trade_id: int,
        *,
        symbol: str,
        shares: float,
        expected_old_entry: float,
        new_entry: float,
        reason: str,
        new_shares: Optional[float] = None,
        new_exit: Optional[float] = None,
        new_entry_ts: Optional[datetime] = None,
        partial: Optional[bool] = None,
        session=None,
    ) -> None:
        """Correct one CLOSED ``trades`` row whose paper close was re-booked
        after a late stock split, recording every changed field in
        ``trade_corrections`` (old and new value, reason).

        Usually only ``entry_price`` changes: the bridge stored a net-of-cost
        exit, ``entry + realized_pnl/qty`` (minus for a short), and a re-booking
        moves ``entry`` and ``realized_pnl/qty`` by the same amount, so
        ``exit_price`` is already right. The optional fields cover the rest of
        the re-booking (batch review #4, 2026-11-26):

        * ``new_shares`` / ``new_exit``: a close that sold more shares than
          really existed (a missed reverse split) re-booked at the true
          quantity, with its net-of-cost exit recomputed;
        * ``new_entry_ts``: a close of a holding re-opened after the ex-date
          that the split shows was one continuous holding (one round trip);
        * ``partial``: the close is (True) or is not (False) a partial close
          of that holding; the bridge's ``notes`` marker
          (``execution.model_trade_policy.PARTIAL_CLOSE_NOTE``) is set to
          match, so the round-trip merge counts the holding once.

        ``entry_ts`` and ``notes`` are not numbers: their audit rows carry the
        old and new value in ``reason``.

        Refuses (``ValueError``, nothing written) unless the row exists, is
        closed, and matches ``symbol``, ``shares`` and ``expected_old_entry``
        (relative 1e-9): a row that is not exactly the one the paper close was
        bridged into is never touched. ``session`` follows ``record_trade``'s
        externally-managed-session contract (caller commits)."""
        if self._readonly:
            raise RuntimeError("Cannot correct a trade in readonly mode.")
        new_entry = _require_positive_finite_price(new_entry, "new_entry")
        expected_old_entry = _require_positive_finite_price(expected_old_entry, "expected_old_entry")
        if new_shares is not None:
            new_shares = _require_positive_finite_price(new_shares, "new_shares")
        if new_exit is not None:
            new_exit = _require_positive_finite_price(new_exit, "new_exit")
        reason = str(reason or "").strip()[:255]
        if not reason:
            raise ValueError("a correction needs a reason")

        def _close(a: float, b: float) -> bool:
            return abs(a - b) <= 1e-9 * max(abs(a), abs(b), 1.0)

        def _notes_for(notes: Optional[str], want_partial: bool) -> Optional[str]:
            from execution.model_trade_policy import PARTIAL_CLOSE_NOTE

            full_prefix, part_prefix = "Paper bridge, ", PARTIAL_CLOSE_NOTE + ", "
            text_ = notes or ""
            is_part = text_.startswith(PARTIAL_CLOSE_NOTE)
            if want_partial == is_part:
                return notes
            if want_partial:
                body = text_[len(full_prefix):] if text_.startswith(full_prefix) else text_
                return (part_prefix + body)[:255]
            body = text_[len(part_prefix):] if text_.startswith(part_prefix) else text_[len(PARTIAL_CLOSE_NOTE):]
            return (full_prefix + body.lstrip(", "))[:255]

        def _apply(s):
            trade = s.query(Trade).filter(Trade.trade_id == int(trade_id)).first()
            if trade is None:
                raise ValueError(f"Trade ID {trade_id} not found.")
            if trade.exit_ts is None:
                raise ValueError(f"Trade ID {trade_id} is still open.")
            if _normalize_symbol(trade.symbol) != _normalize_symbol(symbol):
                raise ValueError(f"Trade ID {trade_id} is {trade.symbol}, not {symbol}.")
            if not _close(float(trade.shares), float(shares)):
                raise ValueError(f"Trade ID {trade_id} has {trade.shares} shares, not {shares}.")
            if not _close(float(trade.entry_price), expected_old_entry):
                raise ValueError(f"Trade ID {trade_id} entry_price is {trade.entry_price}, "
                                 f"not {expected_old_entry} (already corrected or not this close).")
            for field, new in (("entry_price", new_entry), ("shares", new_shares), ("exit_price", new_exit)):
                old = getattr(trade, field)
                if new is None or (old is not None and _close(float(old), float(new))):
                    continue
                s.add(TradeCorrection(trade_id=int(trade_id), field=field,
                                      old_value=None if old is None else float(old),
                                      new_value=float(new), reason=reason))
                setattr(trade, field, float(new))
            if new_entry_ts is not None:
                ts = new_entry_ts.replace(tzinfo=None)
                if trade.entry_ts != ts:
                    s.add(TradeCorrection(trade_id=int(trade_id), field="entry_ts",
                                          reason=f"{reason} [entry_ts {trade.entry_ts} -> {ts}]"[:255]))
                    trade.entry_ts = ts
            if partial is not None:
                notes = _notes_for(trade.notes, bool(partial))
                if notes != trade.notes:
                    s.add(TradeCorrection(trade_id=int(trade_id), field="notes",
                                          reason=f"{reason} [partial close marker "
                                                 f"{'added' if partial else 'removed'}]"[:255]))
                    trade.notes = notes
            s.flush()

        if session is not None:
            _apply(session)
            return
        with session_scope(self.Session) as s:
            _apply(s)

    def open_trades_df(self) -> pd.DataFrame:
        """Returns all open trades as a pandas DataFrame.

        Dead-letter (CONSTRAINT #6): degrades to an empty DataFrame — matching
        ``_OfflineTransactionsStore``'s shape — on a genuinely missing ``trades``
        table. In write mode this is unreachable (``Base.metadata.create_all``
        always ran at construction); it only matters for ``readonly=True``
        against a schema that hasn't been created by any write-mode store yet.
        """
        session = self.Session()
        try:
            query = session.query(Trade).filter(Trade.exit_ts == None)
            df = pd.read_sql(query.statement, self.engine)
            return df
        except Exception as exc:
            logger.debug("open_trades_df: %s", exc)
            return pd.DataFrame()
        finally:
            session.close()

    def closed_trades_df(self) -> pd.DataFrame:
        """Returns all closed trades as a pandas DataFrame. See open_trades_df's
        docstring for the dead-letter/readonly-mode degrade contract.

        Unverified closes (operator decision 2026-11-26): a row bridged from a
        paper close with an unresolved ``paper_trade_exclusions`` marker (same
        database) gets that reason in an ``unverified_reason`` column, which
        ``execution.model_trade_policy.filter_model_trades`` excludes (Kelly).
        The column is added only when some row has one, so a ledger with no
        marker reads exactly as before. When the marker table exists but
        cannot be read, EVERY row gets
        ``model_trade_policy.UNVERIFIED_MARKERS_UNREADABLE``: Kelly then has
        no evidence that read (fail closed, logged at ERROR) rather than
        counting a trade that may be unverified."""
        session = self.Session()
        try:
            query = session.query(Trade).filter(Trade.exit_ts != None)
            df = pd.read_sql(query.statement, self.engine)
        except Exception as exc:
            logger.debug("closed_trades_df: %s", exc)
            return pd.DataFrame()
        finally:
            session.close()
        return self._with_unverified_reasons(df)

    def _with_unverified_reasons(self, df: pd.DataFrame) -> pd.DataFrame:
        """``df`` with ``unverified_reason`` attached (see ``closed_trades_df``)."""
        if df is None or df.empty or "trade_id" not in df.columns:
            return df
        from execution.model_trade_policy import (
            UNVERIFIED_MARKERS_UNREADABLE,
            UnverifiedMarkersUnreadable,
            read_unverified_closes,
        )

        try:
            markers = read_unverified_closes(self.engine, key="bridged")
        except UnverifiedMarkersUnreadable as exc:
            logger.error("closed_trades_df: unverified-close markers unreadable (%s); no trade in "
                         "this read counts as Kelly evidence (fail closed)", exc)
            df = df.copy()
            df["unverified_reason"] = UNVERIFIED_MARKERS_UNREADABLE
            return df
        if not markers:
            return df
        reasons = [markers.get(int(t)) if pd.notna(t) else None for t in df["trade_id"]]
        if not any(reasons):
            return df
        df = df.copy()
        df["unverified_reason"] = reasons
        return df

    def get_trade_history(self, symbol: str) -> pd.DataFrame:
        """Returns trade history (both open and closed) for a symbol as a pandas
        DataFrame. See open_trades_df's docstring for the dead-letter/readonly-
        mode degrade contract. Thin wrapper over get_trade_histories_batch() so
        the single- and multi-symbol lookups share one query implementation
        instead of two independently-maintained ones that could drift."""
        return self.get_trade_histories_batch([symbol]).get(_normalize_symbol(symbol), pd.DataFrame())

    def get_trade_histories_batch(self, symbols: list) -> dict:
        """Returns trade histories for multiple symbols in a single query,
        keyed by normalized (uppercase/stripped) symbol. Any entry in
        ``symbols`` that isn't a real non-blank string (NaN, None, "") is
        skipped rather than raising -- mirrors get_trade_history's own
        degrade-to-empty-frame contract for a single bad symbol."""
        session = self.Session()
        try:
            upper_symbols = sorted({sym for s in symbols if (sym := _normalize_symbol(s))})
            if not upper_symbols:
                return {}

            query = session.query(Trade).filter(Trade.symbol.in_(upper_symbols))
            df = pd.read_sql(query.statement, self.engine)

            histories = {sym: pd.DataFrame() for sym in upper_symbols}
            if not df.empty:
                for sym, group in df.groupby('symbol'):
                    histories[sym] = group.copy()
            return histories
        except Exception as exc:
            logger.debug("get_trade_histories_batch: %s", exc)
            return {sym: pd.DataFrame() for s in symbols if (sym := _normalize_symbol(s))}
        finally:
            session.close()


class _OfflineTransactionsStore:
    """Read-only stand-in used when the configured DB backend is unreachable.

    ``TransactionsStore()`` construction does an eager connection (``Base
    .metadata.create_all``), so a network/DNS outage on a remote backend
    (e.g. a Postgres ``DATABASE_URL``) raises before a single query
    is ever made. Sizing callers (``sizing/kelly.py``, ``StrategyEngine``)
    already treat "zero closed trades" as a normal cold-start condition and
    fall back to volatility-target sizing (CONSTRAINT #6) — this stub reuses
    that exact path instead of letting the connectivity error propagate out
    of ``evaluate()``/``evaluate_security()`` and dead-letter the entire
    per-symbol advisory evaluation over what is, for the advisory pipeline,
    an optional position-sizing refinement.

    Write methods intentionally still raise: fabricating a successful trade
    record against a DB that is actually unreachable would violate
    CONSTRAINT #4 (no fabricated data). Only the read path degrades.
    """

    def record_trade(self, *args, **kwargs) -> int:
        raise RuntimeError("TransactionsStore is unavailable (DB unreachable); cannot record a trade.")

    def close_trade(self, *args, **kwargs) -> None:
        raise RuntimeError("TransactionsStore is unavailable (DB unreachable); cannot close a trade.")

    def correct_split_rebooked_entry(self, *args, **kwargs) -> None:
        raise RuntimeError("TransactionsStore is unavailable (DB unreachable); cannot correct a trade.")

    def open_trades_df(self) -> pd.DataFrame:
        return pd.DataFrame()

    def closed_trades_df(self) -> pd.DataFrame:
        return pd.DataFrame()

    def get_trade_history(self, symbol: str) -> pd.DataFrame:
        return pd.DataFrame()

    def get_trade_histories_batch(self, symbols: list) -> dict:
        return {sym: pd.DataFrame() for s in symbols if (sym := _normalize_symbol(s))}
