# S2: the ATR stop multiple

Status: registered 2026-11-23. Legs start on main_pipeline entries made on or
after 2026-11-24. Template and rules: [README.md](README.md).

## Question

Would main_pipeline's paper trades earn more per trade with a tighter
(2.0×ATR) or a looser (3.5×ATR) stop than the live 2.5×ATR?

The rule under test is `PAPER_PIPELINE_ATR_STOP_MULTIPLE` (default 2.5).
A position is stopped out when price ≤ entry price − multiple × ATR. ATR is
the entry-time value from the entry snapshot, falling back to the current
row's ATR (`execution/paper_entry_rules.py::evaluate_atr_stop`).

## Evidence source

The rule-study shadow ledger: table `rule_shadow_legs`, written by
`execution/rule_shadow.py` from `RuleShadowStep`. No paper capital is used.

For every new main_pipeline paper entry, the ledger opens one virtual leg per
arm. All legs are anchored on main_pipeline's own entry price and entry ATR.
Every regular-hours cycle evaluates each open leg on the same dashboard row,
at the same price, in the same cycle:

1. Signal exit first. The row's `Action Signal` is in SELL / TRIM /
   RISK REDUCE / AVOID, the same set main_pipeline uses.
2. Otherwise, the arm's ATR stop.

The arms differ only in the stop multiple. Costs come from the paper broker's
own cost model.

Why a shadow ledger and not paper-capital arms: live arms would differ from A
for reasons other than the stop. These include:

- A cash, gross-cap, risk-gate or stale-quote rejection hitting one arm only.
- Fills landing a cycle apart.
- Fill drift moving each arm's stop anchor.
- Re-entry collisions.

Each of these adds noise to d that is not about the stop. The shadow ledger
pairs exactly. The full review is in
`.claude/abc_rule_testing_pr_b_implementation_plan.md`, Revision 2.

## Arms

| Arm | Stop multiple | Role |
|-----|---------------|------|
| A | 2.5 | control; the shadow replica of the live rule |
| B | 2.0 | tighter |
| C | 3.5 | looser |

Arm A is also a validity check. Its exits must match the real main_pipeline
closes for the same entries (see "Shadow validity" below).

While the live `PAPER_PIPELINE_ATR_STOP_MULTIPLE` is not 2.5, the study opens
no new legs. Existing legs run to exit.

## Primary metric

Per entry i, d_X,i = net return of arm X's leg − net return of arm A's leg,
in percent, for X ∈ {B, C}.

Net return is the round-trip return after the paper cost model. A leg still
open at the read is marked to market at its last seen price.

Secondary metrics are exploratory and cannot change the decision:

- Holding days.
- Return per capital-day.
- The divergence rate, meaning the share of entries where arm X's exit
  differs from A's in close reason or exit cycle.

## Unit of analysis and inference

- **Unit:** one main_pipeline entry, paired across arms.
- **Cohort:** the first 100 entries by entry date. This is fixed in advance so
  that slow-to-close legs (mostly arm C) are not dropped. Dropping them would
  censor C.
- **Zeros:** most pairs have d = 0, because both arms exit on the same signal
  in the same cycle. The test therefore makes no normality assumption.
- **Clustering:** entries in the same week share market moves, so inference
  is clustered by entry ISO week.
- **Test:** the mean of d_X with a sign-flip (wild cluster) bootstrap over
  weeks, 10,000 draws, seeded. It reports the one-sided 97.5% lower bound.
  That is Bonferroni over the two arms: 0.05 one-sided overall.
- **Tail check:** compare arm X's 5th-percentile trade return with arm A's.

`row_lost` legs (no dashboard row for 3 sessions) are excluded from pairs and
counted in the report. If row_lost exceeds 10% of any arm's legs, the report
says so next to the verdict.

## Minimum n, with the power math

The assumptions are not yet measured. A pre-read replay of A's past entries on
daily bars will estimate them before the read. It is never the verdict.

- Divergence rate p ≈ 25%. 26 of 32 closed main_pipeline trades exited on
  `signal_risk_reduce`, so most pairs will not diverge.
