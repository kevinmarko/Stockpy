/**
 * helpContent.ts — the webapp's in-app education store.
 * ====================================================
 *
 * A curated TypeScript port of the core of the Streamlit Command Center's
 * `gui/help_content.py` (`TAB_HELP` + `GLOSSARY`), scoped to the PWA's core
 * screens. Rendered by `<TabGuide tabKey=… />` as a dismissible "How this works"
 * panel.
 *
 * Content is authored (not machine-generated). Every glossary entry that
 * quotes a deployability-gate or sizing threshold (PBO, DSR, net Sharpe, Max
 * Drawdown, the stress-gate limit, the Kelly cap) is a FUNCTION over the live
 * `Thresholds` fetched from `GET /thresholds` (`help/thresholds.ts`), never a
 * hard-coded literal — mirroring `gui/help_content.py`'s own rule ("Never
 * hard-code numeric thresholds here"). Every other entry is static prose. A
 * function entry degrades to "—" per number (via `fmtNum`/`fmtPct`'s existing
 * null-handling) if thresholds haven't loaded yet or the fetch failed — never
 * a guessed value.
 */
import { fmtNum, fmtPct, fmtUsd } from "../format";
import type { Thresholds } from "../api/types";

export interface TabHelp {
  /** Short screen title shown in the panel header. */
  title: string;
  /** One-paragraph plain-English explanation of what the screen is for. */
  description: string;
  /** Glossary keys (into GLOSSARY) surfaced as expandable term chips. */
  keyConcepts: string[];
}

/** A glossary definition: static prose, or a live-threshold template. */
export type GlossaryValue = string | ((t: Thresholds | null) => string);

/** One-line note the Forecasts screen shows beside its side-by-side
 *  price-return / total-return scores (operator decision 2026-11-25: show
 *  both conventions). Same text as the "price vs total return" glossary entry. */
export const FORECAST_CONVENTION_NOTE =
  "Price return scores a forecast against the plain share price, which drops by the dividend on each ex-date; total return (incl. dividends) adds the dividends back. Monte Carlo forecasts the raw price (its drift has the dividend yield taken out), so on dividend payers it looks low, and its band looks too narrow, on total return. Skill weights and the naive gate use total return.";

