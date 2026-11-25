# Plan: live-queue BUY sizing parity (item 4) + SNEQR doc correction

## Context

The operator signed off (2026-11-25, "go ahead and do those") on
`docs/known_issues/advisory_invented_macro_defaults_2026_11.md` item 4.

**The problem.** The Robinhood queue sizes a BUY from `Recommendation.suggested_position_pct`
(`execution/queue_builder.py:509`). That value comes from `engine/advisory.py::_compute_kelly_sizing_detailed`,
which never goes through `sizing/position_sizer.py::size_position()`. So real-money sizing skips three
things the paper pipeline applies:

1. **HMM regime multiplier.** Paper multiplies every new entry by `bear_sizing_multiplier(p)` =
   `max(0.25, p)` in `size_down` mode. Advisory applies it only when risk-off > 0.80
   (`_bear_regime_size_factor`, added 2026-11-23). Example: at HMM risk-on p = 0.5, paper sizes ×0.5
   and the queue sizes ×1.0.
2. **Meta-label composite.** Never applied on the queue. It is reported only as a `key_indicators` field.
3. **Cold-start scale-in.** In a true cold start (fewer than 30 model trades), advisory uses the full
   vol-target weight, up to the 5% clamp. Paper uses `cold_start_vol_target_weight`, which caps at
   `KELLY_CAP` and then ramps the weight by n/30.

**Missing inputs.** Paper sizes a new entry at 0 when the HMM or meta-label is unmeasured. The queue
sizes at full and relies on the agentic preflight's `REGIME_UNAVAILABLE` veto. The `robinhood-execution`
skill path has no such veto.

**Separate finding: SNEQR is already on.** `SNEQR_LIVE_QUALITY_FACTS_ENABLED` defaults to `True` in
code (`settings.py:5684`, pinned by `tests/test_sneqr_live_quality_facts.py::test_flag_defaults_on`),
and it has been on in live since 2026-11-20. Only docs and docstrings still say "ships OFF / default
False". No behaviour change is needed there, just a docs correction.

## Approach

### A. `engine/advisory.py`: compose the BUY size through `size_position()` (Step 10, ~line 1637)

- Keep `_compute_kelly_sizing_detailed` as the source of the **pre-regime** weight. Keep its aggregate
  Kelly (`aggregate_kelly_lower_bound`, CONFIG half-Kelly and 0.20 cap) and the 5%
  `CONFIG["max_single_position_pct"]` clamp.
- **Cold start.** Replace the bare `volatility_target_weight` fallback with
  `sizing/vol_target.py::cold_start_vol_target_weight`, using the same `ramp_n` rule as
  `StrategyEngine._raw_kelly_or_vol_target_sizing` (`strategy_engine.py:971-987`). That rule is: if
  `post_cutover_scale_in` is not None, use `n_sample`, otherwise `n_all`, with `min_trades=MIN_TRADES_REQUIRED`.
  Advisory keeps its own `target_vol=0.10`, `max_leverage=2.0` and `kelly_cap=CONFIG["kelly_cap"]`.
  That is one shared implementation, and only the advisory constants differ. Path tags follow
  StrategyEngine (`vol_target_fallback(...)` / `vol_target_postcut_ramp(...)`).
- Then call `size_position(pre_pct, regime_multiplier=strategy_out.get("Regime_Multiplier"),
  meta_label_composite=strategy_out.get("Meta_Label_Composite"),
  max_position_weight=CONFIG["max_single_position_pct"], path_tag=...)`. Both multipliers are already
  computed by the same `se.evaluate_security(...)` call inside `evaluate()`, on the same `macro_dto`.
  The advisory 5% clamp stays the final ceiling.
- **Missing or unmeasured inputs fail closed.** This is handled by `size_position()` itself (NaN/None
  → 0.0, `unmeasured_inputs`). That covers a missing key (strategy engine failed) and a NaN HMM.
  The rationale gets an honest line, for example: "Not sized: HMM regime unmeasured
  (regime_multiplier); a missing risk opinion is not a yes." The queue then drops the BUY
  (`notional <= 0 → None`, `queue_builder.py:513`).
- **No double counting.** Delete the `suggested_position_pct * _bear_factor` multiplication, because
  the regime multiplier already carries the same `bear_sizing_multiplier`. Keep
  `_bear_regime_size_factor` for its **note** only, so the existing bear-regime rationale text still shows.
- `sizing_was_capped` / `sizing_binding_constraint` come from the `SizingDecision`. Add the
  post-composition values to `key_indicators`: `regime_multiplier` and `meta_label_composite` are
  already there. Add `advisory_size_pre_regime` and `advisory_sizing_unmeasured`.