- Among divergent pairs, the sd of d is about 7% (per-trade sd ≈ 7.9%).
- So σ_d ≈ √p × 7% ≈ 3.5%.
- One-sided α = 0.025 per arm and 80% power give n ≈ (1.96 + 0.84)² ×
  (σ_d / δ)² = 7.85 × (3.5 / δ)².
- For a minimum detectable effect δ = 1.0 point per trade, n ≈ 96.

**Planned n: 100 entries, with at least 25 divergent pairs per arm.**

Week clustering costs some power if same-week entries are correlated. That is
not corrected for here, so δ = 1 point is the honest MDE only at low
intra-week correlation.

Pace: 35 main_pipeline entries in the first 8 weeks, about 4.4 a week. That
puts 100 entries about 23 weeks out. The regime-veto skip (#1322) and the
probe floor should raise the pace.

## One fixed-horizon read

- **Read point:** the first cycle after entry 100 has opened its legs and
  every arm has at least 25 divergent pairs.
- **Hard stop:** 26 weeks after the start date, 2027-05-25. If that comes
  first, read what exists. An arm short of 100 entries or 25 divergent pairs
  gets the verdict UNDERPOWERED, which means "not measured", not "no effect".
- **Before the read point**, `scripts/rule_study_report.py` prints progress
  only: entries, legs per arm, open/closed/row_lost counts, divergent count,
  weeks elapsed, and shadow agreement. It prints no d, no mean and no
  verdict.
- **The read is frozen.** The first report run at or after the read point
  writes `OUTPUT_DIR/rule_studies/s2_atr_stop_read.json`; every later run
  prints that file, not a fresh read, so legs that keep closing afterwards
  cannot move the verdict. The `com.investyo.daily-rule-evidence` launchd job
  (`scripts/com.investyo.daily-rule-evidence.plist`, weekdays 18:15 ET) runs
  the report daily, so the frozen read lands near the read point. An
  unreadable file is reported as an error and never overwritten.
- **No safety stop** is needed: nothing trades, so no arm can lose money.

## Decision rule

For arm X ∈ {B, C}, recommend switching to X's multiple only if both hold:

1. The one-sided 97.5% lower bound of mean d_X is > 0.
2. X's 5th-percentile trade is no worse than A's.

If both arms qualify, recommend the one with the higher lower bound.
Otherwise keep 2.5. Changing the setting is always the operator's call.

## Shadow validity

Before any verdict, the report checks that arm A replicates the live rule.

- **Comparable closes:** A-shadow legs where the real main_pipeline position
  for the same entry also closed.
- **Excluded closes:** a real close whose reason is neither `signal_*` nor
  `stop_atr` (e.g. `flatten`, an operator action). Those entries still count
  in d, because d compares shadow with shadow.
- **Agreement:** the share of comparable closes where the close family
  (signal vs stop) and the ET exit date match.
- **Rule:**
  - Agreement must be at least 90%.
  - If it is below 90%, every arm's verdict is SHADOW_INVALID.
  - If there are fewer than 10 comparable closes, agreement is unavailable
    and no verdict is given.

## What counts as inconclusive

Each of these keeps 2.5:

- KEEP: neither arm meets the decision rule.
- UNDERPOWERED: the hard stop was reached short of n.
- SHADOW_INVALID: agreement is below 90%.

An inconclusive read can lead to a new, separately registered study. Examples
are a larger n, or a narrower pair such as 2.5 vs 3.0. It is never a re-read
of this one.

## Threats to validity

- **Shadow vs real fills.** Legs exit at the cycle's row price. Real orders
  fill a few seconds later at the broker quote. This affects all arms equally
  and does not bias d.
- **Re-entry interaction.** Real A observes a stop re-entry cooldown
  (`PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS`). Legs follow entries, not
  re-entries, so an arm's earlier exit never creates or blocks a later entry
  here. The study measures per-trade P&L only. It does not measure the
  capital-recycling effect of a tighter stop.
- **Universe retention.** After main_pipeline closes a name, it would leave
  the universe and C's open leg would lose its row. Open-leg symbols are kept
  in the universe, capped by `RULE_STUDY_MAX_UNIVERSE_SYMBOLS` (25). Legs
  beyond the cap can become row_lost, and are reported as such. A name kept
  only for a leg is observe-only: it is scored for its exit row but removed
  from every tradeable output (advisory, Robinhood queue, paper orders,
  sleeves), so the study never changes what the platform trades. It still
  enters the cycle's cross-sectional ranks, the stored signal-score panel
  and the cycle's forecasts, and is counted in the universe funnel (the
  funnel key `rule_study_observe_only_added` reconciles it). Its Kelly row is
  left out of the cycle-wide gross cap, so it never shrinks a tradeable
  name's target. These are small, disclosed effects.
