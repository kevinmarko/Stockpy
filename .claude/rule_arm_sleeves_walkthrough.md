# Rule-arm paper sleeves: walkthrough (Stage 2)

## What it does
The S3 arms that change an entry rule (A, B, C, F, G) trade as real paper sleeves in the FMP paper
account: `strategy_id` `rulearm/s3_entry_rules/<arm>`, every order tagged `experiment_arm`
`s3_entry_rules:<arm>`. D and E (sizing-only) get no sleeve. `RuleArmSleeveStep` runs after
`ModuleSleeveStep`, last before the snapshot, and `execution/rule_arm_sleeves.py` does the work:
- **Exits first, every cycle** (also while the study is paused or the sleeves are turned off): a
  live exit signal sells the whole position (`signal_<signal>`); otherwise the ATR stop at the arm's
  multiple, anchored on the sleeve's own entry price and entry-snapshot ATR, sells it (`stop_atr`).
  With no dashboard row the sleeve holds and counts the miss (`row_lost` after 3 sessions); it never
  sells on a missing row.
- **Entries** come from the cycle's main_pipeline BUY candidates, only while the study is unpaused
  and the candidates are from this ET session. Each arm's state is read from its real sleeve; only
  arm A also counts main_pipeline's book, so it mirrors live.
- **Sizing:** 0.25 × weight × the fixed $5,000 base / live quote. The sleeve's equity caps its
  gross; buys keep 10% of account cash for main_pipeline; all sleeves stay within 30% of equity.
- **Gates** as the other sleeves: `ADVISORY_ONLY`, going live, regular US hours on the real clock,
  kill switch and risk gate through `OrderManager`, stale quotes, `may_persist` before every order,
  and a deadline at 0.8 of the step timeout.
- **Isolation:** sleeve trades never count toward the freeze, never reach `transactions_store` or
  Kelly, and never enter main_pipeline's risk context.
- **Universe:** every name a sleeve holds keeps a dashboard row (uncapped).

## Report
A separately frozen sleeve read on the shadow's beta-adjusted book: `sleeve_d`, its SE and
`sleeve_contradicts` (True only beyond 1 SE on the other side of the shadow). Stage 3 vetoes an
adoption only on True. Detail: `docs/experiments/s3_entry_rules.md`.

## Defaults changed
`RULE_ARM_SLEEVES_ENABLED`=True, `RULE_ARM_SLEEVE_CASH`=5000.0, `RULE_ARM_SLEEVE_WEIGHT_SCALE`=0.25,
`RULE_ARM_MAX_ACCOUNT_FRACTION`=0.30. Real PAPER orders from the first regular session after
deploy; no real money, no Robinhood path.

## Review wave 1 changes (2026-11-24)

- **Sleeve read rebuilt.** The first sleeve block compared raw P&L signs, which a ±5% market move
  flipped about 40–50% of the time at zero edge. It now uses the shadow's calendar-time,
  beta-adjusted book on the same read sessions, with a week-cluster SE. `sleeve_contradicts` is True
  only beyond 1 SE, and the read freezes in its own file. Zero-edge false-veto rate: 0–3.1% at
  realistic divergence, 9.2% at the extreme setting (kept: a false veto only keeps the control).
- **Capacity.** At $5,000 per sleeve and weights up to ~0.2, capacity bound on day one. Sizing is
  now a scale × weight × the fixed $5,000 base (0.5, then 0.25 in wave 2); capacity skips are logged and make an arm's sleeve read
  unable to veto.
- **D and E dropped as sleeves** (sizing-only: same names as A at other sizes).
- **Arm A mirrors live**: main_pipeline's book counts toward its caps.
- **Correctness:** real wall clock for market hours (a stale broker clock could trade after the
  close), cap slots spent only on accepted orders, the paper regime-skip switch, live quotes,
  fees in equity, only filled sells free cash, a 10% cash reserve for main_pipeline, and a rotated
  arm order.
- **Wiring:** the step moved after `ModuleSleeveStep`; the universe source for sleeve-held names has
  its own gate, cap and failure handling.

## Review wave 2 changes (2026-11-24)

- **The sleeve read could never freeze** in a healthy run: the capacity log was only created by a
  capacity skip. Every evaluated cycle now writes a `cycle_ran` row with the attempted entries;
  writes are atomic and flushed in a `finally`.
- **Every sleeve was seeded with main_pipeline's book**, so C, F and G tracked A's caps. Only A is
  seeded now.
- **The capacity veto almost never existed:** any skip by A disabled every arm. Now an arm is
  capacity-bound only above 10% of attempted entries, and the scale is 0.25.
- **The sleeve read now:** is pinned to the shadow freeze; needs 4 divergent weeks and a
  non-degenerate SE; uses the entry's market cap and the shadow's beta prior; and freezes
  write-once (both reads).
- **Exits never stop:** with the flag off (exits only), with an unreadable account (entries
  blocked), and sleeve-held names keep uncapped universe rows. The no-row state is written before
  orders; the pacer wait respects the deadline; a timeout leaves a summary.
- **Measured:** zero-edge contradictions 0% (clean) / 4.8% (20% missed, 0.5% fills); true-edge false
  vetoes ≤ 2.4%; power 13–24%, so the veto is a backstop.
