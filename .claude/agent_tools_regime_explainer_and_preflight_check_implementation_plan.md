# Agent tools: regime explainer + agentic preflight regime check — implementation plan

Branch: `agent-tools-regime-explainer-and-preflight-check`. Operator-approved in chat (2026-11-16),
including the new preflight veto under the feature freeze. Motivation:
`docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md` (PR #1166) — pipeline
losses came from batches of BUYs placed on HMM risk-on readings the model abandoned within a day.
The daemon's `PreTradeRiskGate.hmm_regime_check` only runs when the queue is built (~hourly), and
the agentic preflight (`execution/agentic_preflight.py`) has no regime check at all.

## Where the live HMM value comes from

`get_regime_status` (MCP) only reads `state_snapshot.json`, whose `hmm_risk_on_probability` is
currently null (another agent is fixing the snapshot writer; this work does not depend on it).
The daemon computes the value in `pipeline/production_steps.py::MacroStep` via
`MacroEngine.compute_hmm_risk_on_probability`. The same primitives, packaged with the FRED read,
the Sahm reading and the `data_unavailable` flag, are in
`pipeline/advisory_inputs.py::build_macro_dto()` (process-cached `MacroEngine`, SPY bars through
`HistoricalStore`). Both new pieces call `build_macro_dto()`; no new HMM, regime or kill-switch
math is written. Disclosed limit: a fresh process fits the HMM fresh, while the daemon's warm
detector refits at most every `HMM_RETRAIN_FREQ_DAYS`, so the two numbers can differ.

## Piece 1 — `execution/regime_explainer.py` (observability, read-only)

`python -m execution.regime_explainer [--symbol X] [--json]`. One report with:

- HMM risk-on probability, risk-off = 1 − p, dominant state label, `computed_at`, source.
- Risk gate: `HMM_RISK_OFF_BLOCK_THRESHOLD`, the arithmetic (`risk-off 0.998 = 1 − 0.002 > 0.80`),
  and the verdict of the real `PreTradeRiskGate(side_effects=False).hmm_regime_check` on a probe
  BUY. States that the daemon's gate *skips* (passes) when the probability is unavailable.
- The regime label (`market_regime`, `_rules_based_regime`) and whether the HMM downgrade
  (RISK ON → NEUTRAL below `HMM_RISK_ON_DOWNGRADE_THRESHOLD`) fired.
- Sizing: the regime multiplier from `signals/regime_multiplier.py::RegimeMultiplierSignal`
  (1.0 when the HMM is unavailable or the module is in `DISABLED_SIGNAL_MODULES`), and where it
  applies — StrategyEngine's Kelly Target (`sizing/position_sizer.py::size_position`, paper
  `BrokerExecutionStep`), **not** the Robinhood queue's BUY dollars, which come from
  `engine/advisory.py`'s own Kelly (`suggested_position_pct`).
- Macro kill switch: `MacroEconomicDTO.killSwitch`, its inputs (VIX, Sahm, 10y−2y, HY OAS; all
  reported unavailable when `data_unavailable`), `MACRO_REGIME_GATE_ENABLED`, and the real
  `macro_kill_switch_check` verdict. Global kill switch state.
- The new preflight check's setting, threshold and what it would do now.
- The last daemon cycle's snapshot values (timestamp, regime, HMM p) when present — unavailable
  otherwise.
- `--symbol X`: every queued intent for X (side, target notional, gate verdict and reasons,
  `allow_place`, decision-time `context.regime`, `sizing_binding_constraint`), the preflight
  verdict for this queue if one was written, the snapshot's `regime_multiplier` /
  `kelly_target_pre_regime` / `kelly_target_post_regime`, and a plain-English line on how it was
  scaled or blocked.
- A wording note: advisory rationale `p=` was always the **risk-on** probability.

