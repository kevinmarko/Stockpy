# Walkthrough: Kelly sample pace/ETA (F5) and module sleeve vs IC cross-check (F6)

Branch `paper-kelly-eta-and-sleeve-ic-crosscheck`. Plan:
`.claude/paper_kelly_eta_and_sleeve_ic_crosscheck_implementation_plan.md`.
Read-only measurement. No change to Kelly sizing or its inputs, signal weights, sleeve trading,
or anything real-money. No setting or default changed.

## F5 — Kelly sample pace

**Why.** Production Kelly stays off until its sample (allowlisted model trades entered on or after
`KELLY_SAMPLE_START_DATE`, from the transactions `trades` ledger) holds
`sizing.kelly.MIN_TRADES_REQUIRED` (30) clean trades. Nothing showed how fast that was filling.

**What.** `sizing/kelly_pace.py`:
- `pace_and_eta(...)` (pure). Window = the last 4 weeks, clipped to start no earlier than the
  sample start. Pace = qualifying closes (by exit time) in the window / observed weeks.
  Needed = `max(0, min - n_sample)`. Projected date = now + needed / pace weeks.
  `status`: `projected`, `reached`, or `unavailable` with a reason (pace 0; under 2 weeks of
  window; sample start in the future). Unavailable never carries a date.
- `collect_kelly_pace(closed_df=None, now=None)`: reads `TransactionsStore(readonly=True)
  .closed_trades_df()` — the ledger Kelly reads — and filters it with Kelly's own
  `filter_model_trades(since=KELLY_SAMPLE_START_DATE)` and `_recent_clean_returns` cleaning.
  The minimum comes from `sizing.kelly.MIN_TRADES_REQUIRED`, the start from settings. A test
  checks the count equals `aggregate_kelly_lower_bound`'s `n_sample` on the same frame.

**Where it shows.**
- `scripts/feature_freeze_status.py`: `kelly_pace` in `--json`, one text line
  (`format_kelly_pace`). The gate and exit code are unchanged.
- `pilots/paper_outcomes.py::compute_paper_outcomes`: `kelly_pace` in the payload (also on the
  error fallback); `include_kelly_pace=False` for the dynamic weights' per-cycle loader, which
  does not need it. The API fallback sets `kelly_pace: null`.
- `scripts/paper_outcome_report.py`: a "KELLY SAMPLE PACE" line.
- Webapp: `KellyPace` type, `KellyPaceSection` in `PaperOutcomesPanel.tsx`. The mock default is
  the honest live shape today (started 2026-11-17, ~1.1 weeks: unavailable); `since` values
  `kelly-projected` / `kelly-reached` give the other shapes. `client.ts` is unchanged (same
  endpoint, new optional field).

**Honest limits.** A straight line from the last 4 weeks; not a forecast. The ledger read returns
an empty frame on a DB error (the store's contract), so an unreadable ledger shows pace 0 →
unavailable, never a date. `n_sample` is capped at Kelly's 100-trade lookback, as Kelly caps it.

## F6 — module sleeve return vs panel IC

**Why.** Each module is measured twice: its paper sleeve `module/<name>` and its live IC on the
score panel. The dynamic weights read both. If they disagree strongly, one of them is wrong
(sleeve contamination like A2, or a panel that no longer matches the score).

**What.** `signals/sleeve_ic_crosscheck.py`:
- `build_crosscheck(...)` (pure): per module the sleeve's n, expectancy, win rate and excess vs
  the control over closes in the window; the IC from `module_ic_stats` (mean IC, defined days,
  n_eff, t_NW); Spearman rank correlation across modules with both; flags
  `ic_positive_sleeve_losing`, `ic_negative_sleeve_winning`, `rank_gap`. Below 5 sleeve closes
  or 5 IC days → `None` with a reason, never in the correlation or a flag.
- `collect_crosscheck(weeks=4)`: reads `paper_closed_trades`, the panel via the weights'
  `_default_panel_loader`, `price_bars` closes; IC via `module_ic_stats` with the weights' own
  horizon setting and definition cut-overs. Never raises.
- CLI `scripts/sleeve_ic_crosscheck.py` (`--weeks`, `--end`, `--json`), and
  `scripts/paper_outcome_report.py --crosscheck`.
- No endpoint: `compute_paper_outcomes` runs every cycle (dynamic weights' paper loader), and a
  panel + IC recompute there would add that cost to each cycle. The existing operator report was
  the fitting place.

**How to read it:** `docs/signals/README.md`, "Sleeve vs IC cross-check".

## Tests
- `tests/test_kelly_pace.py` (16): math and edge cases, collector parity with Kelly, wiring.
- `tests/test_sleeve_ic_crosscheck.py` (12): planted disagreement (rank corr −0.8, both sign
  flags + rank gaps), agreement (+1, no flags), unavailable cases, window filtering, end to end
  through the real `module_ic_stats` on a synthetic panel, SQL readers, CLI and report.
- Updated: `tests/test_paper_outcomes.py` (contract key set gains `kelly_pace`),
  `tests/test_feature_freeze_status.py` (run-to-run comparison leaves out `kelly_pace`, which
  carries the call time), `tests/test_pilots_strategy_matrix.py` (paper_outcomes may lazily
  import `sizing`, with the reason).
- Webapp: 3 new cases in `src/screens/StrategyReportCard.test.tsx`.
- Browser check: `vite` in mock mode, `/strategies/report-card`, panel screenshot, no console
  errors; the section shows "4 of 30 since 2026-11-17 … Projected full: unavailable — Why no
  date: only 1.1 weeks of data in the window (projection needs >= 2)".
