# Bear-regime "size down, don't block": implementation plan

## Context
The operator (2026-11-23): "we have to be able to find opportunities in the bear market". Their choices:
- **Size down, don't block.**
- Applies to the **paper pipeline and the agentic review**.

Today (VIX 35.9, HMM risk-on 0.015) every new BUY is stopped by one of these gates:

| # | Gate | Where | Effect today |
|---|---|---|---|
| A | `macro.killSwitch` (VIX > 30 or Sahm ≥ 0.5) forces BUY → HOLD | `strategy_engine.py:562` | All pipeline BUYs become HOLD (e.g. MFIN score 76). It ignores `MACRO_REGIME_GATE_ENABLED=false`, which the Mac has set, although that flag's own docs say it controls this veto. |
| B | `PreTradeRiskGate.hmm_regime_check` blocks longs when risk-off > 0.80 | `execution/risk_gate.py:658` | Paper orders and queue intents are blocked (`gate_blocked`). |
| C | Regime sizing multiplier = HMM risk-on probability, used raw | `signals/regime_multiplier.py` → `sizing/position_sizer.py`, `main_orchestrator._probe_weight_for_row` | Any BUY that gets through is sized ×0.015, which is effectively zero. |
| D | Advisory VIX soft gate: score −25 | `engine/advisory.py` CONFIG `macro_score_penalty` | Advisory BUYs (the Robinhood queue) are suppressed: top names fall from 76/73/69 to below 55. |
| E | Agentic preflight `REGIME_RISK_OFF` | `execution/agentic_preflight.py::regime_level_reasons` | Every agentic BUY is vetoed again. |

The goal is that in a bear regime, BUYs with good scores go through at a **reduced size**, and the true crisis and fail-closed protections stay.

## Design
Everything is driven by one new mode setting. In `block` mode, every gate behaves exactly as it does today.

### New settings (`settings.py`, with help text)
- **`HMM_REGIME_GATE_MODE`**: `Literal["size_down", "block"]`, default `"size_down"`.
  - Operator-approved, per the feature-ships-on policy.
  - Added to `DANGEROUS_KEYS`, and to `shared/env_io.ALLOWED_KEYS` so it can be written from the GUI.
- **`HMM_BEAR_MIN_SIZE_MULTIPLIER`**: float, default `0.25`, range [0, 1].
  - The floor under the regime sizing multiplier in `size_down` mode.
- **`ADVISORY_MACRO_SCORE_PENALTY`**: int, default `10` (was the constant 25).
  - Points subtracted under the VIX/Sahm soft gate.
  - In `block` mode, the old 25 is used no matter what this is set to.

### Changes
1. **C, sizing floor** (`signals/regime_multiplier.py`)
   - In `size_down` mode: multiplier = `max(HMM_BEAR_MIN_SIZE_MULTIPLIER, p)` when `p` is finite. NaN stays NaN, so a new entry is sized 0 (fail closed, unchanged).
   - This is the single source, so it covers both the StrategyEngine Kelly path and the paper cold-start probe.
   - The explanation string states that the floor applied.
2. **B, risk gate** (`hmm_regime_check`)
   - In `size_down` mode it **passes**, with reason `"size-down mode: HMM risk-off=0.985 > 0.80 — sized by regime multiplier (floor 0.25)"`.
   - The check stays in the result list for audit.
   - When HMM is unavailable, behavior is unchanged.
3. **A, StrategyEngine kill-switch override**
   - The HOLD override now applies only when `MACRO_REGIME_GATE_ENABLED` is true, **or** `macro.data_unavailable` (fail closed), **or** the rules-based regime is `RECESSION`/`CREDIT EVENT`.
   - This makes the code follow the flag's documented meaning. It also lines it up with the risk gate's `macro_kill_switch_check`, which already respects the flag.
   - The default (flag on) is unchanged, so this only changes behavior where the operator turned the flag off.
4. **D, advisory** (`engine/advisory.py`)
   - The soft-gate penalty reads `ADVISORY_MACRO_SCORE_PENALTY` (rationale text uses the live value, not "−25").
   - In `size_down` mode, when HMM risk-off > `HMM_RISK_OFF_BLOCK_THRESHOLD`, a BUY's `suggested_position_pct` is multiplied by `max(floor, p)`, the same multiplier as in 1, computed through one shared helper. The rationale says so.
   - The **hard gate (RECESSION/CREDIT EVENT → HOLD) and the sector veto stay** as they are.
