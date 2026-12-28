# As-traded prices for SEC filing rows: walkthrough

- `scripts/backfill_edgar_fundamentals.py`: `load_traded_closes()` runs one admitted bar-store job for
  `non-split-adjusted` closes; refused, it reads what is stored and records how far that reaches.
  `_process_one()` prices each filing from it and retries blank rows once their price is known.
- `HistoricalStore.get_pit_report_dates(priced_only=True)` finds the rows that have a market value.
- Two independent reviews. Both found that `--recompute` could blank good rows when prices covered only
  part of a ticker's history, or when the vendor answered with no bars. Fixed, with tests that failed first.
- Accepted: the job does not exit 75 on a refusal (EPS and margins need no price); a ticker the vendor never
  serves is downloaded from SEC each week. Both are written down.
- A trial on real data (no writes) showed BRK-B going from blank to a wrong $0.5B market value, so
  `compute_pit_ratios` now leaves the ratios blank below P/B 0.01 and P/E 0.1 (also catches FOX's 1-share filings).
