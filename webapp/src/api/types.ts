/**
 * types.ts — TypeScript mirror of api/pilots_api.py response shapes.
 *
 * Sourced from the plan's "Phase 2 — API layer" endpoint contracts. When the
 * live backend lands, these are the single point to reconcile against the real
 * JSON. Nothing else in the app hard-codes a response shape.
 */

export type JobType =
  | "preflight"
  | "pytest"
  | "validation"
  | "verify"
  | "gravity"
  | "advisory"
  | "orchestrator"
  | "command"
  | "train_meta"
  | "train_lgbm";

export interface CronJob {
  title: string;
  description: string;
  schedule: string;
  command: string;
}

export interface CronStatus {
  jobs: CronJob[];
  error?: string;
}

export interface JobRecord {
  job_id: string;
  job_type: JobType;
  status: string;
  exit_code?: number | null;
  is_running?: boolean;
  cancellable: boolean;
  /** Only set for job_type === "command" -- the manifest command name that
   *  was launched (e.g. "validation.harness"). null/undefined for every
   *  other job type, which has exactly one instance so job_type alone is
   *  already an unambiguous label. */
  command_name?: string | null;
  /** ISO 8601 timestamp captured when the job was launched, for `timeAgo()`. */
  created_at?: string;
}

/**
 * One "This Week's Digest" pick (`GET /pilots/weekly-digest`,
 * `pilots/weekly_digest.py`). `selection_type` names which rule picked
 * this symbol ("Personalized" | "Sector Gap" | "Today's Radar") --
 * `confidence_tier` ("high" | "medium" | "low") is a SEPARATE, honest
 * signal of how strong that pick is, per the implementation plan's §4
 * fallback ladder -- render both, never collapse one into the other.
 */
export interface DigestItem {
  symbol: string;
  reason: string;
  selection_type: string;
  confidence_tier: string;
}

/**
 * `GET /pilots/weekly-digest` response. `personalization_active` is true
 * only when the view-tracking log actually had enough real history this
 * cycle to personalize -- false means the digest fell back to a lower rung
 * of the honest fallback ladder (e.g. plain Today's Radar top-N). `reason`
 * carries the honest, server-templated explanation whenever `items` is
 * empty OR `personalization_active` is false; it is `null` only on the
 * normal happy path (items non-empty AND personalization active) --
 * CONSTRAINT #4, never fabricate a confident-looking digest.
 */
export interface DigestPayload {
  items: DigestItem[];
  generated_at: string;
  personalization_active: boolean;
  reason: string | null;
}

/**
 * POST /jobs params for `job_type: "command"` — executes a command composed
 * by the Commands screen's autocomplete bar via the backend's gated
 * `COMMAND_EXECUTION_ENABLED` path. `confirm` is sent `true` once the operator
 * has clicked through the Run control (plain Run for a non-high-stakes
 * command, or the confirmation dialog's "Yes, run it" for one flagged by
 * `commandParse.ts`'s `highStakesReason`) — the server re-derives whether
 * confirmation was actually required and is the enforcing authority either
 * way, this is not a trust-the-client flag.
 */
export interface CommandJobParams {
  command: string;
  subcommand?: string | null;
  args: string[];
  confirm?: boolean;
}

export interface RestartDaemonResult {
  restarting: boolean;
  message: string;
}

export type PilotCategory =
  | "Momentum"
  | "Mean Reversion"
  | "Factor"
  | "Blend"
  | "Macro"
  | "Risk"
  | "Sentiment"
  | "Forecast"
  | "Options";

/**
 * Honest, PBO/DSR-gated backtest headline from reports/<id>_validation_summary.json.
 * `deployable` is `null` (not `false`) for a Pilot with no backtest yet at all
 * (`pilots/performance.py::pilot_headline` — cold start, same honesty class as
 * the other four fields) — distinct from a real backtest that failed a gate
 * (`false`). Treat both as "not deployable" for display; don't conflate them
 * with a strict `=== false` check.
 */
/**
 * What a recorded PBO is based on (validation/pbo_basis.py). `"single_trial"`:
 * one trial (n_trials <= 1), so the PBO is the documented 0.0 convention — it
 * still passes the PBO gate, but it is NOT a measurement; render
 * "— (single trial)" (`format.ts::fmtPbo`), never 0.00. `"cpcv"`: a real CPCV
 * rank statistic. `null`/absent: the trial count is unknown (an older record)
 * or the PBO itself is null/NaN (unmeasured: the gate failed closed, so it is
 * never the single-trial convention; `isSingleTrialPbo` also checks the value).
 */
export type PboBasis = "single_trial" | "cpcv";

export interface Headline {
  sharpe: number | null;
  dsr: number | null;
  pbo: number | null;
  /** See `PboBasis`. Absent/null = unknown. */
  pbo_basis?: PboBasis | null;
  max_drawdown: number | null; // fraction, e.g. 0.18 = 18%
  deployable: boolean | null;
  stress_gate_passed?: boolean | null;
}

/** GET /pilots — marketplace list item. */
export interface PilotSummary {
  id: string;
  name: string;
  category: PilotCategory;
  description: string;
  headline: Headline;
  holdings_count: number;
  top_holdings: Holding[];
  long_only: boolean;
}

export interface Holding {
  symbol: string;
  name: string;
  sector: string;
  weight: number; // normalized target weight, fraction summing to ~1
  score: number; // blended signal score
  price: number | null; // null when no live quote
  action: string | null; // null when advisory data isn't available for this symbol
  buy_range: string | null;
  sell_range: string | null;
  conviction: number | null;
  /**
   * ML meta-labeler gate output (roughly [0,1]) this holding's position
   * sizing was scaled by. `0` is a real, meaningful value (a hard gate can
   * zero it); `null` means it wasn't computed this cycle — never a
   * fabricated default.
   */
  meta_label_composite: number | null;
}

export interface SectorSlice {
  sector: string;
  weight: number; // fraction
}

export type TradeSide = "ENTER" | "EXIT" | "REWEIGHT";

export interface PilotTrade {
  date: string; // ISO date
  symbol: string;
  side: TradeSide;
  weight_delta: number; // signed change in target weight
  sector?: string;
}

/**
 * `GET /pilots/{id}`'s news-coverage summary — how much archived headline
 * sentiment backs this Pilot's `news_catalyst`-weighted holdings. Not every
 * Pilot uses the news-catalyst signal, so this is `null` (never a fabricated
 * zero) for a Pilot whose strategy doesn't weight news at all — the same
 * generic, not-special-cased treatment the real backend applies to any Pilot.
 */
export interface NewsCoverage {
  archived_score_count: number;
  headline_volume_7d: number;
  universe_score_distribution: { positive: number; neutral: number; negative: number };
}

/** GET /pilots/{id} — full detail. */
export interface PilotDetail extends PilotSummary {
  holdings: Holding[];
  sector_allocation: SectorSlice[];
  recent_trades: PilotTrade[];
  /**
   * Why `recent_trades` is empty or partial (`pilots/scoring.py::pilot_trades_status`):
   * no snapshot history yet, fewer than two snapshots in the window, some snapshot
   * files unreadable, or the history could not be read. `null` = two or more
   * snapshots were read, so an empty list really means "holdings did not change".
   */
  recent_trades_reason?: string | null;
  as_of: string | null; // ISO timestamp of the snapshot the holdings came from
  news_coverage: NewsCoverage | null;
  /** Present when the Pilot has no snapshot yet (honest cold-start reason). */
  reason?: string | null;
}

/** POST /pilots/{id}/simulate request body — hypothetical allocation size. */
export interface PilotSimulationRequest {
  allocation_amount: number;
}

/**
 * POST /pilots/{id}/simulate result — "what if I allocated $X to this
 * Pilot" projection. `current`/`projected` are genuinely DIFFERENT numbers
 * computed per-Pilot and per-allocation-size (the specific fabrication bug
 * this feature rebuild exists to fix was a mock that returned the identical
 * delta for every Pilot). `heat_pct_projected` is always `null` — projecting
 * portfolio-wide heat requires the full live portfolio context this
 * endpoint doesn't have, so it is never guessed. `reason` is non-null only
 * when the projection is degraded (e.g. no backtest series for this Pilot).
 */
export interface PilotSimulationResult {
  pilot_id: string;
  current: { sharpe_ratio: number | null; max_drawdown: number | null };
  projected: { sharpe_ratio: number | null; max_drawdown: number | null };
  heat_pct_current: number | null;
  heat_pct_projected: null;
  coverage: { symbols_covered: number; symbols_total: number };
  reason: string | null;
}

export type PerfRange = "1W" | "1M" | "3M" | "6M" | "1Y" | "2Y";

export interface CurvePoint {
  date: string; // ISO date
  value: number; // indexed equity (base 100) or cumulative return
}

/** GET /pilots/{id}/performance — metrics + curve|null (never fabricated). */
export interface PerformanceResponse {
  range: PerfRange;
  // null when the Pilot has no validation summary at all (`pilots/performance.py`
  // — the same cold-start case that leaves `curve`/`reason` unavailable too).
  metrics: Headline | null;
  curve: CurvePoint[] | null;
  benchmark: CurvePoint[] | null;
  // SEPARATE, explicitly-labeled SPY (broad-market) overlay — distinct from
  // `benchmark` (the strategy's own underlying). null when SPY was unavailable
  // or the underlying already IS SPY (redundant); never fabricated.
  macro_benchmark: CurvePoint[] | null;
  // Honest disclosure when the persisted SPY overlay's real data trails the
  // Pilot's own track record by more than a few calendar days (e.g. a report
  // persisted before the macro-benchmark fetch became FMP-primary). null when
  // not applicable (in sync, or macro_benchmark itself is null).
  macro_benchmark_note?: string | null;
  reason?: string; // present when curve is null ("no backtest series yet")
}

/** GET /portfolio — serialized AccountSnapshot. */
export interface PortfolioPositionView {
  symbol: string;
  qty: number;
  avg_cost: number | null;
  current_price: number | null;
  market_value: number | null;
  unrealized_pl: number | null;
  unrealized_pl_pct: number | null;
  name?: string;
}

export interface Portfolio {
  total_equity: number | null;
  buying_power: number | null;
  /** null when any position has no finite unrealized P/L (never a partial sum). */
  total_unrealized_pl: number | null;
  /** How many positions lack a finite unrealized P/L (why the total is null). */
  unrealized_pl_missing_count?: number;
  total_dividends: number | null;
  position_count: number;
  positions: PortfolioPositionView[];
  fetched_at: string | null;
  source: string; // "db" | "cache" | "live" | "unavailable"
  // Freshness fields emitted by GET /portfolio (api/pilots_api.py). Optional so
  // the mock (which omits them) still satisfies the type.
  is_stale?: boolean;
  age_hours?: number;
}

/** GET /symbols/{ticker} — one row of the reverse cross-link "which Pilots hold this symbol." */
export interface SymbolHeldBy {
  pilot_id: string;
  name: string;
  weight: number; // this symbol's normalized target weight within that Pilot (fraction)
}

/**
 * One row of the tracked-symbol universe (`GET /universe`) that powers the
 * symbol autocomplete. `action` is the latest holding-aware advisory action
 * (falling back to the raw signal action) — `null` when the snapshot carries
 * neither (NEVER fabricated). It only decorates the suggestion; every `symbol`
 * resolves to a real `GET /symbols/{ticker}` detail page.
 */
export interface UniverseSymbol {
  symbol: string;
  action: string | null;
  /** Words to show instead of `action` ("Watch only: not proven" for an unproven BUY). Null/absent: show `action`. */
  headline?: string | null;
}

export interface UniverseResponse {
  symbols: UniverseSymbol[];
}

/**
 * One `GET /data/symbol-search` result row — mirrors
 * `data.fmp_screener.search_symbols`'s reshaped dict exactly. Independent of
 * the platform's tracked watchlist/pipeline universe (backed by FMP's real
 * `/search-name`/`/search-symbol`). Any field FMP didn't return is `null`,
 * never fabricated.
 */
export interface SymbolSearchResult {
  symbol: string;
  name: string | null;
  currency: string | null;
  exchange: string | null;
  exchange_full_name: string | null;
}

export interface SymbolSearchResponse {
  query: string;
  results: SymbolSearchResult[];
  reason: string | null;
}

/** All fields optional — only non-omitted ones are sent to `GET /data/screener`. */
export interface ScreenerFilters {
  sector?: string;
  industry?: string;
  marketCapMoreThan?: number;
  marketCapLowerThan?: number;
  priceMoreThan?: number;
  priceLowerThan?: number;
  betaMoreThan?: number;
  betaLowerThan?: number;
  dividendMoreThan?: number;
  dividendLowerThan?: number;
  volumeMoreThan?: number;
  exchange?: string;
  country?: string;
  isActivelyTrading?: boolean;
  excludeFunds?: boolean;
  limit?: number;
  page?: number;
}

/**
 * One `GET /data/screener` result row — mirrors
 * `data.fmp_screener.screen_companies`'s reshaped dict exactly (backed by
 * FMP's real `/company-screener`). Any field FMP didn't return is
 * `null`, never fabricated.
 */
export interface ScreenerResult {
  symbol: string;
  company_name: string | null;
  market_cap: number | null;
  sector: string | null;
  industry: string | null;
  beta: number | null;
  price: number | null;
  last_annual_dividend: number | null;
  volume: number | null;
  exchange: string | null;
  exchange_short_name: string | null;
  country: string | null;
  is_etf: boolean | null;
  is_fund: boolean | null;
  is_actively_trading: boolean | null;
}

export interface ScreenerResultsResponse {
  results: ScreenerResult[];
  reason: string | null;
}

/** `GET /data/screener/filters`'s sector/industry enum lists for the filter dropdowns. */
export interface ScreenerFilterOptions {
  sectors: string[];
  industries: string[];
}

/**
 * `POST /data/backfill/{symbol}` result — mirrors `api.data_api.trigger_symbol_backfill`'s
 * response exactly. A "spot data download": forces a full bar backfill for
 * one arbitrary symbol into local storage, rather than waiting for it to
 * happen lazily as a side effect of some other read. `status: "no_data"`
 * (never a fabricated `"ok"`) covers an unknown ticker, a provider outage,
 * or any other unexpected failure — `rows_persisted` is `0` and
 * `last_bar_date` is `null` in that case (CONSTRAINT #4).
 */
export interface SymbolBackfillResult {
  symbol: string;
  rows_persisted: number;
  last_bar_date: string | null;
  status: "ok" | "no_data";
}

/** One coverage-status bucket — mirrors data.portfolio_sync.CoverageStatus's values exactly. */
export type CoverageStatus = "full" | "stale" | "quotes_only" | "equity_only" | "uncovered" | "unknown";

/**
 * One entry of `GET /data/sync-report`'s `symbols` map — mirrors
 * `data.portfolio_sync.SymbolStatus.to_dict()` exactly. `quantity` is a real
 * `0.0` for a genuinely un-held symbol (not a null-worthy "unknown"), and
 * `null` for a HELD symbol whose share count is unknown (Robinhood / the stored
 * snapshot gave none; its `market_value` is then `null` too unless Robinhood
 * reported one); every other numeric leaf is `null` when the live probe didn't
 * resolve it (e.g. no quote for an EQUITY_ONLY symbol) — never a fabricated
 * 0.0 (CONSTRAINT #4).
 */
export interface SyncReportSymbol {
  symbol: string;
  coverage: CoverageStatus;
  held: boolean;
  quantity: number | null;
  avg_cost: number | null;
  current_price: number | null;
  cost_basis_delta_per_share: number | null;
  market_value: number | null;
  is_stale_quote: boolean;
  quote_source: string;
  has_fundamentals: boolean;
  forecast_available: boolean;
  watchlists: string[];
  diagnostic: string;
  /**
   * How many of this symbol's most recent per-cycle ratings
   * (`rating.symbol_rating_store.SymbolRatingStore.get_consecutive_bad_cycles`)
   * were consecutively BAD. Optional: older cached responses / the mock API
   * may not always populate this — `undefined`/`null` means "no rating
   * history available", not zero.
   */
  rating_consecutive_bad_cycles?: number | null;
  /**
   * True when the platform's symbol-rating auto-drop rule would currently
   * exclude this symbol (non-held, consecutive-BAD streak at/above
   * `SYMBOL_RATING_DROP_THRESHOLD_CYCLES`) — mirrors
   * `SymbolRatingStore.get_excluded_symbols`. Optional for the same reason
   * as `rating_consecutive_bad_cycles` above.
   */
  rating_excluded?: boolean;
}

/**
 * GET /data/sync-report — live portfolio & watchlist coverage-reconciliation
 * report (holdings ∪ Robinhood/file watchlists), computed fresh on every call
 * from `data.portfolio_sync.build_sync_report` — NOT read from a GUI-only
 * cache file, so this also works on a headless deploy where nobody has ever
 * run `streamlit run gui/app.py`. `symbols` is keyed by ticker; an empty map
 * is a genuine "nothing tracked yet" state (no held positions, no Robinhood/
 * file watchlists) — this live endpoint has no persisted-cache "cold start"
 * concept the way a GUI-cache reader would.
 */
export interface SyncReportResponse {
  generated_at: string;
  positions: string[];
  watchlists: Record<string, string[]>;
  symbols: Record<string, SyncReportSymbol>;
  provider_source: string;
  fundamentals_source: string;
}

/**
 * POST /universe/{symbol}/reinclude — manual escape hatch that breaks a
 * symbol's consecutive-BAD rating streak (`rating.symbol_rating_store.
 * SymbolRatingStore.reinclude`), undoing an automated symbol-rating
 * exclusion. Never places an order; downstream buy eligibility still runs
 * through the platform's normal scoring/sizing/risk-gate pipeline.
 */
export interface SymbolReincludeResult {
  symbol: string;
  reincluded: boolean;
}

/**
 * One symbol's latest quote from `GET /data/quotes?symbols=...`
 * (`api/data_api.py`, backed by `data.market_data.CompositeProvider`).
 * `is_stale` is `true` on every yfinance-sourced quote by design (~15 min
 * delayed feed); `false` only when the provider reports the quote as real-time. Every numeric
 * leaf is `null` when the provider didn't return it (NEVER a fabricated 0 —
 * CONSTRAINT #4).
 */
export interface Quote {
  symbol: string;
  price: number | null;
  bid: number | null;
  ask: number | null;
  timestamp: string | null; // ISO 8601 UTC
  is_stale: boolean;
  source: string;
}

/**
 * `GET /data/quotes` response: keyed by the (uppercased) requested symbol.
 * A symbol the provider couldn't resolve for ANY reason (rate-limited,
 * delisted, network error, ...) is simply OMITTED from this dict — the
 * endpoint dead-letters per-symbol rather than failing the whole request or
 * returning a placeholder row (CONSTRAINT #4). Callers must treat a missing
 * key as "unreachable", never assume success.
 */
export type QuotesResponse = Record<string, Quote>;

/**
 * GET /recommendations — the platform's current BUY picks from the latest
 * snapshot, ranked by conviction (then score). One clickable "here's what we'd
 * buy" row per pick. Every numeric leaf is `null` when the snapshot couldn't
 * compute it (NEVER a fabricated 0 — CONSTRAINT #4): `conviction` is a [0,1]
 * fraction, `score` the composite signal score, `price` the last close (a
 * non-positive placeholder is nulled server-side), `buy_range` a pre-formatted
 * display string (e.g. "Buy Zone: $210.00 - $222.00").
 */
export interface Recommendation {
  symbol: string;
  action: string | null;
  /** Words to show instead of `action` ("Watch only: not proven" for an unproven BUY). Null/absent: show `action`. */
  headline?: string | null;
  /** One sentence on why the call is, or isn't, proven. */
  evidence_note?: string | null;
  conviction: number | null;
  score: number | null;
  buy_range: string | null;
  sector: string | null;
  price: number | null;
}

export interface RecommendationsResponse {
  recommendations: Recommendation[];
  count: number;
  /** Snapshot timestamp the picks reflect; `null` on a cold start. */
  as_of: string | null;
  /** Honest "nothing yet" note when `recommendations` is empty, else `null`. */
  reason: string | null;
}

/**
 * GET /data/universe — the operator's raw configured ticker universe
 * (`settings.DEFAULT_TICKERS`) from the data API. A plain string list, distinct
 * from the pilots `UniverseResponse` (which decorates each symbol with an
 * advisory action for autocomplete). This is what the Data Explorer's
 * add/remove control reads and PUTs back.
 *
 * `symbols`/`count` are DEFAULT_TICKERS as configured -- NOT necessarily what
 * the pipeline evaluates each cycle (see
 * `docs/known_issues/universe_count_reporting_mismatch.md`).
 * `effective_symbols`/`effective_count`/`default_tickers_is_fallback`/`note`
 * report a conservative (held-positions-excluded) preview of the REAL
 * fallback-only selection `data.portfolio_sync.compute_tracked_universe()`
 * makes: DEFAULT_TICKERS drives the pipeline only when watchlist/discovery
 * are both empty. Optional so an older mock/backend pairing still typechecks.
 */
export interface UniverseListResponse {
  symbols: string[];
  count: number;
  effective_symbols?: string[];
  effective_count?: number;
  default_tickers_is_fallback?: boolean;
  note?: string;
}

/**
 * GET /thresholds — deployability-gate and position-sizing thresholds,
 * live-imported on the backend from `validation.thresholds` / `settings`
 * (never re-typed as literals there). Powers the education panels'
 * (`TabGuide`/`helpContent.ts`) live-value glossary entries so the PWA quotes
 * the SAME numbers the validation harness actually enforces. Config constants,
 * not persisted state — always available, no honest-empty case.
 */
export interface Thresholds {
  pbo_max: number;
  dsr_min: number;
  net_sharpe_min: number;
  max_drawdown_max: number;
  stress_max_drawdown: number;
  kelly_fraction: number;
  kelly_cap: number;
  /** Live settings.ROBINHOOD_MAX_NOTIONAL_PER_ORDER — USD cap per gated queue order (0 = unset). */
  robinhood_max_notional_per_order: number;
  /** Live settings.AGENTIC_MAX_CANDIDATES — cap on GET /agentic/discovery's candidate list. */
  agentic_max_candidates: number;
  /** Live settings.DISCOVERY_AUTO_WATCH_MAX_ACTIVE / _SELL_DAYS. null/absent = unavailable, shown as "—". */
  discovery_auto_watch_max_active?: number | null;
  discovery_auto_watch_sell_days?: number | null;
  /**
   * Live shared.help_content.MODEL_RETRAIN_WINDOW_DAYS — the same constant
   * ml.meta_labeling.MetaLabeler.needs_retrain() uses. Display-text only: the
   * Models screen's per-model `needs_retrain`/`age_days` flag (GET /models)
   * is already computed server-side against this same constant — this key
   * exists so static explainer copy can quote the window without a literal.
   */
  retrain_window_days: number;
  /**
   * Live settings.FORECAST_NAIVE_GATE_MIN_IMPROVEMENT (forecasting rebuild F3/F6a):
   * a model is admitted to the gated blend only if its median |log error| is at
   * most naive's x (1 - this). Help text quotes it instead of a literal.
   */
  forecast_gate_min_improvement: number;
  /** Live settings.FORECAST_NAIVE_GATE_MIN_OBS — scored daily pairs a model needs before the gate can admit it. */
  forecast_gate_min_obs: number;
  /** Live settings.FORECAST_NAIVE_GATE_MAX_P_VALUE; 1 = no significance test. Absent on an older backend. */
  forecast_gate_max_p?: number;
  /**
   * Dynamic signal weights (live settings). `null`/absent when the backend has
   * no such setting yet — help text then shows "—", never a guessed value.
   */
  dynamic_weights_min_multiplier?: number | null;
  dynamic_weights_ic_horizon_days?: number | null;
  dynamic_weights_ic_window_days?: number | null;
  /** Extended-hours paper fills (live settings.PAPER_EXT_*). null/absent = unavailable, shown as "—". */
  paper_ext_max_spread_bps?: number | null;
  paper_ext_limit_buffer_bps?: number | null;
  paper_ext_max_quote_age_seconds?: number | null;
  /** Extended-hours exit limit buffer (PAPER_EXT_EXIT_LIMIT_BUFFER_BPS); null on a backend that predates it. */
  paper_ext_exit_limit_buffer_bps?: number | null;
  /** Live paper-account seed and sleeve budgets (settings.*_CASH). */
  fmp_paper_starting_cash?: number | null;
  forward_test_sleeve_cash?: number | null;
  module_sleeve_cash?: number | null;
  rule_arm_sleeve_cash?: number | null;
}

/**
 * GET /symbols/{ticker} — grouped per-symbol data from the persisted state
 * snapshot, plus the reverse cross-link. Every factor/risk leaf the active
 * snapshot writer could not compute is `null` (NEVER a fabricated 0) so the UI
 * renders "—". `ranges.*` are pre-formatted display strings (e.g.
 * "Buy Zone: $210.00 - $222.00"), not tuples. `score_components` is nested in
 * `factors`. Single point of reconciliation against the live JSON.
 */
export interface SymbolDetail {
  symbol: string;
  as_of: string | null;
  reason: string | null;
  identity: {
    sector: string | null;
    price: number | null;
    action: string | null;
    /** Words to show instead of `action` ("Watch only: not proven" for an unproven BUY). Null/absent: show `action`. */
    headline?: string | null;
    shares: number | null;
  };
  advisory: {
    action: string | null;
    /** Words to show instead of `action` ("Watch only: not proven" for an unproven BUY). Null/absent: show `action`. */
    headline?: string | null;
    /** One sentence on why the call is, or isn't, proven. */
    evidence_note?: string | null;
    conviction: number | null;
    position_pct: number | null;
    rationale: string | null;
    kelly_target: number | null;
    score: number | null;
  };
  factors: {
    value_z: number | null;
    quality_z: number | null;
    lowvol_z: number | null;
    size_z: number | null;
    multifactor_composite: number | null;
    xsec_12_1m: number | null;
    xsec_momentum_rank: number | null;
    score_components: Record<string, number> | null;
  };
  ranges: {
    buy_range: string | null;
    sell_range: string | null;
  };
  risk: {
    news_sentiment: number | null;
    covar_proxy: number | null;
    realized_slippage: number | null;
    mfe: number | null;
    mae: number | null;
    edge_ratio: number | null;
    hmm_risk_on: number | null;
    macro_status: string | null;
  };
  /**
   * Position-sizing decomposition — Kelly Target before vs. after the HMM
   * regime multiplier + meta-label composite were applied (ports
   * `gui/panels/strategy_matrix.py::_render_regime_multiplier_impact`).
   * `0` is a real, meaningful value for every leaf here (e.g. a MetaLabeler
   * hard-gating a signal to `meta_label_composite: 0`) — never treat it as
   * falsy/absent. `null` means the active snapshot writer didn't compute it.
   */
  sizing: {
    kelly_target_pre_regime: number | null;
    kelly_target_post_regime: number | null;
    regime_multiplier: number | null;
    meta_label_composite: number | null;
    max_position_weight: number;
  };
  held_by_pilots: SymbolHeldBy[];
}

/**
 * GET /symbols/compare — one row of the symbol-vs-symbol comparison, the API
 * counterpart of the legacy Streamlit Strategy Matrix's "Symbol Comparison"
 * table (`gui/panels/strategy_matrix.py::_render_symbol_comparison`). Every
 * numeric/string leaf is `null` when the active snapshot writer never
 * computed it — NEVER a fabricated default (CONSTRAINT #4).
 * `meta_label_composite`/`regime_multiplier` are persisted by BOTH snapshot
 * writers (advisory and orchestrator), but `null` is still expected/honest —
 * not a bug — whenever the strategy engine didn't produce a value for that
 * symbol this cycle.
 *
 * `found: false` means the requested ticker isn't in the latest snapshot
 * (typo, or it rolled out of the tracked universe this cycle) — every other
 * leaf is `null` and `reason` explains why. This is NOT an error; the row
 * still renders (with dashes) alongside the symbols that did resolve.
 */
export interface SymbolCompareRow {
  symbol: string;
  found: boolean;
  reason: string | null;
  score: number | null;
  action: string | null;
  /** Words to show instead of `action` ("Watch only: not proven" for an unproven BUY). Null/absent: show `action`. */
  headline?: string | null;
  kelly_target: number | null;
  conviction: number | null;
  garch_vol: number | null;
  meta_label_composite: number | null;
  regime_multiplier: number | null;
  score_components: Record<string, number> | null;
  /**
   * Sector name straight off the same signals[] entry (mirrors
   * SymbolDetail's identity.sector). `sector_pe`/`sector_change_pct` are
   * attached from ONE bulk HistoricalStore.get_sector_snapshots() call per
   * request (never per symbol) -- diagnostic valuation CONTEXT, distinct
   * from the symbol's own individual P/E (fetched client-side per symbol
   * from GET /data/fundamentals/{symbol} -- see SymbolComparison.tsx).
   * `null` when the symbol has no sector, the sector has no snapshot (e.g.
   * FMP_SECTOR_SNAPSHOT_ENABLED is off), or the bulk fetch itself failed --
   * never a fabricated/neighboring-sector value (CONSTRAINT #4).
   */
  sector: string | null;
  sector_pe: number | null;
  sector_change_pct: number | null;
}

/**
 * GET /symbols/compare — 2-5 symbols side by side. `as_of` is the snapshot
 * timestamp the comparison reflects; `null` on a cold start (no snapshot
 * yet), in which case every row in `symbols` is honestly `found: false`.
 * `modules` is the sorted union of every FOUND symbol's `score_components`
 * keys — the shared x-axis for a grouped bar chart so a symbol whose
 * aggregator skipped a module this cycle still lines up against the others.
 */
export interface SymbolCompareResponse {
  as_of: string | null;
  symbols: SymbolCompareRow[];
  modules: string[];
}

/** GET /brokerage/status — whether local RH credentials are configured. */
export interface BrokerageStatus {
  connected: boolean;
  has_account_snapshot: boolean;
  /** Read-only mirror of the live `settings.ROBINHOOD_AUTO_REFRESH_ENABLED`
   *  server gate -- the same value `data/robinhood_portfolio.py` branches on
   *  for its Tier-3 login. No write path: this is `.env`-only, applies on
   *  next daemon restart. */
  auto_refresh_enabled: boolean;
}

/**
 * POST /brokerage/connect body. Sent only over a loopback connection to the
 * operator's own local backend — see api/pilots_api.py's module docstring for
 * the three independent server-side gates (BROKERAGE_CONNECT_ENABLED,
 * FOLLOW_API_TOKEN, loopback-only). Never persisted client-side.
 *
 * No `mfa_code` — Robinhood login is device-approval PUSH now (the operator
 * taps "approve" in the Robinhood mobile app), not a typed 6-digit TOTP code.
 * The backend confirms/denies this asynchronously; see `BrokerageLoginJob`.
 */
export interface BrokerageConnectRequest {
  username: string;
  password: string;
}

/** POST /brokerage/disconnect response. */
export interface BrokerageDisconnectResult {
  connected: boolean;
}

/** `POST /brokerage/{connect,refresh}` and `GET
 * /brokerage/login/status/{job_id}` all report the SAME job shape. */
export type BrokerageLoginMode = "connect" | "refresh";

/**
 * "running" is the only state where `phase` is meaningful; only "failed" |
 * "timeout" | "cancelled" ever carry a non-null `error_code`.
 */
export type BrokerageLoginState = "running" | "succeeded" | "failed" | "timeout" | "cancelled";

/** Only meaningful while `state === "running"`. */
export type BrokerageLoginPhase =
  | "starting"
  | "authenticating"
  | "awaiting_approval"
  | "verifying"
  | "fetching_snapshot"
  | "fetching_orders"
  | "done";

export type BrokerageLoginErrorCode =
  | null
  | "no_credentials"
  | "challenge_unsupported"
  | "auth_failed"
  | "child_start_failed"
  | "timeout"
  | "cancelled";

/**
 * `POST /brokerage/connect` / `POST /brokerage/refresh` (202) and `GET
 * /brokerage/login/status/{job_id}` all return this shape — an async
 * device-approval-push login job, polled to completion rather than verified
 * synchronously (the operator approves in the Robinhood mobile app; there is
 * no 6-digit code to submit). `seconds_remaining` counts down from the
 * server's own login deadline and is RE-SYNCED on every poll — never a
 * free-running client-side timer, so a wedged backend can't show a
 * plausible-looking countdown for a job that isn't actually progressing.
 *
 * `connected` is true only once RH_USERNAME/RH_PASSWORD have actually been
 * persisted server-side (only ever happens after a "connect" job reaches
 * `state: "succeeded"`); `has_account_snapshot` is independent of this job
 * (whether an account snapshot already exists in the DB at all).
 *
 * Honesty note: a "timeout" is NEVER presented as "you denied the login" —
 * the backend's login library has no separate code path for a denied push
 * vs. one simply never seen, so this type (and every UI reading it) must not
 * invent that distinction either.
 */
export interface BrokerageLoginJob {
  job_id: string;
  mode: BrokerageLoginMode;
  state: BrokerageLoginState;
  phase: BrokerageLoginPhase;
  error_code: BrokerageLoginErrorCode;
  seconds_remaining: number;
  connected: boolean;
  has_account_snapshot: boolean;
}

/**
 * POST /brokerage/login/cancel/{job_id} response — the job shape plus an
 * honest `cancelled` flag (`false` if the kill could not be confirmed
 * server-side, NOT assumed true just because the request itself succeeded).
 */
export interface BrokerageLoginCancelResult extends BrokerageLoginJob {
  cancelled: boolean;
}

/**
 * POST /brokerage/refresh response — starts an async live Robinhood
 * re-login + account-snapshot fetch bypassing the daily cache (the same
 * device-approval login the daemon's scheduled login runs when
 * `ROBINHOOD_SCHEDULED_LOGIN_ENABLED` is on), polled the same way `connectBrokerage`'s
 * job is (see `BrokerageLoginJob`) — no separate synchronous `Portfolio`
 * result anymore; re-fetch `GET /portfolio` once the job succeeds if the
 * refreshed figures themselves are needed.
 */
export type BrokerageRefreshResult = BrokerageLoginJob;

// ---------------------------------------------------------------------------
// GET /llm/status — LLM provider configuration + last-real-call telemetry.
// Never probes a provider; never carries a key, prefix, or fingerprint. A null
// verdict means "no call has been made with the current key yet" (the expected
// state with LLM commentary off by default), NOT "broken". All copy the UI
// renders from this is past-tense and timestamped.
// ---------------------------------------------------------------------------

