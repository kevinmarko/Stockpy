# Signal: `regime_multiplier`

**File:** `signals/regime_multiplier.py`  
**Default weight:** 0.0 (intentionally zero — this module does NOT contribute to the score)  
**Score range:** Always 0.0  
**Regime gate:** Always active  
**Special role:** HMM Kelly-size scalar — affects position sizing only, not signal direction  
**Pilot:** None — a Pilot's holdings come from strictly-positive blended scores
(`pilots/scoring.py`); a module whose `SIGNAL_WEIGHTS` weight is `0.0` is structurally
un-backoutable and can never produce a nonzero score for any Pilot, including one that
weighted only this module.

---

## Rationale

This module has an unusual architecture: it is a `SignalModule` with a weight of exactly
0.0 and a `compute()` method that always returns `score=0.0`. It contributes nothing to
the `SignalAggregator`'s weighted-sum `final_score`.

Its sole purpose is to carry the **HMM regime probability** through the signal pipeline
as a **position-sizing multiplier** — specifically, the `hmm_risk_on_probability` from
`regime/hmm_regime.py`'s Gaussian HMM second opinion. It is accessible via the `outputs`
dict returned by `SignalAggregator.aggregate()`, which `StrategyEngine.evaluate_security()`
reads to scale the Kelly Target:

```python
hmm_confidence = outputs['regime_multiplier'].confidence   # ∈ [0, 1]; default 1.0
kelly_target   = base_kelly * hmm_confidence * meta_label_composite
```

The design keeps the HMM multiplier in the signal pipeline (where it is visible in the
audit trail, logged, and testable) without allowing it to directionally influence the
final score (which would create a double-counting problem with `macro_regime`).

---

## HMM Background

The 3-state Gaussian Hidden Markov Model in `regime/hmm_regime.py` (Hamilton, 1989)
takes 4 features:

1. SPY daily return
2. 20-day realized volatility
3. VIX level
4. 10y−2y yield curve spread

State identification uses `identify_states_by_vol()`: the state with the lowest fitted
variance is labelled "bull", middle is "sideways", highest is "bear". The probability
of being in a bull or sideways state is summed as `risk_on_probability`.

**One-way gate:** The HMM can only pull signals down, never push them up. It can degrade
RISK ON → NEUTRAL (when `hmm_risk_on_probability < 0.30`), and trigger the kill switch
at lower thresholds in RECESSION (when `risk_off > 0.70`), but a bearish rules-based
regime is never upgraded by the HMM.

---

## Signal (Non-)Logic

```python
def compute(self, row: pd.Series, context: SignalContext) -> SignalOutput:
    # Always returns 0.0 — this module ONLY carries the HMM multiplier
    hmm_proba = (context.macro.hmm_risk_on_probability
                 if context.macro.hmm_risk_on_probability is not None
                 else float("nan"))   # NaN = unmeasured -> new entries sized at 0 (2026-11)
    return SignalOutput(
        score=0.0,           # NEVER contributes to final_score
        confidence=hmm_proba,# This is what StrategyEngine reads
        explanation=f"HMM risk-on: {hmm_proba:.2f} (Kelly scalar)"
    )
```

The `confidence` field is repurposed as the Kelly scaling factor. Its value:
- **NaN:** HMM unavailable (or calibrated labels ambiguous): new entries are sized at 0 (`sizing/position_sizer.py`; operator decision 2026-11, a missing HMM opinion is not a "yes").
- **1.0:** HMM strongly agrees with RISK ON.
- **0.30–0.99:** HMM partially agrees; position sizes scaled proportionally.
- **< 0.30:** HMM strongly disagrees with RISK ON; rules-based regime may be downgraded.

---

## Calibrated measure (`HMM_REGIME_CALIBRATION_ENABLED`, default off)

The module itself is unchanged. It still passes through whatever
`MacroEconomicDTO.hmm_risk_on_probability` holds. With the flag on, that value is the calibrated
measure computed in `macro_engine.py`:
`1 - (HMM_SIDEWAYS_RISK_WEIGHT * P(sideways) + P(bear))`, from mean-labelled states and tempered,
k-session-averaged filtered posteriors. The multiplier then reads about **1.0 in a bull state**,
about **1 - w in a sideways state** (0.5 at the default `w = 0.5`) and about **0 in a bear state**,
instead of the raw P(bull), which reads about 0 in a calm sideways market. Ambiguous labels give
`None`, so the multiplier is NaN and new entries are sized at 0. The same value drives the risk
gate, the RISK ON downgrade and the kill-switch agreement. Details:
`docs/regime_model_tuning_guide.md` ("Calibrated regime measure (opt-in)").

## Backtest Validation

