# Review #1184 follow-up fixes — walkthrough

Source: the 2026-11-18 `/code-review` of `bad24fb` (#1184), with nine findings. A team of four agents
fixed them, each owning disjoint files. Opus handled the two judgment-heavy tasks (A: FRED/kill
switch, B: dividend-growth maths) and Sonnet the two mechanical ones (C: DPH/price chain, D: regime
explainer). Plan: `.claude/review_1184_followup_fixes_implementation_plan.md`.

## 1. FRED read the oldest observation (severe) — Agent A
`get_series(id, limit=N)` went to FRED with its default `sort_order=asc`, so it returned each
series' **first** observation. T10Y2Y ≈ 1976, HY OAS ≈ 1996, UNRATE 1948, VIX 1990 and SAHMREALTIME
1959 fed `MacroEconomicDTO`, so the rules-based kill switch and regime ran on decades-old benign
values. The fix was `data_engine.py::latest_finite_fred_observation()` (`limit=10,
sort_order="desc"`, newest finite value, as-of = that value's date), used for all five reads
including `macro_engine._calculate_sahm_rule_detailed`. (After the merge with #1185 this helper is
`fred_latest_observation`; see "Merge with #1185" below.) Write-up, now folded into #1185's:
`docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md`.

## 2. NaN read as "available" (fail-open) — Agent A
A core series with no finite value in the window is now a failed fetch (fabricated keys / fallback),
never a NaN in the snapshot. `macro_engine.is_finite_macro_value()` makes
`macro_killswitch_data_unavailable` and `run_macro_killswitch` treat NaN / inf / non-numeric as
missing, so they fail closed.

## 6. Side-channel race — Agent A
`DataEngine.fetch_macro_raw_snapshot()` returns a frozen `MacroRawSnapshot(values, fabricated_keys,
as_of)`, which `build_macro_dto` reads. The old attributes and delegates are unchanged for other
callers. Still open: `production_steps`, `main_orchestrator` and `investyo_mcp_server` still use the
attributes.

## 7. Test fakes ignored `limit`/`sort_order` — Agent A
The FRED fakes now store ascending history and honour `sort_order`/`limit` like the API. One test
shows a bare `limit=1` returning the 1976 value.

## 4. Dividend growth rate (DGR) biases — Agent B
The calendar-year CAGR is replaced by a trailing-12-month comparison: TTM anchored at the last
payment versus the TTM N ≤ 5 years earlier, with each window required to hold exactly the inferred
payments a year. A partial first year, specials or gaps give NaN, and so does a stale payer (more
than 1.5 intervals + 30 days since the last payment). `as_of` excludes future-dated entries, and a
perturbation test proves it is lookahead-free. Before vs after: a Q4-2021 initiation 0.15 (clamped)
→ 0.05; a payer suspended in 2023 −8.6% → NaN.

## 5. NaN price blocked the fallback — Agents B (DTO) and C (processing)
Both price chains now pick the first finite, positive candidate (`FundamentalDataDTO.is_reported`).
A NaN `currentPrice` no longer hides a measured `previousClose`, and nothing falls back to a $0 price.

## 3. DPH percent auto-rescale — Agent C
Removed. With dollar input it multiplied by price again: a $6 dividend on $10 read as about 13 years
instead of 2.

## 8. Duplicated `_finite` — Agent C
There is now one module-level `_finite_or_none` in `processing_engine.py` (it reuses `is_reported`);
the per-ticker closure is gone.

## 9. Double as-of normalisation — Agent D
`_macro_inputs_as_of` passes through `MacroEconomicDTO.macro_data_as_of`; the DTO is the only
normaliser.

## Noticed, not fixed (outside scope)
- No staleness bound on the newest FRED value. The as-of dates are reported, but no gate acts on them.
- `processing_engine`: `dto.pe_ratio or 0` / `pb_ratio or 0` and `debt_to_equity_raw` `x/100 if x`
  treat NaN as truthy.
- `from_raw_dict`: `current_ratio` can be None (not NaN) when the key is present with a None value.
- `test_live_queue_scoring_parity_phase1` fails on some `PYTHONHASHSEED`s from a ~1e-15 summation-order
  difference (reproduces on a clean HEAD); it needs a tolerance.

## Verification
The agents' targeted runs: A 159 + 948 + 408 passed, B 460 passed, C 206 passed, D 38 passed.
`make ci`: see the PR.

# Round 2 — second review of the fixes (8 findings)

A second high-effort `/code-review` of `bad24fb..HEAD` found 8 more issues, fixed by three agents
(A2 Opus: FRED; B2 Opus: dividend growth rate; C2 Sonnet: cleanups).

1. **Sahm FRED reads had no timeout** (A2). `_bounded_fred_timeout` moved inside
   `latest_finite_fred_observation` (now `fred_latest_observation`; nesting-safe, tested), and the manual UNRATE path is bounded too. Hung-call tests cover both
   Sahm paths.
2. **No staleness bound** (A2). `FRED_MAX_OBSERVATION_AGE_DAYS`: 10 days daily, 100 days monthly
   (monthly raised from a first-draft 75 after lead review: the newest observation is normally 65-68 days old just
   before a jobs report, and 75 left about 8 days of margin, so a delayed BLS release would force the kill switch on for weeks).
   An undated or older reading counts as no reading. It is a module constant, not an opt-in flag (an opt-in bound would keep the
   fail-open). Also applied to the manual UNRATE Sahm path.
3. **An UNRATE gap discarded valid kill-switch data** (A2). Per-key degrade: only the failing key is
   fabricated (FMP for T10Y2Y/UNRATE when enabled), and the other real readings are kept. A total outage is unchanged.
   Four as-of tests changed meaning accordingly (listed in the A2 report / commit).
4. **The snapshot reader could fetch twice** (A2). Duck-typed `_snapshot_triple`, which never does a second read; a malformed result
   fails closed (all keys fabricated). `inspect.getattr_static` keeps bare-MagicMock doubles on the old
   single-read path.
5. **Duplicate finite helpers** (C2). `_finite_or_none` is the single core and `_finite_or_nan` wraps it; no behaviour change.
6. **DGR clock mismatch** (B2). Everything is compared in naive UTC, and the default `as_of` is UTC now. A test checks the result is the same under
   the UTC+14, UTC-11 and UTC host time zones.
7. **A special dividend blanked the DGR for a year** (B2). Specials (off schedule by more than a quarter interval AND more than 2x the
   prior-year regular median, judged only from earlier payments) are screened out first. On-schedule raises
   (even doublings) are kept, and frequency changes still give NaN. A perturbation test covers the screen.
8. **The DPH loop never tested year 40** (C2). `range(1, CAP+1)`. A payer not recovered by year 40 now returns the 99.0
   `DPH_NO_PAYBACK` sentinel instead of sharing 40.0 with the "pays back in year 40" case.

Generated artifacts regenerated: `docs/settings_liveness.json`, `docs/settings_field_census.{json,md}`
(line-number drift from the edits; this was the one `make ci` failure in round 1).

# Merge with #1185

#1185 (`fe48e90`, the 2026-11-18 data-pipeline review) fixed the same FRED bug independently, with
`data_engine.fred_series()` and `data_engine.fred_latest_observation()`. Merging `origin/main` left
13 conflicted files. The reconciliation:

- **One helper.** `latest_finite_fred_observation` is gone. `fred_latest_observation(fred, id,
  n=FRED_SNAPSHOT_WINDOW, *, now=None, max_age_days=None)` keeps #1185's name and its
  raise-on-no-reading contract, reads through #1185's bounded `fred_series`, and gains this PR's
  staleness bound. No finite value, or a stale / undated newest value, raises
  `FredNoCurrentObservation` (a `ValueError`), so every caller fails closed the same way.
- **Kept from this PR:** per-key degrade in `_compute_macro_raw_snapshot` (now catching
  `FredNoCurrentObservation` as "no reading for this key"), `MacroRawSnapshot` /
  `fetch_macro_raw_snapshot`, `_read_macro_snapshot` / `_snapshot_triple`, and the staleness check on
  the manual UNRATE Sahm path. `_read_macro_snapshot`'s legacy path now uses #1185's validated
  `macro_fabricated_keys_from_engine` / `macro_as_of_from_engine`.
- **Kept from #1185:** `fred_series`, Sahm `n=12` and the previous-12-months UNRATE window, the
  NaN-Sahm warning, the removed `sahm >= 0` schema bound, the fabricated-keys flag carried through
  `context_extras`, `/data/macro` nulls, and everything outside the macro path.
- **NaN fail-closed:** one implementation, `is_finite_macro_value` (#1185's `_finite_float_or_none`
  removed), which passes both PRs' tests.
- **Test expectations changed:** #1185's whole-snapshot T10Y2Y test now expects per-key degrade;
  this PR's helper tests expect a raise instead of `(None, None)`; #1185's UNRATE literal 4.1 is now
  4.2 to match this PR's shared fixture (same "latest, not oldest" check). #1185's date-fixed FRED
  fakes now pin `data_engine._utc_now` (or date the newest row yesterday) so the staleness bound
  does not fail them as the calendar moves.
- **Docs:** this PR's known-issue write-up was folded into #1185's as a "Follow-up (PR #1186)"
  section and deleted; one README row; `docs/architecture/data-layer.md` describes the unified
  behaviour once. The settings census / liveness files were regenerated after the code merge.

# Round 3: the shared-field readers and the macro cache

Plan: the "Round 3" section of `.claude/review_1184_followup_fixes_implementation_plan.md`. Four agents
(A Opus, B/C/D Sonnet), then an independent Fable review and four more agents (E/H Opus, F/G Sonnet).

## Round 3 (agents A-D)
- **R3-1/R3-2, cached macro DTO (`b979b70`).** `execution/macro_snapshot.load_cached_macro_dto`
  required SAHMREALTIME, which the cache's only writer never stores, so it returned None on every
  production call, and the risk gate's macro checks silently passed on kill-switch flatten
  proposals and the compose fallback. It now reads only series the writer stores (contract
  constant `FRED_MACRO_HISTORY_SERIES`), derives Sahm through the new pure
  `macro_engine.sahm_from_unrate`, applies the FRED staleness bound against `now`, and returns a
  `data_unavailable` DTO when the cache is partial or stale (None only when there is no cache).
- **R3-3, MCP full pipeline (`8cdfd1b`).** Step 3 dropped Sahm's fallback flag and printed
  `Sahm=0.0` as measured. It now uses `_calculate_sahm_rule_detailed`, prints `unavailable` and
  reports DEGRADED, failing closed.
- **R3-4, the shared-attribute race (`29bb731`).** `main_orchestrator._fetch_macro_with_report`
  reads values and metadata from one `read_macro_snapshot` call. A cycle that captured no metadata
  records every macro key as fabricated instead of reading `last_macro_raw_*` afterwards.
- **R3-5, leftovers (`ddf162a`).** Finite checks replace `x or 0` / truthiness in the fundamentals
  path (NaN is truthy; a measured 0 is falsy). `from_raw_dict`'s currentRatio None becomes NaN.
  The parity test compares float trees with 1e-12 tolerance (the hash-seed flake did not
  reproduce on seeds 0-44). Lead fix: `numbers.Real` so numpy scalars count as measured.

## Fable review findings and fixes (agents E-H)
| # | Finding | Fix (commit) |
|---|---------|--------------|
| F1 | A true Sahm 0.50 computed as 0.4999…, missing the `>= 0.5/0.6` thresholds (FRED 2001-06, 2003-07, 2024-07) | rounded to FRED's 2 decimals (`3925754`) |
| F2 | The cached DTO could not be measured until ~2027-02 (2025-10 UNRATE gap in the 15-month window) | SAHMREALTIME cached as an optional history column and preferred when fresh; UNRATE derivation is the fallback (`3925754`) |
| F3 | REIT/BDC valuation floor fabricated ~$0.04; standard branch a $0.00 sentinel | NaN in every branch; real-yield drag passes NaN (`d80de5c`) |
| F4 | MacroStep defaulted "unknown" to "nothing fabricated" | fails closed like AsyncDataFetchStep (`d79bdd2`) |
| F5 | A cache read error looked like an empty cache, so the gate skipped | all-unavailable DTO; only a missing DB/table/rows is None (`3925754`) |
| F6 | `trigger_macro_engine` printed fallback Sahm/placeholder values | nulled (`d79bdd2`) |
| F7 | DEGRADED line could say RISK ON | RECESSION whenever data_unavailable (`d79bdd2`) |
| F8 | The live UNRATE fallback had no month-grid guard | grid inside `sahm_series_from_unrate` (`3925754`) |
| D3 | No Sahm-fallback input to the kill switch | `run_macro_killswitch(..., *, sahm_used_fallback=False)` (`3925754`) |
| D4 | Validation Sahm used the unshifted formula, no publication lag, positional windows over the gap, and a calm DTO on missing inputs | live formula indexed by release date (month M visible from the last day of M+1), month grid, fail-closed DTOs; lead added the BAA10Y fallback to the signal replay so pre-2023 dates are not all RECESSION (`40ef3d2`) |
| D5 | The flatten-proposal macro test passed only because the DTO was unavailable | measured-kill / measured-calm / partial-cache tests through the real writer (`3925754`) |

## Operator follow-ups
- **Re-run validations.** `python -m scripts.refresh_validations --strategies macro_regime_pit,signal_replay_balanced_blend`
  and review verdict flips (`docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-11-18 entry, PENDING). Stored
  results use the old Sahm formula.
- **Unverified release date.** `_UNRATE_LATE_RELEASES` maps the September 2025 jobs report to 2025-11-20, from the agent's
  memory of the BLS schedule. Confirm it against BLS's release calendar.
- **Rollout.** The cache gets SAHMREALTIME rows on the next `get_macro` top-up (`MACRO_REFRESH_HOURS`).
  Until then the cached path derives Sahm from UNRATE and reports `data_unavailable` while the 2025-10
  gap is in the window.

## Noticed, not fixed
- The cached-DTO as-of filter uses the observation date, not the publication date. That's fine for live
  "now" reads, but not point-in-time for historical as-of reads; no production caller does those.
- `data/historical_store.py` / `data/robinhood_*.py` use `or 0.0` on broker/portfolio values (out of
  scope, needs an operator decision).
