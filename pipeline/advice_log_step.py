"""Saves the cycle's BUY / SELL / HOLD calls to the advice log.

The record side of the advice scorecard (``data/advice_call_store.py`` has the
table and its rules; ``scripts/fill_advice_outcomes.py`` fills what happened
next). It runs after every trading step and changes none of their inputs: it
reads ``ctx.recommendations`` and writes one table, nothing else.

Not logged: a synthetic, abandoned or dry-run cycle; a cycle whose advisory
overlay did not complete; and a call that is not a measurement (the engine's
no-data HOLD, see ``production_steps._advisory_readings``), because "HOLD, I had
no data" is not advice that can be right or wrong.
"""
from __future__ import annotations

import functools
import logging
import math
import subprocess  # nosec B404 -- one fixed, bounded `git describe`
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional

from pipeline.base import PipelineStep
from pipeline.cycle_abandon import should_persist
from settings import settings

if TYPE_CHECKING:
    from pipeline.context import RunContext

logger = logging.getLogger("ProductionPipeline")

_REPO_ROOT = Path(__file__).resolve().parent.parent


@functools.lru_cache(maxsize=1)
def running_code_version() -> Optional[str]:
    """The checkout's commit ("-dirty" with uncommitted edits), read once per
    process because the running code does not change until a restart. None when
    this is not a git checkout or git is unavailable (never a guess)."""
    try:
        out = subprocess.run(  # nosec B603 B607 -- fixed argv, no user input
            ["git", "-C", str(_REPO_ROOT), "describe", "--always", "--dirty", "--abbrev=12", "--exclude=*"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except Exception as exc:  # noqa: BLE001 -- provenance is best effort
        logger.warning("Advice log: code version unavailable: %s", exc)
        return None
    return (out.stdout.strip() or None) if out.returncode == 0 else None


def _held(symbol: str, main: Optional[Mapping[str, Any]], agentic: Optional[Mapping[str, Any]]) -> Optional[bool]:
    """Held in the main or the Agentic account; None when the main account could
    not be read this cycle (unknown is not "not held")."""
    if symbol in (agentic or {}) or getattr((main or {}).get(symbol), "shares", 0):
        return True
    return None if main is None else False


def _call_row(rec: Any, *, is_held: Optional[bool], regime: Optional[str], cycle_id: Optional[str],
              settings_hash: str) -> Dict[str, Any]:
    price = getattr(rec, "evaluated_price", None)
    forecast = getattr(rec, "forecast", None)
    forecast_pct = None
    if price and forecast is not None and math.isfinite(price) and price > 0 and math.isfinite(forecast):
        forecast_pct = forecast / price - 1.0
    return {
        "symbol": rec.symbol,
        "action": rec.action,
        "headline": getattr(rec, "headline", None),
        "evidence_status": getattr(rec, "evidence_status", None),
        "conviction": rec.conviction,
        "position_pct": rec.suggested_position_pct,
        "exit_pct": getattr(rec, "suggested_exit_pct", None),
        "is_held": is_held,
        "price": price,
        "price_source": getattr(rec, "price_source", None),
        "score": (getattr(rec, "key_indicators", None) or {}).get("score"),
        "forecast_30d_pct": forecast_pct,
        "strategy": rec.strategy,
        "rationale": rec.rationale,
        "score_components": getattr(rec, "score_components", None),
        "data_quality": getattr(rec, "data_quality", None),
        "market_regime": regime,
        "cycle_id": cycle_id,
        "code_version": running_code_version(),
        "settings_hash": settings_hash,
    }


class AdviceLogStep(PipelineStep):
    """Records this cycle's calls (module docstring). Never raises."""

    name = "advice_log"

    def run(self, ctx: "RunContext") -> None:
        if not getattr(settings, "ADVICE_LOG_ENABLED", True):
            return
        if not should_persist(ctx) or ctx.force_account:
            logger.info("Advice log skipped: synthetic, abandoned or dry-run cycle.")
            return
        if not ctx.context_extras.get("advisory_overlay_ok"):
            logger.info("Advice log skipped: the advisory overlay did not complete.")
            return
        try:
            self._record(ctx)
        except Exception as exc:  # noqa: BLE001 - never crash the cycle
            logger.error("Advice log failed: %s", exc)

    @staticmethod
    def _record(ctx: "RunContext") -> None:
        from data.advice_call_store import AdviceCallStore, base_session_date, settings_fingerprint
        from engine.advisory import CONFIG
        from pipeline.production_steps import _advisory_readings

        # The write time, not the cycle's start: a cycle that began before the
        # close and finished after it is measured from the next close.
        now = datetime.now(timezone.utc)
        session = base_session_date(now)
        if session is None:
            logger.warning("Advice log skipped: the NYSE calendar is unavailable, so the calls cannot be dated.")
            return
        readings = _advisory_readings(ctx.recommendations)
        measured: List[Any] = [
            rec for rec in ctx.recommendations if readings.get(str(rec.symbol).strip().upper()) is not None
        ]
        if not measured:
            return
        fingerprint = settings_fingerprint(settings, {"advisory": dict(CONFIG)})
        main = ctx.context_extras.get("robinhood_positions")
        agentic = ctx.context_extras.get("agentic_positions")
        cycle_id = ctx.started_at.isoformat() if ctx.started_at else None
        rows = [
            _call_row(
                rec,
                is_held=_held(str(rec.symbol).strip().upper(), main, agentic),
                regime=getattr(ctx.macro_dto, "market_regime", None),
                cycle_id=cycle_id,
                settings_hash=fingerprint[0],
            )
            for rec in measured
        ]
        if not should_persist(ctx):
            return
        written = AdviceCallStore().record_calls(
            rows, session_date=session, decided_at=now, settings_row=fingerprint)
        ctx.context_extras["advice_calls_logged"] = written
        if written:
            logger.info("Advice log: %d new call(s) saved for session %s.", written, session)