5. **E, agentic preflight**
   - In `size_down` mode, `regime_level_reasons` does not add `REGIME_RISK_OFF`.
   - It still vetoes on `REGIME_UNAVAILABLE`, `REGIME_DATA_STALE`, `REGIME_DATA_AGE_UNKNOWN`, and on the flip checks (regime worsened since the intent was queued, or unverifiable).
   - The burn-in will then run real review-mode cycles instead of rehearsals. Rehearsal mode stays and becomes mostly dormant.
6. **Shared helper** (`signals/regime_multiplier.py::bear_sizing_multiplier(p, settings) -> float`)
   - Used by 1 and 4, so there is no second formula.
7. **Go-live guard** (`scripts/preflight_check.py`)
   - Adds a **warning** row when `HMM_REGIME_GATE_MODE=size_down` while `ROBINHOOD_EXECUTION_MODE=live`. It states that bear-regime BUYs will reach the phone at reduced size.
   - Not a failure, because this is the operator's choice. It is disclosed.

### Not changed
- The kill switch: `execution/kill_switch.py`.
- The macro hard gate (RECESSION / CREDIT EVENT).
- The `data_unavailable` fail-closed paths.
- The stress-scenario gate.
- The notional caps.
- `ROBINHOOD_EXECUTION_MODE`, which stays at `review`, so no real orders.
- Exits and RISK REDUCE.

## Tests (new: `tests/test_bear_regime_size_down.py`)
- **Multiplier:** floor applies in `size_down` mode, raw value in `block` mode, NaN stays NaN, a value above the floor is unchanged.
- **Risk gate:** `size_down` passes with the reason text, `block` blocks as before, a sell is skipped, HMM unavailable is unchanged.
- **StrategyEngine:**
  - flag off + VIX 35 → BUY kept;
  - flag on → HOLD;
  - `data_unavailable` → HOLD;
  - RECESSION → HOLD.
- **Advisory:**
  - the penalty reads the setting;
  - a `block` mode penalty of 25 still holds;
  - a bear BUY is sized ×floor;
  - a non-bear BUY's size is unchanged;
  - the hard gate still produces HOLD.
- **Preflight:**
  - `size_down` gives no `REGIME_RISK_OFF`, but STALE / UNAVAILABLE / FLIPPED still veto;
  - `block` behaves as before.
- **Paper probe:** a regime multiplier of 0.015 under `size_down` gives a probe of `base × 0.25`.
- **Mutation check:** set the mode default to `block` and confirm the size-down tests fail.

Existing suites to keep green:
- `tests/test_risk_gate*.py`, `tests/test_strategy_engine*.py`
- `tests/test_advisory*.py`, `tests/test_agentic_*.py`
- `tests/test_regime_multiplier*.py`, `tests/test_position_sizer*.py`
- `tests/test_measure_settings_census.py`, `tests/test_settings_liveness.py`. Regenerate the census and liveness artifacts.
- `tests/test_help_content.py`

## Docs
- `docs/architecture/execution.md` (risk gate)
- `docs/architecture/signal-engines.md` (StrategyEngine override, sizing)
- `docs/signals/regime_multiplier.md`
- `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md` (preflight guardrail row)
- `docs/RUNBOOK.md` (how to switch back to `block`)
- `docs/HOW_TO_GUIDE.md` and webapp help: the "−25pt" text becomes the live value, read through `/thresholds` if the help shows it.
- `.claude/bear_regime_size_down_{implementation_plan,task,walkthrough}.md`
- No CLAUDE.md rule changes.

## PR notes (defaults changed)
- Paper behavior changes on pull:
  - bear-regime BUYs now trade at ≥25% of normal size;
  - the advisory VIX penalty goes from 25 to 10;
  - the StrategyEngine follows `MACRO_REGIME_GATE_ENABLED=false`.
- These paper trades **count toward the feature-freeze total**, which is the operator's call and is stated in the PR.
- Real money: none (Robinhood stays in review mode).
- Rollback: `HMM_REGIME_GATE_MODE=block` in the runtime flags store. No restart needed for preflight; the daemon picks it up on its next flags refresh.

## Verification
1. Targeted suites, then `scripts/local_ci.py --profile pr`. Paste its table into the PR.
2. Before deploying, compute a what-if on the Mac against the current snapshot: how many names would become BUY under the new rules, and at what sizes. Report this to the operator.
3. Deploy: show the sha and the diff of sensitive paths, `git pull --ff-only`, restart, then wait for the next cycle. Check:
   - `state_snapshot.json` shows BUY / STRONG BUY actions, with `regime_multiplier` 0.25;
   - the risk log shows `hmm_regime` passing with "size-down mode";
   - paper orders appear in regular hours, or the next morning;
   - the queue has BUY intents that are not `gate_blocked`;
   - the next agentic cycle reaches preflight with no `regime_risk_off`.
