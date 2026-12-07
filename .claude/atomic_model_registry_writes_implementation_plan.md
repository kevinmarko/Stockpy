# Atomic model and registry writes: implementation plan (2026-12-07)

Approved by the operator in chat ("yeah lets go ahead and do this") after the
11:12 ET brownout reboot.

## Goal
A crash or power loss during the retrain must leave `ml/registry.yaml` and the
model pickles either old or complete, never empty or cut off.

## Steps
1. `reporting/atomic_write.py`: add `atomic_write_bytes` / `atomic_write_text`
   (temp in same dir, fsync, `os.replace`, dir fsync; cleanup on any failure;
   keep existing mode, 0644 for new files; hidden `.tmp` temp name).
2. Use them in `ml/registry_io.py::_dump_registry` (both branches),
   `ml/lgbm_ranker.py::save`, `ml/meta_labeling.py::save`,
   `ml/forecast_backfill.py` diagnostic model write.
3. Tests: helper crash/interrupt/ordering/mode tests in
   `tests/test_atomic_write.py`; per-site crash tests in
   `tests/test_atomic_model_registry_writes.py`, shown failing on old main.
4. Docs: `docs/known_issues/model_registry_non_atomic_writes_power_loss_2026_12.md`
   and its README row. No CLAUDE.md change (the atomic-state-file rule already exists).

## Not changed
Model content, registry content and format, file names, loaders. Defaults changed: none.
