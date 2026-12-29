# L18: cash profitability

Status: registered 2026-12-26 (operator decision of 2026-12-26, "Build all three"; see the note of that date in
[lab_README.md](lab_README.md)). **Backtest only. There is no paper sleeve and no live trading arm, and none is
created unless a later dated amendment, written after a pass, says so. A pass adopts nothing by itself.** Nothing
here touches scoring, sizing, exits, the queue or a setting. Shared lab rules: [lab_README.md](lab_README.md).
Template: [README.md](README.md).

## Question

Within each sector, do the fifth of companies earning the most cash from operations per dollar of assets beat all the
companies that could be ranked that day, net of costs?

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1), from the coverage-set window to 2026. Company figures are SEC
EDGAR XBRL facts. The rule is Ball, Gerakos, Linnainmaa and Nikolaev (2016), "Accruals, cash flows, and operating
profitability in the cross section of stock returns". L3 already uses gross profit and accruals, but mixed with leverage
and earnings stability. This tests one measure on its own.

## Arms

Both arms are long only, equal weight, fully invested, and rebalance on the same days.

| Arm | Rule | Role |
|-----|------|------|
| ranked_pool | Every name the rule could rank that day | control |
| cash_profitable | Within each sector group of the ranked pool, enter the 20% with the highest score (rounded, at least one name), keep a held name while it is in the group's top 40% | treatment |

The control is the ranked pool, not the whole universe, because companies whose filings can be read are not a random
sample: in L11, 1.90% a year over the universe shrank to 0.50% over the names it could rank.

**Score** = cash operating profit over twelve months, divided by total assets at the end of those twelve months:

    gross profit - SG&A
      - rise in receivables - rise in inventory - rise in prepaid expenses
      + rise in deferred revenue + rise in payables + rise in accrued expenses

A rise is the balance at the end of the twelve months minus the balance a year earlier.

**R&D is not touched.** The paper subtracts "SG&A minus R&D" because its database folds R&D into SG&A, so taking it back
out leaves R&D undeducted. EDGAR's SG&A tag is the company's own line, which normally excludes R&D. Subtracting R&D from
it would add R&D back a second time and flatter every research-heavy company. The formula above has the paper's
meaning on EDGAR's data.

**Which figures** (us-gaap tags; the first listed that works is used):

| Item | Tags | If missing |
|---|---|---|
| Gross profit | `GrossProfit`, or revenue minus cost of revenue with SNEQR's tags (`data/sneqr_quality_facts.py`) | not ranked |
| SG&A | `SellingGeneralAndAdministrativeExpense`; else a selling tag (`SellingAndMarketingExpense`, `SellingExpense`, `MarketingExpense`) plus `GeneralAndAdministrativeExpense`; else `GeneralAndAdministrativeExpense` alone | not ranked |
| Total assets | `Assets` | not ranked |
| Receivables | `AccountsReceivableNetCurrent`, `ReceivablesNetCurrent`, `AccountsNotesAndLoansReceivableNetCurrent` | not ranked |
| Payables | `AccountsPayableCurrent`, `AccountsPayableTradeCurrent`; else `AccountsPayableAndAccruedLiabilitiesCurrent`, and then accrued expenses are not added again | not ranked |
| Inventory | `InventoryNet` | see below |
| Prepaid expenses | `PrepaidExpenseCurrent`, `PrepaidExpenseAndOtherAssetsCurrent` | see below |
| Deferred revenue, current and noncurrent, each | `ContractWithCustomerLiabilityCurrent`, `DeferredRevenueCurrent`; `ContractWithCustomerLiabilityNoncurrent`, `DeferredRevenueNoncurrent` | see below |
| Accrued expenses | `AccruedLiabilitiesCurrent` | see below |

The paper sets every missing item to zero. We do not. An item in the last four rows counts as zero only when none of its
tags has a balance at **either** end of the twelve months, which is what a balance sheet without that line looks like. A
balance at one end only is an unknown change, so the name is not ranked for that period. A change always uses
one tag at both ends. How often zeros and the G&A-only fallback are used is reported.

