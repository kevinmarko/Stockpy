# Signal: `graham_value`

**File:** `signals/graham_value.py`  
**Default weight:** 15.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active  
**Pilot:** Deep Value (`deep-value`, `pilots/catalog.py`) — backed by a real,
PBO/DSR-gated backtest (`deep_value_edgar_pit` in `scripts/refresh_validations.py`): a
Price-to-Book "cheapness" tilt over real SEC EDGAR point-in-time fundamentals
(`value_score = 1/pb_ratio`, deliberately not a literal Graham Number reconstruction —
see the adapter's own docstring for why). As of 2026-07 this backtest is real but
`deployable=False` — see **Backtest Validation** below.

---

## Rationale

Benjamin Graham's intrinsic value formula (from "The Intelligent Investor", 1949 revised
edition) provides a simple, durable floor for equity valuation:

```
Graham Number = √(22.5 × EPS × BVPS)
```

Where:
- `EPS` = trailing twelve-month earnings per share
- `BVPS` = book value per share
- `22.5` = 15× P/E × 1.5× P/B (Graham's upper limits for "fair value")

A price below the Graham Number implies a stock is priced as if the market assigns no
premium for growth, intangibles, or franchise value — a classic margin-of-safety condition.

**Academic support:**
- Graham & Dodd (1934) "Security Analysis" introduced the margin-of-safety concept that
  underpins modern value investing.
- **Oppenheimer (1984)** tested Graham's criteria empirically, finding that stocks meeting
  his combined P/E + P/B criteria significantly outperformed the market over 1971–1980.
- **Greenblatt (2005)** "The Little Book That Beats the Market" provides a more modern
  academic validation of value/quality screens related to Graham's framework.

---

## Signal Logic

| Condition | Points |
|-----------|--------|
| `graham_number > 0` AND `graham_number > current_price` | +15 pts — undervalued |
| `graham_number > 0` AND `graham_number ≤ current_price` | −10 pts — overvalued vs Graham |
| `graham_number == 0.0` (imaginary root — a **measured** non-positive EPS or BVPS) | −5 pts — no intrinsic value computable |
| `graham_number` NaN/missing (EPS or BVPS **not reported**: fetch failure, ETF, fund) | 0 pts — "Graham value unavailable", the module excludes itself |

**Normalization:** raw points / 15.0.

**Missing is not negative (2026-11, scoring-parity plan Phase 2.3).** Before this change a
missing EPS or book value was coerced to `0.0` (`FundamentalDataDTO.from_raw_dict`'s
`info.get(k, 0.0)`, the pipeline's all-zero fallback DTO, and `vec_df`'s `else 0.0`), so it
scored −5 exactly like a real loss-maker. Measured in the operator DB: 13 of 23 paper entry
snapshots carried `graham_value = −5`, and 7 of those (MS, AMAT, AM, MPC, AMD, SITM, PACH) had
positive EPS and book value in `fundamentals_history` — their fundamentals were simply missing
that cycle. `FundamentalDataDTO.graham_number` is now NaN when not computable and `0.0` only
for a measured non-positive input (a measured negative EPS decides `0.0` even when book value
is missing, since no positive Graham value can exist). Both the vectorized
(`compute_vectorized`, column `graham_number`; an absent column is all-unavailable) and per-row
paths score NaN as 0. Decision impact: names with missing fundamentals move by +5 points of 15
(−5 → 0). Pinned by `tests/test_signals_graham_dividend.py`.

The −5 pts for an imaginary Graham Number is modest because a negative EPS or negative
book value can be a sign of a high-growth company (e.g. Amazon pre-2002) rather than
distress — but it earns no valuation credit until it generates positive earnings.

---

## Computation in `processing_engine.py`

The Graham Number is computed by `calculate_fundamental_metrics()` as:

```python
import math
if eps > 0 and bvps > 0:
    graham_number = math.sqrt(22.5 * eps * bvps)
else:
    graham_number = 0.0  # imaginary — no real root
```

Inputs (`eps` = `trailingEps`, `bvps` = `bookValue`) come from `FundamentalDataDTO.from_raw_dict()`,
fed by the **Yahoo statement-derived fundamentals engine** (`data/yahoo_fundamentals.py` →
`YahooFundamentalsProvider`, the primary source; raw yfinance `.info` is the emergency fallback).
Finnhub is no longer a fundamentals source. The DTO normalises any residual string fields
(currency symbols, `%`, `"N/A"`) before passing them to calculations.

Both inputs are in the price's currency. A foreign company reports them in its home currency, so the mappers convert through the vendor's own ratio or return NaN. See `docs/known_issues/foreign_company_per_share_currency_2026_12.md`.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| EPS or BVPS not reported (vendor gap, fetch failure, ETF) | `graham_number = NaN` → 0 pts, "Graham value unavailable" (was `0.0` → −5 pts before 2026-11). |
| Fundamentals stale (> 1 day, per `FUNDAMENTALS_REFRESH_DAYS`) | `HistoricalStore` returns cached values. Signal may lag 1 quarter on earnings releases. |
| Highly negative EPS (severe loss) | −5 pts regardless of book value — consistent with Graham's requirement for positive earnings. |
| Graham Number applies poorly to banks / financials | Book value is meaningful for banks but EPS can be distorted by loan-loss provisions. The `macro_regime` sector veto partially mitigates this during adverse credit conditions. |
| Current price not reported, positive Graham number (2026-11-25) | No comparison is possible: 0 pts as before, now disclosed as `PRICE_UNAVAILABLE_EXPLANATION` ("0pts: Graham value not compared (current price not reported)") on both scoring paths. `is_missing_input` reads it (and `UNAVAILABLE_EXPLANATION`) so the 0.0 never enters the IC panel or the module sleeves ([`ic_panel_placeholder_scores_2026_11.md`](../known_issues/ic_panel_placeholder_scores_2026_11.md)). |

---

## Limitations and Known Gaps

- **Growth stocks**: Graham explicitly excluded companies with P/E > 15, which excludes
  most growth stocks by design. For AAPL, MSFT, NVDA, the Graham Number will almost
  always be below market price, resulting in a permanent −10 pts penalty. This is a
  feature, not a bug — those names rely on other signals (momentum, multifactor, forecast)
  for their thesis.
- **Financial companies (banks, insurance)**: Book value is the relevant metric but EPS
  is volatile. The Graham formula can produce wildly different numbers quarter-to-quarter
  for these companies.
- **Intangibles-heavy companies**: Graham's formula uses book value, which excludes
  intangible assets (brand, IP, software). Modern value investors often use an adjusted
  book that adds back amortised intangibles — this adjustment is not currently implemented.

---

## Empirical Notes

- In the reconstructed closed-trade population (from Robinhood filled-order history via
  `data/robinhood_orders.py`), the Graham signal has a slightly positive win-rate
  correlation (stocks below Graham Number that were bought tended to outperform), but
  the sample is not large enough to draw firm conclusions for individual tickers.
- Weight of 15.0 reflects that pure Graham value is a useful sanity check but not a
  primary driver in a modern multi-factor context where quality and momentum explain more
  return variation than raw cheapness alone.

---

## Backtest Validation (`deep_value_edgar_pit`, 2026-07)

The `deep_value_edgar_pit` adapter (10 fixed EDGAR-fixture-matched tickers, long-only
top-half equal-weight `1/pb_ratio` tilt, 1 variant) had its registry turnover corrected
from 0.05 (a high-frequency-strategy number) to 0.01, empirically measured at
~0.086%/day — this book only reweights when a new quarterly SEC filing moves a name's
cheapness rank across the top-half median (5 rebalance events in the entire 20-year
backtest).

| Metric | Before | After | Gate |
|---|---|---|---|
| Sharpe | -0.138 | 0.129 | needs > 0.50 — **still FAILS** |
| PBO | 0.000 | 0.000 | < 0.50 ✅ |
| DSR | 1.000 | 1.000 | > 0.95 ✅ |
| MaxDD | 25.7% | **13.1%** | < 30% ✅ (was already passing) |
| `deployable` | False | **False (honest)** | |

**Verdict:** the turnover fix alone provably cannot close the Sharpe gap — swept to
turnover=0 (zero simulated transaction cost) as a diagnostic and even then Sharpe only
reaches ~0.196. Root cause is a real data-coverage ceiling, not a cost-model or
overfitting problem: `pb_ratio` EDGAR point-in-time coverage in the live DB only spans
~2023+ for 7 of the 10 tickers and is entirely absent for T/PG/XOM, forcing zero
exposure across 18 of the requested 20 backtest years. A SPY trend overlay was tested
and *proven* to be a pure no-op before being rejected — 100% of the strategy's
already-scarce active trading days already had SPY above its 200-day SMA, so the gate
could only ever remove days, never add signal. Within its genuinely PIT-covered window
alone, gross Sharpe is a respectable 0.622 — this is a backtest-history-length dilution
artifact, not evidence the underlying Graham/deep-value signal is weak.

See [PR #314](https://github.com/kevinmarko/Stockpy/pull/314) and
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for the
full 12-strategy series this fix was part of.


### 2026-08-18 Full Validation Run (`deep_value_edgar_pit`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.5606 |
| **PBO** | 0.0000 |
| **DSR** | 0.9952 |
| **Max Drawdown** | 24.27% |
| **Deployable** | ✅ True |


*Note: The 2026-08-17 run verifies stability following a systemic parser fix. The `Deployable: False` outcome and its underlying causal reasoning remain exactly as previously documented.*

### 2026-11-17: missing-data scoring change and the validation replays

`deep_value_edgar_pit` does not call this module (it is a `1/pb_ratio` tilt), so the
missing-data change above does not move its gate. `signal_replay_balanced_blend`
(`scripts/refresh_validations.py::_build_signal_replay_adapter`) does replay this module's
`compute()`, and its EDGAR-PIT DTOs never carry a book value — so every replayed
ticker/date moves from −5 to 0 here. That backtest was not re-run with this change; re-run
`python -m scripts.refresh_validations --strategies signal_replay_balanced_blend` before
citing its last result.
**Status: PENDING re-run (needs network: FMP/EDGAR data).** No new result has been
measured; the replay also now applies the aggregator's core-input coverage floor (its
warm-up dates with fewer than 2 of 4 core technical inputs are held at 50). Tracked in
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-17 entry).

