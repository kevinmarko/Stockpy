# S6: Kelly lower-bound sizing against a flat probe weight

Status: **REGISTERED 2026-11-27 (operator sign-off; no data had been read).** Queued 2nd behind S2 and S3.
**QUEUED** (queue position 2 of 3: S4, then S6, then S5; see "Queue" below).
Template and rules: [README.md](README.md).

## Question

Does sizing each main_pipeline paper entry by the Kelly lower-bound weight
earn more dollars per entry than sizing every entry at the flat probe weight?

How main_pipeline sizes a paper BUY today: the aggregate Kelly weight is the
bootstrap 5th-percentile Kelly over allowlisted model trades entered on or
after `KELLY_SAMPLE_START_DATE`
(`sizing/kelly.py::aggregate_kelly_lower_bound`, used through
`StrategyEngine._calculate_kelly_sizing`). A BUY whose Kelly Target is 0 buys
the probe weight, `PAPER_PIPELINE_PROBE_WEIGHT` (a paper floor while
`PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY` is on). A positive Kelly Target
always wins. So the live weight is Kelly where it is positive, else the probe.

## Evidence source

The rule-study shadow ledger (`rule_shadow_legs`, `execution/rule_shadow.py`),
paired shadow legs on the same entries. No paper capital. This study **never
writes to `transactions_store` and never enters Kelly's own sample**: its
legs are shadow rows, and Kelly reads only the allowlisted model trades of
the `trades` ledger.

## Arms

| Arm | Weight on each entry | Role |
|-----|----------------------|------|
| A | the live weight as sized and logged (`effective_weight`: Kelly where positive, else the probe) | control: the live rule |
| B | the flat probe weight, `PAPER_PIPELINE_PROBE_WEIGHT`, read at the entry | flat sizing |

The one thing that differs is the weight. The entries, entry prices and exits
are identical in both arms: both legs are the same shadow leg, the entry at
main_pipeline's real fill price and the shared exit loop (signal exit, then the
live ATR stop). Each leg records its weight when it opens: arm A's from the
entry-decision log (`effective_weight`, with `kelly_target` as the raw Kelly
Target), arm B's from the live probe setting at that moment.

While `PAPER_PIPELINE_PROBE_WEIGHT` is 0 (the field default, `settings.py`),
arm B has no weight and the study opens no legs. The live deployment sets it
above 0; the sign-off note records the value in force.

## Primary metric

Sizing does not change a leg's per-share return r_i. So a return-based metric
would show no difference at all. The metric is therefore dollars.

