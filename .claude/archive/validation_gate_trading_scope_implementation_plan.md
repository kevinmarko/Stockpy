# Plan: make the validation gate judge the strategy that actually trades

Slug: `validation-gate-trading-scope`. Branch `validation-gate-trading-scope`, one PR. Operator chose A + B (2026-11-21).

## Context
The `validation_reports` preflight check (`scripts/preflight_check.py:1615`) is broken in two opposite ways.

**1. The preflight check fails permanently.**
- It requires all 30 `STRATEGY_REGISTRY` entries to be `deployable=True` and less than 30 days old.
- Many of those entries are research candidates that honestly FAIL, as documented in `docs/VALIDATION_STRATEGY_FIX_LOG.md`.
- It also includes control variants built to be compared against (`paper_rules_no_regime`, `paper_rules_naive_sma200_vix`).
- And it includes per-variant entries whose own `deployable` flag the code marks **not authoritative** (`refresh_validations.py:2873`).
- None of these place orders. A check that is always red gets ignored.

**2. The order-time check is never fed any data.**
- `execution/risk_gate.py::minimum_validation_check` reads `RiskContext.validation_reports`.
- None of the four production `RiskContext(...)` sites fill it: `main_orchestrator.py:953`, `queue_builder.py:400`, `flatten_proposal.py:159` and `broker_live_execution_mcp.py:247`.
- So every order passes "not in registry — pass conservatively".
- `main_pipeline`, the only strategy that places orders automatically, has never been judged against its validation.
- `docs/HOW_TO_GUIDE.md:1337` claims the opposite.

**Intended outcome:**
- The preflight check judges what trades.
- The order-time check can, when turned on, block `main_pipeline` entries whose validated configuration fails.
- Research results stay fully visible.
- No strategy is re-tuned to pass: honest FAILs stay FAILs.

## Design

### 1. One resolver: which validation covers this order (`execution/validation_owner.py`, new, pure)
`resolve_validation(strategy_id, *, reports_dir, settings_obj, today) -> ValidationVerdict`. The verdict has `deployable: bool | None`, `validated_by: str | None`, `reason: str` and `matched_variant: str | None`.

- **The `main_pipeline` result must match the live configuration.**
  - The family row's `deployable=True` only means *some* variant survives multiple testing. It does not mean the configuration that is live passes. Today's live rules (V0) are the ones losing money.
  - So the resolver maps today's settings to a pre-registered variant in `validation/paper_rules_replay.VARIANTS`, on exact values:
    - `HMM_REGIME_CALIBRATION_ENABLED`: raw or calibrated;
    - `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`;
    - `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR`;
    - `PAPER_PIPELINE_ATR_STOP_MULTIPLE`;
    - `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`;
    - `PAPER_PIPELINE_MAX_RUNUP_20D`.
  - All flags off is V0.
  - `deployable` is True only when both of these hold:
    - **The family verdict passes.** `reports/paper_rules_family_validation_summary.json` is `deployable=True` and at most 30 days old.
    - **The matched variant passes on its own.** Its `selection_and_dsr` `dsr_family_trials` (deflated for 14 trials) is > 0.95, and its own headline Sharpe is > 0.5 and maximum drawdown < 30%. Those numbers come from that file's `paper_rules_diagnostics`, and the thresholds come from `validation/thresholds.py`, never re-typed. This uses only the gate statistics that remain valid for a single variant. PBO is family-level.
  - **Fail closed:** a missing, stale or unparseable file, missing diagnostic fields, or a non-finite value gives `deployable=False` with the exact reason.
  - **A configuration that matches no variant** gives `False`, "live config matches no pre-registered variant (unvalidated)".
  - **The earnings blackout can't be replayed** (no point-in-time record of scheduled earnings dates exists). It is left out of the match and named in the reason, e.g. "earnings blackout on: not replayable, unvalidated", rather than silently treated as validated.
- **Every other strategy ID** (`advisory`/`composed` Robinhood queue, `flatten_on_kill`, `mcp-agent`, `agentic_dryrun`) gives `deployable=None`, "no validation owner". This is an honest gap, not a pass. `docs/architecture/execution.md:85` already says these have no single-strategy owner.
- **The reports path** resolves against the repo root (as preflight does at `:1676`), never against the current working directory. `pilots/performance.py::load_validation_summary` uses the current working directory, so it isn't reused for this.

### 2. A. Preflight scoped to strategies that trade (`scripts/preflight_check.py`)
- **`validation_reports` (blocking, keeps its name** so skip lists, RUNBOOK and the cron job stay valid).
  - It judges `resolve_validation("main_pipeline")`.
  - **FAIL** when `deployable` is False, with the resolver's reason (family or variant, stale, unmatched configuration).
  - **PASS** names the matched variant and its numbers.
  - A registry import failure still fails closed.
- **`validation_reports_research` (new, `warning=True`, never blocking).** It lists every other registered strategy that is `deployable=False`, stale or missing, with a count and the names, so nothing is hidden. It also lists the "no validation owner" order sources (the Robinhood `advisory` queue) as a disclosed gap.
- **`--validation-staleness-only` / CRITICAL alert:** it fires on the scoped check. Research staleness goes to a WARNING alert with its own `dedup_key`, so a stopped monthly cron job is still noticed.
- `check_no_unexpected_risk_blocks`'s docstring claim about missing reports gets corrected.

