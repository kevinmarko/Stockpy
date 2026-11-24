# Stage 3: auto-adoption of rule-study winners (paper only)

Parent plan: `.claude/s3_entry_rule_arms_implementation_plan.md` ("Stage 3: auto-adoption (paper
only)", approved 2026-11-24 as written). Stage 1 merged as #1346; Stage 2 (paper sleeves) is the
`rule-arm-sleeves` PR. The operator said 2026-11-24: "once it merges, start building Stage 3".
Paper only: it never touches real money, Robinhood, queue mode or credentials.

## Goal
When a pre-registered rule study's single frozen read says ADOPT, apply the winning arm's one rule
to the paper pipeline automatically, with an audit row, a push alert and a one-step rollback.

## What the code already gives us (checked 2026-11-24)
- Frozen shadow read: `OUTPUT_DIR/rule_studies/<study>_read.json`
  (`execution/rule_study_read.py::frozen_read_path`), written once by the daily
  `com.investyo.daily-rule-evidence` timer (`scripts/rule_study_report.py`, weekdays 18:15). It
  carries per-arm `verdict` (`ADOPT` needs Holm, the drawdown rule, the lost-evidence guard and the
  shadow validity) and a pre-registered `recommended_arm` with its tie-break.
- Frozen sleeve read (entry studies): `OUTPUT_DIR/rule_studies/<study>_sleeve_read.json`
  (`sleeve_read_path`), with per-arm `sleeve_contradicts` (True / False / None).
- Arm definitions: `execution/rule_studies.py` (`RuleStudy.arms` for exit studies,
  `entry_profiles` for entry studies) and `pause_reason(study, settings)`, which says whether the live
  settings equal the control arm.
- Writer: `runtime_flags_writer.write_override(key, value, actor=...)` validates through the field's
  own validator, writes atomically, appends an audit line without the value, never raises and
  returns a `WriteResult` (`applies`, `persisted`, `reason`); `delete_override` reverts to
  `.env`/default; `_is_env_pinned` detects a shell export that would win. The daemon re-reads the
  store each wake (`RUNTIME_FLAGS_REFRESH_ENABLED`, default True).
- Alerts: `alerting.notify(title, message, priority)` (ntfy; no-op when unconfigured).
- The S3 cap/stop keys are `DANGEROUS_KEYS` (typed confirmation in editors). Auto-adoption writes
  them without that prompt, by the parent plan's design; the safeguards are below.

## Design

### Which arm, which key, which value
- Read only a **frozen** shadow read (never pending, never a progress report). Act on its
  `recommended_arm` only; if it is None, do nothing. No fallback to another ADOPT arm: one change
  per study read.
- The arm's change is **derived, not hard-coded**: diff its profile against the control arm.
  - Exit studies: `study.control_setting` ← `study.arms[arm]` (S2: `PAPER_PIPELINE_ATR_STOP_MULTIPLE`
    2.0 or 3.5).
  - Entry studies, per `ENTRY_CONTROL_SETTINGS` field that differs: the cap keys
    (`PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`, `..._MAX_POSITIONS_PER_SECTOR`, `..._MAX_RUNUP_20D`),
    where `None` in the profile writes 0 (off); `regime_size_floor` writes the new paper-only
    `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`; `regime_veto=True` writes the new paper-only
    `PAPER_PIPELINE_REGIME_VETO_ENABLED=True` (review wave 1: `PAPER_PIPELINE_SKIP_REGIME_GATES=False`
    restores only the macro veto in size_down mode, not the HMM veto F measures).
  - Exactly one key must differ, or the promotion is refused (`registry_arm_not_single_change`).
- **Allowlist** (a frozenset in the module, the only keys it can ever write):
  `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`, `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR`,
  `PAPER_PIPELINE_MAX_RUNUP_20D`, `PAPER_PIPELINE_ATR_STOP_MULTIPLE`,
  `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`, `PAPER_PIPELINE_REGIME_VETO_ENABLED`. A test pins that
  none is a real-money, Robinhood, queue-mode, notional-cap, secret or bootstrap key, and that each
  is read only by the paper pipeline.

