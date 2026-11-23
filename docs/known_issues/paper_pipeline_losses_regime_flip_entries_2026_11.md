# Pipeline paper losses: regime-flip batch entries that buy the most-extended names (2026-11)

**Status: mitigations on by default since 2026-11-21 (operator: features ship on); validated 2026-11-20.** Diagnosed 2026-11-16. #1227 adds the calibrated regime measure (`HMM_REGIME_CALIBRATION_ENABLED`), #1224 the daily entry cap, sector cap and ATR stop (`PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY`, `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR`, `PAPER_PIPELINE_ATR_STOP_MULTIPLE`), #1222 the entry run-up measurement in `feature_freeze_status.py`, and #1228 plus the cold-refit fix the point-in-time validation. Measured results and the verdict: `docs/signals/regime_multiplier.md` -> Backtest Validation. Since 2026-11-21 (#1249) these settings ship on by default; a value set in the live `.env` or runtime-flags store still wins. On the operator's machine the runtime-flags store (which beats `.env`) sets them as of 2026-11-23: `PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5`, `PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=3`, `PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=2`, `PAPER_PIPELINE_MAX_RUNUP_20D=0.10`, `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=5` (all set 2026-11-21) and `PAPER_PIPELINE_PROBE_WEIGHT=0.01`; `.env` still says `MAX_RUNUP_20D=0`, `EARNINGS_BLACKOUT_DAYS=0` and `PROBE_WEIGHT=0`, but those lines are overridden. `PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS=5` comes from `.env`.

**Update 2026-11-23 (cold-start sizing cap):** the daily entry cap ranks BUYs by Kelly Target, and below 30 closed trades that target was the vol-target fallback `VOL_TARGET / vol x n/30`, bounded only by `MAX_LEVERAGE` (2.0) and `MAX_POSITION_WEIGHT` (1.0 in the live `.env`), never by `KELLY_CAP` (0.20). A 2%-vol name at n=26 sized at the full 1.0 (CRAC, `kelly_target_pre_regime` 1.0), so the cap picked the lowest-volatility names first. Both fallbacks now cap at `KELLY_CAP` (`sizing/vol_target.py::cold_start_vol_target_weight`, branch `fix-coldstart-kelly-cap-and-pnl-disclosure`), capped first, then ramped: at n=26 a name with vol below about 0.5 (`VOL_TARGET / KELLY_CAP`) sizes at 0.20 x 26/30 = 0.173 (times the shared regime multiplier), so those names tie and the entry cap orders them by its symbol-neutral daily hash (`execution/paper_entry_rules.py::neutral_tiebreak`) instead of by lowest volatility. The cold-start cap is reported as `Sizing_Binding_Constraint=cold_start_kelly_cap` but is not a `Sizing_Was_Capped` event, so it does not trip the cap-aware escalation or the capped-fraction alert (both on in the live runtime-flags store). The same branch paces the priority-queue drain under `MAX_ORDER_RATE_PER_MIN` (`effective_leak_rate` when `EXECUTION_PRIORITY_QUEUE_ENABLED`, which the live `.env` sets; otherwise a sliding-window `RateWindowPacer` on the inline path), so orders past the cap wait instead of being refused and dropped. The point-in-time paper-rules replay (`validation/paper_rules_replay.py`) does not model the new cold-start cap or ramp, so its recorded variant results overstate live cold-start sizing for low-vol names (disclosed in its docstring; re-running it with the cap is a follow-up). Same branch: `scripts/feature_freeze_status.py` now says the realized P&L is gross of entry costs for every trade entered before #1194 (all 26 counted closes and all 5 open positions as of 2026-11-23).

**Update 2026-11-20:** opt-in mitigations for root cause 1 and the exit gap are built, default off
(branch `paper-entry-discipline-atr-stop`, regime-adaptive plan PR B): a daily entry cap and a
sector cap ranked by Kelly Target (not score), and a protective ATR stop. See
`docs/RUNBOOK.md` §3.19. Not yet enabled or validated. The regime calibration (PR A) and the
point-in-time replay (PR C) are separate.

**Update (2026-11-20, PR C):** a point-in-time replay of the paper rules and the HMM gate now exists
(`paper_rules_*` in `scripts/refresh_validations.py`; `validation/pit_hmm_regime.py`,
`validation/paper_rules_replay.py`). The 7-variant results are recorded (family PASS, 2026-11-20); no
live behavior changed. The run-up variants V0X / V3RX were run 2026-11-21 (next update).