export type LlmProviderName = "claude" | "gemini" | "openai";
export type LlmErrorKind =
  | "auth"
  | "rate_limit"
  | "network"
  | "timeout"
  | "schema"
  | "unknown";
/**
 * "last_call" — a current, claimable verdict.
 * "none"      — no call ever recorded for this provider.
 * "key_rotated" — a verdict exists but for a DIFFERENT key; every field is
 *   nulled (it isn't about the current key at all).
 * "expired"   — a TRANSIENT verdict older than the age bound; fields are
 *   RETAINED (same key, just old) and rendered muted, not as a current claim.
 */
export type LlmTelemetrySource = "last_call" | "none" | "key_rotated" | "expired";
export type LlmCapabilityStatus =
  | "ready"
  | "disabled"
  | "missing_key"
  | "invalid_key"
  | "not_built";

/** One provider's last-real-call verdict. All fields null when source != "last_call". */
export interface LlmProviderTelemetry {
  provider: LlmProviderName;
  ok: boolean | null;
  error_kind: LlmErrorKind | null;
  exception_type: string | null;
  http_status: number | null;
  checked_at: string | null;
  age_seconds: number | null;
  source: LlmTelemetrySource;
}

/** One AI capability's config + readiness row. */
export interface LlmCapabilityRow {
  key: string;
  label: string;
  trigger: "on_demand" | "scheduled";
  /** The .env key a toggle write (PUT /llm/setting) flips; null = read-only row. */
  toggle_key: string | null;
  /**
   * The .env key a provider-selector write (PUT /llm/setting) sets, when this
   * capability supports flexible per-job routing (either Claude or Gemini may
   * serve rationale/alert commentary, OpenAI or Gemini may serve Opal). null =
   * this capability has a fixed provider (Gravity runner, chart vision).
   */
  provider_selector_setting: string | null;
  provider_keys: string[];
  active_provider: LlmProviderName | null;
  /** Non-null ⇒ this provider's key was rejected on the last REAL call. */
  invalid_provider: LlmProviderName | null;
  enabled: boolean;
  key_present: boolean;
  built: boolean;
  status: LlmCapabilityStatus;
}

/** GET /llm/status full response. `attention` is server-computed. */
export interface LlmStatus {
  capabilities: LlmCapabilityRow[];
  capabilities_source: string;
  providers: Record<LlmProviderName, LlmProviderTelemetry>;
  providers_source: string;
  telemetry_note: string;
  attention: boolean;
  attention_reason: "invalid_key" | "missing_key" | null;
  /** Tracks LLM_WRITES_ENABLED -- false means PUT /llm/setting is disabled. */
  writable: boolean;
  writable_note: string;
}

/** Body for PUT /llm/setting. `key` is a toggle_key (bool) or a
 * provider_selector_setting (string provider name). */
export interface LlmSettingUpdate {
  key: string;
  value: boolean | string;
}

/** PUT /llm/setting result. `value` echoes the request body. */
export interface LlmSettingUpdateResult {
  written: string[];
  value: boolean | string;
  applies: "next_daemon_restart";
  note: string;
}

/** One AI model provider entry from GET /data/ai/models. */
export interface AiModelProvider {
  id: string;
  name: string;
  available: boolean;
  default_model: string;
  models: string[];
  base_url?: string;
}

/** GET /data/ai/models response. */
export interface AiModelsResponse {
  default_provider: string;
  default_model: string | null;
  providers: AiModelProvider[];
}

/** One message entry in chat history. */
export interface ChatHistoryMessage {
  role: 'user' | 'model' | 'assistant';
  content: string;
}

/** Request payload for POST /api/chat.
 *
 * Deliberately has NO client-suppliable base-URL field: the backend's
 * "local" provider always dispatches to the operator's own
 * settings.LOCAL_LLM_BASE_URL, never anything from the request body --
 * see api/data_api.py::ChatMessageRequest's comment for why a
 * client-controlled outbound URL there would be an SSRF/credential-relay
 * risk.
 */
export interface ChatMessageRequest {
  message: string;
  history?: ChatHistoryMessage[];
  context?: string;
  provider?: string;
  model?: string;
}

// ---------------------------------------------------------------------------
// Backend analytics surfaces (zero-PWA-presence gap) — one interface per
// api/pilots_api.py endpoint added in this effort. Every leaf the backend
// cannot compute is `null` (NEVER 0) so the UI renders "—".
// ---------------------------------------------------------------------------

/** GET /portfolio/realized — realized broker P&L (FIFO round-trips). */
export interface RealizedSummary {
  n_trades: number;
  total_realized_pnl: number; // genuine sum (0 over zero trades)
  win_rate: number | null; // fraction, null when no trades
  avg_win: number | null;
  avg_loss: number | null;
  profit_factor: number | null; // null when no losing trades
  avg_return_pct: number | null;
  avg_holding_days: number | null;
  best_trade_pnl: number | null;
  worst_trade_pnl: number | null;
  gross_profit: number;
  gross_loss: number;
}

export interface RealizedTrade {
  symbol: string;
  quantity: number | null;
  entry_ts: string | null;
  exit_ts: string | null;
  entry_price: number | null;
  exit_price: number | null;
  realized_pnl: number | null;
  return_pct: number | null;
  holding_days: number | null;
}

export interface RealizedPerformance {
  summary: RealizedSummary;
  trades: RealizedTrade[];
  n_fills: number;
  available: boolean; // false when nothing is cached yet (honest cold-start)
}

/**
 * GET /portfolio/trade-history — full, paginated broker closed-trade
 * history (durable store, distinct from RealizedPerformance above, which is
 * cache-only and capped at 100 trades for the Portfolio screen's summary
 * panel). `summary` is computed over the FULL filtered history, not just
 * the returned page, so paging never changes the reported win rate /
 * profit factor. `available` is false only when nothing has been ingested
 * yet (an honest cold-start, not "you have no closed trades").
 */
export interface TradeHistoryPage {
  trades: RealizedTrade[];
  summary: RealizedSummary;
  total: number;
  limit: number;
  offset: number;
  symbols: string[]; // every distinct symbol with a persisted fill, for a filter control
  available: boolean;
  source: "durable_store";
  last_ingested_at: string | null;
}

/**
 * GET /portfolio/attribution — factor exposure section.
 * Position-size-weighted average Value/Quality/LowVol/Size/Composite z-score
 * (`signals/multifactor.py`) across HELD symbols matched in the latest
 * pipeline snapshot. A factor is `null` when zero matched holdings carry it
 * (never a fabricated 0 — CONSTRAINT #4).
 */
export interface FactorExposure {
  value_z: number | null;
  quality_z: number | null;
  lowvol_z: number | null;
  size_z: number | null;
  multifactor_composite: number | null;
}

export interface FactorExposureCoverage {
  held_count: number;
  matched_count: number;
  // Fraction of TOTAL held market value the exposure numbers actually
  // describe; null when total held value is zero/unknown.
  matched_value_pct: number | null;
  // Held symbols with no entry in the latest pipeline snapshot -- contribute
  // nothing to `exposures` (never zero-filled).
  unmatched_symbols: string[];
}

export interface PortfolioFactorExposure {
  as_of: string | null;
  exposures: FactorExposure;
  coverage: FactorExposureCoverage;
  reason: string | null; // e.g. "no held positions" / "no pipeline snapshot yet"
}

/**
 * One correlation cluster of held symbols (GET /portfolio/attribution).
 * `cluster_id === 0` / `insufficient_history === true` is
 * `research_engine.compute_correlation_clusters`'s "not enough return history"
 * bucket -- NOT a real correlation grouping; render it distinctly.
 */
export interface CorrelationCluster {
  cluster_id: number;
  symbols: string[];
  n_symbols: number;
  avg_intra_corr: number | null; // null for a singleton cluster (no intra pair)
  weight_pct: number | null; // fraction of total held market value in this cluster
  insufficient_history: boolean;
}

export interface PortfolioCorrelationClusters {
  clusters: CorrelationCluster[];
  lookback_days: number;
  reason: string | null; // e.g. "no held positions" / "no return history available..."
}

/** GET /portfolio/attribution — combined factor exposure + correlation clusters. */
export interface PortfolioAttribution {
  as_of: string | null;
  factor_exposure: PortfolioFactorExposure;
  correlation_clusters: PortfolioCorrelationClusters;
}

/**
 * POST /portfolio/attribution/brinson-fachler — one row of the operator-typed
 * sector matrix. All four numeric fields are PERCENT (e.g. `28.0` for 28%),
 * matching what an operator naturally types into a form -- the backend
 * (`pilots/brinson.py::build_brinson_fachler_frames`) does the `/100`
 * conversion to the fractions the engine's math needs. This is a MANUAL,
 * operator-entered matrix, not auto-derived from real holdings -- there is no
 * point-in-time sector-level benchmark return data anywhere in this platform.
 */
export interface BrinsonFachlerRow {
  sector: string;
  portfolio_weight_pct: number;
  portfolio_return_pct: number;
  benchmark_weight_pct: number;
  benchmark_return_pct: number;
}

/** One sector's Allocation/Selection/Interaction decomposition. Weights and
 * returns here are FRACTIONS (engine-native units), not percent -- distinct
 * from the request row's percent fields above. */
export interface BrinsonFachlerSectorDetail {
  weight_p: number;
  weight_b: number;
  return_p: number;
  return_b: number;
  allocation_effect: number;
  selection_effect: number;
  interaction_effect: number;
  total_attribution: number;
}

/**
 * Result of POST /portfolio/attribution/brinson-fachler. Field names mirror
 * `evaluation_engine.py::_calculate_brinson_fachler_compat`'s dict verbatim
 * (including the spaced keys) so the wire shape needs no renaming layer.
 * `validation_warnings` is server-computed but purely informational (weights
 * not summing to ~100%, negative weights, all-zero matrix) -- it never blocks
 * computation, only a structurally empty/blank-sector matrix does (422).
 */
export interface BrinsonFachlerResult {
  "Portfolio Return": number;
  "Benchmark Return": number;
  "Active Return": number;
  "Allocation Effect": number;
  "Selection Effect": number;
  "Interaction Effect": number;
  "Attribution Sum": number;
  "Sector Details": Record<string, BrinsonFachlerSectorDetail>;
  validation_warnings: string[];
}

/** GET /alerts — tail of the structured alert JSONL. */
export interface AlertEntry {
  timestamp: string | null;
  level: string | null; // INFO | WARNING | CRITICAL | ...
  message: string | null;
  extra: Record<string, unknown> | null;
}

export interface AlertsFeed {
  entries: AlertEntry[];
  reason: string | null; // present when entries is empty (honest why)
}

/** GET /symbols/{ticker}/forecast — forecast reliability + skill weights. */
export interface ReliabilityBin {
  model_name: string;
  horizon_days: number;
  bin_center: number | null;
  mean_pct_error: number | null; // null when too few samples in the bin
  count: number;
}

// Note: NOT the codebase's other "MAE" (Maximum Adverse Excursion, a trade
// -quality metric in Calibration.tsx/SymbolDetail.tsx's own StatRow) — this
// is the forecast error metric. Never render the bare acronym "MAE" for this
// field in the UI; spell out "mean absolute error" to avoid colliding with
// that other meaning on the same screen.
export interface ForecastModelError {
  model_name: string;
  n: number; // completed observations this figure is computed over
  rmse: number | null; // null only if the underlying aggregate wasn't finite
  mae: number | null;
  /** The same errors scored on the plain share price instead of total return
   *  (`actual_price_raw`), over the `n_price_return` rows that carry it.
   *  null (never the total-return figure) when no row does. */
  n_price_return: number;
  rmse_price_return: number | null;
  mae_price_return: number | null;
}

export interface ForecastSkill {
  symbol: string;
  horizon_days: number;
  reliability_curve: ReliabilityBin[];
  skill_weights: Record<string, number>; // {model: normalized inverse-RMSE weight}
  error_by_model: ForecastModelError[]; // sorted by rmse ascending (best first)
  pending: number;
  completed: number;
  reason: string | null;
}

/**
 * GET /sector/selection — semantic Related Sector Selection ranking for one
 * target symbol: cosine similarity (SBERT) x Sector Heat Factor (SHF) per
 * candidate sector, ranked descending by `correlation_coefficient`.
 *
 * Every numeric field is `null`, never a fabricated value, whenever the
 * backend couldn't honestly compute it (CONSTRAINT #4) — `degraded_reason`
 * explains why: `"no_embedder"` (no similarity backend configured/available),
 * `"no_target_description"` / `"no_sector_description"` (nothing to embed),
 * `"embedding_failed"`, or the Sector Heat Factor side's
 * `"review_unavailable"` (investor-forum comment volume has never been
 * observed — SHF degrades to news-only volume) / `"no_volume_observed"`
 * (this sector's member tickers were never ingested at all — excluded from
 * ranking entirely). `rank`/`selected` are `null`/`false` for an unranked
 * row (its `correlation_coefficient` is `null`).
 */
export interface SectorSelectionRow {
  sector: string;
  cosine_similarity: number | null;
  ingestion_volume: number | null; // numNews + Review (pre-SHF), whatever volume WAS observed
  sector_heat_factor: number | null;
  correlation_coefficient: number | null;
  rank: number | null;
  selected: boolean;
  degraded_reason: string | null;
  /**
   * Dated FMP sector P/E + 1-day-change snapshot (data/historical_store.py's
   * get_sector_snapshots, populated only when
   * settings.FMP_SECTOR_SNAPSHOT_ENABLED) -- pure valuation-context
   * decoration bulk-attached by sector name, UNRELATED to the semantic
   * cosine-similarity ranking above (never feeds correlation_coefficient or
   * rank). `null` when this sector has no snapshot (feed disabled, or this
   * sector name wasn't covered) -- never a fabricated/neighboring value
   * (CONSTRAINT #4). `change_pct` is a FRACTION (0.0123 = +1.23%, not 1.23).
   */
  pe?: number | null;
  change_pct?: number | null;
}

export interface SectorSelectionView {
  target_symbol: string;
  as_of: string | null; // trading-day label (YYYY-MM-DD) the ranking was computed for
  top_n: number; // echoes the request's `n` -- NOT necessarily how many rows are `selected`
  rows: SectorSelectionRow[];
  embedder: string | null; // "sbert" | "openai" | "none" -- provenance of the similarity term
  pooling: string | null; // "max" | "mean" -- only meaningful when embedder === "sbert"
  // Honest explanation when `rows` is empty (nothing computed for this
  // symbol yet); null on a normal hit. NOT a 404 -- the symbol may simply
  // not have run through sector_selection_engine.py yet.
  reason: string | null;
}

/**
 * GET /symbols/{ticker}/rolling-beta — time-varying beta vs SPY
 * (Cov(returns, spy_returns) / Var(spy_returns) over a rolling window),
 * distinct from the single point-in-time static `Beta` figure elsewhere in the
 * platform. Computed on demand from HistoricalStore-cached daily bars
 * (pilots/rolling_beta.py); never fabricated/forward-filled (CONSTRAINT #4).
 */
export interface RollingBetaPoint {
  date: string; // ISO date (YYYY-MM-DD)
  beta: number;
}

export interface RollingBeta {
  symbol: string;
  window: number;
  series: RollingBetaPoint[];
  // Honest explanation when `series` is empty (insufficient cached history,
  // unknown symbol, no SPY history yet); null on a normal hit.
  reason: string | null;
}

/**
 * GET /models — ML model registry row (ml/registry.yaml).
 *
 * `age_days`/`needs_retrain` (webapp porting backlog rider 13b) are computed
 * server-side in `pilots/models.py` against the SAME
 * `shared.help_content.MODEL_RETRAIN_WINDOW_DAYS` constant `GET /thresholds`'
 * `retrain_window_days` surfaces for display text — never re-derive the flag
 * client-side from `trained_date` date math. Both are `null` when
 * `trained_date` itself is null/unparseable (CONSTRAINT #4: no fabricated
 * flag on a model with no dated training run).
 */
export interface ModelRow {
  name: string;
  role: string | null;
  trained_date: string | null;
  cpcv_dsr: number | null; // null for an un-validated model
  pbo: number | null;
  n_train: number | null;
  deployable: boolean | null;
  notes: string | null;
  age_days: number | null;
  needs_retrain: boolean | null;
  // Honest CPCV out-of-sample Sharpe/MaxDD (validation/metrics.py's
  // mean_oos_sharpe/mean_oos_max_dd -- the mean of each metric computed
  // independently per CPCV path). `cpcv_mean_oos_max_dd` is a POSITIVE
  // magnitude fraction (e.g. 0.28 = 28% drawdown), matching
  // validation/stress_scenarios.py::compute_max_drawdown's convention --
  // NOT the signed `PortfolioRiskMetrics.max_drawdown` convention used
  // elsewhere in this file. `null` for an un-validated model (never a
  // fabricated 0).
  cpcv_mean_oos_sharpe: number | null;
  cpcv_mean_oos_max_dd: number | null;
}


/**
 * GET /automation/status — the "did the pipeline run?" composite. Every
 * sub-object is honest about WHERE it came from (`source`/`*_source` fields)
 * rather than silently blending sources: after a daemon restart the
 * in-memory run history is gone, and this shape says so explicitly instead
 * of rendering a blank or fabricated run record.
 */
export interface DaemonInfo {
  alive: boolean;
  source: "control_api" | "daemon_json" | "none";
  pid: number | null;
  /**
   * Machine-checked liveness probe (an `os.kill(pid, 0)` existence check on
   * the backend), distinct from -- and more trustworthy than -- the
   * `daemon_json` fallback's own self-reported state: a daemon killed with
   * SIGKILL can never correct its own on-disk record, so a stale file can
   * say "running" long after the process is gone. `null` = we could not
   * determine it (no pid to probe on the `control_api` path, or an
   * unparseable/absent pid on the `daemon_json` path) -- never render
   * `null` as "dead". `false` on the `daemon_json` path is the only
   * positive evidence the process is actually gone; `true` there means "a
   * process with that pid exists" (rendered as "process alive, API not
   * responding"), which is not quite the same claim as "the daemon is
   * healthy" (a very unlucky pid reuse could in principle produce a false
   * `true`) but is the honest signal available without a heavier
   * dependency (e.g. psutil) on the backend.
   */
  pid_alive: boolean | null;
  port: number | null;
  started_at: string | null;
  interval_seconds: number | null;
  is_running: boolean | null;
  current_run_id: string | null;
  engines_warm: boolean | null;
}

export interface RunRecord {
  run_id: string;
  /**
   * "interrupted" appears only in GET /runs/history (the durable table): a
   * run left "running" by a daemon process that was killed before the cycle
   * finished, marked by the next daemon start. Its finished_at and
   * duration_seconds stay null -- the real end time is unknown.
   */
  state: "queued" | "running" | "succeeded" | "failed" | "interrupted";
  /**
   * Pipeline stage-scope of the run. Present on Control-triggered runs
   * (`api/control_api.py`): "full" = the whole cycle (POST /run), "data" =
   * data-fetch stages only, "metrics" = indicator/forecast/signal precompute
   * only. Absent (`undefined`) on records that predate the `mode` param or on
   * the `pilots_api` /automation/status path — render "—" for an absent mode,
   * never a fabricated default (CONSTRAINT #4).
   */
  mode?: "full" | "data" | "metrics" | null;
  started_at: string | null;
  finished_at: string | null;
  duration_seconds: number | null;
  error: string | null;
  reason: string;
  progress: ProgressState | null;
}

export interface ProgressState {
  run_id: string | null;
  state: string;
  stage: string;
  stage_index: number;
  stage_total: number;
  symbols_done: number;
  symbols_total: number;
  percent: number;
  message: string;
  started_at: string;
  updated_at: string;
  age_seconds: number;
  is_terminal: boolean;
  /** A "running" progress file untouched for 15+ minutes -- a dead run left
   * behind by a crash, not a live one. Never render it as still in-flight. */
  stale: boolean;
}

export interface DeadLetterReport {
  generated_at: string | null;
  entry_count: number; // TRUE total, even when `entries` is capped
  entries: Array<Record<string, unknown>>;
}

export interface AutomationStatus {
  daemon: DaemonInfo;
  last_run: RunRecord | null;
  /** "daemon_memory" when a real run record exists; "state_snapshot" when
   * the daemon has never triggered a run this process lifetime (nothing is
   * synthesized in that case -- fall back to pipeline.snapshot_age_seconds). */
  last_run_source: "daemon_memory" | "state_snapshot";
  pipeline: {
    snapshot_age_seconds: number | null;
    snapshot_age_source: "timestamp" | "mtime" | "missing";
    /** null in advisory mode BY DESIGN -- see heartbeat_note. Never render
     * this alone as "engine down". */
    heartbeat_age_seconds: number | null;
    heartbeat_note: string;
  };
  progress: ProgressState | null;
  kill_switch: { active: boolean; reason: string | null };
  errors: DeadLetterReport;
  advisory_only: boolean;
  dry_run: boolean;
  paper_trading: boolean;
}

/**
 * GET /status (api/control_api.py — the orchestrator daemon's Control API,
 * port 8601). The Pipeline Dashboard's live daemon snapshot. `run_history` is
 * the daemon's bounded, most-recent-first RunRecord ring (reuses the same
 * `RunRecord` shape AutomationStatus does; a Control-triggered run additionally
 * carries `mode`). Deliberately DISTINCT from GET /automation/status
 * (pilots_api.py), which composes this plus four other sources — this is the
 * raw daemon status the dashboard's trigger buttons act against.
 *
 * A discriminated union, not one interface with `boolean` fields: when no
 * `OrchestratorDaemon` has attached to the Control API process (get_daemon()
 * is None — a real, reachable state, not hypothetical: startup window, mid
 * restart, or the Control API served standalone), `get_status()` returns the
 * bare `{"daemon_alive": false}` and every other key is genuinely absent from
 * the response, not merely null. Modeling that shape as `daemon_alive:
 * boolean` plus a dozen always-required fields was a type-level lie — it let
 * a consumer read `data.run_history` without ever being told the field might
 * not exist. Consumers MUST narrow on `daemon_alive` before touching any
 * other field.
 */
export interface ControlStatusOffline {
  daemon_alive: false;
}

export interface ControlStatusOnline {
  daemon_alive: true;
  is_running: boolean;
  current_run_id: string | null;
  interval_seconds: number | null;
  engines_warm: boolean;
  started_at: string | null;
  last_run: RunRecord | null;
  run_history: RunRecord[];
  kill_switch_active: boolean;
  kill_switch_reason: string | null;
  advisory_only: boolean;
  dry_run: boolean;
}

export type ControlStatus = ControlStatusOffline | ControlStatusOnline;

/**
 * GET /runs/history (api/control_api.py) — durable run history read from
 * the daemon's `pipeline_runs` DB table (desktop/run_history_store.py),
 * independent of `ControlStatus.run_history`'s in-memory 10-run ring.
 * Survives a daemon restart. A row is written `running` when the run is
 * accepted and overwritten with `succeeded`/`failed` when it ends; a run
 * killed by a restart stays `running` until the next daemon start marks it
 * `interrupted`.
 */
export type RunHistoryEntry = RunRecord;

/** GET /automation/schedule — interval drift display + read-only cron. */
export interface CronEntry {
  schedule: string; // "0 21 * * 1-5"
  command: string;
  comment: string;
}

export interface AutomationSchedule {
  interval: {
    running_value: number | null;
    configured_value: number;
    /** running_value disagrees with configured_value -- a .env edit hasn't
     * reached the live daemon yet (it applies on next restart). */
    drift: boolean;
    writable: boolean;
    note: string;
  };
  cron: {
    source: string; // "deploy/crontab.txt"
    /** Always null -- this API parses the repo file, never `crontab -l`
     * (that would be a subprocess call from an API, the same RCE-adjacent
     * surface cron/systemd WRITING was excluded for). It cannot confirm
     * what's actually installed on the host. */
    installed: null;
    note: string;
    entries: CronEntry[];
  };
}

/**
 * POST /automation/run's result. Mirrors gui/daemon_client.py's own
 * TriggerResponse contract on the Python side: a documented RUNTIME outcome
 * (queued, already running, kill-switch-paused, daemon unreachable) is
 * returned as data here, NEVER thrown -- only a genuine config/auth problem
 * with THIS request (this API's own FOLLOW_API_TOKEN gate, a network error)
 * throws ApiError the normal way. `error` is a stable tag, not a message, so
 * the UI can branch on it without string-matching.
 */
export interface TriggerRunResult {
  ok: boolean;
  run_id: string | null;
  state: string | null;
  error:
    | "already_running"
    | "kill_switch_active"
    | "unavailable"
    | null;
  /** Populated only for the already_running case. */
  existing_run_id: string | null;
  /** Populated only for the kill_switch_active case. */
  kill_switch_reason: string | null;
}

/** POST /automation/pause / POST /automation/resume. */
export interface KillSwitchActionResult {
  active: boolean;
  reason: string | null;
}

/** PUT /automation/schedule/interval. */
export interface IntervalUpdateResult {
  configured_value: number;
  written: string;
  applies: "next_daemon_restart" | "immediately";
}

export interface ExecutionModeUpdateRequest {
  mode: "live" | "paper" | "simulation" | "advisory";
  advisory_only: boolean;
  /**
   * Typed field-name confirmation for any `settings_keysets.DANGEROUS_KEYS`
   * field this call is about to write (ADVISORY_ONLY always; DRY_RUN too
   * when `mode !== "advisory"`) -- same `SettingsConfirmMap` contract
   * `PUT /settings/tunables` uses for the same fields. Missing or
   * mismatched -> the backend rejects the whole request with 422 and writes
   * nothing.
   */
  confirm?: SettingsConfirmMap;
}

/**
 * Per-key outcome of the runtime-flags store write PUT /automation/execution-mode
 * now performs after its `.env` write (a stored override shadows `.env`).
 */
export type ExecutionModeKeyApplies =
  | "immediately"
  | "next_daemon_restart"
  | "env_pinned"
  | "refused";

/** Present when at least one written key could not be made effective. */
export interface ExecutionModeStoreConflict {
  keys: string[];
  /** key -> human-readable reason (never a value). */
  reasons: Record<string, string>;
  message: string;
}

export interface ExecutionModeUpdateResult {
  written: string[];
  advisory_only: boolean;
  mode: "live" | "paper" | "simulation" | "advisory";
  /** "immediately" only when every key is in force now and `ok`. */
  applies: "next_daemon_restart" | "immediately";
  per_key_applies: Record<string, ExecutionModeKeyApplies>;
  /** False when `store_conflict` is set: the requested mode is NOT fully in force. */
  ok: boolean;
  /**
   * Whether the ADVISORY_ONLY quarantine is confirmed engaged in the serving
   * process. Fails closed: false (never true) when an "advisory" request
   * could not be confirmed; null when unknown (a non-advisory request whose
   * ADVISORY_ONLY write failed).
   */
  quarantine_engaged: boolean | null;
  store_conflict: ExecutionModeStoreConflict | null;
  note: string;
}

/** Provenance of a strategy-module row (GET /strategy/matrix). */
export type StrategyModuleSource = "weights" | "snapshot" | "both";

/** One signal module's weight/enablement row (GET /strategy/matrix). */
export interface StrategyModuleRow {
  name: string;
  /** Configured SIGNAL_WEIGHTS value; null when the module has no configured weight. */
  weight: number | null;
  /** Regime-resolved weight; null when overrides are active but the regime is unknown. */
  effective_weight: number | null;
  /** The regime effective_weight was resolved for; null when it applies to every regime. */
  effective_weight_regime: string | null;
  enabled: boolean;
  source: StrategyModuleSource;
  contributed_last_run: boolean;
  /** Symbols scored last run; null when there is no snapshot yet. */
  symbols_scored: number | null;
  /** Structurally pinned to weight 0.0 (e.g. regime_multiplier). */
  pinned_zero: boolean;
  /** sha256-prefix (12 hex chars) fingerprint of signals/<name>.py; null when the module has no file on disk. */
  version_hash: string | null;
  /** ISO-8601 UTC mtime of signals/<name>.py; null alongside version_hash. */
  last_modified: string | null;
}

/** One fixed [lo, hi) bucket of the meta-label confidence histogram. */
export interface MetaLabelBin {
  lo: number;
  hi: number;
  count: number;
}

/**
 * Portfolio-wide distribution of `meta_label_composite` (GET /strategy/matrix,
 * ports `gui/panels/strategy_matrix.py::_render_meta_label_distribution`).
 * `bins` are FIXED over [0, 1] (20 bins) rather than auto-ranged, so a
 * degenerate all-1.0 dataset (the common case with no MetaLabelers
 * registered) still renders as an honest spike on a full-width axis instead
 * of a meaningless single bar.
 *
 * `all_unity: true` is the EXPECTED, correct state pre-Stage-4 (no
 * MetaLabelers registered in `ml.meta_labeling.global_meta_registry` → every
 * module's `meta_label_proba` defaults to 1.0, a multiplicative no-op) — the
 * UI must explain this, not present it as broken. `n_gated` counts symbols
 * with a genuine `0.0` (hard-gated below `min_confidence`) — distinct from
 * `missing` (the writer never computed a value for that symbol at all).
 */
export interface MetaLabelDistribution {
  bins: MetaLabelBin[];
  count: number;
  missing: number;
  n_gated: number;
  all_unity: boolean;
  min: number | null;
  max: number | null;
  min_confidence: number;
  reason: string | null;
}

/** GET /strategy/matrix — the signal-module weight/enablement matrix. */
export interface StrategyMatrix {
  as_of: string | null;
  market_regime: string | null;
  regime_overrides_active: boolean;
  weights_source: string;
  modules: StrategyModuleRow[];
  disabled: string[];
  max_weight: number;
  /** Tracks STRATEGY_WRITES_ENABLED — false means PUT /strategy/modules is disabled. */
  writable: boolean;
  note: string;
  /** Whether an .env write is pending against the running (in-process) values. */
  env_drift: { detected: boolean; keys: string[]; note: string };
  reason: string | null;
  meta_label: MetaLabelDistribution;
}

/**
 * GET /strategy/dynamic-weights — the engine's per-cycle dynamic signal-weight
 * decision block (`dynamic_signal_weights` in the state snapshot). Every number
 * the engine could not measure is `null` (never 0): a pinned module has no gate
 * or IC factor, an immature/undefined IC has no t-stat.
 */
/**
 * M1 blinding (operator answer 5, 2026-11-27; `execution/module_sleeve_study.py::blinding`).
 * Until M1's read is frozen every served module-sleeve outcome covers only trips entered on or
 * before `as_of_cutoff` (already-seen data); later trips are M1's sample and are hidden
 * server-side (counted, never measured). `blinded` stays true when the read file is unreadable.
 */
export interface M1Blinding {
  blinded: boolean;
  /** "seen_before_m1" while blinded, "all_trips" once frozen. */
  basis?: string | null;
  /** "2026-11-27" while blinded; null once frozen. */
  as_of_cutoff?: string | null;
  /** "not_frozen" | "frozen" | "frozen_unreadable" (null when the state itself was unreadable). */
  m1_read_state?: string | null;
  detail?: string | null;
  note?: string | null;
}

export type DynamicWeightsMode = "off" | "shadow" | "on";
export type DynamicWeightsStatus = "ok" | "partial" | "stale" | "unavailable";

export interface DynamicWeightsGate {
  /** deployable | failed | never_validated | unknown (free string — render as-is). */
  verdict: string | null;
  strategy_id: string | null;
  /** True when the verdict is from a proxy strategy, not the module itself. */
  proxy: boolean | null;
  pbo: number | null;
  /** See `PboBasis`. Absent/null = unknown. */
  pbo_basis?: PboBasis | null;
  dsr: number | null;
  sharpe: number | null;
  max_drawdown: number | null;
  /** ISO date of the validation run. */
  run_date: string | null;
  /** The gate's contribution to the multiplier. */
  factor: number | null;
}

export interface DynamicWeightsIc {
  /** ok | immature | undefined | unavailable. */
  status: string | null;
  mean_ic: number | null;
  /** Newey-West t-statistic of the mean IC. */
  t_nw: number | null;
  n_days: number | null;
  /** Effective independent observations (n_days / horizon). */
  n_eff: number | null;
  horizon_days: number | null;
  factor: number | null;
}

/** Realized paper-sleeve evidence (third input; null/absent = module has no sleeve). */
export interface DynamicWeightsPaper {
  /** The module's paper sleeve, e.g. "module/macd_momentum". */
  strategy_id: string | null;
  n_closed: number | null;
  /** Sleeve expectancy minus random-control expectancy, FRACTION (0.01 = 1%); null below min-n. */
  excess_vs_control_pct: number | null;
  /** Shrinkage prior: the excess is scaled by n / (n + prior_n). */
  prior_n: number | null;
  /** Factor (0.75-1.25) this input contributed; null when excluded. */
  factor: number | null;
  /** Why the input was excluded; null when used. */
  reason: string | null;
  /** Set while M1 is collecting: `excess_vs_control_pct` and `factor` are hidden (null) in this
   *  display; the engine still uses them (the machine input is not blinded). */
  withheld_reason?: string | null;
}

export interface DynamicWeightsModule {
  module: string;
  base_weight: number | null;
  proposed_weight: number | null;
  /** Equals base_weight unless mode is "on". */
  applied_weight: number | null;
  multiplier: number | null;
  pinned: boolean | null;
  gate: DynamicWeightsGate | null;
  ic: DynamicWeightsIc | null;
  /** Weight of the gate prior in the blend (fades as IC matures). */
  lambda: number | null;
  /** Realized paper evidence; optional/additive (absent on older payloads). */
  paper?: DynamicWeightsPaper | null;
  reasons: string[];
}

export interface DynamicWeights {
  status: DynamicWeightsStatus;
  /** Why the block is unavailable/degraded; null when ok. */
  reason: string | null;
  mode: DynamicWeightsMode | null;
  computed_for: string | null;
  computed_at: string | null;
  scope_notes: string[];
  modules: DynamicWeightsModule[];
  /** M1 blinding label (absent on the unavailable shape and on older backends). */
  m1_blinding?: M1Blinding | null;
}

