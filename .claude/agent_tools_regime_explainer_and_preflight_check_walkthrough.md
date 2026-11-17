# Agent tools: regime explainer + preflight regime check — walkthrough

Branch `agent-tools-regime-explainer-and-preflight-check`. Plan:
`.claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md`. Operator-approved
in chat (2026-11-16), including the new veto under the feature freeze. Motivated by
`docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md` (PR #1166).

## What changed

### 1. `execution/regime_explainer.py` (new, read-only)

`python -m execution.regime_explainer [--symbol X] [--json] [--output-dir D]`. Exit 0 always; a
failed read is reported, never raised.

- **Where the live number comes from.** `get_regime_status` (MCP) only reads `state_snapshot.json`,
  whose `hmm_risk_on_probability` is null today (another agent is fixing the writer). The explainer
  does not use the snapshot value for anything but a "last cycle" display. The live value comes from
  `pipeline/advisory_inputs.py::build_macro_dto()` — the same FRED read, Sahm reading,
  `data_unavailable` flag and `MacroEngine.compute_hmm_risk_on_probability` the pipeline uses
  (`pipeline/production_steps.py::MacroStep` calls the same engine method). No new HMM, regime or
  kill-switch math.
- **Gate verdicts are the real ones**: `PreTradeRiskGate(side_effects=False).hmm_regime_check` and
  `.macro_kill_switch_check` on a probe BUY with `RiskContext(macro=dto)`. The arithmetic line uses the
  gate's own strict `>`.
- **Regime multiplier** comes from `signals/regime_multiplier.py::RegimeMultiplierSignal.compute`.
  *Corrected 2026-11-17:* this originally reported 1.0 when the module is in `DISABLED_SIGNAL_MODULES`,
  on the belief that the output is then absent. It is not: `signals/registry.py::compute_all` runs every
  module, the aggregator only drops a disabled module's score/meta-label contribution, and
  `strategy_engine.py` reads `outputs['regime_multiplier'].confidence` with no disabled check (pinned by
  `tests/test_vectorized_signal_parity.py`). The explainer now reports the multiplier sizing really
  applies, disabled or not; 1.0 (`multiplier_is_default`) only when the HMM is unavailable.
- **Finding stated in the report:** the regime multiplier scales StrategyEngine's Kelly Target (paper
  `BrokerExecutionStep`); it is **not** part of the Robinhood queue's BUY dollars.
  `execution/queue_builder.py` sizes those as main-account equity × `engine/advisory.py`'s
  `suggested_position_pct`, which comes from advisory's own Kelly (`_compute_kelly_sizing_detailed`) with no
  regime factor. The HMM reaches the Robinhood queue only through the `hmm_regime` gate (and advisory's
  RECESSION/CREDIT EVENT hard gate).
- **Honesty:** every unavailable value is `null` / "unavailable". When the DTO is `data_unavailable`, its
  VIX/Sahm/curve/OAS are substituted defaults, so all four are shown unavailable and the fail-closed
  "RECESSION" label is shown as unavailable; the kill-switch verdict (active) is kept because it is the
  real gate output. When the HMM probability is unavailable, the report says the daemon's gate *skips*
  (passes) — the real `hmm_regime_check` behaviour.
- **Wording:** the report explains that advisory's `p=` is the risk-on probability, and
  `engine/advisory.py`'s verbose `[A] Regime context` now prints `risk-on p=` in all three branches
  (the "risk-off pressure (p=0.00)" case read backwards). The Gravity audit's substring checks
  ("strongly confirms", "risk-off") still hold; no test pinned the old text. `docs/HOW_TO_GUIDE.md`'s
  example updated.

### 2. Preflight regime re-check (new veto, opt-in)

- Setting **`AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED: bool = False`** (default-value policy). In
  `SAFETY_CRITICAL_KEY_REASONS` → `DANGEROUS_KEYS` (a BUY veto, same risk class as
  `MACRO_REGIME_GATE_ENABLED`), in `shared/env_io.py::ALLOWED_KEYS` (non-secret), in `.env.example`.
  Liveness: `live_safe` (read by each preflight run). Thresholds reuse `HMM_RISK_OFF_BLOCK_THRESHOLD`
  and `HMM_RISK_ON_DOWNGRADE_THRESHOLD`; no new threshold setting.
- `preflight(..., regime_now=None, hmm_risk_off_block_threshold=None, hmm_flip_threshold=None)`.
  `regime_now=None` (flag off) leaves `preflight.json` exactly as before the change: the regime
  `limits` keys and `IntentVerdict.regime_at_decision` are emitted only with the check on. Pinned by a
  golden generated from the pre-change module (`tests/fixtures/agentic_preflight_regime_check_flag_off.golden`).
- BUY-only reason codes: `regime_risk_off`, `regime_flipped_risk_off`, `regime_unavailable`,
  `regime_flip_unverifiable`. SELLs are never vetoed by any of them.
