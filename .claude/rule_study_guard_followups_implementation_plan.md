# Rule-study guard follow-ups (after #1439): implementation plan

Follow-up requested by the coordinating session (operator: "make them do all their follow-ups").
#1439 disclosed two open items: the Rule Tests UI did not show `guard_blocked_per_arm`, and
`validation/paper_rules_replay.py` applied the same 50% stop guard without recording which blocks mattered.

- **Rule Tests UI:** already shipped by #1452 (another session). Nothing to do here.
- **Replay (this PR):** `simulate_paper_rules` already counts every guard skip in
  `stop_skipped_price_ratio` (position-days, both bands, whether or not the stop would have fired).
  Add the S2-consistent subset, as a disclosure only:
  - `counters["stop_guard_blocked_days"]`: position-days where the low side of the guard blocked an
    ATR stop that the variant's multiple would otherwise have fired (same ATR choice as the replay's
    stop: entry ATR, else the day's ATR). A missing ATR is not counted (it could not fire anyway).
  - `counters["stop_guard_blocked_positions"]`: distinct positions with at least one such day.
  - Per trade and per open-at-end row: `guard_blocked_days` (0 = never) and `guard_min_price_ratio`
    (None = never blocked).
  - The simulation is unchanged: the position is still held, exactly as before. A test pins that
    returns, trades' P&L and every pre-existing counter are identical.
  - `validation/paper_rules_tail_attribution.py` rule-sensitivity rows gain
    `stop_guard_blocked_positions` next to `stop_skipped_price_ratio_days` (dict only; the markdown
    table is unchanged).

## Docs
`docs/known_issues/s2_stop_guard_unrecorded_2026_11.md` ("Not changed" → done), the README row,
`docs/architecture/validation-and-signals.md` if it lists the replay counters.

## Verification
`tests/test_paper_rules_replay.py`, `tests/test_paper_rules_tail_attribution.py`, then
`make local-ci ARGS="--profile quick"`. No webapp change, so no browser check.