Every unavailable value is `null` / "unavailable", never 0 (CONSTRAINT #4). Never raises; exit 0.

Wording fix: `engine/advisory.py` verbose `[A] Regime context` says `risk-on p=0.00` in all
three branches (was a bare `p=`, which read as risk-off after "risk-off pressure"). The substrings
the Gravity audit checks ("strongly confirms", "risk-off") are kept. `docs/HOW_TO_GUIDE.md`'s
example line is updated.

## Piece 2 — preflight regime check (new veto, BUY-only)

- New setting `AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED: bool = False` (default-value policy: new
  trading-behavior settings default to today's behavior). Added to `SAFETY_CRITICAL_KEY_REASONS`
  (→ `DANGEROUS_KEYS`; it is a BUY veto like `MACRO_REGIME_GATE_ENABLED`) and to
  `shared/env_io.py::ALLOWED_KEYS` (non-secret). Threshold reuses `HMM_RISK_OFF_BLOCK_THRESHOLD`;
  the flip threshold reuses `HMM_RISK_ON_DOWNGRADE_THRESHOLD`.
- Pure function: new `RegimeNow` dataclass and `preflight(..., regime_now=None,
  hmm_risk_off_block_threshold=None, hmm_flip_threshold=None)`. `regime_now=None` = check off
  (existing callers and tests unchanged). When passed, for every BUY:
  - `regime_unavailable` — current risk-on p is None, or a threshold is missing (fail closed).
  - `regime_risk_off` — `1 − p > HMM_RISK_OFF_BLOCK_THRESHOLD` (same strict `>` as the gate).
  - `regime_flipped_risk_off` — the regime label worsened since the intent was queued
    (`context.regime` vs the live `market_regime`, ranked RISK ON < NEUTRAL < CREDIT EVENT <
    RECESSION), or, when the context carries a decision-time `hmm_risk_on_probability` (not written
    by the queue today — integration item), p crossed below the downgrade threshold.
  - `regime_flip_unverifiable` — decision-time regime missing/unknown, or the live label is
    unavailable (macro `data_unavailable`): fail closed.
  - SELLs are never vetoed by any of these.
- `limits` gains `regime_check_enabled`, `hmm_risk_on_probability_now`, `hmm_risk_off_now`,
  `hmm_risk_off_block_threshold`, `hmm_flip_threshold`, `market_regime_now`, `regime_as_of`,
  `regime_source`, `regime_error`.
- CLI `main()`: when the setting is on, calls the explainer's live reader; any failure becomes
  `RegimeNow(None, ...)` → every BUY vetoed `regime_unavailable`. Off → no read, no change.

## Tests

- `tests/test_agentic_preflight_regime_check.py`: disabled = unchanged report; enabled pass;
  risk-off veto (boundary equal passes, like the gate); unavailable → veto; threshold missing →
  veto; label flip veto; probability flip veto (context key); decision regime missing → veto;
  live label unavailable → veto; SELL passthrough in every case; CLI on/off with the reader stubbed
  and with the reader raising.
- `tests/test_regime_explainer.py`: with an injected DTO — arithmetic text, blocked/unblocked,
  unavailable HMM reported as null (never 0) and the gate's skip disclosed, `data_unavailable`
  hides macro inputs, multiplier 1.0 when disabled, symbol view from a temp queue/preflight/snapshot,
  reader failure, CLI `--json` round trip.
- Existing: `tests/test_agentic_preflight.py`, `tests/test_risk_gate*.py`, settings / census /
  liveness / keysets / runtime-flags / env_io tests, `tests/test_advisory.py`.

## Documentation step

- `docs/architecture/execution.md` (preflight check + explainer), `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`
  (guardrail table row), `docs/HOW_TO_GUIDE.md` (example wording), `.env.example` (new key).
- Regenerate `docs/settings_liveness.json` and `docs/settings_field_census.{json,md}` with the
  `--write` scripts.
- Not edited (other owners): `CLAUDE.md`/`AGENTS.md`, `docs/architecture/testing.md`,
  `investyo_mcp_server.py`, `.claude/agents/*`, `execution/agentic_cycle.py`, `main_orchestrator.py`,
  `conftest.py`. MCP-wrapper and agent-procedure recommendations go in the walkthrough.
- Task tracker and walkthrough: `.claude/agent_tools_regime_explainer_and_preflight_check_{task,walkthrough}.md`.
