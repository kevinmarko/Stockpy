# PR-B — rule arms + S2 ATR-stop study (Phases 2–3 of `abc_rule_testing_implementation_plan.md`)

Branch `rule-arms-s2`. Re-planned at the checkpoint (2026-11-23) after #1319/#1320/#1322/#1323/#1325/#1332
merged. This file supersedes the Phase 2 design in the parent plan where they differ.

## What changed at the checkpoint (and why)

The parent plan had arms re-run `_execute_broker_orders` with an `EntryRules`/`ExitRules` override object
and size off their own sleeve equity. Reading the merged code:

- main_pipeline never adds to a held name: it buys only when `symbol not in open_symbols`, and it closes
  in full (signal exit via `EXIT_SIGNALS = {SELL, TRIM, RISK REDUCE, AVOID}`, or the ATR stop). So one
  main_pipeline entry = one full round trip.
- `evaluate_atr_stops(..., multiple=)` is a pure function with no `strategy_id` dependence.
- S2 varies **only the exit rule**.

So for S2 we don't need to refactor `_execute_broker_orders` at all (the riskiest change in the old
plan, which needed an arm-A golden test). Instead, **arms mirror main_pipeline's entries with the same
quantity and differ only in the ATR-stop multiple.** Each main_pipeline entry becomes a pair of round
trips (A and B, A and C) on the same name, entered the same session at nearly the same price and with
the same qty. The paired per-entry difference cancels the market and signal noise that a two-sample
comparison would have to beat, so far fewer trades are needed.

Arm A is the live main_pipeline. It is unchanged and untagged: no edit to its order path, its Kelly,
its freeze count or its entry rules.

The `EntryRules` refactor is deferred until a study varies an **entry** rule. The entry-decision log
(PR-A) already answers pure entry filters without capital.

Disclosed limitation: arms see A's entry stream. A's entries depend on A's own holdings (sector cap,
stop cooldown), so S2 measures "the exit rule's effect, conditional on A's entry stream". It does not
measure a fully independent B pipeline. This is said in the study doc.

## Design

### Ids — `execution/rule_arm_ids.py` (new, stdlib-only leaf)
- `RULE_ARM_PREFIX = "rulearm/"`. `rule_arm_id(study, arm) -> "rulearm/<study>/<arm>"` validates
  `study` against `^[a-z][a-z0-9_]*$` and `arm` against `^[A-Z]$`, and checks length ≤ 50. It raises
  `ValueError` otherwise.
- `parse_rule_arm_id(sid) -> Optional[Tuple[study, arm]]`, `is_rule_arm_strategy(sid)`.
- `experiment_arm_tag(study, arm) -> "<study>:<arm>"`.
- `execution/module_sleeve_ids.py::is_paper_sleeve_strategy` also returns True for rule arms, so main's
  risk-context exclusion (`main_orchestrator.py:1422`, a denylist) picks them up with no orchestrator edit.

### Isolation, checked point by point against the merged code
| Point | Filter style | Change |
|---|---|---|
| main risk context (`main_orchestrator.py:1422`) | denylist `is_paper_sleeve_strategy` | extend the predicate |
| Kelly / transactions bridge (`_bridge_exclusion_reason`) | allowlist `MODEL_TRADE_STRATEGIES` | add an explicit `rulearm` deny with its own reason (as for module sleeves) |
| freeze (`feature_freeze_status.pipeline_owned`) | `== main_pipeline` | none (test pins it) |
| probe cold-start count, daily cap, stop cooldown, entry indicators, `own_pos` | `== main_pipeline` | none |
| `pilots/paper_outcomes.family_of` | prefix chain | add `"rule_arm"` family |
| module / forward-test sleeves' own position filters | their own prefix | none |

### experiment_arm wiring
- `OrderIntent.experiment_arm: Optional[str] = None` (`execution/broker_base.py`).
- `FMPPaperBroker.submit_order` passes `experiment_arm=intent.experiment_arm` to `store.apply_fill`, and
  `pilot_id` stays as is. `apply_fill` already writes the column on orders, positions, closed trades and
  entry snapshots.
