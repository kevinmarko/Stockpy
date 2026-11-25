# Signal: `sortino_drawdown`

**File:** `signals/sortino_drawdown.py`  
**Default weight:** 10.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active  
**Pilot:** Risk-Adjusted (`risk-adjusted`, `pilots/catalog.py`) — backed by a real,
PBO/DSR-gated backtest (`sortino_drawdown` in `scripts/refresh_validations.py`): a rolling
504-day (2-year) trailing Sortino/drawdown gate on SPY mirroring this module's exact
thresholds (Sortino > 2.0, drawdown < -25%).

---

## Rationale

This module rewards stocks with high risk-adjusted return quality (Sortino Ratio) and
penalises stocks recovering from deep drawdowns. Together they answer: "Has this stock
historically delivered good returns for the *downside* risk taken, and is it currently
deep in a hole?"

**Sortino Ratio** (Sortino & van der Meer, 1991):
```
Sortino = (portfolio_return - target_return) / downside_deviation
```
Unlike Sharpe, which penalises both upside and downside volatility, Sortino only
penalises **downside** deviation (returns below target). This better captures the
asymmetric risk preferences of a long-only investor.

The live input (`Sortino Ratio`, `processing_engine.calculate_technical_metrics`) uses
target 0 and the textbook downside deviation over ALL periods:
```
DD = sqrt(mean(min(r_t, 0)^2))          # every daily return counts; positive ones as 0
Sortino = (mean(r) * 252) / (DD * sqrt(252))
```
(`processing_engine.downside_deviation`). Until 2026-11-18 it used
`std(r[r < 0])`, the spread of the negative returns around their own mean, which made
Sortino about 17% too high on roughly normal returns (41% too high on the hand-worked
series in `tests/test_processing_engine.py::test_sortino_uses_downside_deviation_over_all_periods`).
The `> 2.0` threshold is unchanged; it now applies to a correct number, so fewer names
clear it.

**Max Drawdown** (MDD) is the peak-to-trough decline from a rolling high. A stock with
a current drawdown exceeding −25% is capital-impaired: either the fundamentals
deteriorated, or it was caught in a systematic selloff. Either way, recovery to break-even
requires a +33% gain — a meaningful asymmetric handicap.

---

## Signal Logic

| Condition | Points |
|-----------|--------|
| `sortino_ratio > 2.0` | +10 pts — elite risk-adjusted returns |
| `0 < sortino_ratio ≤ 2.0` | 0 pts — acceptable but not notable |
| `sortino_ratio ≤ 0` | 0 pts — losing money; penalised by other modules |
| `max_drawdown < −0.25` | −10 pts — recovery from a significant loss |
| `max_drawdown ≥ −0.25` | 0 pts |

**Normalization:** raw points / 10.0.

Note: the two conditions are **additive**. A stock with `sortino > 2.0` AND
`max_drawdown > −0.25` scores +10 pts. A stock with `sortino > 2.0` AND
`max_drawdown < −0.25` (currently recovering) scores 0 pts (the +10 from Sortino and
−10 from drawdown cancel out). This is intentional: high Sortino tells you about history;
deep current drawdown tells you about present capital damage.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| Sortino Ratio NaN (insufficient return history, or no negative return in the window so DD = 0) | 0 pts. Module does not penalise lack of history. |
| Max Drawdown NaN | 0 pts. Conservative: no drawdown penalty when drawdown is unknown. |
| Sortino > 2.0 during a regime where the stock happened to avoid a market crash | This can produce a spuriously high Sortino in look-back windows that don't include stress periods. The strategy harness (`validation/stress_scenarios.py`) stress-tests this explicitly for options strategies. |
| Drawdown threshold at −25%: is it too generous? | For blue-chip large-caps, −25% in a non-recession environment is significant. For growth stocks (30–40% normal drawdown range), the threshold may fire too frequently. Consider adjusting via `REGIME_SIGNAL_WEIGHTS` to reduce this module's weight for growth stocks if the universe includes high-beta names. |
| Neither input reported (2026-11-25) | Explanation `SORTINO_DD_NOT_REPORTED_EXPLANATION`, score 0.0 as before on both scoring paths; one input measured is a real partial reading and stays silent. An absent `sortino_ratio`/`max_drawdown` column now defaults to NaN in `compute_vectorized` (was a fabricated 0.0; score-identical, since 0.0 fails both thresholds). `is_missing_input` reads the line so the placeholder never enters the IC panel or the module sleeves ([`ic_panel_placeholder_scores_2026_11.md`](../known_issues/ic_panel_placeholder_scores_2026_11.md)). |

---

## Empirical Notes

