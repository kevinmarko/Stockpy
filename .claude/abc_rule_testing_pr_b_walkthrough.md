# PR-B walkthrough: rule-study shadow ledger + S2 ATR stop

Plan: `.claude/abc_rule_testing_pr_b_implementation_plan.md` (Revision 2 governs). Tracker:
`.claude/abc_rule_testing_pr_b_task.md`. Study: `docs/experiments/s2_atr_stop.md`.

## What it does

For every new main_pipeline paper entry (on or after 2026-11-24), `RuleShadowStep` opens one
virtual leg per S2 arm (A=2.5, B=2.0, C=3.5 ×ATR) at main_pipeline's own entry price and entry
ATR. Each regular-hours cycle evaluates the open legs on the same dashboard row: exit signal first,
then the arm's ATR stop. No orders, no capital, nothing counted toward the freeze or Kelly.
`scripts/rule_study_report.py` prints progress only until the pre-registered read point.

## Pieces

| Piece | File |
|---|---|
| Rule-arm ids + isolation (for future paper-capital arms; none run) | `execution/rule_arm_ids.py`, `is_paper_sleeve_strategy`, `_bridge_exclusion_reason`, `family_of` |
| `experiment_arm` metadata | `OrderIntent` → `FMPPaperBroker.submit_order` → `apply_fill` |
| Study registry | `execution/rule_studies.py` |
| Leg store (`rule_shadow_legs`) | `data/rule_shadow_store.py` |
| Runner | `execution/rule_shadow.py::run_rule_shadow` |
| Step | `pipeline/production_steps.py::RuleShadowStep`, after `BrokerExecutionStep` |
| Universe source 7 + observe-only split | `pipeline/advisory_inputs.py`, `pipeline/production_steps.py::_split_rule_study_observe_rows` |
| Report | `scripts/rule_study_report.py` |
| Test isolation | `conftest.py::_isolate_rule_shadow_db_in_tests` + session baseline |

## Design decisions

- **Shadow ledger instead of paper-capital arms** (Fable checkpoint): real arms differ from A for
  reasons other than the stop (cash/cap/risk-gate rejections, fill timing, anchor drift, re-entry
  collisions). The ledger pairs exactly.
- **Observe-only names.** Keeping open-leg symbols in the universe is needed (arm C outlives
  main_pipeline's close), but such a name must not become tradeable. Names added only by the leg
  source are scored, then split off the dashboard, `ctx.symbols` and the module scores at the end
  of `RunPipelineStep`; only `RuleShadowStep` sees their rows. Residue: they still enter the
  cross-sectional `pre_compute` ranks (≤ 25 names, typically 0–3). Disclosed in
  `docs/architecture/execution.md` and the study doc.
- **Fail closed / never crash:** every write re-checks `should_persist(ctx)`; synthetic, abandoned
  and forced-account cycles write nothing; the step and runner never raise; the paper store is
  opened read-only.

## Fable pre-PR review (2026-11-23) and what changed

Each finding was checked against the code before acting.

1. **Late legs.** An entry the step missed on its own day would open legs later, after its arms
   may already have exited. Fixed: `plan_new_legs` skips it as `late_open` (logged).
2. **Observe-only Kelly rows under the gross cap.** An observe-only row's Kelly target counted
   toward `MAX_PORTFOLIO_GROSS` and could shrink tradeable targets. Fixed: `run_pipeline` gets the
   observe-only set, and `_apply_portfolio_gross_cap(exclude=...)` leaves those rows out (their
   own value is kept, never zeroed). Residue disclosed: score panel, forecasts.
3. **Market-close race.** The broker and the shadow step could read the clock on either side of
   16:00. Fixed: `BrokerExecutionStep` records `broker_market_clock`; `RuleShadowStep` reuses it.
4. **No fixed read.** Later report runs would keep moving the verdict. Fixed: the first run at/after
   the read point freezes `OUTPUT_DIR/rule_studies/<study>_read.json`.
5. **Report details.** UNDERPOWERED now uses the read-point divergence count; fresh open legs with
   no row yet are marked at entry (d = 0) instead of being dropped as unpriced.
6. **Funnel counts include observe-only names.** Disclosed only (the funnel key reconciles them).

Fable also confirmed the split's isolation, Kelly and freeze isolation, no lookahead, idempotency,
cost math, test isolation, and that the report matches the pre-registration.

## Defaults changed (features ship on)

- `RULE_STUDIES_ENABLED=True`, `RULE_STUDY_MAX_UNIVERSE_SYMBOLS=25`.
- The universe can gain observe-only symbols (open legs whose names no other source holds).
- No change to paper or live trading behavior. The gross cap now ignores observe-only rows (they are never traded).

## Verification

- Targeted: 442 passed (rule-study files, daemon step order, universe, census/liveness, docs sync,
  snapshot parity, forward-test and module sleeves).
- `make local-ci`: see the PR body.

## Code-review fixes (2026-11-24)

Nine `/code-review` findings on #1336, fixed by two agents in separate worktrees and combined here.

- **Observe-only names stay out of the tradeable run.** `RunPipelineStep` hands `run_pipeline` the
  universe without them. They get their own compute-only pass, `_run_rule_study_observe_pass`, scored
  against the tradeable cycle's pre-computed context with forecasts not persisted. A perturbation test
  in `tests/test_rule_study_isolation_fixes.py` covers this. The one write left is the
  raw-fundamentals archive.
- **Universe cap.** It counts only leg symbols no other source added. Only active studies' legs pin
  symbols (`open_leg_symbols(study_ids=...)`).
- **One market-clock reading.** `BrokerExecutionStep` passes `market_open=` to
  `_execute_broker_orders`, and `RuleShadowStep` reuses the same reading.
- **Timeout.** On a step timeout, a stop event makes the leftover worker's `may_persist` return False.
- **Live ATR rule.** A leg without an entry-snapshot ATR uses the current row ATR every cycle (no
  longer frozen at open).
- **Any-row exit.** Duplicate dashboard rows exit if any row carries an exit signal.
- **Report.** It reads legs strictly. It never freezes when legs or real closes are unreadable
  (exit 2), or when the agreement or a verdict is unavailable (READ PENDING). A no-spread sign-flip
  bound is None, never ADOPT.
  - Known effect: a study at its hard stop with too few comparable closes stays pending until data
    fills in.
