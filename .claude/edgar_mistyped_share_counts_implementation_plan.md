# SEC filing rows: leave mistyped share counts blank

1. `data/edgar_fundamentals.py::share_count_plausible`: a floor, and agreement within 200x with at least half
   of the filer's previous eight counts. Earlier filings only.
2. `scripts/backfill_edgar_fundamentals.py` applies it to each filing and logs each blank.
3. Tests first; then a read-only trial over all stored tickers.
4. Docs: `docs/known_issues/edgar_adjusted_price_ratios_2026_12.md`, `docs/architecture/data-layer.md`.