- **What `context` carries:** the queue's intent `context` has `regime` (the queue run's
  `market_regime`, null when the DTO was `data_unavailable`) but **no decision-time HMM probability**.
  So the flip check compares `context.regime` with the live `market_regime` (ranked RISK ON < NEUTRAL <
  CREDIT EVENT < RECESSION). Because `market_regime` already folds in the HMM downgrade (RISK ON →
  NEUTRAL when risk-on < 0.30), the RISK ON → NEUTRAL flip in the diagnosis is caught. A move inside
  NEUTRAL (rules regime NEUTRAL, HMM swinging) is not a label flip; the level check
  (`regime_risk_off`) still catches the extreme. The flip check also reads
  `context.hmm_risk_on_probability` if present (crossing below the downgrade threshold) — the queue
  does not write it yet (integration item 1).
- **Fail closed:** probability missing/out of [0,1]/threshold missing → `regime_unavailable`;
  decision-time or live label missing/unknown → `regime_flip_unverifiable`. The CLI turns any read
  exception into `RegimeNow(None, None, error=…)`, so every BUY is vetoed and `limits.regime_error`
  says why. Note this differs from the daemon's gate, which passes when the HMM is unavailable.
- **Disclosed limit:** the preflight process fits the HMM fresh; the daemon's warm detector refits at
  most every `HMM_RETRAIN_FREQ_DAYS` (7), so the preflight's p can differ from the queue-time p. Seen
  live today: the queue's gate said risk-off 1.000 at 17:34Z; a fresh fit at 18:19Z gave risk-on 0.032
  (risk-off 0.968). Both block, but the numbers differ.
- **Cost:** with the setting on, each preflight run does a FRED read plus an HMM fit (a few seconds
  in the live smoke run below).

## Audit follow-up (second commit)

1. Flag-off parity: no regime keys / `regime_at_decision` when off; golden from the pre-change module.
2. The CLI's live read runs on a daemon thread with an overall deadline of
   `DATA_FETCH_TASK_TIMEOUT_SECONDS` (no new setting; 180 s fallback = that field's default if settings
   are unreadable). Timeout → `RegimeNow(None, None, error="…timed out…")` → BUYs vetoed.
3. Explainer `sizing.multiplier_is_default` (True when the 1.0 is the neutral stand-in); text shows
   "1.000 (neutral default, HMM unavailable)".
4. Explainer reads report `missing` vs `unreadable: <error>` (`queue_status`, `snapshot_status`,
   `preflight_status`, `last_cycle_snapshot.status`); new `agentic_preflight.read_preflight_for_queue_detailed`
   (the old `read_preflight_for_queue` wraps it, unchanged return).
5. `_regime_check_enabled()` logs at ERROR on an unreadable settings object and stays off (commented why).
6. End-to-end CLI test: `data_unavailable=True` DTO with a real HMM probability → only
   `regime_flip_unverifiable`.

## Verification (run this session)

Targeted suite (`/Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest … -q`):

```
tests/test_agentic_preflight.py tests/test_risk_gate*.py tests/test_measure_settings_census.py
tests/test_settings*.py tests/test_runtime_flags*.py tests/test_agentic_preflight_regime_check.py
tests/test_regime_explainer.py tests/test_advisory.py tests/test_pipeline_smoke.py tests/test_gui_env_io*.py
1037 passed, 67 warnings in 31.25s
```

Wider set (adds agentic_cycle, agentic_review, queue_builder*, no_missing_call_timeouts,
help_content, advisory_sizing_guardrail; `-n 4`): `1433 passed, 69 warnings in 19.80s`.

`ruff check . --select=F821,F822,F823,E9`: `All checks passed!`

`make ci` / `make local-ci` were **not** run (instructed not to run the full suite in this parallel
session). The PR must not merge until `make local-ci` has been run and pasted.

Live smoke run (real FRED + FMP via the main checkout's keys exported for one process; the worktree
has no `.env`), `python -m execution.regime_explainer --symbol WFC`, excerpt:

```
HMM
  risk-on probability : 0.032
  risk-off probability: 0.968  (= 1 - risk-on)
  dominant state      : sideways
Risk gate (hmm_regime)
  risk-off 0.968 = 1 - risk-on 0.032 > block threshold 0.80 -> new BUYs BLOCKED by the hmm_regime gate
Regime
  market regime: NEUTRAL  (rules-based: RISK ON)
  rules say RISK ON but HMM risk-on 0.032 < HMM_RISK_ON_DOWNGRADE_THRESHOLD 0.30 -> downgraded to NEUTRAL
Macro kill switch
  active: False  gate enabled (MACRO_REGIME_GATE_ENABLED): True  macro data unavailable: False
  VIX 20.26  Sahm 0.03  10y-2y 0.68  HY OAS 3.99
Symbol WFC
  BUY …: BUY sized $50.00 = … capped at max_notional_per_order $50.00 (the cap bound); the HMM regime multiplier is not part of this amount.
         Blocked by the daemon's risk gate when queued: hmm_regime: HMM risk-off=1.000 > block threshold 0.80
         Regime decision-time NEUTRAL -> now NEUTRAL; the preflight regime check would veto: regime_risk_off.
```