- Arms set `"s2_atr_stop:B"` / `"s2_atr_stop:C"`. main_pipeline stays NULL (A is identified by its
  `strategy_id`; with up to two concurrent studies, one tag column can't name A in both).
- Excluded from `make_client_order_id` (not a trading field), like `decision_context`.

### Study registry — `execution/rule_studies.py` (new)
`RuleStudy(study_id, title, doc_path, start_date, control_value, arms={arm: ArmSpec(atr_multiple=…)},
planned_pairs, status)`. Here `control_value` is A's value that the study was registered against.
- `ACTIVE_STUDIES` holds S2 only: `s2_atr_stop`, start 2026-11-24, A = 2.5, B = 2.0, C = 3.5,
  `planned_pairs` from the study doc.
- `active_studies(settings)` returns the registered studies with `status == "active"`. A study is
  **paused with a reason** when the live control no longer matches `control_value` (here:
  `PAPER_PIPELINE_ATR_STOP_MULTIPLE != 2.5`, or ≤ 0). If A changes mid-study the pairs stop being
  comparable, so arms stop opening new entries. Their exits still run.
- At most 2 active studies (`MAX_ACTIVE_STUDIES`, asserted by a test).

### Arm runner — `execution/rule_arms.py` (new; mirrors `run_module_sleeves`' structure)
Pure planner + async runner, never raises, `may_persist` re-checked before every order.

**Gates (in order):**
1. `RULE_ARMS_ENABLED`.
2. `ADVISORY_ONLY`.
3. `resolve_broker_backend() is None`.
4. US market open.
5. At least one active study.
6. Kill switch (halts), via the risk gate with **the same skip set as main_pipeline** (`_paper_regime_skip`
   output). The step reuses main's helper so arm entries face the gates A's did.

**Entries (mirror):** for each active study and arm, and each main_pipeline open position that meets all of:
- its `entry_ts` falls in the current ET session and on or after the study `start_date`;
- the arm does not hold the symbol;
- the arm has no order for that symbol at or after main's `entry_ts`. This is the idempotency check.
  It is backed by `OrderManager`'s deterministic id, because we pass `timestamp=main entry_ts`, so a
  re-run yields the same `client_order_id` and the store no-ops a FILLED one.

When all of these hold, BUY with **the same qty** as main's position at the live quote. `decision_context`
copies main's entry indicators (incl. `atr_at_entry`), adds `source_entry_ts` / `source_entry_price`
/ `study` / `arm`, and sets `provenance_tag="rule_arm:<study>/<arm>"`. Mirroring only same-session entries
means a missed cycle never back-fills at a stale price. A miss is reported, not retried.

**Exits, for each arm-held name:**
1. **Signal exit.** If the cycle's dashboard row has `Action Signal ∈ EXIT_SIGNALS`, close in full
   with `build_exit_context` (close_reason `signal_*`). These are the same signals A acts on.
2. **ATR stop.** Otherwise run `evaluate_atr_stops(positions=arm_pos, rows_by_symbol, entry_indicators=
   store.open_position_entry_indicators(arm_id), multiple=arm.atr_multiple, signal_exit_symbols)`
   and close via `build_stop_exit_context` (close_reason `stop_atr`). Missing ATR means skip with a
   reason, never a guessed stop.
3. A held name with no row this cycle is held and reported. A does the same.

Exits run even when the study is paused (arm positions are never orphaned).

**Budget.** `apply_gross_cap(plans, current_gross=Σ|rulearm mv|, cap=RULE_ARM_MAX_ACCOUNT_FRACTION ×
account equity)`; closes pass first. A BUY also needs `cash − sleeve_short_reserve` ≥ notional. On
the live account today: cash ≈ $86.8k; held gross is fwd-test ≈ $5.3k, main ≈ $1.0k, manual ≈ $3.5k,
module sleeves 0 so far (their cap is 40%). At 0.15 (≈ $15k) the arms can never crowd out main_pipeline,
whose positions run $0.3–1k each.

### Step — `RuleArmStep` (`pipeline/production_steps.py`), right after `BrokerExecutionStep`
It needs `ctx.dashboard_df` and main's fills from this cycle. It is modeled on `ModuleSleeveStep`:
- enabled flag, then `should_persist(ctx)`;
- `wait_for(PIPELINE_STEP_TIMEOUT_SECONDS)`;
- `may_persist=lambda: should_persist(ctx)`;
- `dry_run=bool(ctx.force_account)`;
- result in `ctx.context_extras["rule_arms"]`.

The lead wires it in `main_orchestrator.py`'s full step list.

### Report — `scripts/rule_arm_report.py` (new, read-only)
- **Pairs.** Each arm closed trade is paired with A's `main_pipeline` closed trade for the same symbol
  whose `entry_ts == source_entry_ts`. Per-pair metric `d = arm realized_pnl_pct − A realized_pnl_pct`.
- **Reported:**
  - n complete pairs per arm;
  - open/unpaired counts (A re-entered while the arm still held, or the arm missed the mirror);
  - mean/median d.
- **Inference.** A paired t on d with standard errors clustered by entry date, plus the share of pairs
  with d = 0 (stops that never diverged).
- **No verdict before `planned_pairs`.** The script prints progress only until then. `--json`.
  Data read via `db_config`.

### Settings (ship on, per the default-value policy)
- `RULE_ARMS_ENABLED: bool = True`
- `RULE_ARM_MAX_ACCOUNT_FRACTION: float = 0.15` (0–1)

Classify both in `shared/env_io.py` (ALLOWED_KEYS). Regenerate `docs/settings_liveness.json` and
`docs/settings_field_census.{json,md}`.

## Build split (builders run only targeted tests; lead integrates and runs `make local-ci`)
| Builder | Model | Owns |
|---|---|---|
| B1 ids + isolation | Sonnet | `execution/rule_arm_ids.py`, `is_paper_sleeve_strategy` branch, `_bridge_exclusion_reason` rulearm deny, `family_of` rule_arm, `tests/test_rule_arm_ids.py` (ids + every isolation row above incl. freeze) |
| B2 experiment_arm | Sonnet | `OrderIntent.experiment_arm`, `FMPPaperBroker` → `apply_fill`, test in the existing broker test file + a client_order_id-unchanged test |
| B3 runner + registry + report | Opus | `execution/rule_studies.py`, `execution/rule_arms.py`, `scripts/rule_arm_report.py`, `tests/test_rule_arms.py`, `tests/test_rule_arm_report.py` |
| Lead | Opus | `RuleArmStep`, `main_orchestrator.py` wiring, settings + env_io + regen, docs |

B1 and B2 are independent of the checkpoint review's outcome and start immediately. B3 starts after Fable's review.

## Documentation step
- `docs/experiments/s2_atr_stop.md` (new, pre-registered; template `docs/experiments/README.md`).
- `docs/experiments/README.md` (list S2).
- `docs/architecture/execution.md` (rule arms, isolation table).
- `docs/architecture/testing.md` (new test files).
- `docs/FEATURE_TIER_HISTORY.md` entry.
- `CLAUDE.md`/`AGENTS.md`: add `RuleArmStep` to the daemon step chain line.
- PR body: defaults changed (`RULE_ARMS_ENABLED=True` adds paper orders under `rulearm/*`; main_pipeline
  behavior unchanged).
- Task tracker and walkthrough: `.claude/abc_rule_testing_pr_b_{task,walkthrough}.md`.

## Verification
- Targeted:
  - `tests/test_rule_arm_ids.py`
  - `tests/test_rule_arms.py`
  - `tests/test_rule_arm_report.py`
  - `tests/test_module_sleeves.py`
  - `tests/test_strategy_forward_test.py`
  - `tests/test_feature_freeze_status.py`
  - `tests/test_paper_outcomes*.py`
  - the broker tests
  - `tests/test_production_steps*.py`
- `make local-ci` once, table in the PR.
- **After deploy:**
  - the first market-hours cycle with a main_pipeline entry produces mirrored `rulearm/s2_atr_stop/{B,C}`
    rows with `experiment_arm` set;
  - `feature_freeze_status.py` count unchanged;
  - `rule_arm_report.py` shows the pair as open.

---

## Revision 2 (2026-11-23, after Fable's checkpoint review): S2 runs as a shadow ledger

This revision supersedes "Arm runner", "Step", "Report", "Settings" and B3 above. The ids, the isolation
work and the `experiment_arm` wiring (commit 1c8a9e86c) stay. They are the base for later
entry-rule studies, where an arm's book genuinely differs from A's.

**Why the switch.** Fable's review found that live mirrored arms differ from A for reasons other than
the stop multiple:
- (H2) a cash, gross-cap, risk-gate or stale-quote miss hits one arm only;
- (H3) exits land a cycle apart;
- (H4) fill drift moves the arm's stop anchor and makes d never exactly 0;
- (H7) idempotency pitfalls: `_already_filled` reports FILLED at an unapplied quote, the store's
  `entry_ts` is naive UTC, and REJECTED rows are upserted;
- (H6) A re-enters while C still holds, which collides on the (symbol, strategy_id) key.

An in-cycle shadow ledger evaluates every arm, A included, on **the same dashboard row, at the same
price, in the same cycle**. That makes pairing exact, removes H2/H3/H4/H6/H7, and needs no capital
(the FMP paper fills are a deterministic cost model anyway, so live fills add little realism here).
Disclosed loss: a few seconds of quote drift between decision and fill. Costs are applied with the same
`execution/cost_model.py` model the paper broker uses.

### Design
- **Store** `data/rule_shadow_store.py`, table `rule_shadow_legs`, DB via `db_config`, plus a conftest
  fixture `_isolate_rule_shadow_db_in_tests` (the `_isolate_entry_decision_db_in_tests` pattern).
  - Leg key: `(study_id, arm, symbol, source_entry_ts)`, unique, so a write is idempotent.
  - Columns:
    - `atr_multiple`
    - `source_entry_price`, the entry anchor: A's `avg_entry_price`
    - `entry_atr`, `atr_source`
    - `opened_at`, `status` (`open` | `closed` | `row_lost`)
    - `exit_ts`, `exit_price`, `close_reason` (`signal_<x>` | `stop_atr`)
    - `exit_cycle_id`
    - `gross_ret`, `net_ret` (cost model)
    - `holding_days`
    - `last_price`, `last_seen_at` (for mark-to-market), `rows_missing_sessions`
  - Timestamps are UTC-aware.
- **Registry** `execution/rule_studies.py`:
  - `RuleStudy(study_id, doc_path, start_date, control_arm="A", arms={"A": 2.5, "B": 2.0, "C": 3.5},
    control_setting="PAPER_PIPELINE_ATR_STOP_MULTIPLE", planned_entries=100, min_divergent=25,
    hard_stop_weeks=26, status)`.
  - `MAX_ACTIVE_STUDIES = 2`.
  - A study **pauses new legs** (existing legs still run to exit) when the live control
    (`PAPER_PIPELINE_ATR_STOP_MULTIPLE`) no longer equals arm A's value.
- **Runner** `execution/rule_shadow.py`. It is pure evaluation plus `run_rule_shadow(...)`, never raises,
  and checks `may_persist` before every write.
  - **Opening legs:** each main_pipeline open paper position with `entry_ts ≥ study start` and no legs
    yet opens one leg per arm, A included.
    - Anchor: A's `avg_entry_price` and A's entry-snapshot ATR (`open_position_entry_indicators`).
    - Missing entry ATR falls back to the row's `ATR`, recorded in `atr_source`. If there is no ATR at
      all, the legs are opened with `entry_atr` NULL and are stop-ineligible, never guessed.
    - Late detection (a missed cycle) still anchors exactly, because the anchor is A's entry, not the
      cycle's price.
  - **Exits:** evaluate open legs only while the US regular session is open, the same as A.
    1. **Signal exit:** the first dashboard row per symbol has an upper-cased `Action Signal` in
       `EXIT_SIGNALS`. Exit at the row `Price`.
    2. **Stop:** otherwise `paper_entry_rules.evaluate_atr_stop(entry_price=source_entry_price, price=row
       Price, entry_atr, current_atr=row ATR, multiple=arm)`. Exit at the row `Price`.

    The exit snapshot is taken before any new legs open in that cycle (H5).
  - **No row:** the leg stays open and `rows_missing_sessions` is incremented. After 3 missing sessions
    the status becomes `row_lost` (excluded from pairs, counted in the report).
  - **Validation of the A leg:** the report compares A-shadow exits with A's real `paper_closed_trades`
    (`close_reason` and date) and prints the agreement rate. A low rate means the shadow does not
    replicate A, so S2 is not readable.
- **Universe (H1)** in `pipeline/advisory_inputs.py`: union the symbols of open shadow legs (newest
  first, capped by `RULE_STUDY_MAX_UNIVERSE_SYMBOLS`) into `build_universe_detailed`, as its own named
  source so the funnel diagnostic counts it. On any failure it degrades to an empty set.
- **Step** `RuleShadowStep` (`pipeline/production_steps.py`), right after `BrokerExecutionStep`.
  - It reads `ctx.dashboard_df` and the paper store, read-only.
  - Gates:
    - `RULE_STUDIES_ENABLED`
    - `should_persist(ctx)` (the synthetic/abandoned gate)
    - `ADVISORY_ONLY` does not gate it (it places no orders), but a going-live account
      (`resolve_broker_backend() is None`) does, since then there are no main_pipeline paper entries.
  - Result goes in `ctx.context_extras["rule_shadow"]`.
- **Report** `scripts/rule_study_report.py`, read-only.
  - **Cohort:** the first `planned_entries` source entries by entry date. Open legs are marked to market
    at `last_price` (Fable: completed-pair-only censors C's long holds).
  - **Per entry:** `d_B = net_ret_B − net_ret_A`, and likewise `d_C`. A pair is divergent when the close
    reason or exit cycle differs from A's.
  - **Inference:**
    - mean d with a sign-flip / wild-cluster bootstrap, clustered by entry ISO week;
    - one-sided 97.5% lower bound (Bonferroni across 2 arms);
    - the 5th-percentile trade compared with A's;
    - secondary: holding days and return per capital-day.
  - **Before the read point** it prints progress only: entries, divergent count, weeks elapsed, and
    the A-shadow agreement rate. It prints no d.
  - The read point is the planned entries with ≥ `min_divergent` divergent, or the hard stop at 26 weeks
    (verdict "underpowered" if short). `--json`.
- **Pre-registration (`docs/experiments/s2_atr_stop.md`), per Fable:**
  - Power: σ_d ≈ 3.5% (assumed 25% divergent × σ 7%), giving n ≈ 96 for an MDE of 1% per trade.
  - Plan: 100 entries, ≥ 25 divergent, hard stop at 26 weeks.
  - Decision: adopt an arm only if its one-sided 97.5% lower bound on mean d is > 0 and its
    5th-percentile trade is no worse than A's. Otherwise keep 2.5 and report "underpowered" (not
    "no effect") if short of n.
  - Before the read, run an offline replay of A's past entries on daily bars to estimate the divergence
    rate and σ_d. It is a pre-read only and never the verdict; it can be a follow-up script.
- **Settings:** `RULE_STUDIES_ENABLED=True` and `RULE_STUDY_MAX_UNIVERSE_SYMBOLS=25` (replacing
  `RULE_ARMS_ENABLED` / `RULE_ARM_MAX_ACCOUNT_FRACTION`).

**Build:**
- B3 (Opus) owns the store, the conftest fixture, the registry, the runner, the universe hook, the report
  and their tests.
- The lead owns the step, the orchestrator wiring, the settings regen, the docs and the study doc.
