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

### Bear-regime size-down floor (operator, 2026-11-23)

With `settings.HMM_REGIME_GATE_MODE == "size_down"` (the default) a finite multiplier is
floored at `settings.HMM_BEAR_MIN_SIZE_MULTIPLIER` (default `0.25`):
`confidence = max(floor, p)`. Before this, a bear reading such as risk-on `0.015` sized a
new entry at ×0.015, which rounds to nothing, so the platform could not take any long
in a bear market. Now a BUY that clears every other gate trades at a quarter of its
normal size (or more, when `p` is above the floor). The explanation string says
`(bear-regime size-down floor)` when the floor applied.

- **NaN stays NaN** in both modes: no HMM reading still means no new entry (fail closed).
- `signals/regime_multiplier.py::bear_sizing_multiplier(p, cfg)` is the one formula;
  `engine/advisory.py` (the Robinhood queue's sizing) calls it too, and the paper
  cold-start probe (`main_orchestrator._probe_weight_for_row`) reads this module's
  `Regime_Multiplier` column, so all three sizing paths agree.
- `HMM_REGIME_GATE_MODE=block` restores the raw probability (and the risk gate's
  `hmm_regime` block, the −25 advisory penalty and the preflight `REGIME_RISK_OFF` veto).

---

## Calibrated measure (`HMM_REGIME_CALIBRATION_ENABLED`, default on since 2026-11-21)

The module itself is unchanged. It still passes through whatever
`MacroEconomicDTO.hmm_risk_on_probability` holds. With the flag on, that value is the calibrated
measure computed in `macro_engine.py`:
`1 - (HMM_SIDEWAYS_RISK_WEIGHT * P(sideways) + P(bear))`, from mean-labelled states and tempered,
k-session-averaged filtered posteriors. The multiplier then reads about **1.0 in a bull state**,
about **1 - w in a sideways state** (0.5 at the default `w = 0.5`) and about **0 in a bear state**,
instead of the raw P(bull), which reads about 0 in a calm sideways market. Ambiguous labels give
`None`, so the multiplier is NaN and new entries are sized at 0. The same value drives the risk
gate, the RISK ON downgrade and the kill-switch agreement. With the flag on, `state_snapshot.json`
also publishes the raw P(bull) as `hmm_raw_risk_on_probability` (`null` when unavailable, never
0.0) and the calibrated session date as `hmm_data_as_of`; with it off neither key is written.
These are reporting-only: nothing sizes or gates on the raw value. Details:
`docs/regime_model_tuning_guide.md` ("Calibrated regime measure").

**Saturation fix (2026-11-23).** At the old default T = 1 the calibrated value was saturated (one
state above 99.9%) on 90% of days in a 2024-11..2026-11 walk-forward, and read risk-on 0.0 live on
2026-11-23, so this multiplier sized every new entry at 0. `HMM_CALIBRATION_TEMPERATURE` went to 64
(and back to 20 on 2026-11-25, the validated V3X cell; see the next note) and the new `HMM_CALIBRATION_TRANSITION_FLOOR` (0.03) mixes the transition matrix toward uniform.
Saturation fell to 1.1% of days. Live on 2026-11-23 (data as of the 11-20 sell-off, VIX 35.9) the
reading is risk-on 0.0145 (P(bear) 0.985): not saturated, and still a near-zero multiplier, which
fits a 9% drawdown. The value ranks forward stress but is not a calibrated probability.
Rollback: T = 1, floor = 0. See the tuning guide's "Saturation fix" section.

## Backtest Validation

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
| V3X | `paper_rules_v3x_caps_stop_runup` | V3 + the same 0.10 run-up filter: **the live defaults since #1249** (added 2026-11-21, after every published result; **replayed 2026-11-21: FAIL**. Harness entry Sharpe 0.326, 1-trial DSR 0.919. Full-sample replay Sharpe 0.107. Preflight judges the full-sample Sharpe and the 15-trial DSR. See Results.) |
| V3R | `paper_rules_v3r_raw_caps_stop` | V0 (raw HMM) + the same caps and stop: PR B's controls without the calibration flag |
| V0X | `paper_rules_v0x_hmm_raw_runup` | V0 + skip a BUY whose 20-day run-up is above 0.10 (added 2026-11-20, after the 7-variant result) |
| V3RX | `paper_rules_v3rx_raw_caps_stop_runup` | V3R + the same run-up filter (added 2026-11-20, after the 7-variant result) |
| N | `paper_rules_naive_sma200_vix` | SPY > SMA200 and VIX < 25, multiplier 1.0 |
| NONE | `paper_rules_no_regime` | no regime input |
| family | `paper_rules_family` | all ten as trials (n_trials = 10; the published 2026-11-20 run had seven, the 2026-11-21 re-run nine) |

V0X and V3RX were added on 2026-11-20, after the 7-variant result below was published, so they are
not strictly pre-registered (see the post-result addendum under Results). V3X was added on 2026-11-21 for
a different reason: since #1249 the live defaults (calibrated HMM + caps + stop + run-up filter)
matched no variant, so preflight's validation owner had nothing to judge. It is V3 plus the same
pre-declared 0.10 ceiling, chosen because it is what trades, not for how it performed; it is not
pre-registered either, and it counts as one more trial. They replay the live `PAPER_PIPELINE_MAX_RUNUP_20D` filter (default 0.10 since 2026-11-21). The
run-up is the dashboard's `ROC_20` (`Close.shift(1) / Close.shift(21) - 1`) on the decision row,
from closes up to the day before. An equal value passes. A NaN or infinite run-up skips the BUY as
unavailable; it is never read as 0. The skips are counted as `skipped_runup` and
`skipped_runup_unavailable`. The ceiling 0.10 is a round convention fixed in advance. It was NOT
fitted to the 23 live trades in
`docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md`. The live earnings
blackout (`PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS`) is not replayed: there is no point-in-time
source of scheduled earnings dates back to 2005, so it stays unvalidated here.

Read before citing any number:
- **Authority.** Cite `paper_rules_family` (PBO/DSR across the ten, n_trials = 10) and the
  diagnostics' `selection_and_dsr` (every variant's DSR with `effective_trials = 15`: ten variants
  plus the five calibration cells searched but not used). Numbers published with 9 trials / 14
  effective trials are superseded by the next family run.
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