- Update the stale docstring at `_compute_kelly_sizing_detailed` that says "NOT routed through
  `size_position()`".

### B. Tests

- **New file `tests/test_advisory_queue_sizing_parity.py`.**
  - **Parity:** for the same `evaluate()` call, `final/pre` equals
    `Regime_Multiplier × Meta_Label_Composite` from `strategy_out`, the same factor
    `StrategyEngine` applied (`Kelly_Target_Post_Regime / Kelly_Target_Pre_Regime`).
  - **Regime:** p = 0.5 gives ×0.5; p = 1.0 gives unchanged size; p < 0.2 gives the 0.25 floor
    (not 0.25² = 0.0625).
  - **Meta-label:** a composite of 0.5 halves the size, and 0.0 (hard gate) gives 0.
  - **Fail-closed cases:** a NaN HMM gives 0 with an honest rationale, and so does a missing
    strategy output.
  - **Cold start:** n_all = 15 gives a vol-target weight ×0.5 (capped at 0.20 before the ramp);
    n_all = 0 gives 0; the post-cutover ramp is unchanged.
  - **End to end:** `queue_builder` emits no intent for a 0-sized BUY.
- **Existing tests that assert a positive BUY size** but build a `MacroEconomicDTO` with no HMM
  (`hmm_risk_on_probability` defaults to None, so the new code sizes them at 0) get an explicit
  `hmm_risk_on_probability=1.0` (neutral). That is honest: the test states the regime it assumes.
  Candidates: `tests/test_advisory.py`, `test_bear_regime_size_down.py`, `test_queue_builder.py`,
  `test_compose_advisory_only_golden.py`, `test_execution_queue_gating.py`. If a golden file changes,
  it is regenerated only after checking that each diff comes from one of the three intended effects.

### C. Docs (part of the deliverable)

- `docs/known_issues/advisory_invented_macro_defaults_2026_11.md`: change item 4 from "OPEN" to
  "Fixed 2026-11-25 (operator sign-off)", with the before/after size table.
- `docs/known_issues/README.md` index row.
- `docs/architecture/signal-engines.md` sizing section.
- **`CLAUDE.md` / `AGENTS.md` "Position sizing" bullet:** "advisory path keeps its own tighter cap"
  becomes "advisory composes through `size_position()` with its own tighter 5% cap". The sync hook
  mirrors the edit.
- **SNEQR docs-only correction** (no code-behaviour change), with "ships OFF / default False" changed to
  on:
  - `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md` status
  - the README index row
  - `docs/signals/README.md:49`
  - `docs/signals/sector_quality_rank.md` (lines 9, 139, 258, 518)
  - `docs/architecture/signal-engines.md:65`
  - docstrings and comments: `settings.py:3472`, `signals/sector_quality_rank.py:58,211,351`,
    `data/sneqr_live_quality_facts.py:7`, `tests/test_sneqr_live_quality_facts.py:2`
  - The `:351` log text keeps the substring "SNEQR_LIVE_QUALITY_FACTS_ENABLED is off" that a test asserts.
- `.claude/advisory_queue_sizing_parity_{implementation_plan,task,walkthrough}.md` (rule 6).

### D. Delivery

- Separate commits on the session branch `callingallships/stoic-hypatia-d42kat`: SNEQR docs, then the
  sizing change, then docs and walkthrough. One draft PR. Its body has the `make local-ci` table and a
  **"Defaults changed / real-money effect"** section:
  - BUY sizes on the Robinhood queue shrink by the regime × meta factor.
  - In a true cold start they ramp by n/30.
  - An unmeasured HMM or meta-label now sizes at 0.
  - No setting is added and none changes.
- **Not self-merged.** This is live execution behaviour, so the operator merges after review.
- After a merge, it needs a daemon restart (the advisory overlay runs in the daemon).

## Verification

1. `.venv/bin/python -m pytest tests/test_advisory_queue_sizing_parity.py tests/test_advisory.py
   tests/test_bear_regime_size_down.py tests/test_queue_builder.py tests/test_advisory_macro_and_fallback_fixes.py
   tests/test_live_queue_scoring_parity_phase1.py tests/test_strategy_engine.py -q` all green.
2. `make ci` with zero failures, then `make local-ci` (table pasted into the PR).
3. Compute the before/after sizes on fixed inputs: base 5%, with p ∈ {1.0, 0.5, 0.25, 0.1, NaN},
   meta ∈ {1.0, 0.5}, and n_all ∈ {0, 15, 40}. Put the table in the PR and the known-issue doc.
4. Mac-side after merge (operator): one daemon cycle in `primary`. Compare
   `execution_queue.json` BUY `target_notional` against `regime_multiplier` × the old size in the
   intent context.
