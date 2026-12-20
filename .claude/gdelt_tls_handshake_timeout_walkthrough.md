# GDELT TLS-handshake timeout — walkthrough

1. Noticed on 2026-12-20 that the GDELT breaker's failure streak kept climbing (35 → 40) with no
   success, and every failure was `read timeout=3.0` although the read setting is 5 s.
2. Timed GDELT with curl's stage timers from the Mac: TCP connect 0.05 s, TLS handshake 10-12.7 s.
   urllib3 runs the handshake under the connect timeout, which was a fixed 3 s → every request died
   in the handshake.
3. Also measured that GDELT still answers 429 to most requests (2 of ~20 returned 200), independent
   of spacing, connection reuse or User-Agent. So the fix restores the ability to receive an answer,
   not GDELT's willingness to give one.
4. Raised the connect timeout to 20 s and the read default to 20 s; the breaker keeps a refusing
   host down to one probe per cooldown expiry. Tests pin both against the measured numbers.
5. Verification: 368 passed across the GDELT, sentiment, sector-heat, settings-census and
   call-timeout tests; quick local CI in the PR.
