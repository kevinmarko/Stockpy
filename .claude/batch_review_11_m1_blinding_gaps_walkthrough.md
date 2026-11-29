# Batch review 11: M1 blinding gaps (walkthrough)

Branch `batch-review-11-m1-blinding-gaps`, off `origin/main` b53ad302. It follows up 1e9920ce (#1543,
`.claude/study_automation_d1_pr3_walkthrough.md`), which hid M1's sample server-side until M1's read
is frozen. A batch review found three operator paths that still served it, plus a webapp crash and an
inaccurate disclosure. No setting, default, trading behavior or machine input changes. Only what
operator-facing responses and screens show changes.

## The rule, unchanged

`execution/module_sleeve_study.py` keeps the cutoff (`BLIND_CUTOFF` 2026-11-27), the frozen check
(`blinding`) and `withhold(strategy_id, entry_ts, blind)`. The new `pilots/m1_blind.py` only applies
them to the new paths:

- `withhold_check()` returns `(check, info)`.
- When the blinding state cannot be read at all (the import or `blinding()` raises), every
  `module/*` trip is withheld, pre-cutoff ones too, with `"M1 blinding state unreadable: withheld"`.
  That is the same text and behavior as `pilots/paper_broker.py::blind_m1_closed_trades`.
  Nothing in the module raises.
- Machine consumers are untouched: `signals/dynamic_weights.py` and `compute_paper_outcomes`'s default
  `blind_m1=False`.

## Fixes