/** term key (lower-case) → plain-English definition. */
export const GLOSSARY: Record<string, GlossaryValue> = {
  "live trade proposal":
    "A real, unfilled order an MCP tool proposed against your live brokerage account. It sits in `pending_approval` until a human explicitly approves or rejects it here — this screen is the ONLY way to act on one; there is no MCP-callable approve/reject, so a proposal can never be filled without an operator looking at it first.",
  expectancy:
    "The average return per closed trade, as a percentage of what the trade put at risk (win rate times average win, minus loss rate times average loss). Positive means the strategy earned on average per trade. It is shown as '—' until the strategy has the minimum number of closed trades the Paper outcomes panel states.",
  "excess vs control":
    "A module sleeve's expectancy minus the random-entry control sleeve's. The control trades the same way with no signal, so a module only shows skill if this is clearly positive; near zero or negative means the module did no better than chance in paper.",
  "minimum sample (min-n)":
    "The fewest closed trades a statistic needs before it is shown. The Paper outcomes panel prints the live thresholds (one for win rate and expectancy, a larger one for the Sharpe proxy and rank IC). Below them the cell reads '—' and hovering shows why, instead of a number that would mostly be noise.",
  "read point":
    "The moment a rule study has gathered the planned number of entries and enough divergent pairs (or hit its hard stop). Until then the study only shows progress; reaching it does not show results by itself, because the read must first be frozen.",
  "shadow leg":
    "A virtual, never-traded copy of a position that follows one arm of a rule study (for example a different ATR stop multiple). Shadow legs use no orders and no capital and never count toward the paper track record; they exist so arms can be compared on the same entries.",
  "a-shadow agreement":
    "How often the control arm's shadow leg closes the same way the real paper trade did. It checks the shadow replay is faithful before any arm is compared against it. Below the study's pre-registered minimum, the study is marked shadow-invalid and no arm can be adopted.",
  "divergent pair":
    "A treatment-arm leg and its control-arm leg on the same entry that exited differently, so they differ in outcome. Pairs that behaved identically carry no information about the rule; the study needs a minimum number of divergent pairs before it can be read.",
  "sign-flip lower bound":
    "A one-sided lower confidence bound on the mean paired difference (arm minus control), from randomly flipping the signs of the pair differences. If the bound is above zero the arm beat the control by more than chance would explain at the study's pre-registered level.",
  "two-way clustered se":
    "A standard error that allows for correlation within the same symbol and within the same date at once, which plain standard errors ignore. It is wider, and more honest, when entries cluster on a few symbols or days. When it cannot be computed the panel says so instead of showing a number.",
  "frozen read":
    "The single, final analysis of a study, written once to a file by the daily rule-evidence report and never recomputed. Results are shown only from the frozen read, so the data cannot be looked at repeatedly until a flattering answer appears.",
  "paper broker":
    "A simulated trading environment that tracks mock cash and positions without risking real money, allowing strategies to be tested against real-time market data.",
  "paper sessions":
    // The session hours are fixed US-exchange calendar constants, not tunables (so literals are fine here):
    // pre-market 04:00-09:30 ET, regular 09:30-16:00 ET, after-hours 16:00-20:00 ET; on half days the
    // regular session ends 13:00 and after-hours runs 13:00-17:00 ET.
    "The paper account now trades in three sessions: pre-market (04:00-09:30 ET), regular (09:30-16:00 ET) and after-hours (16:00-20:00 ET; on half days the close is 13:00 and after-hours runs 13:00-17:00 ET). Every paper order, fill and position records the session it happened in; one recorded as 'unknown' was not captured, never assumed regular. Real money and the Robinhood queue stay regular-hours only: extended-hours trading happens on paper alone.",
  "extended-hours fills": (t) =>
    `Outside regular hours a paper order must be a LIMIT order, and it fills against the real bid/ask, not the last price: a buy fills at the ask and a sell at the bid, and the limit buffer (how far the limit price may sit beyond the quote) is ${fmtNum(t?.paper_ext_limit_buffer_bps, 1)} bps (exits use a separate limit buffer of ${fmtNum(t?.paper_ext_exit_limit_buffer_bps, 1)} bps). An entry is skipped, with an ext_* reason you can read on the screen, when the bid/ask spread is wider than ${fmtNum(t?.paper_ext_max_spread_bps, 1)} bps or the quote is older than ${fmtNum(t?.paper_ext_max_quote_age_seconds, 0)} seconds. Extended-hours fills count toward the paper track record and the Kelly sizing sample, exactly like regular-hours fills.`,
  "paper account size": (t) =>
    `The paper account starts from ${fmtUsd(t?.fmp_paper_starting_cash)}. The strategy sleeves hold their own budgets inside it: ${fmtUsd(t?.forward_test_sleeve_cash)} per forward-test sleeve, ${fmtUsd(t?.module_sleeve_cash)} per signal-module sleeve and ${fmtUsd(t?.rule_arm_sleeve_cash)} per rule-arm sleeve. A value the server did not report shows '—'.`,
  "sample size and eta":
    // 28 days and 5 entries are fixed algorithm constants of shared/study_sample_eta.py (not tunables), so
    // literals are fine here; each study's planned n is read from its registration and shown on the table.
    "For each study and arm, the Sample size table shows how many units count toward the study so far (entries for S2, observed sessions for S3), the planned n from the pre-registration, the progress between them, and the date the planned n would be reached at the rate seen over the last 28 days. With fewer than 5 units in that window, or none (a stalled study), the date reads 'unavailable' with the reason instead of a guess. An S3 arm has no planned n of its own: every arm reads at the study's planned sessions. The table shows counts only: no effect, p-value or arm comparison appears before the planned n.",
  "guard-blocked stops":
    // 0.5 is the fixed STOP_MIN_PRICE_RATIO algorithm constant of execution/paper_entry_rules.py (not a tunable).
    "The paper ATR stop has a bad-price guard: when the price is below half the entry price it treats the quote as an unadjusted split or a bad print and does not stop. The S2 arm table's Guard-blocked column counts, per arm, the legs whose stop would have fired but the guard held (for a treatment arm, in brackets, the cohort pairs touched). These legs are not stop hits and are not dropped: they stay in the comparison with their real later outcome, exactly as the live position is held. It is a disclosure, so it is shown before the read; a count concentrated in one arm is the case to read with care.",
  "rule study queue":
    "The Rule tests screen runs only a few pre-registered studies at once (the 'max' on the queue panel), so the rest wait in a registered order. A study holds a slot from activation until its read is frozen and its promotion has nothing left to do; a study with an unreadable, stale or orphaned activation record also holds a slot and collects nothing. Each queued row says why it is waiting, in plain words: behind an earlier study, waiting for another study's read, waiting for a free slot, or its collection is not built yet. The panel is read-only; the daily rule-evidence job activates a study, never this screen. An unreadable queue is reported as unavailable, never shown as empty.",
  "m1 module sleeves":
    "M1 asks one question: does each signal module's paper sleeve beat the seeded random control? Until its read is frozen the panel shows only progress (qualifying trips per sleeve toward the planned n, weeks elapsed, when the read is due), never a mean, a difference or a p-value. While M1 collects, every other module-sleeve figure on the Experiments screen covers only trips entered on or before the shown cutoff, data already seen when M1 was registered, so later results stay blinded. Once frozen, each module shows its verdict from the frozen file: beats the control, no edge detected, or underpowered.",
  "readable on":
    "The date a paper test can first be judged. For a rule study it is the read point's projected date (the latest it can be read is its hard stop); for a lab study it is the next fidelity or edge read still to come, which move together if the group's backtest read is late or its clock is restarted; for M1 it is the control's read day. A dash means no date can be given yet, or every read is already saved, and the reason is shown beside it. A date that has arrived with no saved read says so: the nightly job saves it after that day's close. A date is when the read can happen, not a promise of a result: until the pre-registered read is frozen only counts and status are shown, never an outcome.",
  "no peeking":
    "Each pre-registered study decides its read in advance and its results stay hidden until then, so the study cannot be steered by early numbers. On the Scoreboard, rule-study, lab, options, agent and forecast rows therefore show counts and status only for paper trading (realized P&L reads '—' with the reason). A lab row's backtest result is shown once it is final, because it was read once by its registered rule and is never run again; only its two luck checks can still move, as other studies of its family are read. A verdict appears only from a frozen read (the saved reads shown on a row), and module-sleeve P&L stays hidden until M1's read is frozen.",
  "saved read":
    "The nightly job works out each registered paper read once, on its date, saves it and never recomputes it. The Scoreboard shows that saved file. A lab study has two: the 3-month read asks only whether each live sleeve behaved like its own backtest replay (same holdings, small tracking error, trading cost and leftover cash as expected), and the 12-month read compares the idea with its control and says adopt (a proposal only), drop or inconclusive (it runs 12 more months). The agent study gets one verdict, with a second look if the first is inconclusive; the options study saves numbers with no verdict. No saved read changes anything that trades, and a saved file that cannot be read says 'Unreadable', never a result.",
  "backtest result (lab)":
    "The finished historical test of a paper-lab study. 'Passed' needs every check: the idea and its control each clear the quality gate, the idea beats its control by a gap that chance alone would rarely give, that still holds after counting how many ideas were tried (Holm), and it beats 90% of random strategies. 'Not passed' means at least one check failed; the study files call this inconclusive, so the idea is not proven, which is not the same as disproven. 'Waiting on a check' means nothing failed but a luck check is not measured or not final yet. 'No answer' means the finished test could not measure the gap or the quality gate, and it is never run again. Each study's own pass mark for beating its control is printed in its checks; some studies registered a stricter one. A pass is not proof: the test uses companies that exist today, which flatters the past (survivorship bias; for L4 the gap itself is flattered too), and a study that also trades on paper still has to be confirmed there.",
  "s3 re-base":
    "The S3 entry-rule study was restarted ('re-based') at the instant shown on the Rule tests screen. Arm A is now the no-caps control, and every other arm changes exactly one rule versus A (the arm table lists each difference). Legs, decisions and capacity rows from before that instant ran under the old arm definitions, so they are excluded from the read, and sleeve entries from before it were sold with the close reason 'Voided (pre-re-base arm)'. The excluded count is shown on the banner; when it cannot be counted it reads 'unavailable', never 0. Which arm is ahead stays hidden until the frozen read, as before.",
  "tiered cost model":
    "A fee estimation model that applies different slippage and commission rates based on trade size and asset liquidity, rather than a flat fixed rate.",
  "slippage":
    "The difference between the expected price of a trade and the actual price at which it executes, simulated to reflect real-world execution costs.",
  "advisory only":
    "The platform recommends; you decide. It is in advisory mode by default — no order is ever sent to a broker automatically. Every action signal and size is informational.",
  "action signal":
    "The system's recommendation for each ticker: STRONG BUY, BUY, HOLD, RISK REDUCE, or AVOID. Purely informational — act on your own judgment.",
  "watch only":
    "What Stockpy shows instead of BUY when it can't back the call up. 'Watch only: not proven' means its own finished paper trades don't show an edge once luck is allowed for, or there are too few of them to tell. 'Watch only: sized at 0%' means the edge is there but this cycle's risk checks give the call no size. High-conviction alerts don't fire for either.",
  "advice scorecard":
    "The record of Stockpy's own advice. Every BUY, SELL and HOLD is saved the day it's made, then checked against SPY 5, 20 and 60 trading days later. A BUY is right when the stock beat SPY, a SELL when it did worse, a HOLD when nothing was missed. Repeat calls on one stock count once per window. Under 30 separate calls or 10 separate periods it reads 'not enough data yet'.",
  conviction:
    "A score between 0 and 1 for how confident the system is in a recommendation. A conviction of 0.80 is NOT a promise of an 80% win rate — it reflects certainty, which the Calibration screen lets you verify empirically.",
  calibration:
    "A reliability check: 'when the system says conviction 0.80, does it actually win 80% of the time?' The reliability diagram compares stated conviction to the realized win rate per bin.",
  "buy range":
    "The technical zone where purchasing the asset is considered favorable, below which momentum may be failing, and above which it is overextended. Computed by the strategy engine from support/resistance, ATR and Chandelier exit levels; informational (orders are not priced from it).",
  "sell/stop range":
    "The zone to take profits, paired with a hard stop-loss level. Computed by the strategy engine from ATR and Chandelier exit levels; informational (orders are not priced from it).",
  "reliability diagram":
    "The chart on the Calibration screen. Points on the diagonal are perfectly calibrated; above the line = underconfident, below = overconfident. Bins with too little data read 'insufficient', never a fabricated win rate.",
  "kelly target": (t) =>
    `The suggested fraction of your capital for one position, from the fractional (half-) Kelly formula using your real trade history, capped at ${fmtPct(t?.kelly_cap, 0, { fromFraction: true })} and then by a per-name advisory ceiling. 0.14 means 'up to 14% of capital' — still advisory only. The final number is 'post-regime': the pre-regime Kelly figure gets multiplied by the HMM regime multiplier and the meta-label composite before the cap is applied — see 'regime multiplier' and 'meta-label composite' for the breakdown.`,
  "regime multiplier":
    "A 0-1 multiplier on Kelly Target driven by the HMM's risk-on probability — it shrinks suggested position size in a bearish regime and defaults to 1.0 (no effect) when the HMM hasn't run. It carries zero directional score of its own; it only adjusts sizing.",
  "meta-label composite":
    "The geometric mean of every active signal module's confidence that a signal is correct (P(signal correct)), multiplied into Kelly Target alongside the regime multiplier. A value of exactly 1.0 for every symbol is expected, not a bug, until real MetaLabelers are trained and registered — it's the honest 'no-op' default. A hard 0.0 means a registered MetaLabeler gated the signal below the platform's minimum confidence.",
  "edge ratio":
    "Post-trade quality: how far a trade ran in your favor (MFE) versus against you (MAE). An edge ratio ≥ 1 means favorable excursion dominated adverse excursion.",
  "mfe / mae":
    "Maximum Favorable Excursion and Maximum Adverse Excursion — the best and worst unrealized moves during a trade's life. Together they measure trade quality independent of the final exit.",
  "fifo round-trip":
    "How your closed trades are reconstructed from raw Robinhood filled orders: each sell is matched against your OLDEST still-open buy lot (first in, first out), producing one closed trade per matched slice. A sell that exceeds your open lots (a short sale, or a buy older than what was fetched) has the unmatched excess dropped, never invented as a zero-cost trade.",
  "realized p&l":
    "Profit or loss actually locked in by closing a position — as opposed to unrealized P&L, which reflects a position you still hold. Computed as (exit price − entry price) × shares for each closed round-trip, then summed.",
  "win rate":
    "The fraction of your closed trades that were profitable. Shown as '—' rather than 0% when you have zero closed trades — there's no rate to report yet, not a 0% rate.",
  "profit factor":
    "Gross profit divided by the absolute value of gross loss across your closed trades. Above 1 means your winners outweighed your losers in dollar terms. Shown as '—' (not a fabricated number) when you have no losing trades — the ratio is undefined, not infinite.",
  deployable: (t) =>
    `An honesty badge. A strategy is 'deployable' only if it clears every validation gate — PBO < ${fmtNum(t?.pbo_max, 1)}, DSR > ${fmtNum(t?.dsr_min, 2)}, net-of-cost Sharpe > ${fmtNum(t?.net_sharpe_min, 1)}, Max Drawdown < ${fmtPct(t?.max_drawdown_max, 0, { fromFraction: true })}. A strategy that fails any gate reads 'not deployable', never softened.`,
  pbo: (t) =>
    `Probability of Backtest Overfitting — how likely a backtest's edge is luck rather than real, via Combinatorial Purged Cross-Validation. Lower is better; must be < ${fmtNum(t?.pbo_max, 1)} (${fmtNum(t?.pbo_max, 1)} is coin-flip) to deploy.`,
  dsr: (t) =>
    `Deflated Sharpe Ratio — the Sharpe adjusted for how many parameter combinations were tried, since testing many inflates the best in-sample Sharpe by chance. Must be > ${fmtNum(t?.dsr_min, 2)} to deploy.`,
  "sharpe ratio": (t) =>
    `Average return divided by the standard deviation of returns — risk-adjusted performance. Deployment requires a net-of-costs Sharpe > ${fmtNum(t?.net_sharpe_min, 1)}.`,
  "max drawdown": (t) =>
    `The largest peak-to-trough drop in the equity curve, as a fraction of peak equity. Must be < ${fmtPct(t?.max_drawdown_max, 0, { fromFraction: true })} for standard strategies; options-selling strategies must also stay < ${fmtPct(t?.stress_max_drawdown, 0, { fromFraction: true })} in every dated shock window (2008, 2018, 2020, 2024).`,
  "signal weight":
    "How much each signal module contributes to the final composite score: total = sum of (module_score × weight) across active modules. Weights are tunable in the Strategy Matrix.",
  "dynamic signal weights": (t) =>
    `A read-only view of how the signal weights would adjust on their own. Each module's base weight is multiplied by a factor built from two kinds of evidence: its latest validation gate verdict (a weak prior, fading as live evidence builds) and its live information coefficient (IC: the rank correlation between its raw score and the return that followed, over a rolling window of ${fmtNum(t?.dynamic_weights_ic_window_days, 0)} days at a ${fmtNum(t?.dynamic_weights_ic_horizon_days, 0)}-day horizon). The multiplier never goes below ${fmtNum(t?.dynamic_weights_min_multiplier, 2)}, and exceeds 1 only when a module's live IC is both mature and positive. Mode 'shadow' computes and records proposed weights every cycle but scores still use the base weights; 'on' applies them; 'off' does nothing. The operator, not this screen, sets the mode. Values the engine could not measure show '—', never 0. The gate prior is not point-in-time, and the replay validation covers only part of the module list; the panel lists those limits.`,
  "signal driver weight":
    "The mean absolute contribution (score × weight) a signal module carries, averaged across every currently-tracked symbol — a quick 'which signals matter most right now' view. This is a linear, configured-weight breakdown, not SHAP or a machine-learned feature-importance measure: it uses the exact same fixed weights as 'signal weight' above, and captures no interaction effects between modules. A module with no data for a symbol this cycle is left out of that symbol's average entirely, never counted as a zero.",
  multifactor:
    "A cross-sectional blend of Value, Quality, Low-Volatility, and Size z-scores into one composite, ranking each name against the rest of the universe.",
  "today's radar":
    "A signal-based discovery feed: the symbols in your tracked universe with the highest Multifactor Composite right now, each with a one-sentence, server-generated reason built only from real computed numbers. Additive to the Symbol Screener's attribute-based search (sector, market cap, price) — this answers 'what is the model paying attention to today,' not 'find me a name matching these filters.' A symbol excluded from the feed simply has no computed composite this cycle, not a fabricated placeholder.",
  "cross-sectional momentum":
    "Ranks the universe by 12-1 month return (12-month lookback, skipping the most recent month to avoid reversal bias). Top-half names score positive. Based on Jegadeesh-Titman (1993).",
  "hmm regime":
    "A Hidden Markov Model's probability (0-1) that the market is in a risk-on regime. It multiplies the Kelly Target, so bearish readings shrink suggested sizes; when it can't run it defaults to 1.0 (no effect).",
  forecast:
    "A multi-horizon, probabilistic price projection — never a guarantee. An input that can't be computed shows '—', never a fabricated number.",
  "naive gate": (t) =>
    `A check on each model before its forecast is blended: a model is admitted only if, on matured outcomes in the recent skill window (its length is shown on the Forecasts screen), its median log error is at least ${fmtPct(t?.forecast_gate_min_improvement, 1, { fromFraction: true })} lower than that of the naive 'price stays flat' forecast, on at least ${fmtNum(t?.forecast_gate_min_obs, 0)} non-overlapping outcomes (forecasts at least one horizon apart, so at the 10-day horizon each new outcome takes 10 trading days and a young ledger keeps the gate shut)${t?.forecast_gate_max_p != null && t.forecast_gate_max_p < 1 ? `, and only if a model with no skill would look that good at most ${fmtPct(t.forecast_gate_max_p, 0, { fromFraction: true })} of the time` : ""}. If no model qualifies, the naive forecast is published (the 'naive' badge). When the gate is off it runs in shadow: its decisions are recorded but the plain blend is published. The Forecasts screen shows which mode is live.`,
  "price vs total return": FORECAST_CONVENTION_NOTE,
  "skill vs naive":
    "How a model's past forecasts compare with the naive forecast (today's price, unchanged) on the same days: the median absolute log error of each (0.02 is about 2%), the share of days the model was closer, a sign-test p-value (a small p means the win/loss split is unlikely to be luck) and how often it called the direction right. Only matured outcomes count; a model with no scored days shows the reason instead of a number.",
  "forecast z":
    "A planned measure (forecasting rebuild F5): the forecast's predicted move (its log return from today's price) divided by E, the published model's typical miss (median absolute log error over its n matured forecasts). A large |z| means the forecast moves more than the model usually misses by. It is not measured yet, so the Forecasts screen shows z, E and n as 'unavailable' with the reason, never as 0.",
  "garch vol":
    "A GJR-GARCH volatility estimate that weights recent bad days more than good ones (the leverage effect) — more accurate than a plain moving standard deviation. It's the primary vol input for position sizing.",
  "brinson-fachler":
    "Attribution that splits benchmark out-/under-performance into Allocation (right sectors?), Selection (right stocks within a sector?), and Interaction (the combined effect).",
  "execution mode":
    "The Robinhood order queue's posture (shown as the 'Robinhood: <mode>' chip; distinct from the 'Broker: <mode>' chip, which is the in-app paper-broker execution mode): 'off' builds nothing, 'review' builds a dry-run queue for you to confirm, 'live' still requires the same per-trade human confirmation before any order reaches the broker — no mode ever places an order automatically.",
  "kill switch":
    "A global, file-based safety switch. While active, the execution queue adds no new orders. Pausing does not stop the pipeline schedule — cycles keep running, they just produce no actionable output.",
  "notional cap": (t) => {
    const cap = t?.robinhood_max_notional_per_order;
    const rendered = cap != null && cap > 0 ? fmtUsd(cap) : "not configured";
    return `The hard per-order USD ceiling the execution queue enforces before an intent is marked placeable: ${rendered}. An intent above the cap is blocked, never silently resized.`;
  },
  "opportunity scan": (t) =>
    `A Robinhood broker scan run by the agentic-discovery skill in Claude Code (started by you or a scheduled task; this app never runs one), cross-referenced against this platform's own advisory engine. Results are capped at ${fmtNum(t?.agentic_max_candidates, 0)} candidates regardless of how many the scan matches; a candidate with no computed action shows '—', never a guessed one.`,
  // Whether it is on is shown live on the Discovery section itself; the order of
  // removal is a fixed rule of pilots/discovery_watchlist_sync.py, hence literal.
  "discovery auto-watch": (t) =>
    `A setting that, while on, makes a full pipeline cycle add the names in a new scan to watchlist.txt, whatever their action (rating-dropped names excepted). It removes only names it added: after ${fmtNum(t?.discovery_auto_watch_sell_days, 0)} NYSE trading day(s) in a row at SELL, or sooner when the rating auto-drop excluded a name last read as SELL. At the limit of ${fmtNum(t?.discovery_auto_watch_max_active, 0)} active names, a new name only replaces an added one rated the same or worse (worst to best: SELL, unscored, HOLD, BUY; oldest first within a rating, longest SELL run first), and is otherwise skipped. It never removes a line it did not add, a name you claimed with Watch, a held or paper-held name, or anything while holdings are unknown. Turning the setting off stops both adding and removing; names already added stay. The Discovery section shows its current state.`,
  "correlation cluster":
    // 30% concentration flag is a local frontend constant (Attribution.tsx's
    // HEAVY_CONCENTRATION_THRESHOLD), not a Thresholds API field.
    "A group of your holdings that move together, from realized return correlation — not sector labels. A cluster making up more than 30% of book value is flagged as a hidden-concentration risk even if it looks diversified by sector.",
  "risk gate":
    // Sahm/VIX/HY-OAS trigger levels are fixed constants in the macro kill-switch
    // check, not Thresholds API fields — same documented-literal precedent as above.
    "The pre-trade check that vetoes a new BUY when the macro regime looks dangerous (Sahm Rule ≥ 0.5, VIX > 30, or HY OAS > 6%). Mission Control's block log lists every order it actually stopped, and why. Operators can switch it off for hybrid mode, in which technical signals run without the macro override.",
  "prompt registry":
    "Version control for every AI-facing instruction the platform sends to an LLM. Pinning a version freezes it against future auto-updates; a pin only changes what the AI is TOLD, never what the platform is PERMITTED to do — order submission, the advisory quarantine, the risk gate, and the kill switch are enforced in Python regardless of registry content.",
  "circuit breaker":
    // The 24h dedup window is a documented literal default (gui/circuit_breakers.py
    // ::collect_circuit_breaker_trips's `window` parameter), not a Thresholds API
    // field — same "documented literal" precedent as "half-life" above.
    "The kill switch plus every risk-gate block, merged into one severity-classified view: CRITICAL (halts everything, e.g. the kill switch or a daily loss limit) or WARNING (a single order blocked). Deduped to the most recent trip per breaker within a rolling 24h window so a chatty block log doesn't bury the signal — an unresolved trip stays visible until a newer one for that same breaker supersedes it.",
  "skill decay":
    "How much a symbol's pooled forecast skill (inverse-RMSE, all models combined) has changed between an older baseline half of the lookback window and the most recent half. Positive means skill is degrading — recent forecasts have been less accurate than the baseline; negative means it improved. Shown as 'insufficient history' rather than a fabricated number when either half has too few completed, actualized forecasts to trust its RMSE.",
  "mc band coverage":
    "Whether the platform's own published Monte Carlo forecast band (the 5th-95th percentile spread across simulated price paths) is actually well-calibrated: the empirical percentage of the time the real price landed inside that band, against its advertised (nominal) coverage — typically 90%. Paired with an interval score (in dollars, lower = tighter/better) measuring how narrow the band was for the coverage it delivered — a genuinely narrower relative, not the same thing as CRPS. Both read 'insufficient history' rather than a fabricated figure when there aren't yet enough resolved forecasts to measure.",
  "orchestrator daemon":
    "The always-on background process that keeps the platform's heavy engines warm between cycles instead of paying full startup cost on every run. Its own internal timer can run cycles on a schedule independent of a manual trigger from the Pipeline screen.",
  "sizing cap":
    "A durable log of every time the platform's automatic position-sizing guardrails shrank a trade below what the raw signal called for. The 'Constraint' column names which limit did it — kelly_cap (the per-position Kelly ceiling), vol_target_leverage, max_position_weight, portfolio_gross (the whole-book exposure cap), or escalation (a symbol capped by its own ceiling for several cycles running gets derated further, shown as escalation:<ceiling>, and stays derated while that ceiling still binds). This is capacity management, not a sign anything is wrong: a symbol showing up here often is being sized smaller than its signal alone would suggest, on purpose.",
  "symbol rating":
    // SYMBOL_RATING_AUTO_DROP_ENABLED / SYMBOL_RATING_DROP_THRESHOLD_CYCLES
    // are settings.py fields, not Thresholds API fields (GET /thresholds
    // doesn't surface them) -- same "documented literal" precedent as
    // "half-life"/"circuit breaker" above.
    "Every tracked symbol gets a GOOD/BAD rating from the platform's scoring engine each cycle. After enough consecutive BAD-rated cycles (5 by default), a symbol CAN be automatically excluded from tracking and buying — but this auto-drop behavior is off by default, and even when it's on, it never applies to anything you currently hold. An excluded symbol shows an 'Excluded' badge on Tracked Universe; 'Re-include' immediately undoes the exclusion by hand.",
  "analyst note":
    "An on-demand Claude-written narrative for one symbol — a one-sentence headline, a why-now catalyst paragraph, 1-3 key-risk bullets, and an invalidation condition that would void the thesis. Grounded in the platform's own deterministic numbers, never inventing new ones, and only generated when you click Generate — nothing here runs automatically.",
  "chart-pattern read":
    "An on-demand Gemini Vision interpretation of a symbol's recent price chart — a pattern label (e.g. 'ascending triangle'), qualitative support/resistance levels, and a short narrative. Advisory only; it never feeds back into the deterministic pipeline, and the chart image itself can render even when the AI read fails.",
  "research brief":
    "An on-demand grounded research summary (Opal) synthesized from real retrieved news, earnings, and macro context for one symbol — thesis context, catalysts, risk factors, and recent developments. Qualitative only by construction: no price target or score is ever fabricated, and a list is left empty rather than filled with an invented item.",
  "semantic similarity":
    "How closely a target stock's business description matches a candidate sector's description, via a local sentence-embedding model (SBERT) and cosine similarity — a number from -1 (opposite) to 1 (identical meaning), NOT keyword overlap. Unavailable ('—') when either description is missing or no embedding backend is configured.",
  "sector heat factor":
    // A DIFFERENT construct from the platform's other "Sector Heat Factor"
    // dashboard column (GDELT news-volume smoothing) -- see
    // docs/signals/sector_heat_factor.md's "Two features, one name" section
    // for the full disambiguation. This entry describes the Sector
    // Selection screen's own SHF specifically.
    "A Gaussian response to how much news + investor-forum volume a candidate sector is seeing, normalized against every OTHER candidate sector over a trailing 22-trading-day window — not a raw volume count. When investor-forum (StockTwits) volume has never been observed, this degrades honestly to news-volume-only, flagged 'Investor-forum volume unavailable' rather than showing a fabricated number.",
  "sector correlation coefficient":
    "Semantic Related Sector Selection's ranking score: cosine similarity × Sector Heat Factor. Sectors are ranked by this number and the top N are selected as the most relevant related sectors for a target stock. '—' whenever either input side is unavailable — never computed from a partial or guessed value.",
  "sentiment score":
    "A -1 to 1 read of financial-news/social sentiment for a symbol, from FinBERT (or a keyword-lexicon fallback) scored headlines. Positive means bullish tone, negative bearish. Blank ('—') whenever the sourcing agent is unavailable for that request, never guessed.",
  "sentiment intensity":
    "0.1 to 1: how emotionally extreme or high-volume the sourced news/social commentary is right now, independent of its direction (sentiment score).",
  "credibility score":
    "0.1 to 1: a filter for 'rumor mill' spikes — low credibility means the sentiment reading is likely noise rather than a durable signal.",
  "volatility persistence":
    "A GJR-GARCH measure of how long a volatility shock takes to decay back toward baseline for a symbol. Computed independently from price history, not from the sentiment agent — it stays populated even when the sentiment agent itself is unavailable.",
  "earnings catalyst":
    "How close a symbol is to its next scheduled earnings print, and whether that proximity is currently dampening its live news-sentiment score. Fully zeroed out inside the pre-earnings blackout window (the read is considered too unreliable to use at all), halved in the days just before that window and again for about a day after the print (the reaction is still settling), and full-strength otherwise — including when no earnings date is currently scheduled.",
  "finbert classification":
    "The 3-class (positive / neutral / negative) sentiment read a headline gets from FinBERT, a language model tuned on financial text — falling back to a simple keyword lexicon when the model isn't available. The probability bar shown next to a headline is this classification, not a single collapsed score.",
  "news provider":
    "Which live source actually supplied a symbol's scored headlines this request — a primary provider with a fallback behind it. Shown honestly as unset when neither is configured, rather than showing an empty feed with no explanation.",
  // The three entries below back the Settings screen's Data Auto-Refresh
  // card. Deliberately written with ZERO numeric literals: the interval,
  // floors, and defaults they describe are user-set local device
  // preferences (localStorage), not values sourced from GET /thresholds --
  // quoting a current number here would describe something that can drift
  // out from under the text with no update mechanism to catch it. Covered
  // by helpContent.test.ts's "contains no digit" assertion.
  "auto-refresh":
    "A master switch, off by default, that lets each screen reload its own data in the background on a timer you control, plus a toggle for each data category and a shared refresh interval. Polling pauses automatically while this browser tab is in the background, and — if you turn that option on — while the market is closed, so nothing refreshes uselessly off-hours.",
  "market session":
    "Whether the primary US equity market is open right now, computed locally from the current time against the exchange's trading calendar rather than fetched from the server. Auto-refresh's 'pause when market closed' option reads this to decide whether background polling should pause or keep running.",
  "safety telemetry":
    "A switch separate from the auto-refresh master above, governing only the kill-switch and heartbeat readout in the top bar. It keeps polling on its own schedule even when auto-refresh is turned off or the market is closed — a stale safety reading is treated as a risk here, not as something worth pausing to save a background request.",
  "tracked universe":
    "The core set of symbols the pipeline processes every run, assembled from your holdings and watchlists. These are the symbols that get daily action signals and size recommendations.",
  "forecast-covered":
    "Tracked symbols with enough price history (typically ~2 years) to run the multi-horizon forecasting models (ARIMA, Monte Carlo, Holt-Winters, Prophet). Symbols without enough history still get technical/fundamental analysis, but no price projection.",
  "data coverage":
    "The operational status of a symbol: Full (quotes and fundamentals), Quotes Only, Equity Only, or Uncovered. A symbol missing fundamentals falls back to technical-only evaluation.",
  "explain this ticker":
    "The slide-over drawer opened via the ⓘ button on the Tracked Universe table. It breaks down exactly why a symbol is tracked (is it held? on a watchlist? the fallback sheet?), what its current coverage is, and if it's dropping, how many bad cycles it has accumulated.",
  "symbol screener":
    "Search FMP's full symbol universe by name or ticker, or filter it by sector, industry, market cap, price, beta, or dividend yield — independent of your tracked watchlist.",
  liveness:
    "How and when a settings change takes effect: immediately (live in the running process), on next daemon restart (captured by runtime code or components), no effect (unreferenced setting), or env pinned (overridden by an active shell environment variable).",
  "settings reference":
    "A read-only comprehensive directory and explainer for all platform configuration settings, documenting default values, current values, safety categories, and liveness behavior.",
  "universe coverage":
    "Tracked symbols are every symbol in this report — held positions plus Robinhood/file-backed watchlists. Forecast-covered are the subset with a price forecast recorded recently (the pipeline's forecast-tracking database — not a fixed sector or model list); a symbol can be tracked without one, e.g. if it's new or hasn't had a pipeline cycle run for it yet. Full coverage means a live check — run right now, not read from a cached pipeline artifact — confirmed price quotes, historical bars, and fundamental data are all available for the symbol.",
  "uncovered symbols":
    "Why isn't symbol X covered? A symbol shows as Uncovered, Quotes-only, or Equity-only when the upstream data provider (FMP, with yfinance as the fallback) doesn't have fundamental data or historical bars for it, or the ticker was delisted/renamed.",
  "weekly digest":
    "A periodic 'names worth a look' panel that reuses Today's Radar's ranking rather than a second scoring system. Each pick is tagged with which rule selected it (Personalized, Sector Gap, or Today's Radar) and a confidence tier — a Personalized pick only appears once real view-tracking history exists; otherwise the digest honestly falls back to plain Radar picks rather than pretending to know your habits.",
  svi:
    "Search Volume Index: Google Trends' 0-100 score for how often people searched a term, where 100 is the busiest day inside whatever window Google was asked about. It is relative, not a count of searches, so two downloads of the same term can sit on different scales. That is why this platform stitches windows together instead of trusting any single download.",
  asvi:
    // The 12-week lookback is compute_asvi's fixed default (lookback_weeks=12,
    // shown on screen as the live 'asvi_lookback_days'), a fixed algorithm
    // constant rather than a tunable setting, so the prose may name it.
    "Abnormal Search Volume Index: today's stitched SVI compared with that term's own recent normal, using the log of the value minus the log of the median of the preceding lookback (a fixed 12 weeks, the default of compute_asvi; the screen shows the live length). Above 0 means more attention than usual, below 0 means less. The first several days of a series have no baseline yet and are left blank rather than filled in. Informational only: it is one input to a signal, never a trade instruction.",
  "overlap stitching":
    "Google rescales every download window to its own 0-100, so consecutive windows disagree about the level. Stitching asks each new window to overlap the previous one by a few days, measures how the shared days compare, multiplies the new window by the ratio that makes them agree, and joins them into one long series on a single scale. The seams table on the screen shows that ratio for every join.",
  "applied factor":
    "The multiplier the stitcher actually used to rescale a window at a seam. It is measured against the whole series stitched so far, so it already carries every earlier correction. A value near 1 means the windows barely disagreed; a large or tiny value means Google's scale shifted a lot between those two downloads. Shown as '—' when it could not be computed.",
  "pair factor":
    "A diagnostic, not used in the stitch: the ratio you would get by comparing only two neighbouring raw windows over their shared days. Set it beside the applied factor. If the two differ a lot, the earlier corrections are changing the outcome at that seam. A flagged 'degenerate' seam means the overlap was all zeros or nearly so, so no honest ratio exists and the screen shows '—' instead of inventing one.",
  "partial day":
    "A day that is still in progress. Google reports today's value while searches are still accumulating, so it is biased low and keeps rising. The downloader drops those rows, which means the newest point on the chart is the last COMPLETE day, not today.",
  "sampling noise":
    "Google answers each request from a random sample of its search logs, so asking for the same term and the same day twice can return slightly different numbers, typically a few points apart. A difference of a few points between two downloads is expected, not a bug. Treat small wiggles in ASVI as noise and look for sustained moves.",
  "decision snapshot":
    "A forward-only capture of what the platform knew at the moment a trade was opened — its provenance (manual vs. an automated strategy), conviction, macro regime, and named factors. Only trades opened by a writer that's been wired into this capture show one; a trade with none honestly reports 'unknown' on the Trade Journal, never a guess inferred from its strategy name.",
  "evaluation bridge":
    "A best-effort, non-blocking copy of each closed paper trade into transactions_store, so downstream evaluation tooling built for that older table can see paper trades too. Off by default; a trade that closes while it's off is never retroactively bridged. The Trade Journal's 'Evaluation bridge' figure is measured empirically by matching real rows, never fabricated — a real 0% (measured, bridge never ran) reads differently from a 'nothing to check yet' cold start.",
  // Phase D (operator cockpit): Portfolio risk card, Mission Control data
  // integrity card, Agent tab holdings section.
  "value at risk":
    "Value at Risk (VaR) at 95 % is the one-day loss that only the worst 5 % of past days went beyond. Put simply: on about 19 days out of 20, the day's loss should be smaller than this. It comes from the stored daily returns of the positions you hold now, so it describes the past, not a guarantee, and it says nothing about how bad the bad days get.",
  "expected shortfall":
    "Expected Shortfall (ES), also called CVaR, is the average loss on the days that went past VaR — the 'how bad do the bad days get' number VaR leaves out. It is always at least as large as VaR at the same confidence. A position without enough stored history is left out and listed as not measured, never counted as a zero loss.",
  "point-in-time audit":
    "A check that a fundamentals row (revenue, EPS, ...) was public by the decision date. PASS: the report date is on or before that day, and the row was filed or cached by then. FAIL: the report date is later, so using it would be lookahead. Can't verify (UNVERIFIABLE): there is no cached row, no report date, or only a quarter-end date with nothing showing the numbers were out yet — that is not a pass. \"Newest row\" checks the latest cached row, so a past date can FAIL or be unverifiable simply because newer reports exist; \"Row on that date\" checks the row the platform held on that day, so a FAIL there means data the platform already had was dated later.",
  "agentic holdings":
    "The Agentic account's positions as the rh-* agents last saved them. The daemon folds them into the tracked universe while the file is younger than the age limit shown, and skips any row without a positive quantity, cost basis and price. Older files are still shown here, marked stale.",
};

