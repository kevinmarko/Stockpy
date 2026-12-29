# Signal: `sector_quality_rank`

**File:** `signals/sector_quality_rank.py`
**Default weight:** 15.0
**Score range:** `[-1.0, +1.0]`
**Regime gate:** Always active (no `is_active_in_regime` override — accrual quality and
gross profitability are not regime-conditional the way e.g. `rsi2_mean_reversion`'s
short-term mean reversion edge is)
**Live inputs:** default **on** since 2026-11-21 (on in the live deployment since
2026-11-20) — `settings.SNEQR_LIVE_QUALITY_FACTS_ENABLED` (see "Live Inputs" below). With
the flag turned off the module is dormant and scores a neutral 0.
**Pilot:** — (no Pilot yet; dormant while the live-input flag is off, matching
`lgbm_ranker`'s "dormant, no Pilot yet" convention)

---

## Rationale

Sector-Neutral Earnings-Quality Rank (SNEQR) combines two independently-documented
quality anomalies into one sector-neutral composite:

- **Sloan, R. G. (1996).** "Do Stock Prices Fully Reflect Information in Accruals and
  Cash Flows about Future Earnings?" *The Accounting Review*, 71(3), 289–315. — the
  accrual anomaly: firms whose reported earnings are propped up by high non-cash
  accruals (earnings that outrun operating cash flow) subsequently underperform firms
  whose earnings are more cash-backed. The market is shown to under-appreciate the
  lower persistence of the accrual component of earnings relative to the cash-flow
  component.
- **Novy-Marx, R. (2013).** "The Other Side of Value: The Gross Profitability Premium."
  *Journal of Financial Economics*, 108(1), 1–28. — gross profit scaled by total assets
  is a cleaner, less-manipulable profitability measure than net-income-based ratios
  (fewer accounting-discretion line items sit between revenue/COGS and the gross-profit
  figure than between revenue and net income) and independently predicts the
  cross-section of returns, especially among "expensive" (high book-to-market) stocks
  that a naive value screen would otherwise avoid.
- **Asness, C., Frazzini, A., & Pedersen, L. H. (2019).** "Quality Minus Junk." *Review
  of Accounting Studies*, 24(1), 34–112. — the sector/industry-neutral ranking
  mechanism this module borrows. Their QMJ construction ranks quality *within* an
  economically comparable peer group (their paper uses country and industry
  neutralization) rather than pooling raw scores across the whole cross-market
  universe, because "high quality for a bank" and "high quality for a software company"
  are not comparable on the same raw scale — different sectors have structurally
  different accrual and margin norms.

### Distinction from `signals/multifactor.py`'s `Quality_Z`

`multifactor.py`'s `Quality_Z` is the mean of `{returnOnEquity, operatingMargins,
grossMargins}` (or a `-debt_to_equity` fallback when none of those three are present),
z-scored **across the whole market** — no sector grouping (see `multifactor.py`'s
`pre_compute()`). It contains **no accrual measure at all**.

SNEQR is deliberately different on both axes:

1. It adds the Sloan (1996) accrual-quality dimension that `multifactor.py`'s
   `Quality_Z` omits entirely.
2. It standardizes **within sector** rather than market-wide — the
   Asness-Frazzini-Pedersen (2019) "Quality Minus Junk" construction choice — rather
   than `multifactor.py`'s cross-market z-score.

The two modules are complementary, not redundant, and both may be simultaneously
active in the aggregate score.

---

## Signal Logic

Two-phase hook pattern (`pre_compute` / `compute`), mirroring
`signals/cross_sectional_momentum.py` and `signals/multifactor.py`:

1. **`pre_compute(universe_df, context)`** — once per cycle, on the full universe:
   - Guards on `Symbol` and a sector column (`sector`, falling back to `Sector`) being
     present; missing → log a `WARNING`, leave `context.sector_quality_ranks` empty,
     never raise.
   - Guards on the two raw input columns, `accrual_ratio` and `gross_profitability`,
     being present in `universe_df` (written live only when
     `SNEQR_LIVE_QUALITY_FACTS_ENABLED` is on — see "Live Inputs" below). The
     `WARNING` says which case applies: flag off → "not wired"; flag on but columns
     absent → the frame was not built by `calculate_fundamental_metrics()`; columns
     present but NaN for every ticker → "NaN for all N tickers" (a `DEBUG` line instead
     when the flag is off, because the offline replays call this once per date).
   - **Thin sectors and the small-sector pool** (`sector_peer_groups`): a sector with
     fewer than `MIN_SECTOR_SIZE` (5) names this cycle is never ranked on its own. Since
     2026-11-21 its names join one pooled peer group (`SMALL_SECTOR_POOL_LABEL`) with the
     names of every other thin sector, and that pool is z-scored and ranked like a
     sector **when it has at least 5 names**; a smaller pool stays unranked. Inside the
     pool the comparison is cross-sector, not sector-neutral — the disclosed price of
     scoring those names at all. Names with no sector label are never ranked. The
     backtest adapter (`scripts/refresh_validations.py::_build_sector_quality_rank_adapter`)
     calls the same helper, so live and backtest rank the same peer groups.
   - For the remaining eligible tickers, both raw inputs are z-scored **within sector**
     via `groupby(sector).transform(...)`, reusing `signals.multifactor._zscore_winsorize`
     (cross-sectional z-score, winsorized, NaN/degenerate-std-safe).
   - The two within-sector z-scores are averaged (`skipna=True`) into a composite, then
     converted to a **within-sector rank** in [0, 1]
     (`groupby(sector).transform(signals.rank_utils.unit_rank)` =
     `(rank - 1) / (N - 1)`, N = names in that sector with a composite; all-NaN for N < 2).
     Until 2026-11-18 this was `rank(pct=True)`, in [1/N, 1]: for a 5-name sector the ranks
     were 0.2/0.4/0.6/0.8/1.0, scores −0.6/−0.2/+0.2/+0.6/+1.0 with a mean of +0.2 instead
     of 0. Now 0/0.25/0.5/0.75/1.0 → −1/−0.5/0/+0.5/+1 (mean 0)
     — this final within-sector grouping (not a global rank across the whole eligible
     universe) is the literal sector-neutral mechanism: the best name in a structurally
     weaker sector still scores as well as the best name in a structurally stronger one.
   - Result stored as `{ticker: percentile}` in `context.sector_quality_ranks`.

2. **`compute(row, context)`** — once per ticker, cheap lookup only:
   - Miss (ticker not in `context.sector_quality_ranks`, or the dict is empty because
     `pre_compute` degraded) → `score=0.0`, `confidence=0.0`, a `WARNING:`-prefixed
     explanation. Never a `KeyError`.
   - Hit → `score = 2 * (percentile - 0.5)`, the same linear `[0, 1] -> [-1, +1]` remap
     `cross_sectional_momentum.py` uses. `confidence = |score|`.

| Percentile (within sector) | Score | Interpretation |
|---|---|---|
| 1.0 (top of sector) | +1.0 | Best accrual quality + gross profitability in its sector |
| 0.5 (sector median) | 0.0 | Neutral |
| 0.0 (bottom of sector) | −1.0 | Worst accrual quality + gross profitability in its sector |
| No rank (thin sector with a pool under 5 names, no sector label, or inputs missing) | 0.0 | Neutral, `confidence=0.0`, `WARNING:` explanation |

---

## Failure Modes

| Failure | Behaviour |
|---|---|
| `Symbol` column missing from `universe_df` | `pre_compute` logs a `WARNING`, leaves `context.sector_quality_ranks` empty, returns. Never raises. |
| No sector column (`sector` or `Sector`) present | Same — `WARNING`, empty ranks, no raise. |
| `accrual_ratio` / `gross_profitability` columns missing from `universe_df` | Same — `WARNING`, empty ranks. The live pipeline's state while `SNEQR_LIVE_QUALITY_FACTS_ENABLED` is off (the default); the warning says so. |
| Flag on, EDGAR has no usable facts for a ticker (no CIK, fetch failed, no common twelve-month period, no `Assets`) | That ticker's inputs are NaN and it is excluded from the rank (never fabricated). All tickers NaN → a `WARNING` saying so, empty ranks. |
| Thin sector (< `MIN_SECTOR_SIZE` = 5 names this cycle) | Never ranked against too small a peer group. Its names join the small-sector pool, ranked when the pool has ≥ 5 names (`test_thin_sectors_are_pooled_and_ranked_together_when_pool_is_large_enough`) and left unranked otherwise (`test_thin_sector_excluded_from_ranking`, `test_pool_smaller_than_min_sector_size_stays_excluded`). |
| A ticker's both raw inputs are `NaN` (present column, missing value) | Its composite z-score is `NaN` (skipna mean over an all-NaN row is `NaN`, not a fabricated 0); excluded from the rank by `unit_rank`'s NaN handling (and not counted in the sector's N). |
| Ticker not present in `context.sector_quality_ranks` at `compute()` time | Neutral score (0.0), zero confidence, `WARNING:`-prefixed explanation — never a `KeyError`. |
| Fundamentals staleness | With the flag on, the inputs are as fresh as the company's latest SEC filing: the cached companyfacts are kept until a newer 10-Q/10-K/8-K/20-F/40-F/6-K (or amendment) appears in the company's `submissions` index, and re-downloaded after at most 30 days (`CACHE_MAX_AGE_SECONDS`) whatever the index says (`data/sneqr_live_quality_facts.py`). The live path also caps fact age: an `Assets` instant or twelve-month flow period that ended more than `LIVE_MAX_FACT_AGE_DAYS` (548, ~18 months) before the cycle date counts as missing, so a company that stopped filing gets NaN instead of years-old ratios. The offline backfill and validation harness keep no cap (they rebuild history filing by filing). This module does not refresh data, it only consumes `universe_df`. |
| Sector misclassification | The sector field is whatever `FundamentalDataDTO.sector` (sourced from the fundamentals provider, e.g. yfinance's `info["sector"]`) reports; a misclassified ticker is ranked against the wrong peer group. No independent sector-taxonomy validation is performed here — this is an inherited data-quality risk shared with every other sector-aware module in this codebase (e.g. `sector_heat_factor`, `sector_selection`). |

---

## Live Inputs (opt-in, default off — 2026-11)

`settings.SNEQR_LIVE_QUALITY_FACTS_ENABLED` (bool, default `True` since 2026-11-21, GUI-writable like
`SIGNAL_WEIGHTS`, not a `DANGEROUS_KEYS` member) wires both raw inputs into the live
cycle universe:

- **Where:** `processing_engine.ProcessingEngine.calculate_fundamental_metrics()` →
  `_attach_live_sneqr_quality_inputs()` → `data/sneqr_live_quality_facts.py::live_sneqr_quality_inputs()`.
  This method is where both live callers (`ProcessingStep` and
  `pipeline/advisory_inputs.py`) build the per-ticker fundamentals that feed
  `global_registry.run_pre_compute()`, next to the multifactor inputs.
- **Math:** `data/sneqr_quality_facts.py::sneqr_quality_ratios_asof()` — the same function
  the Forecast Backfill and the validation harness use (one implementation).
- **Point-in-time rule:** only XBRL points whose SEC **`filed`** date is on or before the
  cycle's as-of date (today's America/New_York date, `live_as_of_date()`) are read —
  the filing date, never the period end. A cached payload that already holds a later
  filing cannot leak it. Pinned by the perturbation test
  `tests/test_sneqr_live_quality_facts.py::test_perturbing_facts_filed_after_as_of_is_bit_identical`
  (with two non-vacuity checks).
- **Cache:** one `<TICKER>.json` per ticker under
  `settings.LOCAL_DATA_ROOT/edgar_companyfacts_cache`, holding only the
  nine us-gaap tags the ratios read (`SNEQR_US_GAAP_CONCEPTS`; kilobytes, not the
  multi-MB payload) and the filing marker (newest `filingDate|acceptanceDateTime` of a
  10-Q/10-K/8-K/20-F/40-F/6-K or amendment) seen when it was fetched. Companyfacts only
  change when the company files, so an entry is **kept until a newer filing exists**
  (checked against the per-CIK `submissions` index, `data/edgar_disk_cache.py`, at most
  once a day per ticker and shared with the 8-K sentiment source), with a 30-day safety
  maximum. An entry with no marker (the check was unavailable) follows the old 24 h rule;
  an unreadable marker keeps the entry. Before 2026-12-01 the TTL was a flat 24 h. The
  validation harness (`refresh_validations.py`) and the Forecast Backfill read the same
  entries through `data/sneqr_quality_facts.py::fetch_sneqr_quality_facts`. Atomic writes
  (temp file + `os.replace`). A corrupt, malformed or future-dated file is a miss
  (re-fetched); a failed fetch is not cached (an older entry is served instead of NaN).
- **EDGAR traffic:** through `data/edgar_fundamentals.py` only (the shared throttle,
  breaker and 10 s timeout). A warm cache with no new filing makes **zero** companyfacts
  requests per cycle and at most one small `submissions` request per ticker per day (none
  when the sentiment source already refreshed it). A cold cache makes one
  `company_tickers.json` request per day for the whole platform (shared on-disk CIK map)
  plus one companyfacts request per ticker. Cache misses are fetched only within
  `PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE` (its own clock); the rest stay NaN that
  cycle and are fetched later.
- **Failures:** per ticker (no CIK, failed fetch, bad cache, an exception in the math) →
  NaN for that ticker, logged; the others and the cycle continue.
- **Trading behavior:** with the flag on, SNEQR scores ranked tickers in [−1, +1] ×
  weight 15 instead of a neutral 0, so advisory scores, the execution queue and paper
  orders change. With the flag off nothing changes (no EDGAR call, no new columns —
  `tests/test_sneqr_live_quality_facts.py::test_flag_off_output_unchanged_and_no_edgar_call`).

## Data Availability Gap (history; still the state with the flag off)

As of this module's introduction, **neither raw input (`accrual_ratio`,
`gross_profitability`) is populated anywhere in this codebase's live per-cycle data
path.** This was verified directly by tracing every fundamentals source reachable from
`universe_df`:

- **`data/yahoo_fundamentals.py::compute_fundamentals()`** (the default
  `FUNDAMENTALS_SOURCE="yahoo"` primary) emits exactly 17 ratio keys
  (`FUNDAMENTAL_KEYS`) plus a set of derived ratios. It does carry internal alias
  tables for `NET_INCOME` and `GROSS_PROFIT` (used to compute other exposed ratios),
  but has **no alias table for total assets or operating cash flow**, so it cannot
  itself produce either `(NetIncome - OperatingCashFlow) / TotalAssets` (accrual ratio)
  or `GrossProfit / TotalAssets` (gross profitability) — the `TotalAssets` denominator
  is simply never extracted.
- **`data/market_data.py::YFinanceProvider.get_fundamentals()`** (the
  `FUNDAMENTALS_SOURCE="yfinance_info"` fallback) returns the raw yfinance `.info`
  dict, which does not reliably carry `totalAssets` (that lives only in the separate
  balance-sheet statement, which this fallback path does not pull).
- **`data/fmp_fundamentals.py`** (opt-in) is the same story: ratio-only.
- **`dto_models.py::FundamentalDataDTO`** has no `total_assets`, `operating_cash_flow`,
  `net_income`, or `gross_profit` dollar field at all — only ratios (P/E, P/B, dividend
  yield, ROE-derived quality, debt-to-equity, etc.) and `sector: str`.
- **`processing_engine.py::calculate_fundamental_metrics()`** — the function that
  actually populates `universe_df` for every existing multifactor raw input
  (`book_to_market`, `earnings_yield`, `quality_factor_score`, `low_vol_score`,
  `log_market_cap`) — never computes or writes an accrual ratio or a
  gross-profitability ratio today.

Per **CONSTRAINT #4** ("never fabricate a metric or number"), this module does **not**
invent a substitute formula out of unrelated ratios to make the composite "work" today.
Instead, `pre_compute()` declares the real contract it needs (`accrual_ratio`,
`gross_profitability` — see `RAW_INPUT_COLS` in `signals/sector_quality_rank.py`) and
degrades honestly — log a `WARNING`, leave `context.sector_quality_ranks` empty —
exactly like `multifactor.py`'s own `missing_inputs` guard, whenever those columns are
absent from `universe_df` (true in production today). The module is therefore
currently **dormant**: registered, weighted at 15.0 in `settings.SIGNAL_WEIGHTS`, but
contributing `0.0` to every cycle's `final_score` until a follow-up data-plumbing task
wires the two raw inputs into `processing_engine.calculate_fundamental_metrics()`.

`NetIncomeLoss`, `NetCashProvidedByUsedInOperatingActivities`, `Assets`, and
`GrossProfit` are all standard `us-gaap` XBRL tags already used point-in-time by
`data/edgar_fundamentals.py` for the historical PIT backfill path — the raw facts exist
and are already parsed elsewhere in this codebase, just not wired into the **live
per-cycle** `universe_df` construction yet. Wiring them in is left to a dedicated
follow-up task rather than folded into this module's introduction, so that task can be
independently validated (numeric-drift-tested against hand-computed values, per
CLAUDE.md's 1e-5 tolerance convention) without conflating it with this module's own
correctness.

**2026-09 update — the Forecast Backfill screen's meta-labeler training path is now
unblocked; the live per-cycle path above is not.** `data/sneqr_quality_facts.py`
(extracted from `scripts/refresh_validations.py`'s already-live-EDGAR-verified
`_fetch_sneqr_quality_facts`) computes both raw inputs for real, gated behind
`settings.FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED` (default on since 2026-11-21 (operator: features ship on)),
consumed by `ml/forecast_backfill.py::step_2_calculate_technical_features()`. Verified
live: a 6-name real Technology-sector universe (`AAPL`/`MSFT`/`AMD`/`ADBE`/`ADI`/`AVGO`)
genuinely trains this signal's meta-labeler across all 4 horizons — see
`tests/test_forecast_backfill.py::test_sneqr_quality_facts_enabled_unblocks_sector_quality_rank_end_to_end`.
**Scope, stated plainly**: this closes the backfill/research path only. The module
remains dormant in the live trading pipeline exactly as described above (`0.0`
contribution to `final_score` every cycle) — `processing_engine.calculate_fundamental_metrics()`
was deliberately left unchanged, since wiring the live path safely needs a durable
cache (every backfill run currently re-fetches EDGAR company-facts JSON per ticker;
acceptable for an occasional research run, not for a pipeline that re-cycles every few
minutes) that was out of scope for this pass. See
`docs/plans/FORECAST_BACKFILL_PLAN.md`'s WP3 section for the full detail.

---

## Interaction with Other Modules

- **`multifactor`**: see "Distinction from `signals/multifactor.py`'s `Quality_Z`"
  above — complementary, not redundant. Both may be active simultaneously; SNEQR adds
  the accrual dimension and sector-neutral ranking `multifactor.py` doesn't provide.
- **`dividend_quality`**: also earnings-quality-adjacent (payout-ratio sustainability),
  but from a completely different angle (cash-return-to-shareholders sustainability vs.
  accrual/profitability quality of the underlying earnings). No expected systematic
  conflict.
- **`graham_value`**: a pure valuation signal (intrinsic value vs. price) with no
  quality dimension — SNEQR can validate or contradict a Graham "cheap" signal by
  showing whether the cheapness is backed by genuine earnings quality or is a value
  trap (low accrual quality / weak gross profitability).
- If `SNEQR_LIVE_QUALITY_FACTS_ENABLED` is turned off (it defaults on), this module
  contributes `0.0` to every cycle, so no live interaction with any other module
  occurs — this section describes the interaction once the flag is on.

---

## Empirical Notes

None yet — the module is dormant (see "Data Availability Gap"). No live cycle has ever
produced a non-empty `context.sector_quality_ranks`, so there is no empirical
parameter-sensitivity or regime-quirk finding to report. `MIN_SECTOR_SIZE = 5` was
chosen as a conservative floor (consistent with `_zscore_winsorize`'s own `< 2` hard
floor for a meaningful within-sector z-score) rather than derived from a sensitivity
sweep — that sweep is deferred until real data makes it possible to run one honestly.

---

## Backtest Validation

**2026-08-08 (native MultiIndex CPCV validation, `STRATEGY_REGISTRY["sector_quality_rank"]`)**

The live pipeline (`processing_engine.calculate_fundamental_metrics()`) still does not
compute `accrual_ratio`/`gross_profitability` — the module remains dormant in
production exactly as the "Data Availability Gap" section above describes. This entry
validates the SIGNAL ITSELF (not the live wiring) by sourcing both raw inputs directly
from real SEC EDGAR XBRL company facts — `data/edgar_fundamentals.py`'s
`get_cik`/`fetch_companyfacts`/`extract_latest_fact`, called directly from a new
adapter (`scripts/refresh_validations.py::_build_sector_quality_rank_adapter`) rather
than through `HistoricalStore` (verified: neither ratio exists in
`fundamentals_history`'s typed columns or `raw_json` — see that adapter's own
"CONSTRAINT #7 EXCEPTION" docstring for the full reasoning). This is also the first
`STRATEGY_REGISTRY` adapter to build a genuine `(Date, Ticker)` `pd.MultiIndex` panel
and an explicit `t1` Series, exercising `CombinatorialPurgedCV`'s native MultiIndex
support (PR #648) end-to-end through `StrategyValidationHarness.run(..., t1=...)`
(that harness parameter is new — added by this change, threaded through to
`run_cpcv_evaluation`).

**Universe (deliberately narrow, not the 10-ticker EDGAR-PIT universe the sibling
dividend/deep-value/value-quality adapters share):** SNEQR's entire mechanism is
WITHIN-SECTOR ranking, gated by `MIN_SECTOR_SIZE = 5`. The 10-ticker EDGAR-PIT
universe has at most 2 names per sector — every ticker would be thin-sector-excluded,
producing a vacuous, always-flat backtest. 12 tickers were hand-picked from names this
file already vets, chosen because they contain the two sectors that clear
`MIN_SECTOR_SIZE` (per `forecasting/data/ticker_sectors.csv`): **Technology** (7:
AAPL/CSCO/IBM/INTC/MSFT/ORCL/TXN) and **Consumer Defensive** (5: COST/KO/MO/PG/WMT).

**Book construction (documented choice, not a literal top-decile):** long-only,
equal-weighted, **top-half within sector** (percentile ≥ 0.5) rather than a literal
top-decile — a strict decile within a 5–7-name sector degenerates to picking exactly
the single best-ranked name per sector (percentile ranks for n=5 are
0.2/0.4/0.6/0.8/1.0 — only 1.0 clears 0.9), concentrating the whole book into 2 names
and testing idiosyncratic single-stock risk rather than the factor tilt. Top-half
matches the SAME choice every EDGAR-PIT sibling adapter already makes
(`dividend_yield_edgar_pit`/`deep_value_edgar_pit`/`value_quality_edgar_pit`), applied
here within each sector's own sub-cross-section rather than market-wide. `.shift(1)`
enforces no lookahead. Rebalance/embargo horizon (`t1`) is 63 calendar days
(~1 fiscal quarter — accrual/gross-profitability only refresh on a new 10-Q/10-K
filing, so a shorter horizon would purge/embargo more aggressively than the signal's
real information-refresh rate warrants).

**Real, measured numbers** (`python -m scripts.refresh_validations --strategies
sector_quality_rank --start 2010-01-01 --json`, live SEC EDGAR + yfinance, backtest
window 2010-01-01 → 2026-08-08, `n_cpcv_splits=10`/`n_test_splits=2`, single book
variant):

| Metric | Value | Gate | Result |
|---|---|---|---|
| Sharpe (net of cost) | 1.100 | > 0.5 | ✅ |
| PBO | 0.000 | < 0.5 | ✅ |
| DSR | 1.000 | > 0.95 | ✅ |
| Max Drawdown | 28.4% | < 30% | ✅ (narrow margin) |
| **Deployable** | **True** | | |

**PBO = 0.0 / DSR = 1.0 is expected, not a red flag** — this adapter has exactly ONE
book variant (`SNEQR_TopHalfWithinSector`), and PBO/DSR are measuring *selection bias
across candidates*; with only one candidate there is nothing to overfit a selection
to. This is the same "structurally cannot suffer selection bias" situation this file's
own `rsi2_mean_reversion` entry documents for the identical reason (a single-variant
adapter, deliberately, after that entry's own history of removing near-duplicate
variants specifically because CPCV's argmax selection over near-identical candidates
behaved as noise). It is not evidence the signal itself is robust in the AFML "PBO
across many candidate strategies" sense — only that *this* backtest doesn't introduce
selection-bias risk on top of whatever the signal's real edge (or lack of one) is.

**Max Drawdown passes by a narrow margin (28.4% vs. the 30% gate)** — worth flagging
honestly rather than glossing over: a 12-name, 2-sector universe concentrated further
into a ~6-name top-half book is meaningfully less diversified than this file's 30-name
cross-sectional adapters. **A wider universe was tried (2026-08-21) — MaxDD got WORSE,
not better.** This drawdown was NOT reduced by broader diversification as originally
expected; moving to a real 100-name, 8-sector universe instead pushed MaxDD to 34.2% and
flipped the strategy to `deployable=False`. See the addendum immediately below for the
real numbers and the honest, unresolved "why" question.

**What this DOES and DOES NOT validate:** this confirms the SNEQR mechanism (real
Sloan accrual quality + Novy-Marx gross profitability, ranked within-sector) produces
a real, net-of-cost, out-of-sample edge over this 12-ticker/2-sector universe and
2010–2026 window. It does NOT validate the live, in-production signal module as
currently shipped — that module is still dormant (contributes `0.0` every cycle) until
a separate data-plumbing task wires `accrual_ratio`/`gross_profitability` into
`processing_engine.calculate_fundamental_metrics()`. See the "Data Availability Gap"
section above for that remaining gap.

Tests: `tests/test_refresh_validations.py::TestBuildSectorQualityRankAdapter` (9
hermetic tests — MultiIndex shape, thin-sector exclusion, no-lookahead, per-fold
slicing, missing-EDGAR-data dead-letter), `tests/test_validation_sector_quality_rank.py`
(network-marked, the real end-to-end run above), `tests/test_harness_multiindex_t1.py`
(the new `StrategyValidationHarness.run(t1=...)` plumbing, hermetic).


### 2026-08-18 Full Validation Run (`sector_quality_rank`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.9785 |
| **PBO** | 0.0000 |
| **DSR** | 1.0000 |
| **Max Drawdown** | 19.57% |
| **Deployable** | ✅ True |

### 2026-08-21 addendum: tiered universe widening — a real, measured drawdown regression

`SNEQR_UNIVERSE` changed from the 12-name, 2-sector hand-picked list documented above
(Technology 7, Consumer Defensive 5) to `_XSEC_UNIVERSE_CAPPED` — a deterministic,
alphabetically-sorted 100-name slice of the real, current S&P 500 constituent roster
sourced live from `universe_engine.get_sp500_constituents()`, shared with
`signal_replay_balanced_blend`/`lgbm_ranker` (the other two adapters whose cost scales
with ticker count). `forecasting/data/ticker_sectors.csv` was independently regenerated
to full 503/503 coverage as part of the same change, so this is a real, well-covered
measurement, not an artifact of a partially-populated sector lookup. Within this 100-name
universe, **8 sectors** now clear `MIN_SECTOR_SIZE=5` (vs. the old universe's 2):
Financial Services (24), Technology (16), Healthcare (12), Consumer Cyclical (12),
Industrials (10), Consumer Defensive (6), Utilities (6), Real Estate (6).

| Metric | Before (12-name, 2-sector universe) | After (100-name, 8-sector universe) | Gate |
|---|---|---|---|
| Sharpe | 0.979 | 0.919 | > 0.50 ✅ |
| PBO | 0.000 | 0.000 | < 0.50 ✅ (unchanged) |
| DSR | 1.000 | 1.000 | > 0.95 ✅ (unchanged) |
| MaxDD | 19.6% | **34.2%** | < 30% ❌ **FAIL** |
| `deployable` | True | **False** | |

**Real, measured, counterintuitive — not asserted as understood.** Sharpe and DSR barely
moved and PBO stayed 0.000, but MaxDD rose from 19.6% to 34.2%, crossing the 30% gate
and flipping this strategy from `deployable=True` to `deployable=False`. This is the
opposite of the "broader diversification reduces drawdown" expectation this section
previously stated before the wider universe was actually measured. No root cause is
asserted here beyond the observation itself — a within-sector top-half book spread
across more sectors and roughly 8x more names (from a ~6-name book to a real ~50-name
book) did not produce the naively-expected drawdown reduction in this measurement. Left
as an open question for a future investigation rather than papered over with a
plausible-sounding but unverified explanation (CONSTRAINT #4). `sector_quality_rank`'s
live status is unaffected either way — the module remains dormant in production (see
"Data Availability Gap" above) regardless of this backtest's `deployable` value. See
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-21 entry for the full cross-strategy
writeup and the honest survivorship-bias scope caveat (this widening is BREADTH only,
not point-in-time constituent-membership correction).

### 2026-08-22 addendum: universe-coverage fail-closed gate — this strategy's own prior "after" numbers were unverified-coverage, and a real MaxDD reversal

The 2026-08-21 "after" row above (Sharpe 0.919, PBO 0.000, DSR 1.000, MaxDD 34.2%,
`deployable=False`) was recorded with **no measurement of how much of the 100-name
declared universe's PRICE HISTORY was actually fetched that run**. A follow-up audit
(triggered by `cross_sectional_momentum`'s wildly swinging verdicts — same shared
universe machinery) found the same risk applies here; see
`docs/known_issues/xsec_universe_coverage_concurrency_variance.md` for the full
investigation and `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-22 entry for the fix.
`validation/harness.py` now tracks `universe_coverage`/`universe_coverage_ok` (price-data
fetch coverage — `available` vs. `universe` in `_download_closes`) and forces
`deployable=False` below 90% coverage regardless of the other four gates.

