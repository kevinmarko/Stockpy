# Fill quote attribution — walkthrough

Handoff item 2: ~17 `/quote` calls an hour were labelled `concurrent.futures.thread:run` in the FMP ledger.

- **Cause.** `FMPPaperBroker.submit_order` and `get_live_quote_price` ran `asyncio.to_thread(fmp_client.quote, symbol)`.
  `to_thread` runs the function on a `concurrent.futures` worker whose stack holds only `fmp_client` frames, so
  `fmp_usage.caller_label` fell back to the first frame outside `data.fmp_client`: the pool's `run`. They are paper
  fills: the broker step and the sleeves, at the end of each cycle.
- **Fix.** Both calls go through `execution/fmp_paper_broker.py::_fetch_fill_quote`, a named function in a
  non-plumbing module. No behavior change: same request, same freshness. Tests that patch `data.fmp_client.quote` keep
  working because the helper looks the attribute up at call time.
- **Tests.** `tests/test_fmp_paper_broker_fill_quote_attribution.py`. A fake `quote` whose frame counts as plumbing
  records the label; the control test reproduces the old label. Broker and ledger test files: 376 passed.
- **Docs.** `docs/FMP_INTEGRATION.md` §27 (closing note).
