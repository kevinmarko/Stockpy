"""Durable daily panel of RAW per-module signal scores (point-in-time).

Why this exists (``.claude/dynamic_signal_weights_implementation_plan.md`` §0):
the dynamic signal-weight scheme measures each module's live information
coefficient (IC) -- its daily cross-sectional rank correlation with the forward
h-day return. That needs each module's score per symbol per day for at least
``DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS + DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS``
trading days, but rotated state snapshots are kept only
``SNAPSHOT_HISTORY_DAYS`` (30). This table keeps them.

Table ``signal_module_scores_daily``:
``(trading_date, symbol, module, raw_score, run_id, written_at)``, unique on
``(trading_date, symbol, module)``.

* ``raw_score`` is the module's own ``SignalOutput.score`` in ``[-1, 1]``,
  BEFORE any weight -- so the IC never depends on the weights in force.
* One row per (ET trading day, symbol, module): the FIRST write of a day wins
  (``INSERT OR IGNORE`` semantics, done portably). Later cycles the same day
  do not overwrite it, so a day's row is the earliest score of that session --
  computed from data available before that session's close, which is where the
  forward return is measured from (no lookahead).
* Only finite scores are stored; an unmeasured score is no row, never a 0.0
  (CONSTRAINT #4).

Writers: ``pipeline/production_steps.py::StrategyEvalStep`` (synthetic and
per-ticker-fallback cycles write nothing) and the one-time
``scripts/backfill_signal_score_panel.py``. Reader:
``signals/dynamic_weights.py``.

Resolved through ``db_config.py`` like every other store (never a bare-literal
path). Read methods degrade to an empty frame on any DB error (CONSTRAINT #6);
the write method raises so its caller decides (the pipeline wraps it).
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, timezone
from typing import Any, Iterable, List, Optional, Tuple

import pandas as pd
from sqlalchemy import Column, DateTime, Float, Integer, String, UniqueConstraint
from sqlalchemy.orm import declarative_base, sessionmaker

from db_config import create_db_engine, resolve_database_url, session_scope

logger = logging.getLogger(__name__)

Base = declarative_base()

PANEL_COLUMNS = ["trading_date", "symbol", "module", "raw_score"]


class SignalModuleScoreDaily(Base):
    __tablename__ = "signal_module_scores_daily"
    __table_args__ = (
        UniqueConstraint("trading_date", "symbol", "module", name="uq_signal_module_scores_daily"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    trading_date = Column(String(10), nullable=False, index=True)  # ET session date, YYYY-MM-DD
    symbol = Column(String(32), nullable=False, index=True)
    module = Column(String(64), nullable=False, index=True)
    raw_score = Column(Float, nullable=False)
    run_id = Column(String(128), nullable=True)
    written_at = Column(DateTime, nullable=False)


def _finite(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _date_str(value: Any) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return pd.Timestamp(value).date().isoformat()


class SignalScorePanelStore:
    """Append-only (first-write-wins per day) store for the raw score panel."""

    def __init__(self, db_url: Optional[str] = None, *, readonly: bool = False) -> None:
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
    def write_day(
        self,
        trading_date: Any,
        rows: Iterable[Tuple[str, str, Any]],
        *,
        run_id: Optional[str] = None,
    ) -> int:
        """Insert ``(symbol, module, raw_score)`` rows for ``trading_date``.

        Rows whose (date, symbol, module) already exist are skipped (the
        first write of a day wins); non-finite scores are skipped. Returns the
        number of rows inserted. Raises on a DB error (callers wrap it).
        """
        if self._readonly:
            raise RuntimeError("SignalScorePanelStore is read-only; cannot write.")
        day = _date_str(trading_date)
        clean: dict = {}
        for symbol, module, score in rows:
            f = _finite(score)
            sym = str(symbol or "").strip().upper()
            mod = str(module or "").strip()
            if f is None or not sym or not mod:
                continue
            clean.setdefault((sym, mod), f)
        if not clean:
            return 0
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        with session_scope(self.Session) as session:
            existing = {
                (s, m)
                for s, m in session.query(
                    SignalModuleScoreDaily.symbol, SignalModuleScoreDaily.module
                ).filter(SignalModuleScoreDaily.trading_date == day).all()
            }
            new = [
                SignalModuleScoreDaily(
                    trading_date=day, symbol=s, module=m, raw_score=v,
                    run_id=(str(run_id)[:128] if run_id else None), written_at=now,
                )
                for (s, m), v in clean.items()
                if (s, m) not in existing
            ]
            session.add_all(new)
        return len(new)

    # -- reads ----------------------------------------------------------------
    def has_day(self, trading_date: Any) -> bool:
        """True when any row exists for ``trading_date``. False on error."""
        try:
            session = self.Session()
            try:
                return session.query(SignalModuleScoreDaily.id).filter(
                    SignalModuleScoreDaily.trading_date == _date_str(trading_date)
                ).first() is not None
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001 -- dead-letter read
            logger.warning("SignalScorePanelStore.has_day: %s", exc)
            return False

    def read_panel(
        self,
        start: Any = None,
        end: Any = None,
        modules: Optional[List[str]] = None,
        *,
        raise_on_error: bool = False,
    ) -> pd.DataFrame:
        """Long frame ``[trading_date (Timestamp), symbol, module, raw_score]``.

        Empty frame on any read error unless ``raise_on_error`` (the dynamic
        weight engine passes True so a broken store is reported as an
        evidence failure, not as "no data").
        """
        try:
            session = self.Session()
            try:
                q = session.query(
                    SignalModuleScoreDaily.trading_date,
                    SignalModuleScoreDaily.symbol,
                    SignalModuleScoreDaily.module,
                    SignalModuleScoreDaily.raw_score,
                )
                if start is not None:
                    q = q.filter(SignalModuleScoreDaily.trading_date >= _date_str(start))
                if end is not None:
                    q = q.filter(SignalModuleScoreDaily.trading_date <= _date_str(end))
                if modules:
                    q = q.filter(SignalModuleScoreDaily.module.in_(list(modules)))
                rows = q.all()
            finally:
                session.close()
        except Exception as exc:  # noqa: BLE001
            if raise_on_error:
                raise
            logger.warning("SignalScorePanelStore.read_panel: %s", exc)
            return pd.DataFrame(columns=PANEL_COLUMNS)
        if not rows:
            return pd.DataFrame(columns=PANEL_COLUMNS)
        df = pd.DataFrame(rows, columns=PANEL_COLUMNS)
        df["trading_date"] = pd.to_datetime(df["trading_date"])
        return df
