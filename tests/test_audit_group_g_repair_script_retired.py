"""w004: scripts/repair_forecast_errors_horizon.py is retired.

It opened a literal ~/.stockpy_local DB, built a write-mode HistoricalStore and
called get_bars (a fetch that can write price_bars, even in a dry run), and under
--apply rewrote actuals from today's re-adjusted bars while ignoring
``unscorable_reason`` -- undoing rescore_forecast_ledger.py's origin-scale scores.
``score_pending_forecasts.py`` (pending rows) and ``rescore_forecast_ledger.py``
(scored rows) apply the tracker's own rule, read-only for bars, so the script is
archived under ``legacy/scripts/`` and must not come back under ``scripts/``.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
NAME = "repair_forecast_errors_horizon.py"


def test_repair_script_is_not_in_active_scripts():
    assert not (REPO / "scripts" / NAME).exists()


def test_repair_script_is_archived_and_recorded():
    assert (REPO / "legacy" / "scripts" / NAME).is_file()
    assert NAME in (REPO / "legacy" / "README.md").read_text(encoding="utf-8")


def test_superseding_scripts_exist_and_do_not_fetch_bars():
    for name in ("rescore_forecast_ledger.py", "score_pending_forecasts.py"):
        assert (REPO / "scripts" / name).is_file()
    src = (REPO / "scripts" / "rescore_forecast_ledger.py").read_text(encoding="utf-8")
    assert "HistoricalStore.read_stored_bars" in src