Per entry i: **d_i = 100,000 × (w_B,i − w_A,i) × r_i**, in dollars, where w is
the weight (fraction of equity), r_i is the leg's net return after the paper
cost model, and 100,000 is a fixed reference equity (a scale, not the paper
account's equity). So d is the extra net dollar P&L, per $100k of equity, from
sizing the entry flat rather than by the live weight. Positive means the flat
probe earned more.

**What it can show.** Whether the weights the live rule gives (Kelly where
positive) are correlated with outcomes: more weight on entries that did well
and less on ones that did badly makes d negative (Kelly helps); the reverse
makes d positive. It answers "per entry, in dollars, which sizing earned more".

**What it cannot show.**

- **Risk.** A larger weight earns or loses more dollars. The metric has no risk
  adjustment, so it can reward an arm for simply taking more risk. The
  decision rule's comparability guard limits this, but does not remove it.
- **Portfolio effects.** The gross cap, cash and heat limits, compounding, and
  drawdown. A shadow leg has no capital constraint (as S2).
- **Kelly's purpose.** Kelly sizing aims at long-run growth and ruin
  avoidance. A short sample of entries cannot judge that.
- **Entries where the weights match.** If Kelly is 0 and the probe is used,
  w_A = w_B and d_i = 0. Only entries with a positive Kelly Target diverge.

Secondary, exploratory only: mean weight per arm, the divergent share, and d
per unit of total weight.

## Unit of analysis and inference

- **Unit:** one main_pipeline entry, paired across arms.
- **Cohort:** the first 100 entries by entry date after activation.
- **Zeros:** every entry with w_A = w_B has d = 0, probably most of them. No
  normality assumption.
- **Clustering and test:** the mean of d with a sign-flip (wild cluster)
  bootstrap over entry ISO weeks, 10,000 draws, seeded. One-sided (one arm),
  alpha = 0.05.

## Minimum n, with the power math

Neither the divergent share nor the weight gap is measured in the outcomes. The
weights are known before outcomes exist, so a pre-read replay over the
entry-decision log's `kelly_target` and `effective_weight` columns can estimate
both from weights alone. It reads no return and is never the verdict.

- Assume the weight gap |w_B − w_A| is about 0.01 (1% of equity) on divergent
  entries: the probe is capped at 0.05 by its setting, and a Kelly lower-bound
  weight is small at this sample size.
- Per-entry return sd about 7.9%. On a divergent entry, d has sd about
  100,000 × 0.01 × 0.079 = $79.
- Assume 30% of entries diverge (Kelly Target above 0). Then sigma_d is about
  sqrt(0.30) × 79 = $43.
- One-sided alpha = 0.05 and 80% power: n = (1.645 + 0.84)² × (sigma_d / delta)²
  = 6.18 × (43 / delta)².
  - delta = $20 per entry: n = 29.
  - delta = $10 per entry: n = 114.
- **Planned n: 100 entries, with at least 25 divergent pairs.** The minimum
  detectable effect at 100 is about $10.7 per entry per $100k.
- Pace: about 4.4 entries a week, so about 23 weeks.
- **Queued study:** this assumes collection starts at activation.

## One fixed-horizon read

- **Read point:** the first cycle after entry 100 has opened its legs, every
  leg has closed or been marked, and there are at least 25 divergent pairs.
- **Hard stop:** 26 weeks after activation. A cohort short of 100 entries or
  25 divergent pairs is UNDERPOWERED.
- **Before the read point,** `scripts/rule_study_report.py` prints progress
  only: entries, legs, divergent count, weeks. No d and no verdict.
- **The read is frozen** on first run at or after the read point, in
  `OUTPUT_DIR/rule_studies/s6_sizing_read.json`.
- No safety stop: nothing trades.

## Decision rule

Recommend the flat probe weight (arm B) only if all hold:

1. The one-sided 95% lower bound of mean d is > 0.
2. **Comparability guard:** arm B's total weight over the cohort is at most
   1.25 × arm A's. A larger B could win on dollars by risking more. If the
   guard fails, the verdict is NOT_COMPARABLE and nothing is recommended.
3. Arm B's 5th-percentile entry dollar result is no worse than A's.

Otherwise keep the live sizing (Kelly lower bound, probe floor). A one-sided
result in the other direction (flat worse than Kelly) is "keep", and no
action.

**Adoption.** Paper only. An automatic adoption may change **only a
`PAPER_PIPELINE_*` paper sizing key**, added to
`execution/rule_study_promotion.py::ALLOWED_KEYS` by the code PR, with the
audit and rollback the other six keys have. It never changes the Robinhood or
advisory sizing, `MAX_POSITION_WEIGHT`, a `DANGEROUS_KEYS` key, real money,
queue mode or credentials. The advisory path and the Robinhood queue keep
Kelly. A paper change still reaches the Kelly ledger and the paper track
record (the trade returns do not change with weight, but the entries'
dollar P&L does).

## What counts as inconclusive

- KEEP: the rule is not met.
- UNDERPOWERED: the hard stop came short of n or of 25 divergent pairs.
- NOT_COMPARABLE: the guard in rule 2 failed.
- SHADOW_INVALID: arm A's exits do not match the real closes at 90% agreement.

Each keeps the live sizing. A new study with a different flat weight is a
separate registration, never a re-read.

## Honest data gaps and threats to validity

- **The probe weight is in the registry's control.** If
  `PAPER_PIPELINE_PROBE_WEIGHT` changes during the study, arm B's weight
  changes. The study pauses on a change (like a control mismatch) and legs
  opened under another value stay with their weight, noted in the read.
- **Kelly will change too.** As main_pipeline closes trades, the Kelly lower
  bound moves, and the share of entries with a positive Kelly Target may rise
  or fall during the study. Arm A's weight is what was logged at each entry,
  so that is measured, not assumed.
- **A short sample says little about growth.** The study measures dollars per
  entry. It cannot tell whether Kelly would win over years.
- **Shadow vs real fills and exit disclosures** are as in S2.
- **Never the Kelly sample.** No trade this study opens is ever written to
  `transactions_store`.

## Queue

`execution/rule_studies.py::MAX_ACTIVE_STUDIES = 2`, and S2 and S3 are both
active, so S6 is **queued, in position 2**, and the cap is not raised. Queue
order is S4, then S6, then S5.

- S6 is second because it depends on no other study.
- S4 is first (extended-hours entries are a behavior whose value is
  unmeasured). S5 is last (its control is what S2 may change).

A queued study becomes active automatically when an active study's read
freezes (the code is a later PR). Its clocks and the power math above count
from activation.

## Dated notes

- 2026-11-27: proposed and queued. No data read. Awaiting operator sign-off;
  on sign-off, add a dated note here with the probe weight in force.
- 2026-11-27, later: the values in force on the operator's machine when this was proposed
  (read from the live settings, before any S6 data exists): `PAPER_PIPELINE_PROBE_WEIGHT` =
  0.01 and `PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY` = true. With the floor on, arm A's live
  weight is never below the probe, so A and B differ only on entries where Kelly sizes above
  0.01; the divergent-entry assumption above is about those entries. The sign-off note still
  records the values in force at activation.
- 2026-11-27: **signed off by the operator** ("Sign off all four"), before any S6 data was read. Registered as written above; nothing above is edited by this note. Collection starts when the study activates (a slot under `MAX_ACTIVE_STUDIES` frees); the activation code is a later PR.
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
  `.claude/study_automation_d2_s6_implementation_plan.md`, approved by the operator 2026-11-28; no S6
  data read, and none exists: the study is still queued). This is an amendment note recording how the
  text above is implemented; the registered design is unchanged (100 entries, at least 25 divergent
  pairs, 26 weeks, the metric d_i = 100,000 × (w_B − w_A) × r_i, the decision rule, the 1.25
  comparability guard, alpha 0.05).
  - **D1 operator answer 2, as built:** S6 never pauses on `PAPER_PIPELINE_ATR_STOP_MULTIPLE` and never
    blocks S2's adoption of it (its promotion control keys are `PAPER_PIPELINE_PROBE_WEIGHT` only).
    Both legs of an entry stop at the LIVE multiple each cycle, and each leg records the multiple it
    opened under.
  - **Operator answers (2026-11-28):** (1) Arm B's weight is the probe as live applies it: the probe
    weight × min(`Regime_Multiplier`, 1), withheld (B = 0, the reason recorded) on the Dual Momentum
    safe asset, a regime multiplier or meta-label composite <= 0, or unmeasured vol; so w_A = w_B on
    every entry the probe or its floor sized. (2) The pause basis is the probe weight in force at
    activation (the activation record's `controls_in_force`), not a pinned 0.01. (3) The study freezes
    as UNDERPOWERED as soon as the complete 100-entry cohort has fewer than 25 divergent pairs, decided
    from the weights alone, never from returns. (4) The adoption key is a new paper-only
    `PAPER_PIPELINE_FLAT_PROBE_SIZING` (bool, default False, in the promotion allowlist, with the audit
    and `--rollback`), built in D2 S6 PR 2. (5) The sizing path is disclosed, exploratory only, through
    a nullable log-only `entry_decisions.sizing_path` column (it touched no column-schema parity test,
    so it is built), alongside the `sizing_source` counts.
  - **Readings:** (1) Arm B is the probe as live applies it (answer 1). (2) Early UNDERPOWERED as in
    answer 3. (3) **Correction:** the 2026-11-27 note's "arm A's live weight is never below the probe"
    is wrong for the code: a positive Kelly Target always wins live, even one below the probe. So a
    divergent entry is one with a Kelly Target > 0 that differs from probe × regime, in either
    direction. The design is unchanged. (4) With fewer than 30 model trades since
    `KELLY_SAMPLE_START_DATE`, a positive Kelly Target comes from the vol-target ramp, not the
    bootstrap lower bound; arm A is still the logged live weight, as registered, and the path is
    disclosed (answer 5). (5) Both legs use the real qty, so they have the same return; r_i is arm A's
    leg return, and a B return that differs is counted. (6) The study pauses on a probe-weight change
    against the activation value, on a probe of 0 and on the decision log being off; the floor flag
    and the ATR multiple are recorded and never paused on. (7) The guard's total weight is over all 100
    cohort entries' recorded weights (outcome-free); the usable-pair totals are reported too. (8) The
    read point is checked on the first daily report run; marks follow the S3/S4 rule. (9) The
    bootstrap seed is **20261127**. (10) `kelly_better` is only a sub-label of KEEP, from the mirrored
    bound. (11) The cohort counts entries with legs; skipped entries go in the coverage line.
  - **Collection code (D2 S6 PR 1):** the `sizing` kind, the `rule_shadow_sizing` table and the
    `entry_decisions.sizing_path` column exist; each entry gets its two legs only in the cycle that
    entered it (a later cycle is `late_open`). The study stays `collection_not_built` until D2 S6 PR 2
    adds the read and switches the kind on.
- 2026-11-28, later: **read, adoption key, switch-on (study automation D2 S6 PR 2)**, before
  activation (no S6 data read, and none exists). Nothing above is edited by this note.
  - **Built and activatable.** The `sizing` kind is in `SUPPORTED_KINDS` and this study's definition is
    `STUDY_QUEUE[1].definition` (the plan's table: 100 entries, 25 divergent, 26 weeks, agreement 0.90 on
    10 comparable closes, alpha 0.05, 10,000 draws, seed 20261127, reference equity 100,000, weight
    ratio 1.25). It activates automatically behind S4 (strict order) when a slot frees; its activation
    record holds the probe weight and the floor flag in force (`controls_in_force`).
  - **The read** (`execution/rule_study_read.py::_build_sizing_report`, printed by
    `scripts/rule_study_report.py`): the cohort is the first 100 `rule_shadow_sizing` rows by entry time;
    a dropped pair still counts toward the 100 and is counted by reason (`weight_unreadable`,
    `missing_leg`, `row_lost`, `mark_gap`, `unpriced`). Before the read point only the entries, legs
    per arm, the divergent count (|w_B − w_A| > 1e-9, weights only), weeks elapsed and the read point
    are shown. The read point is the 100th entry or the hard stop. A complete cohort with fewer than 25
    divergent entries, or the hard stop short of 100 / 25, is UNDERPOWERED from the weights alone
    (answer 3; it freezes even with the agreement unavailable and reads no return). Otherwise every
    cohort leg must be closed or marked at a stored close later than its entry (the S3/S4 rule), else
    the read pends. d_i = 100,000 × (w_B − w_A) × r_i, clustered by the ET ISO week of the entry, read
    with the seeded sign-flip lower bound. Verdicts in order: SHADOW_INVALID, UNDERPOWERED, pending
    (agreement unavailable), NOT_COMPARABLE (Σw_B > 1.25 × Σw_A over the cohort's recorded weights),
    ADOPT (lower bound > 0 and B's 5th-percentile dollar outcome no worse than A's), KEEP
    (`kelly_better` when the mirrored bound on −d is > 0). Exploratory, at the read only: mean weight
    per arm, the divergent share, d per unit of total weight, entries per probe setting, pairs opened
    under different multiples, `sizing_source` and sizing-path counts, B's withholding reasons, entry
    snapshot weight mismatches and the coverage line. The read is frozen once in
    `OUTPUT_DIR/rule_studies/s6_sizing_read.json`, and is stale if `kind`, `reference_equity` or
    `max_weight_ratio` changes.
  - **The adoption key** (answer 4): `PAPER_PIPELINE_FLAT_PROBE_SIZING` (bool, default False, the
    control). When True, every main_pipeline paper BUY the live path would size (a positive Kelly
    Target, or one the probe applies to) is sized at the probe as live applies it
    (`execution/paper_probe.py::probe_weight_for_row` at `PAPER_PIPELINE_PROBE_WEIGHT`: scaled by
    min(regime multiplier, 1), withheld on Dual Momentum, the meta-label or unmeasured vol), under the
    probe's `MAX_PORTFOLIO_GROSS` budget; a BUY whose probe cannot run that cycle (probe weight 0, an
    unknown closed-trade count, no equity) is skipped as `flat_probe_unavailable`, never sized at Kelly.
    The decision row and the entry snapshot log `sizing_source = flat_probe`. The advisory path and the
    Robinhood queue never read it. This study's ADOPT writes it through `rule_study_promotion` (the
    seventh allowlisted key) with an audit row, an alert and `--rollback`, only while the live probe
    weight and floor flag still equal the values at activation (`baseline_changed` otherwise) and never
    while S3 is unsettled (the key is one of S3's control keys).
  - **The key is a `DANGEROUS_KEYS` member (operator decision, 2026-11-29: keep it there).** The
    Adoption paragraph above says an adoption "never changes ... a `DANGEROUS_KEYS` key". Every
    existing promotion key (the caps, the run-up cap, the ATR multiple, the paper regime floor and
    veto) is a `DANGEROUS_KEYS` member, as is `PAPER_PIPELINE_PROBE_WEIGHT`, under
    `settings_keysets.py`'s rule that a paper key changing which trades reach the Kelly ledger needs a
    typed confirmation in a settings editor (pinned for the probe weight by
    `tests/test_settings_keysets.py`). This key is classified the same way, so the editor still asks
    for typed confirmation. **Reading (operator, 2026-11-29):** the registration's phrase means the
    real-money and live-execution `DANGEROUS_KEYS` (`ROBINHOOD_EXECUTION_MODE`, `PAPER_TRADING` /
    `ADVISORY_ONLY`, notional caps, queue mode) and credentials, which the promotion's own allowlist
    can never write; a paper-only `PAPER_PIPELINE_*` key in `rule_study_promotion.ALLOWED_KEYS` is
    what the paragraph itself allows. The design is unchanged.
- 2026-11-29: **the hard-stop cohort and a flat-probe pause (batch review 11)**, before activation (no
  S6 data read). Nothing above is edited by this note.
  - **The cohort at the hard stop is the entries made by then.** "UNDERPOWERED: the hard stop came short
    of n or of 25 divergent pairs" is read as a count at the hard stop. The read now cuts the cohort at
    the hard-stop instant, 00:00 ET on start date + 26 weeks (`execution/rule_studies.py::hard_stop_instant`,
    the day the read's `weeks_elapsed >= hard_stop_weeks` turns the read point on): an entry after it never
    enters the cohort, so a read run late cannot complete a cohort the hard stop left short (and measure
    it on returns), nor wait on a post-stop entry's marks. Excluded entries are disclosed as
    `post_stop_entries_excluded` (with `hard_stop_at`); a cohort of 100 reached before the hard stop is
    unchanged. The coverage line counts up to the day before the hard-stop date. From the hard-stop
    instant the shadow opens no new S6 legs (`summary["hard_stopped"]`); open legs still exit.
  - **Paused while `PAPER_PIPELINE_FLAT_PROBE_SIZING` is on.** With the adoption key on, every new paper
    entry logs `sizing_source = flat_probe`, so there is no Kelly-sized arm A to pair; the shadow skipped
    each one as `sizing_source_unavailable` while the study still showed as active. `pause_reason` now
    returns `flat_probe_sizing_on` (checked after the existing checks), shown on the study card and the
    queue like the other pause reasons. An ADOPT freezes the read before it writes the key, so this only
    fires when the key is turned on by hand mid-collection.

- 2026-11-30: **started concurrently (operator decision; nothing above is edited by this note).** The operator
  raised `MAX_ACTIVE_STUDIES` from 2 to 5 and started S4, S6 and S5 now, alongside S2 and S3. This supersedes the
  Queue section's cap sentence ("`MAX_ACTIVE_STUDIES = 2` ... queued, in position 2"), "S5 is last (its control is
  what S2 may change)" and "becomes active automatically when an active study's read freezes": S6 activates on the
  next daily queue run, with S4 and S5. Its power math, alpha, read points and hard stop are unchanged (shadow legs
  use no capital).
  - **Overlap with S3, disclosed (operator Q3: disclosure only, no new pause).** S3 is still collecting and nothing
    defers it. If S3 adopts a regime-floor arm (D or E, `PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER`) mid-collection,
    the regime multiplier on the live weight shifts for the rest of S6's sample. S6 neither pauses on nor
    baseline-checks that key. The A and B legs of one entry still share the same entry and the same regime
    multiplier (pairs stay within-entry), but arm weights before and after the change are not comparable, and a
    cap or veto adoption by S3 would also cut S6's entry rate and make UNDERPOWERED at the hard stop likelier. Treat a
    mid-sample S3 adoption as a disclosed limitation of the read, not a defect. The 2026-11-30 audit did not trace how
    S6's arm B weight uses the floor, so the regime-floor effect is likely, not confirmed.
- 2026-12-01: **note only (FMP outage fallback for paper fills).** From the deploy of the
  `fmp-outage-yahoo-fills` change, a regular-hours paper fill whose FMP `/quote` call FAILS with an outage
  (HTTP 429, a usage-limit body, 5xx, transport error, an open FMP cooldown; never a bad key, an out-of-plan
  endpoint or a bad symbol) may be priced at Yahoo's latest 1-minute trade instead of being rejected
  (`PAPER_FILL_FMP_OUTAGE_YAHOO_FALLBACK_ENABLED`, default on). The freshness rule is FMP's: at most
  `PAPER_FILL_MAX_QUOTE_AGE_SECONDS` old and printed today since the 09:30 ET open. Such a fill is tagged
  `quote_source: "yahoo_fmp_unavailable"` in `paper_orders.fill_context_json` and `fill_price_source` in the
  entry/exit context; every other regular fill now carries `quote_source` too (`fmp_quote`,
  `bid_ask_fallback`, `yfinance_stale_fallback`). Extended-hours fills stay FMP-only. Shadow legs inherit
  `source_entry_price` (the main entry's paper fill price), shared by every arm, so the within-entry
  comparison is unaffected by the entry's source. Reads: the primary read includes every fill, as before.
  Every read ALSO reports a by-closed-trade read that excludes trades with any Yahoo-priced leg. Gap: from
  2026-11-30 ~12:27 ET (FMP data-usage limit) until the deploy, regular-hours paper orders were rejected ("FMP
  quote failed"). Rejected entries are a gap shared by all arms. Rejected EXITS are not arm-neutral: arms that
  carry stops were affected differently from arms that do not, so exits delayed in that window are disclosed
  in the read rather than treated as an arm effect. Yahoo's last trade and FMP's `/quote` can differ by a few
  bps (a small source effect, measurable through the tag), and a Yahoo-priced fill's cost model prices an
  unknown market cap at the mid_cap tier when the FMP profile is also unavailable (net-of-cost returns
  slightly lower than an FMP-priced fill of a large cap). Unchanged: S6's arms, metric, read point, hard stop
  and decision rule. Nothing above is edited by this note.
- 2026-12-28 (**a bug fix in the live sizing arm A records; no S6 outcome was looked at**):
  - *What changed.* The Kelly lower bound was too low when the Kelly sample held about three losing trades or fewer
    (0 with one or two in 30), because a bootstrap resample without a loss scored 0. It now scores Kelly's no-loss limit
    (`docs/known_issues/kelly_lower_bound_rare_losses_2026_12.md`). Samples whose resamples all hold a loss give the
    same number as before.
  - *What it means here.* Arm A's weight is whatever was logged at the entry, so entries already collected keep the
    weight they had, and entries after the deploy carry the corrected one. This is the "Kelly will change too" case
    above. If the Kelly sample is in the affected state, more entries diverge from arm B; otherwise the change is nil or negligible.
  - *Unchanged.* Both arms, the metric, the planned n and divergent-pair minimum, the read point, the hard stop and
    the decision rule. The read discloses the deploy date of this fix. Nothing above is edited by this note.
- 2026-12-28 (**three input fixes in live scoring; disclosure only, no S6 outcome was looked at**):
  - *What changed in live scoring.* (1) A foreign company's earnings and book value per share are now in the currency
    of its price, or unavailable; before, they were in the home currency, so `graham_value` saw a US-listed
    foreign company as far too cheap (`docs/known_issues/foreign_company_per_share_currency_2026_12.md`).
    (2) `macro_regime` recognises "Consumer Defensive" as staples. (3) `multifactor` now has 60-day volatility
    for stocks with 62 to 252 days of history; before it was blank. Volatility is ranked across all names, so every
    name's low-volatility part can move a little. 6-month return is filled in for the same stocks (from 128 days),
    but only trade-quality models read it, and none is deployed.
  - *What it means here.* The mix of entries can shift from the deploy on. Both arms size the same entries.
  - *Unchanged.* Both arms, the metric, the planned n, the read point, the hard stop and the decision rule.
