# L8: sector-neutral value (earnings yield)

Status: registered 2026-11-25 (operator decision of 2026-11-25, recorded in
[lab_README.md](lab_README.md)). Backtest in phase 1; paper trading starts only
if the treatment arm passes the gate, at the first fill after the read freezes
(dated note of 2026-11-30, later). Shared lab rules:
[lab_README.md](lab_README.md). Template: [README.md](README.md).

## Question

Does holding the cheapest fifth of each sector by earnings yield, from
point-in-time SEC filings, earn more net of costs than holding the whole lab
universe at equal weight?

## Evidence source

(d) Lab sleeve `lab/l8_value/cheap`, $5,000, plus its backtest. Control: the
shared `lab/control/equal_weight` arm (as L5 and L6; see
[l5_short_term_reversal.md](l5_short_term_reversal.md)). Universe: the lab
universe, rebuilt point in time at each rebalance.

Backtest span: 2010 to 2026, the same as L3 and for the same reason: the
inputs come from EDGAR XBRL facts, which are unreliable before about 2010
(`data/sneqr_quality_facts.py::SNEQR_BACKTEST_START`).

## Arms

| Arm | Rule | Role |
|-----|------|------|
| equal_weight (shared, `lab/control/equal_weight`) | Every name in the lab universe, equal weight, fully invested, monthly | control |
| cheap | Quarterly (first regular-hours cycle of January, April, July and October). Earnings yield E/P = trailing-twelve-month net income ÷ market value. Within each sector peer group, enter the top 20% by E/P (rounded, at least one name per group), exit only below the group's top 40% (buy/hold band); equal weight across all held names, fully invested | treatment |

