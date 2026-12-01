# L10: insider purchase and selling counts (entry tilt and exit flag)

Status: registered 2026-12-01 (operator decision of 2026-12-01, "register L10",
approved as a backtest-only study that helps make a decision). **Backtest only.
There is no paper sleeve and no live trading arm, and none is created unless a
later dated amendment, written after a pass, says so. A pass adopts nothing by
itself.** Nothing here touches scoring, sizing, exits, the queue or a setting.
Shared lab rules: [lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Two questions, each with one fixed definition, asked of FMP's quarterly insider
purchase and sale counts on the lab universe:

1. **Entry tilt.** Do names with net insider buying earn more, net of costs,
   than matched names without it (same sector, size third and 12-1 momentum
   third)?
2. **Exit flag.** Does holding the equal-weight universe *minus* names with
   abnormal insider selling beat holding the whole universe, net of costs,
   with a drawdown no worse?

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1: top 500 by 60-session
dollar volume, rebuilt at each rebalance), 2005 to 2026 if the coverage-only
pass allows it (see "Order of work"). Same bars, `TieredCostModel` costs and
timing as every other lab group. Inference: `validation/lab_stats.py`.

**Data: FMP quarterly `/insider-trading/statistics`**, as archived in the
`insider_stats` table (`data/fmp_feeds_market.py`, `data/historical_store.py`).
Per (symbol, year, quarter) the study reads **only `total_purchases` and
`total_sales`**, which are transaction counts. **`acquired_disposed_ratio` is
never read**, and neither are the acquired/disposed counts or share totals: they
mostly record awards, option exercises and tax withholding, so they measure the
vesting calendar, not buying.

The study reads one frozen export of the archive (taken once, after the
insider-stats honesty fix below merges) into an operator-owned file with a
recorded timestamp and SHA-256 hash. The live `insider_stats` table is never
read during the study. This registration makes no new download.

## Known weaknesses (disclosed now, before any return is read)

1. **Counts only.** A purchase count is transactions, not people or dollars:
   one director's buy filled in five lots counts 5.
2. **No role, size or 10b5-1 information.** A $20k token buy equals a $5m buy,
   a 10% holder equals an officer, and scheduled plan sales look like
   discretionary ones. The sales count partly measures how a plan slices orders.
3. **Staleness of 45 to 135 days.** The quarter is usable from quarter end plus
   45 days and is then held until the next rebalance, so the signal is 45 to 135
   days old. Published purchase effects are strongest in the first months.
4. **Restatement is unverifiable before `insider_stats_versions` existed.**
   `upsert_insider_stats` was `INSERT OR REPLACE`, so every pre-existing number
   is "as FMP states it now" (oldest fetch 2026-08-12), and the same gap L7
   found in `/earnings`. Amended or late filings and mistyped transaction dates
   can change an old quarter after day 45. The version table (from the honesty
   fix) will measure the rate going forward only.
5. **Universe hindsight and survivorship, and which way it points.** The 555
   archived symbols are today's tracked universe (holdings, watchlist, scan
   candidates chosen on recent strength), with full history backfilled on first
   fetch; whether FMP serves delisted names is unknown; ticker reuse cannot be
   told apart (`cik` was not stored); sector labels are today's. Insiders buy
   most in beaten-down names, and the ones that still exist bounced, so **the
   bias flatters the treatment, and lab_README.md rule 1's "mostly cancels in
   d_t" does not hold for this signal.** Every read also reports 2015 to 2026
   alone, and a symbol without a real row is unmeasured, never a zero.
6. **One vendor version.** A null result will not prove that finer data would
   fail; the kill rule below is set in advance for that reason.

## Junk filter (fixed now)

Keep a row only if all hold: `source = 'fmp'`; quarter is 1 to 4; year is 2004
or later; quarter end + `FMP_INSIDER_MIN_LAG_DAYS` (45) is on or before the
signal date. The last condition also drops the rows dated 2027 to 2031 and the
sentinel rows (`fmp-no-data`, year 0, quarter 0). The count dropped by each
reason is reported, in that order, each row under the first rule it fails.

## Point-in-time join

