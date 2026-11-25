# Agentic preflight/review: code-review follow-up fixes — implementation plan

Follow-up to #1156 (BUY-only trade-quality vetoes + outcome feedback). A high-effort
code review of that commit found 10 issues; this plan fixes all of them with minimal
edits. Feature freeze: these are bug fixes (fail-open safety gaps and dishonest
measurements), which the freeze allows.

## Preflight (`execution/agentic_preflight.py`)
1. Sector veto: count exposure with an unknown sector worst-case. If the known count
   is over the limit → `sector_limit`; else if the unknown-sector exposure could put
   it over → `sector_unavailable` (missing input vetoes the BUY).
2. Sector exposure = held positions with shares ∪ open resting BUY orders ∪ pending
   BUY phone approvals ∪ this cycle's earlier surviving BUYs.
3. Spread veto: a crossed quote (bid > ask) → `spread_unavailable`; locked (0) passes.
4. New `IntentVerdict.quote_price` (side's live quote before limit padding) so the
   review can measure honest slippage.
5. One unknown-sector rule: public `UNKNOWN_SECTOR_NAMES`, imported by
   `execution/queue_builder.py`.

## Review (`execution/agentic_review.py`, measurement only)
6. Slippage against `quote_price` only; absent → not measured (note), never the padded limit.
7. Fills matched to placements by order identity (`mcp_order_id` / `ref_id`); day-key
   fallback only when exactly one placement has that key, else `fill_unattributed`.
8. Approval latency: approved/auto_approved/declined; expired counted separately.
9. Hit rate labelled mark-to-review-time, `sufficient_sample` (n_decided ≥ 10),
   `n_unfilled` split out.

## Agent prompts
10. `rh-risk-manager.md` and `rh-agentic-cycle.md`: fetch ALL open orders (no
    `agent_initiated` filter) so hand-placed resting BUYs block duplicates and are reserved.

## Tests
Preflight sector/spread/quote_price cases; review slippage/matching/latency/sample
cases; producer `normalize_symbol_sectors` + shared-rule parity; `AgenticQueueStep`
writes `symbol_sectors` (HOLD-only symbol) in shadow and primary, and nothing on a
synthetic cycle.

## Documentation
`docs/architecture/execution.md` (preflight + review bullets),
`.claude/agents/rh-risk-manager.md`, `.claude/commands/rh-agentic-cycle.md`,
`.claude/agentic_trade_quality_walkthrough.md` (dated follow-up section), and this
plan plus `.claude/agentic_review_findings_fixes_task.md` /
`.claude/agentic_review_findings_fixes_walkthrough.md`. No CLAUDE.md change (no rule changed).