### Results (2026-11-20 real run)

**Run.** Operator's machine, main @ `9976bc5e8` plus the cold-refit fix to
`validation/pit_hmm_regime.py` (branch `pit-hmm-cold-refit`, `3fbfc632a`); real FMP bars and FRED
macro, `--start 2005-01-01 --workers 1`, 12:35-12:50 ET, exit 0, no errors. Universe coverage
101/101 for every entry. PIT HMM: 5,387 readings of 5,507 sessions (first 2005-06-24); replay span
2007-01-04..2026-11-20 (5,003 sessions).

**A first run the same day is void.** Its point-in-time HMM ran one warm-started EM chain across
all 1,032 refits; the chain locked into one degenerate fit from mid-2005 and read raw "bear",
P(bull) = 0 on every date 2006-2026, so V0 and V3R never traded and V1-V3 rested on the same stuck
fits (family PBO 0.511, FAIL). Cold fits on 40 sampled 2016-2026 dates read bull 13 / sideways 11 /
bear 16 (P(bull) >= 0.2 on 35%) and match the live October-November 2026 readings. Live, the daemon
restarts far more often than the 7-day refit cadence, so its fits are cold or short warm chains:
`PitHmmConfig.warm_start_refits` now defaults to False (each refit cold), with a regression test.
None of the first run's numbers are used below.

**Gate (harness, CPCV, net of `TieredCostModel` costs per fill):**

| Entry | Sharpe | PBO | DSR | MaxDD | Full-sample Sharpe | 12-trial DSR | `deployable` |
|---|---|---|---|---|---|---|---|
| **`paper_rules_family` (7 trials; selected V3)** | **0.858** | **0.111** | **1.000** | **11.0%** | — | — | **True** |
| V0 raw HMM (today) | 0.754 | 0.000* | 1.000* | 12.6% | 0.761 | 0.998 | True* |
| V1 calibrated | 0.766 | 0.000* | 1.000* | 14.9% | 0.769 | 0.998 | True* |
| V2 V1 + caps | 0.821 | 0.000* | 1.000* | 11.5% | 0.811 | 0.999 | True* |
| V3 V2 + ATR stop | 0.858 | 0.000* | 1.000* | 11.0% | 0.856 | 1.000 | True* |
| V3R raw HMM + caps + stop | 0.692 | 0.000* | 0.999* | 10.4% | 0.695 | 0.996 | True* |
| N SMA200 + VIX<25 | 0.668 | 0.000* | 0.998* | 16.7% | 0.677 | 0.995 | True* |
| NONE no regime input | 0.787 | 0.000* | 1.000* | 16.8% | 0.777 | 0.999 | True* |

\* Single-variant harness entries have one trial: their PBO is degenerate and their DSR is not
deflated, so their `deployable` flags are not authoritative. The multiple-testing verdict is the
family's (PBO 0.111 < 0.5, DSR 1.000 > 0.95, Sharpe 0.858 > 0.5, MaxDD 11.0% < 30%: PASS) and the
12-trial DSRs (seven variants plus five unused calibration cells), all > 0.95.

**Calibration test: passed.** Pre-2025 data, forward 20-session SPY max drawdown by calibrated
risk-score bucket (>= 3 buckets of >= 30 readings, Kendall tau >= 0.8). Ambiguous-label rate 9.5%
in every cell. Selected cell T = 1, k = 1 (the shipped default), with only three populated buckets
(2,187 / 493 / 1,705 readings in 0-0.2 / 0.4-0.6 / 0.8-1.0; mean forward drawdown 3.0% / 4.1% /
5.1%): the score is monotone with forward drawdowns but still mostly binary (88% of readings in the
two end buckets). Grid: T1k1, T1k5, T5k5, T20k1, T20k5 monotone (tau 1.0); T5k1 failed (tau 0.8,
bucket means fall). The selection rule takes the first passing cell in pre-registered order.

**Headline returns, full period vs from 2025-01-01** (2025+ is out of sample for the calibration
choice; 474 sessions, so noisy):

| Variant | Sharpe full | MaxDD full | Sharpe 2025+ | MaxDD 2025+ | Return 2025+ |
|---|---|---|---|---|---|
| V0 | 0.761 | 17.6% | 0.954 | 5.3% | +12.4% |
| V1 | 0.769 | 22.8% | 0.388 | 10.7% | +5.7% |
| V2 | 0.811 | 16.1% | 0.345 | 6.5% | +3.9% |
| V3 | 0.856 | 18.0% | 0.588 | 5.4% | +6.6% |
| V3R | 0.695 | 14.9% | 1.009 | 5.0% | +9.2% |
| N | 0.677 | 29.7% | 0.354 | 14.7% | +5.9% |
| NONE | 0.777 | 18.5% | 0.488 | 14.5% | +8.8% |