Quarter Q of year Y is usable from the **first session on or after the calendar
quarter end + 45 days** (the live rule). Signal at that close, trade at the next
session's close, returns from the session after (lab_README.md timing rule).
Rebalance four times a year, on those dates, equal weight, hold to the next
rebalance. Calendar quarter ends, and the bar date, never the machine's date.
Perturbation test: change any row whose quarter end + 45 days is after date t
and assert the book up to t is identical.

## Sparsity rule

A missing row is not a zero. A symbol-quarter counts as a measured "no
activity" only if the symbol has **at least one real row in the previous 8
quarters**; otherwise it is unmeasured and the name is left out of both arms for
that quarter. Whether FMP omits quarters with no transactions is unknown; the
coverage pass must show it.

## Arms and the two primary tests

| Test | Flag (fixed now) | Treatment | Control |
|------|------------------|-----------|---------|
| (a) entry tilt | **Net buying:** `total_purchases >= 2` and `total_purchases > total_sales` in the newest usable quarter | Flagged names, equal weight, held to the next rebalance | For each flagged name, the unflagged names in the **same sector, size tercile and 12-1 momentum tercile**, weighted to match the flagged book |
| (b) exit flag | **Abnormal selling:** `total_sales >= 5`, `total_purchases = 0`, and `total_sales` at least 3 times the symbol's own median over the previous 8 usable quarters | `flag_out`: the equal-weight universe minus flagged names, for the quarter after the flag | The equal-weight universe (`lab/control/equal_weight`'s rule) |

Comparing a name with its own past is the only defence against plan sales that
this data allows. The sector, size and momentum measures are fixed in a dated
note with the coverage-pass code, before any return is read; they are not tuned.

**"Better exit" means**: `flag_out` beats the equal-weight universe net of
costs (d_t > 0), **with a maximum drawdown no worse than the equal-weight
universe's**. In plain terms, selling a flagged holding must have avoided a
loss, after costs, compared with keeping it.

## Primary metric

- (a) d_t = treatment net daily return minus matched-control net daily return.
  Matching on sector, size and momentum makes "beyond momentum and size" part of
  the primary number.
- (b) d_t = `flag_out` net daily return minus equal-weight net daily return.

**Incremental-value check (entry tilt, a second required condition).**
Regress test (a)'s d_t on the lab's existing long-short series: L1 momentum, L3
quality, L5 reversal, L6 low volatility and L8 value (quality and value from
2010). The **intercept must be positive**. An edge those five explain is not new.

Reported with them, not deciding: flagged names' 63-session return against
their matched controls, their 5th-percentile outcome, both arms' maximum
drawdowns, the share of symbol-quarters flagged, turnover, and each arm against
`lab/control/random`.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7, `validation/lab_stats.py`). Quarterly flags cluster in
earnings seasons; 20-day blocks keep a season's days together.

## Multiple-testing budget

- **Two primary tests**, one configuration each, **one-sided alpha = 0.025
  each**. DSR is computed with `n_trials = 2`.
- **At most four exploratory variants, named now:** (1) a 30-day lag instead of
  45; (2) `total_purchases >= 1` instead of `>= 2`; (3) 2015 to 2026 only;
  (4) ex-financials. **They cannot change a verdict.** Any variant added later is
  a dated amendment, recorded before it is run.
- The lab's ledger gains two entries (the two tests, 0.025 each). Neither is an
  adoption. The shared guard (Holm at m = 8, the L9 lottery) is written for the
  groups that can adopt, L1 to L8; L10 can adopt nothing, so it is not added to
  that family, and its own alpha above stands.

## Pass criteria (a pass is a proposal for the next step, nothing more)

**Test (a), entry tilt, passes only if all hold:**
1. Lab rule 4 as the other groups word it: DSR > 0.95 (one trial per the budget
   above, `n_trials = 2`), net Sharpe > 0.5, max drawdown < 30% (the drawdown leg
   as lab_README.md rule 4 stands on the read date, including its recorded
   relative-to-SPY alternative for lab gate runs; this study adds no leg of its
   own); PBO is **not measurable** for a single configuration and is reported as
   such, never as a pass.
2. d_t > 0 with one-sided **p < 0.025**.
3. A **positive intercept** in the incremental-value check.
4. The **2015 to 2026 d_t is non-negative**.

**Test (b), exit flag, passes only if all hold:** d_t > 0 with one-sided
**p < 0.025**, and `flag_out`'s maximum drawdown no worse than the control's.