The same pending re-run also covers a 2026-11-18 macro fix: the replay's Sahm reading now uses
the live formula with a publication lag, and dates with a missing macro input fail closed to RECESSION plus
kill switch instead of a calm RISK ON placeholder. Before 2023-08-08, where local HY OAS history
starts, the replay uses the Baa spread (`BAA10Y`) like `macro_regime_pit`, so those dates are not
all failed closed. See `docs/signals/macro_regime.md` and the 2026-11-18
entry in `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

**Re-run 2026-11-18 (resolves the PENDING notes above):** `signal_replay_balanced_blend` is still `deployable=True`, now Sharpe 0.871, PBO 0.000, DSR 0.9999, MaxDD 15.9%, universe coverage 101/101. That run covers this missing-data change, the coverage floor and the 2026-11-18 Sahm fix. See `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-18 re-run entry).

**Re-run 2026-11-21 at `main` `c7b86de49`:** `signal_replay_balanced_blend` is still `deployable=True`: Sharpe 0.863, PBO 0.000, DSR 0.9999, MaxDD 15.9%, universe coverage 101/101, horizon 2007-01-04..2026-11-20. See `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-21 entry).

### 2026-11-15 re-run: `deep_value_edgar_pit` is now `deployable=False`

Monthly refresh was overdue (last reports 2026-09-26), so `python -m scripts.refresh_validations --workers 4` was re-run against real FMP data for all 20 registered strategies (universe coverage 100% for every one, so this is not the concurrent-throttling artefact documented in `docs/VALIDATION_STRATEGY_FIX_LOG.md`). No threshold, filter or parameter was changed; this is a measured outcome of extending the sample to 2026-11-13.

| Metric | 2026-09-26 | 2026-11-15 | Gate |
|---|---|---|---|
| Sharpe | 0.528 | **0.494** | > 0.50 ❌ |
| PBO | 0.000 | 0.000 | < 0.50 ✅ |
| DSR | 0.9928 | 0.9892 | > 0.95 ✅ |
| MaxDD | 22.3% | 25.1% | < 30% ✅ |
| `deployable` | True | **False** | |

Source for the 2026-09-26 column: `reports/history/deep_value_edgar_pit_validation_history.jsonl`, 2026-09-26 row (measured: PBO 0.0, DSR 0.9928, Sharpe 0.5281, MaxDD 0.22350).

The only failing gate is Sharpe, by 0.006: it fell from 0.528 (passing by 0.028) to 0.494, with MaxDD also rising from 22.3% to 25.1% (still inside the gate). Reported honestly as `deployable=False`; the gate was not loosened.

## Module paper sleeve (`module/graham_value`)

**2026-11-30: the sleeve now trades.** The module scores +1 (undervalued), -0.67 (overvalued) or -0.33 (no Graham value) (live 2026-11-30: 33 positive, 89 negative of 122). Before this date `execution/module_sleeves.py::select_top_k` treated more than K tied positives as "no cross-sectional dispersion" and skipped the module, although its positives are a real selection against its negatives. Now only a module that scores every symbol the same is market-level; the K names are drawn from the tied top score, names the sleeve already holds first, then a per-session hash (the tie is disclosed in the selection's `note`). Paper only; the score itself is unchanged. See `.claude/module_sleeve_coverage_walkthrough.md`.
