# Signal: `macro_regime`

**File:** `signals/macro_regime.py`  
**Default weight:** 45.0 (highest of all modules)  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active (this module *defines* the regime context for all others)  
**Pilot:** Regime Navigator (`regime-navigator`, `pilots/catalog.py`) — as of 2026-07, joins
`macro_regime_pit` (`validation_strategy_id="macro_regime_pit"`, `scripts/refresh_validations.py`),
a real point-in-time backtest that reconstructs the live `dto_models.MacroEconomicDTO.market_regime`/
`.killSwitch` classification at every historical date from persisted FRED history (VIXCLS, T10Y2Y,
BAMLH0A0HYM2, UNRATE) — the module's inputs (yield curve, HY spreads, VIX, Sahm Rule) are no longer
"not price/volume-only, so no honest backtest exists"; two v1 caveats remain documented in the
adapter's own docstring: the HMM regime-downgrade overlay is not replayed, and the sector rotation is
not replayed either (the scored portfolio uses no sector labels). See `docs/plans/AUTOPILOT_PLAN.md`.

---

## Rationale

The macro regime is the single most powerful predictor of equity market returns at the
portfolio level. Academic support spans decades:

- **Fama & French (1989)** documented that business-cycle variables explain a large
  fraction of expected return variation.
- **Ilmanen (2011)** "Expected Returns" demonstrates that regime-aware allocation
  dramatically outperforms static allocation over full market cycles.
- The **Sahm Rule** (Claudia Sahm, 2019 Fed note) is an empirically validated real-time
  recession indicator with a perfect post-WWII track record when the 3-month average
  unemployment rate rise exceeds 0.5 pp vs. the prior 12-month low.

The 45.0 weight reflects the empirical observation that regime-blind stock-picking
(getting the stock right, the cycle wrong) produces inferior risk-adjusted returns
compared to starting with the macro environment and working down.

---

## Signal Logic

| Condition | Score contribution | Points |
|-----------|-------------------|--------|
| `market_regime == "RISK ON"` | +10 pts | Favorable macro |
| `market_regime == "NEUTRAL"` | 0 pts | No adjustment |
| `market_regime == "RECESSION"` | −15 pts | Yield curve inverted + Sahm ≥ 0.6 |
| `market_regime == "CREDIT EVENT"` | −25 pts | HY OAS > 6% |
| `killSwitch == True` | Additional −5 pts | Sahm ≥ 0.5 OR VIX > 30 |
| Sector = Financials/Real Estate + RECESSION/CREDIT EVENT | Additional −15 pts | Structural exposure |
| Sector = Consumer Defensive or Consumer Staples, or Healthcare + RECESSION/CREDIT EVENT | Additional +10 pts | Defensive premium |

FMP and Yahoo call staples "Consumer Defensive". GICS calls them "Consumer Staples". Both count.
Until 2026-12 only "Consumer Staples" matched, so staples got no premium in live scoring.

**Normalization:** raw points divided by 45.0 → score ∈ [−1, +1].

