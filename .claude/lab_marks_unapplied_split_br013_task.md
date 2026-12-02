# Lab marks never value an unapplied split (br013): task tracker

- [x] `PaperAccountStore.split_ex_dates` (read-only)
- [x] `entry_session_date`, `unrecorded_split_days`, constants in `scripts/lab_sleeve_build.py`
- [x] `write_marks`: split-check guard, bar-evidence backstop, fail closed; caller passes `adj`
- [x] Existing fakes updated (they now declare their split checks)
- [x] 10 `test_br013_*` tests + 1 store test; each behavioral one fails on origin/main
- [x] Docs: known issues row + footer, execution.md, testing.md
- [x] Targeted tests + `local_ci --profile quick`
- [ ] Merge after tonight's nightly is green; deploy-and-verify (`pull`, counts)
