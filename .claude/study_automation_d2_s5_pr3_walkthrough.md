# Study automation D2 S5 PR 3: the adoption keys and the live paper exit code

Branch `study-automation-d2-s5-pr3`, off origin/main 7c58fbcb (S5 PR 1, #1556, merged). Plan:
`.claude/study_automation_d2_s5_implementation_plan.md` (sections 5.1-5.4, 8 "PR 3", 9, 13 and 14.1). Registration:
`docs/experiments/s5_exit_rules.md`. Template: S6 PR 2 (#1548, 119e2e66). PR 2 (the read, the card, the switch-on)
is built in parallel in another worktree and is not touched here.

## What it does

S5 compares main_pipeline's live paper exits (A: the signal exit and the fixed k x ATR stop) with B (A plus a
trailing stop) and C (A plus a 20-session time stop). This PR builds what an ADOPT writes and the live code that
honors it.

### The keys (plan 5.1)

| Key | Type / default | Arm | ADOPT writes |
|---|---|---|---|
| `PAPER_PIPELINE_TRAILING_STOP_ENABLED` | bool, False | B | `True` |
| `PAPER_PIPELINE_TIME_STOP_SESSIONS` | int 0..260, 0 = off | C | `20` (from `exit_profiles`) |

- `settings.py`: both fields; descriptions say PAPER ONLY, never the advisory path or the Robinhood queue.
- `shared/env_io.ALLOWED_KEYS`: both.
- `settings_keysets.SAFETY_CRITICAL_KEY_REASONS`: both (so `DANGEROUS_KEYS`: typed confirmation), as S6's key.
  The registration's "never a `DANGEROUS_KEYS` key" is read per the operator's 2026-11-29 reading (real-money /
  live-execution keys and credentials). The cooldown and auto-adopt reasons mention the new keys.
- Defaults are the control (off), as the default-value policy allows for an adoption key: an ADOPT flips them.

### Promotion (plan 5.2; `execution/rule_study_promotion.py`)

- `ALLOWED_KEYS` 7 -> 9; the bool in `_BOOL_KEYS`, the int in `_INT_CAP_KEYS` (0 = off; None reads as 0).
- `derive_change` for `KIND_EXIT_RULES` diffs the arm's `ExitArmProfile` against A's: B -> `Change(TRAILING, True,
  False)`, C -> `Change(TIME, 20, 0)`. A changed multiple would be a second change and refuse.
- `_exit_rules_baseline_reason` (`baseline_changed`): the live ATR multiple must equal k_act
  (`activation_controls`), and the OTHER S5 key must be at its control (B and C combined was not tested); missing
  or unusable values refuse.
- `control_keys`: both keys join every kind (S4 gets exactly them, S6 the probe plus them), so an S5 adoption
  defers while any other study is unsettled (operator N1: defer only, no pause). S2 and S5 read each other's keys,
  but S5's queue entry waits for S2 to settle before it activates, so they are never both unsettled (pinned).
- The ADOPT alert gains `_first_cycle_note` (operator N2): the trailing stop closes nothing on its first cycle (each
  mark starts at the entry price); the time stop names every open main_pipeline position already past its due date
  (and any legacy position it never stops). Never raises.

### S5's own pause (plan 5.4; `execution/rule_studies.py`)

`exit_rule_key_pause`: `exit_rule_key_on:<KEY>` while either key is on (or unreadable as its type), after the
generic compare. S2, S3, S4 and S6 do not pause on the keys (operator N1, pinned).

### The live exit code (plan 5.3; `main_orchestrator._execute_broker_orders`)

- Keys read once (`_exit_rule_keys`: the bool only when exactly True, the int only when an int > 0).
- With either key on and positions held: the state is read off the event loop (`_read_exit_state`), strict.
  Unreadable -> no trailing or time stops that cycle (WARNING); the signal exits and the ATR stop still run.
- `_plan_exit_rule_stops` (pure) decides with PR 1's shared functions (`paper_entry_rules.evaluate_trailing_stop`,
  `time_stop_due`), after the signal exits and the ATR stop, in the shadow's order: trailing (on the ATR stop's
  evaluation row: the stop-check bid may trigger it), then the time stop (at a usable, guard-passing FILL price,
  else a counted wait). A position with no row is seeded at its entry price (held before the flip included).
  Legacy positions (no `entry_ts`) and an unknown calendar get no time stop (counted). The trailing stop needs the
  ATR multiple > 0 (a WARNING otherwise) and is withheld when the ATR stop evaluation failed.