**Update (2026-11-20, Options 3 and 5):** both are built as opt-in paper-path BUY filters, default
off (operator-approved under the freeze): `PAPER_PIPELINE_MAX_RUNUP_20D` withholds a BUY whose
dashboard `ROC_20` is above the threshold (missing/NaN withheld too), and
`PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` withholds a BUY within 0..N ET days of a scheduled earnings
date (unknown or stale dates withheld). See `docs/RUNBOOK.md` §3.19. The run-up filter is replayed
as the variants V0X / V3RX (run-up ≤ 0.10); run 2026-11-21 (see the update below).
The earnings blackout is **unvalidated**: no point-in-time source of scheduled earnings dates
exists for a replay, so it can only be measured forward on the paper ledger. Neither is enabled.

**Update (2026-11-21): V0X / V3RX replay run.** `paper_rules_family` (9 trials, selected V3): Sharpe
0.858, PBO 0.111, DSR 0.9996, MaxDD 11.0%, coverage 101/101, `deployable=True`, the same gate numbers
as the 7-trial run. V0X (V0 + run-up filter): full Sharpe 0.717 vs V0 0.761, MaxDD 17.7% vs 17.6%,
2025+ return +7.9% vs +12.4%; V3RX (V3R + filter): Sharpe 0.714 vs V3R 0.695, MaxDD 14.1% vs 14.9%.
The effect changes sign with the base rules and is 0.02-0.04 Sharpe against a FRED-timing swing of up
to 0.13: no evidence for enabling `PAPER_PIPELINE_MAX_RUNUP_20D`. (The operator turned it on anyway the
same day, at 0.10 with the earnings blackout at 5, under "features ship on"; see
`docs/signals/regime_multiplier.md`.) The earnings blackout remains
unvalidated. Detail: `docs/signals/regime_multiplier.md`, `docs/VALIDATION_STRATEGY_FIX_LOG.md`
(2026-11-21 entry).

Any fix changes trading behavior (entry gating, scoring or exits), so it is feature-freeze work that
needs the operator's explicit OK and an Implementation Plan first (`CLAUDE.md`, "Feature freeze").

## Symptom

At 2026-11-16 the `main_pipeline` paper book had 23 counted closed trades (freeze minimum 30) with a
39% win rate and realized P&L of **−$2,102.95** (−$1,996 before $107 of commissions), plus 8 open
positions at **−$1,263** unrealized. `python scripts/feature_freeze_status.py` reports both.

| | Count | Average return | Total |
|---|---|---|---|
| Winning closed trades | 9 | +1.0% ($55) | +$499 |
| Losing closed trades | 14 | −8.0% ($186) | −$2,602 |

At a 39% win rate the book needs winners about 1.6× the size of losers to break even; they were
about 0.3×.

## What is not the cause

- **Execution.** Exits filled $108 in total below `exit_context_json.price_at_decision`, almost all
  of it LITE (−7.3%) and AMD (−3.5%) gapping down between the decision and the fill. Commissions were
  $107. Together that is about $215 of the $2,103.
- **Earnings, for the biggest losers.** ASML (−12.9%), TSM (−11.8%), MPC (−11.4%), MS and SYF were
  held through an earnings date (`earnings_events`), and the paper path has no earnings blackout (the
  agentic preflight does). But the semiconductor drop (LITE −25.6%, AMAT −16.6%, SITM −11.8%,
  AMD −6.7%) happened before those names reported.

## Root cause 1: entries fire only on HMM risk-on flips, all at once

The scorer emits plenty of buyable signals: snapshots in `OUTPUT_DIR/history/` show 15–29 symbols
per cycle with a BUY action and a positive Kelly target almost every day from 2026-10-01. Almost
none reach the ledger, because two HMM-driven gates are closed nearly every day:

1. `MacroEconomicDTO` downgrades the rules-based regime: the daemon log shows
   `rules-based regime is RISK ON but HMM risk_on_probability=0.000 < 0.30 -- downgrading to NEUTRAL`
   on almost every in-hours cycle. The regime-scaled Kelly target then reaches
   `BrokerExecutionStep` as 0, and it logs `Skipping BUY <sym> — cannot size order (kelly=0.0000 …)`
   23–90 times a day from 2026-10-14 to 2026-10-30.
