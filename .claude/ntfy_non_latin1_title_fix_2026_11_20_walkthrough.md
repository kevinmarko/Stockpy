# Walkthrough: ntfy pushes with emoji/em-dash titles were dropped (2026-11-20)

**Found while checking the 2026-11-18 17:38 ET daemon cycle.** The daemon log showed 13
`ntfy notification failed (unexpected): 'latin-1' codec can't encode character ...` warnings in
that cycle, and 56 between 2026-11-16 and 2026-11-18.

**Cause.** `alerting.py::notify` and `alerting_mcp/notifier.py::_send_ntfy` put the title in the
`Title` header raw. `http.client` encodes headers as Latin-1, so `urlopen` raised before sending:
- `notify` swallowed the error, so the push was lost.
- `_send_ntfy` let it escape to its caller, because it caught only `URLError`/`OSError`.

**Fix.** `alerting.ntfy_header_value()`: ASCII passes through unchanged; anything else becomes an
RFC 2047 `=?UTF-8?B?...?=` word, the encoding ntfy's docs give for non-ASCII titles; CR/LF are
flattened. Both senders use it, and `_send_ntfy` now also catches every remaining exception.
No behaviour change for ASCII titles, bodies, priorities or topics.

**Verification.**
- `tests/test_alerting_ntfy_non_ascii_title.py` (19 tests): `notify` runs end to end against a
  real local HTTP server, because a mock would accept any string.
- `tests/test_alerting.py`, `tests/test_alerting_mcp_notifier.py` and `tests/test_alerts.py` also
  pass: 89 passed in total.
- Mutation check: reverting the `Title` change in both senders fails 6 tests.
- `scripts/local_ci.py --profile pr`: table in the PR.

**Not done.** A real push to ntfy.sh. The topic is the operator's secret and lives only on their
Mac. The first emoji-titled alert after the restart is the live check.

**Docs.**
- `docs/known_issues/ntfy_non_latin1_title_dropped_pushes_2026_11.md`, plus a row in the README index.
- `docs/architecture/orchestration-entrypoints.md` (the `alerting.py` entry).
