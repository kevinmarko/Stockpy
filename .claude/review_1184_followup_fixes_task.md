# Review #1184 follow-up fixes — task tracker

- [x] Plan (`.claude/review_1184_followup_fixes_implementation_plan.md`)
- [x] A (Opus): FRED newest-finite reads, NaN fail-closed, MacroRawSnapshot, API-faithful fakes
- [x] B (Opus): TTM-based DGR, finite price selection in `from_raw_dict`
- [x] C (Sonnet): DPH rescale removed, processing price chain, shared finite helper
- [x] D (Sonnet): regime explainer as-of single normaliser
- [x] Docs: known issue + README index, data-layer.md, signal-engines.md
- [x] Round 1 `make ci`: 13892 passed, 1 failed (stale settings_liveness.json, regenerated)
- [x] Round 2: 8 second-review findings fixed (A2/B2/C2)
- [ ] Final `make ci` + `make local-ci --profile quick` green
- [ ] Draft PR opened, subscribed
- [x] FRED staleness bound (round 2)
- [x] Round 3 (plan section "Round 3"): cached macro DTO derives Sahm from UNRATE + staleness (A),
      MCP full-pipeline Sahm fallback (B), orchestrator/production_steps snapshot reads (C),
      leftovers sweep (D)
- [x] Fable independent review of round 3; F1-F8 and D3-D5 fixed (agents E-H)
- [ ] Final `make local-ci` green on the round-3 head, table in PR #1186
- [ ] Merge PR #1186 (operator asked, 2026-11-18)
