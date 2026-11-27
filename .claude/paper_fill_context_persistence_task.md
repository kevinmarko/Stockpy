# Paper fill-context persistence — task tracker

Plan: `.claude/paper_fill_context_persistence_implementation_plan.md` (approved 2026-11-27).

- [x] Store: `paper_orders.fill_context_json` (nullable TEXT), per-column migration (fixes the chained-ALTER skip), `apply_fill(..., fill_context_json=)` on the success path only
- [x] Broker: `_fill_context_json` (strict JSON, non-finite -> null, 8 KB cap, never raises), forwarded only when set
- [x] `pilots/fill_impact.py::summarize_fill_impact` (stdlib only; notional-weighted bps, medians, ADV participation, reasons)
- [x] Readers: Diagnostics bench `fill_realism` (two new headlines, detail fields, per-strategy bps); Experiments drawer `_impact`
- [x] Webapp: types, honest mock fixtures (measured / unrecorded / unavailable), drawer impact count + ADV row
- [x] Tests: new `tests/test_paper_fill_context_persistence.py`; readers updated; `apply_fill` kwarg pin updated
- [x] Live-shape check (real broker fill -> both readers) and headless browser check (drawer + bench)
- [x] Docs: `docs/architecture/{execution,data-layer,testing}.md`
- [ ] Gate: targeted tests, full offline suite, `make local-ci --profile quick`; draft PR, self-review, merge, sync main
