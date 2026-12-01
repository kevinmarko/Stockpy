# S5: trailing stop and time stop

Status: **REGISTERED 2026-11-27 (operator sign-off; no data had been read).** Queued 3rd behind S2 and S3.
**QUEUED** (queue position 3 of 3: S4, then S6, then S5; see "Queue" below).
Template and rules: [README.md](README.md).

## Question

Would main_pipeline's paper trades earn more per entry with (B) a trailing
stop or (C) a time stop added to the live exits than with the live exits
alone?

The live exits today are a signal exit (SELL, TRIM, RISK REDUCE or AVOID) and
the fixed protective stop at entry price − `PAPER_PIPELINE_ATR_STOP_MULTIPLE`
(2.5) × ATR(14) (`execution/paper_entry_rules.py::evaluate_atr_stop`). Of the
first 32 closed trades, 26 exited on `signal_risk_reduce` (S2's file). So most
holds end on a signal, and the stop and any time limit act on the rest.

Operator answer 3 (2026-11-27): test both.

## Evidence source

The rule-study shadow ledger (`rule_shadow_legs`, `execution/rule_shadow.py`,
`RuleShadowStep`), as S2: for every new main_pipeline paper entry, one virtual
leg per arm, anchored on main_pipeline's own entry price and entry ATR,
evaluated every cycle on the same dashboard row and price. No paper capital;
the paper account, track record and Kelly are untouched.

## Arms

| Arm | Exit rules | Role |
|-----|-----------|------|
| A | signal exit, then the fixed ATR stop at 2.5× | control: the shadow replica of the live rule |
| B | signal exit, then a **trailing** stop at 2.5×ATR below the highest price seen since entry | trailing |
| C | signal exit, then the fixed 2.5× ATR stop, plus a **time stop** at 20 sessions | time stop |

Each treatment arm changes one rule from A.

- **B, trailing.** Stop level = high-water mark − 2.5 × entry ATR. The
  high-water mark starts at the entry price and is the highest dashboard
  `Price` seen on any cycle the leg was evaluated; it only rises. At entry B's
  stop equals A's, so the arms diverge only after price has risen. It can only
  tighten relative to A, never loosen. The mark ignores a price that fails the
  live bad-price guard (price / entry below `STOP_MIN_PRICE_RATIO` 0.5 or above
  `STOP_MAX_PRICE_RATIO` 2.0), as the live stop does, so an unadjusted split
  cannot set a false peak. The trailing multiple is the live
  `PAPER_PIPELINE_ATR_STOP_MULTIPLE`; why 2.5 below.
- **C, time stop.** The leg is closed at the first cycle on or after the 20th
  NYSE session after the entry session (the entry session is session 0), at
  that cycle's row `Price`, with close reason `time_stop`. Signal exit and the
  fixed 2.5× stop still apply first.

**Why these numbers.**

- B uses 2.5, not a looser or tighter number, so that the only difference from
  A is the ratchet. A different multiple would also move S2's question (is 2.0
  or 3.5 better than 2.5), and the two studies would be confounded.
