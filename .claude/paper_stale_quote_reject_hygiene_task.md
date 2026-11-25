# Paper stale-quote reject hygiene: task tracker

- [x] Branch `paper-stale-quote-reject-hygiene` from origin/main
- [x] `execution/stale_quote_rejects.py` (thread-safe, bounded, ET-session keyed)
- [x] Broker records each stale reject; WARNING the first time, INFO with count on repeats
- [x] OrderManager "Order not accepted": ERROR the first time, INFO with count on repeats
- [x] `state_snapshot.json` `paper_stuck_exits` + parity pin
- [x] Register the tally in `tests/_process_global_caches.py`
- [x] Regression tests run both ways (5 fail before, 12 pass after)
- [x] Known-issue write-up + README row + architecture bullet
- [x] Quick gate (all selected steps passed); draft PR opened
