# Bear-regime size-down: walkthrough

Operator request (2026-11-23): "we have to be able to find opportunities in the bear market."
Choices: **size down, don't block**; scope **paper pipeline + agentic review**.
Plan: `.claude/bear_regime_size_down_implementation_plan.md`.

## The problem: five gates stacked on one bear reading

On 2026-11-23 the market read VIX 35.9 and HMM risk-on 0.015. Every new long was stopped,
often by several gates at once:

| # | Gate | Effect before |
|---|---|---|
| A | `StrategyEngine` kill-switch override (VIX > 30) | every pipeline BUY → HOLD, **even though `MACRO_REGIME_GATE_ENABLED=false`** on the Mac, the flag documented to control it |
| B | `PreTradeRiskGate.hmm_regime_check` | paper orders + queue intents blocked (risk-off 0.985 > 0.80) |
| C | regime sizing multiplier = raw risk-on | any BUY that got through was sized ×0.015 ≈ nothing |
| D | advisory soft gate −25 | Robinhood-queue candidates pushed below the 55 BUY line |
| E | agentic preflight `REGIME_RISK_OFF` | every agentic BUY vetoed again |

## What changed

One mode switch, `HMM_REGIME_GATE_MODE` (`size_down` default | `block`), plus two tunables.

- **C** `signals/regime_multiplier.py::bear_sizing_multiplier(p)`: `max(HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25, p)`
  in size_down; raw `p` in block; NaN stays NaN (no HMM → no new entry). It is the only formula:
  StrategyEngine's Kelly path, the paper cold-start probe (reads `Regime_Multiplier`) and the
  advisory engine all use it.
- **B** `hmm_regime_check` passes in size_down with an auditable reason
  (`size-down mode: HMM risk-off=… > 0.80 — sized by regime multiplier (floor 0.25)`);
  `gate_digest` still parses only the block wording.
- **A** `strategy_engine._kill_switch_forces_hold(macro)`: the HOLD override now applies only when
  `MACRO_REGIME_GATE_ENABLED` is on, or macro data is unavailable, or the regime is RECESSION /
  CREDIT EVENT (or unreadable). This is a bug fix independent of the mode.
- **D** `engine/advisory.py`: penalty = `ADVISORY_MACRO_SCORE_PENALTY` (10) in size_down, 25 in block;
  a bear BUY's `suggested_position_pct` is multiplied by the same floored factor, with a rationale note.
  The RECESSION/CREDIT EVENT hard gate and the sector veto are untouched.
- **E** `execution/agentic_preflight.py`: no `REGIME_RISK_OFF` in size_down; stale / unavailable /
  age-unknown / flipped-regime vetoes remain. `limits.hmm_regime_gate_mode` records the mode.
- `scripts/preflight_check.py` warns (does not fail) when size_down meets `ROBINHOOD_EXECUTION_MODE=live`.

Unchanged: kill switch, macro hard gate, `data_unavailable` fail-closed paths, stress gate,
notional caps, exits / RISK REDUCE, `ROBINHOOD_EXECUTION_MODE=review`.

## What-if on the live Mac snapshot (2026-11-23 18:31 UTC, before deploy)

Pipeline scores (StrategyEngine thresholds: ≥ 75 STRONG BUY, 55–74 BUY):

| Symbol | Score | Before | After |
|---|---|---|---|
| MFIN | 76 | HOLD (kill switch) | STRONG BUY or BUY (Aroon chop filter) |
| AM | 73 | HOLD | BUY |
| SHEL | 69 | HOLD | BUY |
| WTM | 59 | HOLD | BUY |
| DPZ | 58 | HOLD | BUY |

Sizing: Kelly Target is 0 (cold start), so the paper probe sizes them:
`PAPER_PIPELINE_PROBE_WEIGHT (0.01) × min(regime multiplier, 1)` = 0.01 × 0.25 = **0.25 % of paper equity
each** (was 0.01 × 0.015 = 0.015 %). Each still passes through every other risk-gate check, and
paper orders fill only in regular US hours.

Advisory (Robinhood queue) scores after the −25 penalty were MFIN 61, DPZ 43, AM 38, SHEL 34, WTM 24.
With −10 they become MFIN 76, DPZ 58, AM 53, SHEL 49, WTM 39: MFIN and DPZ clear the 55 BUY line,
at a quarter of their Kelly size.

## Defaults that changed on `git pull`

- bear-regime BUYs trade at ≥ 25 % of normal size instead of being blocked / sized ~0;
- advisory VIX/Sahm penalty 25 → 10;
- StrategyEngine follows `MACRO_REGIME_GATE_ENABLED=false`.

These are `main_pipeline` paper trades and count toward the feature-freeze total.
No real money moves (Robinhood stays in `review`).

## Rollback

`HMM_REGIME_GATE_MODE=block` (Settings, typed confirmation; runtime flags store). The daemon re-reads
the store each wake; no restart. RUNBOOK §3.6.

## Verification

- `tests/test_bear_regime_size_down.py` (48 tests) + 1475 targeted tests across risk gate, preflight,
  regime multiplier, strategy engine, advisory, position sizer, kill switch, macro, gate digest,
  settings census/liveness, help content, docs sync.
- Mutation checks: removing the floor (7 failures), disabling the risk-gate branch (1), flipping the
  default to block (1).
- `make local-ci --profile pr`: see the PR.
