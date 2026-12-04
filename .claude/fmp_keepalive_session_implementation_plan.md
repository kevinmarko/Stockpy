# FMP keep-alive session: implementation plan

Goal: reuse HTTP connections to FMP. Tier: runtime code (quick gate), no live-money path.

## Evidence
Live profile 2026-12-04 of one `PaperAccountStore(readonly=True).get_account()`: 92 serial `/quote` calls = 25.6 s;
per call ~0.10 s `_fmp_throttle` sleep, ~0.10 s connect/TLS, rest the request. `data/fmp_client.py::_fmp_get` called a
bare `requests.get` (fresh Session per request). A cycle makes ~520 FMP calls.

## Spec
- Thread-local `requests.Session` (lazy, never shared), `HTTPAdapter(pool_connections=1, pool_maxsize=2, max_retries=0)`.
- `_http_get(url, params, timeout)`: session only while `requests.get is _ORIGINAL_REQUESTS_GET`, else `requests.get(...)`
  as before (about 260 tests patch it). `timeout=` on every call.
- Throttle, metering, plan latch, redaction, Retry-After cap, status handling unchanged.
- Offline guard still refuses; process-global registry check.

## Findings
- `_fmp_get` does NOT retry transport errors (by design: breaker + `FMPUnavailable(kind="transport")`). So a stale
  keep-alive drop would have surfaced as an outage. Added a one-shot replay inside `_http_get` (fresh Session), only when the
  Session had served a request before and the error is a non-timeout `ConnectionError`.
- The offline guard patches `HTTPAdapter.send`; the session path hits it (test added).
- `threading.local()` is not a container factory in `tests/test_process_global_cache_isolation.py`, so nothing is
  registered and `tests/_*.py` is untouched (quick gate suffices).

## Docs
`docs/FMP_INTEGRATION.md` section 24; `docs/architecture/testing.md` row. CLAUDE.md unchanged (no rule/command change).
