# Plan: paper-liquidity reads the FMP bar store; lab fill-day timing

## Context

On the 2026-12-02 lab fill day `LabSleeveStep` ran 1231.7 s for 975 orders. 201 orders logged
`historical_eod_full_range: exhausted history ...` — each is a live FMP bar download made by
`execution/paper_liquidity.py::_fetch_daily_bars` because the daemon's `price_bars` store does not
hold most lab names, although the same bars already sit in `LOCAL_DATA_ROOT/fmp_eod_bars.db`
(`data/eod_bar_store.py`, refreshed nightly by the lab scheduler).

Read-only investigation found things that change the framing of the brief:

1. **The step's duration is set by the order-rate cap, not by the liquidity downloads.**
   `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` = 60 → `RateWindowPacer(60)` admits 59 orders per 61 s
   (`execution/priority_queue.py:193-194`). 975 orders ≈ 975/59 × 61 ≈ 1008 s; observed ≈ 1020 s
   after the first order. The ~1 s/order *is* the pacer. Removing the liquidity downloads saves
   ~400 FMP requests per fill day (each affected symbol costs the first page plus a wasted
   follow-up page) and per-order latency variance, but **will not shorten the step** while the cap binds.
2. **The ~3.5 min before the first order** is the serial quote loop,
   `for sym in sorted(need): px = await quote_fn(sym)` (`execution/lab_sleeves.py:466-479`): ~500
   sequential `fmp_client.quote` calls. `_fmp_throttle` spaces request issuance ≥
   `FMP_MIN_REQUEST_INTERVAL_SECONDS` (0.25 s) process-wide, so the floor is ~125 s; observed ≈ 210 s
   (0.25 s throttle + ~0.17 s latency, serial). `batch-quote` is documented as refused on this plan
   (`data/fmp_client.py:267`), so there is no batch path. Bounded concurrency could cut at most
   ~85 s and changes no fill price (fills re-fetch their own quote in `submit_order`; plan quotes only
   size quantities). Not in this PR: answered in the notes.
3. **Item 4: the 1800 s timeout is not at risk.** `LabSleeveStep` passes `deadline_s = 0.8 × 1800 =
   1440 s` to the runner; past it, remaining orders are marked `deferred: step deadline` and retried
   by the next hourly cycle (retry-safe; RUNBOOK §3.25 already documents this). So no per-step timeout
   is needed. The real 2027-01-04 effect is **deferral lag**, not abandonment (estimate below). Live lab
   state is on the Mac: `scripts/lab_sleeve_build.py --status` here prints "not decided" for every
   group, so the estimate is from the registered method sizes, and says so.
4. **Item 3 bonus finding:** the false alarm also costs a request. When `from_date` is a weekend/holiday
   the loop sees `earliest > from_date`, requests a follow-up page for `earliest-1`, gets `[]`, warns.
   I will only downgrade the log (as asked) and list skipping that request as an optional follow-up
   (changes request counts that `tests/test_fmp_client.py` pins).

## Changes (runtime tier: "Everything else", PR, no commit to main)

### 1. `execution/paper_liquidity.py` — EOD bar store tier
- Extract the shared window rule from `_stored_daily_bars` into one helper (tz-naive index, `[start,end]`
  window, `>= MIN_SESSIONS + 1` bars, last bar within `_STORED_MAX_LAST_BAR_AGE_DAYS` of `end`).
  `_stored_daily_bars` behaviour is unchanged (its tests must stay green).
- Add `_eod_store_daily_bars(symbol, start, end)`, called by `_fetch_daily_bars` after `price_bars`, before
  the provider. Returns None (→ provider) unless **all** hold; never raises:
  - `data.eod_bar_store.store_enabled()` and `settings.FMP_BARS_ADJUSTMENT == RETURNS_VARIANT`
    ("dividend-adjusted"). This is the adjustment-parity check: the provider path fetches
    `settings.FMP_BARS_ADJUSTMENT` from the same FMP endpoint, so the stored dividend-adjusted variant is
    the same series; any other setting skips the store.
  - The store file already exists (`get_store().db_path.exists()`): `_connect()` mkdirs and runs DDL, so a
    machine without the store must not have one created by a liquidity read.
  - `store.coverage(variant, sym)` exists with `status == "ok"` and a `checked_through`
    (refuse `rescale_pending` / `vendor_truncated`).
  - Read through `min(end, checked_through)` using the public offline reader
    `EodBarStore.read(sym, variant, start, read_end)` (`allow_fetch=False`: zero calls, no admission), then
    apply the shared window rule against the **original** `end`, i.e. the same 5-day freshness rule as
    `price_bars`.
  - Never calls `historical_eod_full_range` (AST guard `tests/test_fmp_eod_single_store_guard.py`
    stays green; `read` is not a job entry point).
- Update the module docstring (sources order: price_bars → EOD store → provider).
- Lookahead: only final bars dated ≤ yesterday (ET) are read; today's bar is never served.
- Known, disclosed difference: stored bars are only as fresh as the last nightly top-up. Dividend-adjusted
  closes shift by the dividend yield on an ex-date between top-ups (return on that day only; ADV
  unaffected). The store's weekly audit/refetch already guards the adjustment epoch.

### 2. `data/fmp_client.py::historical_eod_full_range` — log level
In the empty-follow-up branch, compute the business-day gap between `from_date` and `earliest`
(`numpy.busday_count`, no calendar needed). Gap ≤ 3 business days (weekend + up to two holidays, i.e. the
first row is simply the next session) → `logger.debug`; larger (real short history / IPO) → keep `WARNING`
with the same message. No change to requests, return value or strict-mode behaviour.

