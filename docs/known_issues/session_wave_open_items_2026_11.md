# Child-session wrap-up: what was finished and what is still open (2026-11-30)

**Status: record, not a bug.** Between 2026-11-25 and 2026-11-29 the orchestrating session
started 30 child cloud sessions (credit waves 3–7, batch-review fix sessions, T1). Before they
were archived, every non-archived one (22) was audited: the final messages of each were read,
every PR it named was checked on GitHub, and every loose end it left was checked against
`main` (tip `5e324306`, #1584). This file is the single place that says what those sessions
left behind, so nothing depends on reading an archived transcript.

Result: **every PR the sessions opened is merged or was closed on purpose** (#1477, a duplicate
of #1472). No session left unmerged work. The open items below are operator runs on the Mac,
dated rechecks, and backlog entries that were already written down; two facts were found only
in transcripts and are recorded here (items 1 and 2).

## Recorded here for the first time

1. **Split-Kelly backfill (Wave5 P7, #1517).** The operator's dry run on 2026-11-27 found
   0 rows; `--apply` was not needed. Also added to
   `paper_corporate_actions_2026_11.md` (one-off backfill section).
2. **Kelly pace / module-sleeve IC cross-check (Wave4 P6, #1444).** The read-only cross-check
   ran on the live DB on 2026-11-26 and could not compare yet: the score panel had 3 days and
   only 10 sleeve trades had closed. The session expected a usable IC signal around
   **mid-December 2026**. It offered a backfill of the score panel; it was **not run**. The
   transcript itself can be opened only from the operator's trusted device (this audit read
   its final summary, not the transcript). Re-run the cross-check after mid-December
   (`.claude/paper_kelly_eta_and_sleeve_ic_crosscheck_walkthrough.md`).

## Still open, already written down elsewhere

| Item | Owner | Where it is written | Done when |
|---|---|---|---|
| A1: paper equity read returned None. Grep `investyo.log` after the daemon restart (per-day counts, per-minute bursts, `Paper account equity (unreadable\|is )`) | operator | `.claude/paper_heat_account_equity_unknown_walkthrough.md` ("Operator follow-up") | the outcome is a dated line in that walkthrough |
| #1546 forecast-ledger speedup: read the first live `Forecast ledger phases` / `Forecasting phases` lines | operator / agent | `forecast_tracker_lock_contention_2026_11.md` ("Where to look on the live daemon") | a measured figure is recorded there |
| R3 (#1441): run `scripts/rescore_forecast_ledger.py --write`, then calibrate bands on price only | operator, then agent | `.claude/forecast_scores_both_conventions_walkthrough.md`, `.claude/forecast_price_score_task.md` (unticked box) | the box is ticked |
| P1 (#1519): FINRA TAF Q4-2026 pause and 2027 rate | agent, at year end | `cost_model_finra_taf_rate_stale_2026_11.md` | cost model and that file updated after 2026-12-31 |
| P10 (#1505): first Mac `paper_cost_calibration --fetch` with extended-hours bars; does FMP honor `extended=true`? | operator | `.claude/paper_cost_calibration_extended_hours_walkthrough.md` | a dated result in that walkthrough |
| P9 (#1458): does FMP `/aftermarket-quote` serve a fresh bid/ask in regular hours? | agent | `paper_stale_quote_reject_log_spam_2026_11.md` ("Not verified live") | verified either way |
| Lab ledger: real brokers round SEC/TAF sell fees up to $0.01; the model does not | — (known gap, pinned by a test) | `.claude/paper_lab_ledger_walkthrough.md` | n/a |
| P3 backlog audit: E1, E4, E5, D6, A5, A6, A7, OP3, OP7 still open | agent / operator | `.claude/improvement_backlog_2026_11.md` | each entry closed there |
| R2 (#1435): full `make local-ci` before live trading is turned on | agent | CLAUDE.md (verification tiers), `docs/GO_LIVE_CHECKLIST.md` | before live |
| Lab PR 4 (L7/L8 books) | agent | PR #1567, held until after the 12-01 pass | merged |

## Closed, with evidence

- Wave7 lab ledger: `lab_README` now says $100,000 (`docs/experiments/lab_README.md`, the
  2026-11-25 $500,000 note marked superseded).
- Wave7 L5–L9: L8 coverage recorded (#1529, `docs/experiments/l8_value.md`); L1/L3 equal-weight
  guard input added (#1531).
- Wave6 B9: P3, P5, P8 decided by the operator on 2026-11-26
  (`.claude/bug_sweep_signals_2026_11_findings.md`, `signals_sweep_leftovers_2026_11.md`).
- Wave6 P8: `tests/test_ext_hours_thin_name_stops.py` uses `settings.model_copy()`.
- Wave6 P9: stale settings artifacts are regenerated nightly (#1462).
- Wave4 P5: V3X tail attribution ran on the Mac (`docs/experiments/v3x_left_tail_attribution_2026_11.md`);
  the V3X re-run passed (#1511, #1516).
- Wave4 P2: live option-trade count 0, so #1487 changes no track-record count.
- Wave3 A2: flaky google_trends test fixed (#1476); stray branches gone.
- Wave3 B1: the multifactor duplicate-Symbol crash is handled (`signals/multifactor.py`).
- T1, R2, R3, B4/B6, B7, B8/B10, D5, round-trip, batch-review fix sessions: merged, nothing open.

## Session map

The Wave4 P4 session's title ("rule-study adoption fail-closed") is stale: the session was
reused for backlog C1, and its last work is #1546 (forecast ledger out of the worker pool).
