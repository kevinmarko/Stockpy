# Batch review 31 fixes (2026-12-20)

A post-merge review of PRs #1721 (re-read: review 30's fix PR), #1723, #1725, #1726, #1728, #1729 (lab share counts), #1727 and #1735 (GDELT), #1730 and #1731 (forecasting), #1732 and #1734 (forecast gate report) and #1733 (nightly CI push) raised 28 findings (br001-br028). 2 are important, both fixed. 15 are fixed in all, 4 are left open (minor) and 9 need no change.

**How it ran.** In session (§2b): seven Sonnet reviewer subagents, one per group, each given the code only, with the two lenses (defects and speed). **$0 API spend.** Every finding was checked against current main before being classed.
- **br001-br003** were fixed first in #1736, because br001 would have turned the 2026-12-20 nightly red.
- **The rest** are fixed in this PR.
- **The regression tests** were written by the `test-writer` subagent (Sonnet). Each fails on the pre-fix code, except the tests that guard unchanged behaviour.

**Not reviewed here, for review 32:** #1724 and #1736 (#1724 is test-only; #1736 is this review's own early fix).

| Id | Where | What was wrong | Fix |
|----|-------|----------------|-----|
| br001 | `scripts/nightly_ci_notify.py` (#1733) | **Important.** The new script never called `bootstrap()`, so `tests/test_scripts_bootstrap.py` failed on main. The offline suite, and the 2026-12-20 nightly, would be red. | Fixed in #1736: `bootstrap()` runs under `__main__`. |
| br002 | `scripts/nightly_ci_notify.py` `_FAILED_STEP` (#1733) | It matched only FAIL, so a step local_ci marks ERROR or TIMEOUT (a timed-out suite) was not named. The push said "no failing test". | Fixed in #1736: FAIL, ERROR and TIMEOUT are all matched. |
| br003 | `scripts/nightly_local_ci.sh` (#1733) | With the python or the notify script missing, no push was sent and nothing was logged, so silence read as green. | Fixed in #1736: "nightly notify: skipped (...)" is written to the run log. |
| br004 | `scripts/nightly_local_ci.sh` (#1733) | When the whole script is killed (launchd timeout, SIGKILL, a reboot), no "killed" push is sent. | Open (minor). The missing push and the stale `last_status` are the signal for now. |
| br005 | `scripts/nightly_ci_notify.py` `_COUNTS` (#1733) | The red message shows the last pytest summary line in the log. That may be from a suite that passed before a later step failed, and error-only summaries are not matched. | Open (minor, label only). The colour is right. |
| br006 | `scripts/forecast_skill_report.py` `gate_lock_status`, `_gate_lock_line` (#1734) | **Important.** When every symbol's stats read failed, the report said "LOCKED" and printed an "earliest possible admission" date computed from zero history: a fabricated ETA (CONSTRAINT #4). When some reads failed, "LOCKED" could hide an unreadable symbol that was ready. | Fixed. All unreadable gives `reason` "stats unreadable for all N symbols" (line: "gate lock: unknown"). Some unreadable gives "LOCKED among the K readable symbols; unknown for E unreadable", with no ETA. The ETA is computed only when every symbol was read. |
| br007 | `scripts/forecast_skill_report.py` `render_gate_text` (#1732, #1734) | A failed activity read (`reason` "error" or "ledger predates F3") printed "no gated_blend rows recorded in window yet", which contradicts the n=0 error line. | Fixed: "gate activity: unavailable (<reason>)". |
| br008 | `forecasting/forecast_tracker.py` gate activity query (#1732) | The activity counts use the scorable-rows filter, which drops sub-$1 and unscorable rows the live gate does read. So the days counted can be fewer than the gate decided, and the line does not say so. | Open (minor, report only). Label it, or count from the unfiltered rows, in a follow-up. |
| br009 | `shared/help_content.py`, `webapp/src/help/helpContent.ts`, the `settings.py` description (#1734) | Fixed numbers (10-day example, 600 and 1,800 days) sit in help text next to the live `min_obs`. | No change needed. The live tunable is read live. The 10-day figure is an illustrative example, and the settings description is static documentation. |
| br010 | `api/metrics_api.py` `GET /metrics/forecast/{symbol}` (#1730) | This read endpoint called `generate_forecast` with the default `persist=True`. A row carrying `Symbol` then let Prophet write its model to the shared artifact cache, fitted on the endpoint's ad-hoc 504-bar window, and the daemon could reuse it. | Fixed: `persist=False`. |
| br011 | `forecasting_engine.py` `run_monte_carlo` (#1731) | σ = 0 gives a zero-width band. | No change needed. It is a true zero-volatility model (a constant-price history), the same as before #1731. |
| br012 | `forecasting_engine.py` `run_monte_carlo` (#1731) | A non-positive start price gave a band of negative prices with p5 > p95, and `mc_lo`/`mc_hi` could be published. | Fixed: a non-positive or non-finite start price returns all-NaN. |
| br013 | `forecasting_engine.py` `run_monte_carlo` (#1731) | `simulations <= 0` returns a flat "forecast" at the start price. | No change needed: no caller passes it, and the branch is kept as before. |
| br014 | `forecasting_engine.py` `run_monte_carlo` (#1731) | Extreme but in-bounds inputs (T = 2000) give astronomically large means. | No change needed: horizons are at most 90 days. |
| br015 | `data/sentiment_sources.py` `_gdelt_http_get` (#1735) | The one stale-connection replay reused the timeout clamped at the first attempt, so it could run up to connect + read past the cycle deadline. | Fixed. The replay re-clamps to the time left, which raises `GDELTDeadlineReached` rather than overrunning. That exception is re-raised past the breaker, so it never counts as a GDELT failure. |
| br016 | `data/sentiment_sources.py` `_gdelt_get_admitted` (#1735) | After a 429 or 5xx, the retry sleep checked `now + wait < deadline` but not the next attempt's connect timeout, so it could sleep into a window the next attempt then refuses. | Fixed: the check includes the connect timeout. |
| br017 | `data/sentiment_sources.py` `_gdelt_timeout_within_deadline` comment (#1735) | It claimed that "connect + read never exceeds what is left". urllib3 applies the connect timeout per phase and the read timeout per recv. | Fixed: the comment now says the overrun is bounded by about one connect timeout. |
| br018 | `data/sentiment_sources.py` `GDELTVolumeSource.fetch_daily_counts` | It passes no deadline, so the old unbounded behaviour remains for sector volume. | Open (minor, pre-existing). It matters only if sector heat runs inside the budgeted cycle. |
| br019 | `data/sentiment_sources.py` per-thread sessions (#1735) | Sessions are never closed when a worker thread exits. | No change needed: the sockets are freed at garbage collection, and the worker pools are long-lived. |
| br020 | `validation/lab_value.py` `share_count_one_filing` (#1723, #1726, #1728, #1729) | A cover date later than the filed date (an EDGAR data error) made the cover-date split factor read the split index from after the filing, possibly after the signal day: lookahead in L2, L8 and L11. | Fixed: the cover date is capped at the filed date (dei and us-gaap). Dated notes are in `docs/experiments/l8_value.md` and `l11_net_issuance.md`. |
| br021 | `validation/lab_ml_ranker.py` `book_to_market_asof` (#1729) | It read the share count twice per name per day (once itself, once inside `market_value_asof`). | Fixed: `market_value_asof(..., shares=)` takes the caller's reading. |
| br022 | `scripts/lab_sleeve_build.py` `l7_fetch_stats` (#1725) | The reviewer said a later partial call overwrites the stats. | No change needed. In every real pass the estimates snapshot (full candidate set) runs before the target build, so the emitted stats describe the full resolve. |
| br023 | `validation/lab_issuance.py`, `lab_value.py`, `lab_ml_ranker.py` cover fallbacks | The `else filed` fallbacks for a missing cover date never run (`end` is required upstream). | No change needed: harmless defensive code. |
| br024 | `docs/experiments/l8_value.md` (#1726, #1729) | The first 2026-12-20 note still said "L2 keeps `lab_value.share_count`", which #1729 contradicted. | Fixed: a third dated note supersedes it. Nothing above is edited. |
| br025 | `data/eod_bar_store.py` `_rescale_shadow_predict` (#1721) | The allowance guard skipped only when the allowance was already spent. `_full_refetch` refuses whenever used + estimate exceeds it, so predictions were still made for refetches that never ran. | Fixed: the guard uses the same estimate as `_full_refetch`. |
| br026 | `scripts/paper_lab_ledger.py` PARTIAL label (#1721) | A sleeve paused or retired since the previous session is also labelled PARTIAL, which reads as a missed mark. | Fixed (wording): "PARTIAL?: ... a missed mark, or a sleeve paused or retired since". |
| br027 | `validation/lab_issuance.py` `fetch_failed` (#1721) | A member missing from the facts dict also reads as `fetch_failed`. | No change needed: it is the safe direction (a provisional verdict), and it matches how `None` was handled before. |
| br028 | `validation/lab_issuance.py` `ShareCountMemo` (#1725) | Non-ISO filed strings would make the memo key coarser than `_day`'s parse. | No change needed: SEC filed dates are always ISO. |

**Defaults changed:** none.

**Behaviour changed:**
- br006 and br007: honest report lines.
- br010: the metrics endpoint no longer writes.
- br012: NaN, not negative bands, from an invalid price.
- br015 and br016: GDELT stops at the deadline.
- br020: a lookahead guard in L2, L8 and L11 for a source-data error.
- The rest are labels or speed.

<!-- batch-review: raised=28 fixed=15 open=4 -->
