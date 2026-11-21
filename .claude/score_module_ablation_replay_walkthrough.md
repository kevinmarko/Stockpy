# Score module ablation replay — walkthrough

**Why.** The live entry score is inverted against results (−0.73, n=23), driven by `cross_sectional_momentum` and `relative_strength` (`docs/known_issues/score_rewards_extension_2026_11.md`). That doc already showed in-sample that an extension penalty does not beat removing the modules. Dynamic IC weighting also validated as having no effect, so the open question is whether removing or halving the module helps over 20 years, point in time.

**What changed.** `scripts/refresh_validations.py` only:
- Three pre-registered ablation trials recombine the existing per-module raw-score panel (`validation/dynamic_weights_replay.combine_scores`) with the named weights scaled.
- Each trial trades the same `top_half_book`.
- Each is compared with static via the existing `paired_block_bootstrap` (same block, resamples and seed, net of measured turnover).
- The results go into `weighting_diagnostics["ablation"]`.
- New single-trial registry entries give each trial its own gate. The family entry is unchanged (still two trials).
- `_ablated_weights` raises on a module the panel lacks, so a trial can never silently equal static.

**No live behavior changed.** No scorer, weight, default or flag was touched.

**Tests.** `tests/test_signal_replay_weighting_family.py` covers:
- The trials are pre-registered as specified.
- The replay panel carries both modules.
- `_ablated_weights` scales only the named modules and doesn't mutate its input.
- A missing module raises.
- A zero weight removes exactly that module's contribution (checked on the unclamped interior).
- There is one CI per trial in the diagnostics.
- The single-trial registry entries return their own trial, and the family keeps its original two.

**Next.** The real run (command in the known-issue doc), then the pre-registered decision rule.
