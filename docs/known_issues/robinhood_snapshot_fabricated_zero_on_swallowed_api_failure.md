# Known issue (2026-08-24): Robinhood live snapshot fabricated $0 equity/buying-power on a swallowed robin_stocks API failure

**Status: fixed.** Branch `fix-rh-snapshot-fabrication`; residual paths closed 2026-11-19 (see "Follow-up" at the end); Scenario B closed 2026-11-20 ("Follow-up 5").

## What happened

`data/robinhood_portfolio.py::_fetch_live_snapshot()` read the account-level
equity and buying-power fields as:

```python
portfolio_profile: dict = r.load_portfolio_profile() or {}
account_profile: dict = r.load_account_profile() or {}

equity_str: str = (
    portfolio_profile.get("equity")
    or portfolio_profile.get("extended_hours_equity")
    or "0"
)
buying_power_str: str = (
    account_profile.get("buying_power")
    or account_profile.get("cash")
    or "0"
)
total_equity = float(equity_str or 0.0)
buying_power = float(buying_power_str or 0.0)
```

**Root cause, confirmed against the installed `robin_stocks` source**
(`robin_stocks/robinhood/helper.py::request_get`, `dataType='indexzero'`,
which `load_portfolio_profile()`/`load_account_profile()` both call
internally): on a non-200 HTTP response, a missing `"results"` key, or an
empty `"results"` list, `request_get` does **not** raise — it prints a
message and returns bare `None`. `build_holdings()` behaves the same way
(`robin_stocks/robinhood/account.py:770-771`: `if not positions_data or not
portfolios_data or not accounts_data: return({})`). None of these three
calls ever propagate an auth failure, rate limit, or transient 5xx as an
exception — they all silently degrade to an empty/`None` result.

This module's `... or {}` / `... or "0"` fallbacks then treated that
swallowed failure exactly like a legitimate response, silently substituting
a fabricated `$0` equity/buying-power reading with zero indication anything
had gone wrong — a CONSTRAINT #4 violation.

## Why this was severe

Because `_fetch_live_snapshot()` never raised on this path,
`fetch_account_snapshot()`'s existing, correctly-implemented three-tier
DB → JSON-cache → live fallback (its outer `try/except` around the live
fetch) was **never invoked** — the fabricated snapshot was instead treated
as a bona fide successful fetch, unconditionally written to both the JSON
cache and the DB via `_write_cache()`/`HistoricalStore.save_account_snapshot()`,
and then served as genuinely "fresh" (`is_stale() == False`) for up to
`max_age_hours` (default 20 h) on every subsequent call. Any downstream
sizing/risk-gate/reporting consumer reading `total_equity`/`buying_power`
during that window would silently see a fabricated `$0` for a real,
non-empty account.

## Reproduced end-to-end (before the fix)

Both scenarios below were reproduced against the real, unmodified
`_fetch_live_snapshot()` with `robin_stocks` monkeypatched — no code under
test was changed to make them fail:

- **Scenario A** — the profile calls return a malformed/empty body (auth
  failure, rate limit, transient error) while the holdings call succeeds:
  produced a snapshot with a real position (e.g. AAPL) but
  `total_equity=0.0`/`buying_power=0.0`, no exception raised.
- **Scenario B** — `build_holdings()`'s own *internal* profile round-trip
  transiently fails (it calls `load_portfolio_profile()`/
  `load_account_profile()` itself, separately from this module's own later
  calls at what were then lines ~367-368) while this module's later, direct
  profile calls succeed: produced `positions={}` with
  `total_equity=50000.0`/`buying_power=1234.56` — an internally-inconsistent
  "$50k account holding nothing" snapshot, also with no exception raised.
  This module makes two independent round-trips for profile data (once
  inside `build_holdings()`, once again directly a few lines later), so a
  transient hiccup landing between them is a real, not contrived, trigger.

## The fix

After `r.load_portfolio_profile()`/`r.load_account_profile()`, the code now
validates that each returned a genuinely non-empty, well-formed response
**before** treating the live fetch as successful:

