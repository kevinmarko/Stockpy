# Paper lab phase 1, study L3: walkthrough

Order to run on the operator's machine (needs FMP_API_KEY, the local
database, and network access to SEC EDGAR):

    python -m scripts.lab_backtest --study l3 --bars-cache ~/lab_l3_bars.pkl \
        --facts-cache ~/lab_l3_facts.pkl --coverage-only

The first run fetches two bar series for every candidate and EDGAR company
facts for every name that is ever in the universe (several hundred names at
SEC's rate limit, so expect it to take a while). Later runs reuse both
caches.

Copy the coverage table into `docs/experiments/l3_quality.md` as a dated
note. Then:

    python -m scripts.lab_backtest --study l3 --bars-cache ~/lab_l3_bars.pkl \
        --facts-cache ~/lab_l3_facts.pkl
    python -m scripts.lab_backtest --study l3 --bars-cache ~/lab_l3_bars.pkl \
        --facts-cache ~/lab_l3_facts.pkl --freeze

Exit code 2 means a gate failed or a rebalance had a universe short of 500;
read the output before freezing.

## Code review fixes (2026-11-25, before any data was read)

- Composite: `count_balanced_mean` gives each input count the same spread
  (redone in the second pass, below).
- `max_input_age_days = 400` for EDGAR filings and fundamentals reports.
- `split_index` finds splits from as-traded vs adjusted moves; each EPS is
  priced in its write day's share units.
- EDGAR cache keeps only non-empty results, so failures are retried.
- Costs priced at as-traded closes; arm summaries over the comparison window.
- Speed: earnings-yield volatility is vectorized (one binary search per
  name, not a pandas slice per report); about 30% faster on the tests.

Dated note: `l3_quality.md`.


## Second review pass (2026-11-25)

- Composite: each name's mean is divided by `sqrt(sum rho_ij over its
  inputs) / k`, with correlations measured on all names holding both
  inputs (at least `min_pair_values = 30`), not on the few names that share
  an input count.
- Control keeps production's plain mean (it is the current rule).
- `--coverage-only` stops after the rankings: no books, no returns.
- Split factor read on the pricing session; EDGAR facts cache refetched
  when the bars end after the day it was fetched for.
- A small-universe test was passing on an empty score (nothing ranked); the
  tests now check that names were scored before comparing them.
