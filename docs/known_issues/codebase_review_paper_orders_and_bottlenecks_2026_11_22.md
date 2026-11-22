# Codebase review: paper-order bugs, stalls and per-symbol waste (2026-11-22)

**Status: Fixed (2026-11-22).** Found by a code review of everything outside the daemon (data layer,
signal engines, APIs and execution, validation/ML/webapp). All 10 findings were pre-existing.

## Paper orders

1. **Quick Trade filled limit orders at the typed price.** `pilots/paper_equity_order.py` used a
   positive `limit_price` as the fill price and never read `order_type`, so a $1 buy limit on a
   $200 stock filled at $1. Now every order fills at the live quote. A limit order is
   fill-or-reject at that quote (a buy only when quote <= limit, a sell only when quote >= limit),
   as `execution/fmp_paper_broker.py` already did. The webapp mock (`applyMockStockFill`) follows
   the same rule.
2. **A repeated `client_order_id` filled twice.** `PaperAccountStore.apply_fill` (and
   `apply_multi_leg_fill`, `apply_roll_fill`) never checked for an existing FILLED order. The only
   dedup was `OrderManager`'s in-memory set, which starts empty each cycle. Each now returns `True`
   without changes when that id already FILLED, checked under the account row lock. Quick Trade
   gained an optional `client_order_id` (API model, `pilots/paper_broker.py`, webapp ticket), which
   the ticket reuses across a resubmit of the same order.
3. **A REJECTED order registered as submitted.** `OrderManager` added every non-ERROR result to
   `_submitted`, so a retry of a stale-quote reject got a synthetic ACCEPTED and never reached the
   broker. Only PENDING/ACCEPTED/PARTIALLY_FILLED/FILLED register now, and a true duplicate returns
   the broker's original result.

## Stalls

4. **Uncapped `Retry-After`.** FMP (`data/fmp_client.py`) and GDELT (`data/sentiment_sources.py`)
   slept for whatever the server asked. Waits are now capped at 30 s
   (`_RETRY_AFTER_CAP_SECONDS`), and a non-finite value uses the computed backoff.
5. **FRED socket bound was not re-entrant.** `data_engine._bounded_fred_timeout` saved and restored
   the process-wide socket default per call, so overlapping fetches could leave one unbounded or
   leave the bound stuck on. It now keeps a lock-guarded stack of active bounds: each exit falls
   back to the newest bound still active, and the last exit restores the original.
6. **SMTP had no timeout.** `observability/alerts.py` now passes `timeout=10`.
   `OrderManager.reconcile_state` runs `open_trades_df()`, the multi-channel alert and the legacy
   webhook through `asyncio.to_thread`.

## Fabricated value

7. **NaN GARCH vol read as 300 %.** `max(0.02, min(3.0, nan))` is `3.0`. In
   `volatility/garch.py`, a non-finite GARCH horizon now counts as a failed fit and falls back to
   the 20-day historical vol, and a non-finite historical vol returns `None`.

## Per-symbol waste

8. **Advisory refit GARCH and the forecast ensemble.** `ADVISORY_REUSE_PIPELINE_COMPUTE` now
   defaults to `true`. The live deployment already set it in `.env`, so the default now matches
   what runs (under the features-ship-on policy). A missing or failed upstream value still falls
   through to a fresh fit. `FORECAST_MODEL_PERSISTENCE_ENABLED` is unchanged (also already on
   live).
9. **Sizing re-read the whole closed-trades table for every symbol.** Inside
   `sizing.kelly.sizing_cycle_cache()`, which `StrategyEvalStep.run` and the advisory per-symbol
   pool open, `cached_closed_trades()` reads each store once. The seeded per-strategy bootstrap
   is memoized on its inputs. Results are byte-identical. `StrategyEngine` builds its lazy
   transactions and cap-audit stores under a lock, so the shared advisory singleton creates one
   of each, not one per thread.
10. **Yahoo fallback rebuilt per symbol.** `CompositeProvider` builds the Yahoo and yfinance
    fundamentals fallbacks once, so the SPY-returns cache hits. The quote and fundamentals caches
    expire entries with `pop(..., None)` instead of `del`.

## Disclosed limits

- Cap escalation still makes one indexed cap-audit query per symbol. It was not batched.
- The Quick Trade idempotency key protects a resubmit of the same ticket. Two separate tickets
  for the same order are two orders by design.
- Left out of this pass and fixed in follow-ups: `PITFeatureStore.read_range`'s index-name
  `KeyError` and training overwriting the daemon's PIT snapshots (#1278,
  `pit_feature_cache_training_overwrote_daemon_snapshots_2026_11.md`); the ML training panel's
  per-(date, ticker) recompute, per-date LGBM predict calls, webapp `/portfolio` request dedupe,
  the per-poll `localStorage` write and sentiment-audit re-inserts (#1279). The 1,180,764
  duplicate sentiment-audit rows were deleted on 2026-11-22 with
  `scripts/dedupe_sentiment_audit.py --apply` (26,598 documents kept).

## Tests

- `tests/test_paper_equity_order.py`
- `tests/test_order_manager_idempotency.py`
- `tests/test_codebase_review_fixes_2026_11_22.py`
