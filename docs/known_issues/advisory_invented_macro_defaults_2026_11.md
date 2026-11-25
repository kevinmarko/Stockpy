# Advisory path: invented macro defaults, fallback forecasts in the overlay, per-symbol trade reads (2026-11)

**Status:** Fixed (branch `fix-advisory-fallback-and-macro`, 2026-11-23) for items 1–3. **Item 4 fixed
2026-11-25 with the operator's sign-off** (it moves real money; live after the next daemon restart).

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

## 4. FIXED 2026-11-25 — live-queue BUY sizing ignored regime, meta-label and cold-start scale-in

**Operator sign-off 2026-11-25. The original finding follows; the fix is at the end of this section.**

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

**State before the fix (re-checked 2026-11-25).** A 2026-11-23 change had already added a bear-regime
size-down (`_bear_regime_size_factor`), but only when HMM risk-off exceeded 0.80. Between risk-on 0.20
and 1.0 the queue still sized ×1.0 where paper sized ×p. The meta-label composite was never applied. In a
true cold start (< 30 model trades) the queue used the full vol-target weight. An unmeasured HMM sized at
full and was stopped only by the agentic preflight's `REGIME_UNAVAILABLE` veto, which the
`robinhood-execution` skill path does not run.

**Fix (`engine/advisory.py`).**
- `_compute_kelly_sizing_detailed` still yields the pre-regime weight: aggregate half-Kelly, or the
  vol-target fallback. Its cold-start fallback now goes through
  `sizing/vol_target.py::cold_start_vol_target_weight`, with the same `ramp_n` rule as
  `StrategyEngine._raw_kelly_or_vol_target_sizing`: capped at `CONFIG["kelly_cap"]`, then ramped by n/30.
  Advisory keeps its own constants (target vol 0.10, max leverage 2.0, cap 0.20).
- `evaluate()` Step 10 composes that weight through `size_position()` with `strategy_out["Regime_Multiplier"]`
  and `strategy_out["Meta_Label_Composite"]`. These come from the same `evaluate_security()` call on the
  same macro DTO, so they are the factors paper applies. The 5% `max_single_position_pct` stays the
  final ceiling.
- An unmeasured multiplier (None/NaN, or an empty `strategy_out`) sizes the BUY at 0. The rationale then
  says "Not sized: … unmeasured", `key_indicators["advisory_sizing_unmeasured"]` is 1.0, and the queue
  drops the 0-notional BUY.
- The old bear factor is no longer multiplied in. It is inside the regime multiplier
  (`bear_sizing_multiplier`, the one formula), so applying it again would double-count to ×0.0625. It now
  only supplies its rationale note.
- New `key_indicators`: `advisory_size_pre_regime`, `advisory_sizing_unmeasured`.
- A cold-start `kelly_cap` binding is reported as `cold_start_kelly_cap` but not as `sizing_was_capped`,
  matching `size_position()`.

**Size effect, from the functions themselves.** HMM regime × meta-label, on a pre-regime weight at the
5% cap, in `size_down` mode:

| HMM risk-on p | meta | before | after |
|---|---|---|---|
| 1.0 | 1.0 | 5.00% | 5.00% |
| 1.0 | 0.5 | 5.00% | 2.50% |
| 0.5 | 1.0 | 5.00% | 2.50% |
| 0.5 | 0.5 | 5.00% | 1.25% |
| 0.25 | 1.0 | 5.00% | 1.25% |
| 0.1 | 1.0 | 1.25% | 1.25% |
| unmeasured | any | 5.00% | 0.00% |

The cold-start fallback, at GARCH vol 0.20 (vol-target weight 0.5):

| model trades (all / since `KELLY_SAMPLE_START_DATE`) | before | after |
|---|---|---|
| 0 / 0 | 5.00% | 0.00% |
| 15 / 15 | 5.00% | 5.00% |
| 40 / 3 | 5.00% | 2.00% |
| 40 / 10 | 5.00% | 5.00% |

The live ledger already holds 30 or more model trades (the freeze ended at 31), so the true-cold-start
row does not apply live today. The regime × meta-label rows do. The committed daemon golden
(`tests/fixtures/run_once_advisory_golden/`) moved from a 5.00% BUY ($5,000 on $100k) to 0.48% ($480),
which is 0.20 × 1/30 (one model trade in the fixture ledger) × regime 0.72. No setting was added or changed.

**Tests.** `tests/test_advisory_queue_sizing_parity.py` (new; 8 of its 10 tests fail on the pre-fix
code). Also `tests/test_advisory_sizing_guardrail.py`, `tests/test_bear_regime_size_down.py` and
`tests/test_advisory.py`: the cold-start expectations were updated to the paper rule, and the mocked
`evaluate_security` fakes now report the two multipliers the real engine always returns.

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