2. `PreTradeRiskGate`'s `hmm_regime` check blocks pipeline buys outright when risk-off probability
   is above 0.80 (`risk_gate_blocks.jsonl`: 2026-10-08, 2026-10-30, 2026-11-03..13).

The HMM risk-on probability is close to binary (0.00 or 1.00, with brief readings of 0.09–0.16).
On the rare cycles where it jumps to risk-on (2026-09-30, 2026-10-09, 2026-11-02) both gates open
and **every pending BUY executes in the same cycle**: 15 entries on 2026-10-09 and 8 on 2026-11-02
(`paper_orders`; the excess was refused by `max_order_rate`). The probability is back near zero
the next session (0.002 on 2026-11-03).

Result: all 23 counted trades come from 4 entry days, the largest single day holding 48% of
entries. The book is effectively 4 correlated bets, each placed on a regime reading the model
abandons within a day. That is also why the freeze's trade count grows slowly and in bursts.

## Root cause 2: the score ranks the most-extended names highest

Joining each `paper_entry_snapshots.signal_score` with the price history before entry
(`price_bars`) and the trade's result (realized for closed trades, latest close for open ones):

| Compared with the trade's result | Correlation (n=23) |
|---|---|
| `signal_score` at entry | **−0.61** |
| Return over the 20 trading days before entry | **−0.66** |
| Return over the 60 trading days before entry | −0.52 |

The 7 entries scored ≥ 90 averaged **−12.2%**; the 16 below 90 averaged −1.7%. Examples:

| Symbol | Entry | Score | 20d before | 60d before | Result |
|---|---|---|---|---|---|
| MPC | 2026-10-09 | 100 | +18.1% | +55.3% | −11.4% (open) |
| LITE | 2026-10-09 | 97 | +12.1% | +39.4% | −25.6% |
| AMAT | 2026-10-09 | 95 | +12.2% | −12.1% | −16.6% |
| TSM | 2026-10-09 | 100 | +7.3% | +9.2% | −11.8% (open) |
| ASML | 2026-10-09 | 100 | +4.9% | −2.5% | −12.9% |
| AMD | 2026-10-09 | 70 | +23.2% | +17.3% | −6.7% |
| SHEL | 2026-11-02 | 100 | +12.9% | +22.4% | −6.7% (open) |

Per-module follow-up (2026-11-21): [`score_rewards_extension_2026_11.md`](score_rewards_extension_2026_11.md)
traces most of this to `cross_sectional_momentum` and `relative_strength`.

The composite is trend/momentum-heavy (exit rationales cite Aroon and "No Uptrend"; entries cite
"Trend: Uptrend"), so it scores the names that have already run up the most. Combined with root
cause 1, the batch that executes when the gate opens is the most extended part of the universe.

After entry, 22 of 31 positions closed below their entry price on the first full session, and 13
never traded more than 0.5% above it.

## Contributing: exits are one lagging signal

22 of 23 closes are `signal_risk_reduce`; there is no stop-loss or profit target in
`BrokerExecutionStep` (`stop_loss_pct` is computed for the dashboard from `VaR 95` but unused). The
risk-reduce signal fires after the trend has already broken (LITE closed 1103 → 995 → 988 → 896 →
869 before it sold at 831), while low-volatility income names (business development companies, REITs, banks) are sold at about +1% when their trend score softens. Some
positions gave back large open gains: PBF +19.6% → −7.8%, XOM +11.0% → −0.2%, AAL +8.7% → +0.2%,
MPC +5.5% → −11.4%.

A replay of the 31 positions (23 closed + 8 open) on daily OHLC under 11 stop rules:

| Stop rule | Total P&L | vs actual | Stops hit |
|---|---|---|---|
| None (actual, before commissions) | −$3,258 | — | 0 |
| 3% below entry | −$1,704 | +$1,554 | 21 of 31 |
| 5% trailing from the highest high | −$2,214 | +$1,044 | 24 |
| 5% below entry | −$2,271 | +$987 | 18 |
| 2× ATR(14) at entry | −$2,543 | +$715 | 18 |
| 7–10% fixed or trailing | −$2,818 to −$3,123 | +$135 to +$440 | 10–22 |
| 15% fixed or trailing, 3× ATR(14) | −$3,417 to −$3,495 | worse | 6–13 |

