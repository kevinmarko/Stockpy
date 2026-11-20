# Walkthrough: paper earnings blackout + 20-day run-up filter

## What it does
Two opt-in BUY filters on the `main_pipeline` paper path (FMP paper ledger only), both default off.
With both at 0 nothing new is imported or read and the order list is unchanged: #1224's golden
order tests were not edited and still pass.

- **Earnings blackout** (`PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS = N`): a BUY is withheld when the
  next scheduled report is 0..N calendar days away (US/Eastern), the same window as the Agentic
  preflight. Unknown is withheld: a store error (every BUY that cycle), a symbol with no rows, a
  `fetched_at` older than 72 h or more than 1 h in the future. A fresh fetch with no upcoming date
  (ETFs) passes and is logged as `earnings_none_listed`.
- **Run-up filter** (`PAPER_PIPELINE_MAX_RUNUP_20D = x`): a BUY is withheld when the row's `ROC_20`
  (`Close.shift(1)/Close.shift(21) - 1`) is above x; equal passes; NaN / inf / missing / non-numeric
  is withheld as `runup_20d_unavailable`.

Both run after the cooldown and before the entry budget, so a filtered BUY takes no cap slot. Exits
always run.

## Why it fails closed
The operator turns the blackout on to avoid earnings, so an unknown date must not pass silently.
Two fail-open holes were found and closed during review:
1. The feed wrote its "checked, none listed" sentinel after a *failed* FMP fetch.
   `fetch_earnings_rows(strict=True)` now returns `None` on a failure and the feed writes nothing.
2. A non-empty FMP payload with no usable rows (a schema change) read as "none listed"; strict mode
   now treats it as a failure (honesty-auditor finding 1).

## Validation status
- Run-up: replayed as V0X / V3RX in the paper-rules family. They were added after the 7-variant
  result (#1233, PASS) was published, so they are not strictly pre-registered; the 0.10 ceiling was
  fixed in the plan before that result was seen. The 7-trial PASS stays the published verdict; the
  next run reports a 9-trial family (effective trials 14) as a second, stricter test.
- Earnings blackout: not replayable (no point-in-time scheduled-date history back to 2005);
  measured forward on the paper ledger.

## Disclosed limits (RUNBOOK §3.19)
- An equity whose next report FMP has not published looks like an ETF and passes.
- Stored dates are trusted for up to 72 h when refreshes keep failing.
- After upgrading, wait one earnings refresh before enabling (old false sentinels).
- `FMP_EARNINGS_ENABLED=false` with the blackout on withholds every BUY once rows age past 72 h
  (one WARNING per cycle).

## Verification
Targeted suites (16 files) 1204 passed / 1 skipped; feed tests 37 passed; new tests fail on the old
source; webapp typecheck clean; `make local-ci --profile pr` table in the PR.
