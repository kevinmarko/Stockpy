# Signal: `dividend_quality`

**File:** `signals/dividend_quality.py`  
**Default weight:** 25.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active  
**Pilot:** Dividend Income (`dividend-income`, `pilots/catalog.py`) — backed by a real,
PBO/DSR-gated backtest (`dividend_yield_edgar_pit` in `scripts/refresh_validations.py`):
a cross-sectional dividend-yield tilt over real SEC EDGAR point-in-time fundamentals
(the raw `dividend_yield` PIT field, used directly). As of 2026-07 this backtest is real
but `deployable=False` — see **Backtest Validation** below.

---

## Rationale

Dividend-paying stocks are a core component of long-term equity portfolios. However,
an unsustainable dividend yield is often a **value trap**: the payout ratio exceeds
earnings (or cash flow), and the company will eventually cut the dividend, causing both
the income stream and the share price to fall simultaneously.

**Academic support:**
- **Lintner (1956)** showed that managers smooth dividends, so a cut is a strong signal
  of deteriorating fundamentals.
- **Arnott & Asness (2003)** "Surprise! Higher Dividends = Higher Earnings Growth"
  found that high *sustainable* dividend yields predict higher future earnings growth,
  while high payout ratios predict lower growth — the inverse of naive yield-chasing.

The 25.0 weight reflects the holding-aware overlay in `engine/advisory.py`: when
`dividend_yield ≥ 4%` OR `dividends_received ≥ $50`, the advisory engine applies a
**dividend hold bias** — even a neutral or slightly negative score results in HOLD
rather than SELL to avoid disrupting a reliable income stream.

---

## Signal Logic

| Condition | Points |
|-----------|--------|
| `dividend_yield > 0` AND `is_dividend_sustainable is True` | +10 pts |
| `dividend_yield > 0` AND `is_dividend_sustainable is False` | −25 pts + WARNING ("Yield Trap Warning (payout ratio over the sustainable limit, or negative earnings)") |
| `dividend_yield > 0` AND `is_dividend_sustainable is None` (payout ratio not reported) | 0 pts — "Dividend sustainability unknown", the module excludes itself |
| `dividend_yield == 0.0` (measured non-payer) | 0 pts, no text |
| `dividend_yield` NaN/missing (not reported) | 0 pts — "Dividend yield not reported" |

**Normalization:** raw points / 25.0.

`is_dividend_sustainable` is computed in `FundamentalDataDTO` (`dto_models.py`) from the
reported payout ratio (FMP `dividendPayoutRatioTTM`, primary; the Yahoo statement-derived
engine `data/yahoo_fundamentals.py` emits NaN when TTM net income ≤ 0). It is tri-state:

* `None` — payout ratio not reported. Unknown, so the module scores 0 (neither the +10
  credit nor the −25 penalty).
* `False` — a **negative** payout ratio (negative earnings: the dividend is not covered by
  earnings at all), a zero payout ratio while a positive yield is reported (no earnings
  cover on record), or a payout at/above the limit: **0.95** for REIT / Real Estate /
  Financial sectors (90% statutory distribution), **0.75** otherwise.
* `True` — `0 ≤ payout <` the limit.

