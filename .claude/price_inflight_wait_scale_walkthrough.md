# Price marks in-flight wait: walkthrough

1. The 11:09 ET cycle profile (after #1661/#1662) showed the post phase still at ~39 s. The byte ledger put it on 92
   serial `/quote` calls from `pilots.price_provider:_fetch_latest_prices`, same as at 09:09, so the keep-alive saved
   ~13 ms per call.
2. Between cycles the ledger showed 184 calls at 11:03-11:04 for the same 92 symbols, each twice ~31 s apart. The log
   at 11:03 is the Pilots API's retrospective build in the daemon process.
3. `_InFlightPrices.run`: a joiner waits `_IN_FLIGHT_WAIT_SECONDS` (30 s). The batch takes ~39 s, and the composite
   quote cache is filled only after the whole batch, so the joiner's own fetch missed the cache for every symbol.
4. Fix: the wait scales with the symbol count (0.5 s per symbol over 30 s, cap 180 s). The fallback after the wait,
   the leader, the cache and every price rule are unchanged.