/** Body for PUT /strategy/modules. `weights` must cover EVERY known module. */
export interface StrategyModulesUpdate {
  weights: Record<string, number>;
  disabled: string[];
}

/** PUT /strategy/modules result. `configured_weights` echoes the request body. */
export interface StrategyModulesUpdateResult {
  written: string[];
  configured_weights: Record<string, number>;
  disabled: string[];
  applies: "next_daemon_restart";
  note: string;
}

// ---------------------------------------------------------------------------
// GET/PUT /settings/tunables — the general runtime-settings editor. Reads the
// platform's allowlisted, non-secret tunables grouped for display, and writes
// only the changed keys back.
//
// `applies` used to be the single literal "next_daemon_restart" for every
// field on every screen. That was true when a write could only ever land in
// `.env`, and stopped being true once the backend gained a runtime override
// store — so it is now resolved PER FIELD (`TunableField.liveness`) and merely
// SUMMARISED at the top level, where it can also be "mixed".
// ---------------------------------------------------------------------------

/** Widget kind for one tunable field. Enum fields additionally carry `options`. */
export type TunableFieldType = "number" | "boolean" | "enum" | "string";

/**
 * What actually happens to the RUNNING process when one field is saved.
 * Mirrors `pilots/settings_meta.py`'s four states exactly.
 *
 * - `immediately`         — pushed onto the live process; no restart needed.
 * - `next_daemon_restart` — written to `.env`; the process keeps the old value.
 * - `no_effect`           — nothing reads this field; writing it does nothing.
 * - `env_pinned`          — a real shell export wins over both `.env` and the
 *                           runtime store, so a write cannot take effect at all
 *                           until that export is removed.
 */
export type AppliesState =
  | "immediately"
  | "next_daemon_restart"
  | "no_effect"
  | "env_pinned";

/**
 * A screen-level or request-level rollup of many fields' {@link AppliesState}.
 * `"mixed"` when the fields disagree — deliberately NOT collapsed to the
 * most-alarming or most-optimistic member, because either would misdescribe
 * most of the set.
 */
export type AppliesSummary = AppliesState | "mixed";

/** Where the currently-active value came from. */
export type SettingSource = "runtime_store" | "env_file";

/**
 * Per-field liveness/safety metadata — the honest answer to "if I change this
 * and press Save, what happens?" (`pilots/settings_meta.py::field_metadata`).
 */
export interface TunableLiveness {
  applies: AppliesState;
  /**
   * Operator-readable sentence explaining WHY a restart is needed, or `null`
   * for a field that needs none. Never a filler string (CONSTRAINT #4).
   */
  restart_reason: string | null;
  /**
   * `file:line` sites where the running process captured this value, so the
   * restart claim is checkable rather than trusted. `[]` — not omitted — for a
   * field with none; that empty list is the MEASURED answer, not "unknown".
   */
  capture_sites: string[];
  /** A real shell export currently pins this field. */
  env_pinned: boolean;
  /**
   * Writing this field requires an explicit confirmation
   * (`settings_keysets.DANGEROUS_KEYS`). The UI raises a confirm dialog, but
   * the gate itself is enforced SERVER-SIDE — this flag drives affordance, not
   * safety.
   */
  dangerous: boolean;
  source: SettingSource;
}

/**
 * The confirmation map sent alongside a PUT. Each dangerous key must map to
 * its OWN NAME (`{ ADVISORY_ONLY: "ADVISORY_ONLY" }`); anything else is
 * rejected `confirmation_mismatch`, and omission is `confirmation_required`.
 *
 * Echoing the name (rather than a blanket boolean) is deliberate: confirming
 * one dangerous field can never implicitly confirm a second one in the same
 * batch.
 */
export type SettingsConfirmMap = Record<string, string>;

/** One editable runtime setting (GET /settings/tunables). */
export interface TunableField {
  key: string;
  /**
   * Current live value. `null` when the setting is absent/unreadable — NEVER a
   * fabricated default (CONSTRAINT #4). A number field's input renders empty,
   * not 0, in that case.
   */
  value: number | boolean | string | null;
  type: TunableFieldType;
  /** The platform's fallback value; `null` when not applicable. */
  default: number | boolean | string | null;
  /** `null` when the settings field has no pydantic `Field(description=...)`. */
  description: string | null;
  /** number fields only. */
  min?: number;
  max?: number;
  step?: number;
  /** enum fields only — the allowed values. */
  options?: string[];
  /**
   * Per-field liveness/safety metadata. The backend always sends this; it is
   * optional here only so that a response from an OLDER backend still parses.
   * Consumers must go through `resolveLiveness()` rather than reading it
   * directly, which supplies the same conservative fallback the backend itself
   * uses for a field it cannot classify (`next_daemon_restart`, no capture
   * sites, not dangerous) instead of leaving `undefined` to be handled ad hoc
   * at each use site.
   */
  liveness?: TunableLiveness;
}

/** A named cluster of related tunables (GET /settings/tunables). */
export interface TunableGroup {
  name: string;
  fields: TunableField[];
}

/** GET /settings/tunables — every editable runtime setting, grouped. */
export interface TunablesResponse {
  /**
   * Rollup of every served field's `liveness.applies` — `"mixed"` when they
   * disagree, which is the common case. Not a per-field claim: read
   * `field.liveness.applies` for that.
   */
  applies: AppliesSummary;
  /** How many fields sit in each state. Absent from an older backend. */
  applies_counts?: Record<AppliesState, number>;
  groups: TunableGroup[];
  /**
   * Whether an `.env` write is pending against the running (in-process)
   * values — mirrors `StrategyMatrix.env_drift`'s shape exactly (GET
   * /strategy/matrix). A `.env` write does NOT reach the live `settings`
   * singleton, so after a successful PUT this stays `detected: true` until the
   * daemon/pipeline restarts.
   */
  env_drift: { detected: boolean; keys: string[]; note: string };
}

/**
 * PUT /settings/tunables result. `written` echoes accepted key→value; `rejected`
 * maps a key to the reason it was refused (out of range, unknown, type
 * mismatch, or a missing/mismatched dangerous-key confirmation). Rejections are
 * surfaced, never swallowed.
 *
 * Reason tags the UI branches on: `unknown_key`, `forbidden_key`,
 * `expected_boolean`, `expected_number`, `expected_integer`, `expected_string`,
 * `invalid_option`, `out_of_range`, `invalid_json`, `confirmation_required`,
 * `confirmation_mismatch`.
 */
export interface TunablesUpdateResult {
  written: Record<string, number | boolean | string>;
  rejected: Record<string, string>;
  /** Rollup of `per_key_applies` — `"mixed"` when the written keys disagree. */
  applies: AppliesSummary;
  /**
   * The ACTUAL outcome per written key, not the a-priori prediction the GET
   * made: whether each one reached the running process or only `.env`.
   * Absent from an older backend.
   */
  per_key_applies?: Record<string, AppliesState>;
  applies_counts?: Record<AppliesState, number>;
  /** True only if at least one written key did NOT apply live. */
  restart_required?: boolean;
  restart_endpoint?: string;
  /** One honest sentence about what this write actually did. */
  note?: string;
  /**
   * Keys whose stored runtime-flags override (which beats `.env`) could not
   * be rewritten to the value just saved, so the `.env` value is NOT in force
   * for them; `null` when none. Same shape as the execution-mode endpoint's.
   * Absent from an older backend.
   */
  store_conflict?: ExecutionModeStoreConflict | null;
}

/** One field row in GET /settings/reference. */
export interface SettingsReferenceField {
  key: string;
  category: "allowed" | "secret" | "excluded";
  /** Scalars, or the raw list/dict the backend sends for JSON-valued settings
   *  (SIGNAL_WEIGHTS, DEFAULT_TICKERS, ...). Render through `fmtRefValue`. */
  value: number | boolean | string | unknown[] | Record<string, unknown> | null;
  default: number | boolean | string | unknown[] | Record<string, unknown> | null;
  type: TunableFieldType;
  description: string | null;
  domain: string;
  dangerous: boolean;
  /**
   * True iff this field can be toggled directly from the Settings Reference
   * screen — a non-secret BOOLEAN field, derived server-side from live
   * introspection (never hand-listed), so a brand-new flag becomes
   * toggleable automatically with no frontend change. `false` for every
   * non-boolean field (numeric/string/enum/json) even when `editable_at`
   * points somewhere else, and for every secret/excluded field.
   */
  writable: boolean;
  liveness: TunableLiveness;
  editable_at: string | null;
}

/** GET /settings/reference — platform-wide settings catalog with metadata. */
export interface SettingsReferenceResponse {
  fields: SettingsReferenceField[];
  total: number;
  domains: string[];
}

// ---------------------------------------------------------------------------
// GET /strategy/health — catalog-wide deployability-gate breakdown. A bird's-
// eye view across EVERY Pilot of WHY its underlying validated strategy is or
// isn't deployable (the actual per-gate value vs. required threshold), not
// just the pass/fail badge Headline already surfaces for one Pilot at a time.
// ---------------------------------------------------------------------------

/** One deployability gate (PBO/DSR/Sharpe/MaxDD) for one Pilot's strategy. */
export interface StrategyHealthGate {
  key: "pbo" | "dsr" | "sharpe" | "max_drawdown";
  label: string;
  /** null when the underlying summary field is absent — never fabricated. */
  value: number | null;
  /** Read live from validation/thresholds.py — never re-typed on this side. */
  threshold: number;
  direction: "above" | "below";
  /**
   * null (unknown) when `value` is null/non-numeric — NEVER guessed. Distinct
   * from `false` (a real, known gate failure).
   */
  passed: boolean | null;
}

/** One past validation run's headline metrics (reports/history/*.jsonl row). */
export interface StrategyHealthTrendPoint {
  report_date: string | null;
  pbo: number | null;
  /** See `PboBasis`. Absent/null = unknown. */
  pbo_basis?: PboBasis | null;
  dsr: number | null;
  sharpe: number | null;
  max_drawdown: number | null;
  deployable: boolean | null;
}

/**
 * One Pilot's deployability-gate breakdown (GET /strategy/health).
 *
 * `gates` is `[]` and `deployable`/`is_options_selling`/`stress_gate_passed`/
 * `report_date` are all `null` (with an honest `reason`) when the Pilot has no
 * validated backtest (`strategy_id: null`) or its summary file is missing/
 * unreadable — NEVER a fabricated gate result (CONSTRAINT #4). `trend` is a
 * best-effort run-over-run series; an empty array is the honest "no history
 * yet" case, not an error.
 */
export interface StrategyHealthRow {
  pilot_id: string;
  pilot_name: string;
  strategy_id: string | null;
  deployable: boolean | null;
  gates: StrategyHealthGate[];
  /**
   * Basis of the `pbo` gate's value (see `PboBasis`): "single_trial" means
   * that gate passes on the 0.0 convention, not a measurement.
   */
  pbo_basis?: PboBasis | null;
  is_options_selling: boolean | null;
  stress_gate_passed: boolean | null;
  report_date: string | null;
  trend: StrategyHealthTrendPoint[];
  reason: string | null;
}

// ---------------------------------------------------------------------------
// GET /strategy/validation-trend — the CROSS-STRATEGY counterpart to
// GET /strategy/health. `strategy/health` is scoped to catalog Pilots only
// (joined on Pilot.validation_strategy_id); a strategy validated by
// `validation.harness` but not yet wired to any Pilot never appears there.
// This endpoint reads EVERY reports/*_validation_summary.json on disk
// regardless of Pilot mapping, plus a macro-regime transition timeline (a
// data domain `strategy/health` never touches). Ports
// gui/panels/gravity_audit.py::_render_validation_stress_regime_section.
// Each of the three sections degrades independently server-side
// (pilots/validation_trend.py) with its own honest `*_reason` string — never
// fabricated (CONSTRAINT #4).
// ---------------------------------------------------------------------------

export interface ValidationTrendStrategyRow {
  strategy_id: string;
  deployable: boolean | null;
  pbo: number | null;
  /** See `PboBasis`. Absent/null = unknown. */
  pbo_basis?: PboBasis | null;
  dsr: number | null;
  sharpe: number | null;
  max_drawdown: number | null;
  is_options_selling: boolean | null;
  stress_gate_passed: boolean | null;
  report_date: string | null;
}

export interface ValidationTrendPoint {
  report_date: string | null;
  pbo: number | null;
  /** See `PboBasis`. Absent/null = unknown. */
  pbo_basis?: PboBasis | null;
  dsr: number | null;
  sharpe: number | null;
  max_drawdown: number | null;
  deployable: boolean | null;
}

export interface RegimeTransitionPoint {
  timestamp: string;
  market_regime: string;
}

export interface ValidationTrendSnapshot {
  strategies: ValidationTrendStrategyRow[];
  strategies_reason: string | null;
  // Keyed by strategy_id; only strategies with >= 2 recorded harness runs
  // appear (CONSTRAINT #4 — never a fabricated single-point trend).
  trend: Record<string, ValidationTrendPoint[]>;
  trend_reason: string | null;
  // TRANSITIONS only (rows where the regime differs from the immediately
  // preceding rotated snapshot), not every raw snapshot.
  regime_timeline: RegimeTransitionPoint[];
  n_rotated_snapshots: number;
  regime_reason: string | null;
}

// ---------------------------------------------------------------------------
// GET /gravity/audit-status — read-only port of the retired Streamlit Command
// Center's Safety tab AI Gravity audit runner (Claude auditor + Gemini
// cross-checker) + legacy structural Gravity Review Suite. Deliberately NO
// trigger endpoint for either side — both are real-cost / multi-minute
// operations with no incremental-progress channel over request/response HTTP
// (see the backend endpoint's own docstring for the full reasoning). Every
// leaf degrades to `null`/an honest `reason` rather than a fabricated verdict
// (CONSTRAINT #4); the composite 200s even when neither audit has ever run
// (CONSTRAINT #6).
// ---------------------------------------------------------------------------

export type GravityAiRunnerStatus = "disabled" | "missing_key" | "partial_key" | "ready";
export type GravityAiHealth = "clean" | "warn" | "fail" | "empty";

/** One step's Claude-vs-Gemini verdict pair from the last AI Gravity audit run. */
export interface GravityAiAuditStep {
  step_number: number | null;
  step_title: string;
  /** Pre-formatted badge string, e.g. "✅ PASSED" / "❌ FAILED" / "—". */
  claude: string;
  gemini: string;
  disagreement: boolean;
  score_claude: number | null;
  score_gemini: number | null;
  /** " · "-joined operator-facing notes; "" when there are none. */
  notes: string;
}

/**
 * AI Gravity audit runner summary (`GET /gravity/audit-status`'s `ai_audit`).
 * `status` mirrors the desktop panel's 4-state classifier: `"disabled"` (master
 * switch off), `"missing_key"` (switch on, neither provider key set),
 * `"partial_key"` (exactly one key set — the runner records the other side as
 * skipped), `"ready"` (both keys + switch on). `steps` is `[]` when no audit
 * has run yet, regardless of `status`.
 */
export interface GravityAiAuditSummary {
  status: GravityAiRunnerStatus;
  enabled: boolean;
  generated_at: string | null;
  health: GravityAiHealth;
  health_caption: string;
  total_steps: number;
  claude_passed: number;
  claude_failed: number;
  claude_skipped: number;
  gemini_passed: number;
  gemini_failed: number;
  gemini_skipped: number;
  disagreements: number;
  steps: GravityAiAuditStep[];
}

/** One step's pass/fail from the legacy structural Gravity Review Suite. */
export interface GravityLegacyAuditStep {
  step: string;
  passed: boolean;
  status: string;
}

/**
 * Legacy structural Gravity Review Suite last-run status
 * (`GET /gravity/audit-status`'s `legacy_audit`). `available` is `false` (with
 * an honest `reason`) when no run has ever completed, the log is unreadable,
 * or a run is currently in progress (its trailing verdict JSON isn't written
 * until the process exits) — `all_passed`/`steps` are never guessed in that
 * case.
 */
export interface GravityLegacyAuditStatus {
  available: boolean;
  all_passed: boolean | null;
  steps: GravityLegacyAuditStep[];
  reason: string | null;
}

export interface GravityAuditStatus {
  ai_audit: GravityAiAuditSummary;
  legacy_audit: GravityLegacyAuditStatus;
}

// ---------------------------------------------------------------------------
// GET /observability/summary — Mission Control composite: portfolio risk
// metrics, the account equity curve + drawdown, the current macro-regime
// overlay, portfolio-wide forecast skill, and the risk-gate block log. Every
// section degrades independently server-side (pilots/observability.py) — one
// section's cold start never blocks the other four. Every leaf the backend
// cannot compute is `null`, never a fabricated 0 (CONSTRAINT #4).
// ---------------------------------------------------------------------------

/** Sharpe/Calmar/MaxDD/MaxDD-duration/CAGR of the total account value, deposits
 * and withdrawals included: not investment performance. */
export interface PortfolioRiskMetrics {
  sharpe_ratio: number | null;
  calmar_ratio: number | null;
  max_drawdown: number | null; // fraction, <= 0 (0 = never dipped, a real value)
  max_drawdown_duration_days: number | null;
  cagr: number | null; // fraction
  n_snapshots: number;
  min_snapshots_required: number;
  reason: string | null; // present when n_snapshots < min_snapshots_required
}

/**
 * Live "Portfolio Heat" — aggregate adverse open-position P&L as a fraction
 * of total account equity, against the configured `max_portfolio_heat`
 * ceiling. Sourced server-side from the latest persisted account snapshot
 * (same two inputs — per-position unrealized P&L, account equity —
 * execution/risk_gate.py's live pre-trade gate reads). `heat_pct`/`over_limit`
 * are `null` when no account snapshot is persisted yet, or its total equity
 * is missing/non-positive (never a fabricated 0 — CONSTRAINT #4).
 */
export interface PortfolioHeatMetric {
  heat_pct: number | null; // fraction, e.g. 0.032 = 3.2%
  max_portfolio_heat: number | null; // the configured ceiling (settings.MAX_PORTFOLIO_HEAT)
  over_limit: boolean | null;
  n_positions: number;
  as_of: string | null; // ISO timestamp of the account snapshot this reads
  reason: string | null; // present when heat_pct is null
}

/** One point of the account equity + drawdown series. */
export interface EquityDrawdownPoint {
  date: string; // ISO date
  equity: number;
  drawdown: number; // fraction, <= 0 (against the all-time running peak)
}

export interface EquityDrawdownCurve {
  range: PerfRange;
  points: EquityDrawdownPoint[];
  reason: string | null; // present when points is empty
}

/** Current macro-regime telemetry from the persisted state snapshot. */
export interface RegimeOverlay {
  as_of: string | null;
  market_regime: string | null;
  vix: number | null;
  sahm_rule: number | null;
  high_yield_oas: number | null;
  yield_curve: number | null;
  hmm_risk_on_probability: number | null;
  kill_switch_active: boolean | null;
  macro_regime_gate_enabled: boolean | null;
  // The real, DTO-sourced macro kill-switch verdict (Sahm Rule >= 0.5, VIX
  // > 30, or HY OAS > 6% -- see PreTradeRiskGate.macro_kill_switch_check).
  // A DIFFERENT mechanism from `kill_switch_active` above (the operator's
  // manual global kill-switch FILE) -- never conflate the two. New BUY
  // orders are actually paused for macro reasons only when BOTH this field
  // AND `macro_regime_gate_enabled` are `true`. `null` when unknown (no
  // state snapshot yet).
  macro_kill_switch: boolean | null;
  reason: string | null; // present when no state snapshot exists yet
  /** Tracks MACRO_GATE_WRITES_ENABLED -- false means PUT /observability/macro-gate
   * is disabled server-side (403). Mirrors LlmStatus.writable. */
  macro_gate_writable: boolean;
  macro_gate_writable_note: string;
}

/** Body for PUT /observability/macro-gate. `reason` is required (fat-finger
 * guard, not a security control) -- mirrors PauseRequest/ResumeRequest. */
export interface MacroGateUpdate {
  enabled: boolean;
  reason: string;
}

/** PUT /observability/macro-gate result. `enabled` echoes the request body.
 * The runtime-flags store beats .env, so a stored override of the key is
 * rewritten too: `store_override_synced` says whether one was. When one
 * exists but could not be rewritten, `ok` is false and `store_conflict`
 * says why -- the stored value is still the one in force. */
export interface MacroGateUpdateResult {
  written: string[];
  enabled: boolean;
  applies: "next_daemon_restart";
  ok: boolean;
  store_override_synced: boolean;
  store_conflict: string | null;
  note: string;
}

/**
 * One scored headline (`signals/news_catalyst.py`'s FMP-sourced
 * company news, FinBERT-scored) surfaced on the Sentiment Dynamics screen.
 * `publisher` is always a real wire/outlet name FMP actually
 * returned, or the literal source string ("fmp") as a fallback —
 * NEVER "SEC EDGAR" or any other publisher this data path cannot reach (SEC
 * filings are ingested by a structurally different module for a different
 * signal). `url`/`published_at` are `null` on a genuine gap, never fabricated.
 */
export interface HeadlineSentimentItem {
  title: string;
  publisher: string;
  url: string | null;
  published_at: string | null;
  score: number; // FinBERT-scored, roughly [-1, 1]
  probabilities: { positive: number; neutral: number; negative: number };
}

/**
 * Earnings-proximity dampening state for one symbol's live news score
 * (`signals/news_catalyst.py::_earnings_proximity_multiplier`). `"suppressed"`
 * = fully zeroed (0.0x) inside the pre-earnings blackout window;
 * `"dampened"` = halved (0.5x) — this covers BOTH the multi-day run-up
 * before earnings (beyond the blackout window but still close) AND the
 * ~24h window immediately after the print, when the reaction is still
 * fresh/noisy; `"normal"` = full-strength (1.0x), including when no earnings
 * date is currently scheduled at all.
 */
export interface EarningsCatalystStatus {
  next_earnings_date: string | null;
  hours_to_earnings: number | null;
  status: "normal" | "suppressed" | "dampened";
  multiplier: number;
}

/**
 * GET /metrics/sentiment/{symbol} — Sentiment Dynamics: Antigravity-agent
 * news sentiment plus GJR-GARCH asymmetric-volatility persistence, plus the
 * real scored-headline feed and earnings-proximity dampening state.
 *
 * Honesty contract: `source` distinguishes real Antigravity-agent output
 * ("antigravity_agent") from an honest cold-start/unconfigured-agent
 * degradation ("unavailable" — sentiment_score/sentiment_intensity/
 * credibility_score are all `null`, never a guessed number).
 * `volatility_persistence` is computed independently via a real per-request
 * GJR-GARCH fit over price history, so it can be a real number even when
 * `source === "unavailable"` (or `null` itself on insufficient history).
 * `headlines`/`earnings_catalyst`/`provider_used` are REQUIRED (not `?:`
 * optional) — an honest empty state is an explicit `[]`/`null`/`"none"`,
 * never an absent key.
 */
export interface SentimentDynamics {
  ticker: string;
  date: string;
  sentiment_score: number | null;
  sentiment_intensity: number | null;
  credibility_score: number | null;
  volatility_persistence: number | null;
  source: "antigravity_agent" | "unavailable";
  headlines: HeadlineSentimentItem[];
  earnings_catalyst: EarningsCatalystStatus | null;
  provider_used: "fmp" | "none";
  source_breakdown: Record<string, number>;
  raw_sentiment_avg: number | null;
  dampened_sentiment_score: number | null;
  attention_score: number | null;
  sector_heat_factor: number | null;
}

/**
 * GET /data/sentiment/{symbol}/history — archived daily news-sentiment score
 * history from `HistoricalStore`'s `news_history` table
 * (`data/historical_store.py::get_news_sentiment_history`). A DIFFERENT
 * number from `SentimentDynamics.sentiment_score` above: that one is a
 * live, point-in-time Antigravity-agent read with no history; this is the
 * FinBERT/lexicon score `signals/news_catalyst.py` archives every pipeline
 * cycle, going back only as far as the archive itself (see `reason` /
 * `points.length` — the archive started 2026-07, so most symbols will have
 * only a few weeks of points, not enough for a lead-lag claim).
 *
 * `score: null` on a point means a genuine fetch/scoring failure or zero
 * headlines that day — never a fabricated neutral 0 (CONSTRAINT #4). A
 * chart built from this series must render that as a real gap, not a
 * plotted zero.
 */
export interface SentimentHistoryPoint {
  date: string; // ISO date (YYYY-MM-DD)
  score: number | null;
}

export interface SentimentHistory {
  symbol: string;
  points: SentimentHistoryPoint[];
  reason: string | null; // non-null only when points is empty
}

/** Portfolio-wide (all-symbol) forecast reliability + skill weights for one horizon. */
export interface PortfolioForecastSkill {
  horizon_days: number;
  window_days: number;
  min_obs: number;
  reliability_curve: ReliabilityBin[];
  skill_weights: Record<string, number>; // {model: normalized inverse-RMSE weight}
  pending: number;
  completed: number;
  reason: string | null;
}

/**
 * One symbol's forecast-skill row at ObservabilitySummary's currently-selected
 * horizon (`pilots/observability.py::forecast_skill_by_symbol_summary`) — the
 * per-symbol breakdown the portfolio-wide PortfolioForecastSkill above
 * doesn't carry. `skill_weights` is `{}` (never a fabricated equal split)
 * when this symbol has no forecast history in the window yet — a symbol
 * requested via the last pipeline snapshot's signals is never silently
 * omitted from `rows` just because it has zero completed forecasts so far.
 * `n_by_model` is the raw completed-forecast count backing each model's
 * `skill_weights` entry — context for how much a weight should be trusted.
 *
 * `decay_pct`/`decay_reason` measure how much this symbol's pooled
 * (all-models) forecast skill has degraded from an older baseline
 * sub-window to the most recent one, both carved out of the same
 * `window_days`: positive means skill is DEGRADING (recent RMSE worse than
 * baseline), negative means it IMPROVED. `decay_pct` is `null` — with an
 * honest `decay_reason` explaining why — when either sub-window has fewer
 * than `min_obs` completed, actualized forecasts to trust its RMSE; never a
 * fabricated percentage (CONSTRAINT #4).
 *
 * `mc_*` fields measure whether the platform's own published Monte Carlo
 * forecast band (`Forecast_h_Lower`/`Forecast_h_Upper`, from `run_monte_carlo`'s
 * 5th/95th simulated-path percentiles) is well-calibrated: does the true
 * price actually land inside the published band roughly as often as
 * advertised, and how tight is that band. `mc_coverage_pct` (0-100) is the
 * empirical hit rate against `mc_coverage_n` observations; `null` (with
 * `mc_coverage_reason` explaining why) when `mc_coverage_n < 5` — too few
 * observations to trust a coverage rate. `mc_nominal_coverage_pct` is
 * always present (a constant, the interval's advertised coverage — 90.0)
 * so a caller can compare "advertised vs. actually observed" even when the
 * observed side is unavailable. `mc_interval_score` is the Gneiting-Raftery
 * interval score in raw price-dollar units (a real, honestly-narrower proper
 * scoring rule — NOT CRPS, never label it that in UI copy); lower means a
 * tighter, better-calibrated band. It shares `mc_coverage_pct`'s null
 * condition — both come from the same insufficient-history gate.
 */
export interface ForecastSkillSymbolRow {
  symbol: string;
  pending: number;
  completed: number;
  skill_weights: Record<string, number>;
  n_by_model: Record<string, number>;
  decay_pct: number | null;
  decay_reason: string | null;
  mc_coverage_n: number;
  mc_coverage_pct: number | null;
  mc_nominal_coverage_pct: number;
  mc_interval_score: number | null;
  mc_coverage_reason: string | null;
}

export interface ForecastSkillBySymbol {
  horizon_days: number;
  window_days: number;
  min_obs: number;
  rows: ForecastSkillSymbolRow[];
  reason: string | null; // present when rows is empty
}

/**
 * One quote-latency sample (`market_data_latency.py::LatencySample`) — the
 * end-to-end gap between a provider's own quote timestamp and local
 * ingestion time, recorded automatically on every real (non-cache-hit)
 * fetch through `data.market_data.CompositeProvider.get_latest_quote`.
 */
export interface LatencySample {
  symbol: string;
  source: string;
  quote_timestamp: string;
  ingested_at: string;
  latency_seconds: number;
  is_stale: boolean;
}

/**
 * `GET /observability/summary`'s `latency_heatmap` section
 * (`pilots/observability.py::latency_heatmap_summary`). `tracking_enabled`
 * mirrors `MARKET_DATA_LATENCY_TRACKING_ENABLED` (default `false`) —
 * distinct from `rows` being empty, since tracking can be ON with zero
 * samples yet (no quote fetched since this API process started). Samples
 * are an IN-PROCESS ring buffer only — never persisted to disk — so they
 * reset on every API restart; `rows`/`count`/`p50`/`p95` describe only
 * "since this process last started", never a fabricated cross-restart trend
 * (the same honesty framing `HeartbeatSummary` already uses).
 */
export interface LatencyHeatmap {
  tracking_enabled: boolean;
  count: number;
  p50: number | null;
  p95: number | null;
  worst_symbol: string | null;
  worst_p95: number | null;
  rows: LatencySample[];
  reason: string | null;
}

/** One entry from output/risk_gate_blocks.jsonl (execution/risk_gate.py). */
export interface RiskGateBlockEntry {
  ts: string | null;
  check: string | null;
  reason: string | null;
  symbol: string | null;
  side: string | null;
  qty: number | null;
  strategy_id: string | null;
}

export interface RiskGateBlockLog {
  entries: RiskGateBlockEntry[];
  // Always equal to entries.length today (pilots/observability.py returns at
  // most `n` rows, default 100, and count is that same list's length) — NOT
  // an uncapped true-total distinct from `entries` the way
  // DeadLetterReport.entry_count is. Kept as its own field for parity with
  // that shape and in case the backend later caps entries below count.
  count: number;
  reason: string | null;
}

/**
 * One derived circuit-breaker trip — the merged kill-switch + risk-gate-block
 * severity view (`gui/circuit_breakers.py`, ported from the legacy Streamlit
 * `gui/panels/gravity_audit.py::_render_circuit_breaker_dashboard`). Unlike
 * `RiskGateBlockEntry` (the raw, undeduped JSONL tail), each trip here is
 * already classified by severity and deduped to the most recent one per
 * (check, strategy) within the composite's `window_hours` — the kill switch,
 * when active, always sorts first.
 */
export interface CircuitBreakerTrip {
  name: string; // stable breaker id, e.g. "global_kill_switch", "portfolio_heat"
  severity: "CRITICAL" | "WARNING";
  summary: string; // one-line operator-facing description
  triggered_at: string | null; // ISO timestamp; null when the record carries none
  threshold: number | null; // the configured limit; null when not recorded (CONSTRAINT #4)
  observed: number | null; // the value that crossed it; null when not recorded
}

export interface CircuitBreakerCounts {
  critical: number;
  warning: number;
  total: number;
}

export interface CircuitBreakerSummary {
  trips: CircuitBreakerTrip[];
  counts: CircuitBreakerCounts; // feeds the KPI strip
  window_hours: number;
  reason: string | null; // present when trips is empty
}

/**
 * Host + current-process CPU/memory/disk snapshot (`gui/observability_telemetry
 * .collect_system_telemetry`, ported from the legacy Streamlit Observability
 * tab's "System Telemetry" section). Unlike every other `ObservabilitySummary`
 * section, this is NOT a read of a persisted artifact -- host resource usage
 * is inherently point-in-time, so `sampled_at` is "now", not a historical
 * series. `psutil_available: false` (e.g. the dependency is missing in this
 * environment) nulls every metric rather than fabricating a 0 (CONSTRAINT #4).
 */
export interface SystemTelemetry {
  psutil_available: boolean;
  cpu_percent: number | null; // 0-100
  cpu_count_logical: number | null;
  load_avg_1m: number | null; // POSIX only -- null on platforms without getloadavg
  memory_percent: number | null; // 0-100
  memory_used_bytes: number | null;
  memory_total_bytes: number | null;
  disk_percent: number | null; // 0-100, of the platform root volume
  disk_used_bytes: number | null;
  disk_total_bytes: number | null;
  process_rss_bytes: number | null; // this API process's resident memory
  process_cpu_percent: number | null;
  process_threads: number | null;
  sampled_at: string | null; // ISO timestamp of this sample
  reason: string | null; // present when psutil_available is false
}

/**
 * One durable position-sizing guardrail event (`sizing/cap_audit_store.py`'s
 * `sizing_cap_events` table, via `CapAuditStore._row_to_dict`). Distinct from
 * the per-cycle `Sizing_Was_Capped`/`Sizing_Binding_Constraint` columns
 * already surfaced elsewhere -- this is the DURABLE history across cycles.
 */
export interface SizingCapEvent {
  id: number;
  timestamp: string | null;
  cycle_id: string | null;
  symbol: string;
  strategy_id: string | null;
  raw_weight: number | null;
  final_weight: number | null;
  binding_constraint: string | null;
  was_capped: boolean;
}

/**
 * GET /observability/summary's `sizing_cap_audit` key -- the last N (default
 * 100) durable sizing-cap events, ported from the legacy Streamlit
 * Observability tab's "Sizing Cap-Event Audit Trail" section
 * (`gui/panels/observability.py::_render_observability_sizing_cap_audit`).
 * `events` is empty (never fabricated) when `SIZING_CAP_AUDIT_ENABLED` is
 * off or nothing has been recorded yet -- `reason` explains which.
 */
export interface SizingCapAuditTrail {
  events: SizingCapEvent[];
  count: number;
  capped_count: number;
  audit_enabled: boolean;
  escalation_enabled: boolean;
  escalation_threshold_cycles: number;
  escalation_factor: number | null;
  reason: string | null;
}

/**
 * GET /observability/summary's `heartbeat` key -- the CURRENT orchestrator
 * heartbeat age (seconds since `output/heartbeat.txt` was last written by
 * `main_orchestrator.py`'s async heartbeat task) + a freshness label
 * (`shared.observability_panel_helpers.heartbeat_status`).
 *
 * Deliberately carries NO trend/history: the legacy Streamlit "Heartbeat Age
 * Trend" sparkline is a 60-sample ring buffer held only in
 * `st.session_state` -- never persisted to disk -- so there is nothing
 * durable for this stateless HTTP endpoint to honestly serve as a series
 * (CONSTRAINT #4: no fabricated single-point "trend"). `history_available`
 * is always `false`; `history_note` explains why, so the UI can render that
 * honestly instead of a one-point sparkline that implies more than it shows.
 */