**Which twelve months.** The latest four quarters if every figure exists for them, else the latest fiscal year. All flows
must cover the same period. A balance must be dated within 10 days of the period's end, or of the day a year before it.
A period that ended more than 460 days before the signal is too old. Figures count from the day they were filed; a later
restatement counts from its own filing day.

**Left out:** Financial Services and Real Estate (the paper drops industry codes 6000 to 6999, which include both), and
companies that file under IFRS. **Sectors** are L2's label map (`scripts/lab_backtest.py::l2_sector_map`) and SNEQR's
peer groups (`signals/sector_quality_rank.py::sector_peer_groups`). A name with no label is not ranked. Ties break by
symbol. None of these numbers was tuned.

## Timing

Signal at the close of the last session of March, June, September and December, trade at the next session's close,
returns from the session after (lab_README.md phase-1 choice 2). The universe is the shared monthly one; the signal
days are its quarter-end months. d_t is read from the session after the later of the two arms' first non-empty fills on
or after the window start. Lookbacks may read earlier data.

## Primary metric

d_t = cash_profitable's net daily return − ranked_pool's net daily return (lab_README.md rule 6). Both arms are fully
invested and hold the same sector mix, so raw d_t applies.

Exploratory, cannot change the decision: gross d_t; beta and alpha of the treatment on the control, on
`lab/control/equal_weight` and on `lab/control/random`; each arm against those two books; turnover; the 2015 to 2026
sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, 10,000 draws, one-sided (lab_README.md rule 7).

## Minimum n, with the power math

L11, the same kind of book against its own ranked names, had noise of about 3.5% a year. Over about 15 years that detects
2.97 × 3.5% / √15 ≈ 2.7% a year at the strictest Holm step (p 0.0167) and about 2.2% at p 0.05, both at 80% power. The
published best tenth earned more than that before costs, in a wider universe with smaller companies.
**An inconclusive result is the likeliest one.**

**Planned n: every quarterly signal in the coverage-set window.**

## One fixed-horizon read

- Coverage-only pass first (below; no return).
- Backtest read: frozen once by the nightly scheduler, as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%
or within 15 points of SPY's on the same days; PBO not measurable for a single-configuration arm), cash_profitable beats
ranked_pool on d_t with one-sided p < 0.05, and wave 5's two guards hold (Holm across L18 to L20, m = 3, and the
200-draw lottery guard; lab_README.md, note of 2026-12-26). A pass allows a dated amendment adding a paper arm. It
adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed and the read is never re-run.

**Window and STOP (coverage, before any return).** A year is usable when at every quarterly signal in it at least 50%
of the universe's names outside Financial Services and Real Estate is ranked (every required figure present and a sector group; names with no label stay in the denominator). The backtest starts on 1 January of the first year, not before 2010, from
which that year and every later year is usable (the last, partial year is judged on the signals it has). The read
does not run if that leaves fewer than 8 calendar years, or fewer than 25 names ranked in the median quarter of the
window. The thresholds are not changed after the pass.

## Data sources and point-in-time handling

- Company figures: EDGAR company facts through `data/edgar_fundamentals.py` (its SEC throttle), into wave 5's own cache,
  shared with L20. Only facts filed on or before the signal day are read.
- Prices: the FMP bars every lab group uses.
- Costs: `TieredCostModel` on every trade of both arms.

## Honest data gaps

- **Tags are not standardised.** Companies choose their own lines. Cost of revenue may or may not include depreciation;
  a company that folds R&D into SG&A looks less profitable here than in the paper.
- **Utilities, energy and some service companies often report no SG&A or cost line,** so many will not be ranked. If too
  many are missing, the STOP rule ends the group.
- **Acquisitions** move balances for reasons that are not cash flow, as in the paper.
- **Sector labels are today's,** applied to all of history.
- **No usable EDGAR history before about 2010.**
- **Guard B is a separate hurdle.** It measures the treatment's alpha against `lab/control/equal_weight`, not against its
  control, and the bar comes from concentrated random books.
- **Survivorship** (lab_README.md rule 1): candidates are companies that exist today. The dated candidate list is not
  used. Comparing with a pool drawn from the same names removes most of that from d_t, not all of it.

## Disclosure: what was known when this was written

