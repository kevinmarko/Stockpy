# SNEQR live quality facts (2026-11): implementation plan

Agent 3 of the 5-agent fix plan. Operator approved a new opt-in flag under the
feature freeze.

## Goal

Let `signals/sector_quality_rank.py` (SNEQR, weight 15.0) receive its two missing raw
inputs, `accrual_ratio` and `gross_profitability`, in the live pipeline, behind a new
setting that ships OFF.

## Design

1. **Setting** `SNEQR_LIVE_QUALITY_FACTS_ENABLED: bool = False`. Description states it
   changes SNEQR scores, hence trading behavior. Added to `shared/env_io.py::ALLOWED_KEYS`
   (GUI-writable). Not in `settings_keysets.DANGEROUS_KEYS`: precedent is the other
   signal-input switches (`SIGNAL_WEIGHTS`, `DISABLED_SIGNAL_MODULES`, `FINBERT_ENABLED`),
   which are allowlisted and not dangerous; `DANGEROUS_KEYS` holds execution/write gates,
   data-adjustment conventions and trust boundaries.
2. **One implementation of the math.** Extract the per-filed-date body of
   `data/sneqr_quality_facts.py::fetch_sneqr_quality_facts` into
   `sneqr_quality_ratios_asof(facts, as_of)` (no logic change) plus a
   `SNEQR_US_GAAP_CONCEPTS` tuple. The backfill keeps calling it per date.
3. **New module** `data/sneqr_live_quality_facts.py`:
   - `live_sneqr_quality_inputs(tickers, as_of, deadline=)`: per-ticker try/except, NaN
     where unavailable, a coverage summary log.
   - PIT rule: SEC `filed` date <= `as_of` (enforced inside the shared EDGAR helpers);
     `as_of` = today's America/New_York date (`shared.market_hours.et_session_date`).
   - Disk cache `LOCAL_DATA_ROOT/edgar_companyfacts_cache/<TICKER>.json`, 24 h TTL
     (module constant: no EDGAR cache in the repo exposes its TTL as a setting), keyed by
     ticker so a warm cache needs no CIK lookup, trimmed to the nine tags the ratios read,
     atomic writes, corrupt/malformed/future entries are misses, failed fetches not
     cached. Fetches only through `data/edgar_fundamentals.py` (shared throttle, breaker,
     10 s timeout).
4. **Wiring point:** `ProcessingEngine.calculate_fundamental_metrics(..., as_of=None)`
   calls `_attach_live_sneqr_quality_inputs` after its per-ticker loop when the flag is
   on. Chosen over a new pipeline step because this method is where both live callers
   (`ProcessingStep`, `pipeline/advisory_inputs.py`) build the fundamentals that feed
   `run_pre_compute`, next to the sibling multifactor inputs; a step would cover only the
   daemon path. Cache misses are fetched within
   `PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE` (own clock).
5. **Synthetic-data gate:** the cache stores real SEC data independent of the cycle's
   inputs, so it is in the gate's "kept" category; add it to the inventory in
   `.claude/synthetic_data_gate_inner_writers_walkthrough.md`.
6. **Warning text** in `sector_quality_rank.py`: flag off → "not wired (flag off)"; flag
   on and columns absent → names the real cause; present but all NaN → says so
   (WARNING with the flag on, DEBUG with it off because offline replays call
   `pre_compute` per date).
7. **Test isolation:** root `conftest.py` autouse `_isolate_sneqr_companyfacts_cache_in_tests`.

## Tests

- `tests/test_sneqr_live_quality_facts.py` (new): flag off byte-identical and no EDGAR
  call; flag on values (hand-worked) and NaN cases; lookahead perturbation through the
  full path with two non-vacuity checks; inclusive filed-date boundary; live value ==
  backfill frame as-of row; trimmed == full payload; cache hit / TTL / corrupt and
  malformed (parametrized) / future-dated / failed fetch not cached / atomic write;
  per-ticker failure isolation; time budget; end to end into `pre_compute`.
- `tests/test_sector_quality_rank.py`: four warning-text tests.
- `tests/test_sneqr_quality_facts_periods.py`: frame rows == single-date function;
  concept tuple.
- Run `tests/test_validation_sector_quality_rank.py`, `tests/test_processing_engine.py`,
  `tests/test_forecast_backfill.py`, `tests/test_no_iterrows_in_core_engines.py`,
  `tests/test_measure_settings_census.py`, then `make ci`.

## Documentation step

- `docs/signals/sector_quality_rank.md` (Live Inputs section, failure modes, header),
  `docs/signals/README.md` row, `docs/architecture/signal-engines.md` paragraph.
- `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md` + index row.
- Regenerate `docs/settings_field_census.{json,md}` and `docs/settings_liveness.json`.
- `.claude/synthetic_data_gate_inner_writers_walkthrough.md` inventory row.
- CLAUDE.md/AGENTS.md: no rule or command changes, so untouched.
