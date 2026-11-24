# Rule-arm paper sleeves: walkthrough (Stage 2)

## What it does
Each S3 arm A–G trades as a real paper sleeve in the FMP paper account: `strategy_id`
`rulearm/s3_entry_rules/<arm>`, every order tagged `experiment_arm` `s3_entry_rules:<arm>`.
`RuleArmSleeveStep` runs right after `RuleShadowStep`, and `execution/rule_arm_sleeves.py` does the
work:
- **Exits first, every cycle** (also while the study is paused): a live exit signal sells the whole
  position (`signal_<signal>`); otherwise the ATR stop at the arm's multiple, anchored on the
  sleeve's own entry price and entry-snapshot ATR, sells it (`stop_atr`). With no dashboard row the
  sleeve holds and counts the miss; it never sells on a missing row.
- **Entries** come from the cycle's main_pipeline BUY candidates, only while the study is unpaused
  and the candidates are from this ET session. Each arm's state (open names, today's fills, sector
  counts, its own stop cooldown) is read from its real sleeve, and the S3 planner decides with an
  empty pre-study set.
- **Sizing:** weight × sleeve equity / quote. Sleeve equity is `RULE_ARM_SLEEVE_CASH` plus the
  sleeve's own P&L. A buy never exceeds the sleeve's cash or the account cash beyond the short
  reserve, and all rule-arm sleeves together stay within `RULE_ARM_MAX_ACCOUNT_FRACTION` of account
  equity (entries admitted round-robin so arm A never starves arm G).
- **Gates** as the other sleeves: enabled flag, `ADVISORY_ONLY`, going live, regular US hours, kill
  switch and risk gate through `OrderManager`, stale quotes, `may_persist` before every order, and a
  deadline at 0.8 of the step timeout.
- **Isolation:** sleeve trades never count toward the freeze, never reach `transactions_store` or
  Kelly, and never enter main_pipeline's risk context.
- **Universe:** symbols a sleeve holds keep a dashboard row through the rule-study observe-only
  source (same per-study cap, newest first).

Arm A is a sleeve too: main_pipeline sizes off the whole account, so only an A sleeve on the same
$5,000 base gives a like-for-like `return(X) − return(A)`.

## Report
The S3 report gets an exploratory `sleeves` block per arm: return, `sleeve_d`, `shadow_sign`,
`sleeve_agrees`. It never changes a verdict. Stage 3 will read `sleeve_agrees` as a veto.

## Disclosed differences from the shadow
- No `row_lost` state: a sleeve holds on a missing row (counted).
- Empty pre-study set: each sleeve is its own portfolio.
- The stop cooldown comes from the sleeve's own closes.
- An estimated position mark blocks that sleeve's entries.

## Defaults changed
`RULE_ARM_SLEEVES_ENABLED`=True, `RULE_ARM_SLEEVE_CASH`=5000.0, `RULE_ARM_MAX_ACCOUNT_FRACTION`=0.25.
Real PAPER orders from the first regular session after deploy; no real money, no Robinhood path.

## Verification
To be filled in before the PR: targeted tests, `make local-ci` table, and the live check after
deploy (`paper_orders` / `paper_positions` by `rulearm/s3_entry_rules/%`, gross under the ceiling,
freeze count unchanged).