**The idea was picked after seeing its returns.** On 2026-12-26, 206 published signals were screened on their published
2005 to 2025 portfolio returns, the same years as this backtest, and the three groups of this wave came out of that
screen. Holm across three groups does not correct for a choice among 206. A pass is weaker evidence than its p value looks.

Seen first, before costs and in other universes: the published best tenth on this measure earned about 3.0% a year more
than the market value-weighted and 4.4% equal-weighted, 2005 to 2025. Also known: L3's quality mix beat its own
ranked pool by 0.94% a year (p 0.12), on largely the same years and companies. No L18 score, count, rank or return has
been computed.

## Dated notes

- 2026-12-26: registered, backtest only, in wave 5 (L18 to L20).
- 2026-12-26, amendment before any real filing, count or return was read for L18 (found while testing on made-up filings,
  and by the code review). Both changes stop a line that a company reports only once a year from being misread at a
  mid-year signal. Nothing else changes.
  1. **An optional item counts as zero only when none of its tags has a balance dated anywhere in the twelve months**
     (from 10 days before the start to 10 days after the end), not only at the two ends. Many companies tag accrued
     expenses, prepaid expenses or deferred revenue only in the annual report. For a year to June neither end shows the
     line, though the December balance inside those months proves it exists. That is now an unknown change: the latest
     four quarters fail, and the latest fiscal year, which has both ends, is used.
  2. **G&A alone stands for SG&A only when neither the SG&A tag nor a selling tag has a quarterly or annual figure whose
     period ends within the twelve months.** Otherwise a company that tags its full SG&A once a year and G&A every quarter
     would be scored with its selling costs left out, which flatters it. In that case the period is not ranked and the
     latest fiscal year is tried.

  Read as registered, and recorded here for the reader: gross profit and SG&A each use their tag (or pair) with the latest
  period, list order breaking ties, because a company that changed tags has old figures under the first one. If gross
  profit and SG&A then cover different periods, that period fails.
- 2026-12-26, data gap, no rule change: companies that moved from `DeferredRevenue*` to `ContractWithCustomerLiability*`
  around 2018 without restating have one end only for about a year and are not ranked then.
- 2026-12-26, amendment after counts, before any score or return was seen for L18 (operator decision, "Fix L18 labels").
  **What was seen.** A rehearsal of the coverage-only pass on real filings, in a scratch folder: how many names could be
  ranked each quarter and why the others could not, by status, sector and tag. No score, rank, holding or return was printed
  or read. It would have frozen a permanent STOP: 2020 to 2025 are usable, 2019 (48.7% in its worst quarter) and 2026 (49.0%)
  are not, and 8 years are needed. About 115 names a quarter had no gross profit. Many report no cost line at all, which is a
  real limit. Others use a standard label that the table above leaves out: of 190 such candidates in mid 2012, 47 had a recent
  `CostOfGoodsSold` figure. **So this change was made knowing that it raises coverage.** The 50% share, the 8 years, the floor
  year and every other number stay. The labels and the guards below were fixed before their effect was measured, and they
  are not changed again to reach a window. If the group still stops, it stops.

  **More labels for gross profit**, tried after the registered ones (the latest period wins, a tie goes to the registered label):
  1. Revenue: `RevenueFromContractWithCustomerIncludingAssessedTax`; else `SalesRevenueGoodsNet` plus
     `SalesRevenueServicesNet`; else `SalesRevenueGoodsNet` alone.
  2. Cost: `CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization`; else a goods cost (`CostOfGoodsSold`,
     `CostOfGoodsSoldExcludingDepreciationDepletionAndAmortization`) plus a services cost (`CostOfServices`,
     `CostOfServicesExcludingDepreciationDepletionAndAmortization`); else a goods cost alone.

  A cost line without depreciation is what the paper's database uses, and the registered tags already mix both kinds.

  **Guards, so that a partial cost line never passes for the whole.** They apply only where one of these labels is used:
  1. A goods figure stands alone only when no services figure (the two services costs or `SalesRevenueServicesNet`) has a
     quarterly or annual period ending within the twelve months. A services cost never stands alone.
  2. Not used when an insurance claims figure (`PolicyholderBenefitsAndClaimsIncurredNet`) ends within the twelve months:
     claims are such a company's main cost and sit outside its goods line.
  3. Not used together with G&A alone. A restaurant's or producer's cost line can cover a part of its costs, and G&A leaves out
     selling costs; both at once would flatter it.

  The number of ranked names that needed one of these labels is reported at each signal.