/** tabKey → help. Keyed by a stable per-screen slug (see each screen's usage). */
export const TAB_HELP: Record<string, TabHelp> = {
  "live-trade-approvals": {
    title: "Live Trade Approvals",
    description:
      "The one place an operator can approve or reject a REAL live-trade proposal an MCP tool has queued against your actual brokerage account. There is no MCP-callable equivalent — this screen IS the human-in-the-loop enforcement surface, not just a convenience view. A proposal expires on its own if nobody acts on it in time.",
    keyConcepts: ["live trade proposal", "advisory only"],
  },
  "rule-tests": {
    title: "Rule Tests",
    description:
      "Pre-registered paper studies of one trading rule each. You see progress only until a study's read is frozen, never which arm is ahead. When a study has been re-based, a banner states the re-base instant, which arm is the control and how many earlier entries were excluded. Entry decisions skipped outside regular hours carry an ext_* reason, shown in plain words with the raw code on hover.",
    keyConcepts: ["frozen read", "rule study queue", "sample size and eta", "guard-blocked stops", "s3 re-base", "extended-hours fills"],
  },
  experiments: {
    title: "Experiments",
    description:
      "Two views of everything the platform is paper-testing. The Leaderboard is one table of every paper sleeve, rule-study arm, shadow leg and lab arm, each against its control. Only the main pipeline row is the paper track record; sleeves, shadow legs and lab arms never count toward it or toward Kelly, and the lab arms trade a separate paper ledger. Closed / needed shows how many trades, entries, days or legs a sleeve has against the minimum its registry states; where no minimum is registered the needed count and the runway show a dash and say why. Click a row for its equity curve against the control, the checklist for whether the edge is real, fill realism and recent trades. The Scoreboard groups the same tests by kind (main pipeline, forward tests, module sleeves, rule studies, paper lab, options, agent and forecast studies): each row says what it tests, its control, its status (collecting, not started, skipped with the latest reason, paused, ready, decided), its closed and open trade counts and the date it becomes readable, beside the setting that switches that kind on. Each lab study also shows its finished backtest: whether it passed, the yearly gap against its control, and each check behind the answer. Paper results of rule-study, lab, options, agent and forecast rows stay hidden, counts and status only, until their pre-registered read is frozen. A lab, options or agent read that has been saved is then shown on its row with its result, its reasons and the details behind it. A section whose source cannot be read says why instead of showing zeros. The Testing health strip at the top says whether the testing machinery itself is running: the last nightly CI run (passed, failed with the failing steps, or deferred because the Mac had no room, which is a warning, never green), the paper track-record count, the paper lab scheduler's last pass (what it froze, held or failed on; never a lab result) and the newest batch review's findings and open count. A grey question mark means the source could not be read, never that all is well, and a dash means the number is unknown, not zero.",
    keyConcepts: ["excess vs control", "minimum sample (min-n)", "shadow leg", "expectancy", "m1 module sleeves", "readable on", "no peeking", "saved read", "backtest result (lab)"],
  },
  diagnostics: {
    title: "Diagnostics bench",
    description:
      "One card per read-only check on whether the numbers can be trusted, in three groups: the track record, the signals and the cost model. Each card states its question, its sample size and its effective sample size, and when it cannot be answered yet it says why and shows the exact command that produces it. A value the check could not measure shows a dash, never a zero. Cards load independently, so one failing check never blanks the rest.",
    keyConcepts: ["expectancy", "excess vs control"],
  },
  "paper-broker": {
    title: "Paper Broker",
    description:
      "A local simulated brokerage for end-to-end execution testing. Orders are executed against real-time market data with simulated slippage. The Trade-quality controls panel shows which pipeline trade-quality rules (entry cap, sector cap, ATR stop, earnings blackout, run-up filter, calibrated regime) are on and switches one off, or back on at its shipped default, with typed confirmation; under an entry rule the S3 study pins it notes the study's control value and whether live matches. Since 2026-11-25 the daily entry cap, the sector cap and the run-up filter ship off, because the S3 study measures each one, and the earnings blackout and the re-entry cooldown after a stop ship off too (entry filters removed); the ATR stop and the calibrated regime stay on. Paper trading also runs in the pre-market and after-hours sessions: each order, fill and position shows its session, and extended-hours orders are LIMIT orders filled at the real bid/ask. Real money and Robinhood stay regular-hours only. The Lab ledger tab shows the paper lab's own, separate paper account: the lab's pre-registered sleeves trade only there, its cash is never shared with the main paper account in either direction, and its trades never count toward the paper track record or Kelly. Its start date, starting cash and per-arm cash are shown from the live settings. It has no manual trade or reset. The Sleeves ledger tab shows the separate paper-sleeves account: from its switch date the forward-test, module and rule-arm sleeves open new positions there, with their own cash, while positions they opened before the switch wind down on the main account. Its switch date, recorded switch time and starting cash come from the live settings; it is read-only. The Portfolio position list shows the main account only (its Buy and Sell trade the main account), and says how many sleeves-ledger positions it leaves out. The Corporate actions tab lists the splits and cash dividends the main paper ledger applied: actions left unapplied (and why) come first, and each action expands to its per-position effects. A missing table (nothing recorded yet) reads differently from a table that exists and is empty. On the Portfolio tab, What the book is really betting on covers the main pipeline positions: how many independent bets they add up to, what the book gains or loses when stocks, Treasury prices or credit fall 1%, its sector shares, which holdings move as a group, and how many recent entries the correlation limit would have stopped if it were working (it gets no price history today, so it stops nothing). It only describes the book; it changes no trade.",
    keyConcepts: ["paper broker", "paper sessions", "extended-hours fills", "paper account size", "tiered cost model", "slippage"],
  },

  trends: {
    title: "Search Attention",
    description:
      "How much people are searching for a ticker on Google, shown step by step so you can check the work. Google only returns short windows, each scaled to its own 0-100, so the platform downloads overlapping windows and stitches them into one series, then turns that into ASVI (attention versus the term's own recent normal). Pick a term to see the raw windows, the seam table that records every rescaling, the stitched chart, the ASVI line and an honesty strip showing how fresh the data is and whether a recompute matches what was stored. The screen only reads data already saved; it never calls Google, and anything unavailable shows '—' or a stated reason, never a made-up number.",
    keyConcepts: [
      "svi",
      "asvi",
      "overlap stitching",
      "applied factor",
      "pair factor",
      "partial day",
      "sampling noise",
    ],
  },
  dashboard: {
    title: "Today",
    description:
      "Your morning check. Needs attention lists what is waiting on you, each with a link to fix it. System health says \"Systems healthy\" only when every part of the machinery was read live and is fine — anything unreadable shows as unknown, never green. Today's decisions counts what you recorded today (UTC). Last cycle, step by step shows one tile per pipeline step of the most recent cycle: ● ran, ▲ failed or timed out (a timed-out step may still be running), – skipped, ○ not reached. \"Ran\" means the step returned, not that it did useful work. The facts under the strip come from the last saved snapshot, which can be older than the cycle. Since you last looked lists what changed (corporate actions, partial fills, stuck exits, rule adoptions, agentic runs) since the time you last pressed Mark all seen, kept only in this browser; a standing row with no time is current state and is never counted as new, and a source that could not be read is named rather than hidden. Paper track record counts closed pipeline paper trades toward the target shown there (scripts/feature_freeze_status.py stays canonical) and adds how independent those trades are (effective N, from clustering by entry session), their holding periods, close reasons, the largest sector share, when the Kelly sample is projected to fill, and open positions whose entry cost was never recorded. Anything that could not be measured shows \"—\" with its reason, never 0. Advisory only: nothing here places an order. Any saved Data App can replace this screen via \"Set as home\"; Today stays at /today.",
    keyConcepts: ["advisory only", "kill switch", "win rate", "realized p&l"],
  },
  pilots: {
    title: "Pilots",
    description:
      "Browse strategy 'Pilots' — the platform's own quant strategies, for research and comparison — and view curated recommendations in Today's Radar and the Weekly Digest. Each Pilot now shows its actual current BUY/SELL/HOLD call per holding, with buy and sell/stop ranges. The honesty badges (Deployable / Not deployable) and the PBO · DSR · Sharpe · Max-DD row show whether a Pilot actually cleared its backtest gates — never a marketing number.",
    keyConcepts: [
      "deployable",
      "pbo",
      "dsr",
      "sharpe ratio",
      "max drawdown",
      "buy range",
      "sell/stop range",
      "today's radar",
      "weekly digest",
    ],
  },
  portfolio: {
    title: "Portfolio",
    description:
      "Your real holdings with unrealized and realized P&L, plus Brinson-Fachler attribution that decomposes performance into allocation, selection, and interaction. Cost basis comes from your brokerage snapshot; prices and indicators from the pipeline — those roles never cross.",
    keyConcepts: ["brinson-fachler", "edge ratio", "advisory only"],
  },
  calibration: {
    title: "Calibration",
    description:
      "The 'did our actual calls work?' honesty surface: every past call scored against SPY, model confidence vs. real outcomes, your decisions vs. the model's baseline, and post-trade excursion quality. Under-populated bins read 'insufficient data' — never a fabricated win rate.",
    keyConcepts: [
      "advice scorecard",
      "watch only",
      "conviction",
      "calibration",
      "reliability diagram",
      "edge ratio",
      "mfe / mae",
    ],
  },
  "strategy-health": {
    title: "Strategy Health",
    description:
      "The statistical-soundness view: each strategy's Deployable verdict against the four validation gates. Options-selling strategies add a tail-scenario stress gate. A failing gate honestly reads 'not deployable' — tap a term below for the exact live threshold.",
    keyConcepts: ["deployable", "pbo", "dsr", "sharpe ratio", "max drawdown"],
  },
  signals: {
    title: "Signal Breakdown",
    description:
      "For one symbol, how each pluggable signal module scored it and how those weighted scores combined into the composite that drives the recommendation. Type or pick a ticker to load it. Below that, a universe-wide 'signal driver weights' panel shows which modules carry the most weight on average across every tracked symbol.",
    keyConcepts: [
      "signal weight",
      "signal driver weight",
      "multifactor",
      "cross-sectional momentum",
      "conviction",
    ],
  },
  forecast: {
    title: "Forecasts",
    description:
      "The pipeline's published 10/30/60/90-day forecasts for every tracked symbol, read from the last run (nothing is refit here), with their Monte Carlo bands and badges when a horizon published the naive forecast or a fallback. Pick a symbol to see what its forecast changed this cycle (score points, the action tier without them, advisory rules, the sell-zone top) and its ledger: skill against the naive 'price stays flat' forecast per model, and what the naive gate admitted or rejected and why. Anything not measured shows '—' or 'unavailable' with the reason, never a fabricated number.",
    keyConcepts: ["forecast", "naive gate", "skill vs naive", "price vs total return", "mc band coverage", "forecast z"],
  },
  sentiment: {
    title: "Sentiment Dynamics",
    description:
      "Live sentiment analysis from financial news and social media for one symbol, driven by the Antigravity Agent, alongside a GJR-GARCH volatility-persistence read, a real scored-headline feed, and an archived sentiment-vs-VIX trend chart. Every value degrades honestly to '—' when the sourcing agent is unavailable — never a guessed number.",
    keyConcepts: [
      "sentiment score",
      "sentiment intensity",
      "credibility score",
      "volatility persistence",
      "earnings catalyst",
      "finbert classification",
      "news provider",
    ],
  },
  "strategy-insights": {
    title: "Strategy Insights",
    description:
      "A per-Pilot deep dive: real holdings coverage, archived news-sentiment coverage for Pilots that weight the news-catalyst signal, and a 'what if I allocated $X' allocation simulator. Every projection is computed fresh per Pilot and per allocation size — never a single reused number across Pilots.",
    keyConcepts: ["deployable", "kelly target", "news provider"],
  },
  "create-data-app": {
    title: "Create Data App",
    description:
      "Name a custom view built from the same real, live widgets Strategy Insights uses, and save it as a working sidebar shortcut — never a decorative form. Saved to this browser's storage (survives a reload, syncs across its other open tabs); if your browser blocks or fills that storage you'll see an honest warning instead of a false 'Saved'.",
    keyConcepts: ["edge ratio"],
  },
  "custom-view": {
    title: "Data App",
    description:
      "An operator-saved custom view. Every widget here is the same live component used elsewhere in the app (Strategy Insights' charts, the platform's grounded chat) — a Data App is a saved combination of those, not a separate implementation.",
    keyConcepts: ["edge ratio"],
  },
  "sector-selection": {
    title: "Sector Selection",
    description:
      "Ranks candidate upstream/downstream industry sectors by how relevant they are to a target stock — combining semantic similarity (SBERT, cosine similarity) with each sector's Sector Heat Factor (recent news + investor-forum volume). The top N ranked sectors are the ones this platform's research treats as most relevant for supplementing a thin single-stock signal. Every field is '—' when it honestly couldn't be computed, never a fabricated number — and a persistent banner explains when investor-forum volume specifically is unavailable.",
    keyConcepts: ["semantic similarity", "sector heat factor", "sector correlation coefficient"],
  },
  agentic: {
    title: "Agentic Trading",
    description:
      "The consolidated command center for the platform's Robinhood-backed loop: the gated dry-run order queue, scan-based candidate discovery, and the decision journal. Every control here is advisory-only or paper-first — placing a real order always requires a separate, human-confirmed step outside this screen.",
    keyConcepts: [
      "advisory only",
      "execution mode",
      "kill switch",
      "notional cap",
      "opportunity scan",
      "discovery auto-watch",
    ],
  },
  activity: {
    title: "Activity",
    description:
      "A chronological feed of the pipeline's own alerts — Info, Warning, and Critical severities — read straight from the structured alert log. An unrecognized severity is shown as-is, never upgraded to a fabricated level.",
    keyConcepts: [],
  },
  compare: {
    title: "Pilot Strategy Comparison",
    description:
      "Pick up to 5 Pilots to overlay their performance curves and compare Sharpe, PBO, DSR, and max drawdown side by side — the same honesty metrics as the Pilots screen, just side by side. Also surfaces the platform's current recommended-stock picks.",
    keyConcepts: ["sharpe ratio", "pbo", "dsr", "max drawdown"],
  },
  models: {
    title: "The models",
    description:
      "The ML model registry behind the platform's forecasts — each model's honest CPCV-validated DSR and PBO, training date, and sample size. A model that fails a gate is shown as not deployable, never loosened to force a green badge.",
    keyConcepts: ["deployable", "dsr", "pbo"],
  },
  "data-explorer": {
    title: "Data explorer",
    description:
      "The platform's recommended-stock picks, plus the raw data layer for any symbol — daily price bars, current fundamentals, and the macro snapshot (VIX, 10y-2y curve, Sahm Rule, HY OAS). Manage which tickers are tracked from Settings.",
    keyConcepts: [],
  },
  "symbol-screener": {
    title: "Symbol screener",
    description:
      "Search FMP's full symbol universe by name or ticker, or filter it by sector, industry, market cap, price, beta, or dividend yield — independent of your tracked watchlist. Send a discovered symbol straight to Paper Broker's Quick Trade.",
    keyConcepts: [],
  },
  "trade-history": {
    title: "Trade history",
    description:
      "Your full, real Robinhood closed-trade ledger — every FIFO round-trip reconstructed from your actual filled orders, paginated and filterable by symbol. Ingested during a device-approval Robinhood login (Settings → Brokers → Refresh, or the daemon's weekday-morning scheduled login when ROBINHOOD_SCHEDULED_LOGIN_ENABLED is on) and persisted durably, so it survives across sessions. Equities only — options and crypto activity aren't covered. This is a read-only record of what already happened; it never feeds position sizing.",
    keyConcepts: ["fifo round-trip", "realized p&l", "win rate", "profit factor", "advisory only"],
  },
  retrospective: {
    title: "Retrospective Journal",
    description:
      "Every closed PAPER trade, composed into a full retrospective: what happened (entry/exit, realized P&L), the real post-trade move recomputed from price history (MFE/MAE/Edge Ratio), and — only when an entry-time decision snapshot was captured — why. The Pattern Insights tab partitions outcomes into strictly separate automated/manual/unrecorded cohorts, always shown separately, never blended into one overall number. Distinct from Trade History (your real Robinhood ledger, equities only): this reads the internal paper-trading ledger across every automated strategy, not just equities.",
    keyConcepts: ["decision snapshot", "evaluation bridge", "conviction", "advisory only"],
  },
  attribution: {
    title: "Portfolio attribution",
    description:
      "Decomposes your book's return versus a benchmark into Allocation, Selection, and Interaction (Brinson-Fachler), plus multifactor exposure (Value/Quality/Low-Vol/Size) and correlation clusters that flag hidden concentration — a cluster over 30% of book value gets called out even if it looks diversified by sector.",
    keyConcepts: ["brinson-fachler", "multifactor", "correlation cluster"],
  },
  commands: {
    title: "Commands",
    description:
      "An autocomplete composer over the platform's full CLI manifest — type or pick a command, resolve its options, then copy the exact string to run in your own terminal or run it here directly (gated behind an operator-enabled flag, off by default). High-stakes commands — the kill switch, a forced broker re-login — require an extra confirmation before they execute. Also hosts the read-only Robinhood execution queue below it.",
    keyConcepts: ["advisory only", "kill switch", "notional cap"],
  },
  observability: {
    title: "Mission Control",
    description:
      "An attention summary up top flags anything that actually needs a look — circuit-breaker trips, risk-gate blocks, a sizing-cap escalation, a stale heartbeat, the macro gate being off — with an honest 'All clear' when nothing does. Below that, always visible: the macro regime gate control (VIX, Sahm Rule, HY OAS, yield curve, HMM risk-on probability, and the toggle that vetoes new BUYs during a bad regime) and portfolio risk/equity history. Everything else — forecast-model skill (portfolio-wide and per-symbol), the circuit-breaker dashboard, the raw risk-gate block log, system telemetry, per-symbol quote latency, the sizing-cap audit trail, heartbeat, strategy P&L, and the log tail — lives in a collapsed 'Background telemetry' section below, expandable on demand.",
    keyConcepts: ["hmm regime", "risk gate", "circuit breaker", "sizing cap", "skill decay", "mc band coverage"],
  },
  pipeline: {
    title: "Pipeline",
    description:
      "The orchestrator daemon's live status and manual run triggers — full pipeline, data-only, or metrics-only — plus run history. Distinct from Settings' automation summary: this is the raw daemon the trigger buttons act directly against. A run with no recorded outcome shows '—', never a fabricated success.",
    keyConcepts: ["orchestrator daemon"],
  },
  console: {
    title: "Console",
    description:
      "One-click launchers for the platform's background jobs — a preflight check, the pytest suite, an advisory pipeline cycle, full verification, a Gravity AI Review Suite audit, and the validation harness backtest. Most stream live via the log panel below; the advisory pipeline launcher instead triggers a full orchestrator-daemon cycle, which streams no log lines here, cannot be cancelled from this screen, and — per the daemon's own settings — can place paper orders and write the Robinhood execution queue (follow it on the Pipeline Dashboard). Runs the same gated job-execution infrastructure Commands' Run control uses; no launcher here places a live order.",
    keyConcepts: ["advisory only", "deployable"],
  },
  reports: {
    title: "Report Library",
    description:
      "Every generated report artifact in one place: the daily HTML report, the orchestrator's dashboards, generated daily briefings, and per-strategy validation reports (with the same Deployable / PBO / DSR gates Strategy Health shows). Large dashboards are download-only by default — you opt in to viewing one inline rather than it loading automatically.",
    keyConcepts: ["deployable", "pbo", "dsr"],
  },
  prompts: {
    title: "Prompt Registry",
    description:
      "Version control for every AI-facing instruction: the resolved version, source, and pin state for each registered prompt, plus a per-prompt diff viewer. Pinning only changes what the AI is told, never what the platform is permitted to do — order submission, the advisory quarantine, the risk gate, and the kill switch stay enforced in Python regardless of registry content.",
    keyConcepts: ["prompt registry", "advisory only"],
  },
  "settings-general": {
    title: "General & Execution Mode",
    description:
      "Global orchestrator behavior in one place: the kill switch, live-trading execution mode (advisory-only / dry-run / paper / live), app & update status, a per-browser search-ordering preference, and a reset for the first-run onboarding flow.",
    keyConcepts: ["kill switch", "execution mode", "advisory only"],
  },
  "settings-data": {
    title: "Data & Automation",
    description:
      "Operate the pipeline without SSHing into the host: the orchestrator daemon's live run status and manual triggers, the automated run schedule, and how fresh your brokerage snapshot is.",
    keyConcepts: ["orchestrator daemon", "auto-refresh"],
  },
  "settings-universe": {
    title: "Tracked Universe",
    description:
      "Add or remove the symbols the pipeline processes on every run, and see per-symbol data coverage — including each symbol's rating history and whether it's currently excluded by the platform's automated rating system.",
    keyConcepts: ["universe coverage", "uncovered symbols", "symbol rating"],
  },
  "settings-brokers": {
    title: "Brokerage Connections",
    description:
      "Connect, disconnect, or force-refresh your Robinhood link. Login now uses a device-approval push (tap 'approve' in the Robinhood app) instead of a typed authenticator code — credential values are never echoed back by the API.",
    keyConcepts: [],
  },
  "settings-modules": {
    title: "Modules & Integrations",
    description:
      "Entry points to every `.env`-write surface and sub-system: the Strategy Matrix (per-module signal weights), general runtime tunables, the scoped sentiment/sector-selection/FMP editors, the Prompt Registry, and the AI Control Center.",
    keyConcepts: ["signal weight", "prompt registry"],
  },
  "settings-feature-flags": {
    title: "Feature Flags",
    description:
      "Admin and execution capabilities, grouped into two kinds. Write & Execution Gates enable or disable writes, live trading execution, AI generation APIs, and critical automation loops — some require typed confirmation before toggling because they can fundamentally change platform behavior from 'advisory-only' to 'live trading execution'. Diagnostic & Data Features are read-only measurement/data-source switches with no execution risk of their own.",
    keyConcepts: ["advisory only", "kill switch"],
  },
  "settings-tunables": {
    title: "Runtime Tunables",
    description:
      "General platform settings governing position sizing, risk limits, HMM regime detection, forecasting models, and operations. All modifications are advisory only — tuning changes what the platform computes and suggests, never placing broker orders automatically.",
    keyConcepts: ["kelly target", "regime multiplier", "risk gate", "circuit breaker"],
  },
  "settings-paper-broker": {
    title: "Paper Broker Settings",
    description:
      "Configuration for the simulated execution backend. Governs starting cash balance, commission schedules, slippage modeling, and paper trade persistence in SQLite.",
    keyConcepts: ["paper broker", "tiered cost model", "slippage"],
  },
  "settings-sentiment": {
    title: "Sentiment & News Ingestion Settings",
    description:
      "Parameters for news ingestion pipelines and sentiment scoring. Manages active news providers (FMP, StockTwits, EDGAR, GDELT), FinBERT model batching, and attention proxy feeds.",
    keyConcepts: ["finbert classification", "news provider", "sentiment score"],
  },
  "settings-sector-selection": {
    title: "Sector Selection Settings",
    description:
      "Configuration for thematic and sector-based rotation. Controls semantic embedding models, business description similarity lookbacks, and GDELT sector heat factor weighting.",
    keyConcepts: ["sector heat factor", "semantic similarity", "correlation cluster"],
  },
  "settings-fmp": {
    title: "Financial Modeling Prep Settings",
    description:
      "API keys, rate limits, endpoints, and adjustment modes for the primary market data provider (FMP). Ensure FMP_BARS_ADJUSTMENT matches your analytical expectations (dividend-adjusted vs. unadjusted).",
    keyConcepts: ["advisory only", "auto-refresh", "safety telemetry"],
  },
  "settings-reference": {
    title: "Settings Reference",
    description:
      "A complete read-only catalog of every platform configuration setting, grouped by functional domain. Surfaces default values, live process values (secrets masked), liveness behavior (immediately, restart required, no-op, or env-pinned), and direct links to active settings editor screens.",
    keyConcepts: ["advisory only", "liveness", "settings reference"],
  },
  "pilots-manager": {
    title: "Pilots Manager",
    description:
      "The operator's working view of the Pilots' discovery and execution side: the Robinhood scanner profiles you can switch on or off, a glance at realized performance from closed trades, and the gated execution queue the pipeline writes. Nothing here places an order by itself; queued trades still need per-trade human confirmation, and a section with no data says so instead of showing a placeholder.",
    keyConcepts: ["advisory only", "execution mode", "kill switch"],
  },
  "strategy-report-card": {
    title: "Strategy Report Card",
    description:
      "Each Pilot's validated backtest (Predicted) shown beside its live paper-trading track record (Actual). They are two independent measurements with different methodology, so they are never blended into one verdict. A value that cannot be measured shows '—', and a strategy seen only in closed paper trades has no Predicted side. The Paper sleeves panel lists every variant of the SPY timing strategies, each paper-traded as its own sleeve in the paper account (its target exposure from the last completed bar, holdings, closed trades and realized P&L); their trades never count toward the paper track record or feed the main pipeline's sizing. Sleeves skip the risk gate's regime vetoes (HMM regime, macro kill switch), because none of their backtests has one; the panel says so when it applies. The global kill switch, daily-loss limit and market hours still stop them. The Paper outcomes panel shows what each strategy and each signal module actually earned in paper: a per-strategy table, a module leaderboard ranked by excess vs the random control (the control is pinned as the baseline), and how well each module's score predicted the main pipeline's own trades. The Paper sleeves table adds expectancy and paper vs backtest Sharpe from the same data. The Rule testing section shows the pre-registered paper studies of trade-quality rules: the ATR stop study (its planned entries, shadow-leg progress, A-shadow agreement, divergent pairs and, once frozen, a verdict per arm) and the entry-decision log, which lists every entry the pipeline took or skipped and why (its run-up study, S1, was retired on 2026-11-27). It is read-only on purpose: the study's parameters are fixed in advance, and editing them mid-study would void the pre-registration, so changing one is a docs and code change. A study reads its results once, from a frozen read written by the daily rule-evidence timer, never from a live recompute, and shows no results before then. The live rules themselves are edited in Paper Broker, Trade-quality controls. Changing the setting a study reads pauses it: no new legs open and existing legs run to exit, until the setting is set back to the control arm's value.",
    keyConcepts: ["deployable", "pbo", "dsr", "sharpe ratio", "max drawdown", "expectancy", "excess vs control", "minimum sample (min-n)", "read point", "shadow leg", "a-shadow agreement", "divergent pair", "sign-flip lower bound", "two-way clustered se", "frozen read"],
  },
  "forecast-backfill": {
    title: "Forecast Backfill & Meta-Labeling",
    description:
      "Run a multi-horizon forecast backfill job and its meta-labeling step over the tracked universe, with live job status. A run that times out or fails reports what was and was not saved rather than implying success; combinations checkpointed before a timeout are listed separately.",
    keyConcepts: ["forecast", "meta-label composite"],
  },
  "settings-strategy": {
    title: "Signal Modules (Strategy Matrix)",
    description:
      "Per-module weights and enabled state for the signal aggregator that scores every symbol, plus the meta-label distribution. A read-only Dynamic weights panel at the top shows how the weights would adjust from validation evidence (tap the term below). Advisory only: tuning changes what the platform recommends, never places an order. Saving writes to the host's configuration and does not reach the running process until it restarts, so the screen keeps showing the server's current values until then.",
    keyConcepts: ["signal weight", "dynamic signal weights", "meta-label composite", "advisory only"],
  },
  "settings-ai": {
    title: "AI Control Center",
    description:
      "Which LLM-backed capabilities are switched on, which provider serves each one, and what happened on its last real call. Several capabilities share one switch, so flipping it affects all of them. Writes are refused unless AI writes are enabled on the server, and a missing or invalid provider key is reported as such rather than hidden.",
    keyConcepts: ["analyst note", "chart-pattern read", "research brief"],
  },
  "symbol-detail": {
    title: "Symbol Detail",
    description:
      "Deep dive on one symbol: the advisory recommendation, the regime-multiplier sizing breakdown behind that Kelly Target, factor exposure, risk & regime, rolling beta, and forecast skill — plus three on-demand AI generation cards you can trigger yourself: a Claude analyst note, a Gemini chart-pattern read, and an Opal research brief. Each AI card is independent and generated only when you click its Generate button; an honest, provider-specific message explains why a card has nothing to show (e.g. a disabled capability or a missing API key) rather than a generic error.",
    keyConcepts: [
      "advisory only",
      "kelly target",
      "regime multiplier",
      "meta-label composite",
      "analyst note",
      "chart-pattern read",
      "research brief",
    ],
  },
  universe: {
    title: "Universe Transparency",
    description:
      "Inspect the operational status of your tracked tickers. The top-line metrics show a three-number distinction: Tracked (the total symbols processed), Forecast-covered (those with enough history for price projections), and Full coverage (those with both quotes and fundamentals). For symbols not yet tracked in the wider market, use the Symbol Screener.",
    keyConcepts: ["tracked universe", "forecast-covered", "data coverage", "explain this ticker", "symbol rating", "symbol screener"],
  },
  // Section hubs (screens/SectionHub.tsx). Each hub's cards come from
  // navigation.tsx's NAV_ITEMS for that section, so these describe the
  // section, not a fixed card list.
  "hub-trade": {
    title: "Trade",
    description:
      "Everything that touches money, real or paper: the agent loop and its gated queue, the live-trade approvals only you can act on, the paper broker, your real holdings, the closed-trade record and its autopsies, attribution, and the command composer. Each card opens one screen; the list is the nav's own Trade section, so it always matches the sidebar.",
    keyConcepts: ["advisory only", "live trade proposal", "paper broker", "kill switch"],
  },
  // (No "hub-strategies": since Phase C2 Strategies lands on a tabbed screen,
  // and each tab shows its own screen's guide.)
  "hub-research": {
    title: "Research",
    description:
      "Looking before acting: the Pilots (with a Manage tab for scanner profiles and the queue), side-by-side comparison, the model registry and published forecasts (with a Backfill tab), per-symbol signal and sentiment breakdowns, sector and search-attention research, and the raw data layer. Nothing here places an order. Each card opens one screen; the list is the nav's own Research section.",
    keyConcepts: ["forecast", "skill vs naive", "sentiment score", "symbol screener"],
  },
  "hub-system": {
    title: "System",
    description:
      "The platform itself: Mission Control's attention summary, the orchestrator daemon and its runs, background-job launchers, why each ticker is tracked, generated reports, your saved Data Apps, and the glossary. Each card opens one screen; the list is the nav's own System section, including any Data App you save.",
    keyConcepts: ["orchestrator daemon", "circuit breaker", "tracked universe"],
  },
};

/**
 * Look up a glossary definition by key; `undefined` when absent (never
 * throws). `thresholds` is only consulted by the small set of entries that
 * are functions — `null` (not yet loaded / fetch failed) renders "—" for each
 * live number rather than a stale or guessed value.
 */
export function glossaryDef(key: string, thresholds: Thresholds | null = null): string | undefined {
  const entry = GLOSSARY[key];
  if (entry === undefined) return undefined;
  return typeof entry === "function" ? entry(thresholds) : entry;
}
