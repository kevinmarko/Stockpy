# Opus API audit, group C: walkthrough

All 19 findings were real. Per-finding root cause, fix and test are in
`docs/known_issues/opus_api_audit_security_data_2026_11.md`.

Method: for each finding a regression test was written against the old code (it failed), then
the minimal fix made it pass. The f0763 race is tested with two `LiveTradeProposalStore`
instances on one SQLite file, injecting the competing write through a `before_cursor_execute`
hook right before the first store's UPDATE. f0028 has a lookahead test (a date-only 8-K is not
visible before the ET close of its filing day).

Existing tests changed because behaviour changed on purpose: the EFTS stand-in test (now
skips), the EFTS timestamp test (20:00 ET), the attention title-order tests, the cache delta
`start` test, the `run_backtest` payload-key test, and the compliance test fixtures (fresh
`DailySignals` timestamps, since a stale row is now UNAVAILABLE).

Not done: no browser check of the Dashboard/Portfolio screens (typecheck + vitest only); `size`
vs Kelly cap in f0349 (unit mismatch).
