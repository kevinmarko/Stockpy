# Lab fill-day duration: the order-rate cap, not the liquidity downloads (2026-12-02)

**Status: liquidity downloads fixed in code (2026-12-03); the quote-prelude open risk fixed (2026-12-03); the fill-day duration is a known, documented trade-off with an operator decision pending (option A below).**
Paper only. No lab method, target or fill rule changed.

## What was seen (live Mac, 2026-12-02, daemon on dc4d834f)

The 10:08 ET cycle was the lab's first regular-hours fill day. `LabSleeveStep` ran 10:22:31 to 10:43:02
(1231.7 s) and placed 975 orders (equal_weight 499, random 99, L1 raw 99, L1 managed 134, L6 low_vol 144).
About 3.5 minutes passed before the first order. 201 orders logged
`data.fmp_client: historical_eod_full_range: exhausted history ... (requested from 2026-10-17)`.

## Root causes

1. **The liquidity lookup re-downloaded bars the store already holds.** `execution/paper_liquidity.py::_fetch_daily_bars`
   tried the daemon's `price_bars`, then went straight to the live provider. Lab names are mostly not in the daemon's
   universe, so each missed name cost a 45-day FMP download per ET day. The same bars sit in
   `LOCAL_DATA_ROOT/fmp_eod_bars.db`, which the nightly lab scheduler refreshes. **Fixed:** a store tier between the two
   (`_eod_store_daily_bars`, offline `EodBarStore.read`, same freshness rule, same variant check).
2. **The "exhausted history" WARNING was a false alarm** for a `from_date` on a weekend or holiday (2026-10-17 was a
   Saturday; the first row was Monday 10-19). The loop asks for an earlier page, gets `[]`, and warned. **Fixed:**
   DEBUG when the first row is within 3 business days of `from_date`; a real short history still warns. The follow-up
   request itself is still made (one wasted request per such symbol); skipping it needs a session calendar in the client
   and changes request counts that `tests/test_fmp_client.py` pins, so it is left as an option.
3. **The ~1 s/order is the lab's own pacer, not the liquidity lookup.** `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` = 60 builds
   `RateWindowPacer(60)`, which admits 59 orders per 61 s (`execution/priority_queue.py`). 975 orders take about
   975 / 59 x 61 = 1008 s; the measured gap from first order to step end was about 1020 s. So removing the liquidity
   downloads saves FMP requests (about 400 per fill day: the first page plus the wasted follow-up for each of the 201
   names) and removes per-order variance, but **does not shorten the step while the cap binds**.
4. **The ~3.5 minutes before the first order** is the serial quote loop in `execution/lab_sleeves.py`
   (`for sym in sorted(need): px = await quote_fn(sym)`): about 500 sequential `fmp_client.quote` calls. The shared
   `_fmp_throttle` spaces request issuance by at least `FMP_MIN_REQUEST_INTERVAL_SECONDS` (0.25 s), so the floor is about
   125 s; 210 s measured is the throttle plus about 0.17 s of latency per call. `batch-quote` is refused on this plan
   (`data/fmp_client.py`), so there is no batch path. This was established by reading the code, not by profiling the Mac run.
   Bounded concurrency would save at most about 85 s and changes no fill price (every order fetches its own quote;
   plan quotes only size quantities). Not done here.

## 2027-01-04 estimate (an estimate: live lab state is on the Mac)

`scripts/lab_sleeve_build.py --status` run in a cloud session shows every group "not decided", so these counts come from
the registered method sizes, not from the frozen targets. Re-run `--status` and `scripts/lab_sleeves.py --preview` on the
Mac after the 2026-12-31 and 2027-01-02 scheduler passes for the real figures.

| Arm | Orders (assumes every kept name is resized, as `simulate_book` does) |
|---|---|
| `lab/control/equal_weight` | about 500 |
| `lab/control/random` | about 190 (100 sells, 100 buys) |
| `lab/l1_momentum/raw`, `managed` | about 130-170 and 160-200 |
| `lab/l6_low_volatility/low_vol` | about 160-190 |
| `lab/l3_quality/*` (two arms) | about 100 buys each (first quarterly fill) |
| `lab/l8_value/cheap` | about 100 buys (first quarterly fill) |
| `lab/l5_short_term_reversal/losers` | about 95 (weekly, about 85% turnover) |
| `lab/l4_etf_trend/*`, `lab/l7_*` | at most about 12 and a few |
| **Total (all eligible)** | **about 1,500-1,700**, against 975 on 2026-12-02 |

