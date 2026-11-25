# Extended-hours paper trading (pre-market + after-hours) — plan

Repo copies on approval: `.claude/paper_extended_hours_implementation_plan.md` (+ `_task.md`, `_walkthrough.md`).

## Context

Paper trading (main_pipeline and every sleeve) only fills 09:30–16:00 ET, though the daemon
already cycles hourly around the clock. The block exists because the paper broker fills at FMP
`/quote` `price`, which before the open is yesterday's close: measured 2026-11-25 08:35 ET, AAPL
`/quote` 354.07 vs real pre-market trade 350.91 (bid 350.82 / ask 351.00). FMP's
`aftermarket-quote` (bid/ask/size/ms timestamp) and `aftermarket-trade` work on this plan, per
symbol only (`batch-aftermarket-quote` is HTTP 402).

Operator decisions (2026-11-25): **main_pipeline + all sleeves** trade pre-market (04:00–09:30)
and after-hours (16:00–20:00; 13:00–17:00 on NYSE half days); **extended fills count** toward
the 50-trade track record and Kelly, each tagged with its session. Real money / Robinhood stay
regular-hours and unchanged. Honest limit: signals are daily, so this mostly moves fills earlier
(reacting to overnight news and gaps, stops on pre-market gaps); the daily caps still bound the
number of entries.

## Design

### 1. One paper session clock — `shared/market_hours.py`
- `paper_session(now_utc) -> "regular" | "pre" | "post" | None`. Regular = the existing
  `is_us_market_open_now` (unchanged). Pre/post only on NYSE trading days (`holidays.NYSE`), with
  `nyse_early_close(date)` (new, rule-based: Jul 3 / day after Thanksgiving / Dec 24 when they
  are trading weekdays) moving post to 13:00–17:00. Unknown calendar → None (fail closed).
- Every paper caller switches from `is_us_market_open_now` to `paper_session(...) is not None`
  (always on for paper: the operator dropped the on/off switch on 2026-11-25); the broker step's single clock reading
  (`production_steps.py::_record_broker_market_clock`, L167) records the session too and
  is passed down as today. Robinhood/agentic callers (`agentic_cycle`, `agentic_order_guard`,
  `agentic_preflight`, `agentic_dryrun`, `queue_builder`) are not touched.

