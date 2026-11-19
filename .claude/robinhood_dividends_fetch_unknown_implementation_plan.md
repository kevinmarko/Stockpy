# Plan: a failed Robinhood dividends fetch is "unknown", not $0 (and never a silently truncated total)

## Context
The last open follow-up in `docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md`: `data/robinhood_portfolio.py:405` reads `dividends_raw = r.get_dividends() or []`.

From reading the installed robin_stocks source (`robin_stocks/robinhood/helper.py`):
- `get_dividends()` = `filter_data(request_get(dividends_url(), 'pagination'))`.
- On an HTTP error, or a reply with no `results` key, `request_get` returns `[None]`, and `filter_data([None])` returns **`[]`**.
  - So a failed fetch reaches us as the same `[]` a dividend-free account gets.
  - The snapshot then records **$0** total dividends and $0 per position (CONSTRAINT #4).
- When page 1 loads but a later page fails, `request_get` only *prints* "Additional pages exist but could not be loaded" and returns page 1.
  - The total is silently **too low**.
- Neither case can be detected through `get_dividends()`.

The known-issue doc said robin_stocks "gives no way to tell that apart". That is true of `get_dividends()`, but not of the underlying request. Outcome of this plan: any failed, malformed or truncated dividends read gives `None`, which means unknown. That applies to the account total and to each position, with a WARNING. A real "no dividends" stays `0.0`.

**Decision effect (checked): none for a plain failed fetch.** `engine/advisory.py` reads `dividends_received` in two places, and both treat `None` exactly like `0.0`:
- the cost-basis dividend adjustment, `:1278`;
- the dividend hold bias, `:1316`: `is not None and >= dividend_total_received_hold_bias_usd`.

The one case that can change advice is the **truncated-pages** failure. Today its undercounted total could still cross the hold-bias threshold; with this fix it is unknown, so that position gets no hold bias. That is the honest direction: the bias rests on a number we cannot measure.

All other readers already handle `None`:
- `AccountSnapshot.total_dividends` / `PortfolioPosition.dividends_received` are `Optional` (#1202);
- `RobinhoodPositionDTO` (#1206);
- `HistoricalStore` writes NULL and reads it back as `None`;
- the HTML report shows "—";
- `api/data_api.py` passes `null` through.

## Change: `data/robinhood_portfolio.py`
New `_fetch_dividend_records(session=None) -> Optional[list[dict]]`:
- It walks the dividends endpoint page by page with robin_stocks' authenticated session.
- The default is `robin_stocks.robinhood.helper.SESSION`, the same `requests.Session` `request_get` uses. The URL comes from `r.urls.dividends_url()`.
- Each page call: `session.get(url, timeout=_DIVIDEND_PAGE_TIMEOUT_SECONDS)`, a fixed module constant of 30 s. The whole fetch is already bounded by the login worker's `RH_LOGIN_DEADLINE_SECONDS`, and robin_stocks' own call had no timeout at all. Then `raise_for_status()`, `.json()`, `data["results"]` (must be a list), and `next` to continue.
- Any exception, a non-list `results`, or more than `_DIVIDEND_MAX_PAGES` (100) pages returns **`None`** and logs a WARNING naming the cause (exception class or page number, never response bodies).
- Success returns the full list; a real empty account returns `[]`.

Aggregation in `_fetch_live_snapshot`:
- `records is None`: `total_dividends = None`, and every position's `dividends_received = None`.
- Otherwise the same loop as today, with one tightening. A `paid`/`reinvested` record that cannot be parsed is no longer just skipped, because skipping undercounts:
  - an unparseable `amount` for a known symbol makes that symbol's dividends `None`, and also the total;
  - an unresolvable instrument makes the total `None`. Per-symbol values stay as summed, because the record cannot belong to a held symbol we could identify; it may belong to a sold one.
  - Records in other states are still ignored, and a record for a symbol no longer held still counts toward the total only (unchanged).
- Per position: `divs = None if (records is None or symbol in unknown_symbols) else dividends_by_symbol.get(symbol, 0.0)`.
- Update the function's docstring steps and the comment block.

### Out of scope
- `data/robinhood_client.py::fetch_positions`: same `get_dividends() or []`, but no production caller (left, noted).
- The `r.get_dividends` name in `docs/` and the module header: updated where it describes this flow.

## Tests (each new one fails on today's code)
New `tests/test_robinhood_dividends_fetch.py`. It uses a fake session whose `.get` returns fake responses, so there is no network.
- `_fetch_dividend_records`:
  - one page;
  - two pages joined;
  - a real empty account `[]`;
  - HTTP error on page 1, then `None`;
  - HTTP error on page 2, then `None`, not page 1 alone (the truncation case);
  - missing `results` key, then `None`;
  - non-list `results`, then `None`;
  - `.json()` raising, then `None`;
  - the page cap, then `None`;
  - `timeout=` passed on every call;
  - a WARNING logged on failure.
- Live snapshot through `_fetch_live_snapshot`, using the existing `_patch_robinhood` stub pattern from `tests/test_account_snapshot_null_fields.py`:
  - a failed fetch gives `total_dividends is None` and every `dividends_received is None`;
  - real records give the same totals as today;
  - an empty list gives `0.0` (a measured "none");
  - an unparseable paid amount gives that symbol `None` and the total `None`, while other symbols keep their sums;
  - a non-paid state is ignored;
  - a sold-symbol record counts toward the total only.
- Save → load round trip keeps `None` (DB NULL).
- Existing stubs: `_patch_robinhood` in `tests/test_robinhood_portfolio.py` and `tests/test_account_snapshot_null_fields.py` patch `r.get_dividends`. They are switched to patch `data.robinhood_portfolio._fetch_dividend_records` (same records), so those suites keep running offline and exercise the same aggregation.
- Regression proof: `git apply -R` the source change and show the new tests failing.

## Documentation
- `docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md`: a "Follow-up 3" section with the robin_stocks `[None]` → `filter_data` → `[]` mechanism, the truncated-pages case, the fix, and the hold-bias note. Strike "Still open: get_dividends".
- `docs/architecture/data-layer.md`: the `robinhood_portfolio` paragraph says dividends are `None` when the fetch fails or is truncated.
- `docs/architecture/testing.md`: the new test file.
- `.claude/robinhood_dividends_fetch_unknown_{implementation_plan,task,walkthrough}.md`.
- Check `tests/test_settings_liveness.py` / `tests/test_measure_settings_census.py` before the full gate, and regenerate if line shifts in `data/robinhood_portfolio.py` (which reads settings) require it.

## Verification
1. `pytest tests/test_robinhood_dividends_fetch.py tests/test_robinhood_portfolio.py tests/test_account_snapshot_null_fields.py tests/test_historical_store.py tests/test_advisory*.py -q`.
2. The settings artifacts tests.
3. `make local-ci ARGS="--profile pr"`, with the table in the PR. Note the pre-existing `test_daemon_advisory_shadow_equivalence` golden failure on `main` (#1207) if it is still red, after showing it is red on `main` too.
4. Draft PR from `callingallships/modest-bell-m2yzcc`, subscribe, squash-merge after green, then sync.