- The mark is raised after the exit check, for positions still held, from the fill price only (the extended bid
  included, never the stop-check bid), behind the guard (a guard-failing price bumps `guard_skips`).
- Writes: one transaction (`_write_exit_state` -> `apply_exit_state_cycle`) off the loop, behind `may_persist()`
  at write time; a dry run or no gate writes nothing; a failed write only leaves the marks where they were.
- A triggered exit is a full URGENT SELL in a new `elif` after the ATR stop branch, routed exactly like it
  (`OrderManager`, risk gate, kill switch, `stops_sent`). Close reasons `stop_trailing` / `time_stop` with new
  `execution/trade_context.py` builders. In pre/post: a LIMIT a buffer below the bid; the trailing stop sets
  `ext_old_quote_exit` and joins the submission re-check against its level; the time stop never uses the old quote.
- Cooldown (operator N3): with the trailing key on the query reads `stop_atr` and `stop_trailing` closes
  (`symbols_closed_with_reason_since` now also takes several reasons); never `time_stop`. Key off: the same
  one-reason call as before.

### The state (`data/paper_account_store.py`)

`paper_position_exit_state` on `PaperAccountStore`'s `Base` (created by `create_all`; the root conftest's
paper-DB isolation covers it): unique `(strategy_id, symbol, entry_ts)`; `high_water_price`, `high_water_at`,
`guard_skips`, `time_stop_sessions`, `time_stop_due_date`, `time_stop_wait_cycles`, `created_at`, `updated_at`.
Methods `exit_state`, `seed_exit_state`, `raise_high_water`, `set_time_stop_due`, `bump_exit_guard_skips`,
`bump_time_stop_wait`, `apply_exit_state_cycle`. A stock split divides a mark last raised before the ex-date
(`_adjust_exit_state_for_split`).

## Deviations from the plan, and why

1. **An extra column, `time_stop_sessions`.** The plan's columns have no record of which N a stored due date was
   computed for. If the key changed (a rollback then a hand-set 15, say), a stored due date would be wrong forever
   ("set only while NULL"). The row keeps N; a different live N recomputes the due date.
2. **Split handling (not in the plan).** A split rebases `avg_entry_price` but would have left the mark on the old
   share basis, so a 4:1 split would trip the live trailing stop at once. `apply_split` now moves the mark. The same
   gap existed in PR 1's shadow (`_adjust_shadow_legs_for_split` did not move an S5 leg's `high_water_price`, so a
   split would trip arm B's shadow trailing stop); fixed here too, in the same transaction, only when the column
   exists.
3. **The cooldown reads `stop_trailing` only while the trailing key is on**, so the key-off query is the exact
   original call. After a rollback, a recent `stop_trailing` close no longer cools down (the rule is off).
4. **The mark is maintained with either key on** (plan: "Each cycle, with either key on"), so with only the time
   stop on, marks still accrue; turning the trailing key on later starts from those marks, not the entry price.

## Coordination with PR 2

- PR 2 adds a temporary `manual_adoption_only` branch in `derive_change` for `KIND_EXIT_RULES` (plan section 6).
  This PR replaces it with the real derivation; whichever merges second keeps this PR's branch and drops PR 2's
  temporary test.
- PR 2 merged first (#1558, 5e2ed425) with RUNBOOK §3.30 (the read); this PR's section is §3.31 (the keys), and §3.30's "ADOPT is a recommendation only" bullet now points to it.
- `docs/experiments/README.md` (the S5 index row) is left to PR 2.
- The S5 promotion tests here build PR 1's test definition (`tests/test_rule_shadow_s5_exit_rules.py::resolved`)
  because `STUDY_QUEUE[2].definition` is still None on main.

## Verification

Filled in from the runs below (see the PR description for the final table).
