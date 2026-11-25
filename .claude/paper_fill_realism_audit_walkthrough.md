# Paper fill realism audit — walkthrough

Branch `paper-fill-realism-audit` (base `origin/main` @ `3c8ac6c`). Findings with file:line
evidence and verdicts for all nine questions: `.claude/paper_fill_realism_audit_2026_11_findings.md`.

## What the audit found

| # | Question | Verdict |
|---|----------|---------|
| 1 | Regular MARKET fill price / spread counted once? | REALISTIC: last trade, spread charged once in the cost (5.50 bp buy / 5.79 bp sell for a large cap, a little pessimistic) |
| 2 | Extended-hours LIMIT fills | REALISTIC for equities (ask/bid, limit bounds); BUG in multi-leg (limit set the price; leg price made up) → F3, F4 |
| 3 | Cost scales with size / ADV / tier? | GAP: no size or ADV term; unknown market cap = cheapest tier → P3 |
| 4 | Partial fills / size vs volume | GAP: all-or-nothing, no ADV or touch-size cap → P3, P4 |
| 5 | Dividends / splits | BUG (splits: 4:1 split shows −75%, −$7,500 on a $10k fixture position) / GAP (dividends never credited: −1.00% of position per $1 on $100) → P1, P2 |
| 6 | Marks / `mark_is_estimated` | REALISTIC |
| 7 | Cash / buying power / shorts / stale prices | GAP: short proceeds spendable, 3.00× gross on 1× equity → F1 |
| 8 | Idempotency | BUG: broker re-priced a FILLED retry (105.00 vs booked 100.00; false REJECTED on a stale quote) → F2 |
| 9 | Time handling | REALISTIC |

## Commits

1. `audit: paper fill realism findings, plan and task tracker (2026-11)`
2. F1 `paper: reserve stock short-sale proceeds from buying power` — `data/paper_account_store.py`
3. F2 `paper: a FILLED client_order_id retry returns the stored fill` — broker preamble +
   `PaperAccountStore.get_filled_order`
4. F3 `paper: multi-leg limit bounds the fill, never sets it` — broker multi-leg branch
5. F4 `paper: never fabricate a multi-leg leg price from the limit` — broker multi-leg branch
6. docs (architecture entries), then this walkthrough.

Each fix has a class in `tests/test_paper_fill_realism_audit_2026_11.py` that was run against
the pre-fix file (by reverting only the fixed file with `git checkout`, then re-applying the
diff — no `git stash`) and failed there: F1 4 of 5, F2 3 of 4, F3 2 of 3, F4 2 of 3 (the
passing ones are the "unchanged behaviour" guards).

## Coordination

`execution/fmp_paper_broker.py` edits are only the new idempotency short-circuit after the
dry-run block and two edits inside the multi-leg branch. The stale-quote reject block
(`paper-stale-quote-reject-hygiene`) is untouched; nothing there needed a finding.

## Off-limits respected

No change to the Robinhood queue, agentic paths, risk-gate decisions, kill switch,
`DANGEROUS_KEYS` or real-money defaults. Sleeves, shadow legs and rule arms stay out of
the freeze count and Kelly (no change to `_bridge_exclusion_reason` / `model_trade_policy`).

## Docs

`docs/known_issues/` four write-ups + README rows; `docs/architecture/execution.md` and
`data-layer.md` entries. CLAUDE.md/AGENTS.md unchanged: their rules ("a limit bounds a fill",
FILLED id is a no-op) already describe the fixed behaviour. `Gravity AI Review Suite.py`
skipped: no review-suite surface changed.
