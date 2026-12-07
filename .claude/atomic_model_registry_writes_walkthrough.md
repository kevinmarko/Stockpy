# Atomic model and registry writes: walkthrough

Why: the Mac lost power at 11:12 ET on 2026-12-07 (`vdd_boost_uvlo`). The
retrain wrote `ml/registry.yaml` with `open("w")`, which empties the file
before writing, and wrote pickles in place.

How the new helper works (`reporting/atomic_write.py::atomic_write_bytes`):
temp file `.<name>.<random>.tmp` in the same directory -> write -> fsync ->
chmod to the old file's mode (or 0644) -> `os.replace` -> fsync the
directory. Same directory matters: `os.replace` is only atomic within one
filesystem. fsync before the rename matters: otherwise the rename can reach
disk before the data and a power cut leaves a zero-length file.

Call sites: `ml/registry_io.py` (spliced and full-dump paths now build one
string and write it once), `ml/lgbm_ranker.py::save` and
`ml/meta_labeling.py::save` (`pickle.dumps` then write),
`ml/forecast_backfill.py` (diagnostic model).

Proof: `tests/test_atomic_model_registry_writes.py` patches
`reporting.atomic_write.os.replace` to raise (a crash at the last step). On
old main the registry and both pickles were already overwritten or emptied
by then (3 failed); with the fix the previous bytes are intact (pass).

Limit: macOS fsync is not F_FULLFSYNC; ordering still gives old-or-new at the
filesystem level. A UPS is the real fix for brownouts.