- The Sortino > 2.0 threshold is demanding: it corresponds to approximately a 20% annual
  return with a 10% downside deviation — top-decile performance among large-cap equities.
  In practice, only 10–20% of stocks in the default universe exceed this level in any
  given 12-month trailing window, making it a meaningful differentiator.
- The −25% drawdown threshold was chosen to match the maximum drawdown gate in the
  strategy validation harness (30%). A stock currently 25%+ below its trailing high is
  close to the validation harness's risk gate, which is a useful consistency check.
- This module's 10.0 weight makes it a tiebreaker / risk-quality overlay rather than a
  primary driver. In a balanced signal environment (all modules near zero), a high Sortino
  and low drawdown can tilt the final score from HOLD to BUY.


### 2026-08-18 Full Validation Run (`sortino_drawdown`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.7061 |
| **PBO** | 0.0889 |
| **DSR** | 0.9766 |
| **Max Drawdown** | 17.03% |
| **Deployable** | ✅ True |


### 2026-08-21 Re-verification (closes `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s disclosed gap)

A subsequent `scripts.refresh_validations` run in a network-isolated sandbox (no `FMP_API_KEY`
configured there) hit `RuntimeError: Adapter returned an empty feature/return frame —
insufficient history for this start/end range` for this strategy, despite the 2026-08-18
run above passing cleanly. Investigated and fixed diagnostically in
[#850](https://github.com/kevinmarko/Stockpy/pull/850) (a self-diagnosing error message,
not a strategy-logic change). Re-run with a real `FMP_API_KEY` on 2026-08-21 to confirm the
adapter itself is sound:

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.801 |
| **PBO** | 0.022 |
| **DSR** | 0.985 |
| **Max Drawdown** | 20.6% |
| **Deployable** | ✅ True |

Confirms the earlier "insufficient history" failure was environmental (no/invalid FMP
credentials or a transient fetch issue in that specific run), not a defect in this
adapter — `_build_sortino_drawdown_adapter` produces a healthy 4,496-row feature/return
frame from a real 5,000-row SPY fetch. See `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s
2026-08-21 entry for the full investigation.

**Follow-up (same day)**: this run itself was under the FMP 5,000-row truncated window (see
`docs/signals/timeseries_momentum.md`'s 2026-08-21 entry for the mechanism). Re-run again after
`data/fmp_client.py::historical_eod_full_range` fixed the fetch — Sharpe=0.706, PBO=0.067,
DSR=0.985, MaxDD=25.3%, `deployable=True` (unchanged conclusion; the ~10 additional months of
2005-2006 data moved the point estimate slightly but not the gate outcome). See
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s "FMP `historical_eod` 5,000-row cap fixed" entry.

### 2026-11-18: the validation replay now uses the live Sortino formula — PENDING re-run

The live input moved to the true downside deviation, `sqrt(mean(min(r, 0)^2))`
over all periods, on 2026-11-18 (see the note near the top of this page). The
replay adapter that validates this signal
(`scripts/refresh_validations.py::_build_sortino_drawdown_adapter`) still used
the old `std()` of the negative returns, so every recorded number on this page
validated a different Sortino from the one the signal trades on. It now uses
`validation.metrics.rolling_downside_deviation`, the same formula as the live
`processing_engine` (pinned by
`tests/test_sortino_downside_deviation.py::test_sortino_replay_adapter_matches_the_live_formula`).
The two formulas give different values (the old one is not a scaled version of
the new one), so which dates clear the Sortino > 2.0 reward changes and the
verdict has to be re-measured (needs network):
`python -m scripts.refresh_validations --strategies sortino_drawdown`.

### 2026-11-19 re-run with the live Sortino formula: `deployable=True` (no verdict flip)

This closes the PENDING note above. Run on the operator's machine at `3964db2c4` with real FMP data:
`python -m scripts.refresh_validations --strategies sortino_drawdown --workers 2 --json`
(SPY, 5,505 rows, 2005-01-03..2026-11-19; exit 0, no errors). No gate, threshold or parameter changed.

| Run | Sharpe | PBO | DSR | MaxDD | `deployable` |
|---|---|---|---|---|---|
| 2026-08-21 full-range re-run (old `std()` downside) | 0.706 | 0.067 | 0.985 | 25.3% | True |
| **2026-11-19 (true downside deviation)** | **0.662** | **0.067** | **0.974** | **17.1%** | **True** |

Exact JSON: `{"deployable": true, "pbo": 0.0667, "dsr": 0.9737, "sharpe": 0.6621, "max_drawdown": 0.1710,
"universe_coverage_pct": 1.0}`. Sharpe and DSR fell slightly and MaxDD improved; every gate still has margin
(DSR 0.974 vs the 0.95 bar is the tightest).
Status: **PENDING** until that run is recorded here.

