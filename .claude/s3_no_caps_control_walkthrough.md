# S3 amendment 8: the no-caps control (walkthrough)

Branch `s3-no-caps-control`, 2026-11-25. Operator decision: "No caps on anything for these things.
The caps are stupid. It's giving us less information and data. No caps." Follow-ups the same day:
no cap may stop a buy unless it is the rule an arm tests; start today, not Friday; size the
rule-arm sleeves for the paper account's top-up to about $1M.

## What changed

**Arms** (`execution/rule_studies.py`, doc table in `docs/experiments/s3_entry_rules.md`):

| Arm | Daily | Sector | Run-up | Floor | Veto | difference |
|-----|-------|--------|--------|-------|------|------------|
| A | off | off | off | 0.25 | no | control: live rules, no caps |
| B | off | 2 | off | 0.25 | no | sector cap 2 back on |
| C | off | off | 0.10 | 0.25 | no | run-up cap 0.10 back on |
| D | off | off | off | 0.50 | no | regime floor 0.50 |
| E | off | off | off | 1.00 | no | no regime sizing |
| F | off | off | off | 0.25 | yes | block-mode regime vetoes |
| G | 3 | off | off | 0.25 | no | daily cap 3 back on |

Each treatment arm differs from A in exactly one rule (asserted in
`tests/test_rule_studies.py::test_s3_registered_values`), so no arm needed splitting; the 7 arms
stay. Sleeves still run A, B, C, F, G (D and E are sizing-only).

**Start.** `start_date = 2026-11-25` and `RuleStudy.rebased_at = S3_REBASE_CUTOFF_UTC`
(`execution/rule_arm_voids.py`). **The constant is 2026-11-25 20:20 UTC (15:20 ET)** (moved forward from 20:45 UTC before either was reached), set at deploy:
inside the regular session and before after-hours, with the daemon restarted on the new code before
it (it must stay inside ET session 2026-11-25 and timezone-aware, or `validate_registry` raises at
import). `rule_studies.study_starts_at(study)` is
that instant (midnight ET of `start_date` for a study without one, or when a fixture moves
`start_date` off the cutoff's session).

**Read point and hard stop.** 60 observed sessions from the re-base; a session counts only through a
`rule_study_runs` row with `ran_at` at or after the instant (`observed_sessions(since=)`). Hard stop
26 weeks after 2026-11-25 = 2027-05-26.

## How the old arms' data is handled

Everything from 2026-11-24 up to the instant was made under the old arms (A had sector cap 2):

- **Sleeve positions/entries:** outcome-blind void rule `is_rebase_voided(rebased_at, session,
  entry_ts)`: any S3 sleeve entry, any arm, entered before the instant. The runner sells a still-open
  one in full at its next cycle (exits run even while paused or disabled), close reason
  `voided_rebase` (13 chars, fits `paper_closed_trades.close_reason`), payload registry
  `execution.rule_studies.RuleStudy.rebased_at`. The amendment-6 listed voids keep
  `voided_pre_fix_seed` and take precedence. The sleeve read leaves both kinds out (`legs_voided`).
  Live state read on 2026-11-25 (read-only): only old sleeve B holds positions, 8 names worth $35
  at cost (CBOE, RNR, MA, CVX, CRAC on 11-24; SYF, KNSL, PSX on 11-25); A, C, F, G hold nothing.
  All 8 are sold at the first cycle after deploy.
- **Pre-start sleeve positions in the runner (fixer 1).** A position entered before the instant is
  `pre_start` in the runner's sleeve state: it is never mirrored as the control's holding, its gross
  does not count against the new study's budget (budget = equity - study gross), and its sell
  proceeds are not credited to the new arms. A new-arm buy of a symbol the sleeve still holds from
  before the instant (its void sell not filled yet) is dropped with `pre_start_position_held`, since
  buying would average into that position and be voided with it. Realized P&L and fees count only
  for trades entered at or after the instant (`_realized_since`).
- **Shadow legs:** kept in `rule_shadow_legs` and still run to exit, but `legs_from_start` drops them
  from the shadow read and progress counts, `arm_states_from_legs` ignores them (holdings, daily
  count, stop cooldown), and `_control_open_symbols` / `_shadow_control_open_at` ignore old arm-A
  legs (they represent nothing in the new study).
- **Candidates before the instant** open nothing (`before_study_start`, shadow and sleeves).
- **main_pipeline holdings** entered before the instant are pre-study holdings (seed B's sector
  counts); after it, a holding with no new arm-A leg is exogenous post-start as before.
- **Agreement** drops live decisions with `decided_at` before the instant; **capacity log** rows on
  the start session written before it (or with no `recorded_at`) are not the study's.

## With extended-hours paper trading (PR-2)

Rebased onto `paper-extended-hours-pr2`. The re-base instant is an instant, not a session boundary,
so it splits whichever paper session it lands in. Voided sells go into the same exit list as
signal and stop exits. In pre/post they go out as a LIMIT a buffer under a fresh bid, tagged with
the session; with no usable bid they are held and retried, never sold at the close
(`tests/test_s3_no_caps_rebase.py::test_old_arm_positions_are_sold_in_post_as_limits_at_a_fresh_bid`).
Observed sessions are ET dates, so a pre-, regular- or post-session run after the instant counts
11-25. The S3 doc's extended-hours amendment and amendment 8 cross-reference each other. "The rule"
also names a buy that cannot be priced (stale quote, `ext_*` quote reasons, the vendor-outage
block) as a shared stop. The runner tests use a fixed instant (13:00 ET) so they do not depend on
the placeholder.

## Planner fix found on the way

With live uncapped, the decision log records candidates in dashboard order (live Kelly-orders only
while a cap is on) and records a sector only while some entry rule is on. A capped arm (B, G) now
walks the candidates in live's capped order (`entry_rule_arms._cap_order`: Kelly Target desc, the
neutral daily hash, the symbol) and takes a missing sector from the dashboard row. Before the fix
the golden test showed B capping every name after two as UNKNOWN when no rule recorded sectors.
With the ATR stop on (as deployed) live does record sectors, so in production the order fix is the
one that matters.

