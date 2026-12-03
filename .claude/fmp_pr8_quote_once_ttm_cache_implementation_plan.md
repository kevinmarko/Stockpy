# FMP PR 8: one /quote seam per symbol; TTM cache across a restart

Branch `fmp-pr8-quote-once-ttm-cache` (from origin/main bfec2b18). Tier: runtime code (data layer), quick gate.

## Diagnosis (callers of `/quote`, file:line on main)

| Caller | Where | Why | Duplicates |
|---|---|---|---|
| advisory evaluate (~143/h) | `engine/advisory.py:1050` -> `CompositeProvider.get_latest_quote` (30 s cache) | live price for the queue | none by design |
| marks / Pilots API (~97/h) | `pilots/price_provider.py:168` -> `get_quotes_batch` -> `FMPProvider._quotes_one_by_one` (`batch-quote` refused on this plan: `fmp_client.NOT_IN_PLAN_PATHS`) | position marks, webapp | advisory quote of a held symbol (minutes apart: legitimate); the fallback retry below |
| fundamentals (~44/h) | `data_engine.py:1029` -> `FMPProvider.get_fundamentals` -> `fmp_client.quote` (main `data/market_data.py:~1835`) | ratios stamp, cached-profile marketCap | YES: bypassed the composite quote cache both ways |
| batch fallback retry | `CompositeProvider.get_quotes_batch` `still_missing` loop | symbol absent from the one-by-one pass | YES: re-asked FMP for a symbol FMP had just answered with no usable price |
| concurrent threads | advisory workers, Pilots API, data workers | cache has no in-flight sharing | YES |
| paper fills | `execution/fmp_paper_broker.py:651`, `:1417` | fill price under `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` | left alone (would change fills) |

TTM: not in-process only. `FMPProvider._static_payload` = memory -> disk store (`cache/fundamentals/static/`) -> FMP, same
jittered 24 h TTL; nothing clears it in production. Restart already reads the store (PR 4 test). 96-vs-31 is not a lost
cache: see docs/FMP_INTEGRATION.md section 21 for candidate causes.

## Fix
1. `FMPProvider._quote_payload(symbol, reuse_seconds)`: the one `/quote` call; in-flight sharing per symbol (failures shared);
   usable answers kept for a window. `get_fundamentals` reuses up to `MARKET_DATA_QUOTE_TTL_SECONDS`; `get_latest_quote`
   reuses nothing older (composite re-caches it for 30 s: no compounding age).
2. `FMPQuoteUnusable` + `take_unusable_quotes()` -> composite batch fallback skips FMP for served-unusable symbols.
3. No TTM code change; pin the restart behaviour with a many-symbol test.

## Out of scope / options for the operator
- Longer window for position marks (stale-cutoff 900 s): fewer repeat marks of held symbols, older marks. Not done.
- `/quote?symbol=A,B`: untested without network. `/batch-quote` is refused.

## Documentation step
`docs/FMP_INTEGRATION.md` section 21, `docs/architecture/testing.md` index line. CLAUDE.md untouched (no rule/command change).
No setting added; no default changed. Paper behaviour: same-or-fresher data only.

## Verification
`tests/test_fmp_pr8_quote_once_ttm_cache.py` (7 of 12 fail on main), family tests, `scripts/local_ci.py --profile quick` on the committed sha.