**Trading and regime behavior (full period):**

| Variant | Exposure | Entries | Max entries/day | Gate blocked | Gate flips/yr | Label flips/yr | Relabel rate | Win rate | ATR-stop exits |
|---|---|---|---|---|---|---|---|---|---|
| V0 | 57.6% | 1,568 | 27 | 63.4% | 34.4 | 61.6 | 31.3% | 44.3% | — |
| V1 | 61.8% | 1,686 | 27 | 34.9% | 10.1 | 12.1 | 18.6% | 43.9% | — |
| V2 | 55.4% | 1,388 | 3 | 34.9% | 10.1 | 12.1 | 18.6% | 43.9% | — |
| V3 | 53.4% | 1,474 | 3 | 34.9% | 10.1 | 12.1 | 18.6% | 42.4% | 242 |
| V3R | 48.7% | 1,367 | 3 | 63.4% | 34.4 | 61.6 | 31.3% | 40.7% | 217 |
| N | 69.8% | 1,989 | 28 | 26.1% | 8.5 | — | — | 42.9% | — |
| NONE | 75.8% | 2,206 | 28 | 0% | 0 | — | — | 44.3% | — |

**Stress windows** (total return / max drawdown; all windows covered):

| Variant | 2018Q4 | 2020-02..06 | 2022 | 2025 |
|---|---|---|---|---|
| V0 | -9.3% / 10.4% | -8.8% / 13.4% | -12.6% / 14.1% | +12.4% / 5.3% |
| V1 | -9.0% / 11.5% | -10.0% / 14.8% | -13.6% / 13.9% | +5.7% / 10.7% |
| V2 | -7.0% / 9.3% | -7.8% / 12.5% | -7.3% / 10.1% | +3.9% / 6.5% |
| V3 | -7.8% / 8.9% | -7.5% / 12.2% | -7.8% / 8.9% | +6.6% / 5.4% |
| V3R | -5.9% / 7.7% | -7.1% / 11.4% | -7.4% / 7.3% | +9.2% / 5.0% |
| N | -15.3% / 18.7% | -9.8% / 15.3% | -21.1% / 21.7% | +5.9% / 14.7% |
| NONE | -11.1% / 15.8% | -8.3% / 18.5% | -4.6% / 17.4% | +8.8% / 14.5% |

**FRED-lag sensitivity** (full-period Sharpe / MaxDD): V0 lag 0 0.891 / 16.7%, lag 1 (base) 0.761 /
17.6%, lag 2 0.794 / 18.7%; N lag 0 0.753 / 29.5%, lag 1 0.677 / 29.7%, lag 2 0.726 / 31.5%. The HMM
variants move by up to 0.13 Sharpe with a one-session timing change, which is larger than most
differences between variants above.

**Verdict (measured, relative comparisons; no profitability claim):**
- The family passes the deployability gate (PBO 0.111). Every HMM variant beats the naive gate N on
  full-period Sharpe and drawdown, so N is not recommended over the HMM.
- The raw HMM gate (V0) does not beat no regime input (NONE) on Sharpe (0.761 vs 0.777); it holds
  18 points less exposure, with about one point less drawdown. It blocks entries on 63% of days and
  flips 34 times a year: the October 2026 lock-out was typical, not an accident.
- The calibration flag alone (V1 vs V0) does not improve results: full Sharpe 0.769 vs 0.761, deeper
  drawdown (22.8% vs 17.6%), and worse out of sample (0.388 vs 0.954 from 2025). It unblocks the gate
  (35% vs 63% of days) and cuts flips from 34 to 10 a year, so it raises exposure; without the caps
  that extra exposure is not paid for. **Do not enable the calibration flag without the caps.**
- The caps and stop help on top of calibration (V3 vs V1: 0.856 vs 0.769, MaxDD 18.0% vs 22.8%, and
  the smallest 2022 drawdown of the calibrated variants). The harness selects V3.
- PR B's caps and stop without calibration (V3R vs V0): lower full-period Sharpe (0.695 vs 0.761) but
  lower drawdown (14.9% vs 17.6%), the shallowest drawdown in every stress window, and the best 2025+
  Sharpe (1.009).
- Out of sample (2025+), the two raw-HMM variants (V0, V3R) lead and V3 is third; the full-period
  ranking does not hold out of sample. With 474 sessions and a 0.13 Sharpe swing from FRED timing,
  none of these differences is decisive.