- C uses 20 sessions because main_pipeline's holds are signal-driven and not
  capped, so a time stop only bites on a position that neither the signal nor
  the stop has closed. Twenty sessions is about a month, the same as the
  longest horizon the entry-decision log fills (20 days) and the run-up
  window. A shorter limit such as 10 (the module sleeves' cap) would cut
  positions that the live rule would still hold, and would test a different
  idea. The number is a judgment, not measured: no hold-time distribution
  was read.

Arm A is also a validity check: its exits must match the real main_pipeline
closes for the same entries (see "What counts as inconclusive").

While the live `PAPER_PIPELINE_ATR_STOP_MULTIPLE` is not 2.5, the study opens
no new legs. If S2 adopts a different multiple before S5 activates, a dated
note sets B's trailing multiple and A's stop to that value before any data;
the arms then still differ in one rule.

## Primary metric

Per entry i, d_X,i = net return of arm X's leg − net return of arm A's leg,
in percent, for X in {B, C}. Net return is the round-trip return after the
paper cost model (`rule_shadow.leg_returns`). A leg still open at the read is
marked to market at its last seen price (the S2 rule).

Secondary, exploratory only: holding days, return per capital-day, the
divergence rate, and the 5th-percentile trade.

## Unit of analysis and inference

Identical to S2:

- **Unit:** one main_pipeline entry, paired across arms.
- **Cohort:** the first 120 entries by entry date after activation, fixed in
  advance so slow-to-close legs are not dropped.
- **Zeros:** most pairs have d = 0 (both arms exit on the same signal in the
  same cycle), so no normality assumption.
- **Clustering and test:** the mean of d_X with a sign-flip (wild cluster)
  bootstrap over entry ISO weeks, 10,000 draws, seeded, reporting the
  one-sided 97.5% lower bound (Bonferroni over two arms: 0.05 overall).
- **Tail check:** each arm's 5th-percentile trade against A's.

`row_lost` legs are excluded from pairs and counted; above 10% of any arm's
legs the report says so next to the verdict.

## Minimum n, with the power math

The assumptions are not yet measured. A pre-read replay of A's past entries
on daily bars can estimate them before the read. It is never the verdict.

- Per-trade sd about 7.9%.
- **B, trailing.** Divergence rate p about 30%: any position that rose by more
  than 2.5 ATR and then fell back by that much before a signal. More than S2's
  assumed 25% because a ratchet also bites winners, not only losers.
  sigma_d about sqrt(0.30) × 7% = 3.8%.
- **C, time stop.** p about 15%: only positions held 20 sessions without a
  signal or stop. sigma_d about sqrt(0.15) × 7% = 2.7%.
- One-sided alpha = 0.025 per arm and 80% power: n = 7.85 × (sigma_d / delta)².
  - B, delta = 1.0 point: n = 113.
  - C, delta = 1.0 point: n = 57.
- **Planned n: 120 entries, with at least 25 divergent pairs per arm.** That
  detects delta of about 0.97 points for B and about 0.69 points for C.
- Pace: 35 entries in main_pipeline's first 8 weeks, about 4.4 a week. 120
  entries is about 27 weeks. The no-caps re-base of 2026-11-25 may raise the
  pace; it is not measured yet.
- Week clustering costs power that this calculation does not correct for.
- **Queued study:** this assumes collection starts at activation, not at
  registration.

## One fixed-horizon read

- **Read point:** the first cycle after entry 120 has opened its legs and
  every arm has at least 25 divergent pairs.
- **Hard stop:** 30 weeks after activation. If that comes first, read what
  exists. An arm short of 120 entries or 25 divergent pairs is UNDERPOWERED,
  which means "not measured", not "no effect".
- **Before the read point,** `scripts/rule_study_report.py` prints progress
  only: entries, legs per arm, open/closed/row_lost, divergent count, shadow
  agreement. No d, no mean, no verdict.
- **The read is frozen** on the first run at or after the read point, in
  `OUTPUT_DIR/rule_studies/s5_exit_rules_read.json`; later runs print that file.
- No safety stop is needed: nothing trades.

## Decision rule

For arm X in {B, C}, recommend X only if both hold:

1. The one-sided 97.5% lower bound of mean d_X is > 0.
2. X's 5th-percentile trade is no worse than A's.

If both arms qualify, recommend the one with the higher lower bound. Otherwise
keep the live exits. Combining B and C is not tested.

**Adoption is report-only until a key exists.** The six keys in
`execution/rule_study_promotion.py::ALLOWED_KEYS` include no trailing-stop or
time-stop setting. Automatic adoption needs a code PR that adds paper-only
`PAPER_PIPELINE_*` keys for them (with the live exit code to honor them, the
audit and the rollback). Until then an ADOPT read is a recommendation the
operator applies. Never real money, Robinhood, queue mode or credentials. A
live trailing or time stop would also re-price every open position at once
(see S2's "It re-prices every open stop at once").

*Note, 2026-11-29: `ALLOWED_KEYS` is now seven keys (S6 added `PAPER_PIPELINE_FLAT_PROBE_SIZING`, kevinmarko/Stockpy#1548); it still includes no trailing-stop or time-stop setting. The registered text above is left as written.*

## What counts as inconclusive

- KEEP: neither arm meets the rule.
- UNDERPOWERED: the hard stop came short of n or of 25 divergent pairs.
- SHADOW_INVALID: arm A's agreement with the real closes is below 90% (S2's
  rule, at least 10 comparable closes needed).

Each keeps the live exits. A new, separately registered study may follow, for
example a different trailing multiple. It is never a re-read of this one.

## Honest data gaps and threats to validity

- **Cycle prices, not bars.** The high-water mark is the highest price on a
  cycle row, not the intraday high. A spike between cycles is missed, so B's
  trailing stop is somewhat looser than a true trailing stop. The live system
  would see the same cycles, so this matches what could actually be run.
- **New leg state.** B needs the high-water mark stored on the leg; C needs
  the session count. Neither exists yet. The code PR adds them, and legs for
  entries before activation are never back-filled.
- **Shadow vs real fills, re-entry, universe retention, legs open only in the
  entry's own session, extended sessions, guard-blocked stops:** the same
  disclosures as S2's "Threats to validity" apply unchanged.
- **Time stop and signal-driven holds.** If nearly all holds end on a signal
  before 20 sessions, C never diverges and is UNDERPOWERED. That would be an
  honest answer: the time stop does nothing here.
- **Interaction with S2.** See "Arms": S5 reads against whatever S2 leaves.

## Queue

`execution/rule_studies.py::MAX_ACTIVE_STUDIES = 2`, and S2 and S3 are both
active, so S5 is **queued, in position 3**, and the cap is not raised. Queue
order is S4, then S6, then S5.

- S5 is last because its control, the 2.5×ATR stop, is what S2 may change, so
  S5 reads against whatever S2 leaves.
- S4 is first (extended-hours entries are a behavior whose value is
  unmeasured). S6 is second (it depends on no other study).

A queued study becomes active automatically when an active study's read
freezes (the code is a later PR). Its clocks and the power math above count
from activation.

## Dated notes

- 2026-11-27: proposed and queued. No data read. Operator answer 3 chose both
  arms. Awaiting operator sign-off; on sign-off, add a dated note here.
- 2026-11-27: **signed off by the operator** ("Sign off all four"), before any S5 data was read. Registered as written above; nothing above is edited by this note. Collection starts when the study activates (a slot under `MAX_ACTIVE_STUDIES` frees); the activation code is a later PR.
- 2026-11-27, later: **queue mechanics** (study automation D1 PR 2,
  `.claude/study_automation_d1_implementation_plan.md`; no data read). The activation code exists:
  `execution/rule_study_queue.py`, run daily by `scripts/rule_study_queue.py` on the rule-evidence
  timer after the promotion. A slot frees when an active study's shadow read freezes. The queue goes in
  strict registered order (S4, S6, S5; operator answer 1). Activation writes a write-once record
  `OUTPUT_DIR/rule_studies/s5_exit_rules_activation.json` with the time, the start date (the ET day
  after activation), the frozen reads in force and the control values in force; the planned n, read
  point and hard stop count from that start date. **S5 also waits for S2 to settle** (`waits_for`:
  S2's read frozen and its promotion applied, rolled back, expired, or with nothing to adopt), even with
  a free slot, because its control, the 2.5×ATR stop, is what S2 may change ("Queue" above). It stays
  queued until its collection code is built (D2): the queue reports `collection_not_built`.
- 2026-11-29: **operator decision: the multiple in force at activation** (study automation D2,
  `.claude/study_automation_d2_s5_implementation_plan.md` section 3 and operator answer 1 of section
  13; no S5 data read, and none exists: the study is still queued). This note departs on purpose from
  the registration's lines on the multiple ("While the live `PAPER_PIPELINE_ATR_STOP_MULTIPLE` is not
  2.5, the study opens no new legs. If S2 adopts a different multiple before S5 activates, a dated note
  sets B's trailing multiple and A's stop to that value before any data"). The text above is not edited.
  - **The decision:** S5 takes whatever `PAPER_PIPELINE_ATR_STOP_MULTIPLE` is in force at activation,
    written k_act, automatically. Every arm's fixed stop and B's trailing distance use k_act. There is no
    "while the live multiple is not 2.5" hold and no `control_differs` queue condition; the only queue
    hold is a narrow `control_unavailable` while the live multiple is unusable (for example 0, stops off;
    operator answer N4), so S5 is never activated with nothing to take.
  - **The arms still differ in one rule:** all three share k_act; B adds only the ratchet and C only the
    20-session time stop, as registered.
  - **Recorded before any data:** the activation record (`OUTPUT_DIR/rule_studies/s5_exit_rules_activation.json`,
    `controls_in_force`) and its draft note (`s5_exit_rules_activation_note.md`) carry k_act, written at
    activation; collection starts the next ET day. A missing or unusable recorded value makes the entry
    `activation_unreadable` (it holds its slot and collects nothing).
  - **After activation:** the study pauses (no new legs) while the live multiple differs from k_act,
    including after an S2 rollback; open legs keep the k_act they opened at. The power math is
    unchanged (d is a difference of returns), but the MDE and divergence-rate assumptions above were
    made at 2.5. The bootstrap seed (20261127) does not depend on k_act.
- 2026-11-29: **readings of the registration, approved by the operator** (operator answer 8; one note,
  the design unchanged; plan section 11; no S5 data read).
  1. The study is a new kind, `exit_rules`, built on S2's exit machinery: legs from main_pipeline's
     entries, one per arm, at the real fill and the entry-snapshot ATR, in the entry's own session.
  2. B's high-water mark is raised by every evaluated price, the extended-hours exit bid included,
     behind the bad-price guard (a guard-failing price never raises it and is counted). It is raised
     after the cycle's exit check, so cycle t's stop uses the mark through t − 1 (operator answer 2).
     The old-quote stop-check bid never raises it.
  3. B checks the fixed level first, so when both levels fire in one cycle it shares A's close reason
     (`stop_atr`); otherwise its close reason is `stop_trailing`.
  4. B uses A's ATR choice: the entry-snapshot ATR, else the current row ATR (the registration's
     "entry ATR").
  5. C's due date is the 20th NYSE trading day after the entry's ET date (the entry session is session
     0, a post-market entry's session 0 is its own date). Half days count as one session. An unknown
     calendar means no time stop yet, never a weekday count. It fires on the first cycle in any session
     (regular, pre or post) on or after that date (operator answer 3), at a usable, guard-passing price;
     otherwise it waits and the wait is counted on the leg (operator answer 4). A time stop never closes
     on the old quote.
  6. Divergence is S2's (`_same_exit`). There is no early read: the read waits for 120 entries and 25
     divergent pairs per arm, or the 30-week hard stop (operator answer 5).
  7. The hard stop counts 30 weeks from `start_date`; the cohort is cut at that instant (00:00 ET) with
     the shared hard-stop helpers, and collection stops there (no new S5 legs from that instant).
  8. UNDERPOWERED freezes even when the shadow agreement is unavailable.
  9. The bootstrap seed is **20261127** (the registration date).
  10. A pending read hides its results.
  11. Open S5 legs keep their stored k_act through a pause.
  12. The live trailing stop the adoption key adds later raises its mark only from the fill-usable
      price, as the shadow does.
  - **Collection code (D2 S5 PR 1):** the `exit_rules` kind and six nullable `rule_shadow_legs` columns
    (the high-water mark and its time, the guard skips, the time-stop due date and waits, the close's
    session) exist. The study stays `collection_not_built` until D2 S5 PR 2 adds the read and switches
    the kind on; the adoption keys are D2 S5 PR 3.
- 2026-11-29, later: **read, card, switch-on (study automation D2 S5 PR 2)**, before activation (no
  S5 data read, and none exists: the study is still queued). Nothing above is edited by this note.
  - **Built and activatable.** The `exit_rules` kind is in `SUPPORTED_KINDS` and this study's definition
    is `STUDY_QUEUE[2].definition` (the plan's section 2.2 table, unchanged from the PR 1 tests: arms
    A/B/C at the nominal 2.5 for the identity, `multiple_at_activation`, B = trailing, C = the 20-session
    time stop, 120 entries, 25 divergent pairs per arm, 30 weeks, agreement 0.90 on 10 comparable
    closes, one-sided alpha 0.025, 10,000 draws, seed 20261127). Its arm labels name the rule only
    ("fixed ATR stop", "fixed ATR stop + trailing stop", "fixed ATR stop + 20-session time stop"); the
    multiple is shown from the payload. The live queue reports it `queued_behind:s4_extended_hours_entries`.
  - **When it activates.** After S4 and S6 (strict order), once S2 has settled (`waits_for`) and a slot
    is free, and never while the live `PAPER_PIPELINE_ATR_STOP_MULTIPLE` is unusable (missing,
    non-numeric, non-finite or <= 0): the queue then reports
    `control_unavailable:PAPER_PIPELINE_ATR_STOP_MULTIPLE=<live>` and holds it (operator answer N4). Any
    usable value is taken as k_act; there is no "differs from 2.5" hold.
  - **The read** (`execution/rule_study_read.py::_build_exit_rules_report`, printed by
    `scripts/rule_study_report.py`): as registered under "One fixed-horizon read" and "Decision rule",
    with the 2026-11-29 readings. Before the read point it shows only the entries, legs per arm by
    status, the divergent pairs per arm, the shadow agreement, weeks, the hard stop, the guard
    disclosure and k_act. The read point is 120 entries with 25 divergent pairs for every treatment arm,
    or the hard stop; there is no early read, so a complete cohort with C short of 25 waits for the
    hard stop for B too. At the hard stop the cohort is cut at its instant with the shared helpers
    (`hard_stop_at`, `post_stop_entries_excluded`). Verdicts per arm in the order SHADOW_INVALID,
    UNDERPOWERED (frozen even with the agreement unavailable), pending, ADOPT, KEEP; two ADOPT arms
    recommend the higher lower bound. A pending read prints no result, and the exploratory block
    (closes by session and by reason, time stops and waits, the mark's guard skips, non-divergent pairs
    whose marks differ) appears only in the frozen read. The frozen read is stale if the arms, the exit
    profiles, the activation decision or k_act change.
  - **Adoption is report-only until the keys exist** (D2 S5 PR 3): an ADOPT is recorded as
    `manual_adoption` and nothing is written. *(2026-11-29, batch review #12: superseded by the
    adoption-keys note below. Since D2 S5 PR 3 an ADOPT writes the arm's paper-only key, and the read's
    `adoption_note` names it.)*
  - **The detail page** (`GET /strategy/rule-studies/s5_exit_rules/detail`) withholds each entry's leg
    counts before the read, as well as every per-arm status: B and C can only close at or before A, so
    an entry with some legs closed and some open would name a divergent pair. Before activation the arm
    rows show no multiple, only "the live PAPER_PIPELINE_ATR_STOP_MULTIPLE at activation (now X)".
- 2026-11-29: **the adoption keys** (study automation D2 S5 PR 3, plan sections 5 and 14.1; no S5 data
  read, and none exists: the study is still queued). The text above is not edited.
  - **Key count.** The registration's "six keys" (Decision rule) and the 2026-11-29 note under it ("now
    seven keys") are superseded: `execution/rule_study_promotion.py::ALLOWED_KEYS` is now **nine** keys. It
    adds S5's two paper-only keys, `PAPER_PIPELINE_TRAILING_STOP_ENABLED` (arm B; an ADOPT writes `True`)
    and `PAPER_PIPELINE_TIME_STOP_SESSIONS` (arm C; an ADOPT writes `20`). Both default to the control
    (off). "Adoption is report-only until a key exists" no longer applies once S5's read code (PR 2) is in:
    an ADOPT is applied by the promotion, with its audit row, push alert and `--rollback`.
  - **`DANGEROUS_KEYS`.** Both keys are `DANGEROUS_KEYS` members (typed confirmation in an editor), as S6's
    key is. The registration's "never a `DANGEROUS_KEYS` key" is read, per the operator's 2026-11-29
    reading, as the real-money and live-execution keys (`ROBINHOOD_EXECUTION_MODE`,
    `PAPER_TRADING`/`ADVISORY_ONLY`, notional caps, queue mode) and credentials; the promotion can write
    none of those.
  - **The live exit code** (`main_orchestrator._execute_broker_orders`, main_pipeline paper positions only;
    never the advisory path or the Robinhood queue) runs the same pure functions as the shadow
    (`paper_entry_rules.evaluate_trailing_stop` / `time_stop_due`), after the signal exits and the fixed
    stop. Its per-entry state is `paper_position_exit_state` (keyed on the position's entry time). The mark
    is raised after each cycle's exit check, from the fill-usable price only (reading 12).
  - **Operator answers N1–N3.** N1: S4 and S6 are not paused while a key is on (only S5's own
    `exit_rule_key_on` pause exists); an S5 adoption defers while any other study is unsettled, and a key
    set by hand while S4 or S6 collects is unguarded (RUNBOOK §3.31). N2: the rule applies to every open
    main_pipeline position at adoption (as measured), and the ADOPT alert lists the positions the first
    cycle would close (the time stop's past-due positions; the trailing stop closes none on its first
    cycle). N3: the stop re-entry cooldown covers `stop_trailing`, not `time_stop`.
  - **Adoption conditions added:** `baseline_changed` when the live ATR multiple is no longer k_act, or the
    other S5 key is on (B and C combined was not tested).

- 2026-11-30: **runs concurrently with S2 (operator decision; nothing above is edited by this note).** The operator
  raised `MAX_ACTIVE_STUDIES` from 2 to 5, started S4, S6 and S5 now, and removed S5's `waits_for` on S2. This
  supersedes: "S5 reads against whatever S2 leaves", the Queue section's cap sentence (position 3), "S5 is last
  because its control ... is what S2 may change", "becomes active ... when an active study's read freezes", "**S5 also
  waits for S2 to settle** (`waits_for`)" and "once S2 has settled (`waits_for`)".
  - S5 activates on the next daily queue run, with S4 and S6, at **k_act = 2.5** (the live multiple then in
    force), the multiple its power math was made at. It runs alongside S2.
  - **S5 no longer blocks S2's adoption.** `rule_study_promotion.control_keys` for S5 lists the two exit-rule
    keys only; the ATR multiple stays S5's pause input (`control_setting_changed`) and its baseline check
    (`baseline_changed`). Before this change S2 and S5 each listed the multiple, so each deferred while the other was
    unsettled (a mutual deferral, ended only by the 30-session stale-read expiry).
  - **An S2 ADOPT of a different multiple pauses S5 and refuses any S5 ADOPT.** S5 opens no new legs from then on
    (the S2 adopted alert names it) and reads at its hard stop. Its open arm-A legs carry the stored 2.5 while
    live exits use the new multiple, so S5 may read UNDERPOWERED or SHADOW_INVALID. If S5 holds a frozen ADOPT when S2
    adopts, S2 applies first and the S5 ADOPT is refused `baseline_changed`; the operator decides by hand. The
    operator accepts this.
  - **S5's ADOPT can expire while it waits on S4 (operator Q2: accepted).** An S5 adoption defers while any other
    study is unsettled. Assuming activation on 2026-12-01, S5's hard stop is 2027-06-29 and S4's is 2027-09-07; S4
    needs 80 extended-session entries and will likely run to its hard stop, while a frozen ADOPT expires after 30 ET
    sessions (about six weeks, around mid-August 2027). The read then expires with an alert ("stale read, decide by
    hand") and the operator applies the arm by hand. Revisit when S5 actually freezes.
- 2026-12-01: **note only (FMP outage fallback for paper fills).** From the deploy of the
  `fmp-outage-yahoo-fills` change, a regular-hours paper fill whose FMP `/quote` call FAILS with an outage
  (HTTP 429, a usage-limit body, 5xx, transport error, an open FMP cooldown; never a bad key, an out-of-plan
  endpoint or a bad symbol) may be priced at Yahoo's latest 1-minute trade instead of being rejected
  (`PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`, default on). The freshness rule is FMP's: at most
  `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` old and printed today since the 09:30 ET open. Such a fill is tagged
  `quote_source: "yahoo_fmp_unavailable"` in `paper_orders.fill_context_json` and `fill_price_source` in the
  entry/exit context; every other regular fill now carries `quote_source` too (`fmp_quote`,
  `bid_ask_fallback`, `yfinance_stale_fallback`). Extended-hours fills stay FMP-only. Shadow legs inherit
  `source_entry_price`, shared by both arms, so the paired comparison is unaffected by the entry's source. The
  live trailing/time stops (S5's adoption keys) close main_pipeline positions through the broker, so their
  exits may be Yahoo-priced during an outage. Reads: the primary read includes every fill, as before. Every
  read ALSO reports a by-closed-trade read that excludes trades with any Yahoo-priced leg. Gap: from
  2026-11-30 ~12:27 ET (FMP data-usage limit) until the deploy, regular-hours paper orders were rejected ("FMP
  quote failed"). Rejected entries are a gap shared by all arms. Rejected EXITS are not arm-neutral: arms that
  carry stops were affected differently from arms that do not, so exits delayed in that window are disclosed
  in the read rather than treated as an arm effect. Yahoo's last trade and FMP's `/quote` can differ by a few
  bps (a small source effect, measurable through the tag), and a Yahoo-priced fill's cost model prices an
  unknown market cap at the mid_cap tier when the FMP profile is also unavailable (net-of-cost returns
  slightly lower than an FMP-priced fill of a large cap). Unchanged: S5's arms, metric, read point, hard stop
  and decision rule. Nothing above is edited by this note.
