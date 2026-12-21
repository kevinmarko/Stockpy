"""data/bars_window.py -- the calendar-day window of daily bars a cycle serves.
==============================================================================

One rule for "how much bar history does a cycle read", shared by the pipeline
(``DataEngine.fetch_technical_raw_cached``), the advisory path
(``pipeline.advisory_inputs.advisory_bars_lookback_days``) and every other
reader that used to pass ``settings.BARS_BACKFILL_DAYS`` straight through.

Why a floor
-----------
``BARS_BACKFILL_DAYS`` is a CALENDAR-day window when it is served from the
store (``HistoricalStore._read_from_db``: ``date >= now - N days``). The
cross-sectional momentum rank (Jegadeesh-Titman 12-1m, three copies:
``main_orchestrator.compute_xsec_momentum_ranks``,
``pipeline.production_steps._compute_xsec_momentum`` and
``pipeline.advisory_inputs.build_context_extras``) needs
:data:`XSEC_REQUIRED_BARS` = 252 + 22 + 1 = 275 closes. A 400-calendar-day
window holds 274 or 275 trading days, depending on where weekends and holidays
fall at its start and on whether today's bar exists yet. On Mondays before the
open it held 274, so momentum vanished for nearly every symbol, ratings
flipped, and they flipped back after the open. That happened on 2026-12-07,
12-14 and 12-21, and it was the source of the 63-alert burst
(docs/known_issues/xsec_momentum_short_bar_window_2026_12.md).

:data:`MIN_SERVING_LOOKBACK_DAYS` (450 calendar days, 307-312 NYSE
sessions depending on the date) keeps every 275-bar consumer clear of that
edge whatever the setting says. It was already the advisory path's floor (``_MIN_BARS_LOOKBACK_DAYS``,
from scoring-parity reason G); the pipeline now honours it too, so the two
paths serve the same window again.

The floor bounds only the window READ from the store. ``BARS_BACKFILL_DAYS``
keeps its other meaning, the number of BARS a cold-start or re-backfill asks
the provider for (``HistoricalStore._get_bars_db_path``), so the FMP cost of a
backfill is unchanged. Serving a longer window from the database costs no
network.

Stdlib + ``settings`` only; never raises.
"""
from __future__ import annotations

from typing import Optional

#: The 12-1m momentum formula's minimum history: 252-day lookback + 22-day
#: skip + 1 (``_compute_xsec_momentum``'s ``required``).
XSEC_REQUIRED_BARS = 252 + 22 + 1

#: Calendar days a cycle always serves at least (307-312 NYSE sessions, a
#: margin of at least 32 over :data:`XSEC_REQUIRED_BARS`).
MIN_SERVING_LOOKBACK_DAYS = 450


def serving_lookback_days(configured: Optional[int] = None) -> int:
    """Calendar days of daily bars to serve: ``max(MIN_SERVING_LOOKBACK_DAYS,
    configured)``, where ``configured`` defaults to ``settings.BARS_BACKFILL_DAYS``.

    An unreadable or non-numeric setting serves the floor. Never raises.
    """
    if configured is None:
        try:
            from settings import settings

            configured = int(settings.BARS_BACKFILL_DAYS)
        except (TypeError, ValueError, AttributeError, ImportError):
            configured = 0
    try:
        value = int(configured)
    except (TypeError, ValueError):
        value = 0
    return max(MIN_SERVING_LOOKBACK_DAYS, value)
