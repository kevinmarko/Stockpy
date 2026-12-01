# Adding a lab group: file-by-file checklist

Taken from what L4 (`lab-l4-etf-trend`) and L7/L8 (`lab-pr4-l7-l8-books`)
actually had to touch. Work through it in order. `<g>` is the short study key
(`l4`), `<file>` the study file stem (`l4_etf_trend`).

When another open branch edits the same shared tuples or dicts, append a
delimited block (`# --- <G> ...` / `# --- end <G>`) instead of editing
existing entries. That keeps the rebase to a clean append.

## 0. Before any code

- [ ] Operator OK if it's a new strategy, Pilot or ML model.
- [ ] `docs/experiments/<file>.md`: the full template (Question, Evidence
      source, Arms, Timing, Primary metric d_t, Unit of analysis and
      inference, Minimum n with the power math, One fixed-horizon read,
      Decision rule, What counts as inconclusive, Data sources and
      point-in-time handling, Honest data gaps, Dated notes). Model it on
      `l6_low_volatility.md`.
- [ ] Every choice the template leaves open, fixed in a dated note "before
      any backtest data was read", with operator decisions recorded as such.
- [ ] `docs/experiments/lab_README.md`: index row + a dated note.
- [ ] Commit this first, on its own (L2's first commit is its pre-registration).

## 1. Registry

- [ ] `execution/lab_registry.py::LAB_STUDIES`: `LabStudy(...)` with arms
      and roles (treatment/control), primary control sleeve id,
      `paper_condition`, operator-OK reason (None once approved), start /
      fidelity / edge dates (`_REGISTERED_*` when the read lands before the
      lab start; the dates-move rule shifts them otherwise), planned n text.
- [ ] `SHARED_CONTROLS`: add the group to `primary_for` / `secondary_for`
      when it uses `lab/control/equal_weight` or `lab/control/random`.

## 2. Books and runner

- [ ] `validation/lab_<name>.py`: pure pandas, no I/O. Arm weights, the
      schedule (signal at the close, trade at the next close, returns from the
      session after), coverage, `build_<g>_books` via
      `lab_books.simulate_book` with `TieredCostModel` costs.
- [ ] `scripts/lab_backtest.py`: `STUDIES`, `STUDY_FILES`, `DEFAULT_STARTS`,
      `COVERAGE_STUDIES` (if it has a coverage pass), `run_<g>`, its gate
      calls (`gate_book` per arm, `gate_basis`), guard B's
      `e_t_vs_equal_weight` input, and the coverage-lines printer.
- [ ] Any new data the group needs comes from FMP or Yahoo only, through
      the existing clients and shared rate limiters. Point-in-time data must
      be fetched as of each date, never today's value.

## 3. Scheduler

- [ ] `scripts/lab_scheduler.py`: `GROUP_ORDER`, `BARS_FAMILY`, and
      `EXTRA_CACHES` (facts or extra bars caches keyed by the pinned end).
- [ ] If coverage can come up short of the 500-name universe, it holds for
      the operator (`--release-short <g>`). Never auto-read a short coverage.

## 4. Eligibility and sleeves

- [ ] `execution/lab_eligibility.py`: `LIVE_GROUPS`; whether its decision
      triggers the random control (`RANDOM_SERVES`). (`DAY_AFTER_FREEZE_GROUPS`,
      for a day-after-freeze start, exists only on the unmerged L4 branch,
      #1568, not on main.)
- [ ] `scripts/lab_sleeve_build.py`: a `FAMILIES` entry (which bars cache),
      `family_schedules` branch, `ARMS` entries `lab/<file>/<arm>` with cadence.
- [ ] `execution/lab_sleeves.py::CADENCE` for each arm.

## 5. Surfaces

- [ ] `pilots/experiments.py` / `pilots/lab_scoreboard.py` if the group adds
      a field. Progress only before a read: never a d_t or a verdict.
- [ ] `webapp/src/api/mock.ts` strings/fixtures that list the arms (keep
      the mock and the live client in parity; typecheck).

## 6. Tests (see SKILL.md "Tests every group needs")

- [ ] `tests/test_lab_<name>.py` (as `test_lab_price_books.py`,
      `test_lab_events.py`, `test_lab_quality.py`, `test_lab_value.py`,
      `test_lab_lottery.py` do): rules, known answers, gaps, costs,
      lookahead perturbation **with a mutation check**.
- [ ] The runner's tests, in the `tests/test_lab_backtest*.py` family
      (`test_lab_backtest.py`, `_price_studies`, `_coverage_studies`,
      `_guard_inputs`, `_lottery`): gate, `gate_basis`, guard input,
      freeze → eligibility. Add a variant file only when none fits.
- [ ] `tests/test_lab_sleeve_build.py`: backtest/sleeve parity, lookahead,
      cache names, one builder pass (extend it; there are no per-group files).
- [ ] Pins updated: registry, eligibility, scheduler trigger order
      (`test_lab_scheduler.py`, `test_lab_scheduler_schedule.py`),
      pilots experiments, scoreboard, webapp mock.
- [ ] Whole family green; `local_ci.py --profile quick` green (runtime tier).

## 7. Docs and artifacts

- [ ] Study file status line + dated note; lab_README index + dated note.
- [ ] `docs/architecture/validation-and-signals.md` lab section;
      `docs/architecture/testing.md` index.
- [ ] `.claude/lab_<group>_{implementation_plan,task,walkthrough}.md`.
- [ ] PR body: "Defaults changed: none of the settings. Paper behavior: …"
      (what the scheduler will freeze and which sleeves may trade, from when).

## 8. Merge timing

- [ ] Draft PR held until after the next 02:30 ET pass has decided
      (and `control_equal_weight.json` exists, if it gates that control).
- [ ] Merge order agreed with other open lab PRs; rebase on each.
- [ ] `deploy-and-verify` after merge.
