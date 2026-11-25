# Paper Broker: one live mark per load: task tracker

- [x] Find where a load prices positions (/account once, /portfolio twice)
- [x] One DB read and one mark for /portfolio and the position detail
- [x] Concurrent identical quote fetches share one call
- [x] Dedupe unpriced symbols in /account
- [x] Targeted tests, quick profile, live browser check
- [ ] Follow-up: shared read-only engine with a test-safe reset hook