## Defaults changed (a `git pull` changes these)

| Setting | was | now |
|---|---|---|
| `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY` | 3 | 0 (off) |
| `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR` | 2 | 0 (off) |
| `PAPER_PIPELINE_MAX_RUNUP_20D` | 0.10 | 0 (off) |
| `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` | 5 | 0 (off) |
| `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS` | 5 | 0 (off) |
| `FMP_PAPER_STARTING_CASH` | 100,000 | 1,000,000 |
| `FORWARD_TEST_SLEEVE_CASH` | 2,000 | 20,000 |
| `MODULE_SLEEVE_CASH` | 1,500 | 15,000 |
| `RULE_ARM_SLEEVE_CASH` | 5,000 | 45,000 (first 50,000; lowered with arm H, see Sleeve and capital) |
| `RULE_ARM_MAX_ACCOUNT_FRACTION` | 0.30 | 0.30 (unchanged) |

0 means off for all three caps (`paper_entry_rules`: `max_new_entries_per_day > 0`,
`max_per_sector > 0`, `max_runup > 0`). Live still needs `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=0`
in the runtime-flags store (the local `.env` says 2) or the study pauses. Stage 3 keys are unchanged:
B writes sector cap 2, C run-up 0.10, G daily cap 3, D/E the paper floor, F the paper veto.

## Read-side changes (fixer 2)

- **Frozen shadow read** now carries `rebased_at` (ISO-8601 UTC string or null) and `entry_profiles`
  (`{arm_id: EntryArmProfile as a dict}`). `freeze_or_load_read` treats a stored file whose
  `start_date`, `arms`, `rebased_at` or `entry_profiles` differ from the registry as stale: it moves
  it to `<study>_read.stale-<UTC stamp>.json` and rebuilds. A legacy file without `rebased_at` is
  stale only when the registry study has one; one without `entry_profiles` is not judged on them.
- `legs_from_start` is applied to the shadow legs that feed the sleeve read's Vasicek beta prior.
- `RuleShadowStore.read_frame(..., since=, study_ids=)` pushes the filters into SQL; the report CLI
  reads each entry study's legs from its start instant only.