**Changed 2026-11 (scoring-parity plan Phase 2.3).** Before, (a) a negative payout read as
"Sustainable +10" because `payout < 0.75` holds for any negative number — observed for the
loss-making payers ARR, DX, MFA, RWT, ABR, PK, DEI and KRO (KRO's paper entry snapshot shows
`dividend_quality = +10`); they now score −25. (b) An absent payout key defaulted to `0.0`
and also scored +10, while a NaN payout scored −25 "yield trap" — two different verdicts for
the same "not reported" fact; both now score 0. (c) An absent yield defaulted to `0.0` and
the module was silent; it is now excluded with a disclosure (same score). Both the vectorized
path (columns `dividend_yield`, `is_dividend_sustainable`; absent columns mean "not
reported", not `0.0`/`False`) and the per-row path follow this. Pinned by
`tests/test_signals_graham_dividend.py`.

**Scale notes** (from the Yahoo engine's frozen contract): `dividendYield` is emitted as a
**fraction** (e.g. `0.0257`, not `2.57`) and is consumed as-is (not re-normalised);
`payoutRatio` uses `abs()` of the "Cash Dividends Paid" cash-flow line (a negative outflow)
over TTM net income, so the sign is always positive.

---

## Interaction with the Dividend Hold Bias (Advisory Overlay)

The holding-aware overlay in `engine/advisory.py` independently applies a **Case B**
hold bias:

> If a symbol has `dividend_yield ≥ 4%` OR `dividends_received ≥ $50` AND the
> composite score is below the BUY threshold, the advisory action is forced to HOLD
> rather than SELL. The rationale explicitly cites the dividend income.

`dividends_received` counts only income earned by the shares still held (since 2026-12-30);
it is unknown (no $50 rule, no cost adjustment) when the fill history can't prove the split.

This means a stock with a 5% sustainable yield will show `+10pts` from this module
AND receive a HOLD floor from the overlay — two independent reinforcing mechanisms.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| Payout ratio not available (vendor NaN or absent) | `is_dividend_sustainable = None` → 0 pts, "sustainability unknown" (was −25 for NaN / +10 for an absent key before 2026-11). |
| Negative payout ratio (loss-making payer) | `is_dividend_sustainable = False` → −25 pts (was +10 before 2026-11). |
| Dividend yield not reported | 0 pts, "Dividend yield not reported". |
| Dividend announced but not yet reflected in yfinance | Signal may fire a false "no yield" (0 pts) one period before the ex-dividend date. |
| Payout > 100% but dividend not yet cut | Signal correctly warns, but the equity may still appreciate if the market believes the cut is coming. |

---

## Empirical Notes

- The −25 pts penalty for unsustainable dividends is intentionally asymmetric vs. the
  +10 pts reward. This reflects that yield-trap collapses (e.g. GE 2018, AGNC during
  rate spikes) tend to be sudden and severe — the option value of avoiding a 30–50%
  capital loss outweighs the cost of missing a few months of yield.
- For AGNC (a mortgage REIT): the platform tracks `dividends_received` from the
  Robinhood account snapshot, so a long-held AGNC position accumulating real dividend
  income will have its HOLD bias reinforced every cycle, even if the paper price
  fluctuates below cost basis.

---

## Backtest Validation (`dividend_yield_edgar_pit`, 2026-07)

The `dividend_yield_edgar_pit` adapter (same 10 fixed EDGAR-fixture-matched tickers as
`deep_value_edgar_pit`, long-only top-half equal-weight `dividend_yield` tilt, 1
variant) had its registry turnover corrected from 0.05 to 0.01, empirically measured at
0.119%/day averaged over the full 20-year backtest (8 discrete rebalance events total).

| Metric | Before | After | Gate |
|---|---|---|---|
| Sharpe | -0.082 | 0.222 | needs > 0.50 — **still FAILS** |
| PBO | 0.000 | 0.000 | < 0.50 ✅ |
| DSR | 1.000 | 1.000 | > 0.95 ✅ |
| MaxDD | 25.7% | **12.2%** | < 30% ✅ (was already passing) |
| `deployable` | False | **False (honest)** | |

**Verdict:** MaxDD is fully fixed by the turnover correction alone. Sharpe stays
honestly below the gate for the same class of reason as its sibling `graham_value` /
`deep_value_edgar_pit` fix, but manifesting as a *time* gap rather than a *ticker* gap:
real `dividend_yield` EDGAR point-in-time coverage only exists from 2024-02 onward —
95.5% of the 20-year backtest window is forced-flat — and JNJ/XOM/GE have zero coverage
of this field at any date. Restricted to only its genuinely covered ~11-month window,
the strategy's raw Sharpe is a strong 1.40; the full-series number is a dilution
artifact of backtest-window length against real, but recent-only, PIT coverage — not
evidence the underlying yield-quality thesis is weak. A trend overlay (gated on the
book's own trailing return, not an external SPY series) was tested across 4 lookback
windows and measurably *hurt* performance every time — an already-thin 228-active-day
sample means any additional filter removes real signal, not noise — so it was rejected
with evidence rather than assumed to help.

See [PR #314](https://github.com/kevinmarko/Stockpy/pull/314) and
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for the
full 12-strategy series this fix was part of.


### 2026-11-17: missing-data scoring change and the validation replays

`dividend_yield_edgar_pit` is a raw-yield tilt and does not call this module, so its gate is
unaffected. `signal_replay_balanced_blend` replays this module's `compute()` on EDGAR-PIT DTOs
that never carry a payout ratio: every replayed payer moves from −25 (NaN payout → "yield
trap") to 0. That backtest was not re-run with this change; re-run
`python -m scripts.refresh_validations --strategies signal_replay_balanced_blend` before citing
its last result.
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

### 2026-08-18 Full Validation Run (`dividend_yield_edgar_pit`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.7025 |
| **PBO** | 0.0000 |
| **DSR** | 0.9994 |
| **Max Drawdown** | 19.31% |
| **Deployable** | ✅ True |


*Note: The 2026-08-17 run verifies stability following a systemic parser fix. The `Deployable: False` outcome and its underlying causal reasoning remain exactly as previously documented.*

## Module paper sleeve (`module/dividend_quality`)

**2026-11-30: the sleeve now trades.** The module scores +0.4 (sustainable payer), 0 (measured non-payer) or -1 (yield trap) (live 2026-11-30: 72 / 24 / 25 of 121). Before this date `execution/module_sleeves.py::select_top_k` treated more than K tied positives as "no cross-sectional dispersion" and skipped the module, although its positives are a real selection against its zeros and negatives. Now only a module that scores every symbol the same is market-level; the K names are drawn from the tied top score, names the sleeve already holds first, then a per-session hash (the tie is disclosed in the selection's `note`). Paper only; the score itself is unchanged. See `.claude/module_sleeve_coverage_walkthrough.md`.
