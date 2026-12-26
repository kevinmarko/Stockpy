"""Option-chain snapshots and the no-cash options shadow book (study O1).

Its own SQLite file (``db_config.resolve_options_snapshot_database_url``,
``LOCAL_DATA_ROOT/options_snapshots.db``), never the main database. Tables:

* ``option_snapshots`` / ``option_quotes``: one saved chain per underlying and
  ET session. Write-once: a second write for a session is refused. The header
  and its quotes are one transaction.
* ``option_shadow_trades``: virtual option trades with their delta-matched
  control. No order, no cash. At most one ``open`` trade per arm. The exit is
  written once (``open`` -> ``exited``); dividends, financing and P&L are filled
  later (``exited`` -> ``closed``) and cannot change it.
* ``option_underlying_closes``: the underlying's unadjusted official close per
  session, first write wins (settlement reads nothing else).
* ``option_short_rates``: the annual short rate known at each session, first
  write wins.
* ``option_shadow_runs``: one outcome per (session, arm, phase) with its reason,
  including ``missed``. Arm ``recorder``, phase ``snapshot`` is the chain
  snapshot itself: ``rejected`` (being retried) becomes ``stored`` or ``missed``.

Timestamps are stored naive UTC. A missing or non-finite number is NULL, never
0.0 (CONSTRAINT #4). Write methods raise; the runner catches.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sqlalchemy import (
    Column, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint, text,
)
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_options_snapshot_database_url, session_scope

Base = declarative_base()

STATUS_OPEN = "open"
STATUS_EXITED = "exited"  # exit recorded; dividends and P&L still pending
STATUS_CLOSED = "closed"

RECORDER = "recorder"
PHASE_SNAPSHOT = "snapshot"
OUTCOME_REJECTED = "rejected"
OUTCOME_STORED = "stored"
OUTCOME_MISSED = "missed"

#: The only columns :meth:`OptionsSnapshotStore.finalize_trade` may write.
FINAL_COLUMNS = frozenset({
    "dividends_per_share", "dividends_cash", "financing", "option_pnl", "control_pnl",
    "option_pnl_pct", "control_pnl_pct", "d_pct", "d_raw_pct",
})


class OptionSnapshot(Base):
    __tablename__ = "option_snapshots"
    __table_args__ = (UniqueConstraint("underlying", "session_date", name="uq_option_snapshot"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    underlying = Column(String(16), nullable=False)
    session_date = Column(Date, nullable=False)
    fetched_at = Column(DateTime, nullable=False)
    underlying_price = Column(Float)
    underlying_bid = Column(Float)
    underlying_ask = Column(Float)
    underlying_quote_at = Column(DateTime)
    source = Column(String(32), nullable=False)
    status = Column(String(8), nullable=False)  # "ok" | "partial"
    missing_expiries = Column(Text, nullable=False, default="[]")  # JSON list of ISO dates


class OptionQuote(Base):
    __tablename__ = "option_quotes"
    __table_args__ = (Index("ix_option_quotes_snapshot", "snapshot_id"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    snapshot_id = Column(Integer, nullable=False)
    expiry = Column(Date, nullable=False)
    strike = Column(Float, nullable=False)
    right = Column("opt_right", String(1), nullable=False)  # "P" | "C"
    bid = Column(Float)
    ask = Column(Float)
    last = Column(Float)
    last_trade_at = Column(DateTime)
    iv = Column(Float)
    volume = Column(Float)
    open_interest = Column(Float)


class OptionShadowTrade(Base):
    __tablename__ = "option_shadow_trades"
    __table_args__ = (
        UniqueConstraint("arm", "entry_session", name="uq_option_shadow_entry"),
        Index("uq_option_shadow_one_open", "arm", unique=True, sqlite_where=text("status = 'open'")),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    arm = Column(String(8), nullable=False)  # "put" | "spread"
    underlying = Column(String(16), nullable=False)
    status = Column(String(8), nullable=False, default=STATUS_OPEN)
    entry_session = Column(Date, nullable=False)
    entry_snapshot_id = Column(Integer, nullable=False)
    expiry = Column(Date, nullable=False)
    short_strike = Column(Float, nullable=False)
    long_strike = Column(Float)
    entry_short_bid = Column(Float, nullable=False)
    entry_long_ask = Column(Float)
    entry_credit = Column(Float, nullable=False)  # per share, before fees
    entry_fees = Column(Float, nullable=False)
    short_delta = Column(Float, nullable=False)
    long_delta = Column(Float)
    net_delta = Column(Float, nullable=False)
    control_shares = Column(Float, nullable=False)
    control_entry_price = Column(Float, nullable=False)
    short_rate = Column(Float, nullable=False)  # annual fraction, known at entry
    short_rate_date = Column(Date, nullable=False)
    exit_session = Column(Date)
    exit_reason = Column(String(24))
    exit_short_ask = Column(Float)
    exit_long_bid = Column(Float)
    exit_debit = Column(Float)  # per share
    exit_fees = Column(Float)
    settle_close = Column(Float)
    control_exit_price = Column(Float)
    dividends_per_share = Column(Float)
    dividends_cash = Column(Float)
    option_pnl = Column(Float)
    control_pnl = Column(Float)
    option_pnl_pct = Column(Float)
    control_pnl_pct = Column(Float)
    financing = Column(Float)  # dollars charged to the control
    d_pct = Column(Float)  # primary metric: option - (control - financing), % of capital
    d_raw_pct = Column(Float)  # the same without financing
    pending_reason = Column(String(64))
    created_at = Column(DateTime, nullable=False,
                        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


class OptionUnderlyingClose(Base):
    __tablename__ = "option_underlying_closes"
    __table_args__ = (UniqueConstraint("underlying", "session_date", name="uq_option_close"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    underlying = Column(String(16), nullable=False)
    session_date = Column(Date, nullable=False)
    close = Column(Float, nullable=False)
    captured_at = Column(DateTime, nullable=False)
    source = Column(String(64), nullable=False)


class OptionShortRate(Base):
    __tablename__ = "option_short_rates"

    session_date = Column(Date, primary_key=True)
    rate_date = Column(Date, nullable=False)  # before session_date
    rate = Column(Float, nullable=False)  # annual fraction
    captured_at = Column(DateTime, nullable=False)
    source = Column(String(64), nullable=False)


class OptionShadowRun(Base):
    __tablename__ = "option_shadow_runs"
    __table_args__ = (UniqueConstraint("session_date", "arm", "phase", name="uq_option_shadow_run"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_date = Column(Date, nullable=False)
    arm = Column(String(8), nullable=False)
    phase = Column(String(8), nullable=False)  # "entry" | "exit" | "snapshot"
    outcome = Column(String(16), nullable=False)
    reason = Column(String(128))


def _number(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _naive_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _clean(model: Any, values: Mapping[str, Any]) -> Dict[str, Any]:
    """``values`` as column values: non-finite numbers NULL, datetimes naive UTC."""
    out: Dict[str, Any] = {}
    for key, value in values.items():
        kind = getattr(model, key).property.columns[0].type
        if isinstance(kind, Float):
            value = _number(value)
        elif isinstance(kind, DateTime):
            value = _naive_utc(value)
        out[key] = value
    return out


def _as_dict(row: Any) -> Dict[str, Any]:
    out = {a.key: getattr(row, a.key) for a in row.__mapper__.column_attrs}
    for key, value in out.items():
        if isinstance(value, datetime):
            out[key] = value.replace(tzinfo=timezone.utc)
    return out


class OptionsSnapshotStore:
    def __init__(self, db_url: Optional[str] = None, readonly: bool = False) -> None:
        if db_url is None:
            db_url, reason = resolve_options_snapshot_database_url()
            if db_url is None:
                raise RuntimeError(reason)
        if readonly:
            from db_config import create_readonly_db_engine

            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    # -- snapshots ------------------------------------------------------------
    def write_snapshot(self, meta: Mapping[str, Any], quotes: Sequence[Mapping[str, Any]]) -> Optional[int]:
        """Save one session's chain. Returns its id, or None when that
        (underlying, session) already has one (which is left unchanged)."""
        with session_scope(self.Session) as session:
            exists = session.query(OptionSnapshot.id).filter_by(
                underlying=meta["underlying"], session_date=meta["session_date"]).first()
            if exists is not None:
                return None
            head = OptionSnapshot(**_clean(OptionSnapshot, meta))
            session.add(head)
            session.flush()
            session.add_all(OptionQuote(snapshot_id=head.id, **_clean(OptionQuote, q)) for q in quotes)
            self._set_run(session, meta["session_date"], RECORDER, PHASE_SNAPSHOT, OUTCOME_STORED, None)
            return int(head.id)

    def get_snapshot(self, underlying: str, session_date: date) -> Optional[Dict[str, Any]]:
        with session_scope(self.Session) as session:
            head = session.query(OptionSnapshot).filter_by(
                underlying=underlying, session_date=session_date).first()
            if head is None:
                return None
            out = _as_dict(head)
            out["quotes"] = [_as_dict(q) for q in session.query(OptionQuote).filter_by(
                snapshot_id=head.id).order_by(OptionQuote.id)]
            return out

    @staticmethod
    def _set_run(session: Any, session_date: date, arm: str, phase: str, outcome: str,
                 reason: Optional[str]) -> bool:
        """Insert the outcome, or replace one that is still ``rejected``."""
        reason = None if reason is None else str(reason)[:128]
        row = session.query(OptionShadowRun).filter_by(
            session_date=session_date, arm=arm, phase=phase).first()
        if row is None:
            session.add(OptionShadowRun(
                session_date=session_date, arm=arm, phase=phase, outcome=outcome, reason=reason))
            return True
        if row.outcome != OUTCOME_REJECTED:
            return False
        row.outcome, row.reason = outcome, reason
        return True

    def note_rejected_snapshot(self, session_date: date, reason: str) -> None:
        """The latest reason today's chain was not accepted; it is retried."""
        with session_scope(self.Session) as session:
            self._set_run(session, session_date, RECORDER, PHASE_SNAPSHOT, OUTCOME_REJECTED, reason)

    def record_missed(self, session_date: date, arm: str, phase: str, reason: str) -> bool:
        """A session that can no longer be recorded or decided. Never replaces
        a decision."""
        with session_scope(self.Session) as session:
            return self._set_run(session, session_date, arm, phase, OUTCOME_MISSED, reason)

    def snapshot_sessions(self, underlying: str) -> List[date]:
        with session_scope(self.Session) as session:
            rows = session.query(OptionSnapshot.session_date).filter_by(
                underlying=underlying).order_by(OptionSnapshot.session_date)
            return [r[0] for r in rows]

    # -- closes ---------------------------------------------------------------
    def write_close(self, underlying: str, session_date: date, close: float,
                    captured_at: datetime, source: str) -> bool:
        value = _number(close)
        if value is None or value <= 0:
            return False
        with session_scope(self.Session) as session:
            if session.query(OptionUnderlyingClose.id).filter_by(
                    underlying=underlying, session_date=session_date).first() is not None:
                return False
            session.add(OptionUnderlyingClose(
                underlying=underlying, session_date=session_date, close=value,
                captured_at=_naive_utc(captured_at), source=source))
            return True

    def get_close(self, underlying: str, session_date: date) -> Optional[float]:
        with session_scope(self.Session) as session:
            row = session.query(OptionUnderlyingClose).filter_by(
                underlying=underlying, session_date=session_date).first()
            return None if row is None else float(row.close)

    # -- short rate -----------------------------------------------------------
    def write_rate(self, session_date: date, rate_date: date, rate: float,
                   captured_at: datetime, source: str) -> bool:
        value = _number(rate)
        if value is None or rate_date >= session_date:
            return False
        with session_scope(self.Session) as session:
            if session.get(OptionShortRate, session_date) is not None:
                return False
            session.add(OptionShortRate(session_date=session_date, rate_date=rate_date, rate=value,
                                        captured_at=_naive_utc(captured_at), source=source))
            return True

    def has_rate(self, session_date: date) -> bool:
        with session_scope(self.Session) as session:
            return session.get(OptionShortRate, session_date) is not None

    def rate_for(self, session_date: date, max_age_days: int) -> Optional[Tuple[date, float]]:
        """``(rate_date, annual rate)``: the newest rate captured for this
        session or an earlier one, published at most ``max_age_days`` before it."""
        with session_scope(self.Session) as session:
            row = session.query(OptionShortRate).filter(
                OptionShortRate.session_date <= session_date,
                OptionShortRate.rate_date >= session_date - timedelta(days=max_age_days),
            ).order_by(OptionShortRate.session_date.desc()).first()
            return None if row is None else (row.rate_date, float(row.rate))

    # -- shadow book ----------------------------------------------------------
    def trades(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        with session_scope(self.Session) as session:
            query = session.query(OptionShadowTrade)
            if status is not None:
                query = query.filter_by(status=status)
            return [_as_dict(t) for t in query.order_by(OptionShadowTrade.id)]

    def runs(self) -> List[Dict[str, Any]]:
        with session_scope(self.Session) as session:
            return [_as_dict(r) for r in session.query(OptionShadowRun).order_by(OptionShadowRun.id)]

    def has_run(self, session_date: date, arm: str, phase: str) -> bool:
        with session_scope(self.Session) as session:
            return session.query(OptionShadowRun.id).filter_by(
                session_date=session_date, arm=arm, phase=phase).first() is not None

    def record_decision(self, session_date: date, arm: str, phase: str, outcome: str,
                        reason: Optional[str] = None, *, trade: Optional[Mapping[str, Any]] = None,
                        close_id: Optional[int] = None,
                        fields: Optional[Mapping[str, Any]] = None) -> bool:
        """One decision and its effect in one transaction: ``trade`` opens a
        row, ``close_id`` + ``fields`` records an open one's exit. False
        (nothing written) when the decision was already recorded, the arm
        already has an open trade, or the trade to exit is not open."""
        with session_scope(self.Session) as session:
            if session.query(OptionShadowRun.id).filter_by(
                    session_date=session_date, arm=arm, phase=phase).first() is not None:
                return False
            if trade is not None:
                if session.query(OptionShadowTrade.id).filter_by(arm=arm, status=STATUS_OPEN).first():
                    return False
                session.add(OptionShadowTrade(
                    status=STATUS_OPEN, **_clean(OptionShadowTrade, trade)))
            if close_id is not None and not self._exit(session, close_id, fields or {}):
                return False
            session.add(OptionShadowRun(
                session_date=session_date, arm=arm, phase=phase, outcome=outcome,
                reason=None if reason is None else str(reason)[:128]))
            return True

    @staticmethod
    def _exit(session: Any, trade_id: int, fields: Mapping[str, Any]) -> bool:
        if FINAL_COLUMNS & set(fields):
            raise ValueError("an exit carries no P&L, dividends or financing")
        values = _clean(OptionShadowTrade, fields)
        values.update(status=STATUS_EXITED, pending_reason=None)
        return session.query(OptionShadowTrade).filter_by(
            id=trade_id, status=STATUS_OPEN).update(values) == 1

    def record_exit(self, trade_id: int, fields: Mapping[str, Any]) -> bool:
        """``open`` -> ``exited``; the exit cannot change afterwards."""
        with session_scope(self.Session) as session:
            return self._exit(session, trade_id, fields)

    def finalize_trade(self, trade_id: int, fields: Mapping[str, Any]) -> bool:
        """``exited`` -> ``closed`` with exactly ``FINAL_COLUMNS``."""
        if set(fields) != FINAL_COLUMNS:
            raise ValueError("finalize_trade takes exactly FINAL_COLUMNS")
        values = _clean(OptionShadowTrade, fields)
        if any(v is None for v in values.values()):
            raise ValueError("a final value is missing or non-finite")
        values.update(status=STATUS_CLOSED, pending_reason=None)
        with session_scope(self.Session) as session:
            return session.query(OptionShadowTrade).filter_by(
                id=trade_id, status=STATUS_EXITED).update(values) == 1

    def set_pending(self, trade_id: int, reason: str) -> None:
        """Why a trade that is not closed is waiting. Cleared by the next step."""
        with session_scope(self.Session) as session:
            session.query(OptionShadowTrade).filter(
                OptionShadowTrade.id == trade_id,
                OptionShadowTrade.status.in_((STATUS_OPEN, STATUS_EXITED)),
            ).update({"pending_reason": str(reason)[:64]})
