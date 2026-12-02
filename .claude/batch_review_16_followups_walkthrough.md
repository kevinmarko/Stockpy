# Batch review 16 follow-ups: walkthrough

## What changed
- **br011** `ml/registry_io.py::load_registry`: a repo-owned field (`notes`, `owner`, `materiality_tier`, `role`) the
  repo sets to `null` is removed from the merged entry (and from the machine-global copy on its self-sync). A missing
  key keeps the local value; a `null` on any other field (metrics) is untouched. A retrain write-back
  (`update_model_metrics` -> `_dump_registry` splice) re-serializes the merged entry, so the key just disappears from
  the file: no crash, no resurrection. Documented in the module header and `docs/architecture/ml-and-reports.md`.
- **br016** no code change. A streak alert was built, then dropped (operator, 2026-12-02): the stale-bar
  hold already emits an `error` event every night it holds, which `Scheduler.emit` pushes at high priority with
  the stale names, so "keep strict, alert loudly" is already the behavior.
- **br018** `scripts/lab_scheduler.py::finish_group`: L4 skips `freeze_window`. Verified first:
  `scripts/lab_guards.py::guard_report` takes the `l4_random_rules_guard` branch for L4 and never calls
  `read_lottery_window`; nothing else reads `l9_windows/l4_etf_trend.json`. The frozen-read readability check and the
  dry-run stop are kept for L4. Same guards-log trigger label as before. New dated 2026-12-02 notes appended to
  `docs/experiments/lab_README.md` and `docs/experiments/l4_etf_trend.md`.
- **br002** comments only in `engine/advisory.py` and `pipeline/production_steps.py`.

## Observation (not changed)
The existing stale-hold event is itself `push=True` kind `error`, so a held family already pushes a high-priority
alert each night. The new streak push is a distinct, named, once-per-streak message; the nightly one is left as is
because the operator said to keep the hold exactly as it is.

## Replacement rows for docs/known_issues/batch_review_16_fixes_2026_12.md (applied by the operator)
| br002 | `engine/advisory.py` forecast persistence (#1615, #1618) | A symbol outside the live-quote set persists its forecast anchored on the bar close, and br15-001's live re-evaluation does not re-persist it. | Closed by design (operator, 2026-12-02). A persisted forecast is anchored on the price it was computed from; the live re-evaluation deliberately does not re-persist. Comments added at both call sites; no behavior change. |
| br011 | `ml/registry_io` merge of the machine-global copy (#1619) | A note deleted from the repo's `ml/registry.yaml` can come back from the local copy, because the repo wins only fields it still has. | Fixed (batch review 16 follow-ups, 2026-12-02). A repo-owned field (`notes`, `owner`, `materiality_tier`, `role`) set to `null` in the repo is deleted by the merge and from the local copy on its self-sync; a missing key keeps today's behavior; metrics are never tombstoned. Pinned in `tests/test_registry_load.py`. |
| br012 | `pipeline/production_steps.py` (#1620) | An advisory-only SELL on a name outside the live-quote set is priced from the bar close, so it reaches the queue one cycle late. | Not a bug. The second pass in `pipeline/production_steps.py` already re-prices a held SELL on its bar close via a live quote in the same cycle (`tests/test_advisory_quotes_candidates_only.py::...::test_held_sell_on_bar_close_is_still_re_priced`, added by #1620). |
| br016 | `scripts/lab_sleeve_build.py` stale hold (#1575) | `allowed = floor(0.02 x names)` is 0 below 50 names, so on a small universe one delisted held name holds the family forever. | Not a bug as found (operator, 2026-12-02: keep it strict). The hold is never silent: each held night emits an `error` event that the scheduler pushes at high priority with the stale names, so the operator decides. No code change. |
| br018 | `scripts/lab_scheduler.py::freeze_window` (#1568) | L4's freeze runs a full L9 book build that L4's guard B never reads, and an L9 failure suppresses L4's draft note. | Fixed (batch review 16 follow-ups, 2026-12-02). Verified L4's guard B (`l4_random_rules_guard`) never reads the L9 window; `finish_group` now skips the window build for L4 only. No read, gate, date or result changes (dated notes in `docs/experiments/lab_README.md` and `l4_etf_trend.md`). Pinned in `tests/test_lab_scheduler.py`. |

br003, br020 and br022 stay open, parked by the operator to be picked up when those files are next touched or at
batch review 17.

## Verification
See the PR body (targeted tests, fail-before proof, `local_ci --profile quick` table).
