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
