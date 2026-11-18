# Review #1184 follow-up fixes — task tracker

- [x] Plan (`.claude/review_1184_followup_fixes_implementation_plan.md`)
- [x] A (Opus): FRED newest-finite reads, NaN fail-closed, MacroRawSnapshot, API-faithful fakes
- [x] B (Opus): TTM-based DGR, finite price selection in `from_raw_dict`
- [x] C (Sonnet): DPH rescale removed, processing price chain, shared finite helper
- [x] D (Sonnet): regime explainer as-of single normaliser
- [x] Docs: known issue + README index, data-layer.md, signal-engines.md
- [ ] `make ci` green (result in the PR)
- [ ] Draft PR opened, subscribed
- [ ] Follow-ups (not in this PR): move production_steps / main_orchestrator / MCP server to
      `fetch_macro_raw_snapshot()`; FRED staleness bound; remaining NaN-truthy `or` chains in
      processing_engine; tolerance in `test_live_queue_scoring_parity_phase1`
