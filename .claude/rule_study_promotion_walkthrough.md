# Rule-study auto-adoption: walkthrough (Stage 3)

## What it does
Once a day, after the rule-study report, `scripts/rule_study_promotion.py` checks each active study.
When its single frozen read recommends an arm with verdict ADOPT, it changes that arm's one paper
setting in the runtime-flags store. The daemon picks it up on its next wake.

- **Which change:** derived from the registry, the arm's one difference from the control. S2: the
  ATR multiple. S3: B sector cap 0, C run-up 0.10, D/E the paper regime floor 0.50/1.00, F
  the paper regime veto on, G daily cap 3.
- **Only six keys** can ever be written, all paper-only. Never real money, Robinhood, queue mode or
  credentials.
- **Waits or refuses** when the S3 sleeve read is not frozen (waits), the sleeve contradicts the
  shadow (refused), the live value is no longer the control's (refused), it would pause another
  study still collecting (deferred; S2 waits for S3), or the key is pinned by a shell export.
- **Audit and rollback:** one row per study in `rule_study_promotions`, a push alert, and
  `--rollback <id>`. `RULE_STUDY_AUTO_ADOPT_ENABLED=false` makes it report only.

## The paper-only regime floor
`PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER` (None = unchanged) re-sizes only main_pipeline's paper
BUY rows with the same rescale the S3 arms used, so adopting D or E never changes the advisory path
or the Robinhood queue, which keep `HMM_BEAR_MIN_SIZE_MULTIPLIER`.

## Defaults changed
`RULE_STUDY_AUTO_ADOPT_ENABLED`=True: a frozen ADOPT read changes a paper setting automatically.
Neither study is near its read point (S3: 60 sessions from 2026-11-25; S2: 100 entries).
`PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`=None and `PAPER_PIPELINE_REGIME_VETO_ENABLED`=False: no behavior
change.

## Review wave 1 changes
- Arm F gets its own paper-only veto switch, because the skip flag restores only the macro veto in
  size_down mode. The paper floor covers macro-held BUYs and respects the gross cap.
- Writes claim a slot first, re-read the store, undo on an audit failure, and recover after a crash.
- S2 defers whenever its key is a control setting of an unsettled S3, paused or not; S3 also checks
  the rest of arm A's baseline. Alerts name unmeasured combinations.