> **TODO (PR C, 2026-11-20): numbers pending the real runs.** Nothing below is a result yet.
> Fill this in from the `paper_rules_*` runs listed in
> `.claude/regime_adaptive_pr_c_pit_validation_task.md`, and mirror it in
> `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

This module has no backtest of its own (it carries a probability, it is not an alpha signal). It is
validated through the `main_pipeline` paper-rules replay (`validation/paper_rules_replay.py`,
`docs/architecture/validation-and-signals.md`), which uses the point-in-time HMM series
(`validation/pit_hmm_regime.py`) as the multiplier, the risk-gate input and the kill-switch
agreement input:

| Variant | Registry id | Rules |
|---|---|---|
| V0 | `paper_rules_v0_hmm_raw` | raw P(bull) multiplier + gate (today) |
| V1 | `paper_rules_v1_hmm_calibrated` | calibrated measure, (T, k) chosen on pre-2025 calibration |
| V2 | `paper_rules_v2_caps` | V1 + 3 entries/day + 2 positions/sector |
| V3 | `paper_rules_v3_caps_stop` | V2 + 2.5 x ATR14 stop, 5-day cooldown |
| V3R | `paper_rules_v3r_raw_caps_stop` | V0 (raw HMM) + the same caps and stop: PR B's controls without the calibration flag |
| V0X | `paper_rules_v0x_hmm_raw_runup` | V0 + skip a BUY whose 20-day run-up is above 0.10 (pre-registered 2026-11-20) |
| V3RX | `paper_rules_v3rx_raw_caps_stop_runup` | V3R + the same run-up filter (pre-registered 2026-11-20) |
| N | `paper_rules_naive_sma200_vix` | SPY > SMA200 and VIX < 25, multiplier 1.0 |
| NONE | `paper_rules_no_regime` | no regime input |
| family | `paper_rules_family` | all nine as trials (n_trials = 9) |

V0X and V3RX were added on 2026-11-20, before any `paper_rules_*` result existed, so they are still
pre-registered. They replay the live `PAPER_PIPELINE_MAX_RUNUP_20D` filter (default 0, off). The
run-up is the dashboard's `ROC_20` (`Close.shift(1) / Close.shift(21) - 1`) on the decision row,
from closes up to the day before. An equal value passes. A NaN or infinite run-up skips the BUY as
unavailable; it is never read as 0. The skips are counted as `skipped_runup` and
`skipped_runup_unavailable`. The ceiling 0.10 is a round convention fixed in advance. It was NOT
fitted to the 23 live trades in
`docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md`. The live earnings
blackout (`PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS`) is not replayed: there is no point-in-time
source of scheduled earnings dates back to 2005, so it stays unvalidated here.

Read before citing any number:
- **Authority.** Cite `paper_rules_family` (PBO/DSR across the nine, n_trials = 9) and the
  diagnostics' `selection_and_dsr` (every variant's DSR with `effective_trials = 14`: nine variants
  plus the five calibration cells searched but not used).
- **Calibration test.** Read `calibration_test` first. If `passed` is false, V1/V2/V3 ran with the
  flag's shipped defaults (T = 1, k = 1, w = 0.5) and this section must say plainly that the
  calibrated risk score was NOT shown to be monotone with forward SPY drawdowns. A single-variant entry's `deployable` is NOT
  authoritative: its own DSR is single-trial.
- **Survivorship.** Today's capped S&P 500 slice replayed from 2005, long-only: absolute results
  are inflated, NONE the most; comparisons between variants are less affected.
- **Fidelity.** FRED inputs lagged one session (lag 0 / 2 sensitivity reported); scores rounded like
  live; heat and daily-loss blocks modelled; no Kelly path, no n/30 scale-in, no dividends on the
  ledger (prices are dividend-adjusted), daily-close stops. Full list: `FIDELITY_NOTES` in
  `validation/paper_rules_replay.py`. Harness `turnover` reads 0.0 (costs are per fill).

TODO after the real runs:
- PBO, DSR, net Sharpe and MaxDD per variant, plus the family entry's PBO/DSR and the 14-trial DSRs.
- V1-V3 headline numbers from 2025-01-01 (out of sample for the calibration choice) next to the
  full period.
- The FRED-lag sensitivity (V0 and N at lag 0 / 1 / 2).
- V1's whole calibration grid and `calibration_test` (passed, or failed with V1/V2/V3 on the shipped
  defaults T = 1, k = 1, w = 0.5).
- V3R vs V0 (PR B's caps and stop alone) and V3 vs V2 (the stop on top of the calibrated caps).
- V0X vs V0 and V3RX vs V3R (the run-up filter alone, and on top of the caps and stop), with each
  variant's `skipped_runup` / `skipped_runup_unavailable` counts.
- Deltas against V0: exposure, entries per day, regime flips per year, relabel rate, labels_ambiguous
  rate; and the 2018Q4, 2020-02..06, 2022 and 2025 windows (state coverage).
- Verdict: if the HMM variants do not beat N, say so and recommend N or no veto. If every variant
  fails the gate, record an honest FAIL.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| HMM fails to fit (insufficient SPY history) | `hmm_risk_on_probability = None`; module sets `confidence = NaN` (unmeasured). New entries are sized at 0; exits/holds are unaffected. |
| `hmm_risk_on_probability = 0.0` (extreme risk-off) | Kelly Target multiplied by 0 → zero position size for this ticker in this cycle. The advisory signal (BUY/HOLD) is unchanged — only sizing is affected. |
| Weight accidentally set to non-zero | If `settings.SIGNAL_WEIGHTS["regime_multiplier"]` is accidentally set to a positive value, the module would contribute up to `0.0 × weight = 0.0` pts (since `score` is always 0.0) — the zero score structurally prevents any contribution regardless of weight. The `tests/test_regime_multiplier.py` test confirms `score=0.0` even with an artificially large weight. |

---

## Testing

The key test: even with `weight = 999.0`, the aggregator contribution is exactly `0.0`:

```python
# from tests/test_regime_multiplier.py
def test_zero_contribution_regardless_of_weight():
    aggregator = SignalAggregator(weights={"regime_multiplier": 999.0})
    result = aggregator.aggregate(row, context)
    assert result.final_score == pytest.approx(0.0)
    assert result.outputs["regime_multiplier"].score == 0.0
```

This structural guarantee is more robust than a documentation note.
