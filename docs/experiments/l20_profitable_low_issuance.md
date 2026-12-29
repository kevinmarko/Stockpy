# L20: profitable companies that issue few shares

Status: registered 2026-12-26 (operator decision of 2026-12-26, "Build all three"; see the note of that date in
[lab_README.md](lab_README.md)). **Backtest only. There is no paper sleeve and no live trading arm, and none is
created unless a later dated amendment, written after a pass, says so. A pass adopts nothing by itself.** Nothing
here touches scoring, sizing, exits, the queue or a setting. Shared lab rules: [lab_README.md](lab_README.md).
Template: [README.md](README.md).

## Question

Within each sector, do the fifth of companies that rank best on gross profitability **and** low five-year share growth
together beat all the companies that could be ranked that day, net of costs?

## This is the weakest test of the three, and why it is run anyway

Both halves have already been read on these years in this lab. Gross profitability is one of L3's four inputs, and
one-year share issuance is L11. Both frozen reads were positive. Mixing two known winners and testing the mix on the years
that showed they were winners is circular: a good result is expected even if neither has any future edge. The lab's
wave-3 shortlist ruled that such a mix should be judged on new paper data.

The author recommended dropping it for that reason. **The operator decided on 2026-12-26 to build all three.** So a pass here
says "worth watching on new data" and no more; it may not be cited as confirmation of L3 or L11.

## Evidence source

Backtest only, on the lab universe (lab_README.md rule 1), from the coverage-set window to 2026. Company figures are SEC
EDGAR XBRL facts. Gross profitability: Novy-Marx (2013), "The other side of value". Five-year share growth: Daniel and
Titman (2006), "Market reactions to tangible and intangible information".

## Arms

Both arms are long only, equal weight, fully invested, and rebalance on the same days.

| Arm | Rule | Role |
|-----|------|------|
| ranked_pool | Every name the rule could rank that day | control |
| profitable_low_issuance | Within each sector group of the ranked pool, enter the 20% with the highest score (rounded, at least one name), keep a held name while it is in the group's top 40% | treatment |

**Score** = the average of two percentile ranks taken within the sector group, among the names with both figures:

1. **Gross profitability:** gross profit over total assets, highest best. Read exactly as SNEQR reads it
   (`data/sneqr_quality_facts.py::sneqr_quality_ratios_asof`), with figures older than 460 days treated as missing.