export interface HeartbeatSummary {
  age_seconds: number | null;
  status: string | null; // e.g. "🟢 Fresh" / "🟡 Slow" / "🔴 Stale" / "⚪ No heartbeat"
  history_available: false;
  history_note: string;
  reason: string | null; // present when age_seconds is null
}

/** One strategy's realized P&L bucket (`strategy_id: null` is a REAL bucket
 * for untagged trades -- never dropped, never merged into another row). */
export interface StrategyPnlRow {
  strategy_id: string | null;
  realized_pnl: number | null;
  trade_count: number;
}

/**
 * GET /observability/summary's `strategy_pnl` key -- realized P&L grouped by
 * strategy from `transactions_store.TransactionsStore`. This is the
 * FUNCTIONAL replacement for the legacy Streamlit "Strategy P&L" section,
 * which is dead code against real data (it groups by a `strategy_id` column
 * that has never existed on the `Trade` model, and reads a `realized_pnl`
 * column that was never stored -- see `pilots/observability.py
 * ::strategy_pnl_summary`'s docstring for the full honesty note). Rows are
 * sorted most-profitable-first.
 */
export interface StrategyPnlSummary {
  rows: StrategyPnlRow[];
  total_realized_pnl: number | null;
  reason: string | null;
}

export interface ObservabilitySummary {
  portfolio_risk: PortfolioRiskMetrics;
  portfolio_heat: PortfolioHeatMetric;
  equity_curve: EquityDrawdownCurve;
  regime: RegimeOverlay;
  forecast_skill: PortfolioForecastSkill;
  forecast_skill_by_symbol: ForecastSkillBySymbol;
  risk_gate_blocks: RiskGateBlockLog;
  latency_heatmap: LatencyHeatmap;
  circuit_breakers: CircuitBreakerSummary;
  system_telemetry: SystemTelemetry;
  sizing_cap_audit: SizingCapAuditTrail;
  heartbeat: HeartbeatSummary;
  strategy_pnl: StrategyPnlSummary;
}

/**
 * GET /portfolio/equity-curve — account equity curve + a PARALLEL buying-power
 * series (G14 -- the webapp port of the legacy Streamlit Analytics tab's
 * buying-power overlay checkbox). Both series independently drop a point
 * whose own value is missing/non-finite rather than truncating the OTHER
 * series to match (CONSTRAINT #4) -- `buying_power_curve` can legitimately
 * have fewer points than `curve`, or vice-versa. `buying_power_curve` is
 * `[]` -- never fabricated -- on the same cold-start conditions as `curve`.
 */
export interface EquityCurveResponse {
  range: PerfRange;
  curve: CurvePoint[];
  buying_power_curve: CurvePoint[];
}

// ---------------------------------------------------------------------------
// GET /observability/logs — bounded, parsed tail of logs/investyo.log. Kept
// as its own endpoint (not a key on ObservabilitySummary above) since a log
// tail is a meaningfully heavier payload than that composite's other
// (scalar) sections and is naturally an on-demand view. See
// pilots/observability.py::log_aggregation for the full backend contract.
// ---------------------------------------------------------------------------

export const LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] as const;
export type LogLevel = (typeof LOG_LEVELS)[number];

/** One parsed line from logs/investyo.log. `level`/`timestamp` are `null` for
 * an unparseable continuation line (e.g. a traceback frame) -- `parsed` is
 * `false` in that case and `raw` still carries the original text so the
 * operator never loses context. */
export interface LogAggregationEntry {
  timestamp: string | null;
  level: LogLevel | null;
  logger_name: string | null;
  message: string;
  raw: string;
  parsed: boolean;
}

export type LogLevelTally = Record<LogLevel | "UNPARSED", number>;

/**
 * `total_lines`/`tally`/`systemic_count`/`symbol_specific_count` reflect the
 * FULL last-1000-line read tail regardless of the `limit` query param, which
 * only trims `entries` (the most recent `limit`, oldest-first). Deliberately
 * excludes the legacy Streamlit panel's per-symbol message drilldown --
 * `symbol_specific_count` is a count only, not a breakdown by ticker (a
 * scope-narrowing decision for this low-priority, mobile-facing view).
 */
export interface LogAggregation {
  log_path: string | null;
  total_lines: number;
  tally: LogLevelTally;
  systemic_count: number;
  symbol_specific_count: number;
  entries: LogAggregationEntry[];
  returned_count: number;
  reason: string | null; // present when entries is empty
}

// ---------------------------------------------------------------------------
// Phase-4 Data Explorer / Signal Breakdown / Forecast Viewer
// (data_api.py :8603, metrics_api.py :8604)
// ---------------------------------------------------------------------------

/** GET /data/bars/{symbol} — one daily OHLCV row (`[]` when no bars). */
export interface Bar {
  date: string; // ISO date
  Open: number | null;
  High: number | null;
  Low: number | null;
  Close: number | null;
  Volume: number | null;
}

/**
 * GET /data/fundamentals/{symbol} — a yfinance `.info`-shaped metric dict.
 * Keys are provider-defined (trailingPE, priceToBook, returnOnEquity, ...);
 * a value is `null` when the provider omitted/couldn't compute it (never a
 * fabricated 0 — CONSTRAINT #4). 404 when the symbol has no coverage at all.
 */
export type Fundamentals = Record<string, number | string | null>;

/**
 * GET /data/macro — raw current-snapshot macro dict from `fetch_macro_raw`
 * (VIXCLS, T10Y2Y, Sahm, credit spread, ...). Keys are source-defined and a
 * value may be `null`; the screen labels the ones it knows and lists the rest.
 */
export type MacroSnapshot = Record<string, number | string | null>;

/**
 * GET /data/macro/history?series=VIXCLS — daily historical values for one
 * FRED macro series from `HistoricalStore`'s `macro_history` cache
 * (`data/historical_store.py::get_macro`). Distinct from `MacroSnapshot`
 * above, which is a current-snapshot scalar only. A gap day (FRED didn't
 * publish, e.g. a market holiday) is a real `null`, never a carried-forward
 * value.
 */
export interface MacroHistoryPoint {
  date: string; // ISO date (YYYY-MM-DD)
  value: number | null;
}

export interface MacroHistorySeries {
  series_id: string;
  points: MacroHistoryPoint[];
  reason: string | null; // non-null only when points is empty
}

/** One signal module's contribution within a symbol's blended score. */
export interface SignalModuleScore {
  name: string;
  // `score` is the module's raw [-1,1] (long-only modules [0,1]) output;
  // `null` when the module didn't run for this symbol (never fabricated 0).
  score: number | null;
  weight: number;
  // contribution = score * weight; `null` when score is null.
  contribution: number | null;
}

/**
 * GET /metrics/signals/{symbol} — per-module breakdown of a symbol's blended
 * signal. `action`/`conviction` come from `engine.advisory.evaluate`;
 * `final_score` + `modules` from a direct `SignalAggregator.aggregate`.
 * Any field is `null` on a cold start / no bars (honest, never fabricated).
 */
export interface SignalBreakdown {
  symbol: string;
  action: "BUY" | "SELL" | "HOLD" | null;
  /** Words to show instead of `action` ("Watch only: not proven" for an unproven BUY). Null/absent: show `action`. */
  headline?: string | null;
  /** One sentence on why the call is, or isn't, proven. */
  evidence_note?: string | null;
  conviction: number | null;
  final_score: number | null;
  modules: SignalModuleScore[];
}

/**
 * One signal module's universe-wide driver weight — see
 * `SignalImportance` below for the full honesty contract. NOT a SHAP value.
 */
export interface SignalImportanceRow {
  name: string;
  // mean(|score * weight|) across symbols where this module scored, in
  // SCORE POINTS (score in [-1, 1] x a settings.SIGNAL_WEIGHTS entry of
  // ~10-45) -- not a fraction or a percent. `null` when n_symbols_scored is
  // 0 (never a fabricated 0, which would read as "definitely unimportant"
  // rather than "no data this batch"). The live endpoint sends only these
  // three fields per row (no normalized share, no config weight).
  mean_abs_contribution: number | null;
  n_symbols_scored: number;
}

/**
 * GET /metrics/signals/importance?symbols=A,B,C — universe-wide signal-
 * module driver weights (`api/metrics_api.py::_signal_importance`).
 *
 * Deliberately NOT SHAP / feature importance: `mean_abs_contribution` is a
 * linear, configured-weight decomposition (mean(|score * weight|) using the
 * same `settings.SIGNAL_WEIGHTS` every per-symbol breakdown uses) — it
 * captures no feature interactions and no marginal contribution. See the
 * "signal driver weight" glossary entry for the reader-facing version of
 * this same disclaimer; never relabel this UI as SHAP.
 *
 * Every registered module appears in `rows`, even one that scored zero
 * symbols in this batch (`mean_abs_contribution: null`) — an honest empty
 * row, not a silently missing one. `n_symbols_requested` may be less than
 * the caller's symbol list length if the server capped it (each symbol is
 * a real per-symbol compute, not a persisted read).
 */
export interface SignalImportance {
  rows: SignalImportanceRow[];
  n_symbols_requested: number;
  n_symbols_scored: number;
}

// ---------------------------------------------------------------------------
// Forecasts screen (forecasting rebuild F6) — pilots_api.py :8602,
// pilots/forecasts.py. Both routes READ persisted state only: the pipeline's
// published forecast from state_snapshot.json and the forecast_errors ledger.
// Neither refits a model (the old GET /metrics/forecast/{symbol} refit is no
// longer called by the webapp). Every value the backend cannot measure is
// `null` with a `reason` (CONSTRAINT #4) — never 0.
// ---------------------------------------------------------------------------

/** The live F3 naive-gate settings (FORECAST_NAIVE_GATE_* / FORECAST_SKILL_WINDOW_DAYS). */
export interface ForecastGateSettings {
  /** FORECAST_NAIVE_GATE_ENABLED — true: the gated blend is published; false: the gate runs in shadow only. */
  enabled: boolean;
  min_improvement: number | null;
  min_obs: number | null;
  /** FORECAST_NAIVE_GATE_MAX_P_VALUE: max chance the edge is luck; 1 = no test. Absent on an older backend. */
  max_p_value?: number | null;
  window_days: number | null;
}

/** Forecast z settings (F5). `null` on the wire until F5-1 lands. */
export interface ForecastZSettings {
  enabled: boolean;
  threshold: number | null;
  min_obs: number | null;
}

/** One horizon of one symbol's PUBLISHED forecast (GET /forecasts). */
export interface ForecastHorizonCell {
  forecast: number | null;
  lower: number | null;
  upper: number | null;
  /** true = this horizon's forecast is a fallback (the models did not converge); null = not recorded. */
  is_fallback: boolean | null;
  /** true = the naive gate admitted no model, so the published forecast is naive ("price stays flat"); null = not recorded. */
  gated_naive: boolean | null;
  /** Forecast z (F5). null until F5-1, with `z_reason` saying why. */
  z: number | null;
  z_reason: string | null;
  err: number | null;
  err_n: number | null;
}

/** What the forecast changed this cycle, for one symbol. */
export interface ForecastImpact {
  /** score_components.forecast_alignment — the forecast's points in the composite score; null = not recorded. */
  alignment_points: number | null;
  score: number | null;
  action: string | null;
  action_tier: string | null;
  /** Approximate: score minus alignment_points, cut at the StrategyEngine tiers (see tier_note). */
  action_tier_without_forecast: string | null;
  tier_changed_by_forecast: boolean | null;
  tier_note: string;
  advisory_action: string | null;
  /** Advisory holding rules the forecast fired: [] = none fired; null = no advisory recommendation recorded. */
  advisory_effects: string[] | null;
  sell_range: string | null;
  /** true = the sell-zone top came from the 30-day forecast; false = from the ATR leg; null = no active sell zone / not derivable. */
  sell_hi_from_forecast: boolean | null;
}

export interface ForecastRow {
  symbol: string;
  price: number | null;
  held: boolean;
  /** Keyed "10" | "30" | "60" | "90". */
  horizons: Record<string, ForecastHorizonCell>;
  impact: ForecastImpact;
}

/** GET /forecasts — the universe table. Cold start = empty rows + `reason`, not a 404. */
export interface ForecastsView {
  as_of: string | null;
  source: string;
  gate: ForecastGateSettings;
  z: ForecastZSettings | null;
  horizons: number[];
  rows: ForecastRow[];
  reason: string | null;
}

/** One model's skill vs the naive baseline over the ledger window. */
export interface ForecastSkillRow {
  model: string;
  n: number | null;
  /** Median |ln(forecast / actual)| — a log error (0.02 is about 2%). */
  median_abs_log_error: number | null;
  naive_median_abs_log_error: number | null;
  /** Share (0-1) of pairs where the model's error was strictly below naive's. */
  pct_beating_naive: number | null;
  wins: number | null;
  losses: number | null;
  ties: number | null;
  sign_test_p: number | null;
  direction_hit_rate: number | null;
  direction_n: number | null;
}

/** The last gate decision actually recorded on a `gated_blend` ledger row. */
export interface ForecastGateDecision {
  forecast_day: string | null;
  forecast_ts: string | null;
  fallback_to_naive: boolean | null;
  admitted: string[];
}

/** What the gate would decide now on matured outcomes. */
export interface ForecastGateEvaluation {
  admitted: string[];
  /** model -> rejection reason, verbatim from compute_naive_gate. */
  rejected: Record<string, string>;
  fallback_to_naive: boolean;
}

/** Monte-Carlo band coverage against one realized outcome. */
export interface ForecastCoverageCell {
  n: number;
  empirical: number | null;
  nominal: number | null;
  reason: string | null;
}

export interface ForecastSummaryHorizon {
  /** "gated_blend" when the gate is on, else "blend". */
  published_model: string;
  /** Skill scored on TOTAL RETURN (price plus dividends) — the blend-weight / gate basis. */
  skill: ForecastSkillRow[];
  skill_reason: string | null;
  /** The same skill scored on the PLAIN SHARE PRICE. Rows without a price
   *  outcome are left out, never scored on total return instead. */
  skill_price_return: ForecastSkillRow[];
  skill_price_return_reason: string | null;
  gate: {
    last_decision: ForecastGateDecision | null;
    evaluation: ForecastGateEvaluation | null;
    evaluation_note: string;
    reason: string | null;
  };
  /** Price, with a total-return fallback on rows scored before the price column (what calibration reads). */
  mc_coverage: ForecastCoverageCell;
  /** The band checked strictly against each outcome, no fallback between them. */
  mc_coverage_by_convention: {
    price_return: ForecastCoverageCell;
    total_return: ForecastCoverageCell;
  };
}

/** GET /symbols/{ticker}/forecast-summary — one symbol's ledger view. No history = empty + `reason`, not a 404. */
export interface ForecastSummary {
  symbol: string;
  as_of: string | null;
  window_days: number | null;
  gate: ForecastGateSettings;
  /** field -> the outcome it is scored on ("total_return", "price_return", ...). */
  scoring_conventions: Record<string, string>;
  /** Keyed "10" | "30" | "60" | "90"; `{}` when the ledger is unavailable. */
  horizons: Record<string, ForecastSummaryHorizon>;
  reason: string | null;
}

// ---------------------------------------------------------------------------
// On-demand AI generation (data_api.py :8603, llm/schemas.py) — POST
// /data/ai/commentary/{symbol}, /data/ai/chart/{symbol}, /data/ai/research/{symbol}.
// Each call is operator-triggered (never automatic), qualitative-only
// (CONSTRAINT #4 — no field here is a fabricated numeric price target or
// score), and independently honest: `available: false` always carries a
// specific `reason`, `payload` is `null` in that case, never a partial guess.
// ---------------------------------------------------------------------------

/**
 * Claude analyst-grade narrative for a single symbol (llm/schemas.py
 * `AnalystRationale`). `key_risks` is 1-3 short bullets when present.
 */
export interface AnalystRationalePayload {
  headline: string;
  why_now: string;
  key_risks: string[];
  invalidation: string;
}

/** POST /data/ai/commentary/{symbol} response. */
export interface AiCommentaryResponse {
  available: boolean;
  reason: "disabled" | "missing_key" | "generation_failed" | null;
  payload: AnalystRationalePayload | null;
}

/**
 * Gemini Vision chart-pattern interpretation (llm/schemas.py
 * `ChartPatternRead`). `support_levels` / `resistance_levels` are qualitative
 * descriptions (never numeric), each list capped at 3 items.
 */
export interface ChartPatternPayload {
  pattern_name: string;
  trend_direction: "bullish" | "bearish" | "neutral";
  support_levels: string[];
  resistance_levels: string[];
  narrative: string;
  confidence: "low" | "medium" | "high";
}

/**
 * POST /data/ai/chart/{symbol} response. `chart_png_base64` may be non-null
 * even when `available` is `false` (the chart rendered fine but the AI read
 * failed, e.g. `reason: "generation_failed"`) — render the image whenever
 * `chart_png_base64` is present, independent of `available`/`payload`.
 */
export interface AiChartResponse {
  available: boolean;
  reason:
    | "disabled"
    | "missing_key"
    | "no_bars"
    | "chart_render_failed"
    | "generation_failed"
    | null;
  payload: ChartPatternPayload | null;
  chart_png_base64: string | null;
}

/**
 * Opal (OpenAI/Gemini) grounded research brief (llm/schemas.py
 * `ResearchBrief`). `catalysts`/`risk_factors`/`recent_developments` are
 * PLAIN STRING lists (each item a short bullet, NOT nested objects) drawn
 * from real retrieved news/earnings/macro — may be empty when the grounding
 * packet yielded none, never fabricated to fill the list.
 */
export interface ResearchBriefPayload {
  thesis_context: string;
  catalysts: string[];
  risk_factors: string[];
  recent_developments: string[];
  data_confidence: "low" | "medium" | "high";
  sources_note: string;
}

/** POST /data/ai/research/{symbol} response. */
export interface AiResearchResponse {
  available: boolean;
  reason: "disabled" | "generation_failed" | null;
  payload: ResearchBriefPayload | null;
}

// ---------------------------------------------------------------------------
// Recommendation Tracking & Calibration (pilots/calibration.py) — GET
// /calibration/summary, GET /calibration/edge-by-strategy, POST /decisions.
// ---------------------------------------------------------------------------

/**
 * One conviction bin of the reliability diagram. `win_rate` is `null` when the
 * bin has fewer than `min_trades_per_bin` trades (insufficient sample — never a
 * fabricated rate, CONSTRAINT #4). `perfect_calibration` == `bin_center` (the
 * y=x reference for that bin).
 */
export interface CalibrationBin {
  bin_low: number | null;
  bin_high: number | null;
  bin_center: number | null;
  conviction_mean: number | null;
  win_rate: number | null;
  count: number;
  perfect_calibration: number | null;
}

/** GET /calibration/summary -> calibration section. */
export interface Calibration {
  bins: CalibrationBin[];
  total: number;
  overall_win_rate: number | null;
  calibration_error: number | null;
  n_scored_bins: number;
  n_bins: number;
  min_trades_per_bin: number;
  reason: string | null;
}

/** One logged BUY signal's model-vs-operator comparison. Returns are fractions. */
export interface RecTrackingRow {
  symbol: string;
  signal_ts: string | null;
  signal_action: string | null;
  conviction: number | null;
  action_taken: string | null;
  model_return: number | null;
  actual_return: number | null;
  days_held: number | null;
  trade_id: number | null;
  completed: boolean;
}

/** GET /calibration/summary -> recommendation_tracking section. */
export interface RecommendationTracking {
  horizon_days: number;
  model_return: number | null;
  operator_return: number | null;
  delta: number | null;
  n_signals: number;
  n_acted: number;
  n_completed: number;
  n_with_exit: number;
  rows: RecTrackingRow[];
  reason: string | null;
}

/** One current-signal MFE/MAE point (fractions of entry price). */
export interface MfeMaePoint {
  symbol: string;
  mfe: number;
  mae: number;
  edge_ratio: number | null;
  conviction: number | null;
  action: string;
}

/** GET /calibration/summary -> mfe_mae section. */
export interface MfeMaeView {
  points: MfeMaePoint[];
  reason: string | null;
}

/** One row of the operator decision journal. `trade_id` null == unlinked. */
export interface DecisionEntry {
  symbol: string | null;
  action_taken: string | null;
  signal_action: string | null;
  conviction: number | null;
  notes: string;
  timestamp: string | null;
  signal_ts: string;
  trade_id: number | null;
}

/** GET /calibration/summary -> recent_decisions section. */
export interface RecentDecisions {
  decisions: DecisionEntry[];
  reason: string | null;
}

/** GET /calibration/summary — composite for the Calibration screen. */
export interface CalibrationSummary {
  calibration: Calibration;
  recommendation_tracking: RecommendationTracking;
  mfe_mae: MfeMaeView;
  recent_decisions: RecentDecisions;
}

/** One strategy's aggregated edge-ratio row. NaN aggregates -> null. */
export interface EdgeByStrategyRow {
  strategy: string;
  n_trades: number;
  mean_edge_ratio: number | null;
  median_edge_ratio: number | null;
  mean_mfe: number | null;
  mean_mae: number | null;
  /** Trades that never moved against entry (MAE 0): ratio +inf, kept in n/median/means. */
  n_zero_mae_trades: number;
}

export type AdviceAction = "BUY" | "SELL" | "HOLD";

/**
 * One action's record at one horizon. Rates are fractions; `null` means not
 * measured (never 0). `calls_scored` counts non-overlapping calls only.
 * `hit_ci` / `edge_ci` stay null until there is enough data to judge.
 */
export interface AdviceHorizonScore {
  horizon: number;
  calls_logged: number;
  calls_measured: number;
  calls_scored: number;
  periods: number;
  right: number;
  hit_rate: number | null;
  hit_ci: [number, number] | null;
  baseline_rate: number | null;
  avg_vs_spy: number | null;
  edge: number | null;
  edge_ci: [number, number] | null;
  right_vs_nothing: number | null;
  avg_return: number | null;
  verdict: "not_enough_data" | "better" | "worse" | "unclear";
  verdict_text: string;
}

export interface AdviceActionRecord {
  definition: string;
  calls_logged: number;
  holding_unknown: number | null;
  by_horizon: Record<string, AdviceHorizonScore>;
  /** The sentence shown beside a new call of this kind. */
  summary: string;
}

/**
 * GET /calibration/advice-scorecard — how often past calls were right against
 * SPY (shared/advice_scorecard.py). `actions` and `calls_logged` are null, with a
 * `reason`, when the log couldn't be read; the other fields are then absent.
 */
export interface AdviceScorecard {
  calls_logged: number | null;
  actions: Record<AdviceAction, AdviceActionRecord> | null;
  reason: string | null;
  generated_at: string;
  horizons?: number[];
  main_horizon?: number;
  min_calls?: number;
  min_periods?: number;
  hold_margins?: Record<string, number>;
  symbols?: number;
  first_session?: string | null;
  last_session?: string | null;
  last_updated_at?: string | null;
  waiting?: number;
  unmeasurable?: number;
  caveats?: string[];
}

/** GET /calibration/edge-by-strategy — the heavier, lazy-loaded recompute. */
export interface EdgeByStrategy {
  rows: EdgeByStrategyRow[];
  reason: string | null;
}

/** POST /decisions request body. */
export interface DecisionCreateRequest {
  symbol: string;
  action_taken: "acted" | "passed" | "modified";
  signal_action: string;
  conviction: number | null;
  notes: string;
  signal_ts?: string;
}

/** POST /decisions response — the created entry, with the resolved trade link. */
export interface DecisionCreateResult {
  symbol: string;
  action_taken: string;
  signal_action: string;
  conviction: number | null;
  notes: string;
  timestamp: string;
  signal_ts: string;
  trade_id: number | null;
  trade_linked: boolean;
}

/** How an argument is supplied — mirrors cli_introspect's arg_kind. */
export type ArgKind = "required" | "optional" | "variadic";

/** An optional/flag argument of a CLI command (from the command manifest). */
export interface CommandOption {
  name: string; // canonical, e.g. "--interval"
  aliases: string[]; // every option string, e.g. ["-v", "--version"]
  description: string | null;
  default: string | number | boolean | null;
  choices: string[] | null;
  required: boolean;
  arg_kind: ArgKind;
  metavar: string | null;
  takes_value: boolean; // false for store_true/false/count/const flags
}

/** A positional argument of a CLI command. */
export interface CommandArg {
  name: string;
  description: string | null;
  default: string | number | boolean | null;
  choices: string[] | null;
  arg_kind: ArgKind;
  metavar: string | null;
}

/** A CLI command — a top-level entry point, or one subcommand (recursive). */
export interface CommandSpec {
  name: string; // typed name, e.g. "main_orchestrator.py" / "validation.harness" / "get"
  invocation: string; // full run prefix, e.g. "python -m validation.harness"
  aliases: string[]; // subcommand aliases (top-level commands: [])
  description: string | null;
  options: CommandOption[];
  positionals: CommandArg[];
  subcommands: CommandSpec[];
}

/**
 * GET /commands — the CLI command manifest that powers the command bar's
 * autocomplete + validation. `commands` is empty (with a `reason`) on a cold
 * start where the manifest hasn't been generated yet — never a fabricated list
 * (CONSTRAINT #4).
 */
export interface CommandManifest {
  generated_at: string | null;
  command_count: number;
  dead_letters?: string[];
  /**
   * Live strategy names from scripts/refresh_validations.py's STRATEGY_REGISTRY,
   * generated into the manifest by scripts/build_command_manifest.py. Optional
   * for backward compat with older mocks/manifests (mirrors `dead_letters?`) --
   * consumers should fall back to commandParse.ts's REGISTERED_STRATEGIES
   * constant when this is absent or empty.
   */
  strategy_registry?: string[];
  commands: CommandSpec[];
  reason: string | null;
}

/** One proposed order from the gated Robinhood execution queue. */
export interface ExecutionQueueIntent {
  symbol: string;
  action: "BUY" | "SELL" | string;
  side: string;
  qty: number | null;
  target_notional: number | null;
  conviction: number | null;
  gate_allowed: boolean;
  gate_reasons: string[];
  allow_place: boolean;
  rationale: string;
  /**
   * Optional — a queue entry that hasn't been assigned an idempotent order
   * ID yet (e.g. blocked pre-gate) may omit it; never fabricate one
   * client-side (CONSTRAINT #4). Existing callers already fall back to
   * `${symbol}-${side}` for list keys, so this stayed safe to widen.
   */
  client_order_id?: string | null;
  /**
   * Real per-intent attribution (never guessed from `rationale` free text —
   * CONSTRAINT #4): `"advisory"` for the base advisory engine, `"composed"`
   * when netted across more than one Pilot follow, or a real followed
   * Pilot's `pilot_id`.
   */
  follow_type?: string;
  /** Real strategy/signal-module attribution string, when the queue builder has one. */
  strategy?: string;
  /** Real contributing signal-source names (news/sentiment/etc.), when available. */
  sources?: string[];
  /** The quote price the intent was proposed against — null/absent when unpriced. */
  proposed_price?: number | null;
}

/** Query parameters for GET /execution-queue */
export interface ExecutionQueueParams {
  action?: string;
  follow_type?: string;
  status_filter?: string;
  min_conviction?: number;
}

/**
 * GET /execution-queue — a READ-ONLY view of `output/execution_queue.json`.
 * This is not an order-placement API: per execution/queue_builder.py's module
 * contract, only a live Claude Code agent session (the robinhood-execution
 * skill) ever calls the Robinhood MCP's place_equity_order tool. `intents` is
 * empty (with a `reason`) on a cold start — never a fabricated queue
 * (CONSTRAINT #4).
 */
export interface ExecutionQueue {
  generated_at: string | null;
  mode: "off" | "review" | "live" | string;
  kill_switch_active: boolean;
  max_notional_per_order: number;
  n_intents: number;
  n_placeable: number;
  stale: boolean;
  age_seconds: number | null;
  intents: ExecutionQueueIntent[];
  /**
   * Every distinct real `follow_type` value present in the UNFILTERED queue
   * (regardless of the currently-applied filters) — lets a caller build a
   * filter control without hardcoding pilot names.
   */
  available_follow_types?: string[];
  reason: string | null;
}

// ---------------------------------------------------------------------------
// Agentic Trading tab — GET /agentic/status, GET /agentic/discovery,
// PUT /agentic/scan-config.
// ---------------------------------------------------------------------------

/** GET /agentic/status -> queue sub-section. Mirrors ExecutionQueue's summary
 *  fields (never the full intents list -- that's ExecutionQueueSection's job). */
export interface AgenticQueueSummary {
  mode: "off" | "review" | "live" | string;
  generated_at: string | null;
  n_intents: number;
  n_placeable: number;
  stale: boolean;
  age_seconds: number | null;
}

/** GET /agentic/status -> agent_loop sub-section, from
 *  engine/advisory_agent.py's persisted AgentState (output/agent_state.json).
 *  `reason` is set (and the numeric fields are honest zeros, not fabricated)
 *  when the advisory-loop agent hasn't completed a cycle yet. */
export interface AgentLoopStatus {
  cycle_count: number;
  last_cycle_iso: string | null;
  backlog_count: number;
  reason: string | null;
}

/** One Robinhood trade approval the agents sent to the operator's phone. */
export interface AgenticApprovalRow {
  approval_id: string;
  symbol: string | null;
  side: "buy" | "sell" | string | null;
  /** Shares sent; null when no placed record matches (never a guessed 0). */
  qty: number | null;
  /** Last state the Trader agent recorded — not a live Robinhood read. */
  state: "pending" | "approved" | "declined" | "expired" | "auto_approved" | "unknown" | string;
  submitted_at: string | null;
  recorded_at: string | null;
  run_id: string | null;
  /** Quoted only when the run's validator accepted it; otherwise null. */
  thesis: string | null;
  invalidation: string | null;
  /**
   * Pending rows only: true when the latest event was recorded before today
   * (UTC) or at an unreadable time. Only a running agent cycle refreshes
   * approval states, so Robinhood has probably expired it; such rows are not
   * counted in `n_pending`. Absent on decided (`recent`) rows.
   */
  unconfirmed?: boolean;
}

/** The latest unattended /rh-agentic-cycle run (cycle.json). */
export interface AgenticCycleStatus {
  run_id: string | null;
  status: "running" | "completed" | "failed" | string | null;
  mode: "review" | "live" | string | null;
  launched_by: "timer" | "manual" | string | null;
  started_at: string | null;
  finished_at: string | null;
  failed_stage: string | null;
  reason: string | null;
  summary_title: string | null;
  /**
   * True when `status` is still "running" long past the launcher's hard
   * timeout (+15 min): the launcher was likely interrupted. False when the
   * start time is unreadable (never guessed).
   */
  stalled: boolean;
}

/**
 * GET /agentic/approvals — trade approvals the four-agent cycle sent to the
 * operator's phone, plus the last cycle's status. Read-only: approving and
 * declining happen in the Robinhood app, never here.
 */
/** Latest Agent 5 (Reviewer) burn-in verdict. READY is advice; going live is the operator's call. */
export interface AgenticBurnin {
  day: string | null;
  ready: boolean;
  review_days: number | null;
  required_days: number | null;
  /** Every criterion still unmet, in plain words. */
  unmet: string[];
  /** Safety invariants that failed (e.g. "order_without_phone_approval"); empty = all pass. */
  safety_failures: string[];
}

export interface AgenticApprovals {
  pending: AgenticApprovalRow[];
  recent: AgenticApprovalRow[];
  /** Pending rows recorded today (UTC) — the ones really waiting on the operator. */
  n_pending: number;
  /** Pending rows last recorded on an earlier day (`unconfirmed: true`); not in `n_pending`. */
  n_unconfirmed: number;
  last_cycle: AgenticCycleStatus | null;
  /** Null until the Reviewer has run once. */
  burnin: AgenticBurnin | null;
  note: string;
}

/**
 * GET /agentic/status — composite "what is the agent doing" answer for the
 * Agentic Trading tab's header. Read-only; never places an order (see
 * ExecutionQueue's docstring for why this API can't and doesn't).
 */
export interface AgenticStatus {
  mode: "off" | "review" | "live" | string;
  advisory_only: boolean;
  kill_switch: { active: boolean; reason: string | null };
  queue: AgenticQueueSummary;
  agent_loop: AgentLoopStatus;
  /** `settings.DAEMON_AGENTIC_QUEUE_MODE` as THIS API process reads it — a
   * running daemon may hold a different value until it re-reads its flags.
   * Distinct from `mode`/`queue.mode` (the queue file's execution mode).
   * Optional only so an older backend without the field still type-checks;
   * render "unknown" when absent, never a default. */
  daemon_queue_mode?: "off" | "shadow" | "primary";
}

// ---------------------------------------------------------------------------
// GET /readiness (pilots/readiness.py) — the paper track record (closed-trade count) + the 90-day
// track-record gate. Each block is EITHER `{available:false, reason}` (and
// nothing else) OR the full measured shape. A missing paper_closed_trades
// table is "unavailable", never a 0 count (CONSTRAINT #4).
// ---------------------------------------------------------------------------

export interface ReadinessUnavailable {
  available: false;
  reason: string;
}

export interface FreezeExcludedTrade {
  trade_id: number | null;
  symbol: string | null;
  reason: string;
}

export interface FreezeOpenPosition {
  symbol: string;
  side: "long" | "short" | null;
  qty: number | null;
  avg_entry_price: number | null;
  entry_ts: string | null;
  days_held: number | null;
  mark_price: number | null;
  /** "stored_close" | "live_quote" | "unavailable" */
  mark_source: string;
  mark_date: string | null;
  mark_age_days: number | null;
  unrealized_pnl: number | null;
  unrealized_pnl_pct: number | null;
  /** Sector name or the literal "unavailable". */
  sector: string;
}

