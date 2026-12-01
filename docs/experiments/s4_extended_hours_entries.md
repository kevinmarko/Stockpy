# S4: extended-hours entries

Status: **REGISTERED 2026-11-27 (operator sign-off; no data had been read).** Queued 1st behind S2 and S3.
**QUEUED, activatable** (queue position 1 of 3: S4, then S6, then S5; see "Queue" below). Its
collection, read and report-only adoption are built (2026-11-28, D2 PR 2): it activates by itself
when a slot frees.
Template and rules: [README.md](README.md).

## Question

Would main_pipeline's paper trades earn more per entry if every BUY decided in
the pre-market or after-hours session were deferred to the next regular-session
open, instead of being filled in the extended session at the ask?

Extended-session entries are a paper behavior turned on 2026-11-25. Their
value has not been measured. There is no setting that switches them off for
BUYs alone; they follow the paper session clock.

## Evidence source

The rule-study shadow ledger (`rule_shadow_legs`, `execution/rule_shadow.py`,
`RuleShadowStep`). No paper capital. This is an exit-style study on entries
that already happened: it pairs the real extended fill with a virtual
deferred fill for the same name.

**How an extended-session entry is identified.**

- The entry-decision log records the paper session of each decision:
  `entry_decisions.session` is `"regular"`, `"pre"` or `"post"`
  (`data/entry_decision_store.py::EntryDecision.session`, set from
  `shared/market_hours.py::paper_session` in `main_orchestrator.py`). In `pre`
  and `post` the `decision_price` is the extended-hours ask
  (`price_source = "ext_ask"`, from `execution/extended_quotes.py`'s one shared
  `ExtendedQuoteBook` per cycle).
- A study entry is a main_pipeline paper entry (taken) whose decision row has
  `session in ("pre", "post")`. Entries made in the regular session, and rows
  written before 2026-11-25 (`session` None), are never in this study.
- `paper_session` is the clock for sessions: pre is 04:00 to 09:30 ET; post is
  16:00 to 20:00 ET (13:00 to 17:00 on NYSE half days).

## Arms

| Arm | Entry | Role |
|-----|-------|------|
| A | The real fill, in the extended session | control: the live behavior |
| B | The first regular-session cycle's price after the decision | defer to the open |

The one thing that differs is when and at what price the position is entered.
Both legs use the same exit loop as S2 and S3: a signal exit first, then the
live ATR stop (`PAPER_PIPELINE_ATR_STOP_MULTIPLE`, entry-snapshot ATR), judged
on the same dashboard rows (`rule_shadow.evaluate_leg_exit`). Both pay the
paper cost model (`rule_shadow.leg_returns`).

- **Arm A leg:** opens at main_pipeline's real fill price, as in S2.
- **Arm B leg:** opens at the first regular-hours cycle's dashboard `Price` for
  the name, on the first regular session at or after the decision: the same
  ET date for a pre-market entry, the next NYSE session for an after-hours one.
  Its ATR stop uses arm A's entry-snapshot ATR, measured from B's own entry
  price.
- **Re-check at the open.** The pipeline re-decides every cycle. B opens only
  if the row's Action Signal at that first cycle is still BUY or STRONG BUY
  (the BUY still stands). If not, B opens nothing: its return for that entry
  is 0 (cash), the pair is kept, and the entry is counted as `deferred_cancelled`
  in the report. Avoiding a trade that turned bad is part of what deferral does,
  and the live system would not have had that choice. This is disclosed, not hidden.
- If A's leg exits (signal or stop) before B's leg would open, B opens
  nothing (return 0), the same way.

## Primary metric

Per entry i: d_i = net return of arm B's leg − net return of arm A's leg, in
percent. Positive means deferring to the open was better.

A leg still open at the read is marked to market at the stored close of the
last completed session before the read day (the S3 rule), and a leg that
cannot be measured (`row_lost`, no price) drops the pair, counted. Secondary,
exploratory only: the same difference split by pre versus post, by spread
width at entry, and the share `deferred_cancelled`.

## Unit of analysis and inference

- **Unit:** one extended-session main_pipeline entry, paired across arms.
- **Cohort:** the first 80 such entries after activation (fixed in advance so
  slow-closing legs are not dropped).
- **Zeros:** here most pairs are not zero (the two fill prices differ), but
  cancelled deferrals and pairs closed by the same signal in the same cycle
  can be. No normality assumption is made.
