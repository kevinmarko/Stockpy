# Autopilot "Pilots" Makeover — Plan & Phasing

A consumer-style marketplace UX ("Pilots") layered over Stockpy's OWN quant strategies.
Until this doc, the phasing lived only in code comments and `CLAUDE.md` — this is the
first committed tracking doc for the makeover. Full dated backstory (PRs, test surface)
is in [`docs/FEATURE_TIER_HISTORY.md`](FEATURE_TIER_HISTORY.md).

## What it is

Repackage the platform's 17 signal modules and their honest backtests as copyable
**Pilots** for a mobile-first PWA: browse a marketplace, inspect a PBO/DSR-gated backtest,
and "Follow" a Pilot with a dollar amount. It is **advisory and paper-first** — "Follow"
only ever builds a gated, human-confirmed order queue; it never places an order
automatically.

## Load-bearing invariants (never regress)

- **Honesty (CONSTRAINT #4).** Never fabricate a curve, metric, or equity figure. A missing
  value stays `null`/`NaN` with an honest `reason`. The mock catalog ships two honest
  examples: `momentum-burst` (non-deployable) and `value-quality` (`curve: null`).
- **Broker quarantine.** No new order code. No `place_*`/`submit_order`/`*_order` symbol
  names (`tests/test_pipeline_smoke.py::TestNoOrderFunctions`). All real safety
  (`PreTradeRiskGate`, `GlobalKillSwitch`, `mode == "live"` gating, notional cap) is reused
  verbatim via `execution/queue_builder.py`.
- **Read-path purity.** The Pilots layer reads only already-persisted state — no
  heavy-engine imports on the read path. `api/pilots_api.py` is AST-guarded against
  importing the calculation engines.

## Phases (all shipped 2026-07-12/13)

| Phase | Scope | Modules | PRs |
|-------|-------|---------|-----|
| 1 | Catalog / scoring / performance / follows | `pilots/catalog.py`, `pilots/scoring.py`, `pilots/performance.py`, `pilots/follows_store.py` | #226 / #227 |
| 1 | Mobile-first PWA | `webapp/` (Vite + React + TS + Recharts + vite-plugin-pwa) | #226 / #227 |
| 2 | FastAPI service | `api/pilots_api.py` (port 8602) | #250 |
| 3 | Gated follow-mirror | `pilots/mirror.py` | #250 |
| — | Daemon hosting of the Pilots API (opt-in) | `desktop/orchestrator_daemon.py`, `settings.PILOTS_API_ENABLED` | #252 |
| — | Reconcile PWA ↔ `pilots_api` response shapes for live cutover | `webapp/src/api/types.ts`, `api/pilots_api.py` | #254 |
| — | Persist real benchmark comparison series | `validation/harness.py`, `pilots/performance.py` | #256 |
| — | Mirror force-exit of dropped names via per-follow attribution | `pilots/mirror.py`, `pilots/follows_store.py` | #257 |
| — | Symbol detail pages (`/symbol/:ticker`) — per-symbol snapshot view + the reverse "which Pilots hold this" cross-link; tappable holding/position rows | `pilots/symbols.py`, `api/pilots_api.py` (`GET /symbols/{ticker}`), `webapp/src/screens/SymbolDetail.tsx` | #270 |
| — | Finish SymbolDetail data — advisory-path snapshot parity (xsec_12_1m, xsec_momentum_rank, macro_status, news_sentiment, CoVaR proxy, MFE/MAE/edge ratio/realized slippage now threaded onto `Recommendation.key_indicators` so the advisory writer matches the rich orchestrator writer) | `main.py` (`_build_context_extras`), `engine/advisory.py`, `reporting/state_snapshot.py` | #271 |
| — | Onboarding "Connect Robinhood" — local, single-operator credential intake (verify-before-persist, three independent gates: `BROKERAGE_CONNECT_ENABLED`, `FOLLOW_API_TOKEN`, loopback-only) | `data/brokerage_credentials.py`, `data/robinhood_portfolio.py` (`verify_credentials`), `api/pilots_api.py` (`/brokerage/status`, `/brokerage/connect`, `/brokerage/disconnect`), `webapp/src/screens/Onboarding.tsx` | #272 |
| — | Expand the catalog — new `edge-garch` Pilot (the highest-weighted genuinely per-symbol orphan signal not already covered by a Pilot) + honest backtests for 4 previously curve-less Pilots (`cross-sectional-momentum` price-only; `dividend-income`/`deep-value`/`value-quality` via a first-time production wiring of the existing SEC EDGAR point-in-time fundamentals mechanism). 8/10 Pilots now backed by a real validation report, up from 4/9. | `pilots/catalog.py`, `scripts/refresh_validations.py` (4 new adapters + `_pit_asof_frame` helper) | #275 |
| — | Backend analytics surfaces with zero PWA presence — realized broker P&L (Portfolio section), alerts feed (new "Activity" tab), forecast skill/reliability + news-sentiment polish + options premium (SymbolDetail sections), ML registry ("The models" sub-page), pairs radar ("Pairs radar" sub-page). Read-path surfaces served from persisted state; options matrix + pairs are persisted upstream first (opt-in, `OPTIONS_MATRIX_ENABLED`/`PAIRS_SNAPSHOT_ENABLED`) since `technical_options_engine`/`statsmodels` are off the AST-guarded read path | `pilots/{realized,alerts_feed,forecast_skill,models,options,pairs}.py`, `reporting/{options,pairs}_snapshot.py`, `api/pilots_api.py`, `webapp/src/screens/{Activity,Models,PairsRadar}.tsx` | #274 |
| — | Catalog coverage completion — 6 more dedicated Pilots for previously-uncovered signal modules (`macro_regime`→`regime-navigator`, `rsi_extremes`→`rsi-reversal`, `relative_strength`→`relative-strength`, `news_catalyst`→`news-catalyst`, `forecast_alignment`→`forecast-aligned`, `sortino_drawdown`→`risk-adjusted`), real price-only backtests for 3 of them (`rsi14_extremes`, `relative_strength_xsec`, `sortino_drawdown`), and an upgrade of the existing `edge-garch` Pilot from curve-less to backed (`garch_vol_target`, a RiskMetrics EWMA vol-timing proxy covering the GARCH-veto half of that signal — the `edge_ratio` half still isn't backtested standalone). `cross-sectional-momentum`'s existing backtest was widened from an 8-name to a 30-name universe for finer-grained ranks. 4 new categories (Macro/Risk/Sentiment/Forecast) with a dataviz-skill-validated categorical palette for the chip color; `docs/signals/*.md` cross-linked to their Pilot (or an honest reason for having none). Final tally: 16 total Pilots, 12 backed by a real validation report, 4 honestly curve-less. | `pilots/catalog.py`, `scripts/refresh_validations.py`, `webapp/src/{api/{mock,types}.ts,theme.ts,components/ui.tsx}`, `docs/signals/*.md` | #273 |

> **Full parity achieved.** Every SymbolDetail field the rich orchestrator writer
> emits now has a real source on the advisory path too — including `risk.realized_slippage`,
> which turned out to have TWO producers under the same name in this codebase:
> `research_engine.calculate_realized_slippage(transactions_df)` (a portfolio-wide bps
> scalar over a `Trans Code`/`Amount`/`Commission` sheet neither path actually threads
> into the dashboard) and `evaluation_engine.EvaluationEngine.calculate_realized_slippage
> (entry_price, arrival_price)` (the REAL, per-symbol implementation-shortfall figure
> `evaluate_portfolio()` uses to populate `dashboard_df`'s `'Realized Slippage'` column on
> the rich path). The second one needs only a closed trade's entry price + the current
> close — both already fetched for the MFE/MAE/Edge Ratio excursion pre-compute — so it's
> wired from the SAME per-symbol closed-trade lookup, null until that symbol has a closed
> trade (honest by construction). MFE/MAE/Edge Ratio/Realized Slippage light up as trade
> history accrues; news_sentiment needs `FINNHUB_API_KEY`.
>
> **Corrected 2026-12-28:** that second figure compared the entry with the current close, which is
> price drift, not slippage. Both paths now compare the entry fill with the decision price the entry
> snapshot recorded (`execution/trade_context.py::entry_slippage`).

> **Catalog expansion — why `macro_regime` didn't get a Pilot.** Of the platform's two
> highest-weighted "orphan" signals (no dedicated Pilot, only riding inside `balanced-blend`),
> only `edge_garch` (weight 35) got one. `macro_regime` (weight 45, `signals/macro_regime.py`)
> was investigated and rejected: its only per-row input is `sector` — every stock sharing a
> sector gets the IDENTICAL score in a given macro regime, so a standalone Pilot built from it
> would recommend a whole sector's names with the exact same "reasoning," misrepresenting
> "why this stock" (against the spirit of honesty — CONSTRAINT #4). `edge_garch` IS genuinely
> per-symbol (real `edge_ratio` + `garch_vol` per ticker).
>
> **Follow-up (#273) — shipped `regime-navigator` anyway, with an honest caveat.** A
> later PR revisited this and shipped the Pilot despite the objection above. The
> sector-homogeneity property is real and not disputed, but it's a UX/framing concern,
> not a CONSTRAINT #4 violation: the Pilot's `weights={"macro_regime": 1.0}` and its
> "Top-down macro regime read" description accurately represent what it does — nothing
> about it is fabricated. `pilots/catalog.py`'s comment on the Pilot now states the
> sector-homogeneity caveat explicitly rather than silently overriding this note.
>
> **EDGAR PIT production wiring.** `dividend-income`/`deep-value`/`value-quality`'s backtests
> read real SEC EDGAR point-in-time fundamentals via `data.historical_store.HistoricalStore
> .get_fundamentals_history()` — read-only, never touching `data/edgar_fundamentals.py`,
> `data/historical_store.py`, or `scripts/backfill_edgar_fundamentals.py` (Gemini-owned per
> `docs/plans/DATA_LAYER_PLAN.md`). That store is a pure DB reader with no live-EDGAR fallback: a
> fresh clone's `quant_platform.db` has zero EDGAR rows until an operator runs
> `python scripts/backfill_edgar_fundamentals.py --tickers AAPL,JNJ,XOM,KO,JPM,PG,INTC,T,GE,F`
> (a real, rate-limited SEC network operation, not run automatically by any pipeline). Until
> then these three backtests honestly degrade to NaN-shaped/no-position reports — never
> fabricated, never crash (tested explicitly against a genuinely empty store).
>
> **What stays curve-less, on purpose.** `balanced-blend` (17 signals, several needing
> FRED/Finnhub/a trained-ML walk-forward — out of scope per CONSTRAINT #7),
> `regime-navigator` (macro DTO, not price-only), `news-catalyst` (point-in-time news),
> and `forecast-aligned` (external forecast target) have no honest single-series
> backtest, so `validation_strategy_id=None`. `edge-garch` is no longer in this list —
> #273 gave it a real, narrower-scope backtest (`garch_vol_target`, see the row above).

## Hardening (post-Phase-3) — the core ships; this is the "declared done too early" layer

The three phases + follow-ups above are merged and live. What remained after the
functional build is the hardening layer — the work that's easy to skip once the product
"works". Tracked here honestly so it doesn't silently rot.

| Item | Status | Where |
|------|--------|-------|
| Gravity audit for the follow-mirror (broker quarantine, D3 floor, off/review gating, honesty) | ✅ done | `Gravity AI Review Suite.py::step_92_pilots_mirror_quarantine_audit` |
| CI gate for `webapp/` (typecheck + build + vitest) | ✅ done | `.github/workflows/ci.yml`'s `webapp` job |
| PWA test surface beyond the single mock-contract test (screen + live-client tests) | ✅ done | `webapp/src/screens/{Marketplace,PilotDetail,FollowModal,Portfolio,Onboarding}.test.tsx`, `webapp/src/api/client.test.ts`, `webapp/src/format.test.ts`, `webapp/src/onboarding.test.ts` — every screen now has a test file; 100 tests total |
| Verified live cutover (run `pilots_api` + PWA against it, confirm shapes) | ✅ done | see below |

**Why step_92 matters most.** `pilots/mirror.py` is the only Pilot module that emits order
*intents*, yet it had zero Gravity coverage while every other order-adjacent subsystem
(steps 79/80/81) is audited. step_92 pins the broker-quarantine invariant (no
`place_*`/`submit_order`/`*_order` defs, execution reached only via
`execution/queue_builder.py`), Decision D3's `FOLLOW_MIN_CONVICTION == 0.0` floor, the
off/review `allow_place=False` gating, and the honesty/dead-letter contract
(`build_follow_intents` → `[]` on non-positive amount/equity, never raises).

### Live cutover verification (2026-07-14)

Ran `uvicorn api.pilots_api:app` for real (fresh SQLite/no `output/state_snapshot.json` — the
honest cold-start case) and the PWA with `VITE_USE_MOCK=false` against it, driving the full
Marketplace → Pilot Detail → Follow → Portfolio flow in a real browser. `CORS_ALLOWED_ORIGINS`'s
default already covers Vite's `5173` port (`settings.py`) — that part of #254's reconciliation
held up. Three real mock↔live type-contract mismatches surfaced (invisible to `mock.test.ts`
because the mock never exercised the values that differ) and were fixed in
`webapp/src/api/types.ts` + call sites:

- **`Headline.deployable` can be `null` live, not just `boolean`.** `pilots/performance.py`'s
  `pilot_headline()` returns `deployable: None` for a Pilot with no backtest AT ALL (cold start —
  same honesty class as `sharpe`/`dsr`/`pbo`), distinct from `false` for a backtest that ran and
  failed a gate. The mock only ever supplied a concrete `true`/`false`. Runtime behavior was
  already correct (`null` is falsy, so `DeployableBadge`'s ternary and the marketplace's
  `.filter(deployable)` both did the right thing) — only the TS type was lying. Widened to
  `boolean | null` in `types.ts`, `DeployableBadge`'s prop type, and `PerformanceResponse.metrics`
  (same `null`-on-cold-start shape, currently unread by any screen but now type-honest for future
  code).
- **`Follow.status` is `"active"` live, never `"queued"`.** `pilots/follows_store.py`'s real
  vocabulary is `STATUS_ACTIVE="active"` / `STATUS_CANCELLED="cancelled"` — the mock invented
  `"queued"`/`"cancelled"` instead. `Portfolio.tsx`'s active-follows badge only special-cased
  `"queued"` (`badge-warn` + "gated queue" label); a live follow would have silently rendered as a
  plain neutral `"active"` label instead of the intended warning treatment. Fixed the mock to emit
  `"active"` and `Portfolio.tsx` to check for it.
- **Auth is two separate tokens, one shared origin.** `STATE_API_TOKEN` (read, fail-open when
  unset) and `FOLLOW_API_TOKEN` (write, fail-closed) gate different endpoint families, but
  `client.ts` sends exactly one `VITE_API_TOKEN` on every request. Verified working when both are
  configured to the same secret (the common real deployment shape); noting as a known constraint
  rather than a bug to fix — a deployment that deliberately wants DIFFERENT read/write secrets
  can't do that with the current single-token client without a design change.

Post-fix, the full flow (marketplace list → pilot detail → Follow modal submit → Portfolio) ran
against the live server with zero console errors and rendered every cold-start state honestly
(`▲ Not deployable`, "No backtest series yet" with the real persisted reason, "Nothing here yet"
for the account-less Portfolio) — never a fabricated line. `npm run typecheck`/`test`/`build`
stayed green throughout.

## Decisions

- **D1 — namespaces genuinely differ.** A signal `name` (a `SIGNAL_WEIGHTS` key) is not a
  `STRATEGY_REGISTRY` key. `pilots/catalog.py` carries an explicit `validation_strategy_id`
  join so a Pilot never borrows an unrelated strategy's Sharpe; Pilots with no honest
  backtest carry `validation_strategy_id=None`.
- **D2 — honest, harness-persisted equity curve.** `validation/harness.py` persists a real
  downsampled base-100 OOS `equity_curve`; `pilots/performance.py` tail-slices it (an honest
  zoom, never a re-simulation). `curve: null` + `reason` when a Pilot has no backtest.
- **D3 — deliberate Follow keeps every chosen name.** Intent conviction = the Pilot's
  normalized target weight (honest proxy, never inflated); the queue is emitted with
  `min_conviction=0.0` so a deliberate Follow keeps every holding the Pilot selected.
- **D4 — single `VITE_API_TOKEN` for both read and write, accepted (2026-07-14).** The backend
  supports two independently-scoped tokens (`STATE_API_TOKEN` read/fail-open,
  `FOLLOW_API_TOKEN` write/fail-closed — see the live-cutover note above), but `client.ts` sends
  one shared token for both. Splitting the client to carry two tokens would reduce blast radius
  (a leaked read-capable token couldn't also write) and allow independent rotation, but for a
  single-operator deployment hitting their own local backend the risk is low. Decision: leave as
  one token; revisit only if the frontend is ever exposed more broadly or a second consumer needs
  scoped read-only access.
- **D5 — brokerage-connect credential intake is local, single-operator, verify-before-persist
  (2026-07-15).** Onboarding's "Connect brokerage" step was a client-side-only stub (no intake,
  no endpoint) while the read/serialize half (`data/robinhood_portfolio.py`,
  `GET /portfolio`) already existed — this was the actual gap AGENTS.md's safety posture warns
  about ("never log or persist secrets", single-operator/local-first). Scoped narrowly rather
  than building a multi-user encrypted vault: `POST /brokerage/connect` reuses `FOLLOW_API_TOKEN`
  (not a new token — same single-token-client tradeoff as D4) and adds two MORE independent
  gates on top — `settings.BROKERAGE_CONNECT_ENABLED` (new, default `False`; GUI-writable as of
  2026-08-02 by explicit operator decision -- the endpoint remains independently gated by the
  two checks named here regardless) and a loopback-only
  (`127.0.0.1`/`::1`) request check. Credentials are verified with a real read-only Robinhood
  login (`data.robinhood_portfolio.verify_credentials`, never falls back to interactive MFA
  prompting — a headless HTTP request must not block on stdin) BEFORE being written, via a
  dedicated hard-scoped writer (`data/brokerage_credentials.py`, NOT `gui/env_io.py`, which
  exists specifically to refuse secret writes) to the ONE local `.env` file. Never a vault, never
  multi-tenant, never echoed back in any response.
- **D6 — Data & Automation writes reuse `FOLLOW_API_TOKEN`; risk-ordering, not aesthetics,
  decides which endpoints need a second gate (2026-07-16).** `POST /automation/run` and
  `POST /automation/pause` sit behind `require_command_token` (`FOLLOW_API_TOKEN`) ALONE —
  same single-token-client tradeoff as D4/D5 (`client.ts` still sends one shared token; a
  second `VITE_*` token the browser can't route per-endpoint wasn't worth the client
  redesign). This is deliberate, not an oversight: `POST /pilots/{id}/follow` *already*
  writes a real order queue under `FOLLOW_API_TOKEN` alone with no master flag, so gating a
  run trigger or a pause (the SAFE direction) more strictly than the most sensitive endpoint
  already shipped would invert the risk ordering. The two writes that DO get a second gate
  (`settings.AUTOMATION_WRITES_ENABLED`, new, default `False`, deliberately NOT in
  `gui/env_io.py`'s `ALLOWED_KEYS`) are the
  ones with a real persistence/rollback cost: `PUT /automation/schedule/interval` (an `.env`
  edit) and `POST /automation/resume`, which additionally fails 403 whenever
  `settings.ADVISORY_ONLY is False` — remote resume is refused once live order submission is
  enabled; deactivating the kill switch in that state must happen at the console
  (`docs/RUNBOOK.md` §6), never over a possibly-compromised or leaked token.
- **D7 — "re-plan all active follows" was cut; cross-Pilot netting doesn't exist
  (2026-07-16).** The Data & Automation Settings screen's per-pilot "Re-plan" button reuses
  the EXISTING `POST /pilots/{id}/follow` endpoint verbatim — zero new backend code. A
  "re-plan everything at once" endpoint was designed and rejected: `execution/queue_builder.py`
  overwrites the single `output/execution_queue.json` file per call, so a naive loop over
  active follows would leave only the LAST pilot's intents on disk; worse, two Pilots holding
  the same symbol would emit two separate intents for it (`_intent_notify_key` dedupes for
  *notification* purposes, not order-sizing), and `pilots/mirror.py::plan_follow`'s
  `set_mirrored` side effect means an earlier pilot's force-exit drop-attribution gets
  consumed and then silently overwritten before ever reaching disk. None of that is fixable
  without designing real cross-Pilot position netting first — a genuine quant decision in the
  broker-adjacent quarantined code, out of scope for a settings-screen convenience button.
  **Superseded by D8 — that netting now exists.**
- **D8 — cross-Pilot + advisory netting shipped as `execution/compose.py`, resolving D7
  (2026-07-17).** Every source (the advisory pipeline, and each actively-followed Pilot)
  writes its own small JSON file under `output/queue_sources/`; `compose_and_emit()` is now
  the SINGLE writer of `output/execution_queue.json` — `main.py`'s advisory cycle and
  `pilots/mirror.py::plan_follow` both route through it instead of calling
  `execution.queue_builder.emit_execution_queue` directly, closing D7's clobber. Three design
  decisions worth recording:
    - **Net TARGETS, not already-netted deltas.** Two Pilots wanting $3750/$2000 of a symbol
      the follower holds $8000 of net to a single, correctly-sized $2250 trim; summing each
      Pilot's own already-netted delta would instead compute -$10,250 against an $8,000
      position — not just wrong, not even a valid sell size. `pilots/mirror.py`'s
      `_current_target_holdings` was renamed to public `build_follow_targets` (pure
      target-notional math, no account snapshot, no BUY/SELL decision) specifically so this
      netting happens exactly once, centrally, never per-Pilot.
    - **Force-exit under the union is capped by `source_claim`** — the sum, across every
      follow source, of whichever of its current-target or dropped-target row exists for a
      symbol — so a dropped Pilot's force-exit can never sell shares the operator holds for
      reasons unrelated to that follow (manually purchased, or attributed to a Pilot that
      still wants the name).
    - **Advisory always wins outright when present on a symbol** (a product decision, not a
      derived one — confirmed with the operator before implementing): its own recommendation
      is emitted byte-identical to advisory-alone in either direction (BUY or SELL), never
      additively netted with a follow's claim on the same symbol. The overridden follow
      claim's own real rationale is still surfaced (the emitted intent's new `overridden`
      field), so a reviewer sees BOTH sides' reasoning, not just the winning number — but the
      sizing is never blended. This is deliberately the conservative choice: summing two
      independent signals risks stacking into an oversized position, which is never the safe
      direction for money-sizing code.
  A corrupt or stale (`settings.QUEUE_SOURCE_MAX_AGE_SECONDS`, default 7 days) source refuses
  the WHOLE compose (nothing written, the last known-good queue stays in place) rather than
  silently composing on a subset of trustworthy data; a merely MISSING source (a Pilot never
  explicitly followed yet) is excluded and composition proceeds normally.
- **D9 — the daemon's timer interval can be changed live, without a restart
  (2026-07-17).** `PUT /automation/schedule/interval` previously wrote `.env` only and
  always reported `applies: "next_daemon_restart"` — honest, but the docstring itself
  flagged "no runtime setter exists yet — a later phase." That phase shipped:
  `desktop/daemon_runtime.py::OrchestratorDaemon.set_interval()` changes the running
  daemon's cadence directly (creating its timer thread on demand if the daemon started at
  `interval_seconds=0`), reachable over loopback HTTP via `api/control_api.py`'s new
  `PUT /interval` (command-token-gated alone, same posture as `POST /run` — a live setter has
  no persistence to protect, unlike the `.env` write) and `gui/daemon_client.py::set_interval()`.
  `PUT /automation/schedule/interval` now writes `.env` first, UNCONDITIONALLY, then attempts
  the live apply; `applies` is `"immediately"` ONLY when the live daemon actually confirms,
  never inferred from the `.env` write succeeding. All three validators (the daemon setter,
  and both API bodies) delegate to one shared `settings.validate_interval_seconds` /
  `INTERVAL_MIN_SECONDS` (60) / `INTERVAL_MAX_SECONDS` (86400) so they cannot silently drift
  apart — they live in `settings.py` specifically because `control_api.py` and `pilots_api.py`
  can't import each other, and importing `desktop.daemon_runtime` into `pilots_api.py` would
  drag `main_orchestrator` into a module whose own AST guard forbids the heavy engines.

## Webapp ↔ Streamlit parity register (added 2026-07-31)

A companion tracking effort to the makeover above, and the first committed GUI→webapp
migration doc anywhere in this repo — until this section, "parity" in this codebase meant
state-snapshot-writer parity or mock↔live API parity, never Streamlit-vs-webapp feature
parity. The operator's stated target: the Pilots PWA will eventually **replace** the
Streamlit Command Center (`gui/app.py`, 19 tabs — see that file's module docstring), so
every capability gap is a blocker to retirement and gets tracked here rather than assumed
fine. An audit found the Streamlit side registers 19 tabs against the webapp's 31
routes / 22 nav items (`webapp/src/App.tsx`); most functionality is already ported, and
what's left is a short, concentrated list of 15 gaps. Four agents split the list and each
worked on its own branch/PR in parallel; this table is the shared record.

Legend: **◐ partial** · **✗ missing** · **⚠ built but unreachable** · **✅ closed**

| # | Streamlit tab | Webapp home | Status | Owner |
|---|---|---|---|---|
| G1 | Launcher / Gravity Audit / Validation Lab (run triggers) | `Console.tsx` → `/console` | ✅ linked into `NAV_ITEMS` + `OperationsHub` card, restyled off inert Tailwind-ish classes onto `card`/`screen` + `theme.ts` | A |
| G2 | — | `ResearchHub` card list | ✅ now lists all 11 cards matching `NAV_ITEMS`' research section (was 9 — `/sentiment` and `/sector-selection` were missing) | A |
| G3 | — | `/sentiment` `TabGuide` | ✅ added (`sentiment` `TAB_HELP` key + 4 new `GLOSSARY` terms) | A |
| G10 | Help (searchable glossary) | new `/help` (`Help.tsx`) | ✅ added — full-`GLOSSARY` search, no `docs/HOW_TO_GUIDE.md` deep link (the webapp's `GLOSSARY` carries no `guide_anchor` field to link honestly from) | A |
| G7 | Observability (sizing-cap, ETF transmission, heartbeat, strategy P&L) | 7 of ~16 sections | ◐ open | B |
| G12 | Paper Monitor (held-no-signal / signalled-not-held) | — | ✗ open | B |
| G13 | Strategy Matrix (meta-label confidence histogram) | `StrategyMatrix.tsx` | ◐ open | B |
| G14 | Analytics (buying-power overlay) | `Portfolio.tsx` equity curve | ◐ open | B |
| G15 | AI Insights (Claude-vs-Gemini disagreement table) | Gravity chip only | ◐ open — needs investigation first; Streamlit builds this from session-state mirrors of per-symbol AI calls the webapp has no equivalent of | B |
| G5 | Report Library | — | ✗ open | C |
| G6 | Launcher (dead-letter + retry, DB rebuild, briefing) | briefing CLI-only | ◐ / ✗ open | C |
| G11 | Exports (HTML report, signals CSV, decision-log CSV) | — | ✗ open | C |
| G4 | Prompts (Prompt Registry) | CLI-only via `Commands.tsx` | ◐ open — prerequisite fix first: `prompt_registry/registry.py` reads `os.environ` instead of `settings`, the same class of bug this doc's D-decisions and `CLAUDE.md`'s 2026-07 `news_catalyst`/Finnhub fix already document | D |
| G8 | Live Inventory | `UniverseManager`/`UniverseCoverage` in Settings | ◐ open — no Sync-Now write path | D |
| G9 | Market Data | `MarketDataHealth` in `DataExplorer` | ◐ open | D |

Already at good parity, no work needed: Options, Pairs, Settings tunables, AI Control
Center, Pipeline, Attribution, Calibration, Strategy Health, Signal Breakdown, Forecast
Viewer, Sector Selection, Data Explorer, Models, Marketplace/Pilot Detail, Portfolio,
Activity, Agentic Trading, Commands.

**Deliberately not ported** (argued, not merely skipped): `app_shell.py`'s launch stays
copy-only in the command manifest — it pops a native pywebview window on the *server*
host, which a browser click can neither show nor use.

**Agent A scope (this PR) — closed G1, G2, G3, G10; zero backend changes.** Also fixed
`gui/app.py`'s module docstring, which said "Tabs (18, ...)" and omitted the Sentiment
Dynamics tab entirely from its own numbered list — `tab_labels` (the actual registration
list two dozen lines below) has always had 19 entries; the docstring was stale, not the
registration.

**G16 — gotcha found while closing G1, documentation-only (2026-07-31).** Console's job
launchers depend on **three** tokens matching, not the two this doc's Decision D4 already
documents. `webapp/src/api/client.ts` sends exactly one `VITE_API_TOKEN` on every request
regardless of which backend service it's addressed to (same tradeoff D4/D5/D6 already
accept for `pilots_api`'s own two-token split). Console's job creation
(`api.createJob` → `POST /jobs`) is served by the **Control API**
(`api/control_api.py`, port 8601, distinct from `pilots_api`'s port 8602), which imports
`require_orchestrator_command_token as require_command_token` (`api/auth.py`) — gated on
`settings.ORCHESTRATOR_DAEMON_TOKEN`, fail-closed when unset — for `POST /jobs` and
`POST /jobs/{id}/cancel`, while `GET /jobs/{id}` (status polling) is gated on
`require_read_token`, which reads `settings.STATE_API_TOKEN` (the same token
`pilots_api`'s read endpoints already use). So for Console to work end-to-end in a live
deployment, **`STATE_API_TOKEN`, `FOLLOW_API_TOKEN`, and `ORCHESTRATOR_DAEMON_TOKEN` must
all be set to the same value** — an operator who only synced the two tokens D4 names will
see Console's job launchers 401 on creation with no diagnosis path (status polling and
every `pilots_api` read would keep working, which makes the failure read as Console-
specific rather than the shared-token gap it actually is). Recorded here rather than
silently worked around; no code changed for this — a specific 401 hint in `Console.tsx`
pointing at the mismatch would be a reasonable low-cost follow-up for whichever agent
next touches that screen.

**Still open as of this commit: G4–G9, G11–G15**, owned by Agents B/C/D per the 4-agent
plan above. Each ships its own branch/PR and should flip its own rows in this table to
✅ (with a one-line "what changed" note, following G1–G3/G10's pattern above) when it
lands — this table is the shared source of truth, not a snapshot to be recreated per-PR.

## Running it

```bash
# Backend (reads: set STATE_API_TOKEN; follows: set FOLLOW_API_TOKEN to enable)
uvicorn api.pilots_api:app --port 8602

# Frontend PWA (offline mock by default; flip VITE_USE_MOCK=false to go live)
cd webapp
npm install
npm run dev        # http://localhost:5173
npm run test       # Vitest — mock contract, screen tests (Testing Library), live-client (mocked fetch)
npm run typecheck
npm run build      # type-check + production build (+ PWA service worker)
```