### 3. Tests (new, project-scoped names)
- `tests/test_paper_liquidity_eod_store.py` (`pytestmark = real_paper_liquidity`), real `EodBarStore` on a
  tmp db seeded without network (`tests/_eod_bar_store_fakes.py` helpers):
  - **Required:** lab symbol absent from `price_bars` (empty `read_stored_bars`) but present in the store
    → provider mock records **zero** calls; result equals the store's own ADV/vol.
  - **Lookahead perturbation:** mutate every stored bar dated after `end` (today and later) → returned frame
    and `_from_bars` output bit-identical; a deliberately leaky variant (reads through today) must fail the
    same assertion (proves the test can catch a leak).
  - Fall-through to the provider, with the provider called once: no store file (and the file is **not**
    created), symbol missing, `rescale_pending`, `checked_through` > 5 days stale, < 11 sessions,
    `FMP_BARS_ADJUSTMENT="full"`, `EOD_BAR_STORE_ENABLED=False`, store raises.
  - `price_bars` still wins when it can serve (store untouched); `checked_through` one session behind `end`
    (weekend case) still serves.
  - Parity: the same frame via the store path and via the `price_bars` path gives identical `_from_bars`.
- `tests/test_fmp_client.py` (or a new `tests/test_fmp_client_eod_gap_logging.py`): weekend / Thanksgiving /
  New-Year gaps log no WARNING (caplog); a 3-week gap still warns; request count unchanged.

### 4. Docs (named per CLAUDE.md "documentation-update step")
- `docs/architecture/execution.md` (paper liquidity / volume-aware fills bullet): new source order.
- `docs/FMP_INTEGRATION.md` §14: the paper broker's offline read of the store (no admission, no fetch).
- `docs/RUNBOOK.md` §3.25 table row for the late cycle: rate-cap arithmetic and the 2027-01-04 estimate.
- `docs/known_issues/lab_sleeve_fill_day_duration_2026_12.md` (+ index line in `docs/known_issues/README.md`):
  root cause (pacer, not liquidity), prelude cost, estimate, options.
- `docs/architecture/testing.md`: the new test file.
- CLAUDE.md / AGENTS.md: **no change** (no rule, command or top-level fact changes).
- PR artifacts: `.claude/lab_liquidity_eod_store_{implementation_plan,task,walkthrough}.md`.

## Item 4: 2027-01-04 estimate (to go in the PR and known-issue doc; method-size based)
Monday Jan 4 is the first session of January (Jan 1 holiday): monthly, quarterly (L3, L8) and weekly (L5)
arms all fill, and every kept name is resized. Per arm (all assumed eligible): equal_weight ≈ 500,
random ≈ 190 (100 sells + 100 buys), L1 raw ≈ 130–170, L1 managed ≈ 160–200, L6 ≈ 160–190, L3 two arms
≈ 100 buys each (first quarterly fill), L8 ≈ 100 buys (first fill), L5 ≈ 95 (≈85% weekly turnover), L4 ≤ 12,
L7 few (before reporting season). Total ≈ 1,500–1,700 orders, versus 975 on Dec 2.
Time ≈ prelude 210–250 s + orders/59 × 61 s ≈ 1,800–1,950 s of work, so the step **hits the 1,440 s
deadline** and defers ≈ 250–500 orders (≈ 15–30%), taken from the sleeves that sort last
(`lab/l6_low_volatility`, `lab/l7_*`, `lab/l8_value/cheap`; controls and L1 trade first). They fill on the
next hourly cycle; plan and idempotent ids make that retry-safe; lag is recorded for the fidelity read.
It does **not** reach the 1,800 s step timeout. The exact counts need
`scripts/lab_sleeve_build.py --status` and `scripts/lab_sleeves.py --preview` on the Mac after the
2026-12-31/2027-01-02 scheduler passes; I will say the figures are estimates.

## Options proposed for the operator (not implemented; no lab method or fill changes)
- **A (recommended):** raise `PAPER_LAB_MAX_ORDER_RATE_PER_MIN` (lab ledger only, allowed ≤ 600) to ~150
  after this PR lands. With liquidity served offline, per-order cost is ~one quote (0.25 s throttle floor),
  so 1,700 orders take ~11 min instead of ~28 and nothing is deferred. This is a settings change (a
  paper-behaviour default change) and the operator's own 2026-11-27 choice, so it is not made here.
- **B:** concurrent quote prelude (bounded, ≤ ~85 s saved). Separate PR if wanted.
- **C:** per-step timeout for `lab_sleeves`: not needed, the in-step deadline already bounds it at 1,440 s.
- Risk to note: the quote prelude has no deadline check. A FMP cooldown/outage during 500 serial quotes
  could consume the whole 1,800 s and time the step out with nothing ordered (fail-safe, but silent).

## Verification (run and pasted into the PR, not assumed)
1. `pytest tests/test_paper_liquidity_eod_store.py tests/test_batch_review_14_paper_liquidity.py
   tests/test_paper_volume_aware_fills.py tests/test_batch3_review_fixes.py tests/test_fmp_paper_broker*.py
   tests/test_fmp_client*.py tests/test_fmp_eod_single_store_guard.py tests/test_lab_sleeves.py
   tests/test_eod_bar_store*.py tests/test_offline_network_guard_pinned.py
   tests/test_no_missing_call_timeouts.py`
2. `python scripts/local_ci.py --profile quick` (cloud session, so the 16 GB-Mac rule does not apply).
3. Confirm no network and no file creation: the "no store file" test asserts the db is not created.
4. Draft PR with headings Summary, Domain touched, Test plan, Defaults changed (none), Operator notes
   (pacer finding, estimate, options A–C, disclosed stored-bar freshness difference). Merge and deploy
   (`deploy-and-verify`) stay with the operator: the PR changes paper fill inputs.