```python
portfolio_profile: dict = r.load_portfolio_profile() or {}
account_profile: dict = r.load_account_profile() or {}

if not portfolio_profile:
    raise RuntimeError(...)  # "load_portfolio_profile() returned an empty/malformed response..."
if not account_profile:
    raise RuntimeError(...)  # "load_account_profile() returned an empty/malformed response..."
```

A raised exception flows into the *existing*, already-correct three-tier
fallback in `fetch_account_snapshot()` — no new fallback logic was needed,
only making the failure actually observable.

**Why this signal is unambiguous.** Robinhood's own "indexzero" profile
record always carries its full field set on a genuine response — a real
account, even a brand-new one with zero everything, reports real (possibly
`"0.00"`) values for `equity`/`buying_power`, not a missing dict entirely.
Verified directly against the `robin_stocks` source: `request_get(...,
dataType='indexzero')`'s only way to return an empty dict-like value on
success would require `data['results'][0]` to itself be falsy, which
Robinhood's API never returns for a real account — the `None`/failure path
is entirely distinct and produces the empty/`None` result this fix guards
on.

**Why `build_holdings()` returning `{}` is deliberately *not* guarded the
same way.** Unlike the two profile calls, `build_holdings()` returning `{}`
is genuinely ambiguous — it is also `robin_stocks`' own return value for a
real account that legitimately holds zero positions (e.g. an account that
just deposited cash and hasn't bought anything yet, where `equity`/
`buying_power` are real, non-zero values). Structuring the check around
"did we get a well-formed response at all" (the two profile dicts) rather
than "is there any content" (`build_holdings()`'s dict) is what lets a
genuinely empty account pass through un-flagged while still closing the
fabricated-$0 hole. Scenario B above therefore still does not raise after
this fix — its `positions={}` outcome is an accepted, disclosed scope
boundary (see Tests below), not a residual gap this change attempts to
close: there is no way to distinguish "build_holdings()'s own internal
profile call had a transient hiccup" from "this account really holds
nothing" without also risking a false failure on every legitimate
zero-position account.

**Secondary, related fix — asymmetric exception-fallback fan-out.** The
live-fetch-*exception* handler in `fetch_account_snapshot()` (the outer
`try/except` around `_fetch_live_snapshot()`) previously only checked the
JSON cache tier on failure, never the DB tier — asymmetric with the
"auto-refresh disabled" branch a few lines above it, which already
correctly checks DB then JSON. This is now consistent: DB first, then JSON,
matching the existing order used elsewhere in this same function. This
guards against a JSON-cache-missing-but-DB-present split (a real class of
gap this repo has hit before — see
`docs/known_issues/forecast_tracker_local_data_root_split.md` for a prior
`LOCAL_DATA_ROOT`/worktree desync between two stores).

## Tests

`tests/test_robinhood_portfolio.py`:

- `TestFetchLiveSnapshotFailsClosedOnMalformedProfile` — Scenario A
  reproduced against the real `_fetch_live_snapshot()`: an empty
  `load_portfolio_profile()`/`load_account_profile()` dict (and the bare
  `None` robin_stocks actually returns) now raises `RuntimeError` naming
  the failing call, even when holdings and the other profile call both
  succeeded with real values; a dedicated end-to-end test
  (`test_failure_flows_through_three_tier_fallback_to_stale_cache`) drives
  the *public* `fetch_account_snapshot(force=True)` entry point through the
  unmodified live-fetch code path and confirms the raised failure correctly
  reaches the existing DB → JSON-cache fallback, returning the honest stale
  cache instead of a fabricated $0 snapshot.
- `TestFetchLiveSnapshotHoldingsAmbiguity` — documents and locks in the
  deliberate scope boundary: Scenario B (`build_holdings()={}` with
  well-formed, non-zero profile dicts) and a genuinely-empty new account
  (`build_holdings()={}` with well-formed, all-`"0.00"` profile dicts) both
  do **not** raise.
- `TestLiveFetchExceptionFallbackChecksBothTiers` — the exception-fallback
  path now checks DB first (JSON cache absent), falls through to JSON when
  the DB read itself fails, and still raises when neither tier has
  anything.

One pre-existing test
(`TestFetchLiveSnapshotLoginDelegation::test_worker_marker_set_calls_login_with_device_approval_mode`)
previously used empty `{}` profile dicts purely to check `r.login()`'s call
arguments, not to exercise this fabrication path — updated to use
well-formed (`"0.00"`) dicts so it keeps testing what it was written to
test.

## What's still open

- (Fixed 2026-11-20, see "Follow-up 5".) Scenario B's internally-inconsistent-looking `positions={}` +
  real-nonzero-equity outcome is not fully closed — see "Why
  `build_holdings()` returning `{}` is deliberately not guarded the same
  way" above. A future fix disambiguating this would need a different
  signal than emptiness alone (e.g. retrying `build_holdings()` once before
  giving up, or reading Robinhood's raw HTTP status rather than
  `robin_stocks`' already-swallowed result) — out of scope for this change.

## Follow-up (2026-11-19): the residual missing-field path and the DB reader

The fix above raises on an **empty** profile. Two smaller paths still made a
fake `0.0`, and both are now closed:

1. **A non-empty profile missing the field.** `equity … or "0"` and
   `buying_power … or "0"` still turned a profile that lacked both fields of
   its fallback chain into a real-looking `$0`. The chains are unchanged
   (first present, non-empty field wins), but no parsable field now gives
   `None` plus a WARNING. A genuine `"0.0000"` still parses to `0.0`.
   `average_buy_price` likewise gives `average_cost=None`, not `0.0`.
2. **`HistoricalStore.latest_account_snapshot()`** read NULL
   `buying_power`/`total_equity`/`total_dividends` and NULL `avg_cost` with
   `or 0.0`. They are now passed through as `None`.

To allow this, `AccountSnapshot.buying_power/total_equity/total_dividends`
and `PortfolioPosition.average_cost` are now `Optional[float]`, where `None`
means unknown and never zero. Readers that formatted or `float()`-ed these
fields were made `None`-safe:
- `investyo_mcp_server.py` shows "unavailable";
- `broker_live_execution_mcp.py` emits `null`;
- the HTML report shows "—";
- `data/portfolio_sync.py::build_sync_report` reads it as NaN. It used to
  call `float(None)` and would have broken the tracked-universe sync.

The execution readers (`execution/queue_builder.py`, `execution/compose.py`)
already coerce an unknown equity to "no BUY intent", so they fail closed
with no change.

**Deliberately unchanged: a missing `quantity` still reads as 0 shares, now
with a WARNING.** Dropping the holding instead would remove the symbol from
the tracked universe and from the "held now" set that
`data/portfolio_sync.py` builds from the position keys, which could record a
fake close. 0 shares means "not held" to `engine/advisory.py`, the safe
direction. An unparseable quantity still skips the holding, as before.

Still open (pre-existing, separate):
- `r.get_dividends() or []` reads a swallowed dividends failure as $0
  dividends. robin_stocks gives no signal to tell that apart from "no
  dividends".
- ~~`dto_models.RobinhoodPositionDTO._to_float` defaults `None` to `0.0`
  for every DTO field.~~ Fixed 2026-11-19, see the next section.

Tests:
- `tests/test_account_snapshot_null_fields.py`;
- the `None`-reader tests in `tests/test_investyo_mcp_server.py`,
  `tests/test_broker_live_execution_mcp.py`, `tests/test_html_report.py`
  and `tests/test_portfolio_sync.py`;
- `webapp/src/screens/Portfolio.test.tsx`.

## Follow-up 2 (2026-11-19): the DTO stops turning the unknown back into 0.0

The snapshot kept an unknown average cost / dividend total as `None`, but one
hop downstream `account_snapshot_to_robinhood_positions` built a
`dto_models.RobinhoodPositionDTO`, whose constructor ran
`_to_float(x)` with its default `0.0`. The unknown became a real-looking
zero again:
- `StrategyEngine.evaluate_security` wrote `"Robinhood Avg Cost": 0.0`;
- `true_break_even` became `max(0, 0 - divs/shares) = 0`, so
  `_generate_robinhood_advice` printed a fabricated **"Up 0.00%"**;
- a NaN dividend total also gave break-even 0, because `max(0.0, nan)` is
  `0.0` in Python (a quirk `tests/test_dto_boundary_contracts.py` had pinned);
- the HTML report read the unknown cost as 0, so its derived unrealized P&L
  was the whole market value. An unpriced holding (price 0 stand-in) likewise
  showed its whole cost basis as a loss.

Fix:
- `RobinhoodPositionDTO.average_cost` / `total_dividends` are
  `Optional[float]` (`None` for an explicit `None`, NaN/inf or unparseable).
  Omitting `total_dividends` still means "no dividends" (`0.0`).
- `true_break_even` is `None` for an unknown cost; an unknown dividend total
  means no dividend adjustment (the rule `engine/advisory.py` already uses).
- `strategy_engine.py` writes NaN (JSON `null`) for those two columns and
  advice that keeps the signal but says the return is unknown.
- The HTML report derives unrealized P&L / % only from a known cost basis and
  a real price; otherwise "—". An unknown dividend total renders "—".

No trading decision reads these values: the DTO feeds only the four
Robinhood display columns and the advice string (`is_held` reads
`Robinhood Shares`, unchanged). Pinned by
`tests/test_strategy_eval_display_honesty.py::test_held_position_with_unknown_cost_is_nan_not_zero`.

Checked and left unchanged: `execution/queue_builder._build_risk_context`
maps an unknown average cost (and unrealized P&L) to `0.0` in the queue's
risk context. That is harmless: `PreTradeRiskGate` never reads
`avg_entry_price`, and the queue skips `portfolio_heat` with the other
account-level checks (`QUEUE_DEFERRED_CHECKS = ACCOUNT_LEVEL_CHECKS`), which
the Agentic preflight runs against the live Agentic account.

`data/robinhood_client.py::fetch_positions` (`float(... or 0.0)`) had no
production caller and was removed in follow-up 4 below. (`r.get_dividends() or
[]` is fixed in follow-up 3 below.)

## Follow-up 3 (2026-11-19): a failed dividends read is unknown, not $0

`_fetch_live_snapshot` read `r.get_dividends() or []`. The installed
robin_stocks source shows why a failure could not be told apart:
`get_dividends()` is `filter_data(request_get(dividends_url(), 'pagination'))`.
On an HTTP error or a reply without a `results` key, `request_get` returns
`[None]`, and `filter_data([None])` returns `[]`, the same value a
dividend-free account gets. So a failed fetch recorded **$0** total and $0
per position. Worse, when page 1 loaded but a later page failed, `request_get`
only printed "Additional pages exist but could not be loaded" and returned
page 1, so the total was silently **too low**.

Fix (`data/robinhood_portfolio.py`):
- `_fetch_dividend_records()` walks the endpoint page by page with
  robin_stocks' own authenticated session (`helper.SESSION`), with a 30 s
  per-page timeout (robin_stocks passed none) and a 100-page cap. Any HTTP
  error, transport error, unparseable JSON, missing/non-list `results` or
  runaway `next` chain returns `None` plus a WARNING. A real empty account is
  `[]`.
- `None` makes `AccountSnapshot.total_dividends` and every position's
  `dividends_received` `None` (unknown). The DB stores NULL and reads it back
  as `None`; every reader already handled `None` (#1202, #1206).
- A `paid`/`reinvested` record with no usable amount used to be skipped or
  read as 0 (`or 0.0`), undercounting. It now makes that symbol's dividends
  and the total unknown. A record with no instrument makes only the total
  unknown. A record for a symbol no longer held still counts toward the total
  only (unchanged).

Decision effect: `engine/advisory.py` treats `None` exactly like `0.0` in both
places it reads dividends (the cost-basis adjustment and the dividend hold
bias), so a plain failed fetch gives the same advice as before. The one
difference is the truncated-pages case: an undercounted total that still
crossed the hold-bias threshold no longer does, because the total is unknown.

Tests: `tests/test_robinhood_dividends_fetch.py`. The `_patch_robinhood`
stubs in `tests/test_robinhood_portfolio.py` and
`tests/test_account_snapshot_null_fields.py` now stub
`_fetch_dividend_records` instead of `r.get_dividends`.

## Follow-up 4 (2026-11-20): the unused `fetch_positions` path is removed

`data/robinhood_client.py::RobinhoodClient.fetch_positions` repeated both
patterns this doc fixes: `float(average_buy_price or 0.0)` (an unknown cost
became $0) and `r.get_dividends() or []` (a failed read became $0 of
dividends). Its only caller was `discover_universe`, and nothing in production
called either one: `main_orchestrator.py` moved to `fetch_account_snapshot` in
2026-07, the Streamlit panel that used the class was deleted in 2026-09, and
`RobinhoodClient.login()` only succeeds inside the isolated login worker, so
`is_authenticated` is never true in a normal process. Both are deleted rather
than fixed (code removal is allowed during the feature freeze, and git history
keeps them). The watchlist helpers `data/portfolio_sync.py` uses
(`discover_watchlists`, `_file_tickers`, `_watchlist_files_from_env`,
`_sanitize_tickers`) are unchanged.

- `tests/test_robinhood_client.py::TestRemovedHoldingsPath` fails if
  `fetch_positions` or `discover_universe` comes back, or if the module calls
  `get_dividends`/`build_holdings` again.
- The Gravity portfolio-sync audit's check (e) now runs `discover_watchlists`
  through the real `_watchlist_tickers` parsing (`discover_watchlists_dedup_sort`).

Status: every item in this write-up is closed.

Update (2026-11-20): the rest of `data/robinhood_client.py` was removed as well (the class, its
worker-only login and the Robinhood "Lists" discovery, which never ran because no production
caller passed a client). The plain-text watchlist helpers moved to `data/portfolio_sync.py`, and
the guard tests now live in `tests/test_portfolio_sync.py::TestRobinhoodClientRemoved`.

## Follow-up 5 (2026-11-20): Scenario B closed

The signal "emptiness alone" lacked is in the portfolio profile:
`load_portfolio_profile()`'s `market_value` (robin_stocks' documented keys
include `market_value` and `extended_hours_market_value`) is the value of the
securities held, with cash excluded. A cash-only account reports `0.0000`; an
account that holds stock reports more than 0. So in `_fetch_live_snapshot()`:

- the two profile calls (and their empty-response raises) now run **before**
  `build_holdings()` (they are independent reads; the order change has no
  other effect);
- when `build_holdings()` returns `{}` and `market_value` (else
  `extended_hours_market_value`) is above 0, it is retried once; if it is
  still `{}`, `RuntimeError` is raised, which `fetch_account_snapshot()`'s DB
  -> JSON-cache fallback handles exactly as for Scenario A. No empty book is
  persisted.
- `market_value` of 0 (cash-only account) keeps `{}` as a real empty book,
  with no retry. A profile with no usable `market_value` keeps the old
  behavior (an empty book is accepted), since nothing then tells the two
  cases apart.

Effect: every reader of the snapshot (the tracked universe, advisory, the
queue builder) now gets the last real snapshot, flagged stale, instead of a
fabricated empty book that could untrack held symbols or read as closes.

Tests: `tests/test_robinhood_portfolio.py::TestFetchLiveSnapshotEmptyHoldingsWithMarketValue`
(retry then raise, the extended-hours field, a retry that succeeds, a cash-only
account, and the public `fetch_account_snapshot(force=True)` falling back to
the cache). `TestFetchLiveSnapshotHoldingsAmbiguity` still pins the no-
`market_value` case.
