"""Durable log of every BUY / SELL / HOLD call the advisory engine makes.

Why this exists (``.claude/advice_scorecard_implementation_plan.md``): nothing
scored the advice shown to the operator. The paper pipeline's trades measure its
own entries and exits, and the Calibration screen's tracking covers only BUYs
logged by hand. This table keeps each call as it was made, and a fill job later
writes what the stock and SPY did 5, 20 and 60 sessions on.

Table ``advice_calls``, unique on ``(session_date, symbol, action)``, first
write wins: a call is stored the first time it is made for a session and is never
edited afterwards, so it can't be improved in hindsight. A name that flips from
HOLD to BUY during a session has one row for each, because both were shown.

* ``session_date`` is the first NYSE session whose CLOSE comes after the call
  (:func:`base_session_date`), so the measured window never starts before the
  advice existed: a call made after today's close is measured from tomorrow's.
* ``action`` is the stored action. ``headline`` is the wording shown beside it
  (``shared/advice_label.py``), kept so "BUY" and "Watch only: not proven" calls
  can be told apart. Both kinds are scored: that is how a BUY can earn proof.
* ``is_held`` NULL = the account could not be read that cycle (never a guess).
* Outcome columns stay NULL until measured. ``apply_fills`` writes
  COALESCE(existing, new): a stored value is never replaced, and None/NaN never
  writes (CONSTRAINT #4).
* ``settings_hash`` points at ``advice_settings``, one row per distinct set of
  non-secret settings (:func:`settings_fingerprint`).

Both tables are new and nothing existing is altered, so undoing this is dropping
them (``docs/RUNBOOK.md``, "Advice scorecard"). Rows are kept for good: the
snapshot history's 30-day pruning only touches files.

Resolved through ``db_config.py`` like every other store. Writes raise so the
caller decides; reads degrade to an empty frame unless ``strict``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy import Boolean, Column, DateTime, Float, Integer, String, Text, UniqueConstraint, bindparam, func, update
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

HORIZONS: Tuple[int, ...] = (5, 20, 60)
ACTIONS: Tuple[str, ...] = ("BUY", "SELL", "HOLD")
FWD_COLUMNS = [f"fwd_ret_{h}d" for h in HORIZONS]
SPY_COLUMNS = [f"spy_ret_{h}d" for h in HORIZONS]
OUTCOME_COLUMNS = [*FWD_COLUMNS, *SPY_COLUMNS]
STATUS_PENDING = "pending"

_ET = ZoneInfo("America/New_York")
_RATIONALE_MAX = 1000
_UPDATE_CHUNK = 2000


class AdviceCallRow(Base):
    __tablename__ = "advice_calls"
    __table_args__ = (
        UniqueConstraint("session_date", "symbol", "action", name="uq_advice_calls_session_symbol_action"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_date = Column(String(10), nullable=False, index=True)  # ET, see module docstring
    decided_at = Column(DateTime, nullable=False)  # naive UTC
    cycle_id = Column(String(64), nullable=True)
    symbol = Column(String(32), nullable=False, index=True)
    action = Column(String(8), nullable=False)
    headline = Column(String(48), nullable=True)
    evidence_status = Column(String(16), nullable=True)
    conviction = Column(Float, nullable=True)
    position_pct = Column(Float, nullable=True)
    exit_pct = Column(Float, nullable=True)
    is_held = Column(Boolean, nullable=True)
    price = Column(Float, nullable=True)
    price_source = Column(String(16), nullable=True)
    score = Column(Float, nullable=True)
    forecast_30d_pct = Column(Float, nullable=True)
    strategy = Column(String(160), nullable=True)
    rationale = Column(Text, nullable=True)
    score_components_json = Column(Text, nullable=True)
    data_quality = Column(String(16), nullable=True)
    market_regime = Column(String(32), nullable=True)
    code_version = Column(String(64), nullable=True)
    settings_hash = Column(String(16), nullable=True)
    fwd_ret_5d = Column(Float, nullable=True)
    fwd_ret_20d = Column(Float, nullable=True)
    fwd_ret_60d = Column(Float, nullable=True)
    spy_ret_5d = Column(Float, nullable=True)
    spy_ret_20d = Column(Float, nullable=True)
    spy_ret_60d = Column(Float, nullable=True)
    fill_status = Column(String(16), nullable=True)
    filled_at = Column(DateTime, nullable=True)


class AdviceSettingsRow(Base):
    __tablename__ = "advice_settings"

    settings_hash = Column(String(16), primary_key=True)
    settings_json = Column(Text, nullable=False)
    first_seen = Column(DateTime, nullable=False)


#: What the scorecard needs (no rationale / JSON blobs, so a year stays light).
SCORE_COLUMNS = ["id", "session_date", "symbol", "action", "headline", "evidence_status", "is_held", "price",
                 *OUTCOME_COLUMNS, "fill_status", "filled_at"]
PENDING_COLUMNS = ["id", "session_date", "symbol", *OUTCOME_COLUMNS, "fill_status"]

_STRING_LIMITS = {
    "cycle_id": 64, "headline": 48, "evidence_status": 16, "price_source": 16, "strategy": 160,
    "rationale": _RATIONALE_MAX, "data_quality": 16, "market_regime": 32, "code_version": 64, "settings_hash": 16,
}
_FLOAT_FIELDS = ("conviction", "position_pct", "exit_pct", "price", "score", "forecast_30d_pct")


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo is not None else dt


def base_session_date(now_utc: datetime) -> Optional[date]:
    """The first NYSE session whose close is still ahead at ``now_utc`` (a naive
    datetime is read as UTC; half days close at 13:00 ET). None when the holiday
    calendar is unavailable: the call is then not logged, never mis-dated."""
    from shared.market_hours import is_nyse_trading_day, nyse_early_close, nyse_session_after

    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_et = now_utc.astimezone(_ET)
    day = now_et.date()
    trading = is_nyse_trading_day(day)
    if trading is None:
        return None
    close_hour = 13 if nyse_early_close(day) else 16
    if trading and now_et.hour < close_hour:
        return day
    return nyse_session_after(day, 1)


# Anything that could identify a person, an account, a machine or a service, on
# top of leaving out every SECRET_KEYS member.
_PRIVATE_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASS|TOPIC|URL|EMAIL|SMTP|USER|ACCOUNT|PATH|DIR|HOST|DSN|WEBHOOK|LOGIN|CREDENTIAL|WATCHLIST")


def settings_fingerprint(settings_obj: Any, extra: Optional[Mapping[str, Any]] = None) -> Tuple[str, str]:
    """``(hash, json)`` of the non-secret settings in force. Only names on the
    ``shared.env_io.ALLOWED_KEYS`` allowlist are read, minus ``SECRET_KEYS`` and
    any name matching ``_PRIVATE_NAME``. ``extra`` adds non-settings constants."""
    from shared.env_io import ALLOWED_KEYS, SECRET_KEYS

    secret = set(SECRET_KEYS)
    values = {
        name: getattr(settings_obj, name)
        for name in ALLOWED_KEYS
        if name not in secret and not _PRIVATE_NAME.search(name) and hasattr(settings_obj, name)
    }
    payload = json.dumps({"settings": values, **dict(extra or {})}, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16], payload


class AdviceCallStore:
    """First-write-wins log of advisory calls plus their measured outcomes."""

    def __init__(self, db_url: Optional[str] = None, readonly: bool = False) -> None:
        db_url = db_url or resolve_database_url()
        self._readonly = readonly
        if readonly:
            from db_config import create_readonly_db_engine

            self.engine = create_readonly_db_engine(db_url)
        else:
            self.engine = create_db_engine(db_url)
            Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    # -- writes ---------------------------------------------------------------
    def record_calls(
        self,
        calls: Iterable[Mapping[str, Any]],
        *,
        session_date: date,
        decided_at: datetime,
        settings_row: Optional[Tuple[str, str]] = None,
    ) -> int:
        """Insert the calls not yet logged for ``session_date``; returns how many.
        Each mapping needs ``symbol`` and ``action``; other keys are
        :class:`AdviceCallRow` columns. ``settings_row`` is
        :func:`settings_fingerprint`'s pair. One transaction. Raises on a DB error."""
        if self._readonly:
            raise RuntimeError("AdviceCallStore is read-only; cannot write.")
        day = session_date.isoformat()
        at = _naive_utc(decided_at)
        with session_scope(self.Session) as session:
            seen = {
                (s, a) for s, a in session.query(AdviceCallRow.symbol, AdviceCallRow.action).filter(
                    AdviceCallRow.session_date == day)
            }
            new: List[AdviceCallRow] = []
            for call in calls:
                symbol = str(call.get("symbol") or "").strip().upper()[:32]
                action = str(call.get("action") or "").strip().upper()
                if not symbol or action not in ACTIONS or (symbol, action) in seen:
                    continue
                seen.add((symbol, action))
                values: Dict[str, Any] = {name: _finite(call.get(name)) for name in _FLOAT_FIELDS}
                for name, limit in _STRING_LIMITS.items():
                    raw = call.get(name)
                    values[name] = None if raw is None or raw == "" else str(raw)[:limit]
                held = call.get("is_held")
                components = call.get("score_components")
                new.append(AdviceCallRow(
                    session_date=day, decided_at=at, symbol=symbol, action=action,
                    is_held=held if isinstance(held, bool) else None,
                    score_components_json=(
                        json.dumps({str(k): _finite(v) for k, v in components.items()}, sort_keys=True)
                        if isinstance(components, Mapping) and components else None
                    ),
                    **values,
                ))
            if not new:
                return 0
            if settings_row is not None and session.get(AdviceSettingsRow, settings_row[0]) is None:
                session.add(AdviceSettingsRow(
                    settings_hash=settings_row[0], settings_json=settings_row[1], first_seen=at))
            session.add_all(new)
        return len(new)

    def apply_fills(self, fills: Iterable[Mapping[str, Any]], *, filled_at: datetime) -> int:
        """Write measured outcomes. Each fill has ``id``, ``fill_status`` and any
        of :data:`OUTCOME_COLUMNS`. COALESCE(existing, new) per column. One
        transaction per chunk. Returns rows written."""
        if self._readonly:
            raise RuntimeError("AdviceCallStore is read-only; cannot write.")
        at = _naive_utc(filled_at)
        params = [
            {"b_id": int(f["id"]), "b_status": str(f["fill_status"])[:16], "b_at": at,
             **{f"b_{c}": _finite(f.get(c)) for c in OUTCOME_COLUMNS}}
            for f in fills
        ]
        if not params:
            return 0
        table = AdviceCallRow.__table__
        stmt = update(table).where(table.c.id == bindparam("b_id")).values(
            fill_status=bindparam("b_status"), filled_at=bindparam("b_at"),
            **{c: func.coalesce(table.c[c], bindparam(f"b_{c}", type_=Float)) for c in OUTCOME_COLUMNS},
        )
        for i in range(0, len(params), _UPDATE_CHUNK):
            with self.engine.begin() as conn:
                conn.execute(stmt, params[i:i + _UPDATE_CHUNK])
        return len(params)

    # -- reads ----------------------------------------------------------------
    def _read(self, columns: List[str], *filters: Any, strict: bool = False) -> pd.DataFrame:
        try:
            session = self.Session()
            try:
                q = session.query(*[getattr(AdviceCallRow, c) for c in columns]).filter(*filters)
                rows = [tuple(r) for r in q.order_by(AdviceCallRow.id).all()]
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 -- dead-letter read (CONSTRAINT #6)
            if strict:
                raise
            logger.warning("AdviceCallStore read failed: %s", exc)
            rows = []
        return pd.DataFrame(rows, columns=columns)

    def score_frame(self, *, strict: bool = False) -> pd.DataFrame:
        """Every logged call with its outcomes (:data:`SCORE_COLUMNS`). ``strict``
        raises on a DB error, so "unreadable" never looks like "empty"."""
        return self._read(SCORE_COLUMNS, strict=strict)

    def pending_fills(self) -> pd.DataFrame:
        """Calls whose outcomes are not final yet (:data:`PENDING_COLUMNS`)."""
        return self._read(
            PENDING_COLUMNS,
            (AdviceCallRow.fill_status.is_(None)) | (AdviceCallRow.fill_status == STATUS_PENDING),
        )
