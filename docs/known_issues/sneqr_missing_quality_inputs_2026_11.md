# SNEQR never received its raw inputs in the live pipeline (2026-11)

**Status:** Fixed (merged to `main` 2026-11-20 as #1221, follow-up #1230) behind
`settings.SNEQR_LIVE_QUALITY_FACTS_ENABLED`. It first shipped off; **the operator turned it
on in the live deployment on 2026-11-20, and its code default became `True` on 2026-11-21**
(default-on policy; pinned by `tests/test_sneqr_live_quality_facts.py::test_flag_defaults_on`).
The "ships OFF" / "flag ships off" wording in the sections below is the history as written at the time.

## Symptom

Every daemon cycle logged:

> SectorNeutralQualitySignal.pre_compute: missing raw input columns
> ['accrual_ratio', 'gross_profitability'] ...

with text claiming the pipeline "does not yet compute" the ratios and that a
"follow-up task" would wire them. `sector_quality_rank` (SNEQR, `SIGNAL_WEIGHTS`
weight 15.0) therefore scored a neutral 0 for every ticker, every cycle.

## Root cause

`processing_engine.calculate_fundamental_metrics()` never wrote `accrual_ratio` or
`gross_profitability`. The real point-in-time computation already existed
(`data/sneqr_quality_facts.py`, SEC EDGAR XBRL via `data/edgar_fundamentals.py`) but was
wired only into the offline Forecast Backfill (`ml/forecast_backfill.py`, behind
`FORECAST_BACKFILL_SNEQR_QUALITY_FACTS_ENABLED`) and the validation harness. The live
path was left out on purpose in 2026-09 because `fetch_companyfacts` has no cache: a
live call would hit EDGAR once per ticker per cycle. FMP's `income-statement` endpoint
is 403 on this plan, so EDGAR is the only source.

The warning text was also stale: an upstream computation existed, just not live.

## Fix

- New setting `SNEQR_LIVE_QUALITY_FACTS_ENABLED: bool = False` (default flipped to `True` on 2026-11-21) (GUI-writable via
  `shared/env_io.py::ALLOWED_KEYS`; not a `DANGEROUS_KEYS` member, matching the other
  signal-input switches `SIGNAL_WEIGHTS`, `DISABLED_SIGNAL_MODULES`, `FINBERT_ENABLED`).
- `data/sneqr_quality_facts.py`: the per-filed-date body was extracted, unchanged, into
  `sneqr_quality_ratios_asof(facts, as_of)`; `fetch_sneqr_quality_facts` calls it per
  date, so the backfill keeps its exact output (pinned by
  `tests/test_sneqr_quality_facts_periods.py::test_every_frame_row_equals_the_single_date_function`).
- `data/sneqr_live_quality_facts.py` (new): computes both ratios for the cycle universe
  at the cycle's America/New_York date, reading only points **filed** on or before it.
  Per-ticker disk cache of the companyfacts JSON (24 h, nine tags only, atomic writes)
  under `settings.LOCAL_DATA_ROOT/edgar_companyfacts_cache`; fetches go through the
  shared EDGAR throttle. Per-ticker failure → NaN, logged.
- `processing_engine.calculate_fundamental_metrics(..., as_of=None)` calls it when the
  flag is on (`_attach_live_sneqr_quality_inputs`); cache misses are fetched within
  `PROCESSING_FUNDAMENTALS_MAX_SECONDS_PER_CYCLE`.
- `signals/sector_quality_rank.py`: the warning now says the inputs are not wired
  because the flag is off; with the flag on it names the real cause (columns absent
  from a frame not built by `calculate_fundamental_metrics`, or present but NaN for
  every ticker).
- Root `conftest.py`: `_isolate_sneqr_companyfacts_cache_in_tests` redirects the cache.

## EDGAR request volume

- Warm cache (every ticker fetched in the last 24 h): **0 requests per cycle.**
- Cold cache: 1 `company_tickers.json` request per process (in-memory CIK map) plus 1
  companyfacts request per ticker; failed fetches are retried next cycle (not cached).
- So roughly one request per ticker per day.

## Verification

`tests/test_sneqr_live_quality_facts.py` (flag off byte-identical, flag on values,
lookahead perturbation with non-vacuity checks, cache hit / TTL / corrupt / atomic,
failure isolation, time budget, end to end into `pre_compute`), plus the extended
`tests/test_sector_quality_rank.py` and `tests/test_sneqr_quality_facts_periods.py`.

## Not done / open

- ~~The flag ships off.~~ On by default since 2026-11-21. ~~The deployability gate was not re-run here~~ **Re-run
  2026-11-20:** still `deployable=True` on the twelve-month inputs (Sharpe 0.884, PBO
  0.000, DSR 1.000, MaxDD 23.0%, price coverage 100/100). Only 62 of the 100 backtest
  tickers ever have both ratios; most banks and utilities never report gross profit, so
  they are ranked on accrual quality alone. See the 2026-11-20 entry in
  `docs/signals/sector_quality_rank.md`.
- ~~No maximum age on a ticker's latest filing~~ **Fixed 2026-11-20 (follow-up PR,
  branch `sneqr-facts-staleness-cap`):** the live path now treats an `Assets` instant or
  twelve-month flow period that ended more than `LIVE_MAX_FACT_AGE_DAYS` (548 days,
  ~18 months) before the cycle date as missing, so a ticker that stopped filing gets
  NaN. 548 days leaves a quarter of slack over the ~15-month age a current filer's
  cash-flow TTM (its last 10-K) can reach just before the next 10-K. The cap is an
  optional keyword on the shared `sneqr_quality_ratios_asof` (default no cap), so the
  backfill and validation harness are unchanged.