export interface FreezeQuality {
  holding_period: {
    n_closed: number;
    n_measured: number;
    n_unmeasured: number;
    median_days: number | null;
    mean_days: number | null;
    share_under_1d: number | null;
    buckets: Record<"<1d" | "1-3d" | "3-7d" | ">=7d", number>;
  };
  close_reasons: Record<string, number>;
  entries: {
    distinct_entry_dates: number | null;
    entries_per_date: Record<string, number>;
    max_entries_single_date: number | null;
    max_single_date_share: number | null;
    n_entries_without_ts: number;
  };
  open_positions: FreezeOpenPosition[];
  open_summary: {
    n_open: number;
    n_marked: number;
    n_unmarked: number;
    total_unrealized_pnl: number | null;
    median_days_held: number | null;
  };
  sector_concentration: {
    basis: "cost_basis_notional";
    by_sector: Record<string, { n_positions: number; share: number | null }>;
    top_sector: string | null;
    top_sector_share: number | null;
    n_unknown_sector: number;
    closed_trades_by_sector: Record<string, number>;
  };
  closed_vs_open: { closed_pipeline_trades: number; open_pipeline_positions: number };
  mark_source: string;
  /** Session-clustered independence of the counted trades
   * (`scripts/feature_freeze_status.py::independence_stats`); `{error}` when it failed.
   * Optional: an older backend does not send it. */
  independence?: IndependenceStats | { error: string };
}

/** `validation/cluster_bootstrap.py::cluster_bootstrap_stats` as the freeze report forwards
 * it. Only the fields the UI renders are typed. `effective_n` is null (with a `reasons`
 * entry) when the sample is too small or degenerate — never a fabricated number. */
export interface IndependenceStats {
  n_trades: number;
  n_clusters: number;
  design_effect: number | null;
  effective_n: number | null;
  effective_n_ci: { low: number; high: number } | null;
  effective_n_caveat: string;
  reasons: Record<string, string>;
  notes: string[];
  cluster_unit?: string;
}

export interface FreezeStatusAvailable {
  available: true;
  reason: null;
  closed_pipeline_trades: number;
  excluded_pipeline_trades: FreezeExcludedTrade[];
  min_trades: number;
  target_trades: number;
  freeze_can_end: boolean;
  win_rate: number | null;
  total_realized_pnl: number | null;
  unmeasured_pnl_trades: number;
  /** null when the open-positions read failed (never [] for a failure);
   * `open_positions_error` then carries the reason. */
  open_pipeline_positions: string[] | null;
  open_positions_error: string | null;
  /** Informational only — never affects `freeze_can_end`. `{error}` when the
   * quality report itself failed. */
  quality: FreezeQuality | { error: string };
  /** How fast the Kelly sample fills (`sizing/kelly_pace.py`). Top level under `freeze`;
   * null/absent when the read failed or the backend predates it. */
  kelly_pace?: KellyPace | null;
  /** Open pipeline positions whose entry cost is unrecorded; null = could not be read. */
  entry_costs_unrecorded_open?: number | null;
}

export interface TrackRecordAvailable {
  available: true;
  reason: null;
  start_date: string;
  gate_days: number;
  /** Can be negative when the start date is in the future. */
  days_elapsed: number;
  days_remaining: number | null;
  gate_met: boolean;
  go_live_date: string | null;
  note: string;
}

export type FreezeStatus = FreezeStatusAvailable | ReadinessUnavailable;
export type TrackRecordStatus = TrackRecordAvailable | ReadinessUnavailable;

export interface ReadinessResponse {
  generated_at: string;
  freeze: FreezeStatus;
  track_record: TrackRecordStatus;
}

// ---- Phase D2: read-only risk / validation / agentic-holdings routes ----

/** One measured position in GET /risk/var-es. Returns are SIGNED, as
 *  validation/var_es.py computes them: VaR is the return at the (1 - confidence)
 *  quantile and ES the mean of the returns at or below it, so a loss is
 *  NEGATIVE (-0.021 = a 2.1 % one-day loss) and es_return <= var_return.
 *  The dollar fields are return x market value, signed the same way. */
export interface VarEsPosition {
  symbol: string;
  market_value: number;
  /** market_value / covered market value (over measured positions only). */
  weight: number | null;
  var_return: number;
  es_return: number;
  var_dollars: number;
  es_dollars: number;
  sample_size: number;
  tail_count: number;
  window_start: string | null;
  window_end: string | null;
  /** Set when the newest stored bar is older than expected (stale history). */
  stale_last_bar_date: string | null;
  /** Set when the newest stored bar is a partial (intraday) bar. */
  partial_last_bar_date: string | null;
}

/** A held position VaR/ES could not measure — left out, never zero-filled. */
export interface VarEsUnavailablePosition {
  symbol: string;
  market_value: number | null;
  reason: string;
}

export interface VarEsPortfolio {
  var_return: number;
  es_return: number;
  var_dollars: number;
  es_dollars: number;
  sample_size: number;
  tail_count: number;
  window_start: string | null;
  window_end: string | null;
  /** Market value of the measured positions (what the dollars scale by). */
  covered_market_value: number;
  total_market_value: number;
  /** covered / total; null when total is not positive. */
  coverage_fraction: number | null;
  n_positions: number;
  n_included: number;
}

/** GET /risk/var-es?confidence=&lookback= — read only, 300 s server cache.
 *  `available:false` keeps `reason`, and may still list measured positions
 *  when only the portfolio aggregate failed (CONSTRAINT #4). */
export interface VarEsResponse {
  available: boolean;
  reason: string | null;
  method: string;
  confidence: number;
  lookback: number;
  positions_source: string;
  /** fetched_at of the stored account snapshot the positions came from. */
  as_of: string | null;
  snapshot_age_hours: number | null;
  computed_at: string;
  cached: boolean;
  portfolio: VarEsPortfolio | null;
  positions: VarEsPosition[];
  unavailable: VarEsUnavailablePosition[];
}

export interface PitCoverageRow {
  symbol: string | null;
  pit_rows: number | null;
  earliest_report_date: string | null;
  latest_report_date: string | null;
}

/** GET /validation/pit-coverage. `available:false` only when the
 *  fundamentals_history table cannot be read; an empty table is
 *  `available:true, rows:[]` with a `reason`. Counts are null when unknown. */
export interface PitCoverageResponse {
  available: boolean;
  reason: string | null;
  generated_at: string;
  source: string;
  n_symbols: number | null;
  rows_with_report_date: number | null;
  rows_without_report_date: number | null;
  rows: PitCoverageRow[];
}

export type PitAuditVerdict = "PASS" | "FAIL" | "UNVERIFIABLE";

/** Which cached row the audit checks: the newest one, or the one that was
 *  current on the decision date (newest row cached on or before it). */
export type PitAuditMode = "latest" | "as_of";

/** GET /validation/pit-audit?symbol=&date=&mode= — offline audit of one
 *  cached fundamentals row. A failure to run is UNVERIFIABLE with `error`,
 *  never a PASS. 422 on a malformed symbol, date or mode. */
export interface PitAuditResponse {
  symbol: string;
  decision_date: string;
  /** Normally a PitAuditMode; typed as string like `verdict`. */
  mode: PitAuditMode | string;
  /** Normally a PitAuditVerdict; typed as string so a new backend value
   *  renders as-is instead of being coerced. */
  verdict: PitAuditVerdict | string;
  passed: boolean;
  report_date: string | null;
  report_date_source_key: string | null;
  /** Cache day (YYYY-MM-DD) of the row that was checked; null when none was. */
  row_as_of: string | null;
  fields_checked: string[];
  reason: string;
  error: string | null;
  generated_at: string;
  source: string;
}

export interface AgenticHoldingPosition {
  symbol: string;
  quantity: number | null;
  sellable: number | null;
  average_cost: number | null;
  current_price: number | null;
  market_value: number | null;
  /** False when the daemon's reader would skip this row (see skip_reason). */
  evaluable: boolean;
  skip_reason: string | null;
}

/** GET /agentic/holdings — OUTPUT_DIR/agentic/agentic_holdings.json in full.
 *  A stale file (>= max_age_hours) is still shown with `stale: true`;
 *  `used_by_daemon` says whether the daemon still reads it. */
export interface AgenticHoldingsResponse {
  available: boolean;
  reason: string | null;
  source: string | null;
  fetched_at: string | null;
  age_hours: number | null;
  stale: boolean | null;
  max_age_hours: number | null;
  used_by_daemon: boolean;
  n_positions: number | null;
  n_evaluable: number | null;
  positions: AgenticHoldingPosition[];
}

// ---- Phase D1: existing routes wired into the UI ----

/** One position of GET /data/account —
 *  `data/robinhood_portfolio.py::PortfolioPosition.to_dict()`. The Data API
 *  runs the payload through `_clean_nan`, so a non-finite number arrives as
 *  `null` (never a fabricated 0). */
export interface DataAccountPosition {
  symbol: string;
  quantity: number | null;
  average_cost: number | null;
  current_price: number | null;
  market_value: number | null;
  unrealized_pl: number | null;
  /** Percent units: 12.5 means +12.5 %. */
  unrealized_pl_pct: number | null;
  /** null = unknown (e.g. Agentic-account positions), never a fake $0. */
  dividends_received: number | null;
  name: string;
}

/**
 * GET /data/account (Data API, :8603) — `AccountSnapshot.to_dict()` of the
 * best CACHED snapshot (DB first, then the JSON cache; `allow_live_fetch=False`,
 * so a read never starts a Robinhood login). No staleness field is sent: the
 * age is computed from `fetched_at`. Errors: 404 "No account snapshot
 * available" = every cache tier was read and none holds a snapshot; 503
 * "Account snapshot read failed (<ExceptionType>)" = a tier could not be read.
 */
export interface DataAccountSnapshot {
  /** symbol -> position. */
  positions: Record<string, DataAccountPosition>;
  buying_power: number | null;
  total_equity: number | null;
  total_dividends: number | null;
  /** ISO 8601 with offset; always present on a 200. */
  fetched_at: string;
}

// GET /metrics/signals/registry is deliberately not wired: it returns
// `{registry: [{id, weight, disabled}], count}`, a strict subset of
// `StrategyMatrix.modules` (GET /strategy-matrix), which the Strategy Matrix
// screen already renders with effective regime weights too.

/**
 * One scan-discovered candidate (output/scan_candidates.json, written by the
 * `.claude/skills/agentic-discovery/` Claude Code skill — this API never
 * contacts the Robinhood MCP itself). `action`/`conviction` are null when the
 * skill couldn't cross-reference the symbol against the advisory engine —
 * never a fabricated score (CONSTRAINT #4).
 */
export interface DiscoveryCandidate {
  symbol: string;
  scan_name: string | null;
  scan_reason: string | null;
  action: string | null;
  conviction: number | null;
  discovered_at: string | null;
}

/** One operator-defined Robinhood broker-scan config (output/scan_configs.json). */
export interface ScanConfig {
  name: string;
  filters: Record<string, unknown>;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

/** Live state of the discovery auto-watch (pilots/discovery_watchlist_sync.py,
 *  docs/RUNBOOK.md §3.36). `watchlist_env_set` means the WATCHLIST env var is
 *  set: Watch answers 409 (it still claims the name) while the auto-watch keeps
 *  managing the file. */
export interface DiscoveryAutoWatch {
  enabled: boolean;
  watchlist_env_set: boolean;
  max_active: number;
  sell_days: number;
}

/** GET /agentic/discovery — the Discovery section's data. Empty `candidates`
 *  + an honest `reason` when no scan has run yet (CONSTRAINT #4). `writable`
 *  tracks AGENTIC_DISCOVERY_ENABLED -- false means PUT /agentic/scan-config
 *  is disabled (mirrors StrategyMatrix's `writable`). */
export interface AgenticDiscovery {
  generated_at: string | null;
  candidates: DiscoveryCandidate[];
  scan_configs: ScanConfig[];
  reason: string | null;
  writable: boolean;
  note: string;
  /** Absent on a backend that predates the auto-watch: its state is unknown. */
  auto_watch?: DiscoveryAutoWatch | null;
}

/** Body for PUT /agentic/scan-config. Create/replace ONE named scan config. */
export interface ScanConfigRequest {
  name: string;
  filters: Record<string, unknown>;
  enabled: boolean;
}

/** PUT /agentic/scan-config response. `scan_config` echoes the store's
 *  returned row (with resolved timestamps), not the raw request body. */
export interface ScanConfigResult {
  scan_config: ScanConfig;
  applies: "next_discovery_run";
  note: string;
}

/** POST /agentic/watch response. Echoes the writer's own result — `added` vs
 *  `already_present` (never a fabricated success). `applies` is
 *  "next_pipeline_run": the symbol enters the universe on the next run, and
 *  NO order is placed. A 422 (`invalid_symbol`) surfaces as an `ApiError`
 *  with the stable tag in its message, per the endpoint's honest-failure
 *  contract. (The old 409 `watchlist_env_precedence` is no longer sent: the
 *  universe builder unions WATCHLIST with watchlist.txt, sw206 2026-11.) */
export interface WatchResult {
  symbol: string;
  added: string[];
  already_present: string[];
  watchlist_file: string;
  applies: "next_pipeline_run";
  note: string;
}

// ---------------------------------------------------------------------------
// RLHF Calibration Review Queue — nests INSIDE the Agentic Trading screen
// (RlhfReviewQueue.tsx), NOT a standalone route and NOT the unrelated
// `/calibration` statistical-reliability screen. An AI trading agent
// proposes a hypothetical paper trade via an MCP tool + the API; a human
// operator reviews it here and submits a 1-5 star rating plus an optional
// corrective comment, feeding an eventual SFT (supervised fine-tuning)
// export. There is deliberately no webapp-side "create proposal" form.
// ---------------------------------------------------------------------------

/**
 * One AI-proposed hypothetical paper trade awaiting (or having received) a
 * human rating. Every field the backend can legitimately omit is `| null`
 * (CONSTRAINT #4 — never a fabricated default): `price`/`quantity` when the
 * agent couldn't resolve a live quote, `rsi`/`sentiment_score` when that
 * technical/sentiment input wasn't available, `extra_context` when the agent
 * attached no additional structured context. `auto_approved` proposals are
 * already `status: "reviewed"` with `human_rating: null` — they never appear
 * in a pending queue and were never rated by a human.
 */
export interface RlhfProposal {
  id: number;
  created_at: string; // ISO timestamp
  symbol: string;
  action: "BUY" | "SELL" | "HOLD";
  quantity: number | null;
  price: number | null;
  rationale: string;
  confidence: number; // [0,1] fraction, NOT a percent
  rsi: number | null;
  sentiment_score: number | null;
  extra_context: Record<string, unknown> | null;
  status: "pending" | "reviewed";
  human_rating: 1 | 2 | 3 | 4 | 5 | null;
  human_correction: string | null;
  reviewed_at: string | null;
  auto_approved: boolean;
  sft_exported: boolean;
}

/**
 * GET /rlhf/summary -> kpis. `average_human_rating` is `null` (never a
 * fabricated 0) until at least one proposal has actually been rated by a
 * human. `rating_distribution` is keyed "1".."5".
 */
export interface RlhfKpis {
  pending_count: number;
  reviewed_count: number;
  average_human_rating: number | null;
  rating_distribution: Record<string, number>;
  auto_approved_count: number;
  sft_exported_count: number;
}

/**
 * GET /rlhf/summary?limit=50 — the RLHF Review Queue's composite. `proposals`
 * is the PENDING queue only (already-reviewed proposals still count toward
 * `kpis`, just not this list). `writable` tracks
 * `settings.RLHF_CALIBRATION_ENABLED` server-side (mirrors AgenticDiscovery's
 * `writable`); `reason` is set when `proposals` is empty and there's a reason
 * worth surfacing (e.g. "no proposals yet").
 */
export interface RlhfSummary {
  proposals: RlhfProposal[];
  kpis: RlhfKpis;
  writable: boolean;
  reason: string | null;
}

/** Body for POST /rlhf/proposals/{id}/review. */
export interface RlhfReviewSubmitRequest {
  human_rating: 1 | 2 | 3 | 4 | 5;
  human_correction?: string;
}

/**
 * POST /rlhf/proposals/{id}/review response — the updated proposal plus
 * whether it triggered an SFT export as a side effect (`sft_exported` is
 * already one of RlhfProposal's own fields; it's called out again here since
 * that's the specific thing this response is confirming). A 404
 * (`not_found`) or 409 (`already_reviewed`) surfaces as an `ApiError` with
 * the stable tag in its message, per this endpoint's documented failure
 * contract (a 422 `invalid_rating` is prevented client-side by the star
 * control never submitting anything outside 1-5).
 */
export type RlhfReviewSubmitResult = RlhfProposal & { sft_exported: boolean };

/** POST /rlhf/export-sft response. No request body. */
export interface RlhfSftExportResult {
  exported_count: number;
  file: string;
  proposal_ids: number[];
}

// ---------------------------------------------------------------------------
// GET /data/ai/disagreements — G15: durable per-symbol Claude-vs-Gemini
// verdict comparison. The legacy Streamlit AI Insights tab's "Aggregate
// Claude vs Gemini disagreement" table is built from TWO st.session_state
// mirrors that only exist within one browser session -- there is no durable
// backend source for THAT exact table. This endpoint answers the same
// question from a genuinely durable source instead: the on-disk LLM
// commentary cache (llm/cache.py's output/llm_commentary_cache.json) both
// the Claude-analyst-note and Gemini-chart-pattern buttons already write
// through. See pilots-parity plan G15 / api/data_api.py::get_ai_disagreements
// for the full honesty note. Distinct from StrategyHealth's existing
// GravityAiAuditStatus.ai_audit (a durably-computed AGGREGATE disagreement
// COUNT from the structural Gravity audit) -- this is a PER-SYMBOL table
// from real analyst/chart calls, a different thing entirely.
// ---------------------------------------------------------------------------

/** One symbol's Claude-vs-Gemini comparison. `claude_verdict`/`gemini_verdict`
 * are `null` -- never fabricated -- whenever that side was never generated
 * for the symbol (or its cache entry has since been cleared). `disagreement`
 * is `true` only when BOTH sides are present and differ. */
export interface AiDisagreementRow {
  symbol: string;
  advisory_action: string;
  claude_verdict: string | null;
  gemini_verdict: string | null;
  disagreement: boolean;
}

export interface AiDisagreementSummary {
  total_symbols: number;
  both_present: number;
  agreements: number;
  disagreements: number;
}

export interface AiDisagreementsResponse {
  rows: AiDisagreementRow[];
  summary: AiDisagreementSummary;
  reason: string | null; // present when rows is empty
}

// ---------------------------------------------------------------------------
// Prompt Registry (webapp parity gap G4) — GET /prompts, GET /prompts/{id},
// PUT /prompts/pin (api/pilots_api.py, backed by pilots/prompt_registry.py).
// ---------------------------------------------------------------------------

/**
 * One row of `GET /prompts` — a registered Prompt Registry entry's resolved
 * version/source/pin/cache state (`pilots/prompt_registry.py::list_prompts`).
 * `resolved_version`/`source` are `null` only when NOTHING resolves for this
 * id anywhere (no pin, no remote manifest, no disk cache, no committed
 * baseline) — in practice every committed baseline id always resolves, so
 * this is a genuinely rare state, not the common case (CONSTRAINT #4: never
 * fabricate a version when nothing actually resolved).
 */
export interface PromptEntry {
  id: string;
  resolved_version: string | null;
  source: "pin" | "remote" | "cache" | "baseline" | null;
  pinned_version: string | null;
  cached_version_count: number;
}

/** `GET /prompts` response. `reason` is non-null only when the registry
 *  itself could not be constructed, or no prompt IDs are known at all (e.g.
 *  an empty/corrupt committed baseline directory) — never on the common
 *  path. `enabled` mirrors `settings.PROMPT_REGISTRY_ENABLED`; a disabled
 *  registry still lists every baseline id (all resolve `source: "baseline"`),
 *  it just never attempted a remote fetch. `writable` tracks
 *  `PROMPT_REGISTRY_WRITES_ENABLED` (mirrors `StrategyMatrix.writable`) — the
 *  pin/clear-pin UI should disable itself rather than let the operator hit a
 *  surprise 403. */
export interface PromptListResponse {
  enabled: boolean;
  prompts: PromptEntry[];
  reason: string | null;
  writable: boolean;
  note: string;
}

/**
 * `GET /prompts/{id}?version=...` response — the resolved body for one
 * prompt ID, either via the full resolution chain (no `version` requested)
 * or one specific version (a cached version string, or the literal
 * `"baseline"`). `found: false` is an honest, structurally-expected outcome
 * (unknown id or version) — the endpoint never 404s for this (CONSTRAINT #4).
 * `source` is populated only for a full-resolution-chain lookup; a
 * specific-version lookup does not re-derive provenance (always `null`).
 * `cached_versions` (newest first) and `has_baseline` are populated on EVERY
 * call regardless of `found`/`version` — a diff-version picker needs the
 * full set of resolvable versions for this id up front, not just whichever
 * single version this particular call resolved.
 */
export interface PromptBody {
  id: string;
  version: string | null;
  found: boolean;
  body: string | null;
  source: "pin" | "remote" | "cache" | "baseline" | null;
  reason: string | null;
  cached_versions: string[];
  has_baseline: boolean;
}

/** Body for `PUT /prompts/pin`. `version: null` CLEARS any existing pin for
 *  `prompt_id` (resolves to remote latest / disk cache / baseline again on
 *  the next daemon restart) rather than pinning it. */
export interface PromptPinRequest {
  prompt_id: string;
  version: string | null;
}

/** `PUT /prompts/pin` response. `pins` echoes the FULL new
 *  `PROMPT_REGISTRY_PINS` map (the request's pin value merged onto the live
 *  `settings.PROMPT_REGISTRY_PINS` snapshot) — NEVER a stale post-write
 *  re-read of `settings` (which would return the OLD values and read as a
 *  failed write). `applies` is always `"next_daemon_restart"` — there is no
 *  live setter for `.env`-sourced config in this codebase. */
export interface PromptPinResult {
  prompt_id: string;
  version: string | null;
  pins: Record<string, string>;
  applies: "next_daemon_restart";
  note: string;
}

// ---------------------------------------------------------------------------
// Live Inventory sync write (webapp parity gap G8) + Market Data provider
// status (webapp parity gap G9) — api/data_api.py.
// ---------------------------------------------------------------------------

/**
 * `POST /data/sync` response — the HTTP port of the Streamlit Live Inventory
 * tab's "Sync Now" button. `default_tickers` is the full discovered universe
 * SUBMITTED for persistence to `DEFAULT_TICKERS` (a best-effort `.env` write
 * — the endpoint cannot confirm it actually landed, see its own docstring).
 * `report` is the SAME shape `GET /data/sync-report` returns, computed fresh
 * by this same call (never a stale re-read).
 */
export interface DataSyncResult {
  report: SyncReportResponse;
  default_tickers: string[];
  applies: "next_daemon_restart";
  note: string;
}

/**
 * `GET /data/provider-status` response — the active market-data provider,
 * delivery mode, and quote TTL (the HTTP port of the Streamlit Market Data
 * tab's provider/mode/TTL tiles). Connection-health sliding-window tracking
 * is DELIBERATELY NOT part of this response — it stays entirely client-side
 * (`components/MarketDataHealth.tsx`'s own session-local tracker); see that
 * endpoint's docstring for why a server-side tracker would be a confusing
 * second signal rather than a duplicate of the same one.
 */
export interface ProviderStatus {
  provider: string;
  is_realtime: boolean;
  mode: "real_time" | "delayed";
  quote_ttl_seconds: number;
  fundamentals_source: string;
}

/** Envelope used to distinguish "not run yet" (honest 404) from a hard error. */
export class ApiError extends Error {
  status: number;
  /**
   * Populated by client.ts's `http()` when a GET fails because the network is
   * unreachable (status 0) AND a previously cached response exists for that
   * path (see api/offlineCache.ts). `undefined` for every other error —
   * a reachable server's own 4xx/5xx is never masked by stale cache data.
   */
  cachedData?: unknown;
  cachedAt?: string;
  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/**
 * Thrown by client.ts's `runForecastBackfill` (and mock.ts's equivalent)
 * when `POST /pilots/forecast_backfill/run` 409s because a run is already
 * in progress (`ml/forecast_backfill_job.py`'s single-flight guard,
 * surfaced by `api/pilots_api.py`'s `run_forecast_backfill_endpoint` as a
 * structured body: `{"detail": {"detail": "...", "job_id": "<id>"}}`).
 * Carries the EXISTING job's id so `useBackfillJob`'s `start()` can seed
 * `activeJobId` from it and poll that job's real progress instead of
 * surfacing a dead-end error — the backend endpoint's own stated reason for
 * including the id in the 409 body at all. A distinct subclass (rather than
 * a generic `ApiError`) so callers can `instanceof`-branch on it exactly
 * like `TriggerRunResult`'s `already_running` tag lets `RunNowButton`
 * branch on `POST /automation/run`'s 409, without needing a second return
 * shape for this endpoint's otherwise-`ForecastBackfillJob`-returning
 * success path.
 */
export class ForecastBackfillConflictError extends ApiError {
  existingJobId: string | null;
  constructor(message: string, existingJobId: string | null) {
    super(message, 409);
    this.name = "ForecastBackfillConflictError";
    this.existingJobId = existingJobId;
  }
}

// ---------------------------------------------------------------------------
// Report Library (GET /reports, GET /reports/{name}) + Dead-Letter Queue
// (GET /dead-letter, POST /dead-letter/retry) — parity gaps G5/G6.
// ---------------------------------------------------------------------------

/**
 * A report file's category — mirrors `gui/panels/reports_library.py`'s four
 * sections, plus `notebooklm_export` (webapp-only; the Streamlit GUI is
 * decommissioned and does not gain new capability — see
 * `scripts/export_notebooklm.py`). `validation_summary` (parsed JSON) is
 * rendered distinctly from `validation_html` (a full harness HTML report)
 * even though both live in the same `reports/` directory.
 */
export type ReportKind =
  | "daily_report"
  | "dashboard"
  | "briefing"
  | "notebooklm_export"
  | "validation_summary"
  | "validation_html";

/** One row of `GET /reports`' manifest. `size`/`mtime` are `null` only on a
 * stat race (the file existed when globbed, vanished by the time it was
 * stat'd) — CONSTRAINT #4, never a fabricated 0/timestamp. */
export interface ReportFile {
  name: string;
  kind: ReportKind;
  size: number | null;
  mtime: string | null;
}

/**
 * `GET /reports` — every generated report file `pilots/reports.py` catalogs:
 * the daily report, the two orchestrator dashboards, daily briefings, the
 * NotebookLM export, and validation reports (the Streamlit Report Library
 * tab enumerates the same set minus the NotebookLM export, which is
 * webapp-only). `reason` is set only when `reports` is empty (CONSTRAINT #4
 * — never a fabricated list). `GET /reports/{name}` resolves `name` back to
 * one of these rows ONLY — the server never joins a client-supplied string
 * onto a filesystem path (see that endpoint's own doc comment on
 * `client.ts`).
 */
export interface ReportManifest {
  generated_at: string | null;
  reports: ReportFile[];
  reason: string | null;
}

/**
 * `GET /reports/{name}` — content for one report. Exactly one of
 * `text`/`json` is populated per `content_type`: `"html"`/`"markdown"`
 * kinds carry `text`; a validation summary carries a parsed `json` object.
 * `reason` is set (with both `text` and `json` left `null`) when the name
 * matched the manifest but the file failed to read/parse at content time (a
 * race, corrupt JSON) — CONSTRAINT #6, the server degrades honestly rather
 * than 500ing. A `name` absent from the manifest entirely surfaces as a 404
 * `ApiError`, not this shape — SECURITY: the server resolves `name` only by
 * exact match against its own server-built manifest, never by joining the
 * raw client string onto a path (mirrors `pilots.commands.resolve_command`'s
 * identical discipline for `POST /jobs`).
 */
export interface ReportContent {
  name: string;
  kind: ReportKind;
  content_type: "html" | "markdown" | "json";
  text: string | null;
  json: unknown | null;
  size: number | null;
  mtime: string | null;
  reason: string | null;
}

/**
 * One failed-symbol record from the last pipeline run's dead-letter queue
 * (`output/dead_letter.json`, written by `main_orchestrator.run_pipeline`).
 * NOTE: distinct from (and richer/typed vs.) the generic
 * `Record<string, unknown>[]` entries `AutomationStatus.errors` (its own
 * `DeadLetterReport` type, above) carries — that field is a capped,
 * generic-shaped error tail for the Data & Automation status view;
 * `GET /dead-letter` below is the Launcher tab's dead-letter QUEUE, scoped
 * to symbol/stage/error/timestamp specifically for the per-symbol Retry
 * control, so it gets its own, differently-named type here rather than
 * widening that one.
 */
export interface DeadLetterQueueEntry {
  symbol: string;
  stage: string;
  error: string;
  timestamp: string;
}

/**
 * `GET /dead-letter`. `is_clean` is `null` (NOT `true`) when no run has
 * completed yet — "no run yet" is not the same claim as "the last run was
 * clean" (CONSTRAINT #4). `retry_enabled` tracks
 * `settings.DEAD_LETTER_RETRY_ENABLED` so the PWA can hide/disable the Retry
 * control before the operator hits a 403 on `POST /dead-letter/retry`
 * (mirrors `StrategyMatrix`'s `writable` convention).
 */
export interface DeadLetterQueue {
  run_id: string | null;
  generated_at: string | null;
  entries: DeadLetterQueueEntry[];
  is_clean: boolean | null;
  reason: string | null;
  retry_enabled: boolean;
}

/**
 * `POST /dead-letter/retry` response. Triggers a FULL orchestrator-daemon
 * pipeline cycle (the same one `POST /automation/run` starts) — NOT a
 * per-symbol re-run: the whole tracked universe is re-evaluated, and that
 * cycle is what rewrites `dead_letter.json`. `symbol` echoes the row the
 * operator clicked; it does not scope the run. Like any daemon cycle it can
 * place paper orders / write the execution queue per the daemon's own
 * settings, so it is no longer "advisory-only". Does not wait for the run to
 * finish — `run_id` is the daemon run to watch (`null` when the daemon
 * accepted the trigger without returning an id; never a fabricated one).
 * `applies: "immediately"` describes the trigger being accepted, not the
 * cycle having finished. Errors mirror `POST /automation/run`: 409
 * already-running (the in-flight run id is in the detail), 423 kill switch
 * active, 503 daemon unavailable, 401/403 auth or `DEAD_LETTER_RETRY_ENABLED`
 * off. (The pre-5.4 `pid` / `log_path` fields are gone — no subprocess is
 * spawned any more.)
 */
export interface DeadLetterRetryResult {
  symbol: string;
  run_id: string | null;
  applies: "immediately";
  note: string;
}

export interface MacroIndicatorItem {
  subject: string;
  // 0-100 health score. The live endpoint OMITS an indicator whose snapshot
  // value is missing, fabricated or a fallback (never scores it as 0 =
  // maximum calm); null is tolerated defensively and renders "—".
  value: number | null;
  // "flat" whenever the previous value is unavailable.
  trend: "up" | "down" | "flat";
  // Optional per-row note; the live endpoint does not send it today.
  reason?: string | null;
}

export interface MacroSentimentResponse {
  // Real telemetry (VIX, Sahm Rule, High-Yield OAS, yield curve, market
  // regime) from output/state_snapshot.json, normalized against this
  // codebase's own kill-switch/regime thresholds — see
  // api/data_api.py::get_macro_sentiment. Empty when no snapshot exists yet
  // (see `reason`), not fabricated. Market Regime is present only when the
  // snapshot's regime string is a recognized value; each numeric indicator is
  // present only when the snapshot holds a real value for it (a FRED outage
  // omits it rather than scoring it as 0.0).
  macro_data: MacroIndicatorItem[];
  // False now that this reads real macro telemetry; kept (rather than
  // removed) for symmetry with the other synthetic-data endpoints and so a
  // future genuinely-fabricated variant would still have a place to signal it.
  is_synthetic: boolean;
  // Non-null (e.g. "No state snapshot yet — run the pipeline first.") when
  // macro_data is empty because there's nothing to read yet.
  reason: string | null;
}

export interface OrderBookLevel {
  price: number;
  size: number;
  type: "bid" | "ask";
}

export interface OrderBookLadderResponse {
  symbol: string;
  // Real quote when available (CompositeProvider); null when no quote could
  // be fetched -- never a fixed placeholder price (CONSTRAINT #4). With a
  // null price, bids/asks are empty and `reason` says why.
  current_price: number | null;
  // Depth (bid/ask SIZES) is always synthetic -- no L2/consolidated order
  // book feed is wired in this codebase. is_synthetic covers the ladder as
  // a whole, not just current_price.
  bids: OrderBookLevel[];
  asks: OrderBookLevel[];
  is_synthetic: boolean;
  // Non-null when the levels are empty because there was no quote.
  reason: string | null;
}

export interface ForecastBackfillModelMetrics {
  // null when no CPCV fold could measure it (e.g. a single-class test fold
  // has no AUC) -- never a 0.5 / 0.0 stand-in. The screen shows "—".
  accuracy: number | null;
  auc: number | null;
  n_train: number;
  n_test: number;
  split_date: string;
  is_active?: boolean;
  /** Present only for a signal/horizon the live meta-labeler bridge
   *  (ml/forecast_backfill_registry_bridge.py) attempted this run --
   *  requires settings.META_LABELING_BACKFILL_BRIDGE_ENABLED plus an
   *  explicit per-signal opt-in, so `undefined` is the default/common case.
   *  Once attempted, `cpcv_dsr`/`pbo`/`mean_oos_sharpe` are `null` (not
   *  `undefined`) whenever the backend genuinely could not compute them
   *  (below the minimum event count, or CPCV produced no paths) --
   *  CONSTRAINT #4: never a fabricated number in place of "unmeasured". */
  cpcv_dsr?: number | null;
  pbo?: number | null;
  mean_oos_sharpe?: number | null;
  registry_key?: string;
  registered?: boolean;
  /** Non-null only when `registered` is false -- e.g.
   *  "incompatible_features_missing_RSI_14,Vol_20" from the
   *  feature-compatibility gate, or a registry/CPCV failure reason. */
  skip_reason?: string | null;
}

/** One eligible signal's (a signal declaring non-empty
 *  meta_label_features) real, measured training outcome for the last run --
 *  see ml/forecast_backfill.py::_mark_eligibility(). Distinct from
 *  ForecastBackfillModelMetrics: a signal that never trained never gets a
 *  fabricated metrics row (CONSTRAINT #4); its real reason lives here. */
export interface ForecastBackfillEligibility {
  declares_meta_label_features: boolean;
  /** True the moment ANY horizon for this signal produced a trained model --
   *  a signal that trains at one horizon but hits e.g. "insufficient
   *  samples" at another still reports trained: true, reason: null. */
  trained: boolean;
  /** Machine-readable reason this signal has not (yet) trained any horizon,
   *  e.g. "insufficient_samples:0_for_90d", "missing_required_features:[...]",
   *  "unresolvable_features", "compute_error:...". `null` only when
   *  `trained` is true. */
  reason: string | null;
}

export interface ForecastBackfillSummary {
  status?: string;
  timestamp?: string | null;
  horizons: number[];
  metrics: Record<string, ForecastBackfillModelMetrics>;
  /** Per-signal (not per model_key) real eligibility outcome for every
   *  signal that declares meta_label_features and was attempted this run.
   *  Optional/possibly-absent on an older cached summary file written
   *  before this field existed -- treat `undefined` the same as `{}`. */
  eligibility?: Record<string, ForecastBackfillEligibility>;
  tickers: string[];
  total_rows?: number;
  csv_path?: string;
  message?: string;
  /** Non-empty iff one or more tickers had no real FMP/provider data and were
   * dropped from the run. They are permanently removed from the watchlist after
   * 3 consecutive failures. */
  dropped_tickers?: string[];
}

export type ForecastBackfillJobState = "running" | "succeeded" | "failed" | "timeout" | "cancelled";

export type ForecastBackfillPhase =
  | "fetching_data"
  | "technical_features"
  | "primary_signals"
  | "meta_targets"
  | "backtraining"
  | "backfilling"
  | "registry_bridge"
  | "exporting";

/** Only meaningful once `state` is a terminal failure state -- mirrors
 *  `ml/forecast_backfill_job.py`'s `BackfillErrorType` exactly. `"timeout"`/
 *  `"cancelled"` only ever accompany their same-named `state`; a `state:
 *  "failed"` job's `error_type` is always `"value_error"` (bad request
 *  parameters) or `"unexpected"` (a genuine training-time exception). */
export type ForecastBackfillErrorType = "value_error" | "unexpected" | "timeout" | "cancelled" | null;

/** Checkpoint snapshot from the last `{"event": "progress", ...}` NDJSON
 *  event the backend drained off the worker's events pipe before the job
 *  reached a terminal state -- mirrors `ml/forecast_backfill_job.py`'s
 *  `BackfillJobState.partial_summary` exactly (emitted after each step-5
 *  "backtraining" combo finishes training and its model is saved).
 *  `trained` and the keys of `metrics_so_far` are always the same set --
 *  `trained` is `sorted(metrics_so_far.keys())` on the backend. Always the
 *  LAST progress event received, never accumulated across events (the
 *  worker's own `metrics_so_far` is already the full cumulative snapshot at
 *  emit time). A deadline SIGKILL (`_enforce_deadline`) never touches this
 *  field, so whatever it last held survives the kill unchanged -- the whole
 *  point of the checkpoint. */
export interface ForecastBackfillPartialSummary {
  trained: string[];
  metrics_so_far: Record<string, ForecastBackfillModelMetrics>;
}

export interface ForecastBackfillJob {
  job_id: string;
  state: ForecastBackfillJobState;
  phase: ForecastBackfillPhase | null;
  step: number;
  total_steps: number;
  error: string | null;
  error_type: ForecastBackfillErrorType;
  summary: ForecastBackfillSummary | null;
  sample_rows: number | null;
  /** `null` when no `progress` event has ever been observed (e.g. the job
   *  was killed during steps 1-4, before any step-5 combo finished) --
   *  never fabricated. See `ForecastBackfillPartialSummary`. */
  partial_summary: ForecastBackfillPartialSummary | null;
  seconds_remaining: number;
}

// ---------------------------------------------------------------------------
// Extended-hours paper sessions (pilots/paper_sessions.py). A session is
// "regular" | "pre" | "post"; null = unknown (render "unknown", never
// "Regular"). Quote fields are null when not recorded or non-finite (render "—").
// ---------------------------------------------------------------------------
export type PaperSession = "regular" | "pre" | "post";
/** Where a session reading came from: the order's order_kind (ext_pre/ext_post),
 *  the order's timestamp inside the regular session by the offline NYSE clock
 *  (order_time: a NULL order_kind is "regular" only then), the entry snapshot's
 *  key_indicators_json["session"], the entry order found via the snapshot's
 *  client_order_id, or the closed trade's exit_context_json["exit_session"]. */
export type PaperSessionSource = "order_kind" | "order_time" | "entry_snapshot" | "entry_order" | "exit_context";

/** The bid/ask an extended-hours paper fill used (OrderResult.quote_context minus session). */
export interface PaperExtQuote {
  bid: number | null;
  ask: number | null;
  bid_size: number | null;
  ask_size: number | null;
  quote_ts: string | null;
  quote_age_s: number | null;
  spread_bps: number | null;
  limit_price: number | null;
  fill_side: "ask" | "bid" | null;
  qty_over_touch_size: number | null;
}

/** GET /pilots/paper-broker/session — the paper session clock right now. */
export interface PaperSessionStatus {
  generated_at: string;
  /** "closed" = clock known and no paper session now; "unknown" = the clock/calendar could not be read. */
  state: "pre" | "regular" | "post" | "closed" | "unknown";
  session: PaperSession | null;
  /** The clock is the offline NYSE calendar (no FMP market-open call). */
  clock_source: "offline_calendar";
  /** UTC ISO bounds of the current pre/post window (null in regular/closed/unknown). */
  window_start: string | null;
  window_end: string | null;
  reason: string | null;
  settings: {
    max_spread_bps: number | null;
    limit_buffer_bps: number | null;
    max_quote_age_seconds: number | null;
    /** Buffer applied to extended-hours exit limits; null when the setting does not exist yet. */
    exit_limit_buffer_bps: number | null;
  };
  /** Today's (ET) entry-decision skips with an ext_* reason; null + ext_skips_error when unreadable. */
  /** count = decision rows (one per cycle and symbol); symbols = distinct names. */
  ext_skips_today: { reason: string; count: number; symbols: number }[] | null;
  ext_skips_error: string | null;
  /** What ext_skips_today covers (main_pipeline entry decisions only). */
  ext_skips_scope: string;
}

/**
 * GET /pilots/paper-broker/account (pilots/paper_broker.py::get_account).
 * When the account table or its row is missing, or any read fails, the three
 * numbers are null and `error` says why (never a fabricated 0). Otherwise
 * `unpriced_symbols` lists positions with no live mark; while it is non-empty,
 * `equity` values those positions at cost basis.
 */
/** Which paper ledger a Paper Broker read is for (`?ledger=`): the main FMP paper account
 *  (default), the separate paper-lab ledger (execution/paper_lab_ledger.py) or the separate
 *  paper-sleeves ledger (execution/paper_sleeves_ledger.py), where the forward-test, module and
 *  rule-arm sleeves open new positions from PAPER_SLEEVES_LEDGER_SWITCH_DATE. */
export type PaperLedger = "main" | "lab" | "sleeves";

export interface PaperBrokerAccount {
  equity: number | null;
  cash: number | null;
  buying_power: number | null;
  unpriced_symbols?: string[] | null;
  error?: string | null;
  // ---- Lab ledger only (`?ledger=lab`); absent on the main account. ----
  ledger?: PaperLedger;
  /** PAPER_LAB_START_DATE (YYYY-MM-DD): first session the lab sleeves may trade. */
  start_date?: string | null;
  /** Whether today is on or after start_date; null when the date is unreadable. */
  started?: boolean | null;
  /** PAPER_LAB_STARTING_CASH: configuration, never shown as equity. */
  configured_starting_cash?: number | null;
  /** PAPER_LAB_ARM_CASH: notional each lab arm starts with. */
  arm_cash?: number | null;
  // ---- Sleeves ledger only (`?ledger=sleeves`); configured_starting_cash above is shared. ----
  /** PAPER_SLEEVES_LEDGER_SWITCH_DATE (YYYY-MM-DD); null when unset (the switch is dormant). */
  switch_date?: string | null;
  /** Whether sleeve entries now go to this ledger (date reached or marker recorded); null = unknown
   *  (the switch marker could not be read). */
  entries_moved?: boolean | null;
  /** The recorded switch instant (UTC ISO) — the honest switch time; null before it. */
  switched_at_utc?: string | null;
}

export interface PaperBrokerPosition {
  symbol: string;
  qty: number;
  avg_cost: number;
  current_price: number | null;
  market_value: number | null;
  unrealized_pl: number | null;
  unrealized_pl_pct: number | null;
  /** True when the store had no live mark for this position (it fell back to
   *  cost basis): current_price, market_value and unrealized P&L are then null,
   *  never the cost basis shown as a market price. */
  unpriced: boolean;
  strategy_id: string | null;
  pilot_id: string | null;
  experiment_arm: string | null;
  entry_session: PaperSession | null;
  entry_session_source: PaperSessionSource | null;
  entry_ext_quote: PaperExtQuote | null;
  /** Set when the session lookup itself failed (null fields then mean "unreadable", not "not recorded"). */
  session_error?: string | null;
}

export interface PaperBrokerOrder {
  order_id: string;
  symbol: string;
  side: "BUY" | "SELL";
  qty: number;
  // The fill price; null for an unfilled/rejected order (never 0.0).
  price: number | null;
  /** "partially_filled": the paper participation cap filled only filled_qty of qty (the
   *  ordered size); the remainder was cancelled. Terminal, like "filled". */
  status: "filled" | "partially_filled" | "pending" | "cancelled" | "rejected";
  filled_qty: number;
  filled_avg_price: number | null;
  created_at: string;
  strategy_id: string | null;
  pilot_id: string | null;
  experiment_arm: string | null;
  /** Raw paper_orders.order_kind ("ext_pre" / "ext_post"; null = regular). */
  order_kind?: string | null;
  /** ext_pre -> pre, ext_post -> post (order_kind); a NULL order_kind -> regular only when the
   *  order time is inside the regular session by the offline clock (order_time); else null. */
  session: PaperSession | null;
  session_source: PaperSessionSource | null;
  /** The fill quote from the entry snapshot with this client_order_id (extended fills only). */
  ext_quote: PaperExtQuote | null;
  /** Set when the fill-quote lookup failed. */
  session_error?: string | null;
  /** The broker's stored fill context, summarized; null when none was recorded (an order filled
   *  before contexts were stored, or a reject). Absent from older backends. */
  fill?: PaperOrderFill | null;
}

/** `pilots/fill_impact.py::order_fill_summary` -- one paper order's fill context. */
export interface PaperOrderFill {
  /** Square-root market impact charged, bps; null when not measured (see impact_reason). */
  impact_bps: number | null;
  /** Why there is no impact number (fill at the touch, ADV unknown, impact not modelled). */
  impact_reason: string | null;
  /** filled qty / average daily volume (a fraction); null when ADV is unknown. */
  adv_participation: number | null;
  adv_shares: number | null;
  cap_qty: number | null;
  cap_basis: string | null;
  /** "entry" / "exit": which per-window budget the participation cap used. */
  cap_budget: string | null;
  /** True when the cap filled less than was ordered; null when unknown. */
  capped: boolean | null;
  liquidity_tier: string | null;
  notes: string[];
}

// Realized-PnL history for a flattened/expired/rolled paper position --
// read path for paper_closed_trades (see data/paper_account_store.py's
// PaperClosedTrade / get_full_closed_trades). realized_pnl_pct and
// holding_period_days are genuinely nullable (CONSTRAINT #4 -- never
// fabricated to 0/0.0 on a degenerate avg_entry_price).
// ---------------------------------------------------------------------------
// Paper portfolio workbench (GET /pilots/paper-broker/portfolio and
// GET /pilots/paper-broker/positions/{symbol}/detail, pilots/paper_portfolio.py).
// Money is in dollars, *_pct and *_pct_of_equity are FRACTIONS (0.035 = 3.5%).
// Every number can be null when it cannot be measured: render "unavailable"
// (with the reason when one is given), never 0 (CONSTRAINT #4).
// ---------------------------------------------------------------------------

/** Who owns a position in the shared paper account, from its `strategy_id`:
 *  `main_pipeline` exactly; `module/...`; `rulearm/...`; `Manual Trade`/`manual...`;
 *  any other id with a "/" is a Pilot forward-test sleeve (`<pilot>/<variant>`);
 *  everything else (null, "untagged", "hedge") is `other`. Only main_pipeline counts
 *  toward the paper track record and Kelly. */
export type PaperOwnerKind = "main_pipeline" | "pilot" | "module" | "rulearm" | "manual" | "other";

export interface PaperPortfolioPosition {
  symbol: string;
  strategy_id: string | null;
  owner_kind: PaperOwnerKind;
  /** Short display label of the owner, e.g. "module/momentum" -> "momentum". */
  owner_label: string;
  counts_toward_track_record: boolean;
  /** From the sign of qty; a short has a negative market_value. */
  side: "long" | "short";
  qty: number;
  avg_cost: number | null;
  current_price: number | null;
  market_value: number | null;
  unrealized_pl: number | null;
  unrealized_pl_pct: number | null;
  /** |market_value| / equity. */
  pct_of_equity: number | null;
  entry_ts: string | null;
  holding_days: number | null;
  entry_session: PaperSession | null;
  entry_session_source: PaperSessionSource | null;
  entry_ext_quote: PaperExtQuote | null;
  /** Set when the session lookup failed. */
  session_error?: string | null;
  /** Which paper ledger holds this leg. "sleeves" legs sit on the separate paper-sleeves ledger:
   *  their `pct_of_equity` is against THAT ledger's equity, they are not in `account`/`owners`/
   *  `concentration`, and the main Buy/Sell ticket never acts on them. Absent on backends from
   *  before the sleeves ledger existed, when every leg was on main. */
  ledger?: PaperPortfolioLedger;
}

/** The ledgers the portfolio lists positions from (`pilots/paper_portfolio.py`). */
export type PaperPortfolioLedger = "main" | "sleeves";

/** One ledger's own totals (`pilots/paper_portfolio.py::_ledger_block`). `available: false` with a
 *  `reason` when it could not be read or does not exist yet: then the numbers are not a real zero. */
export interface PaperPortfolioLedgerBlock {
  available: boolean;
  reason: string | null;
  equity: number | null;
  cash: number | null;
  long_value: number;
  /** Negative for shorts. */
  short_value: number;
  gross_exposure: number;
  net_exposure: number;
  gross_pct: number | null;
  net_pct: number | null;
  positions: number;
  unpriced_positions: number;
}

export interface PaperPortfolioOwner {
  owner_kind: PaperOwnerKind;
  label: string;
  counts_toward_track_record: boolean;
  positions: number;
  /** Distinct strategy_ids in this group (e.g. 12 module sleeves). */
  strategies: number;
  long_value: number;
  short_value: number;
  /** long_value + short_value (short_value is negative). */
  net_value: number;
  pct_of_equity: number | null;
  unrealized_pl: number | null;
  unpriced_positions: number;
}

export interface PaperPortfolioMover {
  symbol: string;
  strategy_id: string | null;
  owner_kind: PaperOwnerKind;
  unrealized_pl: number;
  unrealized_pl_pct: number | null;
}

export interface PaperPortfolioResponse {
  generated_at: string;
  /** A top-level read failure; the rest is then empty/null. */
  error: string | null;
  account: {
    equity: number | null;
    cash: number | null;
    long_value: number;
    /** Negative for shorts. */
    short_value: number;
    gross_exposure: number;
    net_exposure: number;
    gross_pct: number | null;
    net_pct: number | null;
  } | null;
  /** Sum over priced positions; null when none is priced. */
  unrealized_pl: number | null;
  /** Positions with no current mark (excluded from P&L sums, counted here). */
  unpriced_positions: number;
  /** Every ledger's open legs, each tagged `ledger`. Everything ELSE in this response (account,
   *  unrealized_pl, owners, movers, concentration, realized) is the MAIN account only. */
  positions: PaperPortfolioPosition[];
  /** Each ledger's own totals; null on the fallback shape (and absent on older backends). */
  ledgers?: Record<PaperPortfolioLedger, PaperPortfolioLedgerBlock> | null;
  /** One row per owner kind present, main_pipeline first. */
  owners: PaperPortfolioOwner[];
  /** Top 5 by unrealized $ (positive only) / bottom 5 (negative only). */
  contributors: PaperPortfolioMover[];
  detractors: PaperPortfolioMover[];
  concentration: {
    largest: { symbol: string; strategy_id: string | null; market_value: number; pct_of_equity: number | null } | null;
    /** Share of equity in the 5 largest positions by |market_value|. */
    top5_pct: number | null;
    /** Symbols held by more than one owner, with their net value across owners. */
    multi_owner_symbols: { symbol: string; strategy_ids: string[]; net_value: number | null }[];
  };
  realized: {
    trades: number;
    realized_pnl: number | null;
    wins: number;
    losses: number;
    /** null when there are no closed trades. */
    win_rate: number | null;
    by_close_reason: { close_reason: string; trades: number; realized_pnl: number | null }[];
    /** Same numbers for main_pipeline only (what counts). */
    main_pipeline: { trades: number; realized_pnl: number | null; win_rate: number | null };
  };
  /** Closed main_pipeline paper trades that count toward the track record; null when unreadable. */
  track_record: { closed: number | null; target: number | null; reason: string | null };
}

/** GET /pilots/paper-broker/risk (`pilots/paper_book_risk.py`): what the main_pipeline paper book is
 *  betting on. Descriptive only. `share`, `pct_of_equity` and `covered_share` are fractions. */
export interface PaperBookRiskResponse {
  generated_at: string;
  error: string | null;
  positions: number;
  unpriced_positions: number;
  /** Sum of |market value| over priced positions; null when there is none. */
  gross_value: number | null;
  pct_of_equity: number | null;
  /** Largest first, "Unknown" last. */
  sectors: { sector: string; positions: number; net_value: number; share: number }[];
  /** One joint fit; empty when the book itself has too little price history (see `reason`). */
  sensitivities: {
    key: "stocks" | "rates" | "credit";
    label: string;
    beta: number | null;
    std_error: number | null;
    /** Dollars the book moves when this factor falls 1% and the others do not move. */
    usd_per_1pct_fall: number | null;
    /** At least two standard errors from zero. */
    clear: boolean | null;
    reason: string | null;
  }[];
  r_squared: number | null;
  sessions: number | null;
  window_sessions: number;
  covered_share: number | null;
  /** Squared diversification ratio: 1 = everything moves as one. */
  independent_bets: number | null;
  groups: { symbols: string[]; share: number | null; avg_correlation: number | null }[];
  reason: string | null;
  /** How many recent entries a working MAX_CORRELATION limit would have stopped. */
  correlation_limit: {
    limit: number;
    lookback_days: number;
    entries: number | null;
    checked: number | null;
    would_block: number | null;
    examples: { symbol: string; held: string; correlation: number; entry_ts: string | null }[];
    /** False: the paper pipeline gives the limit no return history, so it passes every order. */
    active: boolean;
    reason: string | null;
  } | null;
}

export interface PaperPositionLeg extends PaperPortfolioPosition {
  /** main_pipeline longs only: the ATR stop (entry ATR preferred). null + stop_reason otherwise. */
  stop: { level: number; distance_pct: number | null; multiple: number; atr: number; atr_source: string } | null;
  stop_reason: string | null;
}

export interface PaperPositionDetailResponse {
  generated_at: string;
  symbol: string;
  error: string | null;
  /** Every open leg of this symbol across owners (empty when it is not held now). */
  legs: PaperPositionLeg[];
  net_qty: number;
  net_value: number | null;
  sector: string | null;
  sector_reason: string | null;
  /** Stored daily closes (oldest first) from the earliest leg's entry, or the last 60 sessions. */
  price_history: { points: { date: string; close: number }[]; source: string } | null;
  price_history_reason: string | null;
  orders: PaperBrokerOrder[];
  closed_trades: PaperBrokerClosedTrade[];
}

export interface PaperBrokerClosedTrade {
  trade_id: number;
  strategy_id: string | null;
  pilot_id: string | null;
  experiment_arm: string | null;
  symbol: string;
  side: "BUY" | "SELL";
  qty: number;
  entry_ts: string | null;
  entry_price: number;
  exit_ts: string;
  /** null when M1 withholds this trip's outcome (`outcome_withheld`), never a fabricated 0. */
  exit_price: number | null;
  commission: number;
  /** null when M1 withholds this trip's outcome (`outcome_withheld`), never a fabricated 0. */
  realized_pnl: number | null;
  realized_pnl_pct: number | null;
  holding_period_days: number | null;
  // "flatten" (default/manual), "roll", "expiry_settlement", or for pipeline
  // exits the Action Signal that fired: "signal_sell" | "signal_trim" |
  // "signal_risk_reduce" | "signal_avoid".
  close_reason: string;
  // Pipeline exits only: JSON of the exit row context (execution/
  // trade_context.py). null when never captured -- not reconstructed.
  exit_context_json?: string | null;
  leg_group_id: string | null;
  entry_session: PaperSession | null;
  entry_session_source: PaperSessionSource | null;
  entry_ext_quote: PaperExtQuote | null;
  /** exit_context_json["exit_session"]; null = unknown (not recorded). */
  exit_session: PaperSession | null;
  exit_session_source: PaperSessionSource | null;
  exit_ext_quote: PaperExtQuote | null;
  /** Set when the entry-session lookup failed (the exit side is read from the row itself). */
  session_error?: string | null;
  /**
   * M1 blinding (execution/module_sleeve_study.py::redact_trade_rows): a module-sleeve
   * trip entered after M1's cutoff is listed with every outcome field
   * (TRADE_OUTCOME_KEYS: realized_pnl, realized_pnl_pct, exit_price, exit_ext_quote,
   * exit_context_json) null until M1's read is frozen; this says why. Absent otherwise.
   */
  outcome_withheld?: string | null;
}

export interface PaperBrokerResetResult {
  status: string;
  cash: number;
}




/**
 * A real live-trade order an MCP tool proposed for human approval. This
 * webapp screen (LiveTradeApprovals.tsx) IS the enforcement surface -- there
 * is no MCP-callable equivalent to approve/reject one.
 */
export interface LiveTradeProposal {
  token: string;
  symbol: string;
  side: string;
  qty: number;
  order_type: string;
  limit_price: number | null;
  strategy_id: string;
  proposed_at: string;
  expires_at: string;
  status: "pending_approval" | "approved" | "rejected" | "expired" | "executed" | "failed";
  approved_at: string | null;
  approved_by: string | null;
  broker_order_id: string | null;
  error_message: string | null;
}

// Equity-only Quick Trade ticket (POST /pilots/paper-broker/order). Equity
// paper trading has no dependency on the (archived) options desk -- see
// pilots/paper_equity_order.py's own module docstring.
export interface EquityOrderRequest {
  symbol: string;
  side?: 'buy' | 'sell';
  quantity?: number;
  dollar_amount?: number;
  order_type?: 'market' | 'limit';
  limit_price?: number;
  isLive?: boolean;
  /** Idempotency key: a repeat of an already-filled id fills once. */
  client_order_id?: string;
}

export interface EquityOrderResult {
  ok: boolean;
  order_id: string | null;
  message: string;
  /** Set on a fill that was not at a live price, e.g. "Filled at the last
   *  close, Dec 31, 2026." (market shut). Null or absent otherwise. */
  price_note?: string | null;
}





export class JobConflictError extends ApiError {
  existingJobId: string | null;
  existingJobType: string | null;
  commandName: string | null;
  
