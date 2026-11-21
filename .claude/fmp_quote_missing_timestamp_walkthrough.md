# FMP quote missing timestamp: walkthrough

Plan: `.claude/fmp_quote_missing_timestamp_implementation_plan.md`.

## What changed

- `data/market_data.py`
  - `Quote.timestamp` is `Optional[datetime]`. `None` means the age is unknown.
    New field `timestamp_unavailable_reason` (default `None`).
  - `parse_fmp_quote_timestamp(ts_raw)` returns `(datetime, None)` or
    `(None, reason)`. The reason is one of: no timestamp field, not a number
    (including `bool`), not finite, or out of range. It replaces
    `_fmp_quote_timestamp_to_datetime`, which returned the fetch time.
  - `FMPProvider.get_latest_quote` and `get_quotes_batch` pass the reason through.
- `execution/fmp_paper_broker.py`: the stale-quote check uses the same parser.
  An unknown age goes down the same path as a too-old quote: entries are
  rejected; position-reducing orders try the yfinance fallback when
  `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED` is on.
- `pilots/price_provider.py::_quote_staleness`: the reason text now names the
  unknown age. Behavior is unchanged, since it already treated a non-datetime
  as stale.
- `investyo_mcp_server.py` quote tool: an unknown age shows "Age unknown" and
  "as of unknown", never "Live".

## Behavior changes

- **Fill path:** a `NaN`, `"NaN"` or `+inf` timestamp, or one past `datetime`'s
  range (e.g. `1e300`), used to produce a NaN or negative age that passed
  `age > max_age`, so the order **filled**. It is now rejected, or takes the
  yfinance fallback under the existing flag and close-only rule. A missing or
  `null` timestamp was already rejected and still is, with the same
  `quote has no timestamp` message. A `-inf` or non-numeric value was already
  rejected; the message is now `quote age unknown: ...`. Any parseable
  timestamp behaves exactly as before.
- **Quotes:** an FMP quote with no usable timestamp has `timestamp=None` where
  it used to have the fetch time. Paper marking now drops it, or uses the
  yfinance fallback; before, it accepted the quote as current. The latency
  tracker no longer records a fabricated ~0 s sample for it.
- **Not changed (ambiguous, disclosed):** `is_stale`. See the plan.

## Verification (this session)

- Ran `tests/test_fmp_quote_missing_timestamp.py` plus the targeted suites
  listed in the plan: all passed (348 + 560).
- Regression check: the fill-path tests were run against `origin/main`'s
  `execution/fmp_paper_broker.py`. The NaN, NaN-string, +inf and out-of-range
  cases filled there (wrong); they pass with the fix.
- `ruff --select=F821,F822,F823,E9,F401,F841` is clean on the touched Python
  files.
- Not run: `make ci` and `make local-ci`. The lead runs them one at a time.

## Follow-ups

- PR #1248 (`data/frozen_quote_detector.py`): its module and report text say
  timestamp-less FMP quotes carry the fetch time. Update that line when it
  merges. Its logic already reports `None` as `unknown`.
- yfinance `get_latest_quote` still stamps the fetch time (`fast_info` has no
  quote time).
- Whether an unknown age should force `is_stale` (and so advisory STALE) is
  the operator's call.
