# GDELT deadline/session + Student-t nu bound review fixes (2026-12-20)

Three findings from the xhigh code review of PRs #1725-#1734:

1. `data/sentiment_sources.py::_gdelt_timeout_within_deadline`: the (connect, read)
   timeout of each GDELT request is clamped to the time left before the caller's
   deadline; with less than the connect timeout left the request is not started
   (`GDELTDeadlineReached`, never counted toward the cooldown).
2. `data/sentiment_sources.py::_gdelt_http_get`: one keep-alive `requests.Session` per
   thread (the `data/fmp_client.py::_http_get` pattern), so GDELT's 10-12 s TLS handshake
   is paid once per thread, not per window request. Tests that patch `requests.get` still
   see every call. One replay on a stale pooled connection.
3. `forecasting_engine.py::_mc_student_t_band`: nu within 1e-6 of arch's 2.05 lower
   bound counts as pinned and records no `monte_carlo_t` row.

Tests: `tests/test_gdelt_deadline_session_and_t_nu_bound_2026_12.py`; the GDELT deadline
fixtures in `test_gdelt_rate_limiter.py` / `test_sentiment_ingest_bottlenecks_2026_11_24.py`
now use a 1 s connect timeout (their deadlines are a few seconds). No defaults changed.