**Coverage-verified re-run** (`--strategies cross_sectional_momentum,sector_quality_rank
--start 2005-01-01 --n-cpcv-splits 15 --n-test-splits 4 --workers 1 --json`, this
worktree's fixed code):

| Metric | 2026-08-21 (unverified coverage) | 2026-08-22 (coverage-verified) | Gate |
|---|---|---|---|
| Sharpe | 0.919 | 0.969 | > 0.50 ✅ |
| PBO | 0.000 | 0.000 | < 0.50 ✅ |
| DSR | 1.000 | 1.000 | > 0.95 ✅ |
| MaxDD | 34.2% | **21.9%** | < 30% ✅ |
| Universe coverage (price data) | not tracked | **100/100 (100%)** | >= 90% ✅ |
| `deployable` | False | **True** | |

**A real, measured reversal.** MaxDD moved from 34.2% (over the 30% gate) to 21.9%
(comfortably under it), flipping this strategy back to `deployable=True` — the status it
held before the 2026-08-21 universe-widening change. This is consistent with (though not
proof of) the 34.2% figure having been an artifact of a partial price-data universe in
that unverified-coverage run, though no root cause is asserted beyond the observation.

**Honesty caveat — a gap this fix does NOT close, disclosed rather than glossed over**:
this coverage-verified re-run's own log recorded a genuine SEC EDGAR fetch failure for
one ticker — `Failed to fetch facts for CIK 0000764478: The read operation timed out` /
`no us-gaap facts for BBY` — even though `universe_coverage_pct` reported 100%. This is
**expected, not a bug**: `universe_coverage` (this PR's new field) tracks PRICE-data fetch
coverage only; BBY's price history genuinely did fetch. Its EDGAR-sourced quality-factor
SCORE degrades to NaN via this adapter's own existing, separately-tested handling
(`test_missing_edgar_data_degrades_to_nan_not_fabricated`), which was already correct
before this PR and is unaffected by it — but it means this strategy has a SECOND,
independent source of per-run data variability (SEC EDGAR per-ticker fetch reliability)
that this fix does not track or gate on. A future extension tracking EDGAR-fundamentals
coverage alongside price coverage for this specific adapter is a disclosed, out-of-scope
follow-up, not attempted here.


*Note: The 2026-08-17 run verifies stability following a systemic parser fix. The `Deployable: False` outcome and its underlying causal reasoning remain exactly as previously documented.*

### 2026-11-18: the EDGAR inputs mixed reporting periods — every number above is stale (re-run 2026-11-20, below)

`data/sneqr_quality_facts.py` read each fact's latest FILED point regardless of
its period. A 10-Q tags net income per quarter but operating cash flow only
year-to-date, so after a Q3 10-Q the accrual ratio was a 3-month net income minus
a 9-month cash flow (worked example in `tests/test_sneqr_quality_facts_periods.py`:
the true FY ratio is −0.0167, the old read gave +0.0333, the opposite sign), and
gross profitability used a lone quarter's gross profit against total assets
(~¼ of the annual figure, and seasonal). Both inputs now use one shared
twelve-month period (trailing twelve months, else the matching 10-K totals,
else NaN). This changes the signal's raw inputs for every filing date that
followed a 10-Q, so the validation results recorded above (and the Forecast
Backfill meta-labeler, which reads the same module) were measured on the
mixed-period inputs. The verdict has to be re-measured (needs network for
EDGAR): `python -m scripts.refresh_validations --strategies sector_quality_rank`.
Status: re-measured 2026-11-20 (next entry).

### 2026-11-20: re-run on the twelve-month-period inputs — still `deployable=True`

Command (same settings as the 2026-08-22 coverage-verified run, live SEC EDGAR + FMP
prices, run from the main checkout at `0c839fe03`):
`python -m scripts.refresh_validations --strategies sector_quality_rank --start 2005-01-01
--n-cpcv-splits 15 --n-test-splits 4 --workers 1 --json`. Backtest window 2005-01-03 →
2026-11-20, one book variant (`n_trials=1`).

| Metric | 2026-08-22 (mixed-period inputs) | 2026-11-20 (twelve-month inputs) | Gate |
|---|---|---|---|
| Sharpe (net) | 0.969 | **0.884** | > 0.50 ✅ |
| PBO | 0.000 | **0.000** | < 0.50 ✅ |
| DSR | 1.000 | **1.000** (0.99998) | > 0.95 ✅ |
| MaxDD | 21.9% | **23.0%** | < 30% ✅ |
| Price coverage | 100/100 | **100/100** | ≥ 90% ✅ |
| `deployable` | True | **True** | |

Fixing the period mix-up cost some Sharpe (0.969 → 0.884) and added about a point of
drawdown, but every gate still passes with room. PBO 0.000 / DSR 1.000 mean the same as
before: one candidate, so there is no selection to overfit (see the 2026-08-08 entry).

**EDGAR input coverage, measured separately** (the harness's coverage gate counts price
data only). All 100 tickers returned SEC facts. 62 have both ratios on at least one
filing date; 36 never have `gross_profitability` (no `GrossProfit` tag), 1 never has
`accrual_ratio`, and 1 has both but never on the same date. By sector, names with both
ratios: Financial Services 3/24, Utilities 2/7, Communication Services 1/3, Energy 1/2,
Industrials 6/9, Healthcare 10/12, Consumer Cyclical 10/12, Technology 15/16, Real
Estate 4/5, Consumer Defensive 6/6, Basic Materials 3/3. The composite averages the two
within-sector z-scores with `skipna`, so a bank or utility is still ranked, but on
accrual quality alone: in Financial Services and Utilities this book is mostly an
accrual-only ranking, not the two-factor quality signal.

**What this does and does not cover:** it re-measures the backtest path
(`fetch_sneqr_quality_facts`, the same `sneqr_quality_ratios_asof` per-date logic the
live path uses). The live path's 548-day fact-age cap
(`data/sneqr_live_quality_facts.py::LIVE_MAX_FACT_AGE_DAYS`) is not applied in the
backtest, so a company that stopped filing keeps its last ratios here but gets NaN live.
Turning on `SNEQR_LIVE_QUALITY_FACTS_ENABLED` stayed the operator's call at the time; the operator
turned it on live on 2026-11-20 and the default became on on 2026-11-21.

### 2026-11-20 (later): gross-profit fallback reads ASC 606 revenue — still `deployable=True`

When a filer doesn't tag `GrossProfit`, gross profit is revenue minus cost of revenue. Revenue
was read only from `Revenues` / `SalesRevenueNet`, but since ASC 606 (2018) many filers tag it
only as `RevenueFromContractWithCustomerExcludingAssessedTax`. Those filers got NaN even with a
cost-of-revenue line (live examples: MPC, PBF). The tag is now read too (`Revenues` still wins a
tie). Filers with only `CostsAndExpenses` (total costs, e.g. XOM) or no cost line at all (V,
AAL) stay NaN: revenue minus total costs is operating profit, not gross profit.

Re-run with the same settings as the entry above:

| Metric | Before (earlier 2026-11-20) | After | Gate |
|---|---|---|---|
| Sharpe (net) | 0.884 | **0.874** | > 0.50 ✅ |
| PBO | 0.000 | **0.000** | < 0.50 ✅ |
| DSR | 1.000 | **1.000** | > 0.95 ✅ |
| MaxDD | 23.0% | **23.1%** | < 30% ✅ |
| Price coverage | 100/100 | **100/100** | ≥ 90% ✅ |
| Tickers with both ratios | 62/100 | **66/100** | (not gated) |
| Tickers never with gross profit | 36 | **33** | |

Gains: Healthcare 10→11/12, Consumer Cyclical 10→11/12, Industrials 6→8/9. Financial
Services (3/24) and Utilities (2/7) are unchanged: they have no gross profit, so they are
still ranked on accrual quality alone. Live, MPC now reads 0.271 and PBF 0.201.

### 2026-11-21: `ProfitLoss` net-income fallback; a 10-Q twelve-month point is never a fiscal year — still `deployable=True`

Two input bugs found in the live universe:

- **ABR** stopped tagging `NetIncomeLoss` after 2016 and tags consolidated `ProfitLoss`
  instead, so its net income looked stale and the accrual ratio was NaN. `ProfitLoss` is now
  the net-income fallback (`NetIncomeLoss` wins a tie). Both have the same consolidated scope
  as operating cash flow.
- **PSEC**'s Q1 10-Q tags a twelve-month net income for 2025-09-01..2026-08-31, against a June
  fiscal year. `fundamentals_crosscheck.edgar_latest_annual` accepted any ~one-year span as a
  fiscal-year total, so the net-income "year" (ending 08-31) didn't match the cash-flow year
  (06-30), and the same-period match returned NaN. A ~one-year point from a 10-Q is no longer
  treated as a fiscal year (`_is_fiscal_year_point`).

Live, ABR's accrual ratio is 0.0151 and PSEC's 0.0601 (both were NaN). Re-run with the same
settings as the entries above:

| Metric | Before (2026-11-20, ASC 606) | After | Gate |
|---|---|---|---|
| Sharpe (net) | 0.874 | **0.900** | > 0.50 ✅ |
| PBO | 0.000 | **0.000** | < 0.50 ✅ |
| DSR | 1.000 | **1.000** | > 0.95 ✅ |
| MaxDD | 23.1% | **22.4%** | < 30% ✅ |
| Price coverage | 100/100 | **100/100** | ≥ 90% ✅ |
| Tickers with both ratios | 66/100 | **67/100** | (not gated) |
| Tickers never with gross profit | 33 | **33** | |

The one added ticker is in Healthcare (11→12/12). Other ticker-dates also changed, because the
10-Q exclusion shifts which period counts as a ticker's "fiscal year".

### 2026-11-21 (later): small-sector pool — still `deployable=True`

Sectors with fewer than 5 names in the universe used to be left out of the ranking entirely.
Their names now form one pooled peer group, ranked when it has at least 5 names
(`sector_peer_groups`, shared by `pre_compute` and the backtest adapter). In this universe the
pool is 8 names: ALB, APD, CF (Basic Materials), APA, BKR (Energy), and APP, CHTR, CMCSA
(Communication Services). BE has no sector label and stays out. So 99 of 100 names are now
eligible for a rank, up from 91. Re-run with the same settings as the entries above:

| Metric | Before (ProfitLoss / 10-Q fix) | After | Gate |
|---|---|---|---|
| Sharpe (net) | 0.900 | **0.911** | > 0.50 ✅ |
| PBO | 0.000 | **0.000** | < 0.50 ✅ |
| DSR | 1.000 | **1.000** | > 0.95 ✅ |
| MaxDD | 22.4% | **22.3%** | < 30% ✅ |
| Price coverage | 100/100 | **100/100** | ≥ 90% ✅ |
| Names eligible for a rank | 91/100 | **99/100** | (not gated) |

Inside the pool the comparison is cross-sector, not sector-neutral (a materials name is ranked
against an energy name). This is a disclosed trade-off against leaving those names unscored.
Live, the pool is AAL, UPBD, NTDOY, KRO and CMCL. NTDOY and CMCL have no inputs, so live ranking
should go from 26 to 29 names.

### 2026-11-21 (later): IFRS filers are read — gate unchanged, still `deployable=True`

SNEQR read only `us-gaap` facts, so a foreign private issuer filing a 20-F under IFRS
(`ifrs-full` facts only, e.g. SHEL) had no inputs. Such a filer is now read with IFRS concept
groups:

- Net income: `ProfitLoss`
- Operating cash flow: `CashFlowsFromUsedInOperatingActivities`
- Assets: `Assets`
- Gross profit: `GrossProfit`, or else `Revenue` minus `CostOfSales`

Rules (`data/sneqr_quality_facts.py::sneqr_taxonomy`):

- A filer is read in one taxonomy only: `us-gaap` when it tags any SNEQR concept there,
  otherwise `ifrs-full`. The two are never mixed.
- Only USD values are read. An IFRS filer reporting in another currency stays NaN.

Live, SHEL's accrual ratio is 0.0668. It has no gross profitability because Shell presents
costs by nature, with no `CostOfSales`. CMCL is read too, but its latest 20-F data (FY2024)
is past the live 548-day cap, so it stays NaN live. Expected live ranking: 29 → 30.

The 100-name backtest universe has only US GAAP filers. The re-run with the same settings is
bit-identical to the entry above: Sharpe 0.911, PBO 0.000, DSR 1.000, MaxDD 22.3%,
coverage 100/100.

## Backfill-Screen Live Meta-Labeler Bridge

This signal is eligible for the `ml/forecast_backfill.py` meta-labeler bridge.
- **Registry Key**: `meta_labeler_backfill_sector_quality_rank`
- **Live Horizon**: 10 days (default)
- **Measured DSR/PBO**: Pending a successful run (requires explicit opt-in). Previously this signal could never train ANY model regardless of DSR/PBO (0/N trainable rows on every universe/history combination) — see the "2026-09 update" in the Data Availability Gap section above for the fix and its live-EDGAR verification.
- **Feature-Compatibility Caveat**: RESOLVED — the live per-ticker row (`strategy_engine.py::evaluate_security()`) was widened with the 9 previously-missing feature names this signal (and its 5 siblings) declare, genuinely computed in `processing_engine.py`/`ml/forecast_backfill.py`, not merely whitelisted. `check_feature_compatibility()` now returns `True` for this signal's real `meta_label_features` (see `tests/test_train_meta_labelers.py::TestSixEligibleSignalsFeatureCompatibility`). A trained model for this signal can now actually reach `global_meta_registry` once it separately clears the DSR/PBO deployability gate (unchanged by this fix).
- **Same formulas as live (2026-12)**: `GARCH_Vol` is no longer a feature (its training value was an EWMA, the live one a GJR-GARCH fit). Price levels are no longer features either (later splits leak into them). A backfill model trained before this is refused until retrained, and a bet with a missing feature gets no probability (new entry sized at 0). See `docs/architecture/ml-and-reports.md`.

### 2026-12-28: liquidity floor added to the backtest — PENDING re-run

The `sector_quality_rank` backtest now ranks only names above the floor: a 20-session median of at least $1M traded a day
(`validation/liquidity_floor.py`). The numbers above were measured without it and have not been re-measured.