The one thing that differs is the value selection. Selecting *within* each
peer group makes the book's sector mix follow the universe's, so the test is
about cheapness, not about owning whichever sector is cheap (the "sector-
neutral" in the question). A name with negative earnings has a negative E/P
and ranks at the bottom of its group, which is the standard treatment (it is
not left out and not given a filler value). A name missing either input is
not ranked. Nothing is tuned; quarterly matches L3 and the filing cycle.

**One signal, not two.** The question allowed earnings yield or free-cash-
flow yield. Testing both as primary would add a tenth test to the lab's
multiple-testing count; earnings yield is chosen because every input is
already in the repo's EDGAR path. FCF yield is exploratory only (see gaps).

## Inputs and point-in-time handling (reusing what L3 built)

- **Net income, TTM:** `NetIncomeLoss` (fallback `ProfitLoss`) over a
  twelve-month period, via `data/fundamentals_crosscheck.py::edgar_flow_ttm`,
  the same concept group and function `data/sneqr_quality_facts.py` uses for
  L3's accrual input. A fact counts from its SEC **filed** date, never its
  period end.
- **Shares outstanding:** `data/edgar_fundamentals.py::extract_shares`
  (`dei:EntityCommonStockSharesOutstanding`, falling back to
  `us-gaap:CommonStockSharesOutstanding`), latest filed on or before the
  signal day.
- **Market value:** those shares × the **as-traded** close on the signal day.
  Not `fundamentals_history.pe_ratio`: that ratio is priced on the filing
  day, so it goes stale between filings, and the daemon's daily rows exist
  only since it started collecting.
- **Age limit:** a filing more than 400 days old on the signal day is missing,
  as in L3's 2026-11-25 note.
- **Splits:** shares are read in the units of the filing; a split between
  the filing and the signal day is detected from as-traded against adjusted
  closes (the L3 method: more than 25% apart) and the share count is scaled
  by it.
- **Sectors:** `signals/sector_quality_rank.py::sector_peer_groups`, today's
  `ticker_sectors.csv` labels applied to all of history (the approximation
  L3 and the SNEQR adapter already document). A name with no sector label is
  not ranked.
- **Timing:** signal at the last session of March, June, September and
  December; trade at the next session's close; data from 2009 so windows are
  warm; the comparison starts at the first fill on or after 2010-01-01.
- **Coverage first:** as in L3, a `--coverage-only` pass prints E/P coverage
  by year and by sector before any return is computed; the table goes here
  as a dated note.

## Primary metric

d_t = cheap's net daily return − equal_weight's net daily return
(lab_README.md rule 6).

Exploratory, cannot change the decision: FCF yield as an alternative signal,
book-to-market, the value book's overlap with L3's quality book (value and
quality tend to be negatively correlated, so a 50/50 mix is reported),
turnover, the arm against `lab/control/random`, and the 2015 to 2026
sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, one-sided
(lab_README.md rule 7).

## Minimum n, with the power math

A sector-balanced fifth of the universe against all of it: ρ ≈ 0.85 is
assumed, to be measured.

- Backtest, 2010 to 2026 (about 16 years): detects
  ΔSR ≈ 2.487 × √0.3 / √16 ≈ 0.34.
- Paper, 12 months: detects only ΔSR ≈ 1.36; fidelity check only.

Value had a long losing stretch from about 2007 to 2020 in US large caps
(Israel, Laursen and Richardson 2021 discuss it), most of this window, so
an inconclusive or negative backtest is a plausible outcome.

**Planned n: the 2010 to 2026 backtest, and 12 months of paper days.**

## One fixed-horizon read

- Coverage, then backtest read: end of phase 1, as dated notes here.
- Fidelity read: 2027-04-01 (one quarterly rebalance will have happened).
  Edge read: 2028-01-03. Both move to three and twelve months after the
  actual start if paper trading starts later.

## Decision rule

Adopt cheap only if, per lab_README.md: its backtest passes the harness gate
(DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%; PBO not measurable for a
single-configuration arm) and beats equal_weight on d_t with one-sided
p < 0.05, its 12-month paper d_t is not significantly negative (one-sided
p > 0.10 for "worse"), and its fidelity read passed. Drop if paper d_t is
significantly negative or fidelity fails twice. If the operator signs off
the multiple-testing guard proposed in lab_README.md before this group's
backtest read, the backtest p-value must also pass it.

## What counts as inconclusive

Anything else. Run 12 more months with no change, read again.

## Honest data gaps

- **No EDGAR before about 2010**, so this group's backtest is 16 years, not
  21, and its power is lower than L1's.
- **Share classes.** `dei:EntityCommonStockSharesOutstanding` is reported per
  class for multi-class filers (for example GOOGL/GOOG, BRK). Phase 1 must
  sum the classes or the market value is understated and E/P overstated.
  Until that is coded, names whose cover page reports more than one class
  are not ranked, and the count is reported in the coverage table.
- **FCF yield needs capex**, which is not in the SNEQR concept list
  (`SNEQR_US_GAAP_CONCEPTS`). Phase 1 can add
  `PaymentsToAcquirePropertyPlantAndEquipment` for the exploratory FCF
  number; it never feeds the primary rule.
- **IFRS filers.** Net income can be read in `ifrs-full` (in USD) the way
  the SNEQR code reads its IFRS concepts, but `extract_shares` reads only
  `dei` and `us-gaap`. An IFRS filer with no `dei` share count is not ranked;
  the count is in the coverage table.
- Today's sector labels on old dates, and survivorship before 2015
  (lab_README.md rule 1).

## Dated notes

- 2026-11-25: registered, with the shared `lab/control/equal_weight` control.
- 2026-11-27 (phase 1 code, before any backtest data was read): the coverage
  pass is `scripts/lab_backtest.py --study l8 --coverage-only` with
  `validation/lab_value.py`. It computes no return; without
  `--coverage-only` the study exits "not built yet" (the `cheap` book and
  the share-class sums are lab plan PR 4). How the rules above are read,
  fixed now:
  1. Data. EDGAR company facts for every name ever in the quarterly
     universe, through `data/edgar_fundamentals.py` (its SEC throttle),
     trimmed to the net income and share-count concepts and saved to an
     operator-owned file (`--facts-cache`, its own cache kind; a file of
     L3's kind is refused, never overwritten). Bars start in 2009.
  2. Net income. "`NetIncomeLoss` (fallback `ProfitLoss`)" is read the way
     `data/sneqr_quality_facts.py` reads that concept group for L3: of the
     two TTMs (`edgar_flow_ttm`), the one whose period ends later, a tie
     going to `NetIncomeLoss`, so a filer that stopped tagging one is not
     held on a stale year. A filer with neither concept in us-gaap is read
     in `ifrs-full` (`ProfitLoss`, USD only).
  3. Age. Each input's own SEC filed date counts: for a TTM, the latest
     filed of its parts; for shares, the point `extract_shares` read. More
     than 400 days before the signal day is missing.
  4. Shares. `extract_shares` returns `0.0` for "none": that is missing,
     never zero shares. Its value is used; the filed date and the class
     count come from the same point (`edgar_latest_instant`, which it
     calls, in its dei-then-us-gaap order).
  5. Multi-class. A dei cover page that reports more than one distinct share
     count for the same date in the same filing (accession) is a multi-class
     filer: not ranked, counted. Only dei can show this; a count from the
     us-gaap fallback cannot.
  6. IFRS without dei. A filer read in `ifrs-full` with no dei share count
     filed by the signal day is not ranked, counted, even if a us-gaap count
     exists.
  7. Splits. The share count is in the units of its filing date; the split
     factor from that date (the latest session on or before it) to the
     signal day scales it. A filing older than the first bar cannot be
     checked for a split, so that name is not ranked (`no_split_data`).
  8. Price. The as-traded close on the signal day itself; a missing close is
     not carried (`no_price`).
  9. Coverage. Each name gets one status per signal day, the first that
     applies (error, no facts, multi-class, IFRS without dei, no net income,
     stale net income, no shares, stale shares, no split data, no price, has
     E/P). "Ranked" is has E/P and in a `sector_peer_groups` group of that
     day's members; a negative E/P is ranked. The by-year table averages each
     share of members over the year's rebalances; the by-sector table pools
     every rebalance per `ticker_sectors.csv` label.
- 2026-11-27, later (operator decisions recorded in
  [lab_README.md](lab_README.md), items 1 and 2; nothing above is edited by
  this note).
  1. Gate: this group's control is `lab/control/equal_weight`, and rule 4
     stops a group whose control fails. So L8 paper trades from
     2027-01-04 only if the treatment arm and lab/control/equal_weight
     both pass the gate, not on the treatment arm alone: without its
     control on paper the group's paper d_t could not be measured.
     `lab/control/random` is a sanity floor only; its gate result never
     stops this group.
  2. Guard: the multiple-testing guard the decision rule above calls
     "proposed" was signed off on 2026-11-25, before any backtest read, so
     its condition is met. The backtest p-value must also pass (A) Holm with
     m fixed at 8, and the treatment arm must pass (B) beat the L9 lottery's
     90th percentile.
- 2026-11-27, relative drawdown leg (operator decision recorded in
  [lab_README.md](lab_README.md); nothing above is edited by this note). The
  backtest gate's drawdown leg (rule 4, "max drawdown < 30%") now also
  passes when the arm's max drawdown is no more than 15 points deeper than
  SPY's over the same days.
  The other legs are unchanged, and the decision rule is otherwise as
  written. Recorded before any return of this group was computed.
- 2026-11-27 (coverage pass, before any return was computed): `python -m scripts.lab_backtest
  --study l8 --bars-cache <cache> --facts-cache <cache> --coverage-only`, exit 0. It ran on the
  operator's machine at `origin/main` `393f637f1`. Inputs: real FMP bars from 2009-01-01 to
  2026-11-27, and EDGAR company facts for the 752 names ever in the quarterly universe (732
  cached; 20 came back failed or empty, including `WBD` and `VEOEY` with no CIK, and are
  "no facts" here). Universe: 71 rebalances, **0 short of 500**. No return was computed.

  Share of members by year (each share averaged over that year's rebalances; "ranked" is has E/P
  and in a sector peer group):

  | Year | Ranked | Has E/P | Sector label | No net income | No shares | Stale shares | IFRS no dei | Negative E/P |
  |---|---|---|---|---|---|---|---|---|
  | 2009 | 1.05% | 1.15% | 75.15% | 90.50% | 0.00% | 0.00% | 6.15% | 0.20% |
  | 2010 | 43.45% | 46.65% | 76.80% | 44.20% | 0.70% | 0.00% | 6.45% | 3.50% |
  | 2011 | 63.50% | 72.65% | 77.35% | 14.60% | 2.80% | 1.35% | 6.55% | 3.05% |
  | 2012 | 66.95% | 77.75% | 78.20% | 7.90% | 3.05% | 2.00% | 6.55% | 3.50% |
  | 2013 | 68.20% | 78.50% | 79.50% | 8.05% | 2.95% | 1.95% | 5.60% | 5.85% |
  | 2014 | 69.45% | 79.80% | 80.35% | 7.30% | 2.90% | 2.00% | 4.90% | 3.15% |
  | 2015 | 71.20% | 80.80% | 82.50% | 6.45% | 2.95% | 2.50% | 4.30% | 4.45% |
  | 2016 | 71.80% | 80.95% | 83.35% | 6.10% | 2.95% | 2.70% | 3.90% | 6.50% |
  | 2017 | 71.85% | 80.70% | 83.55% | 5.20% | 3.50% | 2.85% | 3.65% | 5.80% |
  | 2018 | 74.00% | 82.60% | 85.60% | 5.10% | 3.80% | 3.35% | 1.25% | 6.10% |
  | 2019 | 76.30% | 84.10% | 86.75% | 4.75% | 3.80% | 3.10% | 0.70% | 4.20% |
  | 2020 | 78.45% | 85.30% | 88.60% | 3.70% | 4.00% | 3.25% | 0.60% | 8.25% |
  | 2021 | 78.35% | 85.00% | 88.65% | 4.15% | 4.00% | 3.45% | 0.50% | 8.30% |
  | 2022 | 78.60% | 85.10% | 88.30% | 3.65% | 4.55% | 3.40% | 0.60% | 4.25% |
  | 2023 | 79.55% | 85.65% | 89.35% | 3.40% | 4.60% | 3.45% | 0.40% | 5.25% |
  | 2024 | 80.85% | 86.15% | 89.90% | 3.40% | 4.45% | 3.50% | 0.40% | 3.90% |
  | 2025 | 81.05% | 87.50% | 89.05% | 2.45% | 4.30% | 3.45% | 0.40% | 3.65% |
  | 2026 | 80.20% | 87.33% | 87.60% | 2.80% | 3.93% | 3.73% | 0.40% | 3.13% |

  The other statuses (error, multi-class, no split data, no price) are 0.00% in every year; no
  facts is 0.80% to 2.20%, stale net income 0.00% to 2.75%.

  By sector, pooled over every rebalance (member-rebalances, share ranked): Basic Materials
  1,265, 86.40%; Communication Services 1,142, 51.49%; Consumer Cyclical 3,364, 78.57%;
  Consumer Defensive 2,185, 65.17%; Energy 1,295, 86.64%; Financial Services 4,147, 82.37%;
  Healthcare 3,572, 82.05%; Industrials 4,191, 89.53%; Real Estate 1,903, 77.88%; Technology
  4,699, 86.44%; Utilities 2,010, 88.66%; no label 5,727, never ranked (1,064 of them IFRS
  without dei). Names ever in the universe: 752, 501 with a sector label.

  What the table shows, recorded before any return:
  1. **2010 is thin.** Only 43% of members are ranked in 2010 and 64% in 2011, almost all for
     want of four quarters of tagged net income (XBRL was phased in from mid-2009). The
     registered comparison start (the first fill on or after 2010-01-01) is not changed by this
     note; the early books hold fewer names per sector.
  2. **About a quarter of member-rebalances have no sector label** (today's
     `ticker_sectors.csv` covers 501 of the 752 names), so they are never ranked, whatever
     their E/P. Communication Services and Consumer Defensive are the least covered sectors.
  3. **The multi-class count of 0 is not a measurement.** SEC's company-facts API leaves out
     dimensional facts, and a multi-class filer tags each class's cover-page count with a class
     dimension. So the "more than one dei count in one filing" test of item 5 above can never
     fire on this data. Checked in the cache: `GOOGL` has no dei count and falls back to the
     us-gaap total; `META`, `ABNB`, `DASH`, `LEN`, `STZ`, `EL`, `TTD`, `NET` and 21 others have
     no share count at all (these are the "no shares" column, not ranked); `BRK-B`'s only dei
     counts (2010 to 2011) are about 956,000 shares, the size of the Class A count; against the
     Class B price that understates the market value more than 1,000 times and would rank it
     as extremely cheap while the count is fresh. **Before this group's backtest read, lab plan PR 4 must
     detect share classes by a method that works on company-facts data** (for example a
     market-value cross-check against another source, or names sharing a CIK) and record it
     as a dated note here; until then the multi-class column reads 0 because it cannot see
     them, not because there are none.
- 2026-11-30 (lab plan PR 4: the share-class method and the book, before any return of this
  group was computed; nothing above is edited by this note). The read is
  `scripts/lab_backtest.py --study l8` (no longer coverage-only), with the book in
  `validation/lab_value.py::l8_schedules`; the live sleeve uses the same function.
  1. **Share classes: a market-value cross-check against FMP** (the first method the note above
     suggests). On each signal day the market value from the filing's share count (scaled for
     splits, times the as-traded close) must be within a factor of 1.25, either way, of FMP's daily
     market value for the same name (`/historical-market-capitalization`, through the shared FMP
     client, `data/fmp_client.py::historical_market_cap`; the latest FMP date on or before the
     signal day and at most 7 calendar days old). Outside the band the name is not ranked
     (`mv_mismatch`); with no FMP value it is not ranked either (`no_mv_check`, fail closed). FMP's
     value only vetoes a name, it never enters E/P. Checked through the FMP connector on
     2026-11-30, before any return: BRK-B's FMP value in mid-2010 is about $197 billion, the whole
     company, so its 956,000-share dei count (about $76 million at the B price) is caught; KO's
     history reaches 2009. The registered dei test (item 5 of the 2026-11-27 note) stays and still
     cannot fire on company facts.
     - **Why not "names sharing a CIK".** SEC's ticker map files preferred shares, notes,
       warrants and units under the issuer's CIK (BAC has 16 other tickers, DUK has DUKB, DUKU
       and a preferred), so a shared CIK does not tell a second common class from a preferred
       without a hand-made list, and restricting it to the lab's candidate symbols misses BRK-B,
       BF-B and LEN, whose other class is not a candidate.
     - **What it cannot see** (disclosed, not fixed): a one-class count that is within 25% of the
       whole (a minor second class), whose E/P is then off by less than 25%; and FMP's market value
       history itself, which is the vendor's reconstruction and cannot be checked point in time.
       The share of names each status takes is printed by year in the read and the coverage pass.
     - The factor 1.25 and the 7 days are chosen here, before any return; they are
       `L8Params.mv_band` and `mv_max_age_days`.
  2. **Counts.** "Rounded" is half up: the group's top 20% enters (n x 0.2 rounded, at least one)
     and a held name stays while in the group's top 40% (rounded the same way, never fewer than the
     entry count).
  3. **Groups.** `sector_peer_groups` of that signal day's members, as in the coverage pass; each
     group's names with an E/P (the share-class screen passed) are ranked best first, negative E/P
     last, ties by symbol. The band runs within each group; a held name that lost its E/P, its
     group or its membership is sold. Every held name gets an equal weight, fully invested.
  4. **Timing.** Signal at the last session of March, June, September and December, fill at the
     next session's close. The comparison starts at cheap's first fill on or after 2010-01-01 that
     holds names.
  5. **Control and gate.** `lab/control/equal_weight` is the shared monthly book on the monthly
     universe of the same bars, the arm L5 and L6 read. The read gates `cheap` and `equal_weight`
     (`LAB_GATE_BASIS`); the group paper trades only if both pass (the 2026-11-27 note), and this
     read's equal-weight verdict joins L5's and L6's for the shared arm
     (`execution/lab_eligibility.py`). `lab/control/random` is built for the exploratory
     comparison and is not gated here. FCF yield, book-to-market, the overlap with L3 and the 50/50
     mix are not computed.
  6. **Point in time.** Each signal day reads facts filed on or before it, the split index up to
     it, its own as-traded close and FMP values on or before it. A perturbation test changes every
     bar, filing and FMP value after a cutoff and finds every earlier fill bit-identical.
  7. **Coverage.** A coverage pass run from now on applies the screen too, so its table gains the
     two statuses. The coverage frozen on 2026-11-27 is not re-run.
  8. **Start.** Replaced by the note below (operator decision 3, 2026-11-30, later): the group
     starts at its first fill after its read freezes and passes, not on 2027-01-04. The scheduler
     freezes the read on its first nightly pass after this code is merged.
