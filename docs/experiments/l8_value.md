# L8: sector-neutral value (earnings yield)

Status: registered 2026-11-25 (operator decision of 2026-11-25, recorded in
[lab_README.md](lab_README.md)). Backtest in phase 1; paper trading starts
2027-01-04 only if the treatment arm passes the gate. Shared lab rules:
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