Every variant still loses money. Tight stops help mainly because almost every entry fell
immediately; the trailing stop rescues the given-back gains (MPC +$305, XOM +$251) but costs the
low-volatility names (JPM −$365, CGBD −$262). **Stops limit the damage; they do not fix the
entries.**

Replay conventions, all chosen to favor stops slightly: stops arm from the session after entry;
a triggered stop fills at `min(stop, open)`; trailing stops trail the highest high of earlier
sessions only; if a stop and the real exit fall on the same day the stop wins; untriggered closed
trades keep their real exit and open positions are marked at the latest close; cash after a stop
sits idle; commissions ignored.

## Limits of this analysis

- **Small, clustered sample.** 23 closed trades from 4 entry days, mostly in one bad October week
  for semiconductors and a weak November for energy. The correlations are strong but cannot be
  separated from that one episode.
- **Hindsight in the stop table.** Eleven rules were tried on the same data; treat the ranking as a
  direction, not a parameter to adopt.
- **Partial history.** `DailySignals` is empty on this deployment, so signal history came from the
  `OUTPUT_DIR/history/` state snapshots (two writers until the 2026-10-12 cutover). Daemon logs
  only reach back to 2026-10-14. The 2026-09-30 and 2026-10-01 entries predate
  `paper_entry_snapshots` (see `paper_pipeline_trades_missing_entry_exit_context.md`), so they have
  no entry score and are absent from the correlation table (n=23 there is the 23 snapshot rows, not
  the 23 counted closed trades).
- **Daily bars.** The stop replay cannot see intraday paths.

## Options (not decided; each needs the operator's OK under the freeze)

1. **Regime persistence before entries.** Require the HMM to hold risk-on for N sessions (or use a
   smoothed probability) before pipeline buys, so one flip does not release the whole backlog.
2. **Stagger the backlog.** Cap new pipeline entries per day, ranked, so entries are spread across
   days and regimes.
3. **Penalize extension.** Down-weight or exclude names with large recent run-ups (e.g. 20-day
   return or distance above SMA_50), or test whether the composite's ranking holds out of sample
   at all (the `strategy-validation` harness).
4. **Add a protective exit.** A stop (fixed ~5% or ~2× ATR) and/or a trailing stop for
   higher-volatility names, alongside `signal_risk_reduce`.
5. **Earnings blackout on the paper path**, matching the agentic preflight.

Measuring before changing is allowed under the freeze: for example, adding the pre-entry run-up and
entry score to `scripts/feature_freeze_status.py`'s quality report so the pattern is tracked as
trades accumulate. **That measurement now exists** (2026-11-20): `python scripts/feature_freeze_status.py`
(text) and `--json` (`quality.entry_runup`) report, for every counted `main_pipeline` trade (closed +
open), the entry score, 20d/60d run-up from `price_bars` closes strictly before the entry date, and the
result (realized, or unrealized for open), plus the result-vs-score/run-up correlations (None below
n=5), the score >= 90 vs < 90 mean result, entry-date clustering and the exit mix by `close_reason`
(a future `stop_atr` appears automatically). Plan/walkthrough:
`.claude/regime_adaptive_freeze_status_runup_walkthrough.md`.

## How to reproduce

All inputs are in the live DB (`settings.LOCAL_DATA_ROOT/quant_platform.db`) and `OUTPUT_DIR`:

- Trades: `PaperAccountStore(readonly=True).get_full_closed_trades()` filtered to
  `strategy_id == "main_pipeline"` (excluding trade 2, SPY, as the freeze script does), plus
  `paper_positions` and `paper_entry_snapshots` for the same strategy.
- Exit lag: `exit_price` vs `json.loads(exit_context_json)["price_at_decision"]`.
- Price paths, run-ups and the stop replay: `price_bars` (`open/high/low/close`) per symbol.
- Gate evidence: `risk_gate_blocks.jsonl` (filter `strategy_id == "main_pipeline"`, `side == "buy"`),
  `logs/investyo.log*` (grep `downgrading to NEUTRAL` and `Skipping BUY`), and
  `OUTPUT_DIR/history/state_snapshot_*.json` (`hmm_risk_on_probability`, `signals[].action`,
  `signals[].kelly_target`).
- Earnings: `earnings_events.event_date` between each trade's entry and exit.