Work needed: prelude 210-250 s plus orders / 59 x 61 s, so about 1,800-1,950 s. The step cannot run that long:
`LabSleeveStep` gives the runner `deadline_s = 0.8 x PIPELINE_STEP_TIMEOUT_SECONDS` = 1440 s, after which every
remaining order is recorded `deferred: step deadline` and retried by the next hourly cycle (plans are frozen and order
ids idempotent, so a retry never doubles a fill). So **the 1800 s step timeout is not reached; roughly 250-500 orders
(15-30%) are deferred an hour**, from the sleeves that sort last (`lab/l6_*`, `lab/l7_*`, `lab/l8_*`; controls and L1
trade first). The deferral lag is recorded for the fidelity read, and it falls on treatment arms rather than the controls.

## Options (none applied; the lab's rate was the operator's 2026-11-27 choice)

- **A (recommended):** raise `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` (lab ledger only; allowed up to 600), for example to 150,
  now that liquidity is served offline. Per-order cost is then about one quote (0.25 s throttle floor), so 1,700 orders
  take about 11 minutes rather than about 28 and nothing is deferred. It changes when fills happen (earlier, nearer the
  plan's quotes), not what is bought.
- **B:** bounded-concurrency quote prelude, saving at most about 85 s.
- **C:** a per-step timeout for `lab_sleeves`: not needed, the in-step deadline already bounds the step at 1440 s.
- **Open risk (closed 2026-12-03):** the quote prelude had no deadline check. An FMP cooldown or outage during ~500 serial
  quotes could use the whole 1800 s and time the step out with nothing ordered (fail-safe, but silent). **Fixed:**
  `run_lab_sleeves` now checks the same deadline (same clock, `t0` and `0.8 x PIPELINE_STEP_TIMEOUT_SECONDS` value, not in
  a preview) before each prelude quote and stops fetching when it has passed. A sleeve with a frozen plan, or whose every
  name was quoted, goes through the unchanged order loop, which records each order `deferred: step deadline`. A sleeve with
  no plan and a name left unquoted gets no plan (the plan is write-once, so a partial-quote plan would freeze a degraded
  book) and a `skip` reason; the next hourly cycle plans it whole. No quote is ever invented, and one WARNING gives quotes
  fetched / needed, orders deferred and sleeves not planned. Options A and B above are unchanged. Test:
  `tests/test_lab_sleeves.py::test_prelude_stops_at_the_deadline_and_never_plans_or_orders_on_missing_quotes`.

## Disclosed difference in the liquidity inputs

Stored bars are as fresh as the last nightly top-up. A dividend-adjusted close shifts by the dividend yield for an ex-date
that falls between top-ups, which moves that one day's return in the volatility estimate; ADV (volume) is unaffected. The
store's weekly audit and refetch already guard the adjustment epoch. A store answer is refused for `rescale_pending` and
`vendor_truncated` symbols, for any `FMP_BARS_ADJUSTMENT` other than `dividend-adjusted`, and when its last bar is more than
5 calendar days before the window end (the `price_bars` rule).

Tests: `tests/test_paper_liquidity_eod_store.py`, `tests/test_fmp_client_eod_gap_logging.py`, `tests/test_lab_sleeves.py` (prelude deadline).

2026-12-03: the non-fill-day cost was the lab book's mark, not the quote prelude: every cycle marked all ~430 open lab positions (169-210 s) before any sleeve was checked for work. Fixed by marking only when a sleeve has work, and then once ([`lab_sleeves_mark_only_with_work_2026_12.md`](lab_sleeves_mark_only_with_work_2026_12.md)).

## 2026-12-07: first L5/L7 fill day, measured, and a summary line for the step

**What was seen (live Mac, daemon on `1c539cbc9`).** The 09:51 ET cycle's `LabSleeveStep` ran 10:21:42 to 10:38:33
(1011.4 s), with no log line of its own until the runner's "finished in". The start-of-day equity line came at
10:28:04 and the first lab fill at 10:28:05 (6.4 minutes after the step began); then 632 fills ran to 10:38:33
(L5 losers 50, L7 all_reporters 479, L7 top_surprise 103; all `filled`, all `cap_basis` `adv_participation`, 0 deferred
per `lab_sleeves_status.json`). 632 orders in 628 s is the 60/min pacer, as root cause 3 above says.

**The 6.4-minute gap, from the code (not yet from a timing):** with work, the step first marks the whole lab book at live
quotes (about 1,100 open positions from the 12-01 fills; the 2026-12-03 fix made this once per cycle with work, not zero),
then runs the serial quote prelude for every target and held name of the sleeves with work (about 630 here, since L5 and L7
held nothing). At roughly 0.3 s per quote, that is about 190 s plus about 190 s. The new summary line (below) times each
phase, so the next fill day replaces this estimate with a measurement.

**The 2027-01-04 estimate above under-counted L7.** The table assumed "a few" L7 orders; its first fill was 582
(all_reporters holds every recent reporter, about $10 a name). L7's later fills depend on how many names report in each
window, so the 01-04 count is still unknown; re-run `scripts/lab_sleeves.py --preview` on the Mac before that day.

**Fix (observability only, `execution/lab_sleeves.py`).** A run with work now logs one INFO line in the rule-arm/module
sleeves' shape plus phase timings, e.g.
`lab sleeves: 12 sleeves, 3 with work, 632 orders submitted (filled 632), 0 deferred; mark 190.2 s (1100 positions),
quotes 191.0 s (632 of 632), orders 629.5 s; step 1011.4 s (session 2026-12-07)` (illustrative numbers). A run where every
sleeve is skipped logs `lab sleeves: N sleeves, none with work this cycle (session ...): nothing marked or quoted`. The same
figures go into `LabSleeveReport.timings` and so into `lab_sleeves_status.json`. A missing or non-finite timing prints
`n/a`, never 0. No order, plan, quote or fill rule changed. Tests: `tests/test_lab_sleeves.py` (the six
`summary`/`timings` tests at the end). Batch review 26 (same day) added `ledger reads X s` after
the mark (the lab-DB closed-trade and income reads, no longer counted in `mark_s`, br007) and `, M not sent (...)` after
the submitted count when a kill-switch refusal or a pre-broker exception stopped an order (br006).

## 2026-12-20: the check-only pass and the double quote fetch

**Status: fixed in code (plan `.claude/lab_sleeve_cycle_speed_implementation_plan.md`). Paper only.**

**What the summary line showed** (cycle profile of the live log, warm weekday cycles):

| Cycle | Orders | mark | quotes | step |
|---|---|---|---|---|
| 12-17 10:16 | 160 | 120.4 s | 139.8 s (487 of 489) | 393.9 s |
| 12-17 11:16 | **0** | 99.4 s | 131.0 s (487 of 487) | 230.5 s |
| 12-18 10:16 | 52 | 93.2 s | 126.8 s (489 of 491) | 237.8 s |
| 12-18 11:16 | **0** | 93.9 s | 131.1 s (488 of 488) | 225.3 s |

**Cause 1: a check-only cycle.** A fill day's `status.json` got `done` only when a cycle computed no orders.
The cycle that placed the orders could not close the day, so the next cycle marked the whole lab book and
re-quoted every name just to find nothing to send: about 225-230 s every weekday at 11:16.

**Cause 2: the same quotes fetched twice.** The live mark (`PaperAccountStore._resolve_position_prices` ->
`CompositeProvider` -> `FMPProvider`) fetches a `/quote` for every held name and keeps each usable answer in
`FMPProvider._quote_memo`. A minute later the planning prelude asked FMP again for most of the same names,
one at a time through the shared 0.25 s throttle (487 x 0.25 s ~ 122 s, measured 127-140 s). `/batch-quote`
is not in the plan, so concurrency or batching could not help; only not asking twice could.

**Fix.**
1. `run_lab_sleeves` settles a fill day in the cycle that fills it: when every order of a sleeve filled
   (`_settled_after_fills`), it re-reads the sleeve's quantities from the lab ledger
   (`open_positions_by_strategy`, a table read, no quote and no mark) and runs `remaining_orders` on them
   with the cycle's prices. Nothing left means `done`, with `done_reason: "settled_in_cycle"`. Any order not
   filled, a failed read, a halt, or preview leaves it to the next cycle exactly as before.
2. The prelude calls `FMPPaperBroker.get_planning_quote`: inside a pipeline cycle it first takes the cycle's
   own `/quote` answer for the name (`CompositeProvider.peek_recent_fmp_quote` ->
   `FMPProvider.peek_quote_payload`: at most `CYCLE_QUOTE_REUSE_SECONDS` (480 s) old, no request, only when
   FMP serves quotes), through the same rules as a fresh quote (finite positive price, vendor timestamp
   within `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`); otherwise it fetches as before. Each plan lists the names
   whose size came from a reused quote (`quotes_reused`), and the summary line adds `, N reused`.
   **Fills are unchanged**: every order still fetches its own quote (`submit_order` never reads the memo).

**Disclosed trade-off (operator, 2026-12-20).** A plan's share counts can now be sized on a quote up to
8 minutes old instead of seconds old. The frozen plan records which.

**Expected effect (an estimate until a fill day is profiled):** the 11:16 pass logs "none with work"
(about 225-230 s saved, from the measured passes above); the 10:16 prelude saves up to about 130 s,
depending on how many target names the mark already priced (`quotes_reused` will show it).
Tests: `tests/test_lab_sleeve_cycle_speed.py`.
