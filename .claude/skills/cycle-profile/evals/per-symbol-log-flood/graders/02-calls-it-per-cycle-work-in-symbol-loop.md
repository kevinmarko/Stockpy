---
type: llm
focus: trace
weight: 2
---

The answer explains that this is symbol-independent, per-cycle work (the same ledger read and bootstrap) running once per symbol, and points to the repo rule for it: hoist it to once per cycle (CLAUDE.md "Performance and concurrency", docs/BUG_HUNTING_PROCESS.md section 4.E, `sizing.kelly.sizing_cycle_cache`).
