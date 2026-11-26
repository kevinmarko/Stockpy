# UI rewire: Today cycle story · Experiments hub · Diagnostics bench — walkthrough

Plan: `.claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md` (contracts C-1…C-6).
Tracker: `.claude/ui_rewire_cockpit_experiments_diagnostics_task.md`.

## Why

A month of backend work (paper-lab ledger, corporate actions, volume-aware fills, rule studies, four
sleeve families, research diagnostics) had little or no UI. A gap analysis found the research
diagnostics were CLI-only, corporate actions and fill realism had no screen, sleeve results were spread
over four screens, and the Today track-record card discarded most of the `quality` block it already
received. The operator picked three wireframe directions (Design canvas "Pilots UI Rewire"): B, then A,
then C2. The fourth (C1, a four-workspace nav regroup) is out of scope.

## What changed, by layer

### Pipeline (the one runtime change)
- `pipeline/context.py`: `RunContext.step_records` (list, by index).
- `pipeline/runner.py`: `AsyncPipelineRunner.run` appends one record per step —
  `ran | skipped | failed | timed_out | cancelled | not_reached`. Observability only: every exception is
  re-raised with a bare `raise`; the existing `step_elapsed_seconds` and the timeout-abandon path are
  unchanged. `timed_out` only when the runner's own `wait_for` expired (elapsed ≥
  `PIPELINE_STEP_TIMEOUT_SECONDS`); a fast in-step `TimeoutError` is `failed`; `CancelledError` is
  `cancelled`.
- `pipeline/cycle_steps_record.py` + `main_orchestrator.py`: `OUTPUT_DIR/cycle_steps.json` written from the
  orchestrator's `finally` (mode `full`, skipped on synthetic data, **written even when the cycle was
  abandoned**). Why not from `StateSnapshotStep`: a raising or timed-out step stops the runner, so the
  snapshot step never runs on exactly the cycles the strip must show (caught in plan review).

### Read routes (all fail-open read tier, plain `def`, honest fallbacks, never 500)
| Route | Helper | Notes |
|---|---|---|
| `GET /pipeline/last-cycle` | `pilots/cycle_steps.py` | + snapshot extras, dead-letter count, `file_age_seconds` |
| `GET /pilots/paper-broker/corporate-actions` | `pilots/paper_corporate_actions_view.py` | missing table ≠ empty table; batched enrichment |
| `GET /today/changes` | `pilots/today_changes.py` | 5 independent sources; attention never truncated; `attention_complete`; standing = current-state rows |
| `GET /strategy/experiments` (+ `/detail`) | `pilots/experiments.py` | one leaderboard across 6 families |
| `GET /diagnostics` (+ `/{id}`) | `shared/research_diagnostics.py` | 9 cards, uniform envelope |
| `/readiness` | `pilots/readiness.cached_readiness` | 60 s TTL, single-flight, successful payloads only |

### Webapp
- Today (`screens/Dashboard.tsx`, `components/cockpit/CycleStepsWidget.tsx`, `ChangeFeedWidget.tsx`,
  `FreezeProgressWidget.tsx`): step strip, "since you last looked" feed (per-viewer last-seen in
  localStorage), the track-record card now renders independence (effective N), holding periods, close
  reasons, sector share, Kelly pace, unrecorded entry costs.
- Strategies → Experiments tab (`screens/Experiments.tsx`, `components/SleeveDetailDrawer.tsx`).
- Research → Diagnostics bench (`screens/DiagnosticsBench.tsx`).
- Paper Broker → Corporate actions tab (`components/CorporateActionsPanel.tsx`).

## Honesty decisions worth knowing
- **No peeking.** Rule-study arms (`docs/experiments/README.md`) and lab arms (`lab_README.md` L7) show
  counts only until their pre-registered read is frozen — in the list *and* in the drawer (the drawer was
  a back door, caught by the honesty audit). Lab arms have no machine-readable read state yet, so they
  stay counts-only.
- **One track-record number.** The main_pipeline row and `track_record` use the readiness freeze count;
  sleeve counts are raw closed rows (round trips not merged yet — labelled).
- **Units never mixed.** `progress` only when the needed count is in trades; S2 counts entries, S3 counts
  sessions → no bar, a reason.
- **Failure is not zero.** A failed feed source has `count: null` and the widget names it; a failed
  diagnostics index says so instead of "none registered"; an unreadable IC comparison is "not
  measurable", never a green "met".
- **Tone only from a library verdict** (e.g. `sleeve_ic` flags) — never our own good/bad judgement.
- Cumulative realized P&L is drawn as a step line (it only changes at a close).

## How it was built
Six agents in parallel worktrees against fixed JSON contracts (Opus for the runner, experiments and
diagnostics backends; Sonnet for the feed routes and both webapp halves), merged here. Reviews: a Fable
plan review (changed the cycle-record design, units, track-record source), an honesty audit (12 fixes,
incl. the drawer no-peek hole), an API-parity review (10 findings), a Fable final review (no must-fix;
6 should-fix), and a Playwright browser pass (focus-restore bug, smoothed P&L line, mid-word breaks).
Two worktrees were created on a ~130-PR-old base; both moved to the right base before writing screens.

## Follow-ups (not in this PR)
- Persist per-order `fill_context` (impact bps, ADV participation) — an execution write-path change.
- Merge round trips in `pilots/paper_outcomes.py`.
- Machine-readable lab registry (groups, arms, min n, controls, read state).
- A scheduled job that writes the three diagnostics artifacts.
- `paper_vs_backtest` card (needs a library move and a persisted V3X trades dump).
- Lift `RunPipelineStep`'s inner sub-steps into the strip.
- C1 navigation regroup.
- Test tooling: `tests/test_risk_gate_missing_price_invariant.py::test_no_unreviewed_builder` (and any
  other repo-walking AST test) scans `.claude/worktrees/*` copies and fails while agent worktrees exist —
  seen in this PR's first full `make local-ci` run (1 failure out of 22,004; it passed with the merged
  worktrees removed). Exclude `.claude/worktrees` the way the bandit step already does.
- Cosmetic: "1 splits applied" pluralisation in the cycle-strip extras; a long error constant in a narrow
  step tile still wraps mid-token.
