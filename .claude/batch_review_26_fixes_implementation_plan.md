# Batch review 26 fixes: implementation plan (2026-12-07)

Reviewed set: #1675, #1676 (fix PR re-read), #1678, #1680, #1681, #1682 (Batches API, $2.98 of a $9.20 worst case, operator-approved submit).
7 findings, all verified on main 7ca86606, all minor; br001 = br005.

1. br001/br005 `data/market_data.py`: `_static_cache_on()`; `_fetch_ratios` stamps only a row-bearing payload with the cache on.
2. br002 `cycle_usage.py`: round-trip section over every endpoint.
3. br003 `data/fmp_client.py`: `_http_local.replay_sent`, set by the replay, reset per request, used as the stopwatch start; FMP_INTEGRATION.md.
4. br004 `reporting/atomic_write.py`: `_sweep_stale_temps` (same target, > 600 s); `.gitignore` `ml/.*.tmp`; docstring.
5. br006/br007 `execution/lab_sleeves.py`: `sent: False` on kill-switch/exception records, `not sent` on the line; `ledger_reads_s`.
6. Tests for each, shown failing on 7ca86606. Docs: batch_review_26 doc + README row, lab duration doc note.

Defaults changed: none.