- **Sleeve cash in the weight.** A sleeve leg's weight is `notional / sleeve_cash` from the cash
  recorded in the entry snapshot (`key_indicators_json["sleeve_cash"]`), falling back to the current
  `RULE_ARM_SLEEVE_CASH` for a leg without one. Changing the sleeve cash mid-study therefore no
  longer rescales past legs; only legs entered before the runner recorded it use the current value.
- `study_starts_at` / `study_rebased_at` are memoised on `(study_id, rebased_at, start_date)`.
- **Frozen sleeve read** (integrator) now also carries `start_date`, `rebased_at` and
  `entry_profiles`. `freeze_or_load_sleeve_read` retires a stored sleeve read whose identity differs
  (`_sleeve_frozen_is_stale`), the same way as the shadow read. Stage 3 promotion
  (`_frozen_shadow_read`, `_sleeve_state`) refuses a stale frozen shadow or sleeve read
  (`read_stale (...)` / waiting), so a read frozen before a re-base can never drive an adoption,
  even when promotion runs before the report has retired it.
- `_START_CACHE` is classified in `tests/_process_global_caches.py` as a pure memo (its key holds every input).

## Arm H: the earnings blackout (separate commit)

Operator request ("we need to do a study for that and see if it does anything"), pre-registered
with amendment 8, before the re-base instant.

- **Registry.** `EntryArmProfile.earnings_blackout_days: Optional[int] = None` (last field, so every
  positional construction is unchanged). H = A plus `earnings_blackout_days=5`, the only field that
  differs (`tests/test_rule_studies.py::test_s3_registered_values` now compares every profile field).
  `validate_registry` accepts None or an int > 0 and at most one window per study (live logs one
  verdict per candidate). `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` joined `ENTRY_CONTROL_SETTINGS`, so
  live turning its blackout on pauses S3, and S3's `control_keys` now include it.
- **Pricing it like live (step 2).** With the blackout off, `rule_earnings` was logged "off" for every
  candidate, so H could not read a verdict. Now, while live's own blackout is off and the decision
  log is on, `_execute_broker_orders` reads the earnings table once for the BUY candidates and logs
  each candidate's verdict at `earnings_observation_days()` (5) with `paper_entry_rules`'s own check,
  without acting on it. A failed read leaves `earnings_info` empty, so every verdict is
  `earnings_date_unavailable` (fail closed for H), logged at INFO and never a cycle block. H reads the
  logged verdict in the shared planner (`entry_rule_arms._decide_one`, after the cooldown, before the
  run-up cap), so shadow and sleeve are the same code; an unusable verdict is H's own
  `earnings_verdict_unavailable`. Live orders are unchanged (tested).
- **Sleeve and capital (step 3).** H gets a sleeve (`sizing_only_arms` excludes only floor-only arms):
  six sleeves × $50,000 = $300,000 would equal `RULE_ARM_MAX_ACCOUNT_FRACTION` 0.30 × $1,000,000 with
  no headroom, and the 2026-11-25 book read above (cash $968,710 + about $25.9k of positions at cost)
  is about $994.6k, so the cap is about $298.4k: six fully deployed sleeves would hit `gross_cap`
  skips unevenly. **Default change: `RULE_ARM_SLEEVE_CASH` 50,000 → 45,000** so six sleeves fit
  under the 0.30 cap with headroom (6 × $45k = $270k, ~10% under). Mid-study safe: each sleeve buy
  records `key_indicators_json["sleeve_cash"]` and `execution/rule_study_read.py` weights each leg
  by its own recorded base (the current setting only for a leg without one), so already-entered
  $50k-based legs are not rescaled. The fraction was not raised.
  Account-wide worst case by sleeve cash:
  forward $300k + module $285k + rule-arm $270k = $855k, leaving about $145k (14.5%) against the 10%
  main_pipeline cash reserve (was $165k with five rule-arm sleeves).
- **Adoption (step 4).** `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` is not one of the six auto-adoption
  keys and was not added. `derive_change(S3, "H")` returns `manual_adoption_only: ...`; the decision
  is a `skip` with status `manual_adoption` (`S_MANUAL`): no row, no alert, no write, every run says
  so. A read recommending H therefore adopts nothing automatically (no fallback arm).
