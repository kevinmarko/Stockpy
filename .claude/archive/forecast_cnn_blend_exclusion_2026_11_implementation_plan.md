# Keep the unvalidated CNN-LSTM out of the published forecast blend (2026-11): implementation plan

This is a bug fix inside the approved forecasting rebuild (F2/F3). It adds no new setting. It narrows #1210, which re-enabled CNN-LSTM: that model now enters the published `Forecast_{h}` only once the F3 naive gate admits it.

## Steps
1. **Blend exclusion** (`forecasting_engine.py`).
   - Compute the F3 gate decision before the blend.
   - Drop the models in `BLEND_REQUIRES_GATE_ADMISSION` (`cnn_lstm`) from the blend inputs unless the gate admitted them for that symbol and horizon. This applies whatever `FORECAST_NAIVE_GATE_ENABLED` says.
   - Fail closed: no tracker, an untrusted stats read, or a rejection all mean "excluded".
   - Weights renormalize on the skill path. The static path falls into its existing no-CNN branch.
   - Keep training CNN-LSTM and keep recording its raw rows.
   - `Is_Fallback` and the `blend` row follow the post-exclusion inputs.
2. **F2 guard hole.**
   - First establish whether GARCH σ was missing for PBF and MPC. Daemon logs and a read-only recomputation show it was present; k = 4 is simply loose.
   - Add `realized_daily_log_sigma(closes, origin=...)` as the clamp's fallback when no GARCH σ exists. It drops bad closes and applies the degenerate-std guard.
   - Do not retune k; write up a recommendation instead.
3. **Composition.**
   - `_blend_with_skill_detail` returns `(price, models with weight)`. The arithmetic is unchanged, and `_blend_with_skill` wraps it.
   - Add a nullable `forecast_errors.blend_models` column through the additive `_migrate_add_bound_columns` pattern, and write it on `blend` rows only. No backfill.
4. **Logging** (`pipeline/production_steps.py`, ForecastingStep guard-stats block only): add the realized-σ fallback count and a CNN-exclusion line.
5. **Tests.**
   - F3: exclusion and admission, no tracker, untrusted stats, only-survivor fallback, weights summing to 1, composition column, migration.
   - F2: realized-σ unit tests and engine fallback.
   - Lookahead: full series passed, only post-origin bars perturbed.
   - Existing spies retargeted to `_blend_with_skill_detail`, and schema sets extended.
6. **Evidence** (read-only):
   - before/after published blends for PBF, MPC, SHEL, XOM and DIV on the same stored bars;
   - the list of `main_pipeline` trades from 11-19/20.
7. **Docs:**
   - `docs/known_issues/cnn_lstm_unvalidated_in_published_blend_2026_11.md` and its README index row;
   - `docs/architecture/signal-engines.md` (forecasting entry);
   - the status in `.claude/forecasting_rebuild_implementation_plan.md`;
   - this plan, plus its task and walkthrough files.

   `CLAUDE.md` and `AGENTS.md` are unchanged, since no rule or command changed.

## Out of scope
- Retuning `FORECAST_CLAMP_SIGMA_K`.
- Gating Prophet the same way.
- Flipping `FORECAST_NAIVE_GATE_ENABLED`.
- Changes to `forecasting/forecast_tracker.py` beyond the column (another agent owns the tracker next).
