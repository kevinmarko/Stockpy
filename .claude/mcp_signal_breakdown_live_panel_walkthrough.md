# MCP `get_signal_breakdown` reads the live score panel (2026-11-23)

**Problem:** the discovery scan's cross-reference returned "No signals found"
for all 25 candidates and for large caps like MSFT, JPM and META. The MCP
server reads the correct live DB (`~/.stockpy_local/quant_platform.db`), but
`get_signal_breakdown` queried `DailySignals`, which has 0 rows because the
live pipeline never writes it.

**Fix (`investyo_mcp_server.py`):**
- New `_panel_signal_breakdown()` reads the latest trading day's rows for the
  symbol from `signal_module_scores_daily` and renders each module's raw
  score in [-1, 1], with its `SIGNAL_WEIGHTS` entry beside it when one is
  configured. No composite and no weight-multiplied number (CONSTRAINT #4).
  Non-finite scores are skipped. The signal-tree widget payload uses the same
  values.
- `get_signal_breakdown` uses the panel first, then falls back to
  `DailySignals`. A missing `DailySignals` table now yields the "not scored"
  message instead of `no such table`. A missing DB file still reports
  "not found".
- `_NO_DAILY_SIGNALS_MESSAGE` now says the live pipeline has not scored the
  symbol (not in the universe yet, or no cycle yet).

**Tests:** `tests/test_investyo_mcp_server.py::TestGetSignalBreakdownFromLivePanel`
seeds through the real `SignalScorePanelStore`:
- latest-day rendering;
- old-day, NaN and other-symbol isolation;
- no invented weight or composite;
- the panel wins over `DailySignals`;
- "not scored" with no legacy table.

**Live check:** JPM renders 18 module scores for 2026-11-23. NVDA (not in the
universe) gets "not scored".

**Docs:** `docs/known_issues/daily_signals_missing_table.md` update, and the
`agentic-discovery` skill (both mirrors).

**Takes effect** the next time the MCP server process starts.