- **Clustering:** entries in the same ISO week share market moves.
- **Test:** the mean of d with a sign-flip (wild cluster) bootstrap over entry
  weeks, 10,000 draws, seeded. One-sided, one arm, so alpha = 0.05.
- **Tail check:** arm B's 5th-percentile trade against arm A's.

## Minimum n, with the power math

- The sd of d is not measured. Assume sigma_d about 3.0%: an overnight or
  pre-market gap in a single stock has an sd of about 2%, and about 10% of
  pairs are cancelled deferrals, which carry A's whole return (sd about 7.9%):
  0.9 × 2.0² + 0.1 × 7.9² = 9.8, so sigma_d is about 3.1, rounded to 3.0.
- One-sided alpha = 0.05 and 80% power: n = (1.645 + 0.84)² × (sigma_d / delta)²
  = 6.18 × (3.0 / delta)².
- For delta = 0.8 points per entry, n is about 87. For delta = 1.0, n is about 56.
- **Planned n: 80 extended-session entries.** The minimum detectable effect at
  80 is about 0.83 points.
- **Floor for a verdict:** 40 usable pairs (the hard stop below). Fewer is
  UNDERPOWERED.
- Pace is the unknown that matters. main_pipeline made about 4.4 entries a
  week in its first 8 weeks, and extended trading started on 2026-11-25. The
  share of entries made in pre or post is not measured. At a third of 4.4 a
  week, 80 entries is about 55 weeks, which is too slow, so the hard stop is
  set below it and the study may well end UNDERPOWERED. That is the honest
  result of a rare event. The first read of the sample-size table will show
  the real rate.
- **Queued study:** this calculation assumes collection starts when the study
  becomes active, not at registration.

## One fixed-horizon read

- **Read point:** the first cycle after the 80th extended-session entry's legs
  have opened and, for arm B, every opened leg has closed or has been marked.
- **Hard stop:** 40 weeks after activation. A cohort short of 40 usable pairs
  is UNDERPOWERED.
- **Before the read point,** `scripts/rule_study_report.py` prints progress only:
  extended entries counted, legs per arm, weeks elapsed. No d, no mean, no
  verdict.
- **The read is frozen** on first run at or after the read point, in
  `OUTPUT_DIR/rule_studies/s4_extended_hours_entries_read.json`, like S2.
- No safety stop is needed: nothing trades.

## Decision rule

Recommend deferring extended-session BUYs to the open if both hold:

1. D (mean of d) is at least +0.5 points and the one-sided p < 0.05.
2. Arm B's 5th-percentile trade is no worse than A's.

Otherwise keep the live behavior (extended entries as now). A result with
D <= -0.5 and p < 0.05 means extended entries are the better rule: keep them.

**Adoption is report-only until a switch exists.** No paper setting turns off
extended BUYs alone, and none is in `execution/rule_study_promotion.py::ALLOWED_KEYS`
(six keys). Adopting S4 automatically needs a code PR that adds one
paper-only `PAPER_PIPELINE_*` key for it, with the audit and rollback that the
other six have. Until then, an ADOPT read is a recommendation the operator
applies (the S3 arm H rule). It never touches real money, Robinhood, queue
mode or credentials.