- 2026-11-30, later (operator decisions 3 and 4 of 2026-11-30 and the independent review of lab
  plan PR 4, written before the point-in-time check below was run, before any return of this
  group was computed and before the read froze; items 1 to 7 of the note above stand, item 8 is
  replaced by item 1 here).
  1. **Start (decision 3).** The group
     starts paper trading at its first fill after its backtest read freezes and passes the gate;
     its fidelity and edge reads move from the registered dates by the same amount
     (`execution/lab_registry.py::START_AFTER_FREEZE_RULE`). L8 is quarterly, so its first fill is
     the session after the first quarter-end signal day after the ET date of the read's
     `"l8_value frozen"` guard-log line, never before `PAPER_LAB_START_DATE`: a read frozen in
     December 2026 starts on 2027-01-04, which keeps the registered fidelity read 2027-04-01 and
     edge read 2028-01-03; a later read moves both by the same number of days
     (`reads_from_start`). The eligibility record carries the start and both dates. This replaces
     "Unchanged: 2027-01-04" above.
  2. **No read is frozen on a partial fetch (decision 4(a); review lr009/lr024).** `--freeze`
     refuses, with nothing written and no return computed, when any member's FMP market-value
     fetch failed (`None`; FMP's real empty list is an answer, `no_mv_check`) or any member's EDGAR
     company-facts fetch failed (the lab's fetch now returns `None` for a failed fetch, the
     ticker map not loading, the breaker open, a 429/5xx or a transport error, and `{}` only for
     a name EDGAR has no facts for: not in SEC's ticker map, or a 404). The scheduler logs an
     `"l8_value freeze refused"` guard-log line (never `"frozen"`) and retries on its next pass.
     Every L8 read records `fetch.facts` and `fetch.market_caps`. A frozen read also needs the gate
     and the registered 2009-01-01 data start (review lr011).
  3. **No live target from a partial fetch (decision 4(a); review lr007/lr023).** On a signal
     night when any member's facts or market-value fetch failed, the builder writes no L8 target
     (an error, retried next pass), so a failed fetch never becomes `no_mv_check` / `no_facts` and
     never sells a held name.
  4. **The point-in-time check of FMP's market value history (decision 4(b)), registered now,
     before it is run.** The share-class screen trusts FMP's daily market value for every past
     signal day. If FMP rebuilt that history from today's share count times the old price (not
     point in time), the gap between the filing's market value and FMP's grows the further back
     the signal day is, because share counts drift a few percent a year through buybacks and
     issuance. Before this PR merges, the operator runs `scripts/lab_backtest.py --study l8
     --coverage-only` on the real caches (copied to an isolated folder, so the scheduler's cache
     is never written) with `--coverage-table`, which writes the cross-check by year
     (`validation/lab_value.py::mv_check_by_year`) and this verdict (`pit_verdict`). Over the
     names that reach the cross-check with an FMP value, per year and pooled: the median and 90th
     percentile of |ln(filing MV / FMP MV)|, the mismatch rate (`mv_mismatch` over names checked),
     and the no-check rate (`no_mv_check` over names reaching the screen). **Abort** and bring it to
     the operator, with this group's read not merged, if either:
     - **(A)** the pooled median |ln| over the signal days of 2010 to 2014 is above 0.02 and more
       than 2 times the pooled median from 2021 on. Point in time, the gap comes from timing (a
       share count up to about a year old against FMP's daily one) and should be about flat by
       year; rebuilt from today's count, a 2012 value is off by roughly the decade's share drift
       (often 10% to 30%), several times the recent gap. Two times separates the two with room for
       noise; the 0.02 floor (a tenth of the screen's band, ln 1.25 = 0.22) keeps two tiny medians
       from tripping it;
     - **(B)** any year from 2010 has a mismatch rate above 5%. A point-in-time history should
       exceed the 1.25 band only for a missed share class or a unit error, a handful of names (the
       2026-11-27 note found that most multi-class filers have no share count at all and are "no
       shares" before the cross-check, BRK-B being the known exception); 5% of the roughly 400
       names checked each quarter (about 80% of 500 ranked since 2012) is about 20, well above a
       handful and below the share a non-point-in-time history would push past 25% in its older
       years.
     **Bring to the operator** (not an abort: coverage, not point in time) if only **(C)** some year
     from 2010 has a no-check rate above 10%: FMP's history would then be too thin to screen that
     year, which shrinks the ranked universe. **Pass** otherwise; a check with no cross-check in
     either period is "unmeasurable", never a pass. These numbers are
     `validation/lab_value.py::PIT_*`, pinned by a test, and are not tuned after the run.

- 2026-12-02 (operator decision: the point-in-time check now gates L8's freeze; written before
  the check was run, before any return of this group was computed and before the read froze).
  The 2026-11-30 note above made the check a manual pre-merge run whose verdict was only printed.
  It is replaced by this: the nightly freeze itself enforces it, so FMP's market values are
  pulled once, by the scheduler, and no run on the operator's Mac is needed.
  1. **The gate.** `scripts/lab_backtest.py --study l8 --freeze` computes `pit_verdict` from the
     frozen inputs (the same cross-check rows the read records in `pit_check`) before any book,
     return or gate, and refuses (nothing written) unless the verdict is `pass`
     (or `bring_to_operator` with the operator's release, item 2). `abort`, `unmeasurable`, a missing check or any other verdict refuses
     (fail closed). Only `pass` freezes. `bring_to_operator` (only a coverage flag, item C)
     is not an abort but, per the 2026-11-30 registration ("bring it to the operator"), it holds
     the freeze until the operator releases it (item 2).
  2. **Retry rule.** `unmeasurable` or a missing check (for example a fetch gap) exits 3, the same
     refusal as a failed member fetch (decision 4(a)): the scheduler logs `"<group> freeze
     refused"`, pushes an error and retries on the next pass. `abort` exits 4: it is a property of
     FMP's data, so the scheduler records it once (a write-once `.pit_abort_<group>` marker, one
     `"<group> freeze refused (pit abort)"` guard-log line, one error push) and later passes skip
     the group without re-fetching. The operator reviews it; removing the marker is the only
     retry. `bring_to_operator` exits 5: the scheduler records it once (a write-once
     `.pit_review_<group>` marker holding the verdict, reasons and the by-year table, one
     `"<group> freeze refused (pit coverage, with the operator)"` guard-log line, one error push
     naming the thin years) and later passes skip the group without re-fetching. The operator
     releases it with `python -m scripts.lab_scheduler --release-pit-coverage l8`, which writes
     the write-once `lab_studies/.pit_release_l8_value`; the next pass then freezes with
     `--accept-pit-coverage`. A release never overrides `abort`, `unmeasurable` or a missing
     check, and nothing releases automatically. No `"<group> frozen"` line is written while
     refused, so no read date is set.
  3. **Unchanged.** The thresholds (`PIT_*`: 2 times, the 0.02 floor, 5%, 10%, 2010 to 2014
     against 2021 on), the share-class screen and its 1.25 band, the universe, the E/P screen and
     bands, the books, the gate (rule 4), the registered dates and the dates-move rule, the
     controls and every other rule above.

- 2026-12-20 (batch review 30 br016 and br019; operator: "fix br016 and br019 for L8 too"). This is a
  **measurement amendment before L8's backtest read**. The read is not frozen: it is held at the point-in-time
  check, with the operator. The coverage pass frozen on 2026-11-27 is not re-run and keeps the old reader's
  numbers. Nothing above is edited.
  - **What changes, and why:**
    - **The share count, its filed date and its class count come from one filing**
      (`validation/lab_value.py::share_count_one_filing`, which L11 also uses). Before, the count came from the
      latest-filed cover page (`extract_shares`), but the filed date and the class count came from the latest
      *cover date* (`edgar_latest_instant`). A later-filed amendment carrying an older cover date therefore paired
      one filing's count with another filing's date (br016). The age check and the split factor (rule 7) read
      that date.
    - **The multi-class screen counts the records the share count summed, not distinct values.** `extract_shares`
      sums every record of the filing. So two records with the same value (two equal classes, or a doubled count)
      read as one class at twice its size (br019); they are now multi-class and unmeasured. This replaces the
      2026-11-30 note's "the same count repeated is one class" for repeats within one filing. Repeats across two
      filings on different dates are still one class each time.
  - **What does not change:**
    - The sources (dei cover page summed, else the us-gaap instant).
    - Facts count only from their filed date, so there is no lookahead. The perturbation test now targets the new
      reader.
    - Rule 7's split rule: the count's filed date to the signal day.
    - The share-class market-value screen, every threshold and band, the universe, the books, the gate, the
      dates and every other rule.
  - **L2 keeps `lab_value.share_count`.**
  - **Noted, not changed:** L11 now takes its split factor from the counts' cover dates (br015). L8's rule 7
    still uses the filed date. A split that goes ex between a count's cover date and its filing would therefore
    be applied to a count already in pre-split units. Whether L8 follows L11 here is a separate operator
    decision.
  - Tests: `tests/test_lab_value.py` covers the same-value repeat in one filing (now multi-class), the
    one-filing dates, and the lookahead check on the new reader.

- 2026-12-20, second note (operator: "Align L8 splits too"). This is a **measurement amendment before L8's
  backtest read**, which is not frozen. The coverage frozen on 2026-11-27 is not re-run. Nothing above is edited.
  - **Rule 7 now scales the share count from its cover date**, the date the count is as of (usually a few weeks
    before the filing), to the signal day. It no longer scales from the filed date. This matches L11 (br015).
  - **Why:** a split that goes ex between a count's cover date and its filing is not yet in the count. Scaling
    from the filed date skipped it and left the count in pre-split units. For a 2-for-1, that halves the market
    value and doubles E/P; the market-value screen could reject the name, or let a wrong E/P through.
  - **Unchanged:** the filed date still decides what is known on the signal day (the age check, no lookahead). A
    count whose cover date is before the first bar is `no_split_data`. Every threshold, band and rule otherwise
    stays the same.
  - The earlier note's "noted, not changed" point is now resolved.
  - Test: `tests/test_lab_value.py::test_a_split_between_the_cover_date_and_the_filing_scales_the_count`.

- 2026-12-20, third note (batch review 31; nothing above is edited). The first 2026-12-20 note's line "L2 keeps
  `lab_value.share_count`" is superseded. L2 moved to `share_count_one_filing` the same day (see
  `docs/experiments/l2_ml_ranker.md`, note of 2026-12-20), and `share_count` was removed.
  - One lookahead guard was added to the shared reader. A cover date later than the count's filed date (a
    source-data error EDGAR occasionally carries) is capped at the filed date. A split index after the filing is
    therefore never read. No rule changes.

- 2026-12-22 (operator decision "Yes, fix both"; a measurement amendment before L8's backtest read; written before any
  return of this group was computed. The read is not frozen: the point-in-time check aborted it on 2026-12-04. Nothing
  above is edited).
  - **Why.** The abort came from check (B): the FMP market-value mismatch rate was 5 to 13% a year from 2010 to 2018.
    Most of those name-days had no split or unit explanation, and FMP's history for names with later spin-offs (HPQ,
    EBAY) looks adjusted after the fact. A sample of SEC filings (no returns) showed those names' own filings are
    consistent. So the FMP history, not the filings, is the weaker source.
  - **1. The share-class screen becomes a same-filing check.** It replaces item 1 of the 2026-11-30 note. The share
    count L8 uses (`share_count_one_filing`) is compared with the average share count reported in the **same filing**
    (same filed date). The averages read are us-gaap `WeightedAverageNumberOfSharesOutstandingBasic`,
    `WeightedAverageNumberOfDilutedSharesOutstanding`, `WeightedAverageNumberOfShareOutstandingBasicAndDiluted` (also
    spelled `...SharesOutstandingBasicAndDiluted`), `WeightedAverageLimitedPartnershipUnitsOutstanding` and
    `...Diluted`, and ifrs-full `WeightedAverageShares`. For each, the positive value with the latest period end, and
    of those the shortest period. The ratio count / average closest to 1 must lie within 1.25 either way, else the name
    is not ranked (`share_mismatch`). With no positive average in the filing it is not ranked either
    (`no_share_check`, fail closed).
  - **2. A mis-scaled average is excused.** Filers sometimes tag the average in thousands or millions. A name outside
    the band still passes when (a) the ratio times 10^3, 10^-3, 10^6 or 10^-6 is inside the band, and (b) the count is
    within the band of the median count of the up to four latest earlier filings that pass item 1 directly. With no
    such earlier filing it is not ranked.
  - **3. The point-in-time check becomes a share-check coverage check.** It replaces item 4 of the 2026-11-30 note and
    the gate of 2026-12-02. The new check reads no external history, so check (A) is dropped and nothing aborts. Per
    year from 2010, with the registered numbers unchanged: (B) a mismatch rate above 5% of names checked, or (C) a
    no-check rate above 10% of names reaching the check, is `bring_to_operator`; the freeze is held until
    `--release-pit-coverage l8`. Otherwise `pass`. No checked name in a period is `unmeasurable`, never a pass. The
    `.pit_abort_l8_value` marker of 2026-12-04 belongs to the replaced check and is removed once, by hand, when this
    note's code is deployed (the only retry, as registered on 2026-12-02).
  - **4. What it cannot see.** A count and an average that are both wrong by the same factor; a count of one class, or
    of issued rather than outstanding shares, within 25% of the average.
  - **5. Seen before this note was written.** Filings of 348 names (no price, no return): about 16% of a random sample
    had no average to compare in 2010 and 11% in 2011, above (C)'s 10%. The mismatch rate in that sample was about 4%
    in 2010, near (B)'s 5%. The thresholds are not moved because of this.
  - **6. Data.** The EDGAR facts cache now also keeps the average concepts, under a new cache name. L8 no longer
    fetches FMP market values, in the read or the live sleeve.
  - **Unchanged.** The universe, E/P, the 400-day age rule, rule 7's split rule, the books, bands, gate, dates and the
    dates-move rule, the controls and every other rule.
- 2026-12-22, last (a disclosure written before L8's backtest read; nothing above is edited and no code, input, arm,
  metric, guard, gate, threshold or date changes. No L8 return or result has been computed or seen.
  The review of #1767 earlier today built `cheap`'s holdings schedule in memory while counting broken share counts; it
  computed no return and printed no holding).
  1. **Which names can be ranked depends on hindsight.** `cheap` holds only names with a sector label in
     `forecasting/data/ticker_sectors.csv`. That file was built from the S&P 500 members on the day it was built
     (`scripts/build_ticker_sector_map.py`), not the members on each signal day. A labelled name on an old date is
     therefore one that was in the index when the file was built, usually years later. The control, `lab/control/equal_weight`, also holds the
     unlabelled names (about a quarter of member-rebalances, item 2 of this file's coverage note), so d_t compares a
     favoured pool with the whole universe. The use of today's labels was disclosed at registration; this effect on
     the primary metric was not.
  2. **Evidence from L11** (frozen 2026-12-22; same label file, same within-sector rule, same control). Its d_t against
     equal weight is 1.90%/yr (p 0.023). Against an equal-weight book of only the names it could rank it is 0.50%/yr
     (p 0.29), and its opposite tail, high issuance, beats equal weight by more (3.42%/yr). So, by point estimates, about 1.4%/yr of
     L11's d_t comes from which names are rankable. L11 also needs EDGAR share counts to rank a name, so not all of that is
     proven to be the label. The size of the effect in L8 is not measured.
  3. **How to read L8.** The expected direction is in favour of `cheap`. A positive d_t cannot by itself be credited to
     cheapness; a zero or negative one is not explained by this. The read has no comparison against the names L8 could
     rank. Neither the gate nor the Holm guard detects the effect, and the lottery guard's random strategies
     need no label, so they do not share it. Such a comparison may be made later as a separate analysis, labelled as chosen before the
     result but run after it; it would not re-run or change the frozen read.
  4. **Operator decision of 2026-12-22.** Shown items 1 to 3 and a recommendation to hold the read, the operator chose
     to let L8's read run as merged. The result is to be read with this note, whatever it shows.
- 2026-12-23 (the nightly 02:30 ET pass froze L8's backtest read; nothing above is edited; no rule, arm, metric, guard or
  gate changes). The scheduler's draft note:
  L8: "2026-12-23 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l8
  --freeze`, data 2009-01-01 to 2026-11-27, comparison from 2010-01-04. d_t mean 0.39%/yr, one-sided p 0.3802, n 4252;
  gate: cheap pass, equal_weight pass. Guards: Holm fail, lottery fail (exploratory input, not an adoption)."
  Frozen file `OUTPUT_DIR/lab_studies/l8_value_backtest.json`, SHA-256
  `c85bd937aec25b1c98b6a62e849f0529e763ea4ce490a0706ad875b0c8e00afb`.
  1. **Harness gate: pass on both arms.** Both drawdown tests passed too (the rule needs only one). SPY's drawdown on
     the same days is 33.7%.

     | Arm | Sharpe | DSR | MaxDD (harness) | Drawdown on SPY's days |
     |---|---|---|---|---|
     | cheap | 0.923 | 1.000 | 27.4% | 41.5% |
     | equal_weight (control) | 0.920 | 1.000 | 26.9% | 39.2% |

  2. **Primary metric: no measurable edge.** d_t (cheap minus equal_weight) 0.39%/yr, 90% interval -1.33% to 2.27%,
     one-sided p 0.380, n 4252; the arms' correlation is 0.97. Exploratory, decides nothing: from 2015 d_t is 1.27%/yr
     (p 0.167).
  3. **Guards, both fail.** The frozen file was written before L2's read, so it says Holm "provisional (7 of 8 frozen)"
     (rank 4, needs 0.01) and lottery "unavailable" (L9's window for a group is computed after that group's read).
     Recomputed after the pass with `scripts/lab_guards.py`: Holm is final, p 0.380 ranks fifth and needs 0.0125; cheap's
     return over the equal-weight book is 0.39%/yr against L9's 90th percentile of 7.28%. The frozen file is not
     rewritten.
  4. **Read it with the last note of 2026-12-22** (which names can be ranked depends on hindsight, in cheap's favour). So
     the small positive d_t cannot be credited to cheapness. The read also records its point-in-time check as
     `bring_to_operator` (2010 no-check rate 17.37%, limit 10%), which the operator released on 2026-12-22.
  5. **Decision: inconclusive, as registered**; cheap cannot be adopted from this backtest. Paper eligibility depends on
     the harness gate only and is recorded by the sleeve stage on the night of 2026-12-31. It is not decided as of this
     note. Both arms pass the gate, so the expected start is 2027-01-04, with the registered read dates. No re-run.
