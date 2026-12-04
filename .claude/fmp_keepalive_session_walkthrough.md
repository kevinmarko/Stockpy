# FMP keep-alive session: walkthrough
`data/fmp_client.py`: new `_http_local` (threading.local), `_ORIGINAL_REQUESTS_GET`, `_new_http_session()`, `_http_get()`;
`_fmp_get` now calls `_http_get(url, query, timeout)` in place of `requests.get`. Nothing else in `_fmp_get` changed.
Stale keep-alive: one replay on a fresh Session inside `_http_get` (invisible to `_fmp_get`, metered once).
Tests: `tests/test_fmp_client_keepalive_session.py` (10). Fail-first on origin/main: 6 fail (shared session, per-thread
sessions, pool config, stale replay, replay metered once, offline guard on the session); 4 are regression guards that pass on both.
Defaults changed: none. Impact is an ESTIMATE (~0.1 s per FMP call), to be measured with `cycle-profile`.
