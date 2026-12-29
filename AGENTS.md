# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

It describes what the system is today and the rules you must follow. It is not a changelog: dated
feature narratives, audit write-ups and PR-by-PR bug histories live in `docs/FEATURE_TIER_HISTORY.md`,
`docs/known_issues/*.md`, `docs/architecture/*.md` and the `.claude/*_walkthrough.md` files. When you
finish a change, update the doc that owns its detail and touch this file only if a rule, command or
top-level fact changed.

## Branch Workflow

Antigravity IDE works on this repo alongside Claude Code (since 2026-07-20). There is **no fixed
multi-agent domain split or per-agent branch-prefix convention** — the operator assigns work to each
agent per task. Do not defer to, flag PRs for, or avoid editing any file on the assumption another
agent owns it. Branch naming is lowercase-kebab (e.g. `fix-hmm-lookahead`) for every agent.

### Start-of-session checklist
1. `git fetch origin && git rebase origin/main` — sync from main before starting.
2. **Low-risk changes** — docs, `.claude/` config (settings, hooks, skills, agents), comments,
   test-only additions, and other non-behavioral edits — may be committed directly to `main`
   after a self-review pass (re-read the full diff, confirm it does what it's supposed to and
   touches nothing else). No branch or PR required for these.
3. **Everything else** — anything touching engines, signals, execution, sizing, validation,
   orchestrators, or other runtime/trading logic — always goes through
   `git checkout -b <short-description>` (lowercase-kebab) and a PR. Never commit these directly
   to `main`.
4. Open a PR when a feature-branch change is complete; do not squash or amend published commits —
   never rewrite `main`'s history or another PR's already-reviewed commits without being asked.
   This does **not** forbid maintaining your own open PR: rebasing its branch onto `origin/main`
   (and force-pushing that same branch) to resolve staleness/conflicts is expected. Prefer an
   additive fix commit when the base hasn't moved; rebase when GitHub reports the PR as
   behind/conflicting and a clean rebase is possible.
