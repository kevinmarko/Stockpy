# Review of PRs merged to main on 2026-11-25 (second pair of eyes)

Reviewer: Claude Code session `credits-doublecheck` worktree, base `2ff661929` (#1408).
#1409 (webapp redesign, merged after this worktree's base) was not reviewed.
Verdicts: **REGRESSION** (proven) / **RISK** (plausible, unproven) / **OK** (with what was checked).
Real-money code is report-only (see "Operator items").

## Named PRs

### #1371 — live-queue BUY sizing parity (engine/advisory.py, sizing/position_sizer.py) — real-money
- **OK** unmeasured regime / meta-label (None, NaN, inf) → weight 0.0 with the input named; multiplier 3 still clamps at 0.05; negative weight → 0; inf weight → 0.05 (scratch probe of `size_position`).
- **OK** bear size-down applied once (`_bear_regime_size_factor` now only supplies the note). `tests/test_advisory_queue_sizing_parity.py` passes.
- **RISK (low)** `size_position(pre_regime_weight=nan, 1, 1)` returns NaN with no unmeasured flag; `engine/advisory.py` doesn't clamp it, so `recommendations.json` could carry `suggested_position_pct=NaN`. Downstream `queue_builder._f` turns NaN into 0 and drops the BUY (fails closed). No NaN source for the Kelly weight found.
- **Note (pre-existing)** both multipliers negative multiply to a positive (-1 × -1 → 0.05). The multipliers are never negative in practice.
- Cold-start sizing is smaller on valid inputs: a disclosed, intended behaviour change.

### #1390 — `ROBINHOOD_MIN_NOTIONAL_PER_ORDER` (execution/queue_builder.py ~L519-541) — real-money, default off
- **RISK → Operator item O1.** The floor rounds any positive BUY up to the floor, including one that regime × meta-label (#1371) shrank on purpose. Probe: min=100, cap=0, pct=1e-9 → `target_notional=100`. On a small account the floor can exceed the advisory 5% single-name cap ($100 on $1,500 is 6.7%), and the floor is never checked against cash (that is left to the agentic preflight). This matches the PR's stated intent and ships off.
- **OK** a max-notional cap below the floor wins (min=100, cap=50 → 50), but `min_notional_applied=True` is then misleading provenance (cosmetic).
- **OK** SELL/trim branch has no floor; NaN/inf/negative pct or equity → `_f()` 0 → BUY dropped before the floor; `_min_notional()` → 0 for NaN/inf/negative; `ge=0`, in `ALLOWED_KEYS` and `DANGEROUS_KEYS`. `tests/test_queue_min_notional.py` passes.

### #1396 — webapp mock lists the min-notional key as dangerous
- **OK** `mock.ts` `MOCK_DANGEROUS_KEYS` and the tunable def (min 0, default 0) match `settings.py`; `tests/test_feature_flags_registry.py::test_mock_ts_feature_flags_parity` passes.
- **Note** `api/pilots_api.py` thresholds expose `robinhood_max_notional_per_order` but not the new min. A gap, not a regression.

### #1400 — sizing NaN / negative ceiling fails closed (sizing/position_sizer.py, sizing/vol_target.py)
- **OK** `_is_usable_ceiling` keeps `+inf` = no cap, rejects NaN / negative / None / bool. `clamp_with_binding` value NaN still → NaN (checked before the ceiling). `apply_portfolio_gross_cap(max_gross=0)` is usable (unchanged path).
- **RISK (low, behaviour change on edge input)** `sizing/vol_target.py:62`: `realized_vol=+inf` used to give `target/inf = 0.0` (size nothing), and now gives NaN. `target_vol=+inf` used to give `max_leverage`, and now gives NaN. Both now go to the "unavailable" fallback rather than a number. For infinite vol, NaN is arguably more honest, and callers treat NaN as size 0. Not a regression in effect.

### #1401 — forward-test sleeves stop trading for an abandoned cycle (execution/forward_test_sleeves.py:735)
- **OK** `may_persist()` is re-checked per order and uses `continue` (every remaining order of the plan is recorded `skipped`). A flip whose close was placed before abandonment skips its open, which is the conservative outcome. Paper only.

### #1402 — LGBM ranker keyed by Symbol; pairs z-score blank in the warmup prefix
- **OK** `signals/lgbm_ranker.py:85` `set_index(Symbol)` matches `compute()`'s `row["Symbol"]` lookup. Duplicate symbols would collapse in `.to_dict()` (last wins), not crash. Module weight 0 and non-deployable by default.
- **OK** `signals/pairs_trading.py:93` `z_score.iloc[:warmup-1]=nan`: bar `warmup-1` sees bars `[0, warmup)`, the fit window, so it is the first lookahead-free bar. `max(0, …)` guards warmup 0.

### #1406 — failed FMP analyst fetch no longer hides the last real consensus (pipeline/production_steps.py:2695)
- **RISK** a symbol that really lost analyst coverage now keeps serving its last real consensus **with no age limit**: `Analyst_Target_Consensus` / `Analyst_Target_Upside` from an archived row that may be months old. It also re-fetches every cycle, spending the `FMP_MAX_SECONDS_PER_CYCLE` budget. Before the PR, a sentinel hid it after one empty fetch. The trade-off was deliberate (outage vs. lost coverage can't be told apart), but no max-age bound replaced it. Proposed follow-up: serve the archived consensus only while its `as_of` is within N× `FMP_ANALYST_REFRESH_HOURS`, then NaN. Not proven harmful today, so no fix in this pass.

## Other PRs merged today (spot checks)
- **#1372** `evaluation_engine._price_at_or_before`: **OK**. A stable `sort_index` on the filtered subset picks the newest bar ≤ target on a descending index and keeps the last duplicate, matching the fast path.
- **#1378** paper ledger FILLED idempotency (data/paper_account_store.py): **OK**. The reject branch checks `_already_filled` first, and `_upsert_order` refuses FILLED → non-FILLED. A FILLED → FILLED rewrite is still allowed (the fill path is already guarded by `_already_filled`).
- **#1405** S3 re-base cutoff 20:45 → 20:20 UTC (execution/rule_arm_voids.py:53): **RISK (operational)**. The PR merged at 20:05:28 UTC, 15 minutes before the new cutoff. The claim "the daemon restarts on the new code before it" holds only if the restart happened before 20:20 UTC. Not verified here: live daemon logs were not read.
- **#1388** RH fills ingest `fall_back_to_cache=False` (data/robinhood_orders.py, login worker): **OK**. The default stays True for every other caller. The ingest path now raises into the worker's existing `except`, which logs "orders ingest failed".
- **#1375** `get_fundamentals_raw` skips upserting an empty response: **OK**. It returns `{}` before the write, as `get_fundamentals()` already did.
- Not reviewed (budget): #1376 forecast scoring, #1366 MC band, #1365/#1384 extended hours, #1381/#1374/#1395/#1393 webapp, #1370, #1369, #1377, #1380, #1368, test-only PRs (#1373, #1379, T1, #1386) and docs PRs (#1389, #1391, #1392).

## Data / API sweeps (#1397, #1403, #1407, #1408)

### #1407 — paper/RAG/Jules/sector-heat sweep
- **REGRESSION (proven), fixed in `bb15ee780`.** `data/rag_index.py:430`: `index_new_documents` skipped documents FIFO-evicted in the same run when counting. With 4 new docs and `RAG_INDEX_MAX_DOCUMENTS=2` it returned 2, not 4, against its documented "count of NEWLY indexed documents". Evidence: `tests/test_rag_index.py::test_real_faiss_in_subprocess[TestRealFaissRoundTrip::test_eviction_respects_max_documents]` (`assert 2 == 4`) and the subprocess meta-test both **failed on main**. faiss is installed in `.venv`, so these tests run there. The PR ran only the fake-faiss path. The test's FIFO, tracked-count and `ntotal` assertions were unreachable behind the failing count. After the fix: test_rag_index + test_rag_orchestrator pass (35 passed, 9 skipped; before: 2 failed), including those later assertions. Production ignores the return value, so the effect was test-gate breakage, not behaviour.
- **RISK** `data/jules_client.py` `_dispatch_lock` `finally` unlinks `lock_path` unconditionally. A holder slower than the 300 s staleness limit, whose lock was broken, would delete the new holder's lock. Narrower than the race the PR discloses. Not probed.
- **RISK (low)** `data/sector_selection_heat.py:231-242`: a single-sector or all-tied universe → `shf=NaN`, `degraded_reason="no_cross_sector_range"`. The consumer (`sector_selection_engine.py:133-168`) handles NaN (sector unranked). The webapp shows the new reason strings raw.
- **OK** `paper_account_store.py`: `_already_filled` runs before the new validation; the `apply_roll_fill` None defaults are filled before the validator; settlement skips a NaN/≤0 spot and never settles worthless. `fmp_paper_broker.py`: `math` is imported, NaN guard correct. `sneqr_quality_facts.py`: assets `>= 1e-12`; NaN/negative → NaN ratios. The six Jules stale-lock tests pass.

### #1403 — sentiment/EDGAR/trends sweep
- **OK** `data/trends_stitcher.py`: the deleted `FMPDataLoader` has zero references outside `legacy/` (grepped .py/.md/.ts); `ASVICalculator` and `GoogleTrendsStitcher` importers intact. `sentiment_sources._tone_to_score`: None/NaN/inf fallback, finiteness checked before the clamp. `edgar_fundamentals`: the new `except` follows `HTTPError`, so no double count; 4xx still clears the breaker; the `get_cik` failure memo is reset by `reset_edgar_rate_limiter`. `google_trends_client` refactor is equivalent. `settings.py` change is description-only.
- **RISK** `data/sector_embeddings.py:266-300`: the embedding cache file is read once and then rewritten whole from memory, so two processes lose each other's entries. Cost is only re-embedding.
- **RISK (low)** `google_trends_client.wait_for_request_slot` sleeps while holding `_state_lock` (as before). The attention overlay adds callers, bounded by `deadline`.

### #1408 — api/ sweep
- **OK** `api/auth.py tokens_match`: `("é","abc")`, `(None,"x")` and a lone surrogate → False, no exception; valid ASCII matches; still constant-time (UTF-8 bytes, `surrogatepass`); fail-open/closed branches untouched. `_redact` 422 handler: `NaN`/`Infinity`/`-Infinity`/`"nan"` bodies → 422 `finite_number` (TestClient probe), `{"detail": [...]}` shape kept. `GET /execution-queue` with no file: mode `review`, real kill-switch read, read failure → `ks_active=True` (fail closed). `PUT /llm/setting` store sync only rewrites an existing override, never creates or deletes one. SSE event id = line end offset, so a resume continues after the line. `/ws/chat/live` uses `_reject_ws`.
- **RISK (narrow)** `api/pilots_api.py:6232 _current_prompt_pins`: the merge base is now the `.env` pins. If a runtime-flags store override (which wins over `.env`) holds pins `.env` lacks, a new pin drops them from both. Only reachable if the store was written by something other than this endpoint. Also the `put_prompts_pin` docstring (~L6270) still says it merges onto `settings`, which contradicts the code. Proposed: merge `settings.PROMPT_REGISTRY_PINS` and then overlay the `.env` dict.

### #1397 — store/sync/throttle sweep
- **RISK** `data/historical_store.py:2421-2454` (`get_macro` empty-series memory): `topup_attempted` is set before `fetch_macro_history()`, so an exception (FRED outage) on an **empty** cached series is remembered like a real "FRED has no such id". Every retry is blocked for `MACRO_REFRESH_HOURS` (12 h) even after FRED recovers. This affects only empty caches (cold DB or unknown ids), and the memory is per `HistoricalStore` instance. `tests/test_historical_store.py:1289-1293` pins it as a design choice. Macro missing fails closed (kill switch), so this delays recovery and isn't unsafe. Proposed: remember a raised fetch for `_MACRO_PENDING_RETRY_HOURS` (1 h) instead.
- **RISK (low)** `webapp/src/api/mock.ts` ~L10770: `SymbolStatus.quantity` can now be NaN/null (`types.ts` `number | null`), but no mock fixture has a held row with unknown quantity, so the "—" path is never exercised in mock mode.
- **OK** `cross_process_throttle`: NaN/+inf → 5 s fallback, −inf no-op, finite unchanged. `portfolio_sync`: a held qty ≤ 0 or non-finite → NaN market value (not $0), skipped by `held_total_equity`; `data_api.py:1115` coerces it. 105 targeted tests (test_portfolio_sync, test_cross_process_throttle, test_auth) passed.

## Operator items (real-money, report-only)
- **O1 (#1390)** Decide whether `ROBINHOOD_MIN_NOTIONAL_PER_ORDER` may round a regime-shrunk BUY above the advisory 5% single-name cap or above cash. Proposed fix: apply the floor only when `floor ≤ min(5% × equity, max-notional cap, buying power)`; otherwise drop the BUY. Also set `min_notional_applied` only when the final notional equals the floor. Off by default, so no live effect today.
- **O2 (#1371)** Optionally clamp a NaN `suggested_position_pct` to 0.0 with an "unmeasured" note in `engine/advisory.py`, so `recommendations.json` never carries NaN. Downstream already fails closed.