- **Legs open only in the entry's own session.** A leg opens only when the
  shadow step runs in the same ET session as the main_pipeline entry. If the
  step was off, paused or failing that day, the entry is skipped as
  `late_open` (logged) rather than opened late, because its arms may already
  have missed exits. Such entries drop out of the planned n.
- **Same clock as the broker.** The step reuses the market-open check and
  timestamp `BrokerExecutionStep` made that cycle, so a cycle straddling the
  close cannot trade in the broker and skip exits in the shadow step.
- **Fresh legs.** An open leg no dashboard row has priced yet (it opened this
  session) is marked at its entry price (d = 0), not dropped as unpriced.
- **Regime mix.** One regime may dominate the window. v1 legs do not record
  the HMM regime at entry, so the report gives no regime breakdown. A later
  report may join entry dates to the stored regime history as context; it
  never changes the decision rule.
- **Survivorship.** None in the entries: they are live decisions. Delisted
  names would become row_lost, and the report shows them.
- **Guard-blocked stops (disclosed since 2026-11-25).** The live stop has a
  bad-price guard: when price / entry is below 0.5 (or above 2.0) it treats
  the quote as an unadjusted split or a bad print and does not stop
  (`paper_entry_rules.STOP_MIN_PRICE_RATIO`). The shadow uses the same rule,
  so a long that gaps down more than 50% is held by every arm, as the live
  position is. See "Guard-blocked stops" below for how the read counts these.

## Guard-blocked stops

Added 2026-11-25 (backlog F3, execution sweep P7). This changes no arm,
metric, threshold, planned n or read point.

**What is recorded.** Each cycle, when a leg's stop is skipped by the low side
of the guard *and* the arm's stop level is crossed (so the stop would have
fired without the guard, with the same ATR choice as the live rule), the
ledger records it on the leg: `guard_blocked_cycles` (how many cycles),
`guard_min_price_ratio` (the lowest price / entry seen while blocked) and
`guard_first_blocked_at`. Nothing else changes: the leg stays open and is
marked or closed later exactly as before. A leg whose stop could not have
fired anyway (no ATR, price above the stop level) is not recorded. The high
side of the guard (above 2x entry) can never block a long's stop and is not
recorded.

**How the read counts them.** A guard-blocked leg is neither a stop hit nor
dropped. It stays in its pair with its real later outcome: a signal exit, or
a mark to market at its last price, as the primary metric already defines.
That is what the live rule does with the position, so d keeps measuring "the
live rule at multiple X". The report adds `guard_blocked_per_arm`, a
disclosure next to the leg counts: per arm, `legs` (all entries), `cohort`
(the read's cohort) and, for B and C, `cohort_pairs` (cohort entries where
the arm's or A's leg was blocked). It is in the frozen read, the CLI text and
the Pilot progress block. It never enters d, the bootstrap, the tail check or
the verdict.

**Why not count them as stop hits.** Closing them at the blocked price would
measure a different rule (a stop with no guard), which is not what the
pre-registered metric or the live setting is. If the count is large, the
right response is a separate, pre-registered question about the guard, not a
change to this read. The bias the count exposes: the guard holds all arms
alike on the same row, so it mostly hits entries where every arm's stop is
crossed at once (a gap). An arm whose stop would have fired earlier on the
way down is not blocked. A count concentrated in one arm's pairs is the case
to read with care.