Without keys (the worktree as-is) the same command reported HMM unavailable, macro data
unavailable, every macro input "unavailable", and `regime_unavailable` for the preflight — the
fail-closed path. Side effect of the live run: `HistoricalStore.get_macro` topped up VIXCLS rows from
FRED into the shared DB, the same write the daemon makes every cycle.

## Integration items (not done here — other owners / off-limits files)

1. **Queue context (`execution/queue_builder.py`)**: add `hmm_risk_on_probability` (the queue run's
   `macro_dto.hmm_risk_on_probability`, null when unavailable) to `CONTEXT_KEYS` /
   `build_decision_context`. The preflight already reads it, which makes a flip inside the NEUTRAL
   label detectable. Pin it in the queue-builder context tests.
2. **State snapshot (`main_orchestrator.py`, other agent)**: once `hmm_risk_on_probability` is
   written, the explainer's "last daemon cycle" line shows it with no change here. Separate finding:
   the snapshot's `sahm_rule` is `macro_raw.get("SAHMREALTIME", 0.0) or 0.0`, and `macro_raw` never has
   that key (see the note in `pipeline/advisory_inputs.py`), so it is always a fabricated 0.0, and
   `vix`/`yield_curve`/`high_yield_oas` use the same `or 0.0` pattern; `get_regime_status` displays
   them as real. The explainer does not read those snapshot fields.
3. **HMM as-of date**: `build_macro_dto()` drops the feature date (the fit log says e.g.
   "refit on 324 rows through 2026-11-13"). Exposing the last feature date on the DTO would let both
   tools show "HMM data through <date>" instead of only the computation time.

## MCP wrapper recommendations (`investyo_mcp_server.py`, not edited)

- Add `explain_regime(symbol: str | None = None)` that returns
  `execution.regime_explainer.explain(symbol=symbol)` as JSON (plus `render_text` for the markdown
  body). Read-only; no order code. It runs a FRED read and an HMM fit, so mark it slow.
- Change `get_regime_status` to label the HMM line "risk-on probability" (it already does) **and**
  add the risk-off value and the gate threshold, or point to `explain_regime`. Its snapshot-only read
  reports HMM "unavailable" today even when the live model has a value.
- Grant `rh-strategy-analyst` / `rh-risk-manager` the new tool if they should cite it (agent files are
  off-limits here).

## Agent procedure recommendations (`.claude/agents/*`, not edited)

- **rh-risk-manager**: run `python -m execution.regime_explainer --json` before the preflight and
  save it next to `preflight.json`; when a BUY is vetoed with a `regime_*` code, quote the
  explainer's arithmetic line and the `limits.hmm_risk_on_probability_now` / `regime_error` values
  rather than paraphrasing. Treat `regime_unavailable` / `regime_flip_unverifiable` as data gaps to
  report, never as reasons to retry with a different number.
- **rh-strategy-analyst**: cite `context.regime` and the explainer's live regime when they differ;
  never restate an advisory `p=` as a risk-off probability.
- **rh-reviewer**: count `regime_*` vetoes separately in the daily review once the setting is on, so
  the operator can see how many BUYs the re-check removed and whether those names later rose or fell.
- **Turning it on** is the operator's call (typed confirmation; a `DANGEROUS_KEYS` member):
  `runtime_flags_writer.write_override("AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED", True)` or the
  settings editor. No daemon restart is needed; each preflight run reads it.

## Files

- New: `execution/regime_explainer.py`, `tests/test_regime_explainer.py`,
  `tests/test_agentic_preflight_regime_check.py`, the three `.claude/agent_tools_regime_explainer_and_preflight_check_*.md`.
- Changed: `execution/agentic_preflight.py`, `settings.py`, `settings_keysets.py`, `shared/env_io.py`,
  `.env.example`, `engine/advisory.py` (wording), `tests/test_pipeline_smoke.py` (guarded-file list),
  `docs/architecture/execution.md`, `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`, `docs/HOW_TO_GUIDE.md`,
  regenerated `docs/settings_liveness.json`, `docs/settings_field_census.{json,md}`.
- Not touched (per instructions): `CLAUDE.md`, `AGENTS.md`, `docs/architecture/testing.md`,
  `investyo_mcp_server.py`, `.claude/agents/*`, `execution/agentic_cycle.py`, `main_orchestrator.py`,
  `conftest.py`.