### When it acts (all must hold, else it records why and does nothing)
1. `RULE_STUDY_AUTO_ADOPT_ENABLED` (new, ships True per the default-value policy: paper behavior).
2. The frozen read parses, its `study_id` matches, and the recommended arm's `verdict == "ADOPT"`
   (that verdict already contains Holm, the drawdown rule, the lost-evidence guard and validity;
   S2 also requires its `SHADOW_INVALID` check passed).
3. Entry studies: the frozen sleeve read exists and the arm's `sleeve_contradicts` is not True.
   None (not run, capacity-bound, unmeasured) is not a veto. A sleeve read that is not frozen yet
   means **wait** (`waiting_sleeve_read`, retried each run, an alert at the 5th run and then every 5 runs or 7 days). Fail closed.
4. The live value of the key still equals the control arm's value (the study was measured against
   it). Otherwise `refused: live_changed` with an alert.
5. **Cross-study guard:** applying the value must not pause another active study that has not
   frozen its read (simulate `pause_reason` on a settings copy with the new value). If it would,
   `deferred: would_pause:<study>` and retry each run until that study freezes. Example: S2 adopting
   ATR 3.5 while S3 (whose arms share the 2.5 stop) is still collecting.
6. Not already promoted for this study (one row per study read; a re-run is a no-op).
7. The key is not pinned by a real shell export (`_is_env_pinned`): else `refused: env_pinned`.

### What it writes
- `write_override(key, value, actor="rule_study_promotion:<study>:<arm>")`; then checks the
  `WriteResult` (`persisted` and applied). A failed write records `failed` and alerts.
- **Audit table** `rule_study_promotions` (`data/rule_study_promotion_store.py`, DB via
  `db_config`; conftest isolation fixture `_isolate_rule_study_promotion_db_in_tests`): id,
  study_id, arm, key, value_before (effective), override_before (the store's previous override or
  NULL), value_after, read_path, read_sha256, sleeve_read_sha256, status (`applied`, `rolled_back`,
  `deferred`, `waiting_sleeve_read`, `refused`, `failed`), reason, actor, created_at, updated_at.
  Unique on (study_id) for status `applied`/`rolled_back`.
