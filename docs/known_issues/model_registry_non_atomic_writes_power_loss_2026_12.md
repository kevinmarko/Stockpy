# Model and registry writes were not power-loss safe (2026-12-07)

## What happened

At 11:12 ET on 2026-12-07 the Mac mini lost power in a brownout (the lights
flickered; it is not on a UPS). `/Library/Logs/DiagnosticReports/ResetCounter-2026-12-07-111513.diag`
records `Boot faults: uv,vdd_boost_uvlo` (undervoltage lockout); there was no
kernel panic. launchd brought the daemon back by itself. The hand-started #39
waiters (EDGAR recompute, retrain) did not survive and the operator re-armed
them from Terminal.

That raised the question of what a power cut does to the retrain that runs
tonight. Reading the code: nothing that persisted its output was atomic.

| Where | How it wrote | What a cut mid-write leaves |
|---|---|---|
| `ml/registry_io.py::_dump_registry` (both paths) | `open(path, "w")` then `write` | `ml/registry.yaml` **emptied** (`"w"` truncates before writing) or cut off |
| `ml/lgbm_ranker.py::save` | `pickle.dump` straight into `lgbm_<date>.pkl` | a cut-off newest pickle, which `load_latest()` would pick |
| `ml/meta_labeling.py::save` | same, `meta_<signal>_<date>.pkl` | same |
| `ml/forecast_backfill.py` (diagnostic models) | same, `backfill_diag_<key>.pkl` | same |

The window is milliseconds per write, so the odds on any one night are small,
but the failure is silent and lands in the file that decides what the ranker
loads.

## Fix

`reporting/atomic_write.py` gains `atomic_write_bytes` / `atomic_write_text`,
and the four sites above use them:

1. Write the full contents to a hidden temp file in the same directory
   (`.<name>.<random>.tmp`, so no `lgbm_*.pkl` / registry reader can pick it up).
2. `fsync` it, so the bytes are on disk **before** any name points at them.
   Without this, a power cut just after the rename can still leave a
   zero-length file (the rename reached disk, the data had not).
3. `os.replace` it over the target: a rename is all-or-nothing, so a reader
   sees the old file or the complete new one.
4. `fsync` the directory, so the rename itself is durable.

On any failure (including `KeyboardInterrupt`) the temp file is removed and
the old file is untouched. A replaced file keeps its permission bits; a new
file gets 0644.

Known limit: on macOS `fsync` hands the data to the drive but does not force
the drive's own cache to flush (that needs `F_FULLFSYNC`). The rename
ordering still guarantees old-or-new, never a truncated file, from the
filesystem's point of view; a UPS is the real cure for brownouts.

## Tests

- `tests/test_atomic_write.py`: crash before the rename, crash during the
  fsync and an interrupt each leave the old file byte-identical and no temp
  file; fsync happens before the rename; non-durable mode skips it; temp name
  never matches a model glob; mode is preserved.
- `tests/test_atomic_model_registry_writes.py`: a simulated crash during
  `update_model_metrics`, `LGBMCrossSectionalRanker.save` and
  `MetaLabeler.save` leaves the previous file byte-identical. Run against
  the pre-fix code, these three fail (old registry emptied/overwritten,
  pickle replaced); after the fix they pass.

## Operator follow-ups (not code)

- `pmset -g` showed `autorestart 0` ("Start up automatically after a power
  failure" off). This time the Mac restarted by itself (a brownout resets the
  chip), after a full outage it may stay off until someone presses the button.
- A small UPS for the Mac mini.
- After any reboot: `pgrep -fl ops39_` and re-arm hand-started jobs.
