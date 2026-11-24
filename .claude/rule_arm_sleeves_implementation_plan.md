# Stage 2: paper arm sleeves for S3 (real paper orders)

Parent plan: `.claude/s3_entry_rule_arms_implementation_plan.md` (approved 2026-11-24 as written,
"Stage 2: paper arm sleeves"). Stage 1 merged as #1346. The operator said 2026-11-24: "once it
merges, start building Stage 2". Paper only.

## Goal
Each S3 arm also trades as a real paper sleeve in the FMP paper account. Real fills, cash limits
and costs then sit beside the zero-capital shadow. The report compares each arm's sleeve result
with its shadow result. Stage 3 adopts an arm only when the two agree in sign.

## Amendment to the parent plan (lead, 2026-11-24)
**An arm-A sleeve runs too.** The parent plan said "Arm A is not duplicated, because live
main_pipeline is the control". But main_pipeline sizes from the whole ~$95k account, so its
P&L% is not comparable with a $5,000 sleeve's. Stage 3's same-sign check needs a like-for-like
difference: sleeve_D_X = return(sleeve X) − return(sleeve A), with the same cash base, mechanics
and dates. The A sleeve is one more $5,000 paper sleeve. It buys what live main_pipeline buys,
under its own strategy id, and stays isolated like every sleeve.

## Checkpoint values (read 2026-11-24 from the live paper account)
- Equity is about $94.6k and cash about $86.8k. Open positions cost about $12k: forward-test
  sleeves about $7.3k, manual trades $3.5k, main_pipeline about $1k.
- Existing ceilings: forward-test sleeves 30% of equity, module sleeves 40%. main_pipeline trades
  first in each cycle, so it gets the cash first.
- New settings (default-value policy: ships on, paper behavior):
  - `RULE_ARM_SLEEVES_ENABLED` = True.
  - `RULE_ARM_SLEEVE_CASH` = 5000.0 per arm sleeve (7 sleeves, A–G).
  - `RULE_ARM_MAX_ACCOUNT_FRACTION` = 0.25. A ceiling on all rule-arm sleeves' combined gross
    position value as a fraction of account equity. An entry that would pass it is skipped and
    counted.
- Sizing: each arm's weight (from the S3 planner) × its own sleeve equity / the live quote. A
  sleeve with ~5–10 open names at weights of 0.02–0.10 holds about $1–3k. Seven sleeves come to
  about $10–20k, inside the 0.25 ceiling (~$23k).

## Design
### Runner: `execution/rule_arm_sleeves.py` (new; B1, Opus)
`async def run_rule_arm_sleeves(*, entry_candidates, rows_by_symbol, now=None, dry_run=False,
broker=None, market_open=None, may_persist=None, clock=time.monotonic, deadline_s=None,
studies=None) -> RuleArmSleeveReport`. It never raises; it is modelled on
`execution/module_sleeves.py::run_module_sleeves`.

- **Gates** are the same as the module sleeves:
  - `RULE_ARM_SLEEVES_ENABLED`, `ADVISORY_ONLY`, `resolve_broker_backend() is None` (going live),
    and regular US hours.
  - The kill switch and the risk gate, through `OrderManager`, with `sleeve_risk_skip()` as the
    sleeves use.
  - Stale-quote rejection by the broker.
  - `may_persist` is re-checked before every order.
  - The deadline runs at `_DEADLINE_FRACTION` of the step timeout.
- **Studies and sleeves:** every active entry study (`kind == "entry"`) and every arm, A
  included. The strategy id is `rule_arm_id(study, arm)` (`execution/rule_arm_ids.py`), and
  `OrderIntent.experiment_arm` is `"<study>:<arm>"`.
- **Exits run first, every cycle**, even while the study is paused, so positions are always
  managed. For each held sleeve position, on its symbol's dashboard row:
  - an exit signal in `main_orchestrator.EXIT_SIGNALS` sells all, with close reason
    `signal_<signal>`;
  - otherwise `execution/paper_entry_rules.evaluate_atr_stop` at the arm's ATR multiple (2.5),
    anchored on the sleeve's own `avg_entry_price` and its entry-snapshot ATR, sells all as
    `stop_atr`. This mirrors live `evaluate_atr_stops`.
  - With no row the sleeve holds; the miss is counted and nothing is guessed. After 3 ET sessions
    with no row it reports `row_lost` but still holds; it never sells on a missing row.