### 2. Extended quotes — `data/fmp_client.py` + `execution/extended_quotes.py` (new)
- `fmp_client.aftermarket_quote(symbol)` through the shared FMP throttle; ms timestamp parsed.
- `ExtendedQuoteBook`: per-cycle memo `{symbol: ExtQuote(bid, ask, bid_size, ask_size, ts) | reason}`,
  built once per cycle and shared by broker, main pipeline, sleeves and shadow (one call per symbol
  per cycle). A quote is usable only if bid, ask > 0, not crossed, age ≤
  `PAPER_FILL_MAX_QUOTE_AGE_SECONDS`, spread ≤ `PAPER_EXT_MAX_SPREAD_BPS`; otherwise an explicit
  reason (`ext_no_quote`, `ext_stale_quote`, `ext_spread_too_wide`) — never a fallback to the
  stale `/quote` or dashboard price (CONSTRAINT #4).

### 3. Broker fills — `execution/fmp_paper_broker.py`, `execution/broker_base.py`, `execution/cost_model.py`
- `OrderIntent.session` (optional; None = regular, behavior unchanged).
- Extended intents must be LIMIT (MARKET → REJECTED). Fill BUY at ask, SELL at bid, only if
  marketable against the limit (the existing fill-or-reject; a limit bounds a fill, never sets it).
- Callers set limit = ask × (1 + `PAPER_EXT_LIMIT_BUFFER_BPS`) / bid × (1 − buffer).
- `TieredCostModel.calculate_cost(..., spread_paid=True)` skips the half-spread and market slippage
  (the bid/ask already paid them); commission, SEC, TAF unchanged.
- Session tag stored: `paper_orders.order_kind` (existing, unused) = `ext_pre`/`ext_post`;
  `paper_entry_snapshots.key_indicators_json["session"]`; `paper_closed_trades.exit_context_json["exit_session"]`.
  No schema migration.

### 4. Risk gate — `execution/risk_gate.py`
- `RiskContext.paper_session` (optional). `market_hours_check` passes when it is `pre`/`post` and
  the wall clock agrees with `paper_session(now)`; otherwise unchanged (RTH 09:30–16:00). Only
  paper paths set it; the Robinhood queue never does. `gate_digest` block text unchanged.

### 5. Main pipeline — `main_orchestrator._execute_broker_orders`
- In an extended session: build the quote book for BUY candidates passing the entry rules plus
  every held main_pipeline symbol; size BUYs off the ask (not dashboard `Price`); ATR stop and
  `RISK REDUCE` / signal SELLs evaluated against the bid. No usable quote → skip with the reason
  (entry-decision log `reason` + new `session` column via `_ADDED_STRING_COLUMNS`).
- Daily entry cap, cooldowns, run-up cap unchanged (ET calendar day).

### 6. Sleeves and the study shadow ledger (same clock, same book)
- `forward_test_sleeves.py`, `module_sleeves.py`, `rule_arm_sleeves.py`: session clock, LIMIT
  intents at the book's bid/ask, `get_live_quote_price` → book price in extended sessions,
  `RiskContext.paper_session` set. Once-per-session state stays keyed by ET date, so the first
  tradable cycle of the day (often 04:00) freezes module picks, uses the forward-test sleeves'
  one trade, and sets start-of-day equity at the prior-close marks; docstrings updated.
- `rule_shadow.py` / `RuleShadowStep`: runs in extended sessions; leg prices from the book (bid
  for exits, ask for S3 candidate entries), so after-hours main entries are no longer lost (today
  `plan_new_legs` L302 drops entries from an earlier ET date).
- `entry_rule_arms.py`: the stale-quote outage rule counts `ext_stale_quote`/`ext_no_quote` as
  per-symbol quote failures, but only `ext_stale_quote` toward the ≥2-symbol outage (thin names
  having no quote is normal pre-market, not an outage).
- **S2 and S3 amendment 8** (docs/experiments): all arms trade and are evaluated in the same
  extended sessions with the same quotes, from the deploy date; no read point changes.

### 7. Disclosed limits (not fixed here)
- Position marks (equity, heat, daily-loss) still use `/quote` (prior close) outside RTH; a
  pre-market gap shows in marks only at the open. Orders and stops use the real bid/ask.
- Entry-decision forward returns stay close-to-close from the `trading_date` close; the new
  `session` column lets the report split pre/post/regular.
- `aftermarket-quote` size units are unverified; no size cap until Phase 0 confirms them.

## Settings (ship on, paper only — say so in the PR)
`PAPER_EXT_MAX_SPREAD_BPS=75`, `PAPER_EXT_LIMIT_BUFFER_BPS=10`.
`RISK_GATE_ENFORCE_MARKET_HOURS` unchanged.

## Phase 0 result (2026-11-25 08:47 ET, 68 held + watchlist names)
All 68 returned a quote (0.26 s/call, so about 40 s for 150 symbols a cycle). Median spread 88 bps
(p10 10, p75 293, p90 665); median quote age 94 s, p90 39 min. Usable at ≤75 bps and ≤900 s:
31/68 (46%); at ≤25 bps: 23/68. So pre-market fills will mostly be the liquid names, and many
candidates will skip as `ext_spread_too_wide`/`ext_stale_quote` (honest, logged). Size fields look
like shares, often odd lots (AAPL bid 1 / ask 110): no size cap. Still to sample: after 16:00, and
what the endpoint returns during RTH.

## Phases / PRs
- **Phase 0 (read-only, today pre-market and after 16:00):** sample `aftermarket-quote` across the
  live universe + held names: coverage, spread distribution (sets the 75 bps default), size units,
  timestamp units, calls per cycle vs FMP throttle and `PIPELINE_STEP_TIMEOUT_SECONDS`, and what it
  returns during RTH. Fable review of this plan with the numbers.
- **PR-1 plumbing (inert):** §1 clock + early-close calendar, §2 client + book, §3 broker/cost/
  intent, §4 risk gate, settings. No paper caller wired, so behavior is unchanged.
- **PR-2 wiring (turns it on):** §5 main pipeline, §6 sleeves + shadow + S2/S3 amendment 8, docs.
  One PR so main_pipeline and the arms switch on together (no asymmetric day for the studies).

## Team
Lead (this session, Opus): `main_orchestrator.py`, `production_steps.py`, integration, local-ci, PRs.
Builders (Sonnet, own files): B1 clock/calendar + tests; B2 fmp client + quote book + tests;
B3 broker/cost/risk-gate + tests. PR-2: Opus builder for sleeves + shadow (study-sensitive).
Fable: Phase 0 plan review, pre-PR diff review; 2 waves × 3 reviewers on PR-2.

## Documentation
`CLAUDE.md`/`AGENTS.md` (daemon-step line "trades only in regular US hours"),
`docs/architecture/execution.md`, `data-layer.md` (aftermarket endpoints), `testing.md`,
`docs/experiments/s2_*.md` + `s3_entry_rules.md` (amendment 8), `docs/RUNBOOK.md` (how to turn off),
`docs/FEATURE_TIER_HISTORY.md`; regenerate settings census/liveness.

## Verification
- Targeted: new `tests/test_paper_session_clock.py`, `test_extended_quotes.py`,
  `test_fmp_paper_broker_extended.py`; updated RTH tests (test_execute_broker_orders L650,
  test_module_sleeves L463/L488, test_strategy_forward_test L372/L900, test_rule_arm_sleeves,
  test_rule_shadow L403, test_risk_gate TestMarketHoursCheck, test_entry_rule_arms); Robinhood
  tests unchanged and green (test_robinhood_e2e, test_execution_queue_gating, test_agentic_*).
- `make local-ci` per PR, table in the PR.
- Live after PR-2: restart the daemon; first pre-market cycle (04:00 ET) shows `ext_pre` orders
  filled at bid/ask with spread-paid costs, skips with ext reasons, shadow legs and sleeve orders
  tagged; `feature_freeze_status` counts them; Robinhood queue still blocks outside RTH.

## PR-1 as built (2026-11-25, after review wave 1)
- Extra setting `PAPER_EXT_MAX_QUOTE_AGE_SECONDS` = 300 s (gt 0; replaces the reuse of the 900 s
  regular limit; re-checked on every read; quotes printed before the session start are stale).
- Book API for PR-2: `get/peek/buy_price/sell_price(symbol, not_before=)`, `prefetch(symbols,
  deadline_seconds=)`, `reasons()`, `stats()`; reasons add `ext_fetch_failed` (retried, count it
  toward the S3 quote-outage rule), `ext_prefetch_deadline`, `ext_not_fetched`.
- The broker requires an injected shared book (one per cycle in `ctx`, passed to main, every sleeve
  and the shadow), checks the wall-clock session, and returns the quote in
  `OrderResult.quote_context` (not yet persisted: PR-2 writes it into the entry snapshot / exit
  context). The risk gate's extended pass needs `intent.session == context.paper_session`,
  `PAPER_TRADING` and the wall clock. No on/off switch (operator 2026-11-25: always on for paper;
  `PAPER_EXTENDED_HOURS_ENABLED` was removed; turning it off means reverting).