- **Push alert** on applied, refused, failed and rollback (title, study, arm, key, before → after,
  how to roll back). These are paper settings, not secrets, so values may appear in the alert and
  the table (the flags writer's own audit still never logs values).

### Rollback and status
- `scripts/rule_study_promotion.py` (bootstrapped CLI): default run, `--dry-run` (decide and print,
  write nothing), `--status` (the table), `--rollback <id>`.
- Rollback refuses unless the live value still equals `value_after` (someone else changed it),
  then restores `override_before` with `write_override`, or `delete_override` when there was none;
  marks the row `rolled_back`, alerts. Rolling back does not re-arm the study.

### The paper-only regime floor (needed for arms D/E)
- `HMM_BEAR_MIN_SIZE_MULTIPLIER` also feeds `signals/regime_multiplier.py` for the advisory path and
  the Robinhood queue, so adoption must never write it.
- New `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER: Optional[float] = None` (0–1; None = use
  `HMM_BEAR_MIN_SIZE_MULTIPLIER`, i.e. today's behavior, so nothing changes until a promotion
  writes it). Applied only to main_pipeline's paper BUY weights in `_execute_broker_orders`, by the
  same rescale the S3 simulator already uses (`entry_rule_arms.arm_weight`: weight ×
  max(paper_floor, p) / the row's multiplier, clamped to `MAX_POSITION_WEIGHT`, NaN fails closed).
- The S3 control check (`ENTRY_CONTROL_SETTINGS`), the shadow's and the sleeves' `live_regime_floor`
  use the **effective paper floor** (`paper_regime_floor(settings)` helper), so S3 does not pause
  on deploy.

### Where it runs
- Appended to the `com.investyo.daily-rule-evidence` timer after the report
  (`scripts/rule_study_promotion.py --json`). The installed plist is reloaded after merge (the lead
  does it; same file the operator installed with #1339).

### After an adoption
The study is closed (`status` changed in the registry by a follow-up PR with the next study's
pre-registration, whose control arm is the adopted value). Stage 3 never registers studies itself.

## Team
- **B1 (Sonnet):** `execution/rule_study_promotion.py`, `data/rule_study_promotion_store.py`,
  `scripts/rule_study_promotion.py`, `tests/test_rule_study_promotion.py` (+ the conftest fixture).
  The lead reviews the allowlist, the derive-one-key logic and the rollback line by line.
- **Lead:** the paper regime floor (settings, `_execute_broker_orders`, `rule_studies`,
  `rule_shadow`, `rule_arm_sleeves` wiring, its tests), `RULE_STUDY_AUTO_ADOPT_ENABLED`, census,
  the plist, integration, `make local-ci`, the PR.
- **B3 (Sonnet):** docs.
- **Fable:** pre-PR review of the full diff.
- **Reviews:** two waves of 3 reviewers (data pipeline, bugs/wiring, maths/decision logic); fix
  the verified findings.

## Documentation step
- `docs/experiments/s3_entry_rules.md` and `s2_atr_stop.md`: an "Adoption (Stage 3)" section
  (recommended arm only, sleeve veto, cross-study deferral, rollback). It changes no verdict.
- `docs/architecture/execution.md` (promotion paragraph), `docs/architecture/testing.md`.
- `docs/RUNBOOK.md`: how to see and roll back a promotion, the kill flag.
- `CLAUDE.md`/`AGENTS.md`: one line in the runtime-flags rule that auto-adoption writes only the
  allowlisted paper keys.
- `docs/FEATURE_TIER_HISTORY.md`; task and walkthrough files.

## Verification
- Targeted tests: ADOPT applies exactly one allowlisted key with the arm's value; every non-ADOPT,
  pending, unparsable or mismatched read does nothing; sleeve veto True blocks, None does not,
  unfrozen sleeve read waits; live-changed refuses; cross-study deferral then apply after the other
  study freezes; idempotent re-run; env-pinned refuses; write failure recorded; rollback restores
  the previous override or deletes it, refuses after an outside change; the kill flag; the allowlist
  test; the paper floor (None = unchanged weights, bit-identical; D/E values rescale only paper
  BUYs; the advisory/Robinhood multiplier unchanged; S3 not paused on deploy).
- `make local-ci` green before the PR.
- Live check: `scripts/rule_study_promotion.py --dry-run` on the live DB prints "no frozen read"
  for S2/S3 (neither has reached its read point).

## Defaults changed (for the PR)
`RULE_STUDY_AUTO_ADOPT_ENABLED`=True: when S2 or S3 freezes an ADOPT read, the winning paper
setting changes automatically. Neither study is near its read point (S3 reads after 60 sessions,
S2 after 100 entries). `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`=None (no behavior change).
No real-money, Robinhood, queue-mode or credential key can be written.

## Amendments after review wave 1 (2026-11-24)
- Arm F writes `PAPER_PIPELINE_REGIME_VETO_ENABLED` (a paper-only full regime veto in
  `_execute_broker_orders`), not the skip flag.
- The paper floor rescale runs after macro-held BUYs are restored, tightens to `MAX_PORTFOLIO_GROSS`,
  and withholds on a non-finite position cap.
- Write protocol: claim an `applying` slot first, re-read the store and the fresh effective value,
  undo the write on an audit failure or env pin, recover interrupted runs after 10 minutes.
- Cross-study guard: defer while the key is a control setting of another study that is unsettled
  (read not frozen or its own adoption pending), paused or not; one alert.
- Entry studies also require the rest of arm A's baseline (`baseline_changed`).

## Amendment (review wave 2, 2026-11-24)

- A frozen ADOPT read older than 30 ET sessions is never applied: terminal `expired`, one alert;
  a read with no usable `today_et` is refused (`read_date_unavailable`).
- Recovery re-claims the `applying` row under a new token; an undo only touches the store while it
  still holds that run's own write; the post-claim checks use a fresh `Settings()` plus the store
  on disk. An unreadable audit table is `failed: audit_store_unreadable` (no row, no alert).
- Statuses: `expired` joins the terminal and slot statuses (index `uq_rule_study_promotion_slot_v2`);
  waiting/deferred alerts repeat every 5 runs or 7 days; alerts carry the timing and sleeve notes
  and an adoption-ledger reminder. `control_keys` include each study's `baseline_settings`.
