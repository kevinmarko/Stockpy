# Study automation D2 / S4 PR 2: read, report-only adoption, switch-on (walkthrough)

Plan: `.claude/study_automation_d2_s4_implementation_plan.md` (APPROVED 2026-11-28), sections 3, 4, 5 "PR 2",
6 and "Operator answers". PR 1 (collection, `.claude/study_automation_d2_s4_pr1_walkthrough.md`) is merged.

**Defaults changed:** none, and no new setting. **Behaviour that changes on `git pull`:** S4 is now activatable.
With `RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED` on (the default), the daily queue pass activates it as soon as a
slot frees (S2 or S3's shadow read freezes). It writes nothing outward: shadow legs and deferral rows only, no
orders, no paper-account write, no setting.

## What was built

| File | Change |
|---|---|
| `execution/rule_studies.py` | `KIND_DEFERRAL` added to `SUPPORTED_KINDS`; `STUDY_QUEUE[0].definition` is the registered S4 (the plan's table, moved from `tests/test_rule_shadow_s4_deferral.py::s4_definition`). It validates at import (`_validate_queue` now validates a supported deferral definition). S6 / S5 stay `collection_not_built`. |
| `execution/rule_study_read.py` | `_build_deferral_report` (dispatched from `build_report`, new kwargs `deferrals`, `deferrals_error`), `deferral_entries`, `_deferral_mark`, `_session_close_utc`, `_deferral_exploratory`, `_load_deferrals`, `_deferral_pending_reason` (the deferral branch of `read_pending_reason`); `freeze_identity` adds `kind`, `min_usable_pairs`, `min_effect` for the deferral kind only and `_frozen_is_stale` checks them (missing = stale); `freeze_or_load_read` hides a pending deferral read's results, as for an entry read. |
| `scripts/rule_study_report.py` | Re-exports; `build_report` wrapper passes the deferral kwargs; `main` loads the deferral rows (strict; failure = DATA UNAVAILABLE, exit 2), the entry-decision log (coverage; failure = DATA UNAVAILABLE) and, only once a cheap `compute_results=False` probe says the read point is reached, the legs' stored closes; `_format_deferral_report`. Docstring section on deferral studies. |
| `execution/rule_study_promotion.py` | `derive_change` returns `(None, "manual_adoption_only: ...")` for the deferral kind, so `_decide_inner` gives `S_MANUAL`: nothing written, no audit row, no alert. `ALLOWED_KEYS` unchanged. |
| `pilots/rule_studies.py` | Deferral card: `_load_deferrals` (unreadable -> `data_unavailable`), deferral `preregistered` block, a progress block with only the registered fields (`entries`, `legs_per_arm`, `weeks_elapsed`, `read_point`, `read_point_reason`, `pending_b`, `hard_stop`; agreement / divergence / lost share null), a deferral `sample_eta` (B has no planned n), and the frozen-file check also compares the deferral identity keys. |
| `webapp/` | `types.ts` (`pending_b`, `min_usable_pairs`, `min_effect`), `RuleTests.tsx` (deferral checklist: extended entries meter, pending-B line, "agreement measured at the read point"; arm rule labels; divergence / lost share not shown as unavailable data; the live-settings note "recorded only"; kind label), `mock.ts` (`s4Study`, `MOCK_RULE_STUDIES.lab_s4_active`; the default queue's S4 row is now `waiting_for_slot`, like the live backend), `RuleTests.test.tsx`. |

## The read, as built (plan section 3)

- **Progress before the read point** (CLI, `--json` and the API card): the extended entries counted, legs per
  arm by status, weeks elapsed, the read point and the pending-B count, plus registry facts. Pinned by a key
  allowlist test; the words agreement, mean_d, p_value, cancel, exited, verdict never appear.
- **Read point:** the first 80 deferral rows (by A's entry time) all resolved, or the hard stop (40 weeks).
  At the hard stop the cohort is the first 80 entries; any still pending is dropped (`pending_at_hard_stop`).
- **Marks (S3 rule):** a leg closed before the read day keeps its `net_ret`; an open leg or one closed on the
  read day is marked at the stored close of the last completed session before the read day, with the exit
  cost (`leg_returns`). That close must be later than the leg's entry (the later of `source_entry_ts` and
  `opened_at`), else the read pends; a close past the last stored bar within the 3-session grace pends; a
  symbol with no stored closes, or whose bars stopped earlier, drops the pair (`mark_gap`, counted).
- **Pairs:** `opened` -> d = B - A; `deferred_cancelled` / `a_exited_first` -> B = 0; `a_lost`, `b_unpriced`,
  `b_missed_session`, `row_lost` on either leg, a missing leg and an unknown status drop the pair, counted.
- **Inference:** d clustered by the ET ISO week of A's entry; `sign_flip_lower_bound` with the registered
  alpha 0.05, 10,000 draws and seed 20261127 gives the one-sided p; the same call on -d is the mirrored
  lower-tail p, used only for the `extended_better` label; tail `_pct(net_B, 5) >= _pct(net_A, 5)`.
- **Verdicts in order:** SHADOW_INVALID (agreement measurable and < 0.90) -> UNDERPOWERED (< 40 usable pairs,
  also when the agreement is unavailable: operator answer 3; `read_pending_reason` then returns None, so it
  freezes) -> pending (agreement unavailable) -> ADOPT (mean d >= 0.005, p < 0.05, tail no worse;
  `recommended_arm = "B"`, `report_only`) -> KEEP (`verdict_sub_reason = "extended_better"` when mean d <=
  -0.005 and the mirrored p < 0.05).
- **Exploratory, at the read only:** d by decision session, d by `ext_spread_bps` median split (unknowns
  counted), the cancelled share and exited-first count, B's open lag (hours from A's entry to B's
  `opened_at`), pairs whose legs opened under different multiples (plus legs opened off the registered
  2.5), the coverage line (extended `taken` decisions in the log since the start vs the study's entries).
- **Disclosures:** cancels whose `Action_Signal_Pre_Macro` was BUY (operator answer 2), and the PR 1 case
  "vendor bar not yet published -> B opened at the prior close": B legs whose entry price equals the stored
  close of the last stored session before B's open date are counted (`b_opened_at_prior_close`), with the
  ones that could not be checked (`b_prior_close_unchecked`). Never corrected, never changes the verdict.

## Deviations from the plan, and why

1. **Read point vs. marks.** The plan's read point includes "every still-open cohort leg has a mark close".
   Here `read_point` is the cohort-resolved / hard-stop condition, and a missing or too-early mark makes the
   read **pend** (`marks_pending`, nothing measured shown, nothing frozen). The effect is the same (no read
   until the marks exist), and it keeps the API path (which never loads closes) able to report the read point
   without computing anything.
2. **A pending read hides its results** (like S3's entry kind, unlike S2), so with the agreement unavailable
   and >= 40 pairs no d / p / verdict is printed or stored before the freeze ("no leaks anywhere").
3. **Agreement input:** S2's `shadow_agreement` over all of the study's arm A legs (as S2 does), not only the
   cohort.
4. **Mark-close time with the calendar unavailable** is 13:00 ET (the stricter close): a mark then waits a day
   rather than predate an entry.
5. **Decision-log read failure is DATA UNAVAILABLE** for S4 (it only feeds the coverage line, but a transient
   failure must not freeze an "unavailable" line into the one read).
6. **Webapp** changed (types / mock / screen / test): without it the S4 card showed "Divergent pairs:
   unavailable: progress unreadable" and an unavailable agreement, which misread a by-design null as a
   failure.
7. **Not done (pre-existing, out of scope):** `pilots/rule_study_lab.py::compute_study_detail` only looks up
   `RULE_STUDIES`, so the detail endpoint returns `unknown_study` (404) for any activated queued study, S4
   included: the Arms / Entries tabs show the generic error state, the Overview works. Exposing S4's entries
   tab needs its own no-peek review (an entry's per-arm leg count shows which B rows opened).

## Verification
Results are in the hand-off report (targeted tests, the origin/main failure check for the new read tests,
`local_ci.py --profile quick`, the full offline suite, typecheck + vitest, and a mock-mode Playwright check of
the S4 card with 0 console errors).