- **Power.** Holm over 7 treatment arms: first step 0.05/7 = 0.0071, which needs 8 all-positive
  non-zero weeks (was 7 at 0.0083). The read point and hard stop are unchanged.
- **Touched outside S3's own files.** `pilots/rule_study_lab.py`: two additive lines, the
  `earnings_blackout_days` key in each arm's `entry_rules` dict and its "earnings blackout days"
  label in `differs_by` (nothing else). `webapp/` untouched (an extra JSON key; `mock.ts` not
  changed). `tests/_s3_pre_rebase_fixture.py` keeps the pre-re-base study at arms A-G.

## Capacity (measured, read-only)

`~/.stockpy_local/output/rule_arm_sleeves/capacity_skips.jsonl`, 2026-11-24/25: 40 rows, all
`cycle_ran`; **zero capacity skips** of any kind. Attempted entries: old B 5 (11-24) + 3 (11-25),
C/F/G 3 each (11-24), A 0. Sleeve sizes are tiny at current weights (B's 8 positions = $35 of a
$5,000 sleeve, 0.7%). A sleeve's own gross cap scales with `RULE_ARM_SLEEVE_CASH` like its entries,
so raising the cash keeps that ratio; there is no per-sleeve position-count limit.

Headroom for main_pipeline in a $1M account:

- By the fraction caps, worst case: forward 0.30 + module 0.40 + rule-arm 0.30 = 1.00 of equity.
  Only the rule-arm buys keep a cash reserve for main_pipeline (10% of equity, $100k); forward and
  module rely on trading after main_pipeline each cycle.
- By sleeve cash (what they can actually deploy before P&L): forward 16 x $20k = $320k (capped at
  $300k), module 19 x $15k = $285k, rule-arm 5 x $50k = $250k: $835k, leaving about $165k
  (16.5%) for main_pipeline plus the rule-arm reserve. That is the same proportion as before the
  top-up ($32k + $28.5k + $25k = 85.5% of $100k): the 10x scaling did not change it.
- Today (live, at cost): cash $968,710; module $11.7k, forward about $3k, rule-arm $35,
  main_pipeline $3.3k, manual $7.8k.
- main_pipeline's historical entry days put 70-82% of equity to work, so if every sleeve filled to
  its cash, main_pipeline could be short of cash on such a day. That pre-dates this change; it is a
  decision for the operator (lower the sleeve cash or the fractions), not something set here.

## Not done / open

- **The no-caps live config has no replay variant yet.** `execution/validation_owner.py` maps the
  shipped defaults (calibrated, ATR stop 2.5, no caps, cooldown 0, blackout 0) to no `VARIANTS`
  entry, so `resolve_validation("main_pipeline")` is `deployable=False` with "matches no
  pre-registered variant (unvalidated)" and the go-live preflight shows main_pipeline as
  unvalidated. That is fail-closed and intended (`validation_owner.py`'s logic is unchanged;
  `tests/test_validation_owner.py::TestShippedNoCapsDefaultsAreUnvalidated`; the V3X tests now set
  V3X's settings explicitly through `_v3x_live`). `RISK_GATE_VALIDATION_OWNER_ENABLED` defaults to
  False and is not set live, so no paper order is blocked by it. Follow-up: define a no-caps replay
  variant and re-run the paper-rules family validation.
- `webapp/src/api/mock.ts` still has the old S3 arms in its fixture (mock data only; the live
  payload comes from the registry). Not changed, to avoid a UI change without a browser check.
- `TradeQualityControlsPanel.tsx`'s "Turn on" values (3, 2, 0.10) are now the S3 arms' cap values,
  not the shipped defaults; its comment still says "the shipped default". The test now pins them to
  the arms.
- The order-rate limit (`MAX_ORDER_RATE_PER_MIN`) can defer sleeve orders on a busy cycle; that is
  a deferral, not a capacity skip, and was not observed.

## Verification

Targeted pytest only (another suite was running): the S3 group (19 files) and the files touched by
the default changes, all green; see the commit message.
