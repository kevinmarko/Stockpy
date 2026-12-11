---
tags: [stockpy-gate-audit]
max_turns: 25
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash, mcp__investyo__list_pilots, mcp__investyo__get_pilot_detail, mcp__investyo__get_doc, mcp__investyo__run_pit_audit, mcp__investyo__run_lookahead_check]
---

Audit every Pilot against the deployability gate and give me the table. Flag anything I should worry about before it goes near the Autopilot.