*Note, 2026-11-29: `ALLOWED_KEYS` is now seven keys (S6 added `PAPER_PIPELINE_FLAT_PROBE_SIZING`, kevinmarko/Stockpy#1548). S4 still has no switch of its own; the registration above is left as written.*

## What counts as inconclusive

- KEEP: the rule above is not met.
- UNDERPOWERED: the hard stop came with under 40 usable pairs.
- SHADOW_INVALID: arm A's exits must match the real closes of the same entries
  with at least 90% agreement, as in S2. Below that, no verdict.

An inconclusive read can lead to a separate study (for example, deferring only
wide-spread entries). It is never a re-read of this one.

## Honest data gaps and threats to validity

- **No open print.** The system stores no opening-auction price. Arm B's entry
  is the first regular-hours cycle's row price, minutes after the open. B is
  priced at a last or mid price, while A was filled at the extended ask, so
  part of D is the spread A paid, which B does not. The paper cost model
  (`TieredCostModel`) is charged to both, but it does not model the extended
  spread. This can bias D toward B. The report shows D split by A's recorded
  spread to make that visible. It never changes the rule.
- **Cancel option.** B alone may cancel. See "Re-check at the open".
- **Capital and cooldown.** Capital and risk-gate effects of entering later
  are not modeled (shadow limits, as in S2).
- **Regime and news days.** Extended-session entries cluster on earnings and
  news days, so the sample is not a random draw of entries. That is what the
  live rule faces, so D is the right estimate for it. It does not generalize
  to quiet days.
- **Same-window overlap with S2/S3.** The cohort's exit rule is the live
  2.5×ATR stop. If S2 or S3 changes it before activation, a dated note
  re-registers the control multiple before any data.

## Queue

`execution/rule_studies.py::MAX_ACTIVE_STUDIES = 2`, and S2 and S3 are both
active, so S4 is **queued, in position 1**, and the cap is not raised. Queue
order is S4, then S6, then S5:

- S4 is first because it measures a paper behavior turned on 2026-11-25
  whose value is unmeasured.
- S6 is second because it depends on no other study.
- S5 is last because its control, the 2.5×ATR stop, is what S2 may change.

A queued study becomes active automatically when an active study's read
freezes (the code is a later PR). Its start date, planned n and clocks count
from activation, and this file's power math assumes that.

## Dated notes

- 2026-11-27: proposed and queued. No data read. Awaiting operator sign-off;
  on sign-off, add a dated note here.
- 2026-11-27: **signed off by the operator** ("Sign off all four"), before any S4 data was read. Registered as written above; nothing above is edited by this note. Collection starts when the study activates (a slot under `MAX_ACTIVE_STUDIES` frees); the activation code is a later PR.
- 2026-11-27, later: **queue mechanics** (study automation D1 PR 2,
  `.claude/study_automation_d1_implementation_plan.md`; no data read). The activation code exists:
  `execution/rule_study_queue.py`, run daily by `scripts/rule_study_queue.py` on the rule-evidence
  timer after the promotion. A slot frees when an active study's shadow read freezes. The queue goes in
  strict registered order (S4, S6, S5; operator answer 1): a head study that cannot activate holds the
  queue, and the slot stays empty. Activation writes a write-once record
  `OUTPUT_DIR/rule_studies/<study>_activation.json` with the time, the start date (the ET day after
  activation), the frozen reads in force and the control values in force; the planned n, read point and
  hard stop count from that start date. **This study stays queued until its collection code is built**
  (a later PR, D2): until then the queue reports `collection_not_built` and never activates it.
  **Operator answer 2:** this study will not pause on `PAPER_PIPELINE_ATR_STOP_MULTIPLE` and will not
  block S2's adoption of it (both arms share the live exit, so a change reaches both); D2's plan fixes
  that in a dated note here before activation, and each leg records the multiple it opened under.
- 2026-11-28: **D2 readings and operator answers, before activation** (study automation D2,
  `.claude/study_automation_d2_s4_implementation_plan.md`, approved by the operator 2026-11-28; no S4
  data read, and none exists: the study is still queued). This is an amendment note recording how the
  text above is implemented; the registered design is unchanged (80 entries, 40 weeks, the decision
  rule, alpha 0.05).
  - **D1 operator answer 2, as built:** S4 never pauses on `PAPER_PIPELINE_ATR_STOP_MULTIPLE` and never
    blocks another study's adoption of it (its promotion control keys are empty). It pauses only while
    the entry decision log is off or the live multiple is missing / not a positive number.
  - **Operator answers (2026-11-28):** (1) running legs on both arms stop at the LIVE multiple each
    cycle, and each leg records the multiple it opened under; the read counts pairs that spanned a
    change. (2) B's re-check is the literal `Action Signal` column, as written; cancels where
    `Action_Signal_Pre_Macro` was BUY are disclosed. (3) At the hard stop, fewer than 40 usable pairs
    freezes as UNDERPOWERED even when the agreement is unavailable. (4) The readings below are approved
    and recorded in this one note; the design is kept, and it is revisited only by a signed amendment,
    and only if the first sample-size table after activation shows fewer than about 1 entry a week.
  - **Readings:** (1) "+0.5 points" is in percent: the threshold is 0.005 in `net_ret` units. (2)
    "D <= -0.5 and p < 0.05 means extended is better" uses a lower-tail p and is a label inside KEEP
    only. (3) The read point is reached when every cohort deferral is resolved and every open leg can be
    marked. (4) A post entry's A leg needs a close later than its entry; a leg that closed on the read
    day is marked by the S3 rule. (5) "First regular-hours cycle": a cycle that started before the open
    does not count (in the code: before 09:30 ET plus the daily-bars cache TTL plus 60 s, so no frame
    fetched before the open can price B), a cycle with no row or no price does not count, and a missed
    target session drops the pair (counted). (6) An A exit in the same cycle as B's open is not
    "before". (7) "Action Signal" is the literal column. (8) "The live ATR stop" on running legs is the
    live multiple each cycle. (9) The bootstrap seed is **20261127**. (10) "A's recorded spread" is the
    new `entry_decisions.ext_spread_bps` column (the extended ask's spread in bps of the mid, logged from
    2026-11-28), split at the median, exploratory only. (11) `min_comparable_closes` is 10, as in S2.
    (12) Entries that are later dropped still count toward the 80. (13) Arm A opens only in its
    decision's own session; otherwise it is `late_open` (skipped, counted). (14) Progress shows exactly
    the registered fields, with no agreement rate.
  - **Collection code (D2 PR 1):** the `deferral` kind, the `rule_shadow_deferrals` table and the
    spread column exist; the study stays `collection_not_built` until D2 PR 2 adds the read and
    switches the kind on.
- 2026-11-28, later: **collection built, activatable** (study automation D2 PR 2; no S4 data read,
  and none exists: the study is still queued). The registered definition is
  `execution/rule_studies.py::STUDY_QUEUE[0].definition` (the plan's table: arms A/B at 2.5, 80 entries,
  40 weeks, 40 usable pairs, 0.005, alpha 0.05, 10,000 draws, seed 20261127) and `deferral` is in
  `SUPPORTED_KINDS`, so the queue activates it on the first daily pass with a free slot
  (`RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED`, on). Nothing above is edited by this note.
  - **The read, as registered** (`execution/rule_study_read.py::_build_deferral_report`, printed by
    `scripts/rule_study_report.py`). One pair per `rule_shadow_deferrals` row. Before the read point the
    report shows only the extended entries counted, legs per arm by status, weeks elapsed, the read
    point and the pending-B count (reading 14), on the CLI and on the API card alike. Read point: the
    first 80 entries all resolved, or the hard stop (then the cohort is every entry resolved by then;
    those still pending are dropped and counted). Marks follow the S3 rule: a leg still open, or one
    that closed on the read day, is marked at the stored close of the last completed session before the
    read day, with the exit cost; that close must be later than the leg's entry (a post entry, or a B
    opened that day, waits for the next session's close), and while a close may still be stored the
    read pends; a close missing for good drops the pair (`mark_gap`, counted). `deferred_cancelled` and
    `a_exited_first` keep B at 0; `a_lost`, `b_unpriced`, `b_missed_session`, `row_lost` on either leg
    and a missing leg drop the pair, counted. d = B - A, clustered by the ET ISO week of A's entry; the
    one-sided p is the seeded sign-flip p of `sign_flip_lower_bound`, its mirror (the same test on -d)
    decides only the `extended_better` label inside KEEP. Verdicts in order: SHADOW_INVALID (agreement
    measurable and < 90%), UNDERPOWERED (< 40 usable pairs; freezes even with the agreement unavailable,
    operator answer 3), pending (agreement unavailable), ADOPT (mean d >= 0.005, p < 0.05, B's 5th
    percentile no worse than A's), else KEEP. The exploratory splits (session, spread median, cancelled
    share, exited first, B's open lag, pairs whose legs opened under different multiples, the coverage
    line against the entry-decision log) appear only in the read. The read is frozen once, write-once, in
    `OUTPUT_DIR/rule_studies/s4_extended_hours_entries_read.json`; a stored read whose start date, arms,
    `kind`, `min_usable_pairs` or `min_effect` differ is stale and retired.
  - **ADOPT is report-only.** `rule_study_promotion` records it as `manual_adoption` and writes nothing
    (no setting, no audit row; `ALLOWED_KEYS` unchanged), the S3 arm H rule. Because nothing is ever
    adopted, `rule_study_queue.is_settled` never reports S4 settled after an ADOPT; nothing waits on S4,
    so that is harmless (its slot frees when its read freezes).
  - **B opened at the prior close (disclosed, not corrected).** D2 PR 1 found that if the vendor has not
    published the day's bar when B's first eligible cycle runs (from 09:46 ET with the default cache
    TTL), the dashboard `Price` is still the previous close and B opens there. The read counts the B legs
    whose entry price equals the stored close of the session before B's open
    (`disclosures.b_opened_at_prior_close`, with the ones it could not check); the count is printed with
    the verdict and never changes it.
- 2026-11-29: **the hard-stop cohort is cut at the hard stop (batch review 11)**, before activation (no
  S4 data read). Nothing above is edited by this note; it implements the D2 PR 2 note's "the hard stop
  (then the cohort is every entry resolved by then; those still pending are dropped and counted)",
  which the read did not do: entries collected after the hard stop joined the cohort while the read
  was pending, and a post entry (or a B opened after the mark session) gave `marks_pending` again with
  each new extended entry, so the read could never freeze.
  - **The hard-stop instant** is 00:00 ET on start date + 40 weeks
    (`execution/rule_studies.py::hard_stop_date` / `hard_stop_instant`): the first ET day on which the
    read's `weeks_elapsed >= hard_stop_weeks` already turned the read point on. At the hard stop the
    cohort is the first 80 entries whose A entry (`source_entry_ts`) is at or before that instant.
    A later entry is never in the cohort, never measured and never waited on; the read discloses it as
    `post_stop_entries_excluded` (with `hard_stop_at`).
  - **"Resolved by then" is read as resolved by the hard-stop instant.** A cohort entry whose B row was
    still `pending` at that instant (its `resolved_at` after it, or unreadable) is dropped as
    `pending_at_hard_stop`, counted, even if B resolved later; the read discloses how many as
    `resolved_after_hard_stop`. The planned read point (the first 80 all resolved) still wins when those
    80 were all made and resolved by the hard stop. A pre-stop entry's marks still follow the S3 rule
    (a Friday post entry waits for the next session's close), so the freeze waits at most a session.
  - The coverage line counts the cohort's entries against the live extended taken decisions up to the
    day before the hard-stop date.
  - **Collection stops at the hard stop.** From the hard-stop instant the shadow opens no new A legs or
    deferrals for S4 (`summary["hard_stopped"]`, `"hard_stop_reached"`); open legs still exit and a
    pending pre-stop B still resolves (it is kept for audit; the read drops it as above).
  - **A new drop reason, `b_multiple_unavailable`.** An eligible target-session cycle that priced B at
    BUY but could not read the live ATR multiple used to leave nothing on the row, so the pair resolved
    as `b_missed_session`. Such a cycle is now counted on the row
    (`rule_shadow_deferrals.b_multiple_unavailable_cycles`, added by the store's migration) and the
    pair resolves `b_multiple_unavailable` (no-price cycles still win, as `b_unpriced`). It is dropped
    and counted like the other drop reasons; the verdict effect is unchanged.

- 2026-11-30: **started concurrently (operator decision; nothing above is edited by this note).** The operator
  raised `MAX_ACTIVE_STUDIES` from 2 to 5 and started S4, S6 and S5 now, alongside S2 and S3, rather than waiting
  for slots. This supersedes the Queue section's "`MAX_ACTIVE_STUDIES = 2` ... queued, in position 1, and the cap is
  not raised", the sentence "S5 is last because its control ... is what S2 may change" and "becomes active
  automatically when an active study's read freezes": S4 activates on the next daily queue run (the first ET day
  after it is the start date), and S6 and S5 activate in the same pass. S4 activates at the live 2.5×ATR
  multiple, so the "If S2 or S3 changes it before activation, a dated note re-registers" case did not arise. Shadow
  legs use no capital, so concurrency does not change the entry rate; the planned n, alpha, read points and hard
  stops above are unchanged. S4 needs 80 extended-session entries and will likely run to its hard stop. S4 is
  report-only, so it never adopts anything, but a frozen S5 ADOPT defers while S4 is unsettled (see the S5 note).
- 2026-12-01: **note only, no change for S4.** Regular-hours paper fills may now be priced at Yahoo's latest
  1-minute trade when FMP's `/quote` is unavailable (`fmp-outage-yahoo-fills`; tagged `quote_source:
  "yahoo_fmp_unavailable"`). Extended-hours (pre/post) fills, which S4 studies, stay FMP-only: they price off
  the cycle's FMP `/aftermarket-quote` book and never use the Yahoo fallback (pinned by
  `tests/test_fmp_paper_broker_fmp_outage_yahoo_fallback.py`). While FMP is down, extended-session entries are
  rejected, a gap shared by both arms. Regular-session comparison entries may be Yahoo-priced; reads ALSO
  report a by-closed-trade read excluding trades with any Yahoo-priced leg. Unchanged: S4's arms, metric, read
  point and decision rule. Nothing above is edited by this note.
