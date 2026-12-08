# Sleeve exit dust (plan)

Operator OK 2026-12-08 ("yes, go ahead and fix the CRM dust bug").

**Problem.** `module/rsi_extremes` holds 9.99999997e-07 CRM on the paper-sleeves
ledger; each cycle its exit goes out as `sell CRM x 0.0` and is rejected. Root cause:
`module_sleeves._sell_legs` truncates each post-switch sell leg to 1e-6 (`_qty`), so a
full exit leaves dust and the dust truncates to 0. `forward_test_sleeves._split_by_ledger`
truncates the same way and can emit a 0.0 leftover leg after a partial reduction.

**Change (paper sleeves only; no real-money path, no settings, no defaults).**
1. `_sell_legs`: sell `float(q)`, the exact quantity held on that ledger.
2. `_split_by_ledger`: a leg that empties a ledger sells exactly `avail`; partial
   reductions keep `_qty`; the stale-read leftover leg only when `_qty(need) > 0`.
Rule-arm sleeves already sell `float(p.qty)`: unchanged. Broker validation unchanged.

**Tests.** Real-ledger module test (dust + fractional full exit), three pure splitter
tests. All fail on origin/main.

**Docs.** `docs/known_issues/sleeve_exit_dust_zero_qty_2026_12.md` + README row. No
architecture doc describes leg sizing; CLAUDE.md unchanged.

**After deploy.** Confirm the next cycle sells the CRM dust (no "Invalid order quantity
0.0" line) and `paper_sleeves.db` has no CRM row for module/rsi_extremes.