**Caveats.** Survivorship (today's 101-name capped S&P 500 slice, back to 2005, long-only): absolute
returns, Sharpe and drawdowns are inflated, most for NONE. The replay's raw BUY rate is 38.5 per day
(median 43), against about 15-29 BUYs per live cycle, so its candidate pool is larger than live's.
Prices are dividend-adjusted but the paper ledger credits no dividends. No Kelly path, no n/30
scale-in, daily-close stops (live checks hourly), 14 of 18 live modules scored. Full list:
`FIDELITY_NOTES` in `validation/paper_rules_replay.py`.

#### Post-result addendum: run-up variants V0X / V3RX (added 2026-11-20, run 2026-11-21)

> **Threshold sweep (diagnostic, 2026-11-23):** caps 0–0.20 were swept on the full-history N / NONE /
> N+caps+stop bases, because the HMM variants only trade from 2024-04. 0.10 is roughly neutral, and
> 0.03 is worse than no cap on all three bases. The live 0.10 stays. See
> `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-23, run-up cap threshold sweep).

Two variants were added to the family **after** the 7-variant results above were published (#1233):
V0X (`paper_rules_v0x_hmm_raw_runup`, V0 + a 20-day run-up filter) and V3RX
(`paper_rules_v3rx_raw_caps_stop_runup`, V3R + the same filter). They replay the live
`PAPER_PIPELINE_MAX_RUNUP_20D` setting (default 0.10 since 2026-11-21): a BUY is skipped when the dashboard's `ROC_20` on
the decision row (`Close.shift(1)/Close.shift(21) - 1`, closes up to the day before, so causal) is
above 0.10; an equal value passes; a NaN / infinite run-up skips the BUY as unavailable, never read
as 0.

Honest status:
- The 0.10 ceiling and both variants were fixed in the implementation plan before the results above
  were seen, and 0.10 is a round convention, not fitted to the 23 live trades in
  `docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md`. But they joined the family
  after a family result existed, so they are **not** pre-registered in the strict sense.
- **The 7-trial PASS above remains the published verdict.** The 2026-11-21 run (below) reports the 9-variant
  family (`n_trials = 9`; `effective_trials = 14`, the nine variants plus the five unused calibration
  cells) as a second, stricter test. More trials deflate every variant's DSR, so this direction can
  only make the verdict harder to pass, never easier.
- **Result (2026-11-21 run, same settings as the 7-variant run: `--start 2005-01-01 --workers 1`,
  replay 2007-01-04..2026-11-20, 101/101 coverage, exit 0, no errors).** The 9-trial family still
  passes: PBO 0.111, DSR 1.000, Sharpe 0.858, MaxDD 11.0%, V3 selected, `effective_trials = 14`.
  The run-up filter is roughly neutral and its sign flips between the two pairs:

  | Pair | Full Sharpe | Full MaxDD | 2025+ Sharpe | Entries | Run-up skips | 14-trial DSR |
  |---|---|---|---|---|---|---|
  | V0 | 0.761 | 17.6% | 0.954 | 1,568 | n/a | 0.998 |
  | V0X (V0 + 0.10) | 0.717 | 17.7% | 0.741 | 1,524 | 7,183 | 0.997 |
  | V3R | 0.695 | 14.9% | 1.009 | 1,367 | n/a | 0.996 |
  | V3RX (V3R + 0.10) | 0.714 | 14.1% | 1.071 | 1,331 | 9,472 | 0.997 |

  `skipped_runup_unavailable` was 0 for both. Mean exposure barely moves (57.6 -> 57.3% and 48.7 ->
  48.6%): the filter swaps which names are bought. The gaps (-0.044 and +0.019 Sharpe) are far inside
  the sampling error of a 20-year Sharpe (about 0.25) and the FRED-lag swing (up to 0.13). A paired
  test is not possible (only 120-point equity curves are stored). Survivorship and the no-dividend
  ledger caveats above still apply.
- **Superseded the same day (operator, 2026-11-21: "features ship on"):** both filters below now
  default ON (`PAPER_PIPELINE_MAX_RUNUP_20D` = 0.10, `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` = 5, the
  values this analysis named if either were used). The evidence below is unchanged and still applies.
- **Earlier decision (operator, 2026-11-21): `PAPER_PIPELINE_MAX_RUNUP_20D` stays 0 (off).** The only support
  for it is in-sample: the live Spearman -0.56 (n = 31) rests on one entry day (2026-10-09, 15
  trades) and one tech/semis cluster (dropping that day gives -0.20; about 11-20 effective trades).
  Allowing for a search across five ceilings the best effect has p = 0.11. If it is trialled later,
  0.10 is the only defensible value (fixed before any result existed); other ceilings would be
  in-sample. (Written during the feature freeze, which ended 2026-11-24: flipping an entry filter before 30 closed
  trades would have confounded the ledger. Entry filters are now tested as S3 arms.)
- `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` also stays 0. A read-only event study on the ledger found
  no negative drift around earnings (12 in-window events, mean 3-day abnormal return -1.0%, p = 0.48;
  264 historical events -0.1%, SE 0.4%): earnings exposure adds variance, not drift. With a median
  10-day hold and scheduled dates that move by a median of 2 days, a 2-day window sits inside the
  date error; if a blackout is wanted later use 5 and shadow-log it first (log the shown next-earnings
  date, its `fetched_at`, days to earnings and would-block flags at 2/5/7/10 at every entry: the
  table overwrites past rows). Detecting a 5-point gap needs about 80 trades.
  `PAPER_PIPELINE_PROBE_WEIGHT` is left as the runtime flags store has it (0.01, operator
  2026-09-29); it only acts below 30 closed trades and only when the Kelly target is 0. As of
  2026-11-21 the store also holds the caps and ATR stop, `HMM_REGIME_CALIBRATION_ENABLED = True` and
  `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED = True`: the effective paper rules are V3 (calibrated HMM +
  caps + stop), the harness's selection, not V3R.
- The paper path's earnings blackout (`PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS`) is not replayed: no
  point-in-time source of scheduled earnings dates back to 2005 exists, so it is unvalidated and will
  be measured forward on the paper ledger.

**Results (2026-11-21 real run, `origin/main` `c7b86de49`).** Real FMP bars and FRED macro,
`python -m scripts.refresh_validations --strategies paper_rules_family,paper_rules_v0_hmm_raw,paper_rules_v3r_raw_caps_stop,paper_rules_v0x_hmm_raw_runup,paper_rules_v3rx_raw_caps_stop_runup --start 2005-01-01 --workers 1 --json`,
07:30-07:50 ET, exit 0, `errors` empty, universe coverage 101/101 for every entry. PIT HMM 5,387
readings of 5,507 sessions (first 2005-06-24); replay span 2007-01-04..2026-11-20 (5,003 sessions);
`calibration_test.passed` true.

**9-trial family (the stricter test): PASS.** `paper_rules_family` Sharpe 0.858, PBO 0.111 (< 0.5),
DSR 0.9996 (> 0.95), MaxDD 11.0% (< 30%), `deployable=True`; the harness selects V3 again, with the
same Sharpe, PBO and MaxDD as the 7-trial run, so adding V0X / V3RX did not weaken the gate. The
diagnostics' 14-trial DSRs (nine variants plus five unused calibration cells) are all above 0.99:
V0 0.9983, V0X 0.9968, V3R 0.9957, V3RX 0.9966, V3 0.9995, lowest N 0.9947. V0, V3 and V3R reproduce
their 2026-11-20 Sharpe and MaxDD exactly.

| Variant | Sharpe full | MaxDD full | Sharpe 2025+ | MaxDD 2025+ | Return 2025+ | Exposure | Entries | Win rate | `skipped_runup` | `skipped_runup_unavailable` | 14-trial DSR |
|---|---|---|---|---|---|---|---|---|---|---|---|
| V0 | 0.761 | 17.6% | 0.954 | 5.3% | +12.4% | 57.6% | 1,568 | 44.3% | 0 | 0 | 0.9983 |
| **V0X** | **0.717** | **17.7%** | **0.741** | **4.0%** | **+7.9%** | 57.3% | 1,524 | 44.6% | 7,183 | 0 | 0.9968 |
| V3R | 0.695 | 14.9% | 1.009 | 5.0% | +9.2% | 48.7% | 1,367 | 40.7% | 0 | 0 | 0.9957 |
| **V3RX** | **0.714** | **14.1%** | **1.071** | **4.6%** | **+9.3%** | 48.6% | 1,331 | 41.2% | 9,472 | 0 | 0.9966 |

Single-variant harness entries (not authoritative; one trial each): V0X Sharpe 0.705, PBO 0.000, DSR
0.999, MaxDD 12.5%; V3RX Sharpe 0.715, PBO 0.000, DSR 0.999, MaxDD 9.9% (the harness's CPCV figures
differ from the full-sample ones in the table above, as for every variant).

Stress windows (total return / max drawdown, all covered): V0X 2018Q4 -8.8% / 10.1%, 2020-02..06
-8.6% / 13.9%, 2022 -12.6% / 13.2%, 2025 +7.9% / 4.0%; V3RX -5.9% / 7.7%, -6.3% / 10.5%, -7.4% / 7.3%,
+9.3% / 4.6% (V0 and V3R above).

**V3X result (2026-11-21 Mac run, honest FAIL).** `paper_rules_v3x_caps_stop_runup` harness entry:
Sharpe 0.326 (< 0.50), PBO 0.000, DSR 0.919 (< 0.95), MaxDD 2.1%, coverage 101/101, `deployable=False`
(single-variant entry, one trial; skew -2.96, kurtosis 106). These are the harness's CPCV figures.
They are **not** what preflight's validation owner judges. The owner reads the diagnostics side
report: V3X's full-sample Sharpe (0.107 on this run) and its DSR deflated for the family's 15
effective trials. On the 2026-11-23 re-run, preflight printed Sharpe 0.134 and DSR(15) 0.132 for
those. Comparing 0.919 with 0.132 compares a one-trial DSR with a 15-trial one, not two runs of the
same metric. The 10-trial `paper_rules_family` still
passes but with less margin: Sharpe 0.787, PBO 0.133, DSR 0.970, MaxDD 16.8% (was 0.858 / 0.111 /
0.9996 / 11.0% at nine trials; superseded). The shipped live configuration is therefore **not
validated**, and nothing was re-tuned to change that.
**Caveat (see the correction in `docs/VALIDATION_STRATEGY_FIX_LOG.md`):** this run's PIT HMM had only 653
readings from 2024-04-17 (credit/inflation/vol-term features on), so V3X was flat before then (exposure
4.3%); it is not comparable with the features-off runs above, and V3X trails the no-regime baseline
even over 2025+ (Sharpe 0.183 vs 0.488). Log: `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

**Authoritative re-run (2026-11-26).** `python -m scripts.refresh_validations --strategies
paper_rules_family` on the Mac: **PASS**. `paper_rules_family` (10 trials, 15 effective) Sharpe 0.881,
PBO 0.378, DSR 0.9997, MaxDD 8.7%, coverage 101/101, `deployable=True`, harness-selected V3R. V3X's
own full-sample Sharpe is 0.765 with DSR(15) 0.998 (side report `selection_and_dsr`). This
supersedes the 2026-11-21 FAIL for the current inputs. **The live paper config is not V3X:** since
the 2026-11-23 plan and S3 amendment 8, main_pipeline runs with entry cap, sector cap, run-up
filter and re-entry cooldown all 0 (the S3 no-caps control), which preflight reports as matching no
pre-registered variant (unvalidated). Log: `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

**Re-run after #1506 (2026-11-27).** No-cap names are now scored on their other factors (the
replay's multifactor input changed). `python -m scripts.refresh_validations --strategies
paper_rules_family --start 2005-01-01 --workers 1 --json` on the Mac at `be8d709df`+: **PASS**.
`paper_rules_family` (10 trials, 15 effective) Sharpe 0.912, PBO 0.333, DSR 0.9998, MaxDD 8.6%,
coverage 101/101, `deployable=True`, harness-selected V3R again (full-sample Sharpe 0.908; V3X
0.770). Against the 2026-11-26 run: Sharpe +0.031, PBO −0.045, MaxDD −0.1 points. The live paper
config still matches no pre-registered variant (caveat above). Log:
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-27 paper-rules entry).

**Re-run at the new HMM defaults (2026-11-23, after #1313: T = 64, transition floor 0.03).**
`python -m scripts.refresh_validations --strategies paper_rules_family` from the main checkout.
The calibration test still fails (`no_monotone_cell`), so V1/V2/V3/V3X ran at the shipped cell, now
recorded as `{T: 64, k: 1, w: 0.5, F: 0.03}`. Results:
- `paper_rules_family` (15 effective trials, harness-selected variant `NONE`): Sharpe 0.757,
  PBO 0.156, DSR 0.968, MaxDD 17.0%, coverage 101/101, `deployable=True`. This passes because the
  no-regime reference wins, not because of any HMM variant.
- V3X (the live rules), what preflight judges: full-sample Sharpe 0.090, DSR(15) 0.086, so it
  **fails** (was 0.134 / 0.132 on the earlier 11-23 run at T = 1). V1: Sharpe 0.086 full, 0.320 from
  2025, MaxDD 14.9%.
- The floor changed how often the gate acts. V1/V3/V3X block 2.5% of days and flip 0.75 times a
  year, against 8.6% and 4.1 for raw V0. The HMM reading exists on only 13% of replay days (credit
  feature from 2024-04), so every HMM variant is flat most of the period; this run says nothing
  about 2007–2023.
- Preflight `check_validation_reports` now fails on performance (the V3X numbers above), no longer
  on a calibration-cell mismatch. Earnings blackout and probe sizing remain unreplayed.

Nothing was re-tuned to change the verdict: the live configuration is still **not validated**.

**Re-run with the long-history credit input (2026-11-23, after #1326: `HMM_CREDIT_SPREAD_SERIES=BAA10Y`).**
`python -m scripts.refresh_validations --strategies paper_rules_family` from the main checkout at
`4af2ac2a5`. The PIT HMM now reads on 5,388 of 5,508 rows from 2005-06-24, so this is the first run
that covers 2008, 2020 and 2022. Results:
- `paper_rules_family` (10 harness trials, 15 effective; harness-selected variant `V3X`): Sharpe
  0.756, DSR 0.999, MaxDD 10.6%, **PBO 0.733**, coverage 101/101, `deployable=False` (honest FAIL on
  PBO; it was 0.156 / PASS on the earlier run). The ten variants' full-sample Sharpes sit within
  0.68–0.76 (variance 0.0007), so CPCV's in-sample winner is close to a coin flip out of sample;
  the family's edge over buy-and-hold is still significant (`family_bh_significant` true).
- The calibration test now **passes**, at the grid cell `{T: 1, k: 1}` (Kendall tau 1.0 over
  three populated buckets, 4,493 readings). So V1/V2/V3/V3X ran at **T = 1**, not the shipped
  T = 64; their cell is recorded as `{T: 1, k: 1, w: 0.5, F: 0.03, C: BAA10Y}`. These numbers
  describe T = 1 and do not validate the live T = 64.
- Full-sample Sharpe / MaxDD: V3X 0.759 / 13.2% (was 0.090 on the HY-only run), V3 0.738 / 16.1%,
  V2 0.746 / 17.8%, V1 0.721 / 23.7%, V0 (raw) 0.725 / 15.0%, NONE 0.750 / 18.0%, N 0.677 / 29.9%.
  From 2025 V3X is only 0.363. At T = 1 V3X's gate blocks 34.9% of days and flips 9.3 times a
  year.
- Preflight `check_validation_reports` fails on the family's PBO; earnings blackout and probe
  sizing remain unreplayed.

Nothing was re-tuned to change the verdict: the live configuration is still **not validated**.
Two open questions for the operator, neither acted on: whether the live temperature should follow
the calibration test (T = 1 is calibrated on 2007+ data but was saturated live, the reason T = 64
shipped), and whether the near-identical variants should be pruned from the family (fewer trials
would change PBO, so that is a pre-registration decision, not a fix). No no-credit replay was run
in this family, so it does not say whether BAA10Y beats no credit input; the study in
`docs/regime_model_tuning_guide.md` (2026-11-23) found neither dominates.

**Which Sharpe judges V3X, and what the verdict now discloses (2026-11-23, no gate change).**
Preflight judges V3X on its full-sample Sharpe / MaxDD and family-deflated DSR, not on the standalone
harness entry's CPCV mean-OOS figures (Sharpe 0.374, MaxDD 2.0%). That mean averages only the 17 of 45
CPCV paths in which V3X traded: the other 28 have all-zero test returns (the PIT HMM reading exists on
about 13% of days, so V3X holds cash the rest of the time), an undefined Sharpe, and are dropped;
counting them as 0 gives 0.141, close to the full-sample 0.134. The CPCV mean is therefore not the judged
basis, and neither number measures V3X. The owner's reason now also reads
`; replay active span N of M days since DATE, active-span Sharpe S` (from the diagnostics'
`headline.active_span`), disclosure only: it never enters the verdict. Indicative (rebuild): V3X
traded for 619 days from 2024-06-06 with an active-span Sharpe of 0.255, a block-bootstrap 5/50/95%
of -0.59 / 0.27 / 1.26: not enough evidence either way. Fix log and evidence:
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-23),
`.claude/validation_owner_sharpe_basis_finding.md`.

**Verdict on the run-up filter (measured, relative; no profitability claim).** V0X vs V0: lower
full-period Sharpe (0.717 vs 0.761), the same MaxDD, lower 2025+ return (+7.9% vs +12.4%) with a
shallower 2025+ drawdown (4.0% vs 5.3%). V3RX vs V3R: slightly better on every headline (Sharpe 0.714
vs 0.695, MaxDD 14.1% vs 14.9%, 2025+ Sharpe 1.071 vs 1.009). The effect changes sign with the base
rules, is 0.02-0.04 Sharpe against a FRED-timing swing of up to 0.13, and the filter withholds many
BUY candidate-days (counted per day and per name). This is not evidence for enabling
`PAPER_PIPELINE_MAX_RUNUP_20D`; the earnings blackout remains unreplayed. Log:
`docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-11-21 entry.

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

## New HMM inputs: what the validation can and cannot cover (re-run 2026-11-21)

The published 2026-11-20 and first 2026-11-21 paper-rules runs had `HMM_CREDIT_SPREAD_FEATURE_ENABLED`,
`HMM_INFLATION_FEATURE_ENABLED`, `HMM_VOL_TERM_SPREAD_FEATURE_ENABLED` and
`HMM_STANDARDIZE_FEATURES_ENABLED` all OFF. The first three were turned on by default on 2026-11-21
(operator: features ship on); after this re-run the operator turned inflation and vol-term back off
the same day, so only the credit spread defaults on (standardization stays off because calibration
refuses it).

**The credit-spread input cannot be validated before 2024.** FRED serves the ICE BofA high-yield
spread (`BAMLH0A0HYM2`) only for about the last three years: the store's first point is 2023-09-30
(787 rows), against 1990 for `VIXCLS`, 1976 for `T10Y2Y` and 2003 for `T10YIE`. With it on, the
point-in-time HMM has its first reading on 2024-04-17 (653 readings), which is why the V3X run
above was flat for 17 years. The vol-term input is computed from SPY (`realized_vol_20d -
realized_vol_60d`), so it has full history. **The exact live configuration (all three inputs on)
therefore has no measurable history before 2024-04.**

> **Update 2026-11-23:** the credit input's series is now a setting, `HMM_CREDIT_SPREAD_SERIES`,
> default `BAA10Y` (Moody's Baa − 10y, on FRED from 1986). With it the PIT replay reads on 92.5% of
> 2007–2026 sessions instead of 10.8%, so the next `paper_rules_family` run covers 2008, 2020 and
> 2022. The calibration cell records the series as `C`. Details and the coverage table:
> `docs/regime_model_tuning_guide.md`, "Credit input with a long history".

**Re-run with the two inputs that have history (inflation + vol-term on, credit spread off).**
Operator's machine, main checkout at `442f48dec`, real FMP bars and FRED macro,
`HMM_CREDIT_SPREAD_FEATURE_ENABLED=0` set in the shell for this run only (the runtime-flags store was
not changed), `--strategies paper_rules_family,paper_rules_v3x_caps_stop_runup,paper_rules_v3_caps_stop,paper_rules_v0_hmm_raw --start 2005-01-01 --workers 1`,
17:50-18:05 ET, exit 0, no errors, coverage 101/101 for every entry. Reports were written to a
scratch directory and the run was **not** recorded in the `validation_runs` DB, so it does not read
back as the latest validation of any strategy. PIT HMM 5,347 readings of 5,507 sessions (first
2005-08-22; window 400 calendar days from `BARS_BACKFILL_DAYS`); replay 2007-01-04..2026-11-20 (5,003
sessions); `calibration_test.passed` true (cell T = 1, k = 1). **Control:** N and NONE use no HMM and
reproduce their published Sharpe and MaxDD exactly (0.677 / 29.7%, 0.777 / 18.5%), so the data are
the same and every difference below comes from the HMM inputs.

Harness (CPCV) entries: `paper_rules_family` (10 trials) Sharpe 0.787, PBO 0.400, DSR 0.999, MaxDD
16.8%, PASS, harness-selected variant `NONE` (no regime input). Single-variant entries (one trial
each, not authoritative): V3X 0.673 / PBO 0.000 / DSR 0.998 / MaxDD 11.2%; V3 0.638 / 0.000 / 0.997
/ 12.8%; V0 0.688 / 0.000 / 0.999 / 12.3%.

Full-sample diagnostics, with the features-off figures from the published runs in brackets:

| Variant | Sharpe full | MaxDD full | Sharpe 2025+ | Return 2025+ | MaxDD 2025+ | Exposure | Entries |
|---|---|---|---|---|---|---|---|
| V0 | 0.698 (0.761) | 15.4% (17.6%) | 0.520 (0.954) | +7.7% (+12.4%) | 10.9% (5.3%) | 54.4% | 1,442 |
| V0X | 0.713 (0.717) | 14.7% (17.7%) | 0.340 (0.741) | +4.7% (+7.9%) | 11.1% (4.0%) | 54.5% | 1,415 |
| V1 | 0.623 (0.769) | 27.3% (22.8%) | 0.114 (0.388) | +1.2% (+5.7%) | 15.3% (10.7%) | 64.9% | 1,866 |
| V2 | 0.668 (0.811) | 17.2% (16.1%) | 0.247 (0.345) | +3.1% (+3.9%) | 10.6% (6.5%) | 57.2% | 1,499 |
| V3 | 0.631 (0.856) | 17.5% (18.0%) | 0.187 (0.588) | +2.2% (+6.6%) | 10.7% (5.4%) | 55.2% | 1,623 |
| **V3X (live rules)** | **0.669** | **17.0%** | **0.039** | **+0.0%** | **10.3%** | 55.0% | 1,594 |
| V3R | 0.602 (0.695) | 18.2% (14.9%) | 0.506 (1.009) | +5.4% (+9.2%) | 7.0% (5.0%) | 44.2% | 1,249 |
| V3RX | 0.692 (0.714) | 16.0% (14.1%) | 0.513 (1.071) | +5.2% (+9.3%) | 7.2% (4.6%) | 44.1% | 1,200 |
| N | 0.677 (same) | 29.7% | 0.354 | +5.9% | 14.7% | 69.8% | 1,989 |
| NONE | 0.777 (same) | 18.5% | 0.488 | +8.8% | 14.5% | 75.8% | 2,206 |

V3X regime stats: gate blocked 29.3% of days, 9.2 gate flips and 13.2 label flips a year, relabel
rate 0.20, ambiguous labels 12.4%; 268 of its 1,594 exits were the ATR stop; stress windows 2018Q4
-7.3%, 2020-02..06 -2.6%, 2022 -11.8%, 2025+ +0.0%. Diagnostic DSRs with 15 effective trials are all
above 0.98 (lowest V3R 0.988).

**Verdict (measured, relative; no profitability claim).** Adding the inflation and vol-term inputs
made every HMM variant's full-period Sharpe lower than with the inputs off (V3 0.856 -> 0.631, V1
0.769 -> 0.623, V0 0.761 -> 0.698), and every 2025+ Sharpe lower too. With them on, no HMM variant
beats the no-regime baseline NONE (0.777) over 2007-2026, the family's PBO rises from 0.111-0.133 to
0.400 (still below 0.5), and the harness selects NONE. The live rule set's closest measurable proxy
(V3X with credit off; never run with the inputs off) earned about 0% from 2025 on, against +8.8% for NONE and +6.6% for V3 with the
inputs off. This is evidence against the two inputs as configured, not a validation of the live
configuration, which also includes the credit spread and cannot be replayed before 2024-04. **Follow-up (same day):** the operator
turned both inputs back off, in the runtime-flags store and as code defaults
(`HMM_INFLATION_FEATURE_ENABLED` and `HMM_VOL_TERM_SPREAD_FEATURE_ENABLED` default False). The credit
spread stays on and remains unvalidated before 2024-04. Log: `docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-11-21 re-run entry.

> **Update 2026-11-23 (fit ensemble):** the calibrated risk-on is now the mean over six HMM fits
> (`HMM_ENSEMBLE_SEEDS` [42, 1, 2] × `HMM_ENSEMBLE_WINDOW_DAYS` [504, 730]). A member that is
> ambiguous or failed is excluded, and fewer than a majority of usable members means no reading.
> In the 2007–2026 replay, risk-on sizing went from Sharpe 0.555 / MaxDD −14.3% (single fit) to
> 0.660 / −12.3%, and veto flips went from 7.8 to 5.2 a year. The old `block` mode got worse; it is
> off by default. `paper_rules_family` records the ensemble as the calibration cell's `"E"`, so
> main_pipeline reads as unvalidated until the family is re-run. Details:
> `docs/regime_model_tuning_guide.md`, "Fit ensemble".
>
> **Re-validation on the ensemble (2026-11-23):** `paper_rules_family` passes. Sharpe 0.881, DSR
> 1.000, MaxDD 8.7%, PBO 0.400 (was 0.733), `deployable=True`; the harness selects V3R (raw HMM).
> The calibrated variants ran at the grid-selected T = 20, not the live T = 64. The live paper-rules
> config matches no pre-registered variant and probe sizing is not replayed, so main_pipeline is
> still unvalidated. Details: `docs/VALIDATION_STRATEGY_FIX_LOG.md`, "paper_rules_family on the HMM
> fit ensemble".
>
> **Temperature back to 20 (2026-11-25):** the live default now equals the validated cell's T = 20.
> On the same replay T = 20 and T = 64 correlate 0.992; T = 20 saturates on 5.9% of days vs 2.0%
> and is below risk-on 0.20 on 27.8% vs 25.3%. Details: `docs/regime_model_tuning_guide.md`,
> "Temperature back to 20".

### 2026-12-12 full re-run (main `3a4a9aa8`, bars to 2026-12-11)

All ten single-trial `paper_rules_*` entries PASS (not authoritative); `paper_rules_family` FAILs on
PBO 0.533 (Sharpe 0.844). This is the per-variant entries' first run since the HMM regained its
pre-2024 history (#1274, #1326). The 11-21/11-23 per-variant FAILs, when the HMM had readings only
from 2024-04, are superseded, not reversed. The live configuration stays unvalidated. Detail:
`docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-12 entry.

### 2026-12-30 re-run with the $1M floor: `paper_rules_family` FAILs on PBO

Stored re-run on the live Mac (`a33db331`, bars to 2026-12-30): Sharpe 0.809, DSR 1.000, MaxDD 9.6%, **PBO 0.800**
(limit 0.50), so `deployable=False`; it was 0.311 on 2026-12-28. Each of the ten variants still passes its own Sharpe,
DSR and drawdown limits. The change comes from the data (the S&P roster and three price histories), and the PBO swings
on almost any small input change, so neither verdict says which variant is better. No threshold or setting changed.
Detail: `docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-30 entry.

## Module paper sleeve (`module/regime_multiplier`)

A sizing overlay: its score is always 0.0 by design (the HMM multiplier rides in `confidence`), so its sleeve is skipped ("all scores zero or unmeasured"). Since 2026-11-30 the skip reason carries `RegimeMultiplierSignal.sleeve_note`.
