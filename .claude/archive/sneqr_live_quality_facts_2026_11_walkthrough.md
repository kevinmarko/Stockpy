# SNEQR live quality facts (2026-11): walkthrough

Branch `sneqr-live-quality-facts`. Plan:
`.claude/sneqr_live_quality_facts_2026_11_implementation_plan.md`. The flag
`SNEQR_LIVE_QUALITY_FACTS_ENABLED` **ships OFF**; with it off the live pipeline is
unchanged.

## What changed

| File | Change |
|---|---|
| `settings.py` | New `SNEQR_LIVE_QUALITY_FACTS_ENABLED: bool = False`; the description says it changes SNEQR scores (trading behavior). SNEQR weight comment updated. |
| `shared/env_io.py` | Added to `ALLOWED_KEYS` (GUI-writable). Not in `DANGEROUS_KEYS`, like `SIGNAL_WEIGHTS` / `DISABLED_SIGNAL_MODULES` / `FINBERT_ENABLED`. |
| `data/sneqr_quality_facts.py` | Per-filed-date body extracted unchanged into `sneqr_quality_ratios_asof(facts, as_of)`; `SNEQR_US_GAAP_CONCEPTS` (the nine tags). |
| `data/sneqr_live_quality_facts.py` | New: `live_sneqr_quality_inputs`, `load_companyfacts`, the 24 h cache, `live_as_of_date`. |
| `processing_engine.py` | `calculate_fundamental_metrics(..., as_of=None)`; `_attach_live_sneqr_quality_inputs` runs only when the flag is on. |
| `signals/sector_quality_rank.py` | Warning text: flag off → "not wired (flag off)"; flag on + columns absent → real cause; all NaN → says so. Docstring "LIVE INPUTS" section. |
| `conftest.py` | `_isolate_sneqr_companyfacts_cache_in_tests`. |
| Docs | `docs/signals/sector_quality_rank.md` (Live Inputs), `docs/signals/README.md`, `docs/architecture/signal-engines.md`, `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md` + index row, regenerated census/liveness, synthetic-gate inventory row in `.claude/synthetic_data_gate_inner_writers_walkthrough.md` (the new cache is a "kept" real-vendor archive). |

## Point-in-time rule

Only XBRL points whose SEC **`filed`** date is on or before the as-of date are read
(the filter lives in `data/fundamentals_crosscheck.py::_points`, used by every helper
the ratios call). The live as-of date is today's America/New_York date
(`shared.market_hours.et_session_date`). Inclusive: a 10-Q filed on the as-of date
counts, one filed the next day does not.

## EDGAR volume

Warm cache: 0 requests per cycle (keyed by ticker, so no CIK lookup). Cold: 1
`company_tickers.json` per process + 1 companyfacts per ticker. About one request per
ticker per day. Failed fetches are not cached (retried next cycle). Cache misses are
fetched only within `PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE`.

## Verification

See the PR body for the run results. The lookahead perturbation test multiplies every
point filed after the as-of date by 7 and adds new later filings; output is
bit-identical (IEEE bytes). Non-vacuity: the same perturbation changes the output once
the as-of date passes it, and changing a pre-cutoff point changes it too. Mutation
check: replacing `as_of` with `date.max` in the live helper fails 8 tests.

## Not done

- Flag not turned on; deployability gate for `sector_quality_rank` not re-run (its
  stored numbers predate the 2026-11-18 period fix, per its doc).
- No maximum age on a ticker's latest filing; no stale-cache fallback on a failed fetch.