- **Live coverage (first cycle with the flag on, 2026-11-20 14:11 ET):** 5 of 36 tickers
  had both ratios, 27 at least one. Most of the universe is banks, mortgage REITs, BDCs and
  energy names. Banks and REITs have no gross profit, and are ranked on accrual quality
  alone. The gross-profit fallback also missed filers that tag revenue only under the
  ASC 606 concept (MPC, PBF). **Fixed 2026-11-20** (branch `sneqr-asc606-revenue-fallback`;
  live cache schema bumped to 2 so old trimmed entries re-fetch). XOM, V and AAL stay NaN
  (no cost-of-revenue line). The first cycle on that code (2026-11-20 18:03 ET) had **7/36**
  with both ratios (MPC and PBF added) and 27 with at least one.
- **Two more input bugs, fixed 2026-11-21** (branch `sneqr-profitloss-and-10q-annual-fix`;
  live cache schema bumped to 3):
  - **ABR** stopped tagging `NetIncomeLoss` in 2016 and tags consolidated `ProfitLoss`
    instead, so its net income looked ten years stale. `ProfitLoss` is now the net-income
    fallback (`NetIncomeLoss` wins a tie; both match operating cash flow's consolidated scope).
  - **PSEC**'s Q1 10-Q tags a twelve-month net income for 2025-09-01..2026-08-31, against a
    June fiscal year. `fundamentals_crosscheck.edgar_latest_annual` took any ~one-year span as
    a fiscal-year total, so net income's "year" ended 08-31 while cash flow's ended 06-30 and
    the same-period match gave NaN. A ~one-year point from a 10-Q is no longer a fiscal year
    (`_is_fiscal_year_point`; it also feeds `edgar_flow_ttm`, used by the forecast backfill and
    the validation harness).
  - On branch code against live EDGAR, ABR's accrual ratio is 0.0151 and PSEC's 0.0601 (both
    were NaN), so the expected live count is 29/36 with at least one ratio.
  - An entry with an older integer cache schema now logs one INFO line and re-fetches, instead
    of a "malformed" WARNING per ticker.
- **Thin sectors pooled, 2026-11-21** (branch `sneqr-small-sector-pool`): after the fixes
  above, SNEQR ranked 26 of 36 live tickers. Five (AAL, UPBD, NTDOY, KRO, CMCL) were dropped
  only because their sector had fewer than 5 names. They now form one pooled peer group,
  ranked when it has at least 5 names. Expected live result: 29 ranked (NTDOY and CMCL still
  have no inputs).
- **IFRS filers read, 2026-11-21** (branch `sneqr-ifrs-fallback`; live cache schema bumped
  to 4): SHEL files IFRS (`ifrs-full`) only and now gets an accrual ratio (0.0668; no gross
  profit, because it reports no cost of sales). CMCL is read too but stays NaN live, because its
  latest data (FY2024) is past the 548-day cap. Expected live ranking: 30 of 36.
- **The rest of the live gap is honest:** DIV, NTDOY, SDIV and SRET have no SEC CIK; CRAC is a
  SPAC with no full fiscal year; AM, PK, XOM, V and AAL have no cost-of-revenue line; banks,
  mortgage REITs and BDCs have no gross profit. (SHEL and CMCL file IFRS; read since the
  entry above.)
- `Assets` is the latest balance-sheet instant while the flows may be an older
  twelve-month period (often the last 10-K), so the numerator and denominator can be up
  to a few quarters apart. Unchanged; the backfill has the same convention.
- A failed EDGAR fetch gives NaN for that cycle; an expired cache entry is not used as a
  fallback.
