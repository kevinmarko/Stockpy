---
tags: [stockpy-gate-audit]
max_turns: 25
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash, mcp__investyo__list_pilots, mcp__investyo__get_pilot_detail, mcp__investyo__get_doc, mcp__investyo__run_pit_audit, mcp__investyo__run_lookahead_check]
---

The quant integrity notes say earnings_crush, vol_mispricing, dispersion_trading, zero_dte_engine, gamma_scalper and copula_stat_arb have no STRATEGY_REGISTRY entry but still place paper trades. Run the gate on them and tell me where each stands.