- 2026-12-26, tightening of the amendment above, after code review and **before the coverage with the new labels was counted
  or any score or return was seen**. The review showed on made-up filings that the three guards miss other partial cost lines
  (restaurants, refiners, insurers with another claims label, revenue that includes excise tax), and that a fresher new label
  could replace a whole registered line. Both flatter the treatment. Everything below can only remove names that the
  amendment above would have let in.
  1. **The new labels are a strict fallback.** The registered labels are tried first, for the latest four quarters and then for
     the latest fiscal year. Only a name that they leave unranked is tried again, the same way, with a new label. A name that
     the registered labels rank keeps its score, and a name that nothing ranks keeps the reason the registered labels gave.
  2. **The costs must add up.** Cost of revenue plus SG&A plus R&D, and depreciation where the cost label leaves it out, must
     be at least 90% of the company's total costs over the same twelve months. Total costs are `CostsAndExpenses`, and revenue
     minus `OperatingIncomeLoss`; where both exist, both must hold; where neither exists, the new label is not used. R&D
     (`ResearchAndDevelopmentExpense`) and depreciation (`DepreciationDepletionAndAmortization`, `DepreciationAndAmortization`,
     `DepreciationAmortizationAndAccretionNet`, the first with a figure) are read for this check only and count as zero in it
     when missing, which makes it stricter. Neither enters the score.
  3. Guards 1 to 3 stay. Among the new-label routes that match SG&A's twelve months and pass every guard, the first in the
     order listed is used, registered revenue labels before new ones.

  The 90% was fixed here without looking at its effect, and is not changed again.
- 2026-12-26, disclosures after a second review of the tightened rule, still **before the coverage with the new labels was
  counted or any score or return was seen**. No rule or number changes here.
  1. **Correction.** The note above says it "can only remove names that the amendment above would have let in". There is one
     rare exception: when the registered gross profit is fresher than SG&A, a new label that matches SG&A's months can now rank
     a name which that amendment would have left unranked.
  2. **What the 90% check still lets through**, all of it in the treatment's favour. (a) Up to 10% of total costs can be
     missing, but the score divides by assets, so for a company with thin margins and fast turnover (refiners, distributors,
     fuel and drug retailers) the score can be too high by up to 0.10 times total costs over assets. (b) R&D or depreciation
     that already sits inside SG&A or the cost line is counted twice in the check. (c) A gain in operating income can hide a
     missing cost where `CostsAndExpenses` is not reported. (d) Some companies use `CostsAndExpenses` for a part of their costs
     only. (e) Excise tax inside the including-tax revenue label is caught only when operating income is reported.
  3. For these reasons the read must be judged together with the number of ranked names that needed a new label, which is
     reported at each signal. A pass that rests on them is weaker evidence.
- 2026-12-26, coverage counted once with the tightened rule (rehearsal on real filings to 2026-12-24, in a scratch folder; no
  score, rank, holding or return was printed or read, and nothing was frozen). The STOP no longer triggers. The window is 2019
  to 2026, exactly the 8 years needed, and it is close: the worst quarter ranks 51.2% of the eligible names in 2019 (48.7%
  before) and 51.2% in 2026 (49.0% before). 2010 to 2018 stay unusable (43.4% in 2018). In the window 6 to 11 of about 220
  ranked names a quarter needed a new label, and every count of names ranked without one is unchanged. **So the window exists
  only because of this amendment**, which was written after the first counts; the read must say so. The nightly pass makes
  its own count, and that one is final.
- 2026-12-29 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l18 --freeze`, data 2005-01-01 to 2026-12-28, comparison from 2019-01-03. Frozen file: `/Users/kevinlee/.stockpy_local/output/lab_studies/l18_cash_profitability_backtest.json`.
  d_t mean -0.38%/yr, one-sided p 0.5786, n 2007; gate: cash_profitable pass, ranked_pool pass.
  Guards: Holm fail [provisional (1 of 3 frozen)], lottery fail (exploratory input, not an adoption).