5. **Rebase and merge when ready** — once a PR's targeted verification has actually passed this
   session (run and shown green, not assumed) and you've self-reviewed the full diff, merge it
   yourself (`gh pr merge`, matching the repo's established merge style) without waiting for a
   separate go-ahead — unless the operator said otherwise for that PR, or the change is ambiguous/
   high-stakes enough that explicit-permission categories apply (e.g. live execution/broker
   behavior the operator hasn't signed off on). When a rebase surfaces a real conflict, resolve it
   faithfully to both sides' intent, re-run verification, and say what the conflict was and how
   you resolved it — don't silently pick a side.
6. **PR artifacts & unique naming** — when submitting a PR, copy and commit the implementation
   plan, task tracker and walkthrough to `.claude/` on your branch, with unique, task-scoped names
   (e.g. `.claude/fmp_pipeline_optimization_implementation_plan.md`, `..._task.md`,
   `..._walkthrough.md`). Test files for a feature likewise carry clear, project-scoped names.
   **This applies to every AI agent (Claude Code, Antigravity, any other) at all times, not only at
   PR time:** bare, unscoped filenames — `plan.md`, `implementation_plan.md`, `walkthrough.md`,
   `task.md`, `tracker.md`, or any other generic name — must never be created anywhere in the repo
   (`.claude/`, `.agents/`, docs, scratch dirs), even transient ones you intend to delete: a
   concurrent agent can read, edit or collide with it first. Always prefix with the
   task/feature/branch slug. Older artifacts get moved into `.claude/archive/` (see its
   README); `tests/test_claude_artifact_naming.py` rejects generic top-level names in `.claude/`.
7. **After merging any PR**, sync the local main checkout immediately so the next session starts
   from the merged state:
   `git -C <main-checkout-path> fetch origin && git -C <main-checkout-path> merge --ff-only origin/main`.

Never use `git stash` in this repo: `refs/stash` is shared across all worktrees, and a concurrent
session's push/pop can silently swap uncommitted changes between worktrees. Use a temporary WIP
commit instead.

## Agent Workflow: Verification & Planning

Applies to whichever agent does the work — Claude Code or Antigravity — with no per-agent carve-out.

- **Verification is mandatory, not advisory.** A task is not done until the relevant check has been
  run and shown to pass — not "should pass." Python changes: the corresponding
  `tests/test_<module>.py` (or the fuller `make ci` gate) must show zero failures. GitHub Actions is
  no longer used (2026-10-29) and `.github/workflows/` was deleted (2026-10-30; the last copy of
  each file is in the parent of the commit that deleted it: `git show "$(git log --diff-filter=D -1
  --format=%H -- .github/workflows/ci.yml)^:.github/workflows/ci.yml"`): there is no remote CI.
  **The pre-merge gate is tiered (operator, 2026-11-25)**, and its result goes in the PR:
  - *Docs, `.claude/` config, comments and test-only changes:* the changed or mapped
    `tests/test_<module>.py` files (plus `tests/test_agent_docs_sync.py` for a CLAUDE.md/AGENTS.md
    edit) must pass.
  - *Runtime code (anything else):* those targeted tests plus `make local-ci ARGS="--profile quick"`
    (lint, webapp typecheck/test/build, bandit, ML-leakage steps, and the tree-wide guard tests:
    mark a new one `@pytest.mark.repo_guard` and add its file to `REPO_GUARD_TESTS`).
  - *The full suite* (`--profile nightly`: offline + slow + network, coverage, pip-audit) runs once
    a night on main via `scripts/com.investyo.nightly-local-ci.plist` (`docs/RUNBOOK.md` §5.1b).
    A red nightly run is fixed first, before more runtime PRs merge. A `pip-audit` finding with no released
    fix passes only through a dated entry in `scripts/pip_audit_gate.py`; adding or renewing one needs the
    operator's approval (`docs/RUNBOOK.md` §5.1b). Run the full `make local-ci`
    before merging only when a PR touches shared test infrastructure (`conftest.py`,
    `tests/_*.py`) or dependencies (`requirements*.txt`, `webapp/package*.json`). **Real-money /
    live-execution changes** (Robinhood queue sizing or gating, `DANGEROUS_KEYS`) take the quick tier
    while no real money is traded (operator, 2026-11-25: the focus is paper-trading tests and
    research). Bring back the full pre-merge run for them before the operator turns live trading on
    (`ROBINHOOD_EXECUTION_MODE=live`, or `PAPER_TRADING`/`ADVISORY_ONLY` set to false).
  `webapp/src/`
  changes: `npm run --prefix webapp typecheck` clean AND, for anything UI-visible, an actual
  `npm run dev` + browser check (console errors + visual confirmation) — a clean typecheck proves
  the code compiles, not that a screen renders or behaves as intended.
- **Standing policy: no GitHub Actions, ever (operator, 2026-11-02).** CI is this repo's own local
  system (`make local-ci`), not GitHub. Never add, restore or stub a workflow — not even one that
  only reports a check name to satisfy a branch rule — and never wait on, re-run or cite remote CI
  as evidence. Paste the tiered gate's results (the `local_ci.py` table when it ran) into the PR
  as its verification. A GitHub branch rule
  that still requires CodeQL or the old workflow checks cannot be met by any push; only the operator
  can remove it (repo Settings → Rules), so say so once and don't retry the merge until they have.
- **Claude Code enforces the Python half automatically.** `.claude/hooks/verify_targeted_tests.sh`
  (`PostToolUse`, non-blocking) runs the mapped tests after every edit to a tracked `.py` file (or a
  `.claude/hooks/*.sh`, which maps to `tests/test_hook_verify_cache.py`).
  `.claude/hooks/verify_before_stop.sh` (`Stop`) is the enforcement gate: it
  blocks ending a turn while a targeted test tied to uncommitted changes is failing, capped at 2
  consecutive blocks per session so a stuck check can't deadlock. Both hooks share
  `.claude/hooks/_verify_lib.sh`. Mapping: tier A is `tests/test_<module>.py` of each changed module
  (a failure or a timeout blocks); tier B is the changed `tests/test_*.py` files themselves (at most
  `STOCKPY_STOP_SELF_TEST_MAX`, default 6 per Stop, the rest reported as "not run"), the module's
  `test_<module>_*.py` family and the few tests importing it (a failure blocks, a timeout is only a
  note). Tests run in chunks (`STOCKPY_STOP_CHUNK`, default 3) and files already proven passing for a
  byte-identical working tree are skipped (passes only, cached under `$TMPDIR`, so a retry never
  repeats finished work). An interpreter without the project deps, or one missing only a package
  `requirements.txt` declares, is "hook skipped", never a failing test (`STOCKPY_HOOK_PYTHON`
  overrides the interpreter; probing is bounded by `STOCKPY_VERIFY_PROBE_TIMEOUT` /
  `STOCKPY_VERIFY_PROBE_BUDGET`, the Stop budget by `STOCKPY_STOP_TEST_BUDGET`). pytest exit 5 ("no
  tests collected") counts as a pass. `/verify` and `/verify-webapp`
  (`.claude/commands/`) run the fuller gate and the browser check on demand.
  `.claude/hooks/block_env_write.sh` (`PreToolUse` on `Edit|Write`) hard-denies any write to a file
  named exactly `.env`. `.claude/hooks/webapp_typecheck.sh` (`PostToolUse` on `Edit|Write`) runs
  `npm run --prefix webapp -s typecheck` after any edit under `webapp/src/**` — the mock/live API
  parity gate. `.claude/hooks/cloud_bootstrap.sh` (`SessionStart` on `startup|resume`) builds `.venv`, a
  `.env` from `.env.example` and `webapp/node_modules` (`npm ci`; the quick gate's webapp steps need
  it) in Claude Code cloud sessions only (`CLAUDE_CODE_REMOTE=true`; it exits at once on the Mac),
  reinstalling each only when its dependency files change (`tests/test_cloud_bootstrap_hook.py`).
- **Antigravity has no equivalent automatic blocking gate.** Its `Stop` hook has no "force
  continuation" semantics and its `PreToolUse`/`PostToolUse` shell hooks do not intercept the IDE's
  file-editing tools, so "don't mark a task done until tests pass" is **policy-only** there — a
  real, open gap, not a claimed equivalence. `.agents/hooks/stop_test.sh` (`Stop`) is the
  advisory-only port of the Python check (re-runs the mapped tests for uncommitted `.py` changes and
  reports failures to stderr, but cannot block). `.agents/hooks/block_env_write.sh` and
  `.agents/hooks/webapp_typecheck.sh` port the other two hooks to Antigravity's I/O contract
  (`.agents/hooks.json`, matching
  `default_api:write_to_file|default_api:replace_file_content|default_api:multi_replace_file_content`).
- **Plan before building in the "Everything else" tier** (engines, signals, execution, sizing,
  validation, orchestrators): produce an Implementation Plan and get it reviewed before writing code.
  Claude Code: `EnterPlanMode`. Antigravity: its native implementation-plan artifact (saved under a
  task-scoped name, per rule 6 above).
- **Every Implementation Plan includes an explicit documentation-update step** — name which of
  `CLAUDE.md`/`AGENTS.md`, `docs/architecture/*.md`, `docs/signals/<name>.md` or other `docs/` files
  the change touches and scope those edits into the plan. Documentation is part of the deliverable.
- Steer a plan or diff you're unhappy with via inline comments on the artifact itself, not a fresh
  open-ended re-prompt.
- **Decompose isolated, mechanical subtasks to a subagent** (writing/extending a test file, a
  migration, a schema stub). `test-writer` (`.claude/agents/test-writer.md` /
  `.agents/agents/test-writer.md`) is the ready-made subagent for "write tests for `<module>`."
- **Model tier per subagent (operator, 2026-12-01): Sonnet by default, Opus only for the most
  complex work.** Set the model on every subagent explicitly and say in chat which tier you chose
  and why.
  - *Sonnet* (`model: sonnet`): anything it can handle. That covers mechanical or well-specified
    work: tests for a named module, docs, a migration or schema stub, applying a reviewed diff,
    rebases, log and file searches, lint and CI fixes, wiring a fully specified plan, running and
    reporting a check, and first-pass code review.
  - *Opus* (`model: opus`): only the most complex work. That means a multi-file change to trading,
    sizing, validation or data-integrity logic that needs judgment beyond its plan; subtle
    concurrency, lookahead or quota/accounting reasoning; or a root-cause hunt with no clear lead.
    The real-money `rh-*` agents keep their pinned `model: opus`.
  - *Fable* is the advisor for the hardest design questions: give it the code and the question,
    not your conclusion.
  - If a Sonnet agent stalls or returns shallow work, re-run that piece on Opus and say so. Don't
    start on Opus "to be safe".
  - Antigravity's agent files keep their explicit `model: pro`; this rule covers Claude Code
    subagents.
- **`CLAUDE.md` and `AGENTS.md` are exact mirrors** (`AGENTS.md`'s first line is `# CLAUDE.md`).
  `.claude/hooks/sync_agent_docs.sh` / `.agents/hooks/sync_agent_docs.sh` copy whichever was just
  edited onto the other; `tests/test_agent_docs_sync.py` fails `make ci` if they differ.

## Project

InvestYo Quant Platform ("Stock Dashboard Py") — an automated quantitative analysis pipeline: fetches
market/macro data, computes technical & fundamental indicators, scores symbols through pluggable signal
modules, runs multi-horizon forecasts, sizes positions, backtests and validates strategies, persists
results to SQLite, and publishes them to the Pilots PWA and an HTML report. Agentic Robinhood trading
reads a gated execution queue the pipeline writes.

### Runtime today (2026-09)

- **The orchestrator daemon is the one runtime.** `python -m desktop.orchestrator_daemon`
  (`desktop/orchestrator_daemon.py` + `desktop/daemon_runtime.py::OrchestratorDaemon`) keeps the
  pipeline engines warm, runs `main_orchestrator.py`'s async pipeline on its own timer
  (`ORCHESTRATOR_INTERVAL_SECONDS`, default `0` = on-demand) or on request, and hosts the Control API
  (`api/control_api.py`, port `ORCHESTRATOR_API_PORT`) plus, when `PILOTS_API_ENABLED`, the Pilots
  API. Trigger a cycle with `POST /run` or `shared.daemon_client.trigger_run()` (poll
  `get_run_status`; a 409 means one is already running — attach to it).
- **`main.py` is archived** (shrink step 5.5, plan `.claude/shrink_step5_retire_main_py_implementation_plan.md`):
  `legacy/main.py`, with `pipeline/steps.py`, `reporting/html_publisher.py` (`daily_report.html`),
  `engine/trade_signals.py`, the `--agent` loop (`engine/advisory_agent.py`) and the
  `com.investyo.daily-advisory` plist. The market-hours helpers it shared with the daemon live in
  `shared/market_hours.py`; `tests/test_main_py_archive_import_smoke.py` proves no entry point needs
  an archived module. Rolling the 2026-10-12 cutover back now means reverting the 5.5 PR
  (`docs/RUNBOOK.md` §3.15). Step 5.6 removed the `ORCHESTRATOR_DAEMON_ENABLED` flag: non-dry
  runs from `shared/orchestrator_runner.py::launch_orchestrator` always try the daemon first.
- **Daemon pipeline steps** (`pipeline/production_steps.py`, assembled in `main_orchestrator.py`):
  `AsyncDataFetchStep` → `PaperCorporateActionsStep` (FMP splits and cash dividends applied to
  open paper positions once per ET session, exactly once per symbol/ex-date, before anything marks or
  trades the paper account: `execution/paper_corporate_actions.py`) → `RunPipelineStep` (inner `MacroStep` → `TrendVolatilityStep` →
  `ProcessingStep` → `ForecastingStep` → `StrategyEvalStep`) → `AdvisoryOverlayStep` (runs
  `engine/advisory.py::evaluate()` per symbol and keeps the `Recommendation`s) → `AgenticQueueStep`
  → `BrokerExecutionStep` (paper orders on the FMP paper ledger only, never when going
  live; trades in regular US hours and the pre/post paper sessions (04:00–09:30 / 16:00–20:00 ET,
  13:00–17:00 on half days; always on for paper since 2026-11-25: there LIMIT orders at the real
  bid/ask of the cycle's one shared `execution/extended_quotes.py::ExtendedQuoteBook`, which every
  paper sleeve and the shadow ledger also price off; Robinhood stays regular hours), skips
  reconciliation, acts only on `main_pipeline` positions, sizes
  zero-Kelly buys with `PAPER_PIPELINE_PROBE_WEIGHT` at cold start and afterwards as a paper floor
  (`PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY`, never the Robinhood queue) (holiday-aware hours; a stale
  FMP quote fills at the cycle book's fresh bid (SELL) / ask (BUY), tagged `bid_ask_fallback`,
  else is rejected), skips the regime vetoes on paper while `PAPER_PIPELINE_SKIP_REGIME_GATES`
  (default on: kill-switch-held BUYs trade, the risk gate skips `hmm_regime`/`macro_kill_switch`
  except on missing macro data, the probe is still scaled by the regime multiplier; the advisory path and the
  Robinhood queue keep both vetoes), and closes on `RISK REDUCE`) → `RuleShadowStep` (the
  pre-registered rule studies' shadow ledger, `execution/rule_shadow.py` / `rule_studies.py`: one
  virtual leg per study arm for each new main_pipeline entry, exits evaluated on the same row, and
  for entry-rule studies (S3, `execution/entry_rule_arms.py`) legs each arm opens from the cycle's
  BUY candidates under its own caps/regime rules; no orders, no capital, never counts toward the
  paper track record or Kelly; `docs/experiments/`) →
  `StrategyForwardTestStep` (paper-trades every
  variant of the SPY timing strategies as its own sleeve, `strategy_id` `"<pilot>/<variant>"`, under
  main_pipeline's gates, on the paper-sleeves ledger from the switch (below): `execution/forward_test_sleeves.py`; sleeve trades
  never count toward the paper track record, never reach `transactions_store` and never enter main_pipeline's
  risk context) → `ModuleSleeveStep` (each registered signal module, plus a seeded random
  control, holds its top-`MODULE_SLEEVE_TOP_K` names by raw module score as sleeve `"module/<name>"`,
  picked once per ET session from the cycle's scores, same gates and isolation as the forward-test
  sleeves, i.e. the sleeve risk skip that drops the regime vetoes but keeps `macro_kill_switch` on
  while macro data is unavailable, so a BUY is refused then
  (`sleeve_risk_skip_keeping_missing_macro`; the forward-test, module and lab sleeves all use it):
  `execution/module_sleeves.py`) → `RuleArmSleeveStep` (paper sleeves for the S3 arms
  that change an entry rule, `rulearm/<study>/<arm>`, after the other sleeves have claimed their
  cash, same gates and isolation: `execution/rule_arm_sleeves.py`) → `LabSleeveStep` (the paper
  lab's eligible arms, `lab/<group>/<arm>`, from `PAPER_LAB_START_DATE` 2026-12-01, toward the target
  books the nightly `lab_scheduler` stage froze (eligibility on the gate only), at the first
  regular-hours cycle of each fill day, held while a lab safety stop pauses a sleeve:
  `execution/lab_sleeves.py`, `lab_eligibility.py`, `lab_safety_stops.py`) → `OptionsShadowStep`
  (study O1: one SPY option-chain snapshot per session and two no-cash option strategies against
  delta-matched SPY in their own `options_snapshots.db`; no orders, never the track record or Kelly:
  `execution/options_shadow.py`, `docs/experiments/o1_options_shadow.md`) → `AgentPaperStep`
  (study A1, from 2027-01-04: `agent/picks`, an AI agent's paper picks, against `agent/twin`, the same
  candidates by score; own ledger `LOCAL_DATA_ROOT/paper_agent.db`, opened only through
  `execution/paper_agent_ledger.py`; same isolation as the lab; never show or read an arm's value
  before the study's read: `execution/agent_paper.py`, `docs/experiments/a1_agent_picks.md`,
  `docs/RUNBOOK.md` §3.40) → `DiscoveryWatchlistStep`
  (adds each new scan's candidates to `watchlist.txt` and trims only the names it added, effective
  next cycle: `pilots/discovery_watchlist_sync.py`) → `AdviceLogStep` (saves every BUY/SELL/HOLD
  once per session to `advice_calls` for the advice scorecard; measurement only,
  `docs/RUNBOOK.md` §3.42) → `StateSnapshotStep`.
  Two more **separate paper ledgers** sit beside the main account. The paper lab's sleeves trade the lab
  ledger: its own database file (`LOCAL_DATA_ROOT/paper_lab.db`) and cash ($100,000, $5,000 per
  arm), opened only through `execution/paper_lab_ledger.py`; the main store refuses `lab/` ids and
  the lab store accepts nothing else. From `PAPER_SLEEVES_LEDGER_SWITCH_DATE` (2026-12-07, ET
  session) the forward-test, module and rule-arm sleeves open new positions on the paper-sleeves
  ledger (`LOCAL_DATA_ROOT/paper_sleeves.db`, $1,000,000, `execution/paper_sleeves_ledger.py`; each
  runner routes through `execution/sleeve_ledgers.py`, one pacer and one price prewarm per cycle).
  At the switch the forward tests close their SPY on main and reopen the target there once main reads
  flat; module and rule-arm positions already on main wind down there (exits only), and the main
  store refuses a sleeve entry. The first cycle on or after the date records a sticky switch marker
  (the honest instant: `scripts/paper_sleeves_ledger.py --status`). An unavailable sleeves ledger
  after the switch means no sleeve entries anywhere, exits still run. Sleeve readers (M1, S3, paper
  outcomes, experiments, forward-test rows, the universe) pool both ledgers; the track record,
  Kelly, readiness and the transactions bridge stay main-only. Neither ledger's trades reach the
  paper track record, Kelly or main_pipeline's risk context.
- **`settings.DAEMON_AGENTIC_QUEUE_MODE`** (`off` | `shadow` | `primary`, default `off`, a
  `DANGEROUS_KEYS` member) controls `AgenticQueueStep`. `shadow` writes the advisory source and
  `execution_queue.json` under `OUTPUT_DIR/shadow/` with no side effects; `primary` makes the daemon
  the real queue writer (summary push, watch engine, real queue files, with a run-ownership guard so
  a timed-out cycle cannot write late); `off` means nothing writes the queue. **The live
  deployment has run `primary` since 2026-10-12** (flag in the runtime flags store, with
  `ROBINHOOD_SCHEDULED_LOGIN_ENABLED=true`; the operator cut over without waiting for the extended
  10-12..10-16 review, accepting the forecast-reuse advisory diffs; review criterion and rollback:
  `docs/RUNBOOK.md` §3.15). `scripts/compare_shadow_queue.py` is only meaningful while the mode is
  `shadow`. Walkthroughs: `.claude/shrink_step5_*_walkthrough.md`.
- **Symbol universe** — one builder, `pipeline/advisory_inputs.py::build_universe_detailed()`, used
  by the daemon: held positions (main account, plus the Agentic account's holdings the `rh-*`
  agents save to `OUTPUT_DIR/agentic/agentic_holdings.json` — `execution/agentic_holdings.py`,
  ignored when older than 96 h) ∪ `WATCHLIST` env var ∪ `watchlist.txt` ∪
  discovered scan candidates, minus rating auto-drops; `settings.DEFAULT_TICKERS` only when that
  union is empty (via `data/portfolio_sync.py::compute_tracked_universe()`); recently-closed
  positions (`CLOSED_POSITION_RETENTION_DAYS`) unioned last. Anything needing "the full tracked
  universe" must go through these functions, never an ad-hoc union. Symbols merely browsed in the
  Symbol Screener or Quick Trade never enter it — see `docs/architecture/execution-boundary.md`.
  **Scan candidates are added to `watchlist.txt` automatically** (operator, 2026-12-01;
  `DISCOVERY_AUTO_WATCH_ENABLED`, default on): every action, once per scan file. Only names that step
  added can leave again: after SELL on `DISCOVERY_AUTO_WATCH_SELL_DAYS` (5) trading days in a row,
  or, at `DISCOVERY_AUTO_WATCH_MAX_ACTIVE` (250) active names, replaced by a candidate rated the
  same or better (SELL first, oldest first). Held and paper-held names and the operator's own lines are never removed
  (`docs/RUNBOOK.md` §3.36).

### Key documentation files
| File | Purpose |
|------|---------|
| `docs/README.md` | Master index of the full `docs/` library — start here if you don't know a doc's path |
| `docs/architecture.md` | Mermaid data-flow diagram (Engines → DTOs → Signals → Strategy → Advisory → Broker) |
| `docs/architecture/*.md` | Per-subsystem architecture reference — see the index under `## Architecture` |
| `docs/signals/README.md` + `docs/signals/<name>.md` | The registered `SignalModule`s: references, logic, failure modes, Backtest Validation |
| `docs/known_issues/README.md` | Index of dated production-issue write-ups (root cause, fix, status) |
| `docs/incident_log.md` | Template + log for production incidents (referenced by RUNBOOK §6) |
| `docs/HOW_TO_GUIDE.md` | End-user guide for platform features |
| `docs/regime_model_tuning_guide.md` | Gaussian HMM regime model tuning and CLI audit tooling |
| `docs/RUNBOOK.md` | Operational runbook — pre-market checklist, incident playbooks, shutdown ladder, daemon cutover |
| `docs/GO_LIVE_CHECKLIST.md` | Pre-live checklist (automatable items covered by `scripts/preflight_check.py`) |
| `docs/FEATURE_TIER_HISTORY.md` | Dated history of shipped features and the entries relocated out of this file |
| `docs/VALIDATION_STRATEGY_FIX_LOG.md` | Dated rollup of `STRATEGY_REGISTRY` deployability-gate fixes and honest FAILs |
| `docs/FMP_INTEGRATION.md` | FMP data layer: settings, verification status, eyeball gates before flipping flags |
| `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md` | Capability map, guardrail status and structural gaps for agentic trading |
| `docs/JULES_INTEGRATION.md` | Jules coding-agent dispatch: gates, approval tokens, disclosed limits |
| `docs/BUG_HUNTING_PROCESS.md` | Bug-hunting SOP, severity model, domain checklists |
| `docs/test_coverage_analysis.md` | Test-suite inventory and coverage-gap roadmap |

## Development focus: improve what exists (since 2026-11-24)

The step-7 feature freeze (2026-09-29 → 2026-11-24) is **over**: the operator ended it on
2026-11-24 once the pipeline had closed 31 of its own paper trades (minimum 30). The standing
priority now is **improving what the platform already has**, not adding new things.

- **Do freely:** bug fixes; security and dependency fixes; tests; docs; measurement and
  observability; removing or archiving code; and **enhancements to existing features** — making
  something the platform already has work better: more accurate, more robust, better inputs, wider
  coverage, faster, clearer to use (e.g. improving an existing signal module's inputs or logic,
  adding a panel or control to an existing webapp screen, adding a variant to an existing strategy,
  improving an existing forecaster, sizing or entry/exit rule, extending the paper rule-testing
  loop). A new setting that tunes such an enhancement is fine without asking. Per the default-value
  policy it ships on (paper behavior included; real-money/live-execution switches stay off), and
  anything touching the "Everything else" tier still needs a plan and a PR.
- **Ask the operator first:** wholly new capabilities that don't extend something already there —
  a new signal module, strategy, Pilot, webapp screen, data source or ML model. They are not the
  focus; say so and ask before building. If it's unclear whether something is an enhancement or a
  new capability, ask.
- **The paper track record still counts.** `python scripts/feature_freeze_status.py` (`--json`)
  still reports closed `main_pipeline` paper trades (target 50; manual, hedge, untagged,
  option-contract and operator-excluded trades in `EXCLUDED_TRADES` never count). Sleeves, shadow legs and rule arms
  must keep staying out of that count and out of Kelly, on the main account and on the separate lab and
  paper-sleeves ledgers alike.

## Frontend strategy: web app only

**The Pilots PWA (`webapp/`) is the platform's only frontend.** All operator-facing features, UI
improvements and bug fixes go into `webapp/`. The Streamlit "InvestYo Command Center" and its
pywebview shell were deleted in 2026-09 (git history has them); if it had a feature `webapp/` lacks,
build it in `webapp/`.

**`legacy/` holds archived code** — working code moved out so it can be restored. Nothing active
imports from it, pytest does not collect it, and you add to it only when archiving (record each move
in `legacy/README.md`).

**`shared/` is a normal, maintained package** of backend logic (`env_io.py`, `orchestrator_runner.py`,
`daemon_client.py`, `strategy_registry.py`, `market_hours.py`, …) used by `api/*`, `pilots/*` and `scripts/*`.

## Commands

```bash
# ── Web app ───────────────────────────────────────────────────────────────────
./launch_webapp.command              # starts the Pilots PWA + backend APIs (mock or live)
cd webapp && npm install
npm run dev                          # http://localhost:5173 — offline mock data by default
VITE_USE_MOCK=false npm run dev      # against the live backend
npm run --prefix webapp typecheck    # mock/live API parity gate
uvicorn api.pilots_api:app --port 8602    # backend the PWA talks to (+ api.data_api:8603 / api.metrics_api:8604)

# ── Runtime ───────────────────────────────────────────────────────────────────
./setup.sh                           # creates .venv (Python 3.12, via uv) and installs requirements.txt
python -m desktop.orchestrator_daemon    # the daemon (Control API + Pilots API + pipeline timer)
python3 main_orchestrator.py         # one async pipeline run without the daemon
python -m execution.kill_switch --status # check / activate / deactivate the global kill switch
python -c "from shared import daemon_client as d; print(d.trigger_run())"   # one daemon cycle (POST /run)

# ── Tests & gates ─────────────────────────────────────────────────────────────
pytest tests/test_<module>.py        # targeted tests; add ::test_name for one test
make ci                              # offline suite: pytest -m "not network and not slow" -n auto --dist loadgroup (root conftest.py caps OMP/OpenBLAS/MKL threads and joblib's LOKY_MAX_CPU_COUNT to 1: uncapped, xdist workers oversubscribe the cores and the suite stalls)
make local-ci [ARGS="--profile quick"]   # everything the retired GitHub Actions ran: lint, offline+slow suites, coverage floor, webapp, bandit, pip-audit, ML leakage (scripts/local_ci.py; --list shows the steps). Its multi-worker pytest steps (the suites and ml-lookahead) hold a machine-wide lock, so a second run waits instead of competing for memory: start it, don't hand-queue it (--no-wait to fail instead; --workers N to pin xdist). Memory guard: auto workers keep 3 GiB free, a step is killed if free memory stays under 1 GiB (--abort-below-gib), --max-workers caps auto and --precheck-gib defers a run (exit 75) while the Mac is busy. Never run full suites, webapp builds or headless agent waves on the 16 GB Mac: use cloud sessions (docs/known_issues/mac_mini_ram_exhaustion_2026_11.md)
make verify                          # env check + pytest + one standalone dry-run cycle (queue mode forced off: no queue/orders/pushes; fails on synthetic data) + summary (./verify.command = same)
python scripts/preflight_check.py [--json]   # pre-live readiness gate (exit 0 = all pass)

# ── Validation & data ─────────────────────────────────────────────────────────
python3 -m validation.harness --strategy <name> --start YYYY-MM-DD --end YYYY-MM-DD
python -m scripts.refresh_validations --strategies <name> --workers 4
python3 database_setup.py            # (re)build the SQLite schema from config.COLUMN_SCHEMA
python scripts/verify_fmp_bars.py    # hard gate before changing FMP_BARS_ADJUSTMENT (network)
python scripts/verify_fmp_profile.py # FMP /profile check (exit 0 pass, 1 fail, 2 unconfigured)
```

`main_orchestrator.py` and every `scripts/*.py` entry point (via `scripts/_bootstrap.py`)
re-exec themselves under `.venv`'s interpreter when started from another Python, and load `.env` from
`settings.ENV_PATH`. `scripts/_bootstrap.py` also honors `NO_VENV_REEXEC=1` to skip its re-exec.

## Architecture

Flat, modular "Engine" architecture with dependency injection: engines are top-level modules or small
packages imported directly by the orchestrators. The per-module reference lives in `docs/architecture/`;
load the file(s) for what you're touching.

| File | Covers |
|------|--------|
| [`docs/architecture/data-layer.md`](docs/architecture/data-layer.md) | `config.py`, `dto_models.py`, `data_engine.py`, `data/market_data.py`, FMP layer, Robinhood client/portfolio/orders/login, `data/portfolio_sync.py`, `data/historical_store.py`, `data/paper_account_store.py`, `settings.LOCAL_DATA_ROOT` layout |
| [`docs/architecture/signal-engines.md`](docs/architecture/signal-engines.md) | `processing_engine.py`, `macro_engine.py`, `regime/hmm_regime.py`, `forecasting_engine.py`, `strategy_engine.py`, `sizing/` |
| [`docs/architecture/simulation-eval-reporting.md`](docs/architecture/simulation-eval-reporting.md) | `simulation_engine.py`, `universe_engine.py`, `research_engine.py`, `evaluation_engine.py`, `transactions_store.py`, `database_setup.py`, `diagnostics_and_visuals.py`, `reporting/` |
| [`docs/architecture/execution.md`](docs/architecture/execution.md) | `execution/cost_model.py`, `broker_base.py`, `fmp_paper_broker.py`, `broker_selection.py`, `kill_switch.py`, `risk_gate.py`, `order_manager.py`, `queue_builder.py`, `compose.py` |
| [`docs/architecture/execution-boundary.md`](docs/architecture/execution-boundary.md) | The explore/execute universe boundary |
| [`docs/architecture/observability-and-apis.md`](docs/architecture/observability-and-apis.md) | `observability/*`, `api/state_api.py`, `api/control_api.py`, `api/pilots_api.py`, `investyo_mcp_server.py`, `mcp_remote_adapter.py`, `pilots/retrospective_*` |
| [`docs/architecture/webapp-and-gui.md`](docs/architecture/webapp-and-gui.md) | `webapp/`, `api/data_api.py`, `api/metrics_api.py`, `shared/daemon_client.py`, `desktop/` (daemon runtime), `scripts/*` |
| [`docs/architecture/validation-and-signals.md`](docs/architecture/validation-and-signals.md) | `validation/` (purged CV, metrics, harness, stress scenarios), `signals/` (registry, aggregator, modules) |
| [`docs/architecture/ml-and-reports.md`](docs/architecture/ml-and-reports.md) | `ml/` pipeline, `reports/*.html.j2`, `ai_verification_prompts.py` |
| [`docs/architecture/testing.md`](docs/architecture/testing.md) | Index of `tests/` and what each file covers |
| [`docs/architecture/orchestration-entrypoints.md`](docs/architecture/orchestration-entrypoints.md) | `engine/advisory.py`, `.env` loading, `alerting.py`, `Makefile`, `main_orchestrator.py`, `shared/market_hours.py` |

**Gravity** — three different things share the name: `Gravity AI Review Suite.py` (the
`GravityAIAuditor` structural audit launcher, no LLM calls, not importable because of the space in its
filename), `ai_verification_prompts.py::GravityAIAuditor` (a different class: keyword grader for text
pasted back from an external LLM session), and `engine/gravity_ai_runner.py` (Claude + Gemini
structured-output auditor, gated by `GRAVITY_AI_RUNNER_ENABLED`, default off).

## Conventions enforced in this codebase

Each rule is short; the pointer names where the detail or the enforcing test lives.

### Honesty and resilience
- **CONSTRAINT #4 — never fabricate.** A missing or unmeasurable value is `NaN`/`None`/an explicit
  "unavailable" reason, never `0.0`, a placeholder price, or a plausible default. This applies to
  metrics, prices, IV, market caps, sample sizes and "healthy" status fields alike. A fabricated
  number that looks real is worse than a gap. See the `stockpy-quant-integrity` skill.
- **CONSTRAINT #6 — fail closed, never crash the cycle.** Read helpers and pipeline stages degrade
  to an honest empty/unavailable result instead of raising; safety gates (risk gate, kill switch,
  macro gate, deployability) fail *closed* on missing data. Per-ticker loops (`data_engine.py`,
  orchestrators, per-symbol fetches) wrap each ticker in try/except and dead-letter it so one bad
  symbol never aborts a run.
- **Synthetic-data gate.** A cycle on `MockDataEngine` data computes but writes nothing durable or
  outward. `AsyncDataFetchStep` decides it once, from the engine's identity
  (`data_engine.is_synthetic_provider`) or the empty-fetch fallback, and sets
  `ctx.context_extras["data_is_synthetic"]`; any step that writes a file, DB row, push or order must
  honor it (`pipeline/synthetic_gate.py::is_cycle_synthetic`). `run_pipeline`'s inner context gets
  it via `propagate_synthetic_flag`; a writer with no `ctx` takes a `persist=False` keyword from its
  caller (e.g. `ForecastingEngine.generate_forecast`). Inventory and the real-vendor archives that are
  kept: `.claude/synthetic_data_gate_inner_writers_walkthrough.md`. The same writers also skip once the
  cycle is **abandoned** (a step timed out, or the cycle ended): check
  `pipeline/cycle_abandon.py::should_persist(ctx)` (synthetic or abandoned) at write time, not once at
  step start (`docs/known_issues/daemon_step_timeout_leftover_threads_2026_11.md`).
- **Degenerate-std guard.** Any ratio dividing by a computed std or drawdown guards with `< 1e-12`
  (or `>= 1e-12` to proceed), never an exact `== 0`/`> 0` check (e.g.
  `validation/metrics.py::_DEGENERATE_STD`).
- **Graduated degrade for N-way blends.** A blend of independent estimators excludes an immature or
  missing component and renormalizes over the survivors; never an `any()`/`all()` gate that lets one
  gap silence the rest. True all-or-nothing gating is only for structurally coupled objects (a
  covariance matrix) or deliberate worst-case safety gates, with a comment saying why. See
  `docs/known_issues/graduated_degrade_all_or_nothing_blends.md`.

### Data and math
- All data crossing into calculation code goes through the DTOs in `dto_models.py`, not raw dicts.
- Pipeline data fetching goes through `IDataProvider` implementations in `data_engine.py`; other
  quote/bar/fundamentals fetches go through `data/market_data.py`'s `CompositeProvider`
  (`get_provider()`), which is FMP-primary with yfinance fallback. Never call `yfinance` or a
  vendor SDK directly from feature code.
- **FMP data budget.** Every `_fmp_get` response is metered (`data/fmp_usage.py`); bulk history
  downloads run only inside an admitted job (`fmp_usage.admit`, bulk hours, exit 75 on refusal;
  `docs/FMP_INTEGRATION.md` §13). Agents may use the FMP MCP connector for quotes and small lookups,
  never for bar history: connector bytes count toward the plan limit but the ledger cannot see them.
- Technical/fundamental math is vectorized — no per-row Python loops or `iterrows` in core engines
  (`tests/test_no_iterrows_in_core_engines.py`, which also lists signal modules still using the
  per-row `compute_vectorized` fallback).
- Every indicator, forecaster and feature must be lookahead-free, proven with a perturbation test
  (mutate the future, assert the past is bit-identical). New/changed indicators need a test;
  numeric drift on existing indicators must stay below 1e-5.
- **`FMP_BARS_ADJUSTMENT`** (default `"dividend-adjusted"`) must match the incumbent split+dividend
  adjusted convention; FMP's `light`/`full` variants are split-only and silently corrupt every return
  series. `scripts/verify_fmp_bars.py` must PASS before it changes. See `docs/FMP_INTEGRATION.md`.
- **FMP daily-bar history for studies goes only through `data/eod_bar_store.py`** inside an admitted
  job (AST-guarded: `tests/test_fmp_eod_single_store_guard.py`); study code reads it offline and never
  falls back to yfinance on a refusal (`docs/FMP_INTEGRATION.md` §14). The daemon's `price_bars`
  stores only primary-source frames (a fallback-served frame is served, never stored).
- **Data-source policy for new features:** a new capability needing live data this codebase doesn't
  already have may depend only on **FMP or Yahoo (yfinance)**. Alpaca and Finnhub were
  removed (2026-09-30 / 2026-09). If neither source has the data, disclose the gap
  rather than build around a third provider.

### Performance and concurrency
When writing or reviewing code, run the checklist in `docs/BUG_HUNTING_PROCESS.md` §4.E. Each rule
below comes from a defect found on 2026-11-22.
- **Per-symbol loops do per-symbol work only.** Hoist anything that is the same for every symbol (a
  full-table read, a fixed-seed bootstrap, a refit the pipeline already did) to once per cycle
  (`sizing.kelly.sizing_cycle_cache`). Build cache-owning providers and stores once, not per call.
- **No blocking I/O in `async def`.** Sync DB, HTTP, SMTP and file I/O and CPU-bound fits go
  through `asyncio.to_thread`. A server-supplied wait (`Retry-After`) is capped.
- **Shared state is thread-safe.** Lazy init on a shared object is locked; process-global
  save/restore (socket default timeout, RNG seeds) is re-entrant; cache expiry uses
  `pop(key, None)`.
- **NaN never passes a clamp.** `max(lo, min(hi, nan))` is `hi`: check finiteness first.
- **Orders are idempotent where they're stored.** A FILLED `client_order_id` is a no-op in the
  store. Dedup registers only orders the broker accepted, and a limit price bounds a fill, never
  sets it.

### Settings, credentials and storage
- **Read config via `settings.X`, never `os.environ`/`os.getenv`.** pydantic-settings loads `.env`
  into `Settings` only, not into the process environment, so an `os.environ` read silently sees
  nothing for a value that lives only in `.env`. Enforced by
  `tests/test_measure_settings_census.py::TestFormDOsEnvironIsFullyAllowlisted` (only `GCLOUD_BIN`
  and `NO_VENV_REEXEC` are allowed). Tests patch `settings.settings.X`, not `os.environ`.
- **Every external call has a timeout.** `subprocess.run/call/check_call/check_output` and
  `requests.*` calls need `timeout=` (`tests/test_no_missing_call_timeouts.py`, an AST guard).
  Libraries with no timeout parameter get one another way: FRED via
  `data_engine.py::_bounded_fred_timeout`.
  Pipeline steps are bounded by `PIPELINE_STEP_TIMEOUT_SECONDS`, data sub-fetches by
  `DATA_FETCH_TASK_TIMEOUT_SECONDS`, LLM chat clients by `AI_CHAT_TIMEOUT_SECONDS`. See
  `docs/known_issues/data_pipeline_fred_unbounded_timeout_stall.md`.
- **Shared rate limiters per host.** FMP, GDELT and SEC EDGAR each have one module-level throttle
  (`data/fmp_client.py`, `data/sentiment_sources.py::_gdelt_get`, `data/edgar_fundamentals.py`); a
  new consumer of the same host must reuse it, never open a second client.
- **Paths:** `settings.ENV_PATH` is the single `.env` locator (anchored to the repo, never
  CWD-relative or `find_dotenv()`). `settings.LOCAL_DATA_ROOT` (default `~/.stockpy_local`) is the
  machine-global home for the DB, `OUTPUT_DIR`, models, caches and logs, shared by every worktree.
  A store that opens its own DB must resolve it through `db_config.py`
  (`resolve_database_url()`/`create_db_engine()`) — never a bare-literal default `db_path` (a
  recurring bug class; see `docs/known_issues/forecast_tracker_local_data_root_split.md`).
- **Test isolation for implicit-default stores.** If a store's default constructor resolves the real
  shared DB and is reachable from widely-called production code, add a session-wide autouse fixture
  in the root `conftest.py` that redirects it (pattern: `_isolate_validation_runs_db_in_tests`,
  `_isolate_broker_fills_db_in_tests`, `_isolate_paper_and_transactions_db_in_tests`,
  `_isolate_forecast_tracker_db_in_tests`, `_isolate_runtime_flags_store_in_tests`,
  `_isolate_symbol_rating_db_in_tests`, `_isolate_cap_audit_db_in_tests`,
  `_isolate_pit_feature_store_in_tests`, `_isolate_rlhf_store_and_sync_report_in_tests`). Without one, the suite writes fake rows into the operator's live DB (it has happened:
  `docs/known_issues/pr872_live_db_test_contamination_2026.md`). Those fixtures are per-test, and pytest builds
  module/class/session fixtures first, so a store a wider-scoped fixture writes to also needs a session-scoped
  baseline redirect (`_session_baseline_store_isolation`).
  Network-touching defaults get the same treatment (`_force_mock_data_engine_in_tests`,
  `_stub_paper_marking_network_in_tests`). **Offline network guard:** one root guard covers every test.
  `conftest.py::pytest_configure` installs `tests/_offline_network_guard.py` once per process (xdist
  controller and each worker, so collection-time imports and module-/session-scoped fixtures are covered), and
  the `tryfirst` `pytest_runtest_setup` / `pytest_runtest_teardown` hooks switch it per test through a global
  flag. While it is on, every non-loopback `urllib` / `requests` / `curl_cffi` / `httpx` call and every
  external `socket.socket.connect` (smtplib, asyncio, anything on `socket`) fails the way a refused connection
  does, and `data.edgar_fundamentals._http_get` is refused before its throttle (a test that mocks `urlopen`
  drives the real function). A loopback address on a configured proxy's port counts as external (the sandbox
  egress proxy listens on `127.0.0.1`). A test that really needs the live network is
  `@pytest.mark.network` (function, class, module or parametrize level); nothing else opts in or out, so never
  add a per-module `usefixtures("block_external_network")`. Not covered: native C clients, uvloop, DNS,
  subprocesses.
  `tests/test_offline_network_guard_pinned.py` pins it, including that a module making a real `yf.download` /
  `requests` / `urlopen` call is `network`-marked (`docs/known_issues/offline_suite_hidden_network_2026_11.md`).
  `OUTPUT_DIR` and `LOCAL_DATA_ROOT` are redirected differently: the root `conftest.py` sets each as an
  environment variable to a temp dir before any import, so import-time path constants are covered too
  (`docs/known_issues/output_dir_test_contamination_2026_10.md`); `LOCAL_DATA_ROOT` is overridden even
  when the shell exports it, an inherited `OUTPUT_DIR` survives only if it is one of the conftest's own
  `stockpy_test_output_*` dirs (xdist workers share the controller's; a parent that ran `load_dotenv()`
  passes the live one on: `docs/known_issues/output_dir_inherited_from_dotenv_parent_2026_11.md`), and
  the per-store fixtures stay as a second layer.
  Never validate on `Settings.model_construct()` in a test: it skips the environment, so it sees the real
  `LOCAL_DATA_ROOT` and creates it; use `settings.model_copy()` (AST-guarded; a run that creates the
  real root where it did not exist fails: `docs/known_issues/settings_model_construct_real_data_root_2026_11.md`).
  In-memory settings get the same treatment: `_restore_live_settings_fields_after_each_test` puts every
  field of the `settings` singleton back after each test, because `runtime_flags.apply_overrides` (daemon
  refresh, `/settings/*`) writes it without monkeypatch. Tests still change settings via
  `monkeypatch.setattr(settings, ...)`; the fixture is the backstop.
  So do module-global singletons and in-process caches: `_reset_advisory_engine_singletons_in_tests` clears
  `engine.advisory`'s lazily built engines and stores, `_isolate_daemon_control_api_in_tests` detaches the
  Control API's daemon, and `_reset_network_source_caches_in_tests` calls each
  cache's own reset function, so a new module-level cache that tests can fill gets its reset added there
  (`docs/known_issues/module_global_cache_test_leaks_2026_11.md`). The rest are in `tests/_process_global_caches.py`:
  `RESETTABLE` caches are restored after every test by `_restore_process_global_caches_after_each_test`, and every
  other module-global cache needs a `CLASSIFIED_BENIGN` reason there, or `tests/test_process_global_cache_isolation.py`
  fails (`docs/known_issues/module_global_cache_registry_followup_2026_11.md`).
  A test that scans the whole source tree walks it with `tests/_repo_walk.py::iter_repo_files`, never a bare
  `REPO_ROOT.rglob`/`os.walk`: agent worktrees under `.claude/`/`.gemini/` are full, sometimes stale copies of
  the repo, and the walker skips any nested directory with its own `.git` (`tests/test_repo_walk.py` AST-guards it;
  `docs/known_issues/repo_scans_descend_into_agent_worktrees_2026_11.md`).
  Fake modules and mocks bound onto a production module are installed from a fixture, never at a test
  module's top level: collection imports every test module first, so a top-level write reaches every later
  test in the worker. For a module-wide fake use a module-scoped fixture that restores it
  (`tests/test_tensorflow_stub_scoping.py` AST-guards top-level `sys.modules` writes;
  `docs/known_issues/tensorflow_test_stub_leak_2026_11.md`, whose helper `scoped_tensorflow_stub` is archived in
  `legacy/tests/_tensorflow_stub.py`).
  Never call `monkeypatch.undo()` in a test: it also reverts every root-conftest patch made with that
  fixture (the features-off baseline and the DB/`OUTPUT_DIR`/store redirects), so later code sees real
  settings and live stores. Scope the patches you want undone with `with monkeypatch.context() as m:`
  (`tests/test_monkeypatch_undo_guard.py` AST-guards it).
- **`.env` writes go through `shared/env_io.py`** (`write_setting`/`write_many`/`write_many_atomic`):
  `ALLOWED_KEYS` is the allowlist of non-secret GUI-writable keys, `SECRET_KEYS` are masked on read and
  refused on write, anything else raises. Never add a credential to `ALLOWED_KEYS`. Pass `_JSON_KEYS`
  values as plain Python objects — `write_setting` owns the JSON encoding. The `.env` file itself is
  never written by an agent (hook-enforced).
- **`settings_keysets.py`:** `DANGEROUS_KEYS` (execution/write master switches and other
  safety-critical keys) require typed confirmation in any settings editor; `BOOTSTRAP_KEYS` can't be
  changed at runtime.
- **Runtime flags store** (`output/runtime_flags.json`). Precedence: real shell env > store > `.env` >
  field default. Read path `runtime_flags.py::apply_overrides` is a stdlib-only leaf imported by
  `settings.py` — it must never import `settings`/`shared.env_io`/`config` (circular import; AST
  test in `tests/test_runtime_flags.py`). Write path `runtime_flags_writer.py`
  (`write_override`/`delete_override`) refuses `SECRET_KEYS`, `BOOTSTRAP_KEYS`, unknown fields and
  invalid values, validates via `Settings.__pydantic_validator__.validate_assignment` (never
  `TypeAdapter`, which skips field validators), writes atomically, and never logs a value. The daemon
  re-reads the store each wake when `RUNTIME_FLAGS_REFRESH_ENABLED`. **A `.env` write of a key must
  also update or clear that key's runtime-flags store override**, or the stored value silently wins
  (`PUT /automation/execution-mode` does this; see
  `docs/known_issues/runtime_flags_store_test_contamination_2026_10.md`). The one automated writer
  is rule-study auto-adoption (`execution/rule_study_promotion.py`): it may write only its nine
  paper-only `PAPER_PIPELINE_*` keys (`ALLOWED_KEYS`), never a real-money, Robinhood, queue-mode or
  credential key, each write audited in `rule_study_promotions` with a `--rollback`.
- **Default-value policy: features ship on (operator, 2026-11-21).** Every feature we build ships
  enabled by default — no fresh default-off flag waiting for a flip. This includes paper-pipeline
  trading behavior (signals, sizing, entry/exit rules, regime, forecasting). A tunable may still be
  a setting, but its default is the working value, not "off". Exceptions, which stay off/opt-in and
  need the operator's explicit OK to enable: anything that moves **real money** or touches live
  Robinhood execution (`ROBINHOOD_EXECUTION_MODE`, `PAPER_TRADING`/`ADVISORY_ONLY`, notional caps,
  queue mode), and credentials. Because a `git pull` now changes paper behavior, say in the PR which
  defaults changed.

### Signals, validation and sizing
- Scoring in `StrategyEngine.evaluate_security` is decoupled into `SignalModule`s under `signals/`,
  combined by the weighted-sum `SignalAggregator` with weights from `settings.SIGNAL_WEIGHTS`.
  Cross-sectional modules use the two-phase hook: `pre_compute(universe_df, context)` once per cycle
  (via `global_registry.run_pre_compute()`), then per-ticker `compute(row, context)` reading the
  precomputed ranks. Regime-fragile modules opt out via `is_active_in_regime()`; the operator
  disables modules via `settings.DISABLED_SIGNAL_MODULES`. Both are enforced centrally in the
  aggregator. See the `new-signal-module` skill.
- **Deployability gate** (`validation/harness.py`, thresholds in `validation/thresholds.py`): a
  strategy is deployable only with PBO < 0.5, DSR > 0.95, net-of-cost Sharpe > 0.5 and MaxDD < 30%.
  Options-selling strategies additionally need MaxDD < 50% and survival in every dated shock window
  (`validation/stress_scenarios.py`, `is_options_selling=True`; fails closed if never stress-tested).
  Harness cost modeling scales with turnover and uses `execution/cost_model.py::TieredCostModel`.
  A gate change (fix or honest FAIL) is documented in both `docs/signals/<name>.md` (Backtest
  Validation section) and `docs/VALIDATION_STRATEGY_FIX_LOG.md`. See the `strategy-validation` skill.
- A backtest adapter that picks from a long symbol list takes `dollar_volume` and may hold a name only
  above the $1M median dollar-volume floor (`validation/liquidity_floor.py`; as-traded prices, fails
  closed). The 100-name S&P tier applies it too; the paper-rules replay limits new buys only.
- Every backtest shows the survivorship-bias warning (`simulation_engine.py`); new trading rules are
  optimized in `vectorbt` and validated in `backtrader` before reaching `strategy_engine.py`.
- **Position sizing** has one source of truth: `StrategyEngine._calculate_kelly_sizing` →
  `sizing/kelly.py`/`sizing/vol_target.py`, composed with the regime multiplier and meta-label
  composite by `sizing/position_sizer.py::size_position()`, then clamped by `MAX_POSITION_WEIGHT` and
  the cycle-wide `MAX_PORTFOLIO_GROSS` cap. The advisory path (`engine/advisory.py`, which sizes the real-money
  Robinhood queue) composes its pre-regime weight through the same `size_position()` with StrategyEngine's
  regime multiplier and meta-label composite (unmeasured → 0) and keeps its own, tighter 5% per-position cap. Production Kelly (StrategyEngine's aggregate path and the advisory
  path, both via `sizing/kelly.py::aggregate_kelly_lower_bound`) reads only allowlisted model
  trades (`execution/model_trade_policy.py`) entered on or after `KELLY_SAMPLE_START_DATE` from the
  `transactions_store` `trades` ledger and sizes from a bootstrap lower bound (the per-strategy path,
  `kelly_sizing_for_strategy`, which no production caller uses, samples the same way); manual and broker
  trades still must never be written there
  (`data/broker_fills_store.py` stays structurally separate).
- Snapshot parity: fields added to `output/state_snapshot.json` must be written by both writers or
  pinned as orchestrator-only in `tests/test_state_snapshot_parity.py`.

### Execution, brokers and Robinhood
- All order submission goes through `execution/order_manager.py::OrderManager`, typed against
  `BrokerBase` — never a concrete broker directly. `BROKER_BACKEND` is `fmp_paper` only
  (`execution/fmp_paper_broker.py` filling against real FMP quotes + `TieredCostModel`). When going
  live (`PAPER_TRADING=false` and `ADVISORY_ONLY=false`) `execution/broker_selection.py::resolve_broker_backend()`
  returns None and the automated pipeline places **no orders** (CRITICAL log + alert); real money moves
  only through the Robinhood queue below. `ALPACA_PAPER` in an old `.env` still works as an alias of `PAPER_TRADING`.
- Every intent gets a deterministic `client_order_id` from `make_client_order_id(...)`; never build or
  reuse IDs by hand. `intent.dry_run` is enforced in `OrderManager` (the authoritative check).
- Broker execution is best-effort: errors are logged and never crash the analysis pipeline.
- The kill switch (`execution/kill_switch.py`) and `execution/risk_gate.py::PreTradeRiskGate`
  (incl. the macro kill-switch check behind `MACRO_REGIME_GATE_ENABLED`) sit in front of every order.
  Macro inputs fail closed: when FRED data is missing or fabricated, `MacroEconomicDTO.data_unavailable`
  forces the kill switch on.
- **Robinhood trading** is queue-driven: the pipeline writes `execution_queue.json`; the
  `robinhood-execution` skill / `/rh-execute` previews and, only in `ROBINHOOD_EXECUTION_MODE=live`
  with per-trade human confirmation, places orders. Paper first. With Robinhood trade approvals on
  for the Agentic account, that confirmation is the operator's tap in the Robinhood app (an agent can
  decline but never approve); the skill picks the path per order from `review_equity_order`'s
  `customer_approval_required`. Only `.claude/agents/rh-trader.md` may list order-power tools;
  while a cycle runs, the `PreToolUse` hook `.claude/hooks/guard_agentic_orders.sh`
  (`execution/agentic_order_guard.py`) enforces it in code, allowing only a `place_equity_order`
  from the `rh-trader` subagent, to the run's Agentic account, that matches a passed preflight
  verdict of that run.
  `/rh-agentic-cycle` runs the four `rh-*` agents unattended (`execution/agentic_cycle.py` gates it;
  optional launchd timer `scripts/com.investyo.rh-agentic-cycle.plist`, never auto-installed;
  `scripts/install_agentic_timers.command [--burnin]` installs both agentic timers): it
  sends orders only to the phone, never asks in chat and never declines (`docs/RUNBOOK.md`).
  A fifth, read-only agent (`rh-reviewer`, `/rh-agentic-review`, `execution/agentic_review.py`) audits
  the burn-in daily; its READY verdict is advice, and going live stays the operator's settings change.
- **Robinhood login is device-approval only.** `data/robinhood_portfolio.py::_login_with` rejects by
  default (`RobinhoodApprovalRequired`) and logs in only inside the isolated worker
  (`data/robinhood_login_worker.py`, `RH_LOGIN_WORKER=1`), launched per attempt as a killable,
  deadline-bounded subprocess by `data/robinhood_login.py::start_login`. There is no TOTP path.
  Logins are single-flight per process and across processes (file lock under `OUTPUT_DIR`). Live
  Tier-3 refresh is opt-in (`ROBINHOOD_AUTO_REFRESH_ENABLED`, default off); headless scripts must
  never trigger a login. See `docs/known_issues/robinhood_device_approval_login_hang_risk.md`.

### Daemon and APIs
- **`OrchestratorDaemon.is_running` and `.last_result` are `@property`** — read them without parens;
  `status()`, `get_run()`, `trigger_run()`, `set_interval()`, `start()`, `shutdown()` are methods.
  Test fakes for classes with properties must be hand-written classes (not bare `MagicMock`, not
  `create_autospec`); `tests/test_control_api.py` pins this with an AST guard and a shape check.
- Shutdown is bounded by one budget, `DAEMON_SHUTDOWN_TIMEOUT_SECONDS`; outer supervisors must wait
  longer than it (ladder in `docs/RUNBOOK.md`). State files are written atomically (temp + `os.replace`).
- Automatic runs are skipped outside the 04:00–20:00 ET weekday window when
  `ORCHESTRATOR_EXTENDED_HOURS_ONLY` (default on); manual runs always bypass it.
- Control API command endpoints are fail-closed on `ORCHESTRATOR_DAEMON_TOKEN`. Pilots API tiers:
  fail-open read (`STATE_API_TOKEN`), fail-closed command (`FOLLOW_API_TOKEN`), and command + a
  dedicated `_ENABLED` flag for writes. `pilots/*.py` read helpers stay dependency-light (no heavy
  engine imports; `tests/test_pilots_strategy_matrix.py`). See the `pilots-endpoint` skill.
- Webapp API changes keep `webapp/src/api/client.ts` and `mock.ts` in parity, with honest mock
  fixtures that exercise degraded/blocked shapes, and must be checked against a live backend — a
  typecheck alone has repeatedly missed live field mismatches. See the `new-pwa-screen` skill and
  the `api-parity-reviewer` agent.

### Help content
- Webapp help lives in `webapp/src/help/helpContent.ts` (`TAB_HELP`, `GLOSSARY`), rendered by
  `webapp/src/components/TabGuide.tsx`. Tunable values in help text come from live `GET /thresholds`,
  never hard-coded literals (a fixed algorithm constant may be literal with a comment saying why).
- Python help lives in `shared/help_content.py`; every `guide_anchor` must resolve to a heading in
  `docs/HOW_TO_GUIDE.md` (`tests/test_help_content.py::TestAnchorValidity`), and thresholds are read
  from `settings`/`validation.thresholds`/`engine.advisory.CONFIG`, never re-typed.

## Archived subsystems (in `legacy/`, not active)

- **Forecasting extras (F4 part 1)** (2026-10): BERT-LLA, CNN-LSTM attention endpoint, ASVI feature engineering, drift shrinkage, and the dynamic `sector_configs.json` loader (`legacy/forecasting/{bert_lla.py,sector_configs.json}`). `forecasting_engine.py` now uses the frozen mapping `SECTOR_FORECAST_CONFIGS_FROZEN`.
Don't build on these or cite them as live. `legacy/README.md` lists every moved file.

- **CNN-LSTM forecaster** (2026-12): `legacy/forecasting/cnn_lstm_forecaster.py` (the pipeline moved out of `forecasting_engine.py`), `legacy/cnn_lstm_worker.py`, `legacy/cnn_lstm_process_pool.py`, `legacy/ml/models/sf_garch_lstm.py`, the TensorFlow import guards, and the five `CNN_LSTM_*` / `FORECAST_CNN_LSTM_WALKFORWARD_SCALING` settings. Its historical `cnn_lstm` rows stay in the forecast ledger (still scored and read; `forecast_tracker.RETIRED_MODEL_NAMES` keeps it out of the gate), and the forecasting phase log line still prints `cnn_lstm=0.00s`. Don't build on it or cite it as live; `legacy/README.md` ("CNN-LSTM forecaster archive") says how to restore it.

- **`main.py` and its advisory path** (step 5.5): `legacy/main.py`, `legacy/pipeline/steps.py`,
  `legacy/reporting/{html_publisher,state_snapshot}.py`, `legacy/engine/{trade_signals,advisory_agent}.py`,
  `legacy/scripts/com.investyo.daily-advisory.plist`, and their tests in `legacy/tests/`.

- **Options desk** (steps 3d–4b): `legacy/technical_options_engine.py`, `legacy/pilots/options*.py`,
  dispersion/copula/earnings-crush/vol-mispricing/GEX/LOB/0DTE (`legacy/pilots/zero_dte_engine.py`),
  `legacy/execution/options_*.py`, `legacy/validation/options_harness.py`, the options signal modules
  and the implied-vol engine. Kept in core: `data/option_symbols.py` (paper option marking),
  `volatility/garch.py` and `trend_indicators.py`.
- **FIX / multi-broker gateway, SEC Rule 606, dynamic circuit breaker, Almgren-Chriss router:**
  `legacy/execution/{fix_gateway,multi_broker_gateway,sec_rule_606_reporter,dynamic_circuit_breaker,almgren_chriss_router}.py`,
  `legacy/data/execution_audit_store.py`.
- **Research/ML extras:** `legacy/sizing/hrp_cvar_optimizer.py`, `legacy/validation/synthetic_diffusion_engine.py`,
  `legacy/ml/drl_market_maker*.py`, `legacy/ml/transformer_vol_forecaster.py`, `legacy/llm/research_copilot.py`.
- **ETF volatility transmission** (step 4d): `legacy/risk/etf_transmission.py`, `legacy/data/etf_holdings.py`.
- **Follow-a-Pilot** (step 4c): `legacy/pilots/{mirror,follows_store,portfolio_attribution}.py`. The
  Pilots catalog/marketplace stays; `FOLLOW_API_TOKEN` remains the general command token.
- **Google Sheets publisher** (step 4e): `legacy/reporting/{sheet_publisher,sheets_client}.py`.
- **Alpaca** (2026-09-30): `legacy/execution/alpaca_broker.py`, `legacy/data/{alpaca_http,market_data_ws,websocket_streamer,alpaca_provider}.py`
  and their tests in `legacy/tests/`. Market data is FMP then yfinance; `/ws/ticks/{symbol}` pushes REST quotes.
- **Cache Long/Short and the Pairs radar** (2026-10): `legacy/engine/cache_long_short_engine.py`,
  `legacy/data/cache_long_short_store.py`, `legacy/pilots/{cache_long_short,pairs}.py`,
  `legacy/reporting/pairs_snapshot.py`, with their webapp screens and the `CACHE_LONG_SHORT_*` /
  `PAIRS_SNAPSHOT_*` settings. The `pairs_trading` signal and `pairs_ondemand.py` (MCP tools) stay.
- **Streamlit desktop app**: deleted (git history only).