**What a pass buys.** Only the next step: rebuilding the same test on Form 4
transaction rows using filing dates, then paper sleeves. Each needs its own
operator decision and a dated amendment here. A pass on the aggregate adopts
nothing.

## Order of work

1. **The insider-stats honesty fix merges first** (branch
   `fmp-insider-stats-honesty`): an undefined ratio stored as NaN rather than
   0.0, the diagnostic column replaced by `total_purchases` and `total_sales`,
   the read-back moved out of the budgeted loop, `cik` stored, and the
   append-only `insider_stats_versions` table.
2. **A coverage-only pass, with no returns read.** Per year: the share of
   universe names with any row, the share of symbol-quarters with a purchase, the
   share with abnormal selling, flagged names per quarter, the junk-filter drops
   by reason, the fetch-date distribution of the rows, and whether FMP omits
   quarters with no transactions. **Stop if there are fewer than 8 usable years,
   or a median under 25 flagged names per quarter.** The table goes here as a
   dated note before any return is computed.
3. **The two backtests**, frozen reads.
4. **The result is recorded in `docs/VALIDATION_STRATEGY_FIX_LOG.md` either way**,
   a FAIL included.

## Kill rules (from the design's section 4, verbatim)

**A fail on the aggregate drops insider data from consideration for 12 months;
it is not by itself a reason to build the transaction-level (Form 4) version.**

| Idea | Killed by |
|---|---|
| Entry tilt | Coverage under 8 years or under 25 flagged names per quarter; d_t against the matched control not above 0 at p < 0.025; intercept not positive; 2015-2026 d_t negative; gate fail. |
| Exit flag | `flag_out` d_t not above 0 at p < 0.025; flagged names do not underperform their matched controls; the flag fires on more than 25% or fewer than 1% of symbol-quarters. |

Stated before any data was read: the entry tilt is more likely than not to
fail, and the exit flag is very likely to fail. The strongest argument against
is that the published effect comes from what this table removes (who traded,
how much, how recently, whether routine), and sales are widely found
uninformative even with full data.

## What is unchanged

No scoring, sizing, exit, queue or setting changes. No signal module, strategy,
Pilot, webapp screen or model is added. No new downloads: the study reads the
archive that exists. Nothing in `advisory.py`, `Insider_Buy_Sell_Ratio` or any
live column is altered by this registration, and no other group's arms, rules,
read dates or gates change.

## Honest data gaps

- The archive covers today's tracked symbols, not the lab universe at every past
  rebalance. A universe name with no archived rows is unmeasured and reported in
  the coverage pass. Any fetch to fill that gap is a new download and needs a
  dated amendment first.
- About half the table's rows have not been refreshed since August 2026; the
  coverage pass reports the fetch-date distribution, and a stale row is read as
  stored.
- Today's sector labels on old dates, and survivorship (weakness 5 above).

## Dated notes

- 2026-12-01: registered, backtest only. Design read at `origin/main`
  `aa207240`; one symbol (AAPL) was checked against FMP's transaction rows and
  live-table counts were read read-only. No price or return was read. The
  coverage-only pass has not run.
