# EDGAR backfill skip-vs-error (walkthrough)

`main()` now hands its results to `_log_summary(results)`. It sums rows written
and already stored as before, then sorts tickers into two groups by reason:
`NO_SEC_DATA_REASONS` (`no_cik`, `no_facts`) means SEC has nothing for the
ticker; any other non-None reason is an exception's text, a real failure. Both
counts are printed with the tickers named, e.g.

    Backfill complete: 252 tickers, 9348 new rows, ... already stored,
    5 without SEC company data (DIV, IBN, NTDOY, SDIV, SRET), 0 errored.

Nothing else moves: `_process_one` returns the same tuples, no exit code depends
on the count, and no other code parses the line (grep: only this script prints it).
