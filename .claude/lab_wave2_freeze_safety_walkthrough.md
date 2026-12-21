# Lab wave 2 freeze safety: walkthrough

Plan: `.claude/lab_wave2_freeze_safety_implementation_plan.md`. No rule, arm, date or read changed; no
wave-2 read existed and none was run (synthetic tests only). Defaults changed: none.

## What changed

- `scripts/lab_backtest.py`
  - `WAVE2_STUDIES` (L11, L12, L13 from `lab_guards.family_of`).
  - `wave2_freeze_problems(study, report)` lists every reason a wave-2 read must not freeze: a gate
    verdict with `error` (or no gate), the wave-2 lottery block missing / not `measured` / off the
    registered table, no finite primary p (`lab_guards.read_p_value`), `short_rebalances > 0` in
    `universe` or `equal_weight_universe`, and for L11 a read-time STOP, a missing STOP verdict or an
    empty sector map. `_refuse_freeze_wave2` returns `FREEZE_REFUSED_EXIT` and prints the reasons
    (stderr; with `--json` a `freeze_refused` record instead of the read). `main` runs it after the
    guards attach and before anything is printed or frozen, only with `--freeze`.
  - L11's read records `sector_map` (CSV path + SHA-256, or `injected`, and `n_symbols`).
  - The `--freeze` argument guard covers `WAVE2_STUDIES` (L12 had none: it fetches nothing).
  - `wave2_lottery_block` keeps the guard's `alphas` and adds `strategies` (spec per id) and
    `turnover` (mean turnover per fill over the window); L11/L13 pass their strategy list.
  - `gate_book` records `dsr_single_trial_correction_enabled` (success and error paths).
- `scripts/lab_guards.py`: `guard_report(..., family=)`, report- and group-level `n_read`,
  `holm_final`, `holm_label` (+ group `wave`); wave-2 guard lines show the label; CLI `--family`.
- `scripts/lab_scheduler.py`: `guard_summary` labels a wave-2 Holm verdict "[provisional (k of 3
  frozen)]" until final; `maybe_wave2_final` writes one `"wave2 Holm family final"` guards-log line
  (with the m = 8 `guards` as every line) and one push; `log_freeze_refused` records a wave-2 refusal's
  reasons.

## Review fixes (coordinator review of #1752)

- The short-universe refusal honours `--release-short`: `lab_scheduler.freeze_read` passes
  `--released-short-rebalances N` (N from the frozen coverage record; nothing without one) for a
  released wave-2 study; a read-time shortfall of at most N is not a reason.
- An arm's gate block with a missing or non-finite `dsr`, `sharpe` or `max_drawdown`
  (`WAVE2_GATE_METRICS`, the keys `gate_book` copies and `lab_gate_verdict` reads) is refused.

## Checked and confirmed

- `gate_book`'s catch-all returns `{"deployable": False, "error": ...}` and `main` froze regardless.
- `load_ticker_sectors` returns `{}` on any read error; with that map L11's STOP fires (test).
- Every frozen read and coverage record on this machine has `short_rebalances == 0`, so the
  short-universe refusal cannot hold a normal read.
- A provisional Holm pass stands once siblings freeze (a group ranked ahead must itself pass);
  a provisional fail can become a pass (test: p = 0.02 alone fails, with 0.001 and 0.01 it passes).

## Skipped

- A single guard comparing the read's coverage block with the frozen coverage record: the records
  are dated pass files with their own end and shape, so not simple; the explicit checks cover it.

## Note

A persistent refusal (e.g. a read-time STOP) is retried and pushed as an error every nightly pass,
like a failed vendor fetch today.

## Verification

One batch (the lab tests listed in the task + `tests/test_lab_wave2_freeze_safety.py`): 549 passed.
