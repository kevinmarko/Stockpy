# Advisory path: invented macro defaults, fallback forecasts in the overlay, per-symbol trade reads (2026-11)

**Status:** Fixed (branch `fix-advisory-fallback-and-macro`, 2026-11-23) for items 1–3. Item 4 is
**open** and deliberately not changed (it moves real money; it needs the operator's sign-off).

Found by a read-only analyst review on 2026-11-23 (Area 2: honesty of `engine/advisory.py::evaluate`,
which feeds the Robinhood execution queue, the MCP `get_recommendation` / `trigger_forecasting`
tools, the metrics API and `engine/llm_commentary.py`). Each finding was checked in the code before
the fix.

## 1. Invented RISK-ON macro values when `macro_dto` is None (CONSTRAINT #4)

**Root cause.** `evaluate()` Step 7 replaced a missing `macro_dto` with a hand-built DTO: yield curve
+0.50, HY OAS 3.5, VIX 18, Sahm 0.0, `data_unavailable=False`. Nothing was added to `partial_flags`,
so the result reported `data_quality == "OK"` and the macro gates (hard RECESSION / CREDIT EVENT gate,
VIX/Sahm soft gate, Finance/Real-Estate veto) all read "risk on". The comment called it "an
intentional caller choice, not a data failure".

**Who passed None.** MCP `get_recommendation` and `trigger_forecasting` (`investyo_mcp_server.py`),
`api/metrics_api.py::get_symbol_signals`, `engine/llm_commentary.py`. The daemon's
`AdvisoryOverlayStep` passes `ctx.macro_dto`, which is normally set.

**Effect.** During a real recession (Sahm ≥ 0.5, inverted curve, VIX 40) these read-only surfaces could
show a BUY with OK data quality. The rh-strategy-analyst agent reads `get_recommendation`.

**Fix.** `engine/advisory.py::_resolve_missing_macro_dto()` builds the DTO through the daemon's own
builder, `pipeline.advisory_inputs.build_macro_dto(persist=False)` (read-only: no `macro_history`
upsert, the warm HMM is deep-copied, not refitted). That builder already returns a
`data_unavailable=True` DTO when FRED is unconfigured or fails. If it raises anyway, or returns a
non-DTO, the helper returns `_unavailable_macro_dto()`: every reading NaN and `data_unavailable=True`,
which `MacroEconomicDTO` turns into `market_regime == "RECESSION"` and `killSwitch` on, so the hard gate
blocks a fresh BUY. Whenever the DTO evaluate built itself is `data_unavailable`, `"macro_unavailable"`
is added to `partial_flags` (→ `data_quality == "PARTIAL"`, conviction decayed). The soft-gate rationale
and the verbose rationale's regime line no longer print `VIX=nan` (they say `unavailable`).

A caller-supplied DTO is used as-is (unchanged daemon behaviour: a daemon DTO with
`data_unavailable=True` already fails closed through the regime, and is not re-flagged — see "Not
changed" below). `AdvisoryOverlayStep` now resolves a missing `ctx.macro_dto` once per cycle instead
of letting each symbol rebuild it (one FRED fetch + HMM fit per cycle, not per symbol), and passes
`macro_dto_is_fallback=True` so that DTO still adds `"macro_unavailable"` when it is unmeasured (found
by the self-review: without it the hoist dropped the PARTIAL disclosure).

Tests: the root `conftest.py` autouse fixture `_stub_advisory_macro_resolver_in_tests` stubs the
resolver with a benign measured DTO (the inputs the pre-existing tests were written against) so tests
never hit FRED; opt out with `@pytest.mark.real_advisory_macro_resolver`.
`tests/test_advisory_macro_and_fallback_fixes.py::TestMissingMacroDto` pins the fail-closed path.

## 2. Fallback forecasts drove the holding overlay

**Root cause.** `is_bearish_forecast` / `is_bullish_forecast` were computed from `forecast_price` alone.
(A fresh every-model-failed fallback equals `current_price`, so on its own it reads flat; the
directional cases need a reused pipeline forecast flagged fallback plus quote drift since the
pipeline priced it — rarer, but it is the path the daemon takes with `ADVISORY_REUSE_PIPELINE_COMPUTE`.)
When every forecasting model failed, `ForecastingEngine` reports the price with
`Forecast_30_Is_Fallback=True` and the scoring (`forecast_alignment`) treats it as neutral — but the
overlay still acted on it. A reused pipeline forecast flagged fallback at −3.5 % could fire Case A
(SELL, conviction 0.80, `suggested_exit_pct = 1.0` — a full exit) on a held name below cost, and a
fallback above +threshold could fire the bullish conviction boost.

**Fix.** Both flags now require `forecast_is_fallback is not True`. A fallback forecast reads as flat:
Case A and the bullish boost cannot fire; Case C (gain + flat forecast → HOLD instead of adding) can,
which is the conservative direction. Unknown (`None`) keeps the previous behaviour.

## 3. Closed-trades table read once per symbol

**Root cause.** The verbose-rationale win-rate block and `_compute_kelly_sizing_detailed` called
`transactions_store.closed_trades_df()` directly, so `AdvisoryOverlayStep`'s `sizing_cycle_cache()`
block did not help: one full-table read per symbol per cycle (BUG_HUNTING_PROCESS §4.E, per-symbol
loops do per-symbol work only).

**Fix.** Both go through `sizing.kelly.cached_closed_trades(store)`: one read per store per cycle
inside `sizing_cycle_cache()`, a plain read outside it. Same data, same sizing.

## 4. OPEN — live-queue BUY sizing ignores regime, meta-label and cold-start scale-in

**Not changed (real money; the operator has not approved this).**

The Robinhood queue sizes a BUY from `Recommendation.suggested_position_pct`
(`execution/queue_builder.py`, `pct = rec.suggested_position_pct`), which comes from
`engine/advisory.py::_compute_kelly_sizing_detailed`: aggregate half-Kelly (or the vol-target
fallback) clamped to `ADVISORY_MAX_POSITION_PCT`. It does **not** go through
`sizing/position_sizer.py::size_position()`, so it ignores the HMM regime multiplier, the meta-label
composite and the cold-start scale-in that the paper pipeline applies. `regime_multiplier` and
`meta_label_composite` appear on the advisory only as reporting `key_indicators`. The review measured
that at HMM risk-on p = 0.25 the paper pipeline sizes about 1.25 % while the Robinhood queue sizes
5 % for the same name (the review's figures; the structural gap was confirmed in code here, the exact
numbers were not re-measured).

**Proposed fix (needs operator sign-off).** Compose the advisory BUY size through
`size_position()` with the cycle's `Regime_Multiplier` and `Meta_Label_Composite` from
`strategy_out` (both already returned by `StrategyEngine.evaluate_security`), keep the advisory's
tighter `ADVISORY_MAX_POSITION_PCT` as the final clamp, and apply the same cold-start scale-in rule.
Missing multipliers must fail closed (treated as the most restrictive value, never 1.0 silently),
per CONSTRAINT #4/#6. Ship with a paper-vs-queue sizing parity test, and state the changed default
sizes in the PR, since `git pull` would change real-money order sizes.

## Not changed / follow-ups

- A daemon-supplied DTO with `data_unavailable=True` is not flagged `macro_unavailable` (it already
  fails closed through `market_regime`). Flagging it would decay every queue conviction during a FRED
  outage; that is a behaviour change for the real-money queue and is left for the operator.
- Cost: `build_macro_dto(persist=False)` skips the DB-cached macro history, so one build is about ten
  full-history FRED series reads (10 s timeout each), the FRED snapshot, the Sahm read, SPY bars and a
  cold HMM fit on a deep copy. The resolver therefore caches its DTO process-wide behind a lock
  (single-flight): a measured DTO for 300 s, an unavailable one for 30 s, so a FRED blip clears quickly
  and a batch of `get_recommendation` / `/metrics/signals` calls gets one consistent macro reading.
  `pipeline.advisory_inputs.get_macro_engine` lazy init is now locked too (it is reachable from the
  metrics API threadpool).
- `api/metrics_api.py::_module_breakdown` scored `final_score`/`modules` with its own copy of the
  invented RISK-ON DTO (`_neutral_macro`); it now uses the same resolved DTO as `action`.
- The verbose rationale prints `unavailable` for VIX/Sahm/curve whenever the DTO is
  `data_unavailable`: `build_macro_dto`'s own no-FRED DTO still carries the literals VIX 18 / Sahm 0 /
  curve +0.50 (gating already ignores them via RECESSION), and they must not read as measurements.
- Open (operator's call, queue-side): when the daemon's pipeline step leaves `ctx.macro_dto` unset,
  the overlay's resolved DTO is used for `evaluate` only. `build_context_extras` and
  `AgenticQueueStep` still see `None`, so `PreTradeRiskGate`'s macro check logs "no macro context —
  skipping" and the queue's decision-context `regime` is null, exactly as on `origin/main`. Writing the
  resolved DTO back to `ctx.macro_dto` would align them but changes queue gating.
- `cached_closed_trades` has no single-flight: under the overlay's thread pool a cold cache can be
  read by several workers at once, so "one read per cycle" is really "at most one per concurrent
  worker" on the first symbols.
