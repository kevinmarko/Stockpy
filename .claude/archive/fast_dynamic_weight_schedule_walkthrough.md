# Fast dynamic-weight schedule — walkthrough

**Symptom.** A full `refresh_validations` launched from the webapp at 14:02 on 2026-11-21 was still running 2.5 h later. Its job log showed `signal_replay_weighting_dynamic_ic` alone past 69 minutes.

**Cause.** `build_dynamic_schedule` re-sliced the long panel and called the live `module_ic_stats` for every one of ~5,000 replay dates. Each call re-pivoted, recomputed forward returns and recomputed ~135 daily ICs per module. A day's IC never changes once that day has matured, so ~99% of that work was repeated.

**Fix.**
- `_precompute_daily_ic` computes each module's daily IC once over the full usable-close history.
- Per date, `build_dynamic_schedule` selects the panel days in the same slice whose horizon has matured, then builds the record with the same code the live path uses.
- The shared code (`_rank_ic_rows`, `_fill_ic_record` and `_base_ic_record` in `signals/dynamic_weights.py`) is extracted, not copied, so the live daemon and the replay share one definition.
- The statuses (`unavailable`, `immature`, `undefined` including `thin_only`, `ok`), the multipliers and the EMA are unchanged.

**Proof of equivalence.**
- The pre-rewrite function is kept verbatim in the tests as `_reference_schedule`.
- The tests compare against it:
  - on four horizon/window pairs;
  - on an edge panel that exercises every status (inactive stretch, constant-score days, an always-constant module, a thin cross-section, missing closes, a half-empty row, no usable rows at the start, a weighted module that's absent, an unweighted extra module);
  - on a date subset;
  - with closes starting later than the panel.
- The tolerance is 1e-9. Daily ICs can sum over a different column set, but the benchmark showed a max |diff| of exactly 0.
- The lookahead perturbation test still passes.

**Speed.** On 1,000 dates × 60 names × 3 modules, 41.6 s became 0.38 s (108×).

**No result changes.** No gate, threshold, default or flag was touched.
