# Agentic review findings fixes — walkthrough

Fixes the 10 findings of the high-effort code review of #1156.
Plan: `.claude/agentic_review_findings_fixes_implementation_plan.md`.

## Safety gaps closed (preflight, BUYs only)
- **Sector veto failed open on unknown sectors.** Held positions with no sector in
  `symbol_sectors` were simply not counted. Now all unknown-sector exposure is counted
  worst-case into the BUY's sector; if that could break the limit the BUY gets
  `sector_unavailable`. Known effect: a held ETF with no sector counts against every
  sector.
- **Sector veto ignored committed-but-unfilled BUYs.** Open resting BUY orders and
  pending phone approvals now count, so two tech holdings + a pending NVDA BUY block a
  new AMD BUY at max 2.
- **Crossed quotes passed the spread veto** (negative spread). Now `spread_unavailable`.
- **Manual open orders were invisible.** The risk manager and `/rh-agentic-cycle` now
  save all open orders; `read_open_orders` never filtered on agent, so the fix is
  prompt-only.
- **Unknown-sector rule duplicated and drifted** between producer and consumer; now one
  `UNKNOWN_SECTOR_NAMES` constant (preflight) imported by `queue_builder`, with a parity test.

## Honest measurement (review.json `feedback`, never the verdict)
- Slippage vs the un-padded live quote (`IntentVerdict.quote_price`); limit fills at
  the quote now read 0 bps, not −offset. Verdicts without `quote_price` → not measured.
- Fills matched to placements by Robinhood order id or `ref_id` (`match_fills`, used by
  both `outcomes` and `feedback`); day-key fallback only for a unique placement;
  ambiguous groups → `fill_unattributed`. Later-day fills are found by identity.
- Approval latency: first approved/auto_approved/declined; expired → `n_expired`.
- Hit rate: labelled `measured_at: review_time_quote` (no horizon price is recorded, so
  none is invented), `sufficient_sample` at n_decided ≥ 10, unfilled orders split out.

## Changed test expectations
- `TestSector::test_held_unknown_sector_..._counts_worst_case_and_is_disclosed`: the old
  test pinned the fail-open behavior this PR closes.
- `test_latency_uses_first_answer_not_later_one`: no longer treats expired as an answer.
- `test_hit_rate_math_with_direct_outcomes`: `n_unfilled` split from `unmeasurable`.

## Open question (not changed)
Two placements sharing one `ref_id`/order id would both claim the same fills. That only
happens on a duplicate placement, which the `duplicate_placement` invariant already fails.
