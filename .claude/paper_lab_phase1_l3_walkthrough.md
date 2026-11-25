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
