# Scoring fix: measure, then decide on the momentum modules that invert the entry score

## Context

The paper book loses because the entry score ranks the most-extended names highest. Score vs result is −0.73 over 23 trades. `cross_sectional_momentum` (weight 15) and `relative_strength` (weight 10) carry most of that inversion (`docs/known_issues/score_rewards_extension_2026_11.md`).

The ADR I wrote earlier proposed "extension-aware de-saturation" as Phase 1. **The repo's own evidence argues against that:**
- **Extension penalty:** §3 of that doc tried penalties with run-up thresholds. None beat simply turning the modules off, so none was built.
- **Score_Uncapped:** the measurement already shipped in #1255. Nothing reads it yet.
- **Dynamic weights:** the IC-driven weighting (#1261/#1262) validated as no better or worse than static weights. The paired CI on the difference spans zero. That is why it stays in `shadow`.

So the remaining evidence-backed lever is **removing or reducing the failing module**. `cross_sectional_momentum` fails its own gate (PBO 0.867). The only support for removing it is 2 months of in-sample data from 2 entry days. Before anyone changes live scoring, that needs a 20-year point-in-time test of the composite with the module removed.

The weighting replay already has everything needed for that test:
- a persisted per-module raw-score panel that includes both modules (`scripts/refresh_validations.py:2001`, `:2474-2590`);
- `validation/dynamic_weights_replay.combine_scores`;
- `top_half_book`;
- the paired block bootstrap.

Adding ablation trials is a small, measurement-only change. Nothing live moves.

## Step 1 (PR `score-module-ablation-replay`): ablation trials in the weighting replay

**Edit only `scripts/refresh_validations.py`, in the `signal_replay_weighting_*` block (~2755-2990).**

**Pre-register these trials** (fixed before any run, no sweep):
- **`ablate_xsec`:** `static` weights with `cross_sectional_momentum` set to 0.
- **`ablate_xsec_rs`:** `static` weights with both `cross_sectional_momentum` and `relative_strength` set to 0.
- **`half_xsec`:** `static` weights with `cross_sectional_momentum` × 0.5. This is what dynamic weights would apply in `on` mode once it is mature.

**How they run:**
- Each trial reuses `dwr.combine_scores(panel.module_raw, w, valid=…, override=…)` and `dwr.top_half_book`.
- Each one is scored against `static` with the existing `paired_block_bootstrap`.
- They use the same block length, resample count and seed, net of measured turnover × `_harness_cost_rate()`.

**Wiring:**
- Add the trials to the bundle `_compute_weighting_family` builds, so the panel is computed once and memoized.
- Diagnostics gain `ablation_bootstrap: {trial: primary_ci}` and the mean turnover for each trial.
- New single-trial registry entries: `signal_replay_weighting_ablate_xsec`, `…_ablate_xsec_rs` and `…_half_xsec`. They go through `_build_weighting_adapter` (extend its `names` map) and the registry dict at ~4312.
- The family entry keeps its two original trials, so earlier results stay comparable.
- **Fail closed:** if a module named in an ablation is missing from `panel.module_weights`, raise. Never return a silent no-op trial.

**Generated files:** regenerate the command manifest and zsh completions, as in commit 84b7de139, plus any settings census or liveness doc that `make ci` flags.

**Tests:** extend `tests/test_signal_replay_weighting_family.py`.
1. With an ablation weight of 0, the recombined score equals the static score minus that module's contribution. Check this on a synthetic panel.
2. The ablation CI keys appear in the diagnostics.
3. A missing module raises.
4. The single-trial adapters return the correct trial name.

The replay is lookahead-free by construction (point-in-time panel), and no new indicator is added.

**Verify:**
- `pytest tests/test_signal_replay_weighting_family.py tests/test_refresh_validations*.py`.
- `make local-ci ARGS="--profile quick"`, with its table pasted into the PR.
- Run it alone; no other suite runs at the same time on the 16 GB Mac.

**Merge:** merge the PR myself once it is green. It is validation-only and changes no live behavior or defaults.

## Step 2: the real run (the operator's Mac, ~55 min, background)

Run it from the main checkout after the merge, because the worktree has no `.env` / `FMP_API_KEY`:

```
python -m scripts.refresh_validations --strategies signal_replay_weighting_family,signal_replay_weighting_static,signal_replay_weighting_ablate_xsec,signal_replay_weighting_ablate_xsec_rs,signal_replay_weighting_half_xsec --start 2005-01-01 --workers 1 --json
```

- Run it alone: the FMP rate limit is shared across worktrees. Check `universe_coverage_pct` is 100%.
- Record the result honestly, whatever it is, in `docs/VALIDATION_STRATEGY_FIX_LOG.md`, in a new "ablation" section of `docs/known_issues/score_rewards_extension_2026_11.md`, and in the Backtest Validation sections of `docs/signals/cross_sectional_momentum.md` and `docs/signals/relative_strength.md`.

## Step 3: decision (pre-registered rule)

**Recommend removing or halving a module only if** two things hold:
1. Its ablation trial's paired CI (ablated − static, net) is **entirely above zero**, or at minimum its lower bound is above −0.2%/yr while the trial passes its own gate.
2. The 2-month in-sample evidence points the same way.

**Otherwise**, the finding is "the inversion is a 2-month regime effect, not a broken signal". The docs then say keep the weights and rely on the ATR stop, the caps and the run-up filter.

**What a pass changes live:**
- If the rule passes, the live change is `DISABLED_SIGNAL_MODULES` (or a `SIGNAL_WEIGHTS` change) in the **runtime-flags store / `.env`**. A code-default change would not reach live, because the live `.env:386` and `.env:915` already set both keys.
- That change also moves the scores feeding the **real-money Robinhood queue** (queue mode `primary`), so it is the operator's explicit OK. I'll present the numbers and the exact flag write; I won't apply it.

## Not in scope

- New extension-penalty logic, and changes to `relative_strength`'s formula. The evidence doesn't support them.
- Exit-rule changes. Those wait for Monday's ATR-stop check (ADR Area 1, Phase 0).

## Docs

PR artifacts:
- `.claude/score_module_ablation_replay_implementation_plan.md`, `…_task.md` and `…_walkthrough.md`.
- Correct the ADR (`.claude/architecture_review_two_areas_adr_2026_11_21.md`): its Phase 1 becomes "ablation replay", with the reason.
- Fix the self-contradicting status line in `docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md`.
