# Implementation plan — scoring-path parity and honest scoring inputs (2026-11-17)

Status: **APPROVED 2026-11-17** by the operator: build Phase 0, then ship Phases 1–2 directly (no separate review gate; the before/after decision diff is still recorded in the PR).
Evidence: `scoring_path_mismatch_report.md` and `scoring_defaults_audit_report.md`
(session scratchpad; key numbers reproduced below). Feature freeze: every item is a bug
fix, but Phases 1–2 change live or paper decisions and need explicit sign-off.

## What is wrong

**1. The live Robinhood queue and the paper pipeline score with different models.**
- Paper pipeline (`StrategyEvalStep`, vectorized) → `main_pipeline` paper trades (the freeze count).
- Live queue (`engine/advisory.py:953` → `StrategyEngine.evaluate_security`, per ticker, every
  cycle, `primary` since 2026-10-12) silently loses up to **50 points** of signal weight:
  - `strategy_engine.py:276-312` builds the row with `ticker` but no `Symbol`; cross-sectional
    momentum (15), multifactor (15), news catalyst (10), sector-quality rank all look up
    `row["Symbol"]` → always 0.
  - `advisory.py:814` computes technicals without SPY → relative strength (10) always neutral.
  - `advisory.py:972` feeds the RS-MACD slope into `edge_garch` as if it were an Edge Ratio.
  - Replay on production-shaped data: FLT 26 (advisory) vs 4 (pipeline), DNT 85 vs 75; exits
    JPM 29 vs 65, DX 28 vs 75.
- The StrategyEvalStep per-ticker fallback (`production_steps.py:2453`, when
  `aggregate_vectorized` raises) also drops `context_extras`; it is logged only as a WARNING.

**2. The vectorized path fabricates bearish signals from missing inputs.**
`production_steps.py:2311-2313,2323` fill Aroon, MACD line/signal and RS with 0.0:
Aroon 0 → "choppy −15" and switches MACD on; MACD 0/0 → "bearish crossover −15"; RS 0 →
"underperforming −10" for every symbol when SPY is missing. Probe: all technicals missing →
score **15 (RISK REDUCE → closes open paper positions)** vs 55 with NaN. A data outage can
trigger exits; 25 of 27 paper closes so far were RISK REDUCE.

**3. Other fabricated inputs** — missing fundamentals scored as negative evidence (Graham −5;
~30% of paper entries had missing fundamentals that cycle); negative payout ratio counted as
"Sustainable +10" (KRO entry); `position_size=10000` for every row so `Portfolio_Heat` is a
universe average, not the portfolio's heat (the heat halt fails open); invented attribution
benchmark (`return 0.02`, equal sector weights); `SMA_200=0` lets the RSI(2) long fire on
short-history names.

**4. Why tests missed it** — `tests/test_vectorized_signal_parity.py` feeds both paths the same
row and context (with `Symbol`, no NaNs), so it never exercises the two row builders where the
divergence lives.

## Phase 0 — no decision changes (allowed under the freeze)
1. Aggregator NaN guard: a NaN module score contributes 0 and is reported (today per-ticker
   `max(0,min(100,nan))` = 100 STRONG BUY; batch `int(round(nan))` dead-letters). Must land
   before any keep-NaN change.
2. Observability: per-column missing-input counts per cycle + `input_coverage` in the state
   snapshot (both writers or pinned in `test_state_snapshot_parity.py`); a counter/snapshot
   field when the StrategyEvalStep per-ticker fallback runs.
3. Neutral fills → NaN where decisions are provably identical (GARCH vol, Sortino, drawdown,
   RSI, forecast price, chandelier, ATR, ROC_12M display) — test: batch scores identical.
4. Display honesty: heat/attribution NaN when uncomputable; Kelly Target null for unscored
   tickers; Robinhood columns NaN when the account snapshot is unavailable; drop the fake
   benchmark; `allow_nan=False` on JSON writers; HMM aic/bic ±inf → null; regime_diagnostics
   0.0 fallbacks → None; `api/metrics_api.py` per-module breakdown row gets `Symbol`.
5. Parity test harness (`tests/test_strategy_eval_scoring_path_parity.py`) that runs the real
   row builders on production-shaped data (incl. SPY missing, one short-history symbol) and
   reports per-module diffs. In Phase 0 it asserts only the invariants that already hold;
   Phases 1–2 tighten it to full parity.
6. A read-only diff tool (`scripts/scoring_parity_diff.py`): for the current universe, print
   today's live-queue score/advice vs what Phase 1/2 would produce, per symbol and module.
   This is how the operator reviews Phases 1–2 before they ship.

## Phase 1 — live queue parity (changes live BUY/HOLD/RISK REDUCE calls)
1. `evaluate_security` row gets `Symbol` (and `metrics_api` already in Phase 0).
2. Advisory and the StrategyEvalStep fallback pass the shared pre-computed context; copy every
   pre-computed field (`lgbm_scores`, `sector_quality_ranks`, …) into `sig_ctx` on both paths.
3. Advisory technicals computed with SPY (relative strength measured, not neutral).
4. Fix the RS-MACD → `edge_garch` mis-wire (F). **Must land together with item 3 (E)**: the
   mis-wire is latent only because RS-MACD is NaN without SPY; fixing E alone switches it on.
4a. (G, found by the Phase 0 parity harness) `advisory.py` trims bars to 252 rows but ROC_12M
   needs 253, so `processing_engine` fills 0.0 and timeseries_momentum (weight 15) is 0 for
   every symbol on the live queue — fetch/keep enough history.
4b. (H) with < 30 bars the advisory path passes `trend_strength=50.0` (`or 50.0`), so
   aroon_trend adds a fabricated "+10 Bullish" — pass NaN and let the module exclude itself.
5. Gate: run the diff tool on the live universe, operator reviews, dated cutover note in
   `docs/RUNBOOK.md` and the freeze log. Parity test asserts advisory ≡ pipeline for the
   shared modules.

## Phase 2 — honest inputs on the paper pipeline (changes `main_pipeline` paper decisions)
1. One shared input builder for `vec_df` and the per-ticker row; one price source for both.
2. Keep NaN for Aroon/MACD/RS (modules already score NaN as 0) **plus a coverage floor**:
   too few measured inputs → "HOLD (insufficient data)" — without it, all-missing becomes
   BUY 55 on macro+value alone. Decide whether a missing oscillator falls back to Aroon Up.
3. Fundamentals missing ≠ negative evidence (optional DTO fields; Graham/dividend modules score
   0 when missing); negative payout ratio = not sustainable.
4. `SMA_200` NaN on short history (RSI(2) long cannot fire).
5. Real portfolio heat from actual holdings (remove both $10k defaults).
6. Decide: paper probe-size buy refuses when volatility is unmeasured.
7. Gate: same diff tool + dated cutover in the freeze log (paper outcomes before/after the
   switch are reported separately by `scripts/feature_freeze_status.py`).

## Documentation (part of the deliverable)
New `docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`; affected
`docs/signals/*.md` (aroon_trend, macd_momentum, relative_strength, xsec momentum,
multifactor, news_catalyst, graham_value, dividend, edge_garch); `docs/architecture/
signal-engines.md`, `validation-and-signals.md`, `testing.md`; `docs/RUNBOOK.md` cutover note;
CLAUDE.md only if a rule changes.

## Verification
`make local-ci` per phase; the parity test; before/after diff tables in each PR.