2. **Five-year share growth:** ln(shares now ÷ shares five years ago, split-adjusted), lowest best. L11's reader and all
   its rules (`validation/lab_issuance.py::issuance_asof`: one filing per count, cover dates for splits, several share
   classes not ranked, newest count at most 400 days old), with two changes: the older count is filed 1,791 to 1,916 days
   before the newer one (five years, with L11's margins), and a change beyond |ln| 1.6 (about five times) is treated as an
   artifact, not 1.0, because five years of real growth is larger than one.

**Left out:** Financial Services and Real Estate, as in L18. **Sectors** as in L18. A name missing either figure is not
ranked. Ties in a figure share the average rank; ties in the score break by symbol. None of these numbers was tuned.

## Timing

Signal at the close of the last session of March, June, September and December, trade at the next session's close,
returns from the session after (lab_README.md phase-1 choice 2). The universe is the shared monthly one; the signal
days are its quarter-end months. d_t is read from the session after the later of the two arms' first non-empty fills on
or after the window start. Lookbacks may read earlier data.

## Primary metric

d_t = profitable_low_issuance's net daily return − ranked_pool's net daily return (lab_README.md rule 6). Both arms are
fully invested and hold the same sector mix, so raw d_t applies.

Exploratory, cannot change the decision: **each half alone**, as its own book on the same pool, days and band, against the
pool (does mixing add anything?); gross d_t; beta and alpha of the treatment on the control, on
`lab/control/equal_weight` and on `lab/control/random`; each arm against those two books; turnover; the 2015 to 2026
sub-period.

## Unit of analysis and inference

One trading day, paired; moving-block bootstrap, 20-day blocks, 10,000 draws, one-sided (lab_README.md rule 7).

## Minimum n, with the power math

L11's measured noise, about 3.5% a year, is assumed. EDGAR share counts start around 2009 to 2010, so five-year pairs
start around 2014 to 2015. About 12 years detect 2.97 × 3.5% / √12 ≈ 3.0% a year at the strictest Holm step (p 0.0167) and
about 2.5% at p 0.05, both at 80% power. **An inconclusive result is the likeliest one.**

**Planned n: every quarterly signal in the coverage-set window.**

## One fixed-horizon read

- Coverage-only pass first (below; no return).
- Backtest read: frozen once by the nightly scheduler, as a dated note here. Nothing is read before then.

## Decision rule

The group **passes** only if: both arms clear the harness gate (DSR > 0.95, net Sharpe > 0.5, max drawdown < 30%
or within 15 points of SPY's on the same days; PBO not measurable for a single-configuration arm), profitable_low_issuance beats
ranked_pool on d_t with one-sided p < 0.05, and wave 5's two guards hold (Holm across L18 to L20, m = 3, and the
200-draw lottery guard; lab_README.md, note of 2026-12-26). A pass allows a dated amendment adding a paper arm. It
adopts nothing.

## What counts as inconclusive

Anything else. The result is recorded as it stands; no parameter is changed and the read is never re-run.

**Window and STOP (coverage, before any return).** A year is usable when at every quarterly signal in it at least 50%
of the universe's names outside Financial Services and Real Estate is ranked (both figures present and a sector group; names with no label stay in the denominator). The backtest starts on 1 January of the first year, not before 2010, from
which that year and every later year is usable (the last, partial year is judged on the signals it has). The read
does not run if that leaves fewer than 8 calendar years, or fewer than 25 names ranked in the median quarter of the
window. The thresholds are not changed after the pass.

## Data sources and point-in-time handling

- Company figures: EDGAR company facts through `data/edgar_fundamentals.py` (its SEC throttle), into wave 5's own cache,
  shared with L18. Only facts filed on or before the signal day are read.
- Prices: the FMP bars every lab group uses.
- Costs: `TieredCostModel` on every trade of both arms.

## Honest data gaps

- **A short, mostly rising window.** Twelve years at most, with one long bull market in it.
- **A company must have filed for five years,** so recent listings are never ranked. The pool leaves them out too.
- **Share counts are noisy** (L11's data gaps apply), and a merger paid in shares looks like issuance.
- **Sector labels are today's,** applied to all of history.
- **Guard B is a separate hurdle.** It measures the treatment's alpha against `lab/control/equal_weight`, not against its
  control, and the bar comes from concentrated random books.
- **Survivorship** (lab_README.md rule 1): candidates are companies that exist today. The dated candidate list is not
  used. Comparing with a pool drawn from the same names removes most of that from d_t, not all of it.

## Disclosure: what was known when this was written

**The idea was picked after seeing its returns.** On 2026-12-26, 206 published signals were screened on their published
2005 to 2025 portfolio returns, the same years as this backtest, and the three groups of this wave came out of that
screen. Holm across three groups does not correct for a choice among 206. A pass is weaker evidence than its p value looks.

Seen first, before costs and in other universes: a half-and-half mix of the two published long sides earned about 2.3% a
year more than the market value-weighted (t 2.7) and 3.0% equal-weighted (t 3.3) in 2005 to 2025, and 3.4% value-weighted in
2016 to 2025, which is nearly this test's whole window. Also known: L3's and L11's frozen reads, both positive. No L20 score,
count, rank or return has been computed.

## Dated notes

- 2026-12-26: registered, backtest only, in wave 5 (L18 to L20).
- 2026-12-26, readings written down before any real filing, count or return was read for L20 (no rule changes):
  1. **IFRS filers are ranked** when SNEQR's reader and the share counts can measure them. "As in L18" covers the two
     sectors left out, not L18's us-gaap limit; gross profitability is "read exactly as SNEQR reads it", which reads both.
  2. **"Before the first bar" means the name's own first bar**, as L11's rule says. A split before a name was listed
     cannot be seen, and with this group's wider cut-off (1.6) a 2-, 3- or 4-for-1 would pass as real issuance. A count
     whose cover date is before the name's first price is `no_split_data`.
  3. **Ties in the score** are ties in the exact sum of the two ranks, so floating-point noise never decides one.
- 2026-12-29 (backtest read, frozen by scripts/lab_scheduler.py): `python -m scripts.lab_backtest --study l20 --freeze`, data 2005-01-01 to 2026-12-28, comparison from 2019-01-03. Frozen file: `/Users/kevinlee/.stockpy_local/output/lab_studies/l20_profitable_low_issuance_backtest.json`.
  d_t mean -0.19%/yr, one-sided p 0.5702, n 2007; gate: profitable_low_issuance pass, ranked_pool pass.
  Guards: Holm fail, lottery fail (exploratory input, not an adoption).