1. **Paper Broker "Closed trades" crash** (`webapp/src/screens/PaperBroker.tsx`).
   - `ClosedTradeRow` called `t.exit_price.toFixed(2)` and `t.realized_pnl.toFixed(2)` on the nulls that
     `redact_trade_rows` sends, so the ErrorBoundary blanked the screen.
   - `PaperBrokerClosedTrade.exit_price` and `.realized_pnl` are now `number | null`. The other
     `TRADE_OUTCOME_KEYS` (`realized_pnl_pct`, `exit_ext_quote`, `exit_context_json`) were already
     nullable. The type also gains `outcome_withheld?: string | null`.
   - A withheld row shows "withheld" with the reason as a tooltip (`components/paper/OutcomeWithheld.tsx`)
     in the exit price, P&L and P&L % cells. A plain null (not withheld) shows "—". The row never shows
     $0.00 or NaN.
   - The Autopsy button is replaced on a withheld row.
   - The other consumers that the widened type made unsafe were fixed in the same way:
     - `RetrospectiveJournal.tsx` (`t.realized_pnl.toFixed`: the same crash);
     - `RetrospectiveDetailModal.tsx` (the record's `realized_pnl.toFixed`);
     - `PositionWorkbench.tsx`. It was already null-safe, so it did not crash, but it said "unavailable";
       it now says "withheld".
   - `LabLedgerPanel.tsx` uses `fmtUsd`, which is null-safe, and lab rows are never `module/*`.
   - Mock: trade 501 (`module/macd_momentum`, `outcome_withheld`) in `MOCK_RETROSPECTIVE_TRADES`. It also
     appears as a closed-trade row and in the AMD position detail. `MOCK_M1_WITHHELD_REASON` is the
     backend's `WITHHELD_REASON` verbatim.
   - Test: `PaperBroker.test.tsx` "an M1-withheld closed trade renders 'withheld'…". It fails on the old
     screen with `TypeError: Cannot read properties of null (reading 'toFixed')`.

2. **Trade retrospective unblinded** (`api/pilots_api.py`).
   - `GET /pilots/paper-broker/trades/{id}/retrospective` now returns
     `pilots.m1_blind.redact_retrospective(record)`. A withheld trip keeps the 200 shape, with these
     fields withheld:
     - `exit_price`, `realized_pnl`, `realized_pnl_pct` and `exit_context`: null;
     - `exit_context_status`: `"withheld"`;
     - `excursion` and `evaluation`: `evaluation_status: "withheld"`, with MAE, MFE, edge ratio and
       slippage null;
     - `narrative` and `narrative_text`: a fixed sentence with no outcome in it;
     - `outcome_withheld`: the reason.
   - Kept: the entry facts, `exit_ts` and `holding_period_days` (counts and dates, as the blotter keeps),
     the entry snapshot, and the calibration bin. The bin comes from the `trades` ledger, which module
     sleeves never reach.
   - The modal shows a "hidden (M1 blinding)" notice, "withheld" for P&L and "Withheld" in the MAE and MFE
     tiles.
   - `GET /pilots/paper-broker/retrospective/insights` drops withheld trips (`drop_withheld`) before
     `generate_batch_retrospective_insights`, with or without a `strategy_id` filter. So a
     `strategy_id=module/x` query sees only that sleeve's seen trips. The response gains:
     - `m1_blinded`;
     - `m1_withheld_trips`;
     - `m1_withheld_reason` (null when none were withheld);
     - `m1_as_of_cutoff`.
   - The journal's insights tab shows the count and reason in a notice.
   - Withheld trips are dropped from the cohorts, not served there with nulled outcomes, as the
     experiments drawer does: a nulled trip inside a cohort would still move its counts and rates.
   - Tests (`tests/test_m1_blinding_gaps.py`): withheld before the freeze and open after it; a failed
     check withholds even a pre-cutoff module trip; a later `main_pipeline` trip and a seen module trip
     are untouched; insights for both filter shapes. Old code: 8 of the 12 tests fail. The 4 that pass
     on the old code are the after-freeze and unchanged-row controls.

3. **Strategy Report Card unblinded** (`pilots/strategy_report_card.py`).
   - Before bucketing, a trip that `withhold` flags is counted in its bucket and left out. Its bucket is
     still created, so a module sleeve whose every trip is withheld still shows, with `trade_count` 0
     and every outcome null.
   - Each `module/*` row, the control included, gets `m1_blinding`: `blinded`, `basis`, `as_of_cutoff`,
     `withheld_trade_count`, `reason` and `note`. The note says the row covers trips entered on or
     before 2026-11-27 only. It is added only while blinded.
   - Catalog Pilots and every non-module bucket are byte-identical: a test compares them between the
     blinded and frozen states.
   - The reviewer's repro (`rc_leak.py`: 40 post-cutoff `module/momentum` trips) is now
     `test_report_card_drops_later_module_trips_before_bucketing`, plus the frozen, failed-check and
     endpoint variants.
   - Webapp: `StrategyReportCardRow.m1_blinding?` (`StrategyReportCardM1Blinding`). `ReportCardRow`
     renders the note with the reason as a tooltip. Mock row: `module/macd_momentum`, 14 withheld.

4. **Disclosure text** (no code change).
   - The 2026-11-28 note in `docs/experiments/m1_module_sleeves.md` and this walkthrough's PR 3
     predecessor called the portfolio's `realized` block "one sum over every strategy".
   - It also has `by_close_reason`. The reasons `left_top_k`, `not_in_universe` and `max_hold` are written
     only by `execution/module_sleeves.py`, which was checked by grep. So those rows are the module-sleeve
     family's aggregate over all trips: every module and the control, M1's sample included.
   - The study file is append-only (`docs/experiments/README.md`), so the correction is a new dated note
     (2026-11-29). The PR 3 walkthrough is corrected in place.

## Leak check of the new paths

- **The retrospective of a withheld trip**:
  - no P&L, return or exit price;
  - no excursion: MAE and MFE over the hold window plus the entry price give the path;
  - no exit context, which holds the exit quote;
  - no narrative numbers.
- `exit_ts` stays, as on the blotter. Rebuilding the return from public bars at `exit_ts` is the same
  residual 1e9920ce accepted for fills and marks.
- **Insights**: withheld trips are left out of every cohort and the `strategies` breakdown, and only a
  count is added. `bridge_health` comes from the store's own counts, which hold no outcome.
- **Report Card**: the same "drop before any statistic" rule as the experiments drawer. A module bucket
  never shows an all-trips figure next to the seen one, so nothing can be subtracted.

## Docs

- `docs/experiments/m1_module_sleeves.md`: the 2026-11-29 dated note, with the new paths and the
  correction.
- `docs/architecture/webapp-and-gui.md`: the M1 entry extended.
- `docs/architecture/testing.md`: `tests/test_m1_blinding_gaps.py`.
- `.claude/study_automation_d1_pr3_walkthrough.md`: the disclosure corrected, with a pointer here.
- `execution/module_sleeve_study.py`: a comment-only edit listing `pilots/m1_blind.py` as a caller.
- `tests/test_pilots_strategy_matrix.py`: the dependency-light allowlist gains `m1_blind` → `execution`,
  the same lazy import as `dynamic_weights`.

## Verification (this session)

- `tests/test_m1_blinding_gaps.py`: 12 passed (8 fail on the old code).
- Final run of the targeted set, 20 files, **949 passed**:
  - `test_m1_blinding.py`, `test_m1_blinding_gaps.py`;
  - `test_module_sleeve_study.py`, `test_pilots_experiments.py`;
  - `test_pilots_strategy_report_card.py`, `test_strategy_forward_test.py`;
  - `test_pilots_retrospective_api.py`;
  - the 10 `test_retrospective_*.py` files;
  - `test_pilots_strategy_matrix.py`, `test_pilots_paper_broker.py`;
  - the whole `test_pilots_api.py` (382 of the 949).
- `npm --prefix webapp run typecheck`: clean.
- vitest:
  - the 5 directly touched files: 64 passed;
  - every test file touching the closed-trade, retrospective or report-card APIs, the Paper Broker or
    the mock: 27 files, 391 passed.
- ruff:
  - the genuine-bug gate (`--select=F821,F822,F823,E9`) is clean on all changed Python;
  - the default rules are clean on the new files;
  - no new findings in edited files beyond one `Dict` annotation matching the file's existing style.
- Browser:
  - mock dev server, headless Chrome over CDP;
  - Paper Broker closed trades: the AMD row shows "withheld" ×3 with the tooltip, and its Autopsy button
    is replaced;
  - the Retrospective Journal row shows "withheld";
  - the Report Card shows the `module/macd_momentum` note;
  - 0 console errors on all three.