  constructor(message: string, existingJobId: string | null, existingJobType: string | null, commandName: string | null) {
    super(message, 409);
    this.name = "JobConflictError";
    this.existingJobId = existingJobId;
    this.existingJobType = existingJobType;
    this.commandName = commandName;
  }
}

export interface JobsListResponse {
  jobs: JobRecord[];
}

export interface StrategyReportCardPredicted {
  sharpe: number | null;
  max_drawdown: number | null;
  pbo: number | null;
  /** See `PboBasis`. Absent/null = unknown. */
  pbo_basis?: PboBasis | null;
  dsr: number | null;
  deployable: boolean | null;
  reason: string | null;
  n_trials: number | null;
  is_options_selling: boolean | null;
  stress_gate_passed: boolean | null;
  report_date: string | null;
}

export interface StrategyReportCardActual {
  /** Position round trips: one position closed in several partial fills is one trade. */
  trade_count: number;
  /** Trades with no measurable realized_pnl (missing/NaN, on any part of the
   *  position). Counted in trade_count but excluded from win_rate's denominator
   *  (never coerced to a $0 non-win). The dollar total and drawdown still use
   *  every measured close. */
  unmeasured_trade_count: number;
  // Winning round trips / MEASURED round trips.
  win_rate: number | null;
  avg_realized_pnl_pct: number | null;
  /**
   * Per-trade `realized_pnl_pct` Sharpe-style proxy (mean / stdev *
   * sqrt(365.25 / mean hold days) over CLOSED paper trades; null when no hold
   * period is known) -- NOT directly comparable to `predicted.sharpe`
   * (a true backtest Sharpe over a full daily-return series). Different
   * methodology entirely: this is a trade-level proxy computed over however
   * many round-trips exist, the other a return-series statistic over the
   * full historical window. Never render these side by side as if they were
   * the same metric.
   */
  realized_sharpe_proxy: number | null;
  /**
   * Cumulative USD drawdown across CLOSED paper trades -- NOT directly
   * comparable to `predicted.max_drawdown` (a FRACTION of backtest equity,
   * e.g. `0.18` = 18%). Different unit (dollars vs. fraction) AND different
   * methodology (realized trade P&L vs. a full equity curve).
   */
  max_cumulative_drawdown_usd: number | null;
  total_realized_pnl_usd: number | null;
  first_exit_ts: string | null;
  last_exit_ts: string | null;
  /** Honest "why every other field above is null" note -- e.g. an
   *  "insufficient sample (n=<trade_count>)" floor. `null` when the row has
   *  enough closed trades to report real numbers. */
  reason: string | null;
}

/**
 * One row of `GET /strategy/report-card` (`pilots/strategy_report_card.py`) --
 * a catalog Pilot (or a non-Pilot paper-trading "bucket" seen in closed
 * trades with no catalog match) with its validated backtest ("predicted")
 * placed directly alongside its live paper-trading track record ("actual").
 * `pilot_id`/`name` are never null even for a non-Pilot bucket row (`is_pilot:
 * false`) -- the backend uses the bucket's own normalized strategy id/name as
 * a stable row identity; only `predicted` is nulled-out (with `reason:
 * "non-pilot bucket"`) for such a row, since only a real catalog Pilot has
 * `pilots/catalog.py` validation-strategy join info to report.
 */
export interface StrategyReportCardRow {
  pilot_id: string;
  name: string;
  category: string;
  is_pilot: boolean;
  predicted: StrategyReportCardPredicted;
  actual: StrategyReportCardActual;
  /** Module-sleeve buckets only, while M1 is blinded (absent on every other row). */
  m1_blinding?: StrategyReportCardM1Blinding | null;
}

/**
 * pilots/m1_blind.py::report_card_blinding. While M1's read is not frozen a module-sleeve
 * bucket's `actual` covers only trips entered on or before `as_of_cutoff`; later trips are
 * dropped before any stat and counted here. `as_of_cutoff` null = the blinding state was
 * unreadable and every trip of the sleeve is withheld (fail closed).
 */
export interface StrategyReportCardM1Blinding {
  blinded: boolean;
  basis: string | null;
  as_of_cutoff: string | null;
  withheld_trade_count: number;
  reason: string;
  note: string;
}

/**
 * `GET /strategy/report-card` returns a bare JSON array
 * (`pilots.strategy_report_card.strategy_report_card_rows() -> List[Dict]`),
 * not an object envelope -- this alias exists so call sites can name the
 * "whole response" type without re-typing `StrategyReportCardRow[]`.
 */
export type StrategyReportCardSnapshot = StrategyReportCardRow[];

/** One order a forward-test sleeve placed in the latest cycle. */
export interface ForwardTestOrder {
  side: "buy" | "sell";
  qty: number;
  /** OrderStatus value ("filled", "rejected", ...) or "error"/"kill_switch". */
  status: string;
  error: string | null;
}

/**
 * One paper forward-test sleeve (`GET /strategy/forward-tests`,
 * `pilots/forward_tests.py`): one variant of a SPY timing strategy,
 * paper-traded as its own `strategy_id` ("<pilot>/<variant>") in the main FMP
 * paper account. Ledger fields (`held_qty`, `closed_trades`, `wins`,
 * `realized_pnl`) are null only when the ledger was unreadable; target fields
 * are null before the first cycle wrote its targets file, or with a
 * `target_reason` when the exposure could not be measured -- never 0.
 */
export interface ForwardTestSleeve {
  strategy_id: string;
  strategy: string;
  variant: string;
  pilot_id: string | null;
  symbol: string;
  held_qty: number | null;
  avg_entry_price: number | null;
  closed_trades: number | null;
  wins: number | null;
  /** Sum of closed trades' realized P&L, net of costs (USD). */
  realized_pnl: number | null;
  last_exit_ts: string | null;
  /** Fraction of sleeve equity (negative = short). */
  target_exposure: number | null;
  target_as_of: string | null;
  target_reason: string | null;
  sleeve_equity: number | null;
  target_qty: number | null;
  skip: string | null;
  last_orders: ForwardTestOrder[];
}

export interface ForwardTestSnapshot {
  enabled: boolean;
  sleeve_cash: number | null;
  targets_available: boolean;
  generated_at: string | null;
  session_date: string | null;
  ran: boolean | null;
  reason: string | null;
  /** Risk-gate checks the last cycle's sleeve orders skipped (the regime
   * vetoes); null before any cycle computed targets. */
  skipped_risk_checks: string[] | null;
  ledger_error: string | null;
  sleeves: ForwardTestSleeve[];
}

/**
 * One entry in `GET /signals/radar`'s ranked feed ("Today's Radar" --
 * `pilots/radar_ranking.py::radar_feed`). `rank` is 1-indexed. Every
 * sub-factor z-score is `null` (never a fabricated placeholder) when the
 * pipeline didn't compute one for this symbol this cycle -- a symbol can
 * carry a real `multifactor_composite` while missing an individual
 * sub-factor, so each must be null-checked independently when rendering.
 * `reason` is a server-templated, plain-English sentence that only names a
 * sub-factor when it is actually present -- render it verbatim, never
 * re-derive or paraphrase it client-side.
 */
export interface RadarItem {
  symbol: string;
  rank: number;
  multifactor_composite: number;
  value_z: number | null;
  quality_z: number | null;
  lowvol_z: number | null;
  size_z: number | null;
  sector: string | null;
  price: number | null;
  reason: string;
}

/**
 * `GET /signals/radar` response. `items` is `[]` on a cold start (no
 * pipeline run yet), a malformed snapshot, or a real snapshot where no
 * tracked symbol has a computed `Multifactor_Composite` this cycle --
 * `reason` carries the honest explanation for any of those (never a
 * fabricated demo/example row, CONSTRAINT #4). `null` only when `items` is
 * non-empty.
 */
export interface RadarFeedResponse {
  as_of: string | null;
  items: RadarItem[];
  reason: string | null;
}

/**
 * Company profile returned in GET /data/explain/{symbol}.
 * Gated by FMP_PROFILE_ENABLED on the backend; available is false if disabled
 * or not found, with null for missing fields (never fabricated defaults).
 */
export interface ExplainCompanyProfile {
  available: boolean;
  company_name: string | null;
  description: string | null;
  sector: string | null;
  industry: string | null;
  exchange: string | null;
  website: string | null;
  ceo: string | null;
  market_cap: number | null;
  source: string | null;
  reason: string | null;
}

/**
 * Universe tracking status for GET /data/explain/{symbol}, derived from
 * portfolio holdings and watchlists via build_sync_report().
 */
export interface ExplainTracking {
  tracked: boolean;
  held: boolean;
  quantity: number | null;
  avg_cost: number | null;
  market_value: number | null;
  watchlists: string[];
  coverage_status: string;
  rating_consecutive_bad_cycles: number | null;
  rating_excluded: boolean;
  reasons: string[];
}

/**
 * Factor breakdown for GET /data/explain/{symbol} -- a plain read of
 * output/state_snapshot.json's per-symbol signal entry (the SAME persisted,
 * per-cycle data pilots/symbols.py's Symbol Detail page and
 * pilots/radar_ranking.py's Today's Radar feed already surface), NOT
 * DailySignals (that table is structurally, permanently empty -- see
 * docs/known_issues/daily_signals_missing_table.md). Read-only adapter;
 * available is false if no signals computed for this cycle.
 *
 * `multifactor`/`momentum` stay a loose Record because ExplainTickerDrawer
 * renders them generically via Object.entries() -- but `volatility_regime`
 * and `sentiment` are accessed by fixed property name in the drawer, so
 * they're typed precisely on purpose: a looser Record type here previously
 * let the drawer read nonexistent keys (`.regime`, `.aggregate_score`) that
 * silently rendered "--" against real data with no compile error.
 */
export interface ExplainFactorBreakdown {
  available: boolean;
  as_of: string | null;
  multifactor: Record<string, number | null> | null;
  momentum: Record<string, number | null> | null;
  volatility_regime: {
    regime: string | null;
    hmm_risk_on_probability: number | null;
    garch_vol: number | null;
  } | null;
  tactical: Record<string, any> | null;
  sentiment: {
    aggregate_score: number | null;
  } | null;
  raw_factors: Record<string, any>;
  reason: string | null;
}

/**
 * Historical bar store availability for GET /data/explain/{symbol}.
 */
export interface ExplainPriceHistoryStatus {
  available: boolean;
  bar_count: number;
  earliest_date: string | null;
  latest_date: string | null;
  latest_close: number | null;
  status: "ok" | "no_data" | "stale";
  reason: string | null;
}

/**
 * Full response envelope for GET /data/explain/{symbol}.
 */
export interface ExplainTickerResponse {
  symbol: string;
  company_profile: ExplainCompanyProfile;
  tracking: ExplainTracking;
  factor_breakdown: ExplainFactorBreakdown;
  price_history_status: ExplainPriceHistoryStatus;
}

// =============================================================================
// Retrospective Learning Loop Types (R4, R5, R6)
// =============================================================================

export type RetrospectiveProvenance = "signal_driven" | "manual" | "unknown";
// Real wire values only (pilots/retrospective_composer.py's STATUS_*
// constants) -- a prior version of this union also declared "captured" as
// a RetrospectiveSnapshotStatus member (it IS one) but the field itself was
// typed loosely enough elsewhere that the mismatch went unnoticed.
export type RetrospectiveSnapshotStatus = "captured" | "not_captured";
// Real wire values ONLY. A prior version also declared "bridge_unavailable",
// "bars_unavailable", and "pending" -- none of which the backend has ever
// emitted (grep pilots/retrospective_composer.py's excursion_record
// construction: only "available" and "evaluation data unavailable" appear).
// "withheld": an M1 module-sleeve trip whose outcome is hidden until M1's read is frozen.
export type RetrospectiveEvaluationStatus = "available" | "evaluation data unavailable" | "withheld";
// Real wire values only (STATUS_AVAILABLE / STATUS_INSUFFICIENT_SAMPLE /
// STATUS_NOT_APPLICABLE in pilots/retrospective_composer.py). A prior
// version of the frontend checked `=== "scored"` -- a value the backend has
// never emitted -- which silently suppressed real calibration data on every
// live render (the calibration panel rendered "not applicable" even for a
// genuinely calibrated trade with a real measured bin win rate).
export type RetrospectiveCalibrationStatus = "available" | "insufficient_sample" | "not_applicable";

export interface RetrospectiveSnapshot {
  captured: boolean;
  decision_context_status: RetrospectiveSnapshotStatus;
  snapshot_id?: string | null;
  trade_id?: number | null;
  symbol?: string;
  strategy_id?: string | null;
  entry_ts?: string | null;
  entry_price?: number | null;
  side?: string | null;
  qty?: number | null;
  provenance: RetrospectiveProvenance;
  conviction?: number | null;
  macro_regime?: string | null;
  signal_score?: number | null;
  // The 30-day forecast PRICE in dollars (execution/trade_context.py's
  // Forecast_30), not a return.
  raw_forecast?: number | null;
  key_indicators_json?: string | null;
  // The real wire key is `decision_rationale` (pilots/retrospective_
  // composer.py's snapshot_record dict) -- a prior version of this type
  // declared `operator_notes`, a field name the backend has never emitted,
  // so the manual-trade operator note never rendered on a live response
  // (it only appeared to work in mock mode, where the mock fixture used the
  // same wrong name).
  decision_rationale?: string | null;
  reason?: string | null;
}

export interface RetrospectiveExcursion {
  evaluation_status: RetrospectiveEvaluationStatus;
  status?: string;
  bridge_reached: boolean;
  // Fractions of entry price (e.g. 0.02 == a 2% adverse move), matching
  // evaluation_engine.py's calculate_excursion_metrics contract -- NOT
  // dollar amounts. Render with a percentage formatter, never `$`.
  mae: number | null;
  mfe: number | null;
  edge_ratio: number | null;
  realized_slippage?: number | null;
  reason?: string | null;
}

export interface RetrospectiveCalibration {
  status: RetrospectiveCalibrationStatus;
  calibration_status?: RetrospectiveCalibrationStatus;
  conviction: number | null;
  // [bin_low, bin_high] as a two-element tuple, matching
  // pilots/retrospective_composer.py's `[round(bin_low, 2), round(bin_high,
  // 2)]` -- NOT a pre-formatted string. A prior version of this type
  // declared `string | null`, which rendered a real `[0.8, 0.9]` value as
  // the raw JSX child "0.80.9" once the "scored" status-string bug (above)
  // was fixed and this branch actually started rendering.
  bin_range?: [number, number] | null;
  bin_center?: number | null;
  bin_win_rate?: number | null;
  historical_bin_win_rate?: number | null;
  // `null` -- never a fabricated `0` -- when no calibration lookup was ever
  // attempted (vs. a genuine "we looked, found 0 historical trades in this
  // bin" measurement, which IS a real 0). See pilots/retrospective_
  // composer.py's not_applicable branch.
  bin_trade_count?: number | null;
  calibration_error?: number | null;
  reason?: string | null;
}

export interface RetrospectiveTradeRecord {
  trade_id: number;
  symbol: string;
  strategy_id: string | null;
  pilot_id: string | null;
  experiment_arm?: string | null;
  side: "BUY" | "SELL" | string;
  qty: number;
  entry_ts: string | null;
  entry_price: number;
  exit_ts: string | null;
  /** null when M1 withholds this trip's outcome (`outcome_withheld`). */
  exit_price: number | null;
  commission: number;
  /** null when M1 withholds this trip's outcome (`outcome_withheld`). */
  realized_pnl: number | null;
  realized_pnl_pct: number | null;
  holding_period_days: number | null;
  close_reason: string;
  // Parsed paper_closed_trades.exit_context_json (pipeline exits only).
  exit_context?: Record<string, unknown> | null;
  exit_context_status?: "captured" | "not_captured" | "unparseable" | string;
  provenance: RetrospectiveProvenance;
  snapshot: RetrospectiveSnapshot | null;
  entry_snapshot?: RetrospectiveSnapshot | null;
  bridge_status: "bridged" | "failed" | "disabled" | "not_attempted" | "excluded" | string;
  bridged_trade_id: number | null;
  bridge_error: string | null;
  bridged_at: string | null;
  excursion: RetrospectiveExcursion;
  evaluation?: RetrospectiveExcursion;
  calibration: RetrospectiveCalibration;
  narrative: string;
  narrative_text?: string;
  /**
   * M1 blinding (pilots/m1_blind.py::redact_retrospective): set on a module-sleeve trip
   * entered after M1's cutoff while M1's read is not frozen. The outcome fields, the
   * excursion (evaluation_status "withheld"), the exit context and the outcome-derived
   * narrative are withheld; this says why. Absent otherwise.
   */
  outcome_withheld?: string | null;
}

export interface StrategyCohortBreakdown {
  trades: number;
  total_trades: number;
  winning_trades: number;
  losing_trades: number;
  win_rate: number | null;
  // Both are `None` on the wire (never a fabricated 0.0) when every trade
  // in this strategy bucket has an unmeasurable PnL -- see
  // pilots/retrospective_insights.py::_compute_cohort_metrics.
  total_pnl: number | null;
  total_realized_pnl: number | null;
  mean_edge_ratio: number | null;
}

export interface CohortInsightMetrics {
  cohort_name?: string;
  total_trades: number;
  trade_count?: number;
  winning_trades: number;
  losing_trades: number;
  breakeven_trades: number;
  win_rate: number | null;
  total_realized_pnl: number | null;
  profit_factor: number | null;
  mean_holding_period_days: number | null;
  mean_edge_ratio: number | null;
  mean_mae: number | null;
  mean_mfe: number | null;
  symbols: string[];
  calibration_brier_score?: number | null;
  calibration_status?: string;
  strategies?: Record<string, StrategyCohortBreakdown>;
  note?: string;
}

export interface BridgeHealthMetrics {
  bridge_enabled?: boolean;
  total_closed_trades: number;
  attempted_count?: number;
  bridged_count: number;
  failed_count: number;
  disabled_count: number;
  /** Closed trades deliberately NOT fed to the models (options, manual, hedge, untagged). */
  excluded_count?: number;
  completeness_pct: number | null;
  status: "healthy" | "degraded" | "disabled" | "unconfigured" | string;
  last_failure?: {
    trade_id: number;
    symbol: string;
    timestamp: string | null;
    error: string | null;
  } | null;
}

export interface BatchRetrospectiveInsightsResponse {
  automated_cohort: CohortInsightMetrics;
  signal_driven_cohort?: CohortInsightMetrics;
  manual_cohort: CohortInsightMetrics;
  unrecorded_cohort: CohortInsightMetrics;
  contrastive_insights: string[];
  bridge_health: BridgeHealthMetrics;
  /** M1 blinding (pilots/m1_blind.py): true while M1's read is not frozen (or its state is unreadable). */
  m1_blinded?: boolean | null;
  /** Module-sleeve trips left out of every cohort because M1 withholds their outcome. */
  m1_withheld_trips?: number | null;
  /** Why they were left out; null when none was. */
  m1_withheld_reason?: string | null;
  /** The cutoff the kept module trips were entered by; null when not blinded. */
  m1_as_of_cutoff?: string | null;
}

export interface BridgeReliabilityResponse extends BridgeHealthMetrics {}

// ================= Google Trends "Search Attention" (GET /data/trends/*) =================
// Mirrors data/trends_view.py payloads 1:1 (contract:
// .claude/google_trends_svi_live_phase_bc_contract.md). Datetimes are ISO 8601
// UTC with "Z"; dates "YYYY-MM-DD"; any uncomputable number is null, never 0.

export type TrendsStatus =
  | "ok"
  | "stitched_only"
  | "partial_only"
  | "no_data"
  | "disabled"
  | "error";
export type TrendsTermsStatus = "ok" | "no_data" | "disabled" | "error";
export type TrendsBatchStatus = "complete" | "partial" | "failed";

/** [epoch_ms at UTC midnight, value or null]. */
export type TrendsPoint = [number, number | null];

export interface TrendsConfig {
  enabled: boolean;
  window_days: number;
  overlap_days: number;
  refresh_interval_hours: number;
  max_terms_per_pass: number;
  retention_batches: number;
  stale_after_hours: number;
  asvi_lookback_days: number;
}

export interface TrendsBatch {
  batch_id: string;
  status: TrendsBatchStatus;
  reason: string | null;
  started_at: string | null;
  finished_at: string | null;
  windows_expected: number | null;
  windows_fetched: number | null;
  /** "full": the whole year as overlapping windows; "incremental": only the
   * newest window, spliced onto the stored series. */
  kind: TrendsBatchKind;
  age_hours: number | null;
  stale: boolean | null;
}

export type TrendsBatchKind = "full" | "incremental";

export interface TrendsTermRow {
  term: string;
  in_tracked_universe: boolean | null;
  last_attempt_at: string | null;
  last_attempt_status: TrendsBatchStatus | null;
  last_attempt_reason: string | null;
  last_complete_at: string | null;
  age_hours: number | null;
  stale: boolean | null;
  stitched_days: number;
  last_date: string | null;
  latest_asvi: number | null;
  latest_asvi_date: string | null;
  has_complete_batch: boolean;
}

export interface TrendsTermsResponse extends TrendsConfig {
  status: TrendsTermsStatus;
  reason: string | null;
  tracked_universe_size: number | null;
  tracked_with_data: number | null;
  terms: TrendsTermRow[];
}

export interface TrendsRawWindow {
  index: number;
  start: string;
  end: string;
  points: TrendsPoint[];
  peak_date: string | null;
  peak_value: number | null;
}

export interface TrendsSeam {
  index: number;
  a_window: number;
  b_window: number;
  overlap_start: string;
  overlap_end: string;
  overlap_days: number;
  sum_a: number | null;
  sum_b: number | null;
  applied_factor: number | null;
  pair_factor: number | null;
  degenerate_guard: boolean;
}

export interface TrendsRescaledWindow {
  index: number;
  points: TrendsPoint[];
}

export interface TrendsStitched {
  points: TrendsPoint[];
  first_date: string;
  last_date: string;
  days: number;
  persisted_at: string | null;
  from_latest_batch: boolean;
}

export interface TrendsRecomputeCheck {
  compared_days: number;
  max_abs_diff: number | null;
  same_dates: boolean;
  matches: boolean;
  /** "before_first_splice": incremental splices replaced the newer days, so
   * only the days before the first splice's window are compared. */
  scope: "whole_series" | "before_first_splice";
}

/** Incremental downloads since the last full one (data/trends_view.py::_incremental_view). */
export interface TrendsIncremental {
  splices_since_full: number;
  last_at: string | null;
  factor: number | null;
  overlap_days: number | null;
  window_start: string | null;
  window_end: string | null;
  earliest_window_start: string | null;
}

export interface TrendsAsvi {
  points: TrendsPoint[];
  latest: number | null;
  latest_date: string | null;
  lookback_days: number;
}

export interface TrendsSviResponse extends TrendsConfig {
  term: string;
  status: TrendsStatus;
  reason: string | null;
  batch: TrendsBatch | null;
  latest_attempt: TrendsBatch | null;
  raw_windows: TrendsRawWindow[];
  seams: TrendsSeam[];
  rescaled_windows: TrendsRescaledWindow[];
  stitched: TrendsStitched | null;
  recompute_check: TrendsRecomputeCheck | null;
  asvi: TrendsAsvi | null;
  incremental: TrendsIncremental | null;
}

// ---- Paper outcomes (GET /strategy/paper-outcomes; pilots/paper_outcomes.py) ----
// `*_pct` and `win_rate` are FRACTIONS (0.012 = 1.2%). Every metric is null with a
// `reason` when it cannot be measured (below the min-n in `PaperOutcomesSnapshot.min_n`).
export type PaperOutcomeFamily = "main_pipeline" | "module_sleeve" | "rule_arm" | "forward_test" | "manual" | "other";

export interface PaperOutcomeStrategy {
  strategy_id: string;
  family: PaperOutcomeFamily;
  n_closed: number;
  n_open: number;
  win_rate: number | null;
  expectancy_pct: number | null;
  median_hold_days: number | null;
  sharpe_proxy: number | null;
  trades_per_day: number | null;
  total_realized_pnl: number | null;
  first_trade: string | null;
  last_trade: string | null;
  reason: string | null;
  /** main_pipeline only, present when > 0: operator-excluded position round trips
   * (execution/model_trade_policy.py::EXCLUDED_TRADES, per round trip) left out of every figure above. */
  excluded?: number;
  /** main_pipeline only, present when > 0: option-contract closes left out (never model
   * evidence; the freeze count and Kelly drop them too). */
  option_contracts_dropped?: number;
  /** Module sleeves while M1 is collecting: every figure above covers trips entered on or before
   *  `as_of_cutoff` only ("seen_before_m1"); `n_withheld` later trips are hidden, `n_closed_total`
   *  counts all. Absent once M1's read is frozen. */
  basis?: string;
  as_of_cutoff?: string | null;
  n_closed_total?: number;
  n_withheld?: number;
}

export interface PaperOutcomeModuleSleeve {
  strategy_id: string;
  n_closed: number;
  win_rate: number | null;
  expectancy_pct: number | null;
  excess_vs_control_pct: number | null;
  reason: string | null;
  /** M1 blinding (see PaperOutcomeStrategy.basis); `control_n_withheld` is the control's. */
  basis?: string;
  as_of_cutoff?: string | null;
  n_closed_total?: number;
  n_withheld?: number;
  control_n_withheld?: number;
}

export interface PaperOutcomeModuleAttribution {
  n: number;
  spearman_ic: number | null;
  top_tercile_expectancy_pct: number | null;
  bottom_tercile_expectancy_pct: number | null;
  reason: string | null;
}

export interface PaperOutcomeModule {
  module: string;
  sleeve: PaperOutcomeModuleSleeve | null;
  pipeline_attribution: PaperOutcomeModuleAttribution;
}

export interface PaperOutcomeForwardTest {
  strategy_id: string;
  n_closed: number;
  win_rate: number | null;
  expectancy_pct: number | null;
  sharpe_proxy: number | null;
  backtest_sharpe: number | null;
  backtest_win_rate: number | null;
  reason: string | null;
}

/** Kelly sample pace (`sizing/kelly_pace.py`, backlog F5). Counts the transactions `trades`
 * ledger the way production Kelly does; ignores the panel's `since`. `projected_date` is null
 * unless `status === "projected"`; `reason` says why. `trades_per_week` is a count per week. */
export type KellyPaceStatus = "projected" | "reached" | "unavailable";

export interface KellyPace {
  status: KellyPaceStatus;
  reason: string | null;
  /** sizing.kelly.MIN_TRADES_REQUIRED, read from the code; null when the read failed. */
  kelly_min_trades: number | null;
  /** settings.KELLY_SAMPLE_START_DATE (YYYY-MM-DD) or null when there is no cut. */
  kelly_sample_start_date?: string | null;
  n_sample: number | null;
  trades_needed: number | null;
  window_weeks?: number;
  window_start?: string;
  window_end?: string;
  observed_weeks?: number;
  n_closed_in_window?: number;
  n_exit_unknown?: number;
  trades_per_week: number | null;
  projected_date: string | null;
  basis?: string;
}

export interface PaperOutcomesSnapshot {
  generated_at: string;
  since: string | null;
  /** Minimum sample sizes the backend applied; null when the payload is an error fallback. */
  min_n: { stats: number; sharpe: number; ic: number } | null;
  strategies: PaperOutcomeStrategy[];
  modules: PaperOutcomeModule[];
  forward_tests: PaperOutcomeForwardTest[];
  /** Kelly sample pace; null when the endpoint's fallback could not compute it. */
  kelly_pace?: KellyPace | null;
  /** Set when the backend could not compute outcomes ("paper outcomes unavailable: ..."). */
  error?: string;
  /** M1 blinding label for the module sleeves (absent on older backends). */
  m1_blinding?: M1Blinding | null;
}

// ---- Rule testing (GET /strategy/rule-studies, GET /strategy/entry-decisions) ----
// Plan: .claude/rule_testing_ui_implementation_plan.md "Endpoints". All returns are FRACTIONS
// (0.012 = 1.2%). Any metric can be null: render "unavailable" (with the reason when one exists),
// never 0 (CONSTRAINT #4).

/** Where a study stands. Results exist only when `frozen`; every other state shows no results. */
export type RuleStudyReadState =
  | "collecting"
  | "read_point_reached_unfrozen"
  | "read_pending"
  | "frozen"
  | "frozen_unreadable"
  | "data_unavailable";

/** The read-only pre-registration block (straight from the backend's RuleStudy). */
export interface RuleStudyPreregistered {
  start_date: string;
  arms: Record<string, number>;
  control_arm: string;
  /** The settings key whose live value is the control arm (e.g. PAPER_PIPELINE_ATR_STOP_MULTIPLE).
   *  Absent on an entry study (S3), whose control is a set of settings (`baseline_settings`). */
  control_setting?: string;
  /** Exit studies (S2). Absent on an entry study (S3), which plans in days instead. */
  planned_entries?: number;
  /** Exit studies (S2). */
  min_divergent?: number;
  hard_stop_weeks: number;
  min_shadow_agreement: number;
  /** Exit studies (S2) and the deferral study (S4). */
  min_comparable_closes?: number;
  /** Deferral study (S4): usable pairs a verdict needs (fewer is UNDERPOWERED). */
  min_usable_pairs?: number;
  /** Deferral study (S4): the minimum mean d, a net-return fraction (0.005 = +0.5 points). */
  min_effect?: number;
  /** Sizing study (S6): the equity d is expressed in (dollars per $100k). */
  reference_equity?: number | null;
  /** Sizing study (S6): NOT_COMPARABLE when sum w_B > this x sum w_A over the cohort. */
  max_weight_ratio?: number | null;
  /** Exit-rules study (S5): each arm's exit rules (A = the live exits; B adds a trailing stop,
   *  C a time stop after `time_stop_sessions` NYSE sessions). */
  exit_profiles?: Record<string, RuleStudyExitProfile>;
  /** Exit-rules study (S5): every arm's multiple is the live ATR multiple in force at activation. */
  multiple_at_activation?: boolean;
  /** Exit-rules study (S5): k_act, that multiple (every arm in `arms` equals it); null when the
   *  activation record's value is unusable. */
  activation_multiple?: number | null;
  one_sided_alpha: number;
  /** Entry studies (S3): planned ET sessions before the read. */
  planned_days?: number;
  /** Entry studies (S3): divergent weeks each treatment arm needs. */
  min_divergent_weeks?: number;
  /** Entry studies (S3): live taken entries the A-shadow agreement needs. */
  min_agreement_entries?: number;
  max_row_lost_share?: number;
  benchmark_symbol?: string;
  bootstrap_draws: number;
  bootstrap_seed?: number;
  /** Re-based study (S3 amendment 8): UTC ISO instant it restarted under its current arms; null = never re-based. */
  rebased_at?: string | null;
  /** UTC ISO instant the study starts (the re-base instant, else 00:00 ET of start_date). Legs before it are excluded. */
  starts_at?: string | null;
}

/** One exit-rules (S5) arm's rules: the signal exit and the fixed ATR stop always apply. */
export interface RuleStudyExitProfile {
  trailing: boolean;
  /** null = no time stop. */
  time_stop_sessions: number | null;
}

export interface RuleStudyLegCounts {
  open: number;
  closed: number;
  row_lost: number;
  total: number;
}

/** `shadow_agreement()` in the report: `rate` is null (with `reason`) until `min_comparable` closes. */
export interface RuleStudyShadowAgreement {
  rate: number | null;
  /** Counts are null (not 0) when the real main_pipeline closes were unreadable. */
  matches: number | null;
  comparable: number | null;
  excluded_non_rule_close: number | null;
  pending_today?: number | null;
  threshold: number;
  /** Exit studies: comparable closes needed. */
  min_comparable?: number;
  /** Entry studies: live taken entries needed, and what the rate measures. */
  min_entries?: number;
  live_taken?: number | null;
  shadow_entries?: number | null;
  definition?: string;
  reason: string | null;
}

export interface RuleStudyGuardBlocked {
  legs: number;
  cohort: number;
  cohort_pairs?: number;
}

/** Progress numbers (`build_report(..., compute_results=False)`). All null when `data_unavailable`. */
export interface RuleStudyProgress {
  entries: number | null;
  legs_per_arm: Record<string, RuleStudyLegCounts> | null;
  divergent_pairs_in_cohort: Record<string, number> | null;
  /**
   * Exit studies (S2) only, a disclosure (backlog F3): per arm, legs whose ATR stop the >50% bad-price
   * guard blocked at least once (`legs` = all entries, `cohort` = the read's cohort, `cohort_pairs` =
   * cohort pairs where the arm's or the control's leg was blocked; treatment arms only). Such legs stay
   * in d with their real later outcome. null when the legs are unreadable; absent on entry studies and
   * an older backend.
   */
  guard_blocked_per_arm?: Record<string, RuleStudyGuardBlocked> | null;
  weeks_elapsed: number | null;
  row_lost_share: Record<string, number | null> | null;
  shadow_agreement: RuleStudyShadowAgreement | null;
  read_point: boolean | null;
  read_point_reason: string | null;
  /** Entry studies (S3) only. */
  sessions?: number | null;
  planned_days?: number | null;
  unobserved_sessions?: number | null;
  divergent_weeks_per_arm?: Record<string, number> | null;
  min_divergent_weeks?: number | null;
  hard_stop?: boolean | null;
  /** Deferral study (S4) only: entries whose arm B has not resolved yet (null when unreadable). */
  pending_b?: number | null;
  /** Exit-rules study (S5) only: k_act, the multiple every arm stops at (null when unreadable). */
  activation_multiple?: number | null;
}

/** The one list of verdicts: the type and the "results unlock" text on Rule tests derive from it. */
export const RULE_STUDY_VERDICTS = ["ADOPT", "KEEP", "UNDERPOWERED", "SHADOW_INVALID", "NOT_COMPARABLE"] as const;
export type RuleStudyVerdict = (typeof RULE_STUDY_VERDICTS)[number];

/** One treatment arm's frozen result. */
export interface RuleStudyArmResult {
  multiple: number;
  /** Exit-rules study (S5): the arm's exit rules (the multiple is k_act for every arm). */
  exit_profile?: RuleStudyExitProfile | null;
  pairs: number;
  dropped: { row_lost: number; unpriced: number; missing_leg: number };
  divergent: number;
  marked_to_market: number;
  mean_d: number | null;
  lower_bound: number | null;
  /** e.g. 0.975 */
  lower_bound_level: number;
  clusters: number;
  inference_note: string | null;
  p5_arm: number | null;
  p5_control: number | null;
  tail_no_worse: boolean | null;
  exploratory: {
    mean_holding_days_arm: number | null;
    mean_holding_days_control: number | null;
    net_per_capital_day_arm: number | null;
  };
  row_lost_warning: boolean;
  verdict: RuleStudyVerdict | null;
  verdict_reason: string | null;
}

/** The frozen `<study>_read.json`: the progress report plus `results` per treatment arm. */
export interface RuleStudyFrozenRead {
  study_id: string;
  start_date?: string;
  today_et?: string;
  read_point?: boolean;
  read_point_reason?: string | null;
  results: Record<string, RuleStudyArmResult> | null;
  recommended_arm: string | null;
}

export interface RuleStudy {
  study_id: string;
  title: string;
  doc_path: string;
  status: string;
  /** "exit" (S2-style ATR-stop arms), "entry" (S3) or "deferral" (S4: extended-hours entries
   *  deferred to the open; its progress carries only entries, legs per arm, weeks, the read point
   *  and `pending_b`) or "sizing" (S6: the live Kelly weight vs the flat probe weight; its progress
   *  carries only entries, legs per arm, `divergent_pairs_in_cohort` (weights only), weeks and the
   *  read point) or "exit_rules" (S5: the live exits vs a trailing stop and a time stop added to
   *  them, every arm at k_act; its progress is the exit block plus `hard_stop` and
   *  `activation_multiple`). Other kinds render generically. */
  kind: string;
  /** null only on a study whose read failed outright (`data_unavailable`). */
  preregistered: RuleStudyPreregistered | null;
  /** Live value of `preregistered.control_setting`; null when unreadable (never 0). */
  live_control_value: number | null;
  /**
   * Entry studies only (null otherwise): each entry rule's live paper value
   * next to the control arm's registered value, as the pause check compares
   * them. Settings only, never an outcome, so it is safe before a frozen read.
   */
  entry_rules_check?: RuleStudyEntryRuleCheck[] | null;
  paused: boolean | null;
  /** e.g. "control_setting_unavailable" or "control_setting_changed"; null when not paused. */
  pause_reason: string | null;
  read_state: RuleStudyReadState;
  read_state_detail: string | null;
  progress: RuleStudyProgress | null;
  /**
   * n toward the pre-registered planned n and a projected date at the trailing entry rate
   * (backlog F1). Counts and dates only, never an outcome, so it is safe before the planned n.
   * null on a study whose read failed outright; optional for an older backend.
   */
  sample_eta?: RuleStudySampleEta | null;
  frozen_read: RuleStudyFrozenRead | null;
}

/**
 * `shared/study_sample_eta.py::project_eta`. `eta_date` is null with `eta_unavailable_reason`
 * set when fewer than `min_entries` units arrived in the window, the rate is 0 (stalled), or a
 * count is unknown; null with no reason once `reached`. Never a guessed date.
 */
export interface SampleEtaRow {
  /** "entries" | "sessions" | "legs" | "thinned rows". */
  unit: string;
  n: number | null;
  /** Read from the registration; null = no planned n of its own (an S3 arm). */
  planned_n: number | null;
  /** n / planned_n; null when either is unknown. */
  progress: number | null;
  reached: boolean | null;
  window_days: number | null;
  window_start: string | null;
  window_end: string | null;
  window_entries: number | null;
  rate_per_week: number | null;
  eta_date: string | null;
  eta_unavailable_reason: string | null;
  /** true when the projected date falls after the registered hard stop; null when either is unknown. */
  after_hard_stop: boolean | null;
  hard_stop_date: string | null;
  unparsed_dates: number | null;
  is_control?: boolean;
}

export interface RuleStudySampleEta {
  /** "entries" (S2) or "sessions" (S3). */
  unit: string;
  /** The registry field `planned_n` came from, e.g. "planned_entries" / "planned_days". */
  planned_n_field: string;
  window_days: number;
  min_entries: number;
  note: string;
  study: SampleEtaRow | null;
  arms: Record<string, SampleEtaRow>;
}

/** S1's block on `EntryDecisionStudyGate`: thinned rows per group toward `min_rows`. */
export interface EntryDecisionSampleEta {
  unit: string;
  planned_n_field: string;
  window_days: number;
  min_entries: number;
  lag_days: number;
  lag_note: string;
  note: string;
  groups: Record<"skipped" | "taken", SampleEtaRow & { dates_n: number | null; dates_planned: number | null; dates_progress: number | null }>;
}

/** One row of `RuleStudy.entry_rules_check`. For the caps and the floor a null
 *  `live` / `control` means the rule is off; for `regime_veto` they are booleans. */
export interface RuleStudyEntryRuleCheck {
  rule:
    | "max_new_entries_per_day"
    | "max_positions_per_sector"
    | "max_runup_20d"
    | "regime_size_floor"
    | "earnings_blackout_days"
    | "regime_veto";
  label: string;
  setting: string;
  live: number | boolean | null;
  /** false when the live setting could not be read: `live` is then not a value. */
  live_readable: boolean;
  control: number | boolean | null;
  /** null when the live value is unreadable. */
  matches: boolean | null;
}

/** One arm's definition (`GET /strategy/rule-studies/{id}/detail`, from the registry). */
export interface RuleStudyArmDef {
  arm: string;
  is_control: boolean;
  /** Exit (S2), entry (S3) and exit-rules (S5: k_act, every arm) studies; null for a deferral (S4)
   *  or sizing (S6) study, whose arms share one live exit rule and differ in entry timing / weight
   *  instead (see `label`), and for a queued S5, whose k_act is set at activation (`multiple_note`). */
  atr_stop_multiple: number | null;
  /** Queued exit-rules study (S5) only: what the multiple will be ("the live ... at activation
   *  (now X)"), never a fixed value. */
  multiple_note?: string | null;
  /** What the arm does, in words, from the registry's `arm_labels` (S4: "enter at the
   *  extended-hours fill" / "defer to the regular session"; S6: "Kelly weight" / "flat paper
   *  probe"). null when the registry has none (S2/S3 describe arms by their values). Optional:
   *  absent on an older backend. */
  label?: string | null;
  /** Entry studies only; a null cap means that rule is off for the arm. */
  entry_rules: {
    max_new_entries_per_day: number | null;
    max_positions_per_sector: number | null;
    max_runup_20d: number | null;
    regime_size_floor: number | null;
    regime_veto: boolean;
    /** S3 arm H: days of earnings blackout; null = off. Optional: absent on payloads from before arm H. */
    earnings_blackout_days?: number | null;
  } | null;
  /** What the arm changes versus the control; null for the control. */
  differs_by: string | null;
}

export type RuleStudyLegStatus = "open" | "closed" | "row_lost";

/** One entry (symbol + entry time) and its legs. A field the detail's `withheld_fields` names is
 *  null before the frozen read (no peeking). */
export interface RuleStudyEntryRow {
  symbol: string;
  entry_ts: string | null;
  /** null before the read for a deferral study (S4): whether an entry has a B leg says which
   *  deferrals the open cancelled. */
  arms_with_leg: string[] | null;
  /** Legs across the arms by status. Before the frozen read this is all there is (null for S4,
   *  as `arms_with_leg`). */
  counts: Record<RuleStudyLegStatus, number> | null;
  /** Per-arm status, ONLY once the read is frozen (null before: no peeking). */
  per_arm: Record<string, { status: string; close_reason: string | null }> | null;
}

export interface RuleStudyAmendment {
  title: string;
  date: string | null;
}

/** `status` of a detail payload: `queued` = a registered queue entry that is not collecting. */
export type RuleStudyDetailStatus = "active" | "closed" | "queued";

/** A queue row (`RuleStudyQueueRow`), plus `queue_error` when the queue could not be read and the
 *  state came from the registry's own resolver instead. */
export type RuleStudyDetailQueueEntry = RuleStudyQueueRow & { queue_error?: string | null };

export interface RuleStudyDetailResponse {
  generated_at: string;
  study_id: string;
  error: string | null;
  /** Optional fields below are absent on an older backend. */
  title?: string | null;
  /** "exit" | "entry" | "deferral" | "sizing" | "exit_rules"; null for a queued study with no definition yet. */
  kind?: string | null;
  status?: RuleStudyDetailStatus | string | null;
  /** The study's queue row (activated or still queued); null for a RULE_STUDIES study. */
  queue_entry?: RuleStudyDetailQueueEntry | null;
  /** Set only when `status` is "queued": why nothing is collected (entries are then null). */
  not_collecting_reason?: string | null;
  /** Set when `arms` is empty because the queued study has no registered definition yet. */
  arms_unavailable_reason?: string | null;
  read_state: RuleStudyReadState | null;
  per_arm_outcomes_visible: boolean;
  withheld_reason: string | null;
  /** Entry-row fields nulled before the frozen read (e.g. ["per_arm"], for S4
   *  ["arms_with_leg", "counts", "per_arm"], for S5 ["counts", "per_arm"]); [] once frozen. */
  withheld_fields?: string[];
  arms: RuleStudyArmDef[];
  /** null (with `entries_error`) when the shadow ledger is unreadable, and (with
   *  `not_collecting_reason`) for a queued study; never an empty list for either. */
  entries: RuleStudyEntryRow[] | null;
  entries_error: string | null;
  amendments: RuleStudyAmendment[] | null;
  amendments_error: string | null;
  doc_path: string | null;
  rebased_at?: string | null;
  starts_at?: string | null;
  /** Shadow LEGS (ledger rows, not entry groups) dropped from `entries` because they were entered
   *  before `starts_at` (they ran the earlier arm definitions); null when not countable. */
  excluded_before_start?: number | null;
}

/** One `rule_study_promotions` audit row (Stage 3 auto-adoption). */
export interface RuleStudyPromotionRow {
  id: number;
  study_id: string;
  arm: string | null;
  key: string | null;
  value_before: unknown;
  value_after: unknown;
  status: string;
  reason: string | null;
  actor: string | null;
  status_since: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface RuleStudyPromotionsResponse {
  generated_at: string;
  error: string | null;
  auto_adopt_enabled: boolean | null;
  /** GENERAL_SETTINGS_WRITES_ENABLED: the rollback button's write gate. */
  rollback_writes_enabled: boolean | null;
  rows: RuleStudyPromotionRow[];
  adoptions: number | null;
  /** Σα over every adoption, capped at 1 (valid for the concurrent studies' dependent samples;
   *  pilots/rule_study_lab.py); null (with `bound_note`) when an alpha is unknown. */
  cumulative_false_adoption_bound: number | null;
  bound_note: string | null;
}

/** `POST /strategy/rule-studies/promotions/{id}/rollback` (a `PromotionResult`). */
export interface RuleStudyRollbackResult {
  study_id: string;
  /** "would_rollback" (preview) | "rolled_back" | "refused" | "failed". */
  status: string;
  reason: string;
  arm?: string | null;
  key?: string | null;
  value_before?: unknown;
  value_after?: unknown;
  promotion_id: number;
  wrote?: boolean;
  dry_run: boolean;
  applies: "next_daemon_cycle" | null;
}

export interface RuleStudiesResponse {
  generated_at: string;
  today_et: string | null;
  /** Top-level read failure; `studies` is then empty. */
  error: string | null;
  studies: RuleStudy[];
  /** The rule-study queue in registered order (`execution/rule_study_queue.py::plan`, read-only).
   *  null with `queue_error` when it could not be read; absent on an older backend. */
  queue?: RuleStudyQueueRow[] | null;
  slots?: RuleStudySlots | null;
  queue_error?: string | null;
}

/** `queued` (waiting), `due` (the next daily run activates it), `active` (activated: it also has a
 *  card), or an unusable activation record that holds a slot and collects nothing. */
export type RuleStudyQueueState =
  | "queued"
  | "due"
  | "active"
  | "activation_unreadable"
  | "activation_stale"
  | "activation_orphan";

export interface RuleStudyQueueRow {
  study_id: string;
  title: string;
  doc_path: string;
  position: number;
  state: RuleStudyQueueState | string;
  /** As the backend joins it ("; "-separated); `reasons` is the same split into codes. */
  reason: string | null;
  /** e.g. "collection_not_built", "waiting_for_slot", "queued_behind:<id>", "waiting_for:<id> (why)". */
  reasons: string[];
  /** Studies that must settle (read frozen, promotion terminal) before this one may activate. */
  waits_for: string[];
  /** From the write-once activation record; null until activated. */
  activated_at: string | null;
  start_date: string | null;
  controls_in_force: Record<string, unknown> | null;
}

export interface RuleStudySlotHolder {
  study_id: string;
  /** e.g. "collecting (no_frozen_read)" or "activation_unreadable: <why>". */
  why: string;
}

export interface RuleStudySlots {
  max: number | null;
  held: number;
  holders: RuleStudySlotHolder[];
  /** More holders than slots: the queue activates nothing (RUNBOOK 3.27). */
  over_cap: boolean;
}

/** `_group_counts` for one side of a group. */
export interface EntryDecisionGroupCounts {
  rows: number;
  distinct_dates: number;
  distinct_symbols: number;
  resolved_rows: number;
  resolved_dates: number;
  unresolved_pending: number;
  unresolved_no_bars: number;
  not_a_session: number;
  rows_past_window: number;
  no_bars_share: number | null;
  /** Only on the S1 gate card's skipped/taken (thinned counts at the registered horizon). */
  thinned_rows?: number;
  thinned_dates?: number;
}

/** `compare_groups` result, minus `kept_index`. `diff` is treated (skipped) minus control (taken). */
export interface EntryDecisionComparison {
  n_treated: number;
  n_control: number;
  mean_treated: number | null;
  mean_control: number | null;
  diff: number | null;
  se: number | null;
  t: number | null;
  p: number | null;
  df: number | null;
  se_method: string | null;
  n_time_clusters: number;
  n_symbols: number;
  n_raw_treated: number;
  n_raw_control: number;
  n_thinned_treated: number;
  n_thinned_control: number;
  thinned_dates_treated: number;
  thinned_dates_control: number;
  treated_summary: { mean: number | null; median: number | null };
  control_summary: { mean: number | null; median: number | null };
}

export interface EntryDecisionKellyStrata {
  strata_formed: number;
  note: string | null;
  strata: Array<EntryDecisionComparison & { stratum: string }>;
}

export interface EntryDecisionHorizonResult {
  pooled: EntryDecisionComparison;
  kelly_strata?: EntryDecisionKellyStrata;
}

export interface EntryDecisionGroup {
  /** e.g. "reason=runup_20d_above_max" or "rule_runup: would withhold vs pass". */
  name: string;
  treated: EntryDecisionGroupCounts;
  control: EntryDecisionGroupCounts;
  /** Set (and `by_horizon` absent) while the protected study's gate is not met. */
  withheld?: string;
  /** Keyed by horizon in sessions ("5" | "10" | "20"). */
  by_horizon?: Record<string, EntryDecisionHorizonResult>;
}

export interface EntryDecisionStudyGate {
  study: string;
  horizon: number;
  floor_met: boolean;
  gate_met: boolean;
  gate_failures: string[];
  floor: {
    min_dates_each: number;
    min_rows_each: number;
    applies_to: string;
    max_no_bars_share: number;
  };
  skipped: EntryDecisionGroupCounts;
  taken: EntryDecisionGroupCounts;
  /** Counts and arrival rate only (backlog F1); optional for an older backend. */
  sample_eta?: EntryDecisionSampleEta | null;
  /** Present only when `gate_met`. */
  pooled?: EntryDecisionComparison;
  kelly_strata?: EntryDecisionKellyStrata;
}

export interface EntryDecisionFillFreshness {
  /** ISO timestamp of the latest filled outcome; null = never filled. */
  last_filled_at: string | null;
  /** Counts are null when the log was unreadable or the table lacks the fill columns. */
  pending_rows: number | null;
  no_bars_rows: number | null;
  filled_rows: number | null;
}

export interface EntryDecisionRegisteredStudy {
  reason: string;
  rule_column: string;
  horizon: number;
  min_dates: number;
  min_rows: number;
  max_no_bars_share: number;
  doc: string;
  /** Set when the operator retired the study: no read will ever be made. */
  retired_on?: string | null;
  retired_reason?: string | null;
}

export interface EntryDecisionsResponse {
  generated_at: string;
  error: string | null;
  since?: string | null;
  today_et?: string | null;
  /** null in the error fallback. */
  label: string | null;
  raw_rows: number | null;
  horizons?: number[];
  calendar?: string;
  /** Registered studies are always gated on the full log, whatever `since` is. */
  study_scope?: "full_log";
  /** Set when the log was read and is empty. */
  empty_reason?: string;
  registered_studies_error?: string | null;
  collapsed_rows?: number | null;
  distinct_dates?: number;
  distinct_symbols?: number;
  taken_rows?: number;
  reason_counts?: Record<string, number>;
  exploratory_header?: string;
  groups: EntryDecisionGroup[];
  /** null when the log is empty. */
  study: EntryDecisionStudyGate | null;
  fill_freshness: EntryDecisionFillFreshness;
  registered_studies: Record<string, EntryDecisionRegisteredStudy> | null;
}

// ── FE-2: Experiments + Diagnostics ──────────────────────────────────────────
// Contracts C-5 (GET /strategy/experiments[/detail]) and C-6 (GET /diagnostics[/{id}])
// from .claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md.
// Every *_pct, win_rate and progress is a FRACTION (0.009 = 0.9%): format with fmtPct.
// A value the backend could not measure is null with a reason (CONSTRAINT #4).

/** The families the backend names today; `other` is any paper strategy no family claims. */
export type KnownExperimentFamily =
  | "main_pipeline"
  | "module_sleeve"
  | "forward_test"
  | "rule_arm"
  | "shadow_arm"
  | "lab"
  | "other";
/** Open on purpose: a family the backend adds later still typechecks and renders (under its
 *  `families` label, or its id), so the UI never needs a new list entry. */
export type ExperimentFamily = KnownExperimentFamily | (string & {});
/** A row's ledger. Paper sleeves after the paper-sleeves switch are "sleeves" (new trades there)
 *  or "main+sleeves" (legacy positions still winding down on main): a "+"-joined row belongs to
 *  each ledger it names (`experimentRowOnLedger`). */
export type ExperimentLedger = "main" | "lab" | "shadow" | "sleeves" | "main+sleeves" | (string & {});
/** `pilots/experiments.py::FAMILY_META` in display order, plus any family a row carries. */
export interface ExperimentFamilyMeta {
  id: ExperimentFamily;
  label: string;
  short: string;
}
export type ExperimentStatus =
  | "collecting"
  | "ready"
  | "decided"
  | "adopted"
  | "rolled_back"
  | "control"
  | "not_started"
  | "unavailable";
/** What `n_needed` counts. Progress is only computed when it counts the same thing as `n_closed` (trades). */
export type ExperimentUnit = "trades" | "entries" | "days" | "legs";

export interface ExperimentControlRef {
  sleeve_id: string | null;
  /** Fraction. Excess expectancy over the control; null when unmeasured. */
  excess_pct: number | null;
  reason: string | null;
}

export interface ExperimentRow {
  sleeve_id: string;
  family: ExperimentFamily;
  group: string | null;
  ledger: ExperimentLedger;
  n_closed: number | null;
  n_open: number | null;
  /** Null when no machine-readable source states a minimum (then `eta_reason` says why). */
  n_needed: number | null;
  n_unit: ExperimentUnit | null;
  n_needed_basis: string | null;
  /** Fraction 0..1+; null when n_unit does not count trades or n_needed is null. */
  progress: number | null;
  eta_date: string | null;
  eta_reason: string | null;
  win_rate: number | null;
  expectancy_pct: number | null;
  sharpe_proxy: number | null;
  total_realized_pnl: number | null;
  metrics_n: number | null;
  metrics_reason: string | null;
  control: ExperimentControlRef | null;
  status: ExperimentStatus;
  status_reason: string | null;
  verdict: string | null;
  verdict_reason: string | null;
  budget: number | null;
  doc_path: string | null;
  /** Module sleeves only (null elsewhere; optional for older backends). While M1 is collecting the
   *  rate metrics and `control.excess_pct` cover trips entered on or before `as_of_cutoff`
   *  ("seen_before_m1"; `metrics_n` counts them) and `n_withheld` later trips are hidden. */
  basis?: string | null;
  as_of_cutoff?: string | null;
  n_withheld?: number | null;
  /** M1's own qualifying trips (entered after the registration day). */
  m1_trips?: number | null;
  /** M1's frozen verdict (PASS | NOT_DETECTED | UNDERPOWERED); null before the freeze. */
  m1_verdict?: string | null;
  m1_verdict_reason?: string | null;
  /** Sleeves with rows on the paper-sleeves ledger only: positions still open on MAIN (legacy, winding
   *  down there); null when unreadable. Absent otherwise. */
  legacy_open_on_main?: number | null;
}

export interface ExperimentSourceStatus {
  ok: boolean;
  reason: string | null;
}

export interface ExperimentLedgerStatus {
  available: boolean;
  reason: string | null;
  /** Lab ledger only. null = unknown (not the same as "not started"). */
  started?: boolean | null;
  start_date?: string | null;
  arm_cash?: number | null;
  /** Sleeves ledger only: PAPER_SLEEVES_LEDGER_SWITCH_DATE (null when unset). */
  switch_date?: string | null;
  /** Sleeves ledger only: whether the switch marker is recorded; null = unknown. */
  switched?: boolean | null;
  /** Sleeves ledger only: the recorded switch instant (the honest switch time). */
  switched_at_utc?: string | null;
}

export interface ExperimentsSnapshot {
  /** Set when the whole route fell back to an empty snapshot: why (render a warn notice). */
  error?: string | null;
  generated_at: string;
  basis_note: string | null;
  track_record: {
    closed: number | null;
    target: number | null;
    kelly_pace: KellyPace | null;
    reason: string | null;
  };
  ledgers: {
    main: ExperimentLedgerStatus;
    lab: ExperimentLedgerStatus;
    shadow: ExperimentLedgerStatus;
  } & Record<string, ExperimentLedgerStatus>;
  /** Display order and names of the families (absent from older backends: the UI falls back
   *  to its built-in order). Every row's family is in it. */
  families?: ExperimentFamilyMeta[];
  rows: ExperimentRow[];
  sources: Record<string, ExperimentSourceStatus>;
  /** M1 (module sleeves vs the random control): progress before its read freezes, the verdicts
   *  after. null on the route's fallback; absent on an older backend. */
  m1?: M1Block | null;
}

// ── Paper lab scoreboard (GET /strategy/lab-scoreboard, pilots/lab_scoreboard.py) ──────────
// One page for everything the platform is paper-testing, grouped by kind. It re-composes the
// Experiments hub, the rule-study cards, the lab registry and the status of the options (O1) and
// agent (A1) studies, and keeps their no-peek rules: rule-study, lab, O1 and A1 rows carry counts and status only (`realized_pnl` null with a reason, a
// verdict only from a frozen read); module-sleeve P&L stays null until M1's read is frozen. A
// value the backend could not measure is null with a reason and renders "—" (CONSTRAINT #4).
export type LabScoreboardKind =
  | "main_pipeline"
  | "forward_test"
  | "module_sleeve"
  | "rule_study"
  | "lab"
  | "standalone_study";
export type LabScoreboardStatus =
  | "collecting"
  | "not_started"
  | "skipped"
  | "paused"
  | "ready"
  | "decided"
  | "adopted"
  | "rolled_back"
  | "control"
  | "backtest_only"
  | "unavailable";

export interface LabScoreboardControl {
  /** The comparison sleeve / arm id; null when the row IS the control or has none. */
  id: string | null;
  label: string | null;
  reason: string | null;
}

/** Progress toward the registered (or minimum) sample, in the unit that sample counts. */
export interface LabScoreboardSample {
  n: number | null;
  planned_n: number | null;
  unit: string | null;
  basis: string | null;
}

export interface LabScoreboardReadable {
  /** The next read / projected date (YYYY-MM-DD); null = unknown, with `reason`. */
  date: string | null;
  kind: string | null;
  /** The latest it can be read (hard stop / last planned read), when registered. */
  latest: string | null;
  reason: string | null;
}

export interface LabScoreboardArm {
  arm: string;
  role: string;
  n_closed: number | null;
  n_open: number | null;
  n_unit: string | null;
  status: string | null;
  status_reason?: string | null;
  sleeve_id?: string;
  paper_sleeve?: { sleeve_id: string | null; n_closed: number | null; n_open: number | null } | null;
  /** Only ever from a frozen read. */
  verdict?: string | null;
  verdict_reason?: string | null;
}

/** One operating count of a study (days recorded, days missed). Never an outcome. */
export interface LabScoreboardFact {
  label: string;
  /** null = unknown, with `reason`. */
  value: number | null;
  /** Why it is unknown, or a detail of the count (its dates). */
  reason: string | null;
}

/** One pass condition of a finished lab backtest. `passes` null = not measured or not final yet. */
export interface LabBacktestCheck {
  id: string;
  label: string;
  passes: boolean | null;
  detail: string | null;
}

/** A lab study's finished backtest (pilots/lab_backtest_results.py), copied from its write-once
 *  saved read. Every number is null unless `state` is "frozen". Fractions, not percent. */
export interface LabBacktest {
  /** "closed" = it will never be read (closed, or a final data-check STOP); "benchmark" = the luck
   *  benchmark (L9), which cannot pass or fail. */
  state: "frozen" | "not_frozen" | "closed" | "benchmark" | "unavailable";
  reason: string | null;
  /** "not_measurable" = the finished read has no p-value or no gate result, and it is never re-run. */
  outcome: "passed" | "not_passed" | "pending" | "not_measurable" | null;
  treatment: string | null;
  control: string | null;
  /** What `diff_annualized` is: the plain yearly return gap, or the gap after adjusting for market risk. */
  metric: "return_difference" | "alpha" | null;
  /** The study's own one-sided bar for `p_better` (0.05; stricter for L17). */
  p_bar: number | null;
  diff_annualized: number | null;
  ci90_low: number | null;
  ci90_high: number | null;
  p_better: number | null;
  p_worse: number | null;
  start: string | null;
  end: string | null;
  years: number | null;
  sharpe_treatment: number | null;
  sharpe_control: number | null;
  checks: LabBacktestCheck[];
  guards_as_of: string | null;
  guards_label: string | null;
  caveat: string | null;
  /** true = the bias in `caveat` favours the idea over its control, so the gap itself is too good (L4). */
  gap_flattered: boolean;
}

/** One SAVED paper read, copied from its write-once file and worded by the backend
 *  (pilots/lab_paper_read_results.py). Nothing here is computed before the read is frozen. */
export interface LabPaperRead {
  /** "read" = a study whose saved reads could not be loaded at all. */
  kind: "fidelity" | "edge" | "verdict" | "numbers" | "read";
  title: string;
  label: string;
  tone: "good" | "warn" | "neutral";
  headline: string;
  details: string[];
}

export interface LabScoreboardRow {
  id: string;
  kind: LabScoreboardKind;
  group: string | null;
  label: string;
  /** The Experiments sleeve id (null for a study / lab study row). */
  sleeve_id: string | null;
  tests: string | null;
  control: LabScoreboardControl | null;
  is_control: boolean;
  status: LabScoreboardStatus;
  status_reason: string | null;
  n_closed: number | null;
  n_open: number | null;
  n_unit: string | null;
  counts_reason: string | null;
  sample: LabScoreboardSample | null;
  /** The registry's own wording of the planned n (labs, M1). */
  planned: string | null;
  realized_pnl: number | null;
  realized_pnl_reason: string | null;
  readable_on: LabScoreboardReadable;
  reads: Array<{ kind: string; date: string }>;
  verdict: string | null;
  verdict_reason: string | null;
  skip_reason: string | null;
  skip_note: string | null;
  skip_session_date: string | null;
  arms: LabScoreboardArm[];
  /** Operating counts (the options and agent studies); [] on every other row. */
  facts: LabScoreboardFact[];
  /** Lab study rows only; null on every other row (controls included). */
  backtest: LabBacktest | null;
  /** Saved paper reads of a lab study, O1 or A1; [] before the first one and on every other row. */
  paper_reads: LabPaperRead[];
  doc_path: string | null;
}

export interface LabScoreboardSwitch {
  setting: string;
  label: string;
  /** null = unknown (setting unreadable). */
  enabled: boolean | null;
}

export interface LabPriceChecks {
  /** Every open case; `cases` names only the newest ones. null = could not be read (`reason`). */
  open: number | null;
  /** Open days on a stock whose trading volume could not be judged; not counted in `open`. */
  unmeasured: number | null;
  checked: number | null;
  pending: number | null;
  latest_checked_at: string | null;
  cases: Array<{ symbol: string; date: string | null; adj_return: number | null; raw_return: number | null }>;
  reason: string | null;
}

export interface LabScoreboardSection {
  kind: LabScoreboardKind;
  label: string;
  blurb: string;
  /** false = the section's sources could not be read: `reason` says why and `rows` is empty. */
  available: boolean;
  reason: string | null;
  switches: LabScoreboardSwitch[];
  rows: LabScoreboardRow[];
  slots?: { max: number | null; held: number | null } | null;
  ledger?: { started: boolean | null; start_date: string | null; arm_cash: number | null } | null;
  /** Lab only: days on which a stock's adjusted and as-traded prices disagree. */
  price_checks?: LabPriceChecks | null;
  study?: {
    study_id: string | null;
    read_state: string | null;
    read_state_detail: string | null;
    hard_stop: string | null;
    planned_n: number | null;
    floor_n: number | null;
    first_entry_date: string | null;
    doc_path: string | null;
  } | null;
}

export interface LabScoreboardSnapshot {
  generated_at: string;
  no_peek_note: string | null;
  track_record: { closed: number | null; target: number | null; kelly_pace: KellyPace | null; reason: string | null };
  summary: { tests: number; by_status: Partial<Record<LabScoreboardStatus, number>> };
  sections: LabScoreboardSection[];
  sources: Record<string, ExperimentSourceStatus>;
  /** Set when the whole route fell back to an empty payload: why (render a warn notice). */
  error: string | null;
}

// ── GET /system/testing-health (pilots/testing_health.py) ───────────────────────
/** "unknown" is never green: a source that could not be read, or a run whose age is unknown. */
export type TestingHealthState = "ok" | "bad" | "warn" | "unknown";
/** Lab scheduler event kinds the strip calls out (`pilots/testing_health.py::ATTENTION_KINDS`). */
export type TestingHealthAttentionKind = "held" | "error" | "sleeves_paused" | "sleeves_error";

export interface TestingHealthNightlyCi {
  state: TestingHealthState;
  /** `deferred`: the memory precheck never passed, nothing ran (state `warn`, never `ok`). */
  result: "passed" | "failed" | "deferred" | "unknown";
  exit_code: number | null;
  /** The wrapper's stamp in the Mac's local time, no zone (`YYYY-MM-DDTHH:MM:SS`). */
  stamp_local: string | null;
  age_hours: number | null;
  /** A newer run log without its end line; null when the directory could not be read. */
  in_progress: boolean | null;
  /** Basename of the run log (never a path). */
  log_name: string | null;
  /** From the log's `local_ci.py` summary; null when there is no summary (not []). */
  failed_steps: string[] | null;
  steps: { id: string; status: string }[] | null;
  /** `scripts/regenerate_settings_artifacts.py` before the suite: passed | failed | skipped | null. */
  settings_artifacts: { result: string | null; reason: string | null };
  reason: string | null;
  /** Name of the other Mac that ran it; null when it ran on the Mac serving the app. */
  host: string | null;
  /** The commit the run tested; null when its log does not say. */
  head: string | null;
  /** The other Mac's recent result, when both ran (or why its report cannot be used). */
  other: {
    host: string | null;
    result: "passed" | "failed" | "deferred" | "unknown";
    age_hours: number | null;
    head: string | null;
    reason: string | null;
  } | null;
}

export interface TestingHealthTrackRecord {
  closed: number | null;
  target: number | null;
  /** Open main_pipeline positions; null when the read failed. */
  open: number | null;
  kelly_projected_date: string | null;
  reason: string | null;
}

export interface TestingHealthLabScheduler {
  state: TestingHealthState;
  started_at: string | null;
  finished_at: string | null;
  exit_code: number | null;
  age_hours: number | null;
  /** Every event of the last pass, counted by kind. */
  counts: Record<string, number>;
  /** `detail` only for operational kinds (held, error); null for anything carrying blinded results. */
  attention: { study: string; kind: TestingHealthAttentionKind; detail: string | null }[];
  /** Fallback before the first last-pass record: the guard log's last `at` (nothing else from it). */
  guards_log_last_at: string | null;
  reason: string | null;
}

export interface TestingHealthExperimentSteps {
  available: boolean;
  reason: string | null;
  cycle_finished_at: string | null;
  steps: { name: string; status: string; error: string | null }[];
}

export interface TestingHealthBatchReview {
  available: boolean;
  reason: string | null;
  number: number | null;
  date: string | null;
  /** Repo-relative path of the doc. */
  path: string | null;
  findings_raised: number | null;
  findings_listed: number | null;
  /** From the doc's `<!-- batch-review: raised=N fixed=N open=N -->` footer; null + open_reason without it. */
  open: number | null;
  open_reason: string | null;
}

export interface TestingHealth {
  generated_at: string;
  nightly_ci: TestingHealthNightlyCi;
  track_record: TestingHealthTrackRecord;
  lab_scheduler: TestingHealthLabScheduler;
  experiment_steps: TestingHealthExperimentSteps;
  batch_review: TestingHealthBatchReview;
  sources: Record<string, { ok: boolean; reason: string | null }>;
  /** Set when the whole route fell back to the empty payload. */
  error: string | null;
}

export type M1ReadState = "collecting" | "frozen" | "frozen_unreadable" | "data_unavailable";
export type M1VerdictLabel = "PASS" | "NOT_DETECTED" | "UNDERPOWERED";

export interface M1SleeveProgress {
  strategy_id: string;
  /** null for the control. */
  module: string | null;
  is_control: boolean;
  /** Qualifying round trips (entered after the registration day, closed, long, measured). */
  n: number | null;
  planned_n: number | null;
  floor_n: number | null;
  /** Trips left out, by reason (counts). */
  dropped: Record<string, number | null>;
}

export interface M1ReadPoint {
  d_star: string | null;
  read_day: string | null;
  /** "control_reached_planned_n" | "hard_stop" | null. */
  reason: string | null;
  /** The read day is complete: the next daily run freezes the read. */
  reached: boolean;
}

/** `module_sleeve_study.progress`: counts and dates only (no mean, difference or p). */
export interface M1Progress {
  today_et: string | null;
  weeks_elapsed: number | null;
  weeks_to_hard_stop: number | null;
  read_point: M1ReadPoint | null;
  /** The control's trips toward the planned n and its projected date. */
  control_eta: SampleEtaRow | null;
  sleeves: M1SleeveProgress[];
  not_registered: Record<string, number>;
}

/** One module's frozen verdict, from `m1_read.json` only. `mean_pct` / `d_pct` are PERCENT POINTS
 *  per trip (not fractions). */
export interface M1Verdict {
  module: string;
  strategy_id: string;
  verdict: M1VerdictLabel | string | null;
  verdict_reason: string | null;
  n: number | null;
  n_control: number | null;
  mean_pct: number | null;
  d_pct: number | null;
  p_holm: number | null;
}

export interface M1ReadSummary {
  read_day: string | null;
  read_point_reason: string | null;
  frozen_at: string | null;
  frozen_read_path: string | null;
  passing: string[];
  underpowered: string[];
  alpha: number | null;
  control_n: number | null;
  /** Percent points per trip. */
  control_mean_pct: number | null;
  report_only: boolean | null;
}

export interface M1Block {
  study_id: string;
  doc_path: string;
  read_state: M1ReadState;
  read_state_detail: string | null;
  registered_on: string | null;
  first_entry_date: string | null;
  hard_stop: string | null;
  planned_n: number | null;
  floor_n: number | null;
  m: number | null;
  control_id: string | null;
  blinding: M1Blinding;
  /** Before the freeze (and with an unreadable read file); null when frozen or unreadable data. */
  progress: M1Progress | null;
  /** Frozen only. */
  verdicts: M1Verdict[] | null;
  read: M1ReadSummary | null;
}

export interface ExperimentTrade {
  symbol: string | null;
  entry_ts: string | null;
  exit_ts: string | null;
  /** Fraction. */
  realized_pnl_pct: number | null;
  realized_pnl: number | null;
  close_reason: string | null;
  partial_close: boolean | null;
  exit_session: string | null;
}

export interface ExperimentCurvePoint {
  /** null points are dropped by the UI (the backend counts them in `curve_skipped`). */
  ts: string | null;
  cum_realized_pnl: number | null;
}

export interface ExperimentDetail {
  sleeve_id: string;
  family: ExperimentFamily | null;
  ledger: ExperimentLedger | null;
  available: boolean;
  reason: string | null;
  trades: ExperimentTrade[];
  equity_curve: ExperimentCurvePoint[];
  /** Null (with `control_curve_reason`) for a rule arm until its study's read is frozen. */
  control_curve: ExperimentCurvePoint[] | null;
  control_curve_reason: string | null;
  control_sleeve_id: string | null;
  /** Closed trades left out of the curve because their P&L is null. */
  curve_skipped: number | null;
  /** Total points before downsampling; set only when the curve was downsampled. */
  curve_downsampled?: number | null;
  curve_basis: string | null;
  partial_fills: { orders: number | null; partial: number | null; reason: string | null };
  /**
   * Market impact the paper broker charged this sleeve's filled orders, from each order's stored
   * fill context (`paper_orders.fill_context_json`). `bps` is notional-weighted over the
   * `measured` orders (of `orders` filled); `adv_participation` is the median filled qty / ADV.
   * Unmeasured (older orders, extended-hours fills at the touch, ADV unknown) = null + reason.
   */
  impact: {
    bps: number | null;
    bps_median: number | null;
    adv_participation: number | null;
    measured: number | null;
    orders: number | null;
    reason: string | null;
  };
  /** main_pipeline only; otherwise nulls + reason. */
  independence: { effective_n: number | null; n: number | null; reason: string | null };
  /** Forward tests only; otherwise nulls + reason. */
  backtest: { sharpe: number | null; win_rate: number | null; reason: string | null };
  /** Module sleeves while M1 is collecting: trades and both curves cover trips entered on or before
   *  the cutoff only; `n_withheld` later closes are hidden. Absent once frozen and for other families. */
  m1_blinding?: (M1Blinding & { n_withheld?: number | null }) | null;
}

export type DiagnosticGroup = "track_record" | "signals" | "costs";
export type DiagnosticSource = "computed" | "artifact" | "readiness" | "snapshot" | "store";
export type DiagnosticTone = "good" | "warn" | "bad" | "neutral";

export interface DiagnosticIndexItem {
  id: string;
  group: DiagnosticGroup;
  title: string;
  question: string;
  source: DiagnosticSource;
}

export interface DiagnosticsIndex {
  items: DiagnosticIndexItem[];
  /** Why the index could not be built (items is then empty). */
  reason?: string | null;
}

export interface DiagnosticHeadlineItem {
  label: string;
  value: number | string | null;
  unit: string | null;
  /** Set only where the library itself states a verdict or flag. */
  tone: DiagnosticTone | null;
}

export interface DiagnosticCard {
  id: string;
  /** group / title / question / source are null when the backend module failed to import: fall back to the index entry. */
  group: DiagnosticGroup | null;
  title: string | null;
  question: string | null;
  source: DiagnosticSource | null;
  available: boolean;
  reason: string | null;
  cached: boolean;
  computed_at: string | null;
  sample: { n: number | null; n_effective: number | null; note: string | null } | null;
  headline: DiagnosticHeadlineItem[];
  how_to_produce: string | null;
  /** Library payload, passed through unchanged (shape differs per id). */
  detail: Record<string, unknown> | null;
}

// ── FE-1: Today cycle story ──────────────────────────────────────────────────
// Contracts C-1 (GET /pipeline/last-cycle), C-2 (GET /pilots/paper-broker/corporate-actions),
// C-3 (GET /today/changes) of .claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md.
// `?`/null in the plan = nullable here. Unmeasured is null + a reason, never 0.

export type CycleStepStatus = "ran" | "skipped" | "failed" | "timed_out" | "not_reached" | "cancelled";
export type CycleOutcome = "succeeded" | "failed" | "timed_out" | "cancelled";

export interface CycleStepRecord {
  /** Position in the pipeline; the UI keys rows by it (two steps share the name "execution"). */
  index: number;
  name: string | null;
  step_class: string | null;
  status: CycleStepStatus;
  /** null for skipped / not_reached steps. */
  duration_seconds: number | null;
  /** `ExcType: message` for failed steps, else null. A step that raised before its own record is
   * `failed` with a null duration. */
  error: string | null;
}

/** Facts from the last state *snapshot* and dead_letter.json; each is null + a reason when its
 * file is absent. They can be older than a failed cycle, so the UI labels them. */
export interface CycleExtras {
  /** The snapshot's `paper_corporate_actions` block, passed through. */
  paper_corporate_actions: Record<string, unknown> | null;
  paper_stuck_exits: Array<Record<string, unknown>> | null;
  paper_partial_exits: Array<Record<string, unknown>> | null;
  dead_letter_count: number | null;
  dead_letter_reason: string | null;
  snapshot_timestamp: string | null;
  /** null when the snapshot was read; else why it was not (e.g. "state_snapshot.json not found"). */
  snapshot_reason?: string | null;
}

export interface LastCycleAvailable {
  available: true;
  reason: null;
  cycle_started_at: string | null;
  cycle_finished_at: string | null;
  /** Age of the cycle_steps.json file in seconds; null when unknown. */
  file_age_seconds?: number | null;
  outcome: CycleOutcome | null;
  data_is_synthetic: boolean | null;
  total_seconds: number | null;
  steps: CycleStepRecord[];
  extras: CycleExtras;
}

export interface LastCycleUnavailable {
  available: false;
  reason: string;
}

export type LastCycle = LastCycleAvailable | LastCycleUnavailable;

export interface CorporateActionEffect {
  strategy_id: string | null;
  pilot_id?: string | null;
  experiment_arm?: string | null;
  status: string;
  reason: string | null;
  qty_before: number | null;
  qty_after: number | null;
  avg_before?: number | null;
  avg_after?: number | null;
  eligible_qty?: number | null;
  amount: number | null;
  pay_date?: string | null;
  paid_at?: string | null;
  created_at?: string | null;
}

export interface CorporateActionRow {
  symbol: string;
  ex_date: string;
  /** "split" | "dividend" (open string: the store passes it through). */
  action_type: string;
  ratio: number | null;
  numerator: number | null;
  denominator: number | null;
  amount_per_share: number | null;
  pay_date: string | null;
  pay_date_source?: string | null;
  source?: string | null;
  applied_at: string | null;
  positions_applied: number | null;
  positions_skipped: number | null;
  shadow_legs_adjusted?: number | null;
  detail_json?: Record<string, unknown> | string | null;
  effects: CorporateActionEffect[];
}

export interface CorporateActionAttention {
  symbol: string;
  ex_date: string;
  action_type: string;
  strategy_id: string | null;
  status: string;
  reason: string | null;
}

export interface CorporateActionsAvailable {
  available: true;
  reason: null;
  actions: CorporateActionRow[];
  attention: CorporateActionAttention[];
}

export interface CorporateActionsUnavailable {
  available: false;
  reason: string;
  actions?: CorporateActionRow[];
  attention?: CorporateActionAttention[];
}

export type CorporateActionsResponse = CorporateActionsAvailable | CorporateActionsUnavailable;

export type TodayChangeKind =
  | "corporate_action"
  | "corporate_action_attention"
  | "partial_fill"
  | "stuck_exit"
  | "rule_adoption"
  | "rule_rollback"
  | "agentic_cycle"
  | "agentic_review";

export interface TodayChangeEvent {
  /** null for a standing attention row: it is current state, not an event in time. */
  ts: string | null;
  kind: TodayChangeKind;
  severity: "info" | "attention";
  /** true when `ts` is null: shown, but never counted as new. */
  standing?: boolean;
  title: string;
  detail?: string | null;
  symbol?: string | null;
  strategy_id?: string | null;
  link?: string | null;
}

export interface TodayChangesSource {
  ok: boolean;
  reason: string | null;
  count?: number | null;
}

export interface TodayChanges {
  generated_at: string;
  since: string | null;
  /** Count of older info events cut from `events`. */
  truncated_info?: number;
  /** Attention events actually found; null when the whole route fell back (render "—"). */
  needs_attention_count: number | null;
  /** false when corporate_actions, stuck_exits or agentic failed: the count may be incomplete. */
  attention_complete?: boolean;
  /** Server notes, e.g. a bad or future `since` that was clamped. */
  notes?: string[];
  events: TodayChangeEvent[];
  /** Per-source health: one failed source never blanks the others. */
  sources: Record<string, TodayChangesSource>;
}