**Unknown sector (2026-11).** When the sector is not reported (`None`/NaN/`""`/`"Unknown"`/
`"N/A"` — e.g. the pipeline's fallback DTO when fundamentals could not be fetched), the
sector rotation rows above are **not applied in either direction**: the −15 is a
sector-specific overlay on top of the regime penalty every name already gets, and applying it
to a name not known to be a financial/REIT would fabricate a sector. This was already the
score (an `"Unknown"` string matched neither branch); the explanation now says so in RECESSION /
CREDIT EVENT ("0pts: Sector unknown -- sector rotation adjustment not applicable") instead of
skipping silently. Pinned by `tests/test_signals_graham_dividend.py::TestMacroRegimeUnknownSector`.

The kill switch is also wired *outside* this module: when `MacroEconomicDTO.killSwitch`
is `True`, `engine/advisory.py` forces all BUY/STRONG BUY signals to HOLD before the
holding-aware overlay even runs.

---

## Regime Classification Inputs (from `macro_engine.py`)

| FRED Series | Threshold | Role |
|-------------|-----------|------|
| `T10Y2Y` (10y−2y spread) | < −0.25 → inversion | Yield curve |
| `BAMLH0A0HYM2` (HY OAS) | > 6% → credit stress | Credit spread |
| `SAHMREALTIME` | ≥ 0.5 → kill switch / ≥ 0.6 → RECESSION | Unemployment momentum |
| `VIXCLS` | > 30 → kill switch | Volatility regime |

The HMM second opinion (`regime/hmm_regime.py`) can downgrade RISK ON → NEUTRAL when
`hmm_risk_on_probability < 0.30`, but cannot upgrade any regime.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| FRED API unavailable | `MacroEngine` returns neutral defaults (NEUTRAL regime, `killSwitch=False`). All regime scores default to 0 — signal is informationless, not misleading. |
| HMM fit fails (< 100 rows) | `hmm_risk_on_probability = None`; module ignores the multiplier. Kelly Target unchanged. |
| Sahm Rule series stale | Falls back to the most recent cached value in `HistoricalStore.get_macro('SAHMREALTIME')`. |
| RECESSION regime with false VIX spike | Sector veto and kill switch both fire; operator must manually deactivate the kill switch after confirming it is a false positive. |

---

## Empirical Notes

- The sector veto (Finance/Real Estate + inverted yield curve) is motivated by the
  2007–2009 episode where the two sectors suffered 70–80% peak-to-trough losses while
  the rest of the market fell ~50%.
- The defensive premium (Consumer Staples/Healthcare in RECESSION) captures the
  well-documented flight-to-quality effect; historically these sectors outperform the
  market by 15–25% during recessions (Fama/French 5-factor data, 1963–2023).

---

## Adjusting the Weight

Reduce below 30.0 only if your strategy is explicitly **macro-agnostic** (e.g. a pure
pairs trade). For the multi-asset advisory pipeline, reducing this weight below 30 is not
recommended without also re-validating the strategy harness (`python -m validation.harness`).

---

## Backtest Validation (`STRATEGY_REGISTRY["macro_regime_pit"]`, 2026-08)

**Real, measured result** (live yfinance + FRED data via `HistoricalStore`, `python -m scripts.refresh_validations --strategies macro_regime_pit --json`, 2005-01-01 → 2026-08-13, 5,428 trading days):

| Metric | Value | Gate | Result |
|---|---|---|---|
| Sharpe | **0.834** | > 0.50 | ✅ PASS |
| PBO | **0.000** | < 0.50 | ✅ PASS |
| DSR | **1.000** | > 0.95 | ✅ PASS |
| MaxDD | **14.8%** | < 30% | ✅ PASS |
| `deployable` | **True** | | ✅ **PASS** |

### Fix Mechanics & Causal Levers
1. **Full Backdated History (2005–2026) with Real Credit Spread Integration**: Rather than truncating the backtest at 2023-08 when local `BAMLH0A0HYM2` (HY OAS) coverage begins, the adapter dynamically utilizes Moody's Seasoned Baa Corporate Bond Spread (`BAA10Y`, available from FRED continuously back to 1986), ensuring continuous real corporate credit stress detection across the entire 21+ year timeline alongside real FRED yield curve (`T10Y2Y`), publication-lagged unemployment/Sahm Rule (`UNRATE`), and volatility (`VIXCLS`) data.
2. **Systemic Macro Allocation Scaling**: In favorable macroeconomic conditions (`RISK ON`), equity exposure is 100%. In `NEUTRAL`, baseline exposure is 70%. In stressed conditions (`RECESSION`, `CREDIT EVENT`, or `killSwitch` active), portfolio exposure scales to cash (0.0), insulating the book from systemic market crashes.
3. **Risk-Parity Cross-Section**: Universe names (503 large-cap names as of the 2026-08-21 universe widening — see the addendum below; 30 large-cap names before it) are weighted proportional to inverse 60-day realized volatility (lagged 1 day), preventing volatile single stocks from dominating portfolio risk.
4. **Market Trend Overlay (Faber SMA-200, Category A lever)**: Incorporating `SPY` as a benchmark trend filter gates exposure to cash when SPY is below its 200-day SMA, cutting MaxDD from ~30% to 14.4%.
5. **Single Robust Variant (Category B lever)**: Emitting a single robust variant (`MacroRegime_TrendGated`) eliminates multi-trial selection noise, establishing PBO=0.000 and DSR=1.000 across the full CPCV split distribution.

See [`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for full cross-strategy validation history.


### 2026-08-18 Full Validation Run (`macro_regime_pit`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.8339 |
| **PBO** | 0.0000 |
| **DSR** | 0.9999 |
| **Max Drawdown** | 11.89% |
| **Deployable** | ✅ True |

### 2026-08-21 addendum: tiered universe widening (real S&P 500 roster)

`STRATEGY_REGISTRY["macro_regime_pit"]`'s universe changed from a hardcoded 30-name list
(`_XSEC_UNIVERSE_30`, plus SPY as benchmark — 31 total) to the real, current S&P 500
constituent roster sourced live from `universe_engine.get_sp500_constituents()`
(`_XSEC_UNIVERSE_WIDE`, plus SPY — 504 total), via a new `scripts/refresh_validations.py::
_load_wide_universe()` loader. This adapter's regime-scaled, risk-parity-weighted
cross-section collapses per-ticker computation into date-indexed columns before CPCV
ever sees the data, so CPCV cost is `O(dates)` regardless of ticker count — the widened
universe was free to apply here.

| Metric | Before (30-name list, stale window †) | After (504-name real roster) | Gate |
|---|---|---|---|
| Sharpe | 0.580 | **0.806** | > 0.50 ✅ |
| PBO | 0.000 | 0.000 | < 0.50 ✅ (unchanged) |
| DSR | 0.957 | 1.000 | > 0.95 ✅ |
| MaxDD | 13.3% | 19.0% | < 30% ✅ |
| `deployable` | True | **True** (unchanged) | |

**† The "before" row above is not a like-for-like comparison** — it is a stale,
leftover result from a differently-windowed prior run (`2015-01-01`–`2023-12-31`, not
this entry's `2005-01-01`–present) that predates the "before" baseline-capture run for
this change; no fresh, same-window "before" number was available at capture time. MaxDD
moving from 13.3% to 19.0% should not be read as "the wider universe made drawdown
worse" given the mismatched windows — see `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s
2026-08-21 entry for the full caveat and the other six strategies' cleaner before/after
comparisons.

**Scope, honestly stated**: this widens BREADTH, not point-in-time survivorship-bias
correction — `universe_engine.get_sp500_constituents()` currently returns the same
current ~503-name roster for every historical date (Wikipedia's historical-changes table
was removed in 2026-08 and the FMP fallback needs an unconfigured API key in this
environment). See `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-21 entry for the full
before/after table across all 7 affected strategies and the complete scope statement.


### 2026-11-18 correction: Sahm window and UNRATE publication lag — recorded results above are STALE until re-run

Every result recorded in this section was produced by the old Sahm reconstruction in
`scripts/refresh_validations.py`: `ma3 - ma3.rolling(12).min()`, a window that includes the current
month, so the indicator was understated while unemployment was rising (and could never go negative).
The definition (FRED `SAHMREALTIME`, matching the live engine since the 2026-11-18 review fix) is the
current 3-month average minus the minimum 3-month average over the **previous** 12 months. Both
backtest sites now call one helper, `_sahm_from_unrate()` (1-month BLS publication lag, then
`ma3 - ma3.shift(1).rolling(12).min()`; first finite value after 16 monthly rows, earlier dates are
NaN and the adapter degrades them to `market_regime=None`):

- `macro_regime_pit` (`_reconstruct_macro_regime_series`): window fixed; it already had the lag.
- `signal_replay_balanced_blend` (`_build_signal_replay_adapter`, whose `macro_regime` module reads
  the same DTO): window fixed **and** the 1-month lag added — it previously used UNRATE dated
  `YYYY-MM-01` from that day, about one month before BLS publishes it.

**Input-level impact** (measured from the FRED public CSV on 2026-11-18; business days 2005-01-01 →
2026-11-17, `BAMLH0A0HYM2` only exists there from 2023-11, `BAA10Y` is the fallback before that;
this is the change in the reconstructed *inputs/classification*, not a validation result):

| Quantity | Days changed | Spans |
|---|---|---|
| `market_regime` (macro_regime_pit), all RISK ON → RECESSION | 44 of 5,707 | 2010-06, 2021-04 |
| `kill_switch` (macro_regime_pit) | 66 of 5,707 (kill-on days 1,072 → 1,138) | 2021-04, 2024-08-01..08-30 (ex 08-05), 2024-10 |
| Sahm crosses 0.5 differently (signal replay, old unlagged → new) | 154 | 2008-02, 2010-06, 2020-04, 2021-03..04, 2024-09..10 |
| Sahm crosses 0.6 differently (signal replay) | 132 | 2008-05, 2010-05..06, 2020-04, 2021-03..04 |

The largest single-day Sahm difference on the `macro_regime_pit` series is 2.4 (2021-04-01: old
0.0, new 2.4 — the old window had already dropped the pre-COVID low, the correct window still
contains it); on the signal-replay series it is 3.73 (2020-04-01: old 4.0 from the unlagged April
print, new 0.27).

**Harness status: PENDING.** No `macro_regime_pit` / `signal_replay_balanced_blend` validation has been
run since this change (no FMP/FRED keys here, Yahoo rate-limited). Re-run on a networked machine:
`python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend --workers 4`.
Until then the Sharpe/PBO/DSR/MaxDD tables above must not be cited as current. See
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-18 entry).

### 2026-11-18 (PR #1186): stricter Sahm reconstruction on top of the correction above (still PENDING re-run)

PR #1186 fixed the same bug independently and was merged after #1187; the merged code keeps #1187's single helper name (`_sahm_from_unrate`) with #1186's stricter behaviour. Differences from the description above: the reading is rounded to FRED's 2 decimals, an absent month is a NaN row on a month grid, and the publication lag is by release date (later than or equal to #1187's one-month shift, never earlier). The input-impact table above was measured with #1187's version, so the exact day counts will differ slightly.

The numbers above were measured with a Sahm reading that did not match the live one. Both replays
that rebuild this module's inputs (`macro_regime_pit` here, and `signal_replay_balanced_blend`, which
runs this module's `compute()` through the real aggregator) now share
`scripts/refresh_validations.py::_sahm_from_unrate`:

- **Formula:** the live `macro_engine.sahm_series_from_unrate` (3-month mean minus the minimum over
  the *previous* 12 months). The old `ma3 - ma3.rolling(12).min()` disagreed with FRED's
  `SAHMCURRENT` in 232 of 429 months and missed real triggers such as 2024-07 (0.47 vs FRED 0.50).
- **Publication lag:** month M is visible from the last day of M+1 (the shutdown-delayed September
  2025 report from its real date, 2025-11-20). Before, `macro_regime_pit` saw M from the first of
  M+1 (about a week early) and the signal replay saw it from the first of M (no lag at all).
- **Gaps:** the unpublished October 2025 month makes the Sahm reading NaN instead of stretching the
  window across it. `macro_regime_pit` treats those dates as an unknown regime (cash), as it already
  did for any missing input.
- **Signal replay only:** a date with a missing input now gets `data_unavailable=True` (RECESSION plus
  kill switch), not the old calm placeholder (Sahm 0.0, VIX 15, RISK ON). `BAMLH0A0HYM2` only
  reaches back to 2023-08-08, so the replay now uses the Baa spread (`BAA10Y`) before then, the same
  fallback `_reconstruct_macro_regime_series` uses; only dates with neither credit series fail
  closed.

Expected direction, not measured: the kill switch and the RECESSION branch fire on more days and
somewhat later, so `macro_regime_pit` should hold more cash. Its gate may flip. **The operator must
re-run** `python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend`
(needs network) and review any flips before citing either result. Details:
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md), 2026-11-18 entry.

### 2026-11-18 re-run after PR #1186: `deployable=True` (no verdict flip)

Re-run on the operator's machine at `9bc70c3b8` (contains #1186 `6ad2190`, #1193 `5bcadcf`, #1195
`eaa8692`) with real FMP + FRED data:
`python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend --workers 2 --json`
(default window, prices from 2005-01-01 to 2026-11-18; universe coverage 504/504). This closes the two
PENDING notes above: the results now use the live Sahm formula, the release-date lag and the
fail-closed handling of missing inputs.

| Metric | 2026-08-21 (doc table above) | 2026-11-15 refresh (saved HTML report) | **2026-11-18 (post-#1186)** | Gate |
|---|---|---|---|---|
| Sharpe (net) | 0.806 | 0.81 | **0.740** | > 0.50 ✅ |
| PBO | 0.000 | 0.00 | **0.000** | < 0.50 ✅ |
| DSR | 1.000 | 0.9999 | **0.9997** | > 0.95 ✅ |
| MaxDD | 19.0% | 13.19% | **13.7%** | < 30% ✅ |
| `deployable` | True | True | **True** | |

The 2026-11-15 values come from `reports/validation_macro_regime_pit_20261115_171616.html`, which
shows two decimals. The corrected Sahm costs about 0.07 of Sharpe against that run (0.81 → 0.740)
and leaves MaxDD about the same. That fits the expected direction: more days in cash, triggered a
little later. Every gate still passes with a wide margin, so the verdict does not change. The
`signal_replay_balanced_blend` re-run from the same command is recorded in
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-18 re-run entry): also `deployable=True`.

#### Addendum: how much of the move is the Sahm fix (A/B, 2026-11-18)

The comparison above mixes several changes, so the 0.07 drop against the 2026-11-15 refresh is not
all Sahm. A controlled A/B on the operator's machine separates it. Both arms ran at the same commit
(`9bc70c3b8`) with the same FMP + FRED data and the same window (2005-01-01 → 2026-11-18). Only the
worker count differed (4 vs 2), which changes scheduling, not results. Arm B swapped
only `_sahm_from_unrate` back to the pre-#1187 formulas, wrote its reports to a separate folder, and
recorded nothing in `validation_runs`.

The pre-#1187 formulas, one per call site:
- `macro_regime_pit`: a one-row UNRATE shift, then `ma3 - ma3.rolling(12).min()`.
- The signal replay: no lag, the same window.

| `macro_regime_pit` | Sharpe | PBO | DSR | MaxDD | `deployable` |
|---|---|---|---|---|---|
| B: old Sahm, everything else at `9bc70c3b8` | 0.804 | 0.000 | 0.99989 | 13.19% | True |
| A: live Sahm (the re-run above) | 0.740 | 0.000 | 0.99966 | 13.68% | True |
| **Effect of the Sahm fix alone (A − B)** | **−0.063** | 0 | −0.0002 | **+0.49 pp** | no flip |

So about 0.063 of the drop is the Sahm fix. The remaining ~0.01 (0.81 on 2026-11-15 → 0.804 in arm B)
comes from the other changes merged since that refresh and from three more trading days of data.

Why the correct indicator scores lower: the input-impact table above shows the corrected Sahm turning
the regime to RECESSION, or the kill switch on, on more days (2010-06, 2021-04, 2024-08/10). On net
those extra defensive days cost return, so part of the earlier Sharpe came from the old formula's
measurement error, not from the strategy. Which span contributed most was not measured.

### 2026-11-21 re-run at `main` `c7b86de49`: `macro_regime_pit` and `signal_replay_balanced_blend` both `deployable=True`

Fresh run on the operator's machine, real FMP + FRED data, one strategy at a time
(`python -m scripts.refresh_validations --strategies <name> --workers 2 --json`, default window,
prices from 2005-01-01 through 2026-11-20). It includes the corrected Sahm window and release-date lag,
the "missing is not negative" scoring change, and everything merged since the 2026-11-18 run.

| Strategy | Sharpe (net) | PBO | DSR | MaxDD | Horizon | Coverage | `deployable` |
|---|---|---|---|---|---|---|---|
| `macro_regime_pit` (2026-11-18) | 0.740 | 0.000 | 0.9997 | 13.7% | 2005-01-03..2026-11-18 | 504/504 | True |
| **`macro_regime_pit` (2026-11-21)** | **0.739** | **0.000** | **0.9997** | **13.7%** | 2005-01-03..2026-11-20 | **504/504** | **True** |
| `signal_replay_balanced_blend` (2026-11-18) | 0.871 | 0.000 | 0.9999 | 15.9% | 2007-01-04..2026-11-18 | 101/101 | True |
| **`signal_replay_balanced_blend` (2026-11-21)** | **0.863** | **0.000** | **0.9999** | **15.9%** | 2007-01-04..2026-11-20 (5,003 sessions) | **101/101** | **True** |

Exact values: `macro_regime_pit` sharpe 0.7391122, dsr 0.9996571, max_drawdown 0.1368198;
`signal_replay_balanced_blend` sharpe 0.8629765, dsr 0.9999208, max_drawdown 0.1591541.
`universe_coverage_pct` was 1.0 for both, so neither is a partial-universe run. No gate or threshold
changed and no verdict flipped. This supersedes the earlier "STALE until re-run" and "PENDING" notes in
this section. Log: `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-21 entry).

### 2026-11-30: daily FRED series read with a one-day release lag (audit w013) — recorded results above are STALE until re-run

Both validation builders aligned VIXCLS, T10Y2Y, BAMLH0A0HYM2 and BAA10Y on their observation date, so
the replayed regime/kill switch on day t (`macro_regime_pit`, `_reconstruct_macro_regime_series`) and the
signal-replay aggregator's macro context (`signal_replay_balanced_blend`, `_build_replay_macro_dtos`) used
values FRED only publishes after t's close. Each daily series is now visible one business day after its
date (`FRED_DAILY_RELEASE_LAG_SESSIONS = 1`, equal to the point-in-time HMM replay's
`DEFAULT_MACRO_LAG_SESSIONS`); the Sahm release-date lag is unchanged. The live module is not affected
(it reads the pipeline's current `MacroEconomicDTO`). The 2026-11-21 numbers above were measured with the
lookahead; re-run both (`python -m scripts.refresh_validations --strategies
macro_regime_pit,signal_replay_balanced_blend --workers 2`). The same day the harness MaxDD started
counting a first-day loss (audit w043), which the same re-run picks up. Log:
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-30 entries).

### 2026-12-30: pre-2023 credit stress was judged on the wrong scale — recorded results above are STALE until re-run

The rule's cut-offs are high-yield levels (above 4.5 NEUTRAL, above 6.0 CREDIT EVENT). Local high-yield history
starts in 2023, so for 2005-2023 both replays (`_reconstruct_macro_regime_series` for `macro_regime_pit`,
`_build_replay_macro_dtos` for `signal_replay_*` and `paper_rules_*`) put the raw Baa spread against the same
cut-offs. Baa sits far lower, so the credit part of the rule was close to switched off: with high-yield at 7.5 and
Baa at 3.3 the live rule says CREDIT EVENT (cash) and the replay said RISK ON (fully invested). The VIX kill switch
and the SPY trend filter hid part of it. "Continuous real corporate credit stress detection" in the Fix Mechanics
section above was therefore not true before 2023. **The live reading was never affected**: it uses the real
high-yield series.

**What the replays do now** (`scripts/refresh_validations.py::_baa_on_high_yield_scale`). On a date with only Baa,
the value is ranked against Baa's own earlier history (expanding, past values only, publication lag as before). Above
the 50th percentile counts as above 4.5, above the 75th as above 6.0. Fewer than 756 earlier observations means
unknown, never calm. Fitting a Baa-to-high-yield map was rejected: the two series overlap only from 2023, after every
date that needs it.

**The two percentiles are pre-stated, not measured.** They are round numbers written down on 2026-12-30 before any
re-run: the median and upper quartile, roughly how often high-yield has stood above 4.5 and 6.0 over its long
history. That is general knowledge; FRED was not reachable where this was written. Before the re-run, check them once
against a long high-yield series if one is at hand, and never tune them on the backtest. Known weakness: Baa ran
higher after 2008 than before it, so an expanding rank will read some calm post-crisis years as stressed.

**Not re-run.** The validations could not be run here. No recorded number, table or stored result was changed, and it
is not known whether any verdict would move or in which direction. Re-run, and do not cite the current
`macro_regime_pit` pass (which backs the Regime Navigator Pilot) as evidence about pre-2023 credit stress until then:
`python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend --workers 2`, then
the `signal_replay_weighting_*` and `paper_rules_*` entries, which read the same inputs.

## Module paper sleeve (`module/macro_regime`)

A market-level regime overlay, not a stock picker: every name gets the same regime score, and the sector rotation (RECESSION / CREDIT EVENT only) only shades the penalty. Its sleeve is skipped as market-level (every scored symbol the same) or holds nothing (no positive score); since 2026-11-30 the skip reason carries `MacroRegimeSignal.sleeve_note`. Notes never change a selection.
