# Batch review 16 follow-ups: walkthrough

## What changed
- **br011** `ml/registry_io.py::load_registry`: a repo-owned field (`notes`, `owner`, `materiality_tier`, `role`) the
  repo sets to `null` is removed from the merged entry (and from the machine-global copy on its self-sync). A missing
  key keeps the local value; a `null` on any other field (metrics) is untouched. A retrain write-back
  (`update_model_metrics` -> `_dump_registry` splice) re-serializes the merged entry, so the key just disappears from
  the file: no crash, no resurrection. Documented in the module header and `docs/architecture/ml-and-reports.md`.
- **br016** `scripts/lab_sleeve_build.py`: the stale-bar hold is byte-for-byte as before. New: on the 3rd
  consecutive nightly stale-bar hold of a family, one `error` event (delivered at high priority by
  `Scheduler.emit`, same path as lab pause pushes) naming the family and every stale name. State: no existing
  append-only record holds the stale-hold reason, so `lab_sleeves/stale_holds/<family>.json`
  ({count, first_end, last_end, pushed, stale}), atomic replace, one count per pinned session, removed when the
  family passes the stale check, dry run reads but never writes or pushes. One push per streak (`pushed` latch).
  Other hold reasons (bars unavailable, SPY end mismatch, L4 complete-book) neither count nor reset.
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
| br016 | `scripts/lab_sleeve_build.py` stale hold (#1575) | `allowed = floor(0.02 x names)` is 0 below 50 names, so on a small universe one delisted held name holds the family forever. | Fixed as an alert, not an exemption (operator, 2026-12-02). The hold stays strict; after 3 consecutive nightly stale-bar holds of a family one high-priority push names the family and the stale names (once per streak), so the operator decides. State: `lab_sleeves/stale_holds/<family>.json`. Pinned in `tests/test_lab_sleeve_build.py`. |
| br018 | `scripts/lab_scheduler.py::freeze_window` (#1568) | L4's freeze runs a full L9 book build that L4's guard B never reads, and an L9 failure suppresses L4's draft note. | Fixed (batch review 16 follow-ups, 2026-12-02). Verified L4's guard B (`l4_random_rules_guard`) never reads the L9 window; `finish_group` now skips the window build for L4 only. No read, gate, date or result changes (dated notes in `docs/experiments/lab_README.md` and `l4_etf_trend.md`). Pinned in `tests/test_lab_scheduler.py`. |

br003, br020 and br022 stay open, parked by the operator to be picked up when those files are next touched or at
batch review 17.

## Verification
See the PR body (targeted tests, fail-before proof, `local_ci --profile quick` table).
