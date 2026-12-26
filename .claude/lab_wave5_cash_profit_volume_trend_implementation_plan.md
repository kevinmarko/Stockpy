# Paper lab wave 5 (part 3 of the paper strategy expansion): implementation plan

Status: **approved 2026-12-26 with one change: "Build all three".** The rules are registered in
`docs/experiments/l18_cash_profitability.md`, `l19_volume_trend.md` and `l20_profitable_low_issuance.md`; where this plan
and a study file differ, the study file is right.

**Changes from the proposal below (2026-12-26, before any code):**
- Profitability + low five-year issuance is built as **L20**, not dropped. Its study file says at the top that it is
  circular. The family stays Holm m = 3, now with three real members.
- **L18 never subtracts or adds back R&D.** The formula below is the paper's, for a database that folds R&D into SG&A. EDGAR's
  SG&A line normally leaves R&D out, so "SG&A - R&D" would count R&D as income.
- L18 and L20 also leave out Real Estate (the paper's industry codes 6000 to 6999 include it).
- An L18 item counts as 0 when no balance of it exists at either end of the twelve months; a balance at one end only makes
  the name unranked. ("Never reported in any filing" would have shut out companies that dropped a line years ago.)
- L19's run on the dated candidate list is a separate, optional follow-up after its read, not part of it.
- Paper room: three groups with their pools are six arms; the lab ledger has room for four.
Design: `.claude/paper_strategy_expansion_design.md`, part 3. Lab rules: `docs/experiments/lab_README.md`.

## What is really new in each idea

| Idea | Already tested | What is left to learn | Proposal |
|---|---|---|---|
| Profitability + low 5-year issuance | Both halves: gross profitability is one of L3's four inputs, one-year issuance is L11. Both frozen reads were positive on the same years | Only whether adding two known winners looks better on the years that made them winners | **Drop** |
| Cash profitability | L3 has gross profit and accrual quality, mixed with leverage and earnings stability | Whether one measure (profit after overheads, counted when cash moves) picks stocks where L3's mix barely did (0.94%/yr over its own pool, p 0.12) | **Build as L18** |
| Declining volume | Nothing in L1 to L17 uses the trend in a stock's volume | All of it | **Build as L19** |

Why drop the first: wave 3's shortlist already ruled that a mix of lab survivors must be "judged on new paper data",
because choosing them on a backtest and testing the mix on it again is circular. Five years of share counts would also
cut its window to about 2015 on. It can return as a forward-only study.

## Rules to register (the study files fix them before any code)

Shared: long only, equal weight, fully invested, lab universe. Quarterly signal at the last session of March, June,
September and December, trade at the next close. Buy the best 20%, sell below the best 40% (L3's, L8's and L11's band).
Costs, bootstrap and gate as every group.

**L18 `l18_cash_profitability`** (Ball, Gerakos, Linnainmaa and Nikolaev 2016)
- Score = (revenue - cost of revenue - (SG&A - R&D) - rise in receivables, inventory and prepaid + rise in deferred
  revenue, payables and accrued expenses) / total assets. Twelve-month flows, EDGAR facts, counted from the filed date.
- Banks, insurers and other financials are left out, as in the paper. Ranked within sector, so it is not a bet on
  technology; labels are L2's fuller map, not the 502-name list that flattered L3's and L8's pools.
- Missing data: the paper sets every missing item to 0. We do not. Revenue, cost, SG&A, assets, receivables and payables
  are required. The others count as 0 only if the company had never reported that item in any filing up to that day;
  the number of such cases is reported.
- STOP before any return if fewer than 8 years have at least 50% of the non-financial universe measured at every signal.

**L19 `l19_volume_trend`** (Haugen and Baker 1996)
- Score = slope of monthly share volume on time over the last 60 months (at least 30 present), divided by its mean. Buy
  the lowest. No sector ranking, no EDGAR.
- Volume is put on one share basis with `lab_quality.split_index` (a 4-for-1 split otherwise looks like a fourfold rise).
  A month with a gap of more than 5 sessions is missing. Bars from 2005, so the first signal is about mid-2007.

**Primary control: the same names at equal weight** (`<group>/ranked_pool`: every name the rule could rank that day), not
the whole universe. In L11, 1.90%/yr over the universe fell to 0.50%/yr over the names it could rank. The universe
comparison stays as an exploratory line and as guard B's input, which is unchanged.

**Pass mark: Holm with m = 3, not 2** (p below 0.0167 for the better one, then 0.025). The dropped idea still counts, so
dropping it cannot make passing easier. New family `wave5`; no earlier family changes.

**Paper: backtest only for now.** A pass allows a dated amendment adding paper arms. Two groups with their pools are 4
arms, $20,000, which is exactly what the lab ledger has left ($80,000 of $100,000 is assigned).

## Disclosures both study files carry

- The ideas came from a screen of 206 published signals **after** seeing their 2005 to 2025 returns, the same years as
  this backtest. Holm does not fix that. A pass is weaker evidence than it looks.
- Published figures seen (before costs, other universes): cash profitability 3.0%/yr value-weighted and 4.4% equal-weighted,
  best tenth; declining volume 3.3% and only 1.5%, best fifth. Our books are equal weight, so 1.5% is the relevant one.
- Power, using L11's measured noise (about 3.5% a year): L18 over 15 years detects about 2.7%/yr at p 0.0167, L19 over 19
  years about 2.4%/yr. Both are at or above what we should expect after costs, so "inconclusive" is the likeliest result.
- Delisted names are missing. L19 also reports 2016 on with the dated candidate list (exploratory); L18 cannot, because
  those companies' filings are not cached.

## The shared recipe

`validation/lab_recipe.py`: a frozen `Recipe` (score function, direction, months, band, grouping, minimum ranked, STOP
thresholds) and one `recipe_schedules` / `build_recipe_books` that returns the treatment, the ranked pool and the coverage log.
A later ranking idea then needs a study file, a score function and one `Recipe` entry. L1 to L17 are **not** moved onto it:
their reads are frozen, and a refactor could only change them.

## Steps

1. Register: `docs/experiments/l18_cash_profitability.md`, `l19_volume_trend.md`, lab_README rows and note. Own commit, before code.
2. Recipe and scores: `validation/lab_recipe.py`, `lab_cash_profitability.py`, `lab_volume_trend.py`, on synthetic data. Tests:
   known answers, splits, gaps, missing items, ties, costs, future-data change leaves every book identical, and a
   deliberately leaky version that must fail.
3. Runner: one `run_recipe` in `scripts/lab_backtest.py` through the existing `_wave3_read`; `lab_guards.py` family `wave5`;
   `lab_registry.py` (backtest only); `lab_scheduler.py` (last in the order, `from2005` bars; L18 gets its own facts cache).
4. Two independent reviews (Opus for the accounting and lookahead part, Sonnet for the rest). Every real finding is fixed.
5. Docs: `docs/architecture/validation-and-signals.md`, `docs/architecture/testing.md`, the task and walkthrough files here.
   `CLAUDE.md` does not change.
6. Gate: `pytest tests/test_lab_*.py tests/test_pilots_*lab*.py`, `make ci`, `make local-ci ARGS="--profile quick"`; results in the PR.

The code is built and tested in the cloud. The real coverage pass and reads run in the Mac's nightly lab job once merged and
installed, and each is frozen once. Nothing here touches Robinhood, real money, the queue, Kelly or the main track record.