- **Entries:** only while `pause_reason(study)` is None and the candidates are from this ET
  session (as in `rule_shadow`).
  - Each arm's state comes from its REAL sleeve: open symbols, filled BUYs today (the daily cap),
    sector counts, and the stop cooldown (`symbols_closed_with_reason_since(stop_atr)` within
    `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`, for that strategy id).
  - Decisions come from the same planner, `execution/entry_rule_arms.plan_entry_arm_legs`, with
    an empty pre-study set: each sleeve is its own portfolio from day one. Disclosed difference
    from the shadow, which seeds pre-study main_pipeline holdings.
  - Cycle-wide blocks apply unchanged.
  - Qty = weight × sleeve equity / live quote, with sleeve equity from
    `forward_test_sleeves.sleeve_equity`. Skip when the quote or weight is unmeasured.
  - The combined gross stays under `RULE_ARM_MAX_ACCOUNT_FRACTION` via
    `forward_test_sleeves.apply_gross_cap`.
  - A filled BUY records the entry snapshot (ATR) for the stop anchor, as main_pipeline does.
  - Idempotent `make_client_order_id` per (strategy id, symbol, side, session/cycle).
- **Report:** per sleeve — orders, skips by reason, the exits, equity, gross; plus `ran`/`reason`
  and `deferred`.

### Lead (this session): wiring, settings, universe, isolation
- Settings: the three fields above in `settings.py`, plus regenerated census and liveness.
- `RuleArmSleeveStep` in `pipeline/production_steps.py`, right after `RuleShadowStep`. It reads
  `context_extras["entry_candidates"]` and the dashboard rows (with the rule-study observe-only
  rows for sleeve-held names). It skips on synthetic or abandoned cycles and on `force_account`,
  is bounded by `PIPELINE_STEP_TIMEOUT_SECONDS`, and never raises. It is assembled in
  `main_orchestrator.py`.
- Universe: symbols held by a rule-arm sleeve must keep a dashboard row. Add them to the
  rule-study observe-only source in `pipeline/advisory_inputs.py`, under the same per-study cap,
  newest first.
- Isolation tests: sleeve trades never reach `transactions_store` or Kelly, never count in
  `feature_freeze_status`, never enter main_pipeline's risk context or its `EntryBudget` counts,
  and never change main_pipeline's open symbols. Mostly covered already by
  `is_paper_sleeve_strategy` (it includes `rulearm/`); pin it end to end.

### Report: sleeve vs shadow (B2, Sonnet)
In `execution/rule_study_read.py` (entry branch) plus `format_report`:
- A `sleeves` block per arm:
  - sleeve return = (realized + unrealized P&L) / `RULE_ARM_SLEEVE_CASH` since the arm sleeve's
    first fill;
  - `sleeve_d` = return(X) − return(A) over the same dates;
  - the shadow's mean D sign for the same arm and the same sessions;
  - `sleeve_agrees` = same sign, or None when either side is unmeasured.
- Exploratory only, never a verdict input in Stage 2. Stage 3 reads `sleeve_agrees` as a veto on
  adoption.
- Shown before the read point as progress (P&L since start), never as a test.

### Docs (B3, Sonnet)
`docs/architecture/execution.md` (a sleeves paragraph and the isolation list),
`docs/architecture/testing.md`, `CLAUDE.md`/`AGENTS.md` (the daemon steps line),
`docs/experiments/s3_entry_rules.md` (a "Paper sleeves" section: the A sleeve, the empty
pre-study set, the agreement field), `docs/FEATURE_TIER_HISTORY.md`, and the walkthrough and task
files.

## Team
- **B1, Opus:** the runner and its tests (`tests/test_rule_arm_sleeves.py`).
- **B2, Sonnet:** the report's sleeve block and its tests.
- **B3, Sonnet:** the docs, after B1's interface is fixed.
- **Lead:** settings, step, universe, isolation tests, integration; one `make local-ci`; the PR.
- **Fable:** advisor if something gets stuck.
- **Reviews:** two waves of 3 reviewers (data pipeline, bugs/wiring, maths), then fix the
  verified findings.

## Verification
- **Targeted tests:**
  - gates;
  - an A-sleeve golden test: the arm-A sleeve buys exactly live's taken set on a recorded cycle;
  - each arm's one difference;
  - exits (signal, ATR stop, missing row holds);
  - gross cap;
  - idempotent client order ids;
  - `may_persist` re-check, deadline;
  - isolation (freeze, Kelly, transactions, main risk context);
  - the report's sleeve block.
- `make local-ci` green before the PR.
- **Live check** after deploy, during the next regular session: `paper_orders` and
  `paper_positions` by `strategy_id LIKE 'rulearm/s3_entry_rules/%'`; account gross under the
  ceiling; `feature_freeze_status` count unchanged.

## Defaults changed (for the PR)
The rule-arm sleeves place real PAPER orders from the first regular session after deploy:
`RULE_ARM_SLEEVES_ENABLED`=True, $5,000 per arm × 7, combined ceiling 25% of paper equity. No
real money and no Robinhood path; queue mode and live switches are untouched.