### 3. B. Order-time check fed with data, behind a flag that ships off
- **New setting** `RISK_GATE_VALIDATION_OWNER_ENABLED: bool = False`, a `DANGEROUS_KEYS` member. It is wired in the same four places as `HMM_REGIME_CALIBRATION_ENABLED`: `settings.py` section 6, `shared/env_io.py` `ALLOWED_KEYS`, `pilots/settings_domains.py` and `settings_keysets.py` `SAFETY_CRITICAL_KEY_REASONS`.
- **Fill `validation_reports` at `main_orchestrator.py:953`** when the flag is on: `{"main_pipeline": verdict.deployable is True}`. It is resolved **once per cycle**, before the per-row loop, and the verdict and reason are logged at INFO, plus a WARNING when False.
- **`minimum_validation_check` never blocks exits.** For `side != BUY` it returns pass ("exits are never blocked by validation"), matching the other entry-only checks (`risk_gate.py:280` etc.). Signal-exit and ATR-stop SELLs and RISK REDUCE always run. Because the dict is empty in production today, this changes nothing live.
- **Flag off:** `RiskContext` gets no `validation_reports`, exactly as today. A golden test asserts the intent list is unchanged.
- **The queue, flatten and MCP sites are unchanged.** They have no validation owner, and blocking the Robinhood queue on "no owner" would stop the real-money path. The new research warning line discloses this instead.
- **What turning the flag on would do now:** with today's configuration (V0), if V0's own deflated DSR, Sharpe or drawdown fails, every `main_pipeline` BUY is withheld. The paper ledger stops adding trades, and the freeze count (26/30) stalls. That trade-off is exactly why the flag ships off and the decision is yours. The PR states it.

## Tests (each written to fail on today's code, then confirmed)
**`tests/test_validation_owner.py` (new):**
- configuration → variant mapping for all 9 variants;
- unmatched configuration → False;
- earnings blackout disclosed;
- family deployable=False → False;
- variant DSR ≤ 0.95, Sharpe ≤ 0.5 or drawdown ≥ 30% → False;
- stale, missing or corrupt file, missing diagnostics, NaN → False with the matching reason;
- an unowned ID → None;
- the reports path is independent of the working directory.

**`tests/test_preflight.py`:**
- the scoped check passes with a passing family plus variant even when 20 research summaries are False;
- it FAILs on a failing V0;
- the research line is `warning=True` and lists the names;
- staleness-only alert routing;
- existing `TestValidationReports*` cases updated to the new scope, without weakening the fail-closed registry case.

**`tests/test_risk_gate.py`:** SELL passes even when `validation_reports[sid]` is False; BUY is still blocked.

**`tests/test_execute_broker_orders.py` (or `test_paper_entry_rules.py`):**
- flag off gives an identical intent list (golden), with the resolver monkeypatched to raise, proving it isn't called;
- flag on with a failing verdict withholds BUYs while SELLs and stops still submit;
- flag on with a passing verdict gives an identical list.

**Settings wiring:** default False, in `DANGEROUS_KEYS` and `ALLOWED_KEYS`, and the census and liveness artifacts regenerated.

## Documentation
- **RUNBOOK §3.4 and §5.4:** the new scope, the research warning, how to turn the flag on and how to roll it back.
- **`docs/architecture/execution.md:51,85`:** `minimum_validation` now exempts exits; `validation_reports` is filled only for `main_pipeline` behind the flag.
- **`docs/HOW_TO_GUIDE.md:1337`:** correct the false claim.
- **`docs/GO_LIVE_CHECKLIST.md:51`:** "every strategy that places orders" plus the advisory-queue disclosure.
- **`docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`:** the Robinhood queue has no validation owner, stated as a structural gap.
- **New known issue** `docs/known_issues/validation_gate_wrong_population_2026_11.md`, plus a row in the index.
- **`docs/architecture/testing.md`:** the new test file.
- **`.claude/validation_gate_trading_scope_{implementation_plan,task,walkthrough}.md`.**
- CLAUDE.md is unchanged (no rule changes; this is detail owned by the docs above).

## Verification
1. The targeted suites: `test_validation_owner`, `test_preflight`, `test_risk_gate`, `test_execute_broker_orders`/`test_paper_entry_rules`, the settings keyset, census and liveness suites, and `test_agent_docs_sync`.
2. A revert check: each new test fails against the `origin/main` source.
3. Run `scripts/preflight_check.py` here on fixture reports (a temporary directory) and show the scoped PASS and FAIL plus the research warning line.
4. `make local-ci ARGS="--profile pr"`, with the table in the PR. Then a draft PR, self-review of the full diff, merge and sync.

**On your Mac afterwards:** once the 9-variant run finishes, run `python scripts/preflight_check.py`. It will show whether today's live configuration (V0) passes on its own. That result is the input to your decision on turning on `RISK_GATE_VALIDATION_OWNER_ENABLED`. No flag is turned on by me.
