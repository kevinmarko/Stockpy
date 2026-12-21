# Lab wave 2 freeze safety: implementation plan

Branch `lab-wave2-freeze-safety`. Plumbing only: no registered rule, arm, date or read changes; no wave-2
read existed and none was run. Synthetic tests only.

Source: an independent design review of the wave-2 lab groups (L11 net issuance, L12 residual momentum,
L13 announcement return) found failure modes that FREEZE a write-once read instead of refusing it (the
scheduler retries refusals nightly).

## Items (each verified in the code first)

1. `gate_book` turns any exception into `{"deployable": False, "error": ...}` and `main` froze anyway:
   a transient harness/disk failure became a permanent gate FAIL. -> pre-freeze refusal for wave 2.
2. Same pre-freeze check refuses when the wave-2 lottery block is missing / not measured / off the
   registered table; the primary `d_t.p_better` is None or non-finite; a universe block has
   `short_rebalances > 0` at read time; L11's STOP triggers at read time or its sector map is empty
   (`load_ticker_sectors` returns `{}` on a read error: confirmed). L11 records the sector CSV's SHA-256.
   One helper: `wave2_freeze_problems(study, report) -> List[str]` + `_refuse_freeze_wave2` (the
   existing `FREEZE_REFUSED_EXIT` pattern; with `--json` a `freeze_refused` record replaces the read).
   The scheduler's `log_freeze_refused` records the reasons.
3. Holm: `lab_guards.guard_report` gains `family=` and `n_read` / `holm_final` / `holm_label`; wave 2's
   notes, pushes and guard lines say "provisional (k of 3 frozen)" until all three are frozen; the
   scheduler writes one `"wave2 Holm family final"` line + push when the third freezes;
   `python -m scripts.lab_guards --family wave2`.
4. `wave2_lottery_block` keeps `alphas` and adds each draw's spec (`strategies`) and mean turnover per
   fill (`turnover`).
5. The `--freeze` argument guard (`--no-gate`, non-registered `--start`) covers all wave-2 studies (L12).
6. Every gate block records `dsr_single_trial_correction_enabled`.

Skipped: the "single guard comparing the read's coverage block to the frozen coverage record" — the
coverage records are dated pass files with their own end and shape; not simple, so the explicit checks
above stand instead.

## Tests

New `tests/test_lab_wave2_freeze_safety.py`; updated L11/L12 and scheduler tests. One batch:
the lab test files listed in the task.

## Docs

`docs/experiments/lab_README.md` (dated append-only note), `docs/architecture/testing.md`,
`.claude/skills/paper-lab-ops/SKILL.md` (`--family wave2`), this plan and the walkthrough.

Defaults changed: none.