## Adoption (Stage 3)

When the frozen read recommends an arm, the paper pipeline adopts it
automatically (plan `.claude/rule_study_promotion_implementation_plan.md`):
`PAPER_PIPELINE_ATR_STOP_MULTIPLE` is set to that arm's multiple (2.0 or 3.5).

- **What runs.** `scripts/rule_study_promotion.py`, on the daily
  rule-evidence timer right after the report (`execution/rule_study_promotion.py`).
  It reads only the frozen read; a pending or progress report never acts.
- **Which change.** Only the read's `recommended_arm`, and only when its
  verdict is ADOPT. No fallback to another arm: one change per study read. The
  change is derived from the registry (the arm's one difference from the
  control) and written as that arm's registered value.
- **Where it is written.** The runtime-flags store, through
  `runtime_flags_writer.write_override` (validated, atomic, audited); the daemon
  picks it up on its next wake. Only six paper-only keys can ever be written
  (`PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`, `..._MAX_POSITIONS_PER_SECTOR`,
  `..._MAX_RUNUP_20D`, `..._ATR_STOP_MULTIPLE`, `..._REGIME_MIN_SIZE_MULTIPLIER`,
  `..._REGIME_VETO_ENABLED`); never `PAPER_TRADING`, `ADVISORY_ONLY`, a
  Robinhood, queue-mode, notional-cap or credential key.
  *(Note, 2026-11-29: the allowlist is now seven keys; S6 added `PAPER_PIPELINE_FLAT_PROBE_SIZING` in kevinmarko/Stockpy#1548. The registered text above is left as written.)*
- **When it refuses or waits.** The live value no longer equals the control
  arm's (`live_changed`), the rest of an entry study's control baseline has
  changed since (`baseline_changed`), the key is pinned by a shell export
  (`env_pinned`), or the key is a control setting of another study that is
  still collecting or whose own adoption is still pending (`deferred`, retried
  daily; an alert when it starts, then every 5 runs or 7 days while it lasts).
- **Expiry.** A frozen ADOPT read is applied only within 30 ET sessions of its
  `today_et`. After that it is `expired` (one alert) and never applied
  automatically: the evidence is too old to act on unattended, so decide by
  hand. A read with no usable date is refused.
- **Audit, alert, rollback.** Each decision is a row in `rule_study_promotions`
  with the value before and after and the frozen file's SHA-256; an applied or
  refused change sends a push alert. `python scripts/rule_study_promotion.py
  --status` lists them; `--rollback <id>` restores the previous value (refused
  if someone changed it since). `RULE_STUDY_AUTO_ADOPT_ENABLED=false` makes it
  report only.
- **It changes no verdict.** Adoption reads the decision rule above; it adds no
  test and no peek. After an adoption the study pauses (live ≠ arm A); a new
  study, pre-registered in its own document, starts from the adopted value.
- **What an automatic change means.** No typed confirmation; it takes effect
  at the daemon's next wake and applies to every later main_pipeline paper
  trade; those trades feed the production Kelly ledger and the paper track-record count.
  Positions opened or closed under it stay after a rollback, and a rollback
  does not re-arm the study. Live may still differ from the shadow where the
  shadow had no constraint (cash, the probe and portfolio gross caps, the risk
  gate's heat check). Adoptions are one factor at a time: a combination with
  another study's adopted rule was never measured (the alert says so).
- **S2 waits for S3.** Every S3 arm shares the live 2.5×ATR stop, so an S2
  adoption would pause S3 mid-study. It is deferred until S3's read is frozen
  and S3's own adoption is settled.
- **It re-prices every open stop at once.** The live stop applies the current
  multiple to every open main_pipeline position. Adopting 2.0 closes, on the
  next cycle, positions already 2.0–2.5 ATR below entry, at prices past the new
  stop; adopting 3.5 loosens every open stop. The shadow's legs never had that
  transition.
- **Entry-side knock-on, unmeasured.** A tighter stop also triggers the stop
  re-entry cooldown more often and frees sector-cap slots sooner (a looser one
  the reverse). The exit-only shadow follows live entries, so it models
  neither.

Shown in the webapp: Strategy Report Card → Rule testing (read-only).

## Amendments

- **2026-11-25, extended-hours sessions (operator; from the deploy of
  extended-hours paper trading PR-2).** main_pipeline now also trades the
  pre-market (04:00–09:30 ET) and after-hours (16:00–20:00 ET; 13:00–17:00 on
  NYSE half days) paper sessions, and the shadow ledger is evaluated in those
  sessions too, so an after-hours main entry gets its legs in its own session
  instead of being lost as `late_open`. In an extended session every arm's
  open leg is evaluated (signal exit, then its ATR stop) and closed at the
  BID of the same shared quote book the live orders use
  (`execution/extended_quotes.py`); a leg whose symbol has no usable bid is
  held that cycle, as the live exit is. No read point, arm, metric or
  threshold changes; the exit session is recorded with each live close
  (`exit_context_json["exit_session"]`).
- **2026-11-25, guard-blocked stops recorded (backlog F3).** The shadow
  ledger now records, on the leg, the cycles in which the bad-price guard
  blocked an ATR stop that would otherwise have fired, and the report
  discloses the count (`guard_blocked_per_arm`). Exits, arms, the primary
  metric, the planned n and the read point are unchanged. See "Guard-blocked
  stops" and `docs/known_issues/s2_stop_guard_unrecorded_2026_11.md`.
- **2026-11-25, thin-name stops in extended hours (operator: "fix the
  after-hours stop gap for thin names").** Live (main_pipeline) now judges
  an extended-hours ATR stop on a held name without a fill-usable bid on a
  detection-only stop-check bid (same session, at most 2 h old, at most
  500 bps wide) and sends it only with a fresh fill-usable bid taken at
  submission; exits may fill against a spread up to 300 bps (was 75), at the
  bid. In the shadow ledger every arm's open leg is priced with that same
  300 bps exit cap, and a leg on a name live sold this way is priced at live's
  submission bid (`sent_bids`), for every arm alike. The shadow does NOT use
  the stop-check bid itself: a virtual exit still needs a fill-usable price,
  so on a name live did not sell, a tighter arm whose stop the stop-check bid
  would have crossed holds until a usable bid exists (disclosed asymmetry:
  live can fetch one fresh quote at submission, a shadow leg cannot). Arms,
  the primary metric, the planned n and the read point are unchanged.
- **2026-11-25, old-quote stop exits (operator: "Allow old-quote exits").**
  Live's triggered extended-hours ATR stop now fills against the session's
  standing quote when no fresher one exists (at most 2 h old, at most
  300 bps wide, at its bid), so live sells thin names after hours where it
  used to hold. The shadow follows: a leg on a name live sold this way is
  priced at live's bid (`sent_bids`) for every arm alike. A leg with no
  fill-usable bid on a name live did not hold or did not try to sell is
  judged on the same standing quote (`ExtendedQuoteBook.peek_stop_exit`): its
  ATR stop may close it at that bid, so a tighter or looser arm exits on the
  quote live would have used (signal exits still need a fill-usable bid; a
  name live held with its exit not sent stays held for every arm). The read
  can split closes by `exit_session`. Arms, the primary metric, the planned
  n and the read point are unchanged.
- **2026-11-29, the hard-stop cohort is cut at the hard stop (operator decision).** Operator
  decision 2026-11-29: at the hard stop the cohort is the entries made at or before the hard-stop
  instant, 00:00 ET on the hard-stop date; later ones are excluded and disclosed
  (`post_stop_entries_excluded`), as S4/S6 (kevinmarko/Stockpy#1552). The registered text above is
  left as written; "If that comes first, read what exists" is read as what exists *at the hard
  stop*.
  - The hard-stop instant is 00:00 ET on 2027-05-25 (`execution/rule_studies.py::hard_stop_instant`,
    the first day the read's `weeks_elapsed >= hard_stop_weeks`). At the hard stop the cohort is the
    first 100 entries whose `source_entry_ts` is at or before it. Before this, a read still pending
    past the stop (agreement or a verdict unavailable) could fill a cohort the stop left short with
    later entries and turn UNDERPOWERED into a measured verdict.
  - Past the hard stop the report adds `cohort_entries`, `hard_stop_at`,
    `post_stop_entries_excluded` and `post_stop_note`, and the CLI prints a "Hard stop at …" line.
    `entries` stays the count of every entry with legs, and the shadow agreement still checks every
    entry's A-shadow against live (it validates the mechanism, as in the S4/S6 reads).
  - The planned read point (100 entries with 25 divergent pairs per arm, all made before the stop)
    is unchanged. Before the hard stop the report is byte-identical to the uncut one.
  - Collection is unchanged: the shadow keeps opening legs after the hard stop until the read
    freezes; those legs are collected but never read.
- **2026-12-01, note (FMP outage fallback for paper fills; not an amendment of the shadow study).** From the
  deploy of the `fmp-outage-yahoo-fills` change, a regular-hours paper fill whose FMP `/quote` call FAILS with
  an outage (HTTP 429, a usage-limit body, 5xx, transport error, an open FMP cooldown; never a bad key, an
  out-of-plan endpoint or a bad symbol) may be priced at Yahoo's latest 1-minute trade instead of being
  rejected (`PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`, default on). The freshness rule is FMP's: at most
  `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` old and printed today since the 09:30 ET open. Such a fill is tagged
  `quote_source: "yahoo_fmp_unavailable"` in `paper_orders.fill_context_json` and `fill_price_source` in the
  entry/exit context; every other regular fill now carries `quote_source` too (`fmp_quote`,
  `bid_ask_fallback`, `yfinance_stale_fallback`). Extended-hours fills stay FMP-only. Shadow legs inherit the
  main entry's `source_entry_price` (the paper fill price), so both arms of a pair share it and the paired
  comparison is unaffected by the entry's source. Reads: the primary read includes every fill, as before.
  Every read ALSO reports a by-closed-trade read that excludes trades with any Yahoo-priced leg. Gap: from
  2026-11-30 ~12:27 ET (FMP data-usage limit) until the deploy, regular-hours paper orders were rejected ("FMP
  quote failed"). Rejected entries are a gap shared by all arms. Rejected EXITS are not arm-neutral: arms that
  carry stops were affected differently from arms that do not, so exits delayed in that window are disclosed
  in the read rather than treated as an arm effect. For S2 specifically: live main_pipeline exits in that
  window were rejected, so live-vs-shadow agreement for exits in the window is not a mechanism check. Yahoo's
  last trade and FMP's `/quote` can differ by a few bps (a small source effect, measurable through the tag),
  and a Yahoo-priced fill's cost model prices an unknown market cap at the mid_cap tier when the FMP profile
  is also unavailable (net-of-cost returns slightly lower than an FMP-priced fill of a large cap). Unchanged:
  the arms, metric, read point, decision rule, hard stop and the shadow read. Nothing above is edited by this
  note.
- 2026-12-28 (**three input fixes in live scoring; disclosure only, no S2 outcome was looked at**):
  - *What changed in live scoring.* (1) A foreign company's earnings and book value per share are now in the currency
    of its price, or unavailable; before, they were in the home currency, so `graham_value` saw a US-listed
    foreign company as far too cheap (`docs/known_issues/foreign_company_per_share_currency_2026_12.md`).
    (2) `macro_regime` recognises "Consumer Defensive" as staples. (3) `multifactor` now has 60-day volatility
    for stocks with 62 to 252 days of history; before it was blank. Volatility is ranked across all names, so every
    name's low-volatility part can move a little. 6-month return is filled in for the same stocks (from 128 days),
    but only trade-quality models read it, and none is deployed.
  - *What it means here.* The mix of main_pipeline entries can shift from the deploy on. Every arm of an entry shares
    that entry, so the paired comparison is unaffected.
  - *Unchanged.* The arms, metric, read point, decision rule, hard stop and the shadow read.