- 2026-12-01 (coverage pass built; the three matching measures fixed before any return was read; append-only).
  The coverage-only pass (`scripts/lab_backtest.py --study l10 --coverage-only`, `validation/lab_insider.py`)
  reads the frozen export `insider_stats_export_2026-12-01.csv` (33,509 rows, SHA-256
  `873552d70a2aa5a6eafde7c23f319e3cd1c01e346c70004cbdab2eb821eaf11f`, taken 2026-12-01T22:40:12Z on the
  operator's Mac; the pass refuses a file with another hash and never opens `insider_stats`). It reads only
  `total_purchases` and `total_sales`, an empty cell is NULL, and it computes no return and no momentum.
  Readings the registration left open, fixed with that code before any data was read:
  (1) the universe is lab rule 1 (top 500 by 60-session dollar volume) rebuilt on each rebalance date, the first
  session on or after each calendar quarter end plus 45 days (a date is kept only if a later session exists);
  (2) a **real row** passes junk-filter rules 1 to 3 and is usable on the date; a row with a NULL count is real
  (it shows coverage) but its quarter is unmeasured; a sentinel (`fmp-no-data`) fails rule 1, which comes first, so
  the registration's remark that rule 4 "also drops the sentinels" is overtaken by the stated order (each row under
  the first rule it fails) and is reported under rule 1; the by-year drop table judges rule 4 at the last bar;
  (3) the sparsity rule: for the newest usable quarter Q, a quarter with no row is a measured "no activity" only if
  the symbol has a real row in Q-8 to Q-1, else the name is unmeasured and left out of every share;
  (4) the abnormal-selling baseline is the median of `total_sales` over Q-8 to Q-1 with a missing quarter read as 0
  (the symbol passed the sparsity rule) and a NULL-count row left out; a symbol with no real row in Q-8 to Q-1 has no
  baseline and cannot be flagged; (5) the STOP rule: the registration's "usable year" is not defined, so a usable
  year is a rebalance year in which every rebalance has at least one measured symbol-quarter, and the median is over
  all rebalances of the flagged names per quarter; the 25 decides on the net-buying flag and is stated for the
  abnormal-selling flag too (informational, the exit flag's own kill rule is its firing rate, reported).
  **Matching measures for the later backtest** (fixed now, not tuned): **sector** = `default_sector_map()` labels
  (`forecasting/data/ticker_sectors.csv`, today's labels on old dates, disclosed in weakness 5; a name with no label
  is its own "(no label)" group and has no match from another sector); **size** = tercile of the 60-session
  dollar-volume (the universe rule's own measure) within the rebalance universe on the signal date, because no
  point-in-time market capitalisation series covers 2005 to 2026 (`fundamentals_history.market_cap` is an archive of
  recent snapshots, and share counts reach back only through EDGAR from about 2009; not checked against the live
  database in this pass); **momentum** = 12-1, close 21 sessions before the signal date divided by the close 252
  sessions before it, minus 1, on dividend-adjusted closes, tercile within the rebalance universe (a name without 252
  sessions of history has no momentum and is unmatched). Terciles are cut on the whole rebalance universe, not on the
  measured names. **What is unchanged:** the question, flags, junk filter, point-in-time join, arms, primary metric,
  inference, multiple-testing budget, pass and kill rules, the two primary tests and the four named exploratory
  variants are exactly as registered; no return, momentum or book was computed or read; there is still no paper arm.
  The coverage table from the Mac run goes in a later dated note, before any return is computed.
- 2026-12-01 (second note, same day, still before any data or return was read): the "usable year" in the STOP
  rule is tightened. A usable year is a rebalance year in which **at least half of the rebalance universe is
  measured (sparsity rule) at every rebalance** that year (`STOP_MIN_MEASURED_SHARE = 0.5`), replacing "at least one
  measured symbol-quarter", which one name in 500 would satisfy and so could never stop the study. Nothing else
  changes: the 8-year floor, the 25-name median on the net-buying flag, the flags, the junk filter, the
  point-in-time join, the matching measures, the arms, the tests, alpha and the pass criteria are as registered.
- 2026-12-01 (abnormal-selling baseline needs 4 real quarters; operator decision on batch review 15 finding br15-006,
  made before any return or any coverage table was read; append-only). Reading (4) of the coverage-pass note let a
  symbol with one real row in Q-8 to Q-1 be flagged: with the seven other quarters read as 0, its baseline median was
  0, so the abnormal-selling flag reduced to "at least 5 sales and no purchases" for sparse and recently listed
  names, a different signal from selling well above the name's own normal. From this note a symbol is flagged for
  abnormal selling only when at least **4** quarters in Q-8 to Q-1 have a real row with a finite `total_sales`
  (`L10Params.abnormal_sell_min_history_quarters`); a missing quarter still reads as 0 in the median, and a
  NULL-count row is still left out and does not count toward the 4. A name below the 4 stays measured for the
  net-buying flag and the purchase share; it just cannot carry the selling flag. The coverage pass started earlier
  on 2026-12-01 was stopped before it printed anything and is re-run under this reading. Nothing else changes: the
  sparsity rule, the net-buying flag, the 3x multiple, the 5-sale floor, the junk filter, the point-in-time join,
  the usable-year rule, the STOP rule, the arms, the tests, alpha and the pass criteria are as registered.
