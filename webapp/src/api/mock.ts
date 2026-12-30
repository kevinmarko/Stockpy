/**
 * mock.ts — realistic offline fixtures for every endpoint in api/pilots_api.py.
 *
 * Lets the whole PWA run with VITE_USE_MOCK=true and no backend. Data mirrors
 * the Pilot catalog in the plan (Phase 1) and is deliberately HONEST:
 *  - `momentum-burst` is NOT deployable (fails a validation gate) and renders so.
 *  - `value-quality` has curve:null ("no backtest series yet"), never a fake line.
 */

import { MOCK_MODE } from "./mockMode";
import { ApiError, ForecastBackfillConflictError, JobConflictError, JobsListResponse } from "./types";
import type {
  DiagnosticCard, DiagnosticsIndex, ExperimentCurvePoint, ExperimentDetail, ExperimentRow, ExperimentTrade, ExperimentsSnapshot,
  LabBacktest,
  LabPaperRead,
  LabScoreboardRow, LabScoreboardSection, LabScoreboardSnapshot, TestingHealth,
  M1Block, M1Blinding, RuleStudyPreregistered, RuleStudyQueueRow, RuleStudySlots,
} from "./types"; // FE-2
import type { EntryDecisionComparison, EntryDecisionGroup, EntryDecisionsResponse, RuleStudiesResponse, RuleStudy, RuleStudySampleEta, SampleEtaRow, RuleStudyDetailResponse, RuleStudyEntryRow, RuleStudyPromotionsResponse, RuleStudyRollbackResult, ForwardTestSnapshot, KellyPace, PaperOutcomesSnapshot, StrategyReportCardSnapshot,
  RetrospectiveTradeRecord,
  BatchRetrospectiveInsightsResponse,
  BridgeReliabilityResponse,
  AgenticDiscovery,
  AgenticApprovals,
  ReadinessResponse,
  VarEsResponse,
  PitCoverageResponse,
  PitAuditMode,
  PitAuditResponse,
  AgenticHoldingsResponse,
  DataAccountSnapshot,
  AgenticStatus,
  AgentLoopStatus,
  AiChartResponse,
  AiCommentaryResponse,
  AiModelsResponse,
  AiResearchResponse,
  AlertsFeed,
  AutomationSchedule,
  AutomationStatus,
  BrinsonFachlerResult,
  BrinsonFachlerRow,
  BrinsonFachlerSectorDetail,
  CommandManifest,
  CoverageStatus,
  DiscoveryAutoWatch,
  DiscoveryCandidate,
  ExecutionQueue,
  ExecutionQueueParams,
  ScanConfig,
  ScanConfigRequest,
  ScanConfigResult,
  WatchResult,
  BrokerageConnectRequest,
  BrokerageDisconnectResult,
  BrokerageLoginCancelResult,
  BrokerageLoginJob,
  BrokerageLoginPhase,
  BrokerageRefreshResult,
  BrokerageStatus,
  AdviceAction,
  AdviceActionRecord,
  AdviceHorizonScore,
  AdviceScorecard,
  CalibrationSummary,
  CircuitBreakerSummary,
  CircuitBreakerTrip,
  ControlStatus,
  CronStatus,
  CorrelationCluster,
  DecisionCreateRequest,
  DecisionCreateResult,
  DecisionEntry,
  EdgeByStrategy,
  EquityDrawdownCurve,
  EquityDrawdownPoint,
  ExplainTickerResponse,
  FactorExposure,
  ForecastSkill,
  ForecastBackfillSummary,
  ForecastBackfillJob,
  ForecastBackfillPhase,
  ForecastSkillBySymbol,
  ForecastSkillSymbolRow,
  LatencyHeatmap,
  LatencySample,
  Headline,
  PboBasis,
  Holding,
  IntervalUpdateResult,
  ExecutionModeUpdateRequest,
  ExecutionModeUpdateResult,
  JobRecord,
  KillSwitchActionResult,
  LlmCapabilityRow,
  LlmProviderName,
  LlmProviderTelemetry,
  LlmSettingUpdateResult,
  LlmStatus,
  LogAggregation,
  LogAggregationEntry,
  MacroGateUpdateResult,
  ModelRow,
  ObservabilitySummary,
  PerfRange,
  PerformanceResponse,
  PilotDetail,
  PilotSimulationRequest,
  PilotSimulationResult,
  PilotSummary,
  PilotTrade,
  NewsCoverage,
  Portfolio,
  PortfolioAttribution,
  PortfolioForecastSkill,
  PortfolioHeatMetric,
  PortfolioRiskMetrics,
  RadarFeedResponse,
  RealizedPerformance,
  TradeHistoryPage,
  RegimeOverlay,
  RestartDaemonResult,
  RiskGateBlockEntry,
  RiskGateBlockLog,
  RlhfProposal,
  RlhfKpis,
  RlhfSummary,
  RlhfReviewSubmitRequest,
  RlhfReviewSubmitResult,
  RlhfSftExportResult,
  RealizedTrade,
  MetaLabelBin,
  MetaLabelDistribution,
  RollingBeta,
  RunRecord,
  SectorSelectionRow,
  SectorSelectionView,
  SectorSlice,
  StrategyHealthGate,
  StrategyHealthRow,
  StrategyHealthTrendPoint,
  GravityAuditStatus,
  StrategyMatrix,
  DynamicWeights,
  DynamicWeightsModule,
  StrategyModulesUpdate,
  StrategyModulesUpdateResult,
  SystemTelemetry,
  ValidationTrendSnapshot,
  TunableField,
  TunableFieldType,
  TunableLiveness,
  TunablesResponse,
  TunablesUpdateResult,
  SettingsReferenceResponse,
  SettingsReferenceField,
  AppliesState,
  AppliesSummary,
  SettingsConfirmMap,
  SymbolDetail,
  SymbolCompareRow,
  SymbolCompareResponse,
  UniverseResponse,
  SymbolSearchResponse,
  ScreenerFilters,
  ScreenerResult,
  ScreenerResultsResponse,
  ScreenerFilterOptions,
  SymbolBackfillResult,
  SyncReportResponse,
  TrendsAsvi,
  TrendsBatch,
  TrendsConfig,
  TrendsPoint,
  TrendsRawWindow,
  TrendsRescaledWindow,
  TrendsSeam,
  TrendsSviResponse,
  TrendsTermRow,
  TrendsTermsResponse,
  SyncReportSymbol,
  SymbolReincludeResult,
  RecommendationsResponse,
  Recommendation,
  UniverseListResponse,
  UniverseSymbol,
  Thresholds,
  SymbolHeldBy,
  TriggerRunResult,
  Bar,
  Fundamentals,
  MacroHistorySeries,
  MacroSnapshot,
  QuotesResponse,
  SignalBreakdown,
  SignalImportance,
  SignalImportanceRow,
  SignalModuleScore,
  ForecastsView,
  ForecastSummary,
  ForecastRow,
  ForecastHorizonCell,
  ForecastImpact,
  ForecastSummaryHorizon,
  ForecastSkillRow,
  ForecastGateSettings,
  SentimentDynamics,
  SentimentHistory,
  SizingCapAuditTrail,
  SizingCapEvent,
  HeartbeatSummary,
  StrategyPnlSummary,
  EquityCurveResponse,
  AiDisagreementsResponse,
  ReportFile,
  ReportManifest,
  ReportContent,
  DeadLetterQueueEntry,
  DeadLetterQueue,
  DeadLetterRetryResult,
  PromptListResponse,
  PromptEntry,
  PromptBody,
  PromptPinRequest,
  PromptPinResult,
  DataSyncResult,
  ProviderStatus,
  PaperBrokerAccount,
  PaperLedger,
  PaperExtQuote,
  PaperSession,
  PaperSessionSource,
  PaperSessionStatus,
  PaperBrokerPosition,
  PaperBrokerOrder,
  PaperBrokerClosedTrade,
  LiveTradeProposal,
  EquityOrderRequest,
  EquityOrderResult,
  DigestPayload,
  OrderBookLadderResponse,
} from "./types";

const SECTORS = [
  "Technology",
  "Financials",
  "Healthcare",
  "Consumer Disc.",
  "Energy",
  "Industrials",
  "Communication",
  "Utilities",
];

const NAMES: Record<string, string> = {
  AAPL: "Apple",
  MSFT: "Microsoft",
  NVDA: "NVIDIA",
  GOOGL: "Alphabet",
  AMZN: "Amazon",
  META: "Meta Platforms",
  JPM: "JPMorgan Chase",
  V: "Visa",
  UNH: "UnitedHealth",
  XOM: "Exxon Mobil",
  CAT: "Caterpillar",
  HD: "Home Depot",
  COST: "Costco",
  PG: "Procter & Gamble",
  DUK: "Duke Energy",
  T: "AT&T",
  MRK: "Merck",
  CVX: "Chevron",
  LMT: "Lockheed Martin",
  ADBE: "Adobe",
};

const SECTOR_OF: Record<string, string> = {
  AAPL: "Technology",
  MSFT: "Technology",
  NVDA: "Technology",
  ADBE: "Technology",
  GOOGL: "Communication",
  META: "Communication",
  T: "Communication",
  AMZN: "Consumer Disc.",
  HD: "Consumer Disc.",
  COST: "Consumer Disc.",
  JPM: "Financials",
  V: "Financials",
  UNH: "Healthcare",
  MRK: "Healthcare",
  XOM: "Energy",
  CVX: "Energy",
  CAT: "Industrials",
  LMT: "Industrials",
  PG: "Consumer Disc.",
  DUK: "Utilities",
};

// Dated FMP sector P/E + 1-day-change snapshot fixture, keyed by the same
// sector names as SECTOR_OF -- mirrors data/historical_store.py's
// get_sector_snapshots() shape (fraction change_pct, not a percent number).
// "Utilities" is deliberately OMITTED so DUK exercises the honest "sector
// has no snapshot" null branch, matching this fixture's existing convention
// of using DUK for other honest-null cases (see getSymbolsCompare below).
const SECTOR_SNAPSHOT: Record<string, { pe: number; change_pct: number }> = {
  Technology: { pe: 31.4, change_pct: 0.0087 },
  Communication: { pe: 22.1, change_pct: -0.0032 },
  "Consumer Disc.": { pe: 26.8, change_pct: 0.0015 },
  Financials: { pe: 14.9, change_pct: 0.0041 },
  Healthcare: { pe: 19.3, change_pct: -0.0011 },
  Energy: { pe: 11.6, change_pct: -0.0128 },
  Industrials: { pe: 20.5, change_pct: 0.0023 },
};

// `pboBasis` mirrors validation/pbo_basis.py: a measured PBO is "cpcv", no
// backtest at all is null, and a one-trial adapter is "single_trial" with the
// documented PBO 0.0 / DSR 1.0 convention (macd-trend below) -- the honest
// "passes the gate but is not a measurement" shape the screens must label.
function h(
  sharpe: number | null,
  dsr: number | null,
  pbo: number | null,
  dd: number | null,
  deployable: boolean,
  stress = true,
  pboBasis: PboBasis | null = pbo == null ? null : "cpcv",
): Headline {
  return {
    sharpe,
    dsr,
    pbo,
    pbo_basis: pboBasis,
    max_drawdown: dd,
    deployable,
    stress_gate_passed: stress,
  };
}

function holdings(
  symbols: [string, number, number, (number | null)?][], // [symbol, weight(raw), score, meta_label_composite_override?]
): Holding[] {
  const total = symbols.reduce((s, [, w]) => s + w, 0);

  // Deterministic BUY/HOLD split: the top 1-2 scored holdings in this
  // Pilot's list are the "BUY" conviction picks, everything else "HOLD" --
  // no Math.random() so mock data is stable across renders/reloads.
  const byScoreDesc = [...symbols].sort((a, b) => b[2] - a[2]);
  const buyCount = Math.min(2, byScoreDesc.length);
  const buySymbols = new Set(
    byScoreDesc.slice(0, buyCount).map(([symbol]) => symbol),
  );
  const maxScore = byScoreDesc[0]?.[2] ?? 0;
  const minScore = byScoreDesc[byScoreDesc.length - 1]?.[2] ?? 0;
  const scoreSpread = maxScore - minScore || 1;

  return symbols.map(([symbol, w, score, metaOverride]) => {
    const price = +(50 + Math.random() * 400).toFixed(2);
    const isBuy = buySymbols.has(symbol);
    // Normalize this holding's score within its Pilot's own score range,
    // then map onto a conviction band: BUY picks sit higher (0.75-0.90),
    // the rest lower (0.50-0.65) -- higher score => more conviction.
    const normalized = (score - minScore) / scoreSpread;
    const conviction = isBuy
      ? +(0.75 + normalized * 0.15).toFixed(2)
      : +(0.5 + normalized * 0.15).toFixed(2);
    // Deterministic meta-label composite default, mirroring conviction's
    // normalized-score derivation -- no Math.random(). `metaOverride ===
    // undefined` means the tuple omitted the 4th slot (use the derived
    // default); an explicit `null` override (trend-following's LMT) is
    // passed through unchanged to exercise the honest "not computed" render
    // path -- never fabricate a value where the real API would say null.
    const metaLabelComposite =
      metaOverride !== undefined
        ? metaOverride
        : +(0.55 + normalized * 0.35).toFixed(3);

    const buyLow = price * 0.94;
    const buyHigh = price * 0.98;
    const sellLow = price * 1.05;
    const sellHigh = price * 1.15;
    const stop = price * 0.9;

    return {
      symbol,
      name: NAMES[symbol] ?? symbol,
      sector: SECTOR_OF[symbol] ?? "Other",
      weight: +(w / total).toFixed(4),
      score,
      price,
      action: isBuy ? "BUY" : "HOLD",
      buy_range: `Buy Zone: $${buyLow.toFixed(2)} - $${buyHigh.toFixed(2)}`,
      sell_range: `Sell Zone: $${sellLow.toFixed(2)} - $${sellHigh.toFixed(2)} | Stop @ $${stop.toFixed(2)}`,
      conviction,
      meta_label_composite: metaLabelComposite,
    };
  });
}

function sectorAlloc(hs: Holding[]): SectorSlice[] {
  const m = new Map<string, number>();
  for (const x of hs) m.set(x.sector, (m.get(x.sector) ?? 0) + x.weight);
  return [...m.entries()]
    .map(([sector, weight]) => ({ sector, weight: +weight.toFixed(4) }))
    .sort((a, b) => b.weight - a.weight);
}

/** Pilots whose mock trade trail is empty: the honest "no holdings change in
 *  the 30-day snapshot window" case (the backend returns `[]` for it, and
 *  for fewer than two snapshots). */
export const MOCK_PILOTS_WITHOUT_TRADES: ReadonlySet<string> = new Set(["deep-value"]);

/** Pilots whose mock trail is empty because the history is too thin to diff
 *  (the backend's `recent_trades_reason` case, `pilots/scoring.py::pilot_trades_status`):
 *  `[]` from GET /pilots/{id}/trades, and a reason on GET /pilots/{id}. */
export const MOCK_PILOTS_THIN_TRADE_HISTORY: ReadonlySet<string> = new Set(["value-quality"]);

/** GET /pilots/{id}'s `recent_trades_reason`, worded as the backend words it.
 *  `null` = two or more snapshots were read (an empty trail is "no changes"). */
export function mockPilotTradesReason(id: string): string | null {
  return MOCK_PILOTS_THIN_TRADE_HISTORY.has(id)
    ? "Only 1 readable snapshot(s) in the last 30 days; the trail needs two to compare."
    : null;
}

/**
 * GET /pilots/{id}/trades — the model-portfolio change trail, built the way
 * `pilots/scoring.py::pilot_trades` shapes it: events dated by the later of
 * two consecutive daily snapshots inside a 30-day window, MOST RECENT LAST,
 * `weight_delta` rounded to 6 dp, no `sector` field (the backend never sends
 * one). GET /pilots/{id}'s `recent_trades` is the last 10 of this list.
 */
export function mockPilotTrades(id: string): PilotTrade[] {
  const p = findPilot(id);
  if (
    !p ||
    MOCK_PILOTS_WITHOUT_TRADES.has(id) ||
    MOCK_PILOTS_THIN_TRADE_HISTORY.has(id) ||
    p.holdings.length === 0
  )
    return [];
  const sides = ["ENTER", "REWEIGHT", "EXIT", "REWEIGHT"] as const;
  const out: PilotTrade[] = [];
  const day = 86_400_000;
  // Snapshot timestamps (UTC, the pipeline's morning cycle) 2 days apart,
  // oldest first, covering ~28 days of the 30-day window.
  const today = new Date();
  today.setUTCHours(13, 30, 0, 0);
  const n = Math.min(14, p.holdings.length * 3);
  for (let i = 0; i < n; i++) {
    const holding = p.holdings[i % p.holdings.length];
    const side = sides[i % sides.length];
    const ts = new Date(today.getTime() - (n - 1 - i) * 2 * day);
    const delta =
      side === "EXIT"
        ? -holding.weight
        : side === "ENTER"
          ? holding.weight
          : holding.weight * (i % 3 === 0 ? 0.35 : -0.2);
    out.push({
      date: ts.toISOString().replace(/\.\d{3}Z$/, "Z"),
      symbol: holding.symbol,
      side,
      weight_delta: +delta.toFixed(6),
    });
  }
  return out;
}

// ---- Pilot catalog (mirrors pilots/catalog.py) ----
interface MockPilot {
  summary: PilotSummary;
  holdings: Holding[];
  hasCurve: boolean;
  curveDrift: number; // per-year drift for synthetic mock curve
  curveVol: number;
  // Whether a SEPARATE SPY (broad-market) macro overlay is available. false
  // models the honest "underlying already IS SPY → redundant → null" case.
  macroBenchmark: boolean;
}

const RAW: Array<{
  id: string;
  name: string;
  category: PilotSummary["category"];
  description: string;
  headline: Headline;
  long_only: boolean;
  hasCurve: boolean;
  drift: number;
  vol: number;
  syms: [string, number, number, (number | null)?][];
  // Optional; defaults to true (a distinct SPY macro overlay is available).
  // Set false to model the honest redundancy case (underlying already IS SPY).
  macroBenchmark?: boolean;
}> = [
  {
    id: "trend-following",
    name: "Trend Follower",
    category: "Momentum",
    description:
      "Rides sustained multi-month price trends across large caps. Time-series momentum (Moskowitz/Ooi/Pedersen) — buys strength, cuts weakness.",
    headline: h(1.12, 0.972, 0.31, 0.19, true),
    long_only: false,
    hasCurve: true,
    drift: 0.14,
    vol: 0.13,
    syms: [
      ["NVDA", 30, 0.82],
      ["MSFT", 24, 0.61],
      ["AAPL", 20, 0.48],
      ["CAT", 14, 0.4],
      // Explicit null exercises the honest "not computed this cycle" render
      // path for meta_label_composite (never fabricate a fallback value).
      ["LMT", 12, 0.33, null],
    ],
  },
  {
    id: "dip-buyer",
    name: "Dip Buyer",
    category: "Mean Reversion",
    description:
      "Connors-style RSI(2) mean reversion, long-only above the 200-day line. Buys short-term oversold dips in uptrending names; regime-gated off in stress.",
    headline: h(0.83, 0.961, 0.38, 0.14, true),
    long_only: true,
    hasCurve: true,
    drift: 0.09,
    vol: 0.1,
    syms: [
      ["COST", 26, 0.7],
      ["HD", 22, 0.55],
      ["V", 20, 0.5],
      ["PG", 18, 0.42],
      ["UNH", 14, 0.36],
    ],
  },
  {
    id: "multifactor",
    name: "Multifactor",
    category: "Factor",
    description:
      "Fama-French-style multifactor tilt — Value, Quality, Low-Vol and Size, cross-sectionally z-scored. Diversified, low-turnover core sleeve.",
    headline: h(0.94, 0.958, 0.34, 0.16, true),
    long_only: true,
    hasCurve: true,
    drift: 0.11,
    vol: 0.11,
    syms: [
      ["JPM", 18, 0.44],
      ["MRK", 16, 0.41],
      ["XOM", 15, 0.39],
      ["DUK", 14, 0.35],
      ["V", 13, 0.33],
      ["CVX", 12, 0.31],
      ["UNH", 12, 0.3],
    ],
  },
  {
    id: "macd-trend",
    name: "MACD Momentum",
    category: "Momentum",
    description:
      "MACD + Aroon trend confirmation with a chop filter to suppress false crossovers. Medium-horizon momentum with a volatility-aware corridor.",
    // Single-trial adapter: PBO 0.0 / DSR 1.0 are conventions, not measurements.
    headline: h(1.01, 1.0, 0.0, 0.21, true, true, "single_trial"),
    long_only: false,
    hasCurve: true,
    drift: 0.12,
    vol: 0.14,
    // This Pilot's validation underlying IS SPY (single-name adapter), so a
    // separate SPY macro overlay would just duplicate the benchmark -> null
    // (honest redundancy case, mirrors the harness's []-persist rule).
    macroBenchmark: false,
    syms: [
      ["NVDA", 28, 0.78],
      ["META", 22, 0.6],
      ["AMZN", 20, 0.52],
      ["ADBE", 16, 0.44],
      ["GOOGL", 14, 0.4],
    ],
  },
  {
    id: "cross-sectional-momentum",
    name: "Momentum Leaders",
    category: "Momentum",
    description:
      "Jegadeesh-Titman cross-sectional momentum (12-1m). Ranks the universe and holds the top decile of relative strength, rebalanced monthly.",
    headline: h(1.05, 0.969, 0.33, 0.23, true),
    long_only: false,
    hasCurve: true,
    drift: 0.13,
    vol: 0.15,
    syms: [
      ["NVDA", 26, 0.8],
      ["MSFT", 20, 0.58],
      ["META", 18, 0.5],
      ["AAPL", 16, 0.44],
      ["COST", 12, 0.36],
      ["V", 8, 0.3],
    ],
  },
  {
    id: "balanced-blend",
    name: "Balanced Blend",
    category: "Blend",
    description:
      "The full Stockpy signal ensemble at production weights — momentum, trend, factor and mean-reversion combined. The all-weather default Pilot.",
    // Ensemble of every module — no single validated backtest honestly represents
    // it, so validation_strategy_id=None -> curve:null (mirrors pilots/catalog.py).
    headline: h(null, null, null, null, false, false),
    long_only: false,
    hasCurve: false,
    drift: 0,
    vol: 0,
    syms: [
      ["MSFT", 16, 0.6],
      ["NVDA", 15, 0.72],
      ["V", 13, 0.42],
      ["UNH", 12, 0.4],
      ["COST", 12, 0.44],
      ["JPM", 11, 0.38],
      ["HD", 11, 0.36],
      ["MRK", 10, 0.34],
    ],
  },
  {
    id: "value-quality",
    name: "Value + Quality",
    category: "Factor",
    description:
      "Concentrated Value and Quality tilt (cheap, profitable, well-capitalized). Backtest series pending point-in-time fundamentals — metrics shown honestly.",
    headline: h(null, null, null, null, false, false),
    long_only: true,
    hasCurve: false, // curve:null — no fabricated line
    drift: 0,
    vol: 0,
    syms: [
      ["JPM", 22, 0.5],
      ["CVX", 20, 0.46],
      ["MRK", 18, 0.44],
      ["PG", 16, 0.4],
      ["XOM", 14, 0.38],
      ["DUK", 10, 0.32],
    ],
  },
  {
    id: "dividend-income",
    name: "Dividend Income",
    category: "Factor",
    description:
      "Tilts toward durable dividend payers with healthy, well-covered yields — an income-oriented quality screen. Backtest pending point-in-time fundamentals.",
    headline: h(null, null, null, null, false, false),
    long_only: true,
    hasCurve: false,
    drift: 0,
    vol: 0,
    syms: [
      ["PG", 24, 0.5],
      ["DUK", 22, 0.46],
      ["T", 20, 0.42],
      ["XOM", 18, 0.38],
      ["MRK", 16, 0.34],
    ],
  },
  {
    id: "deep-value",
    name: "Deep Value",
    category: "Factor",
    description:
      "Screens for stocks trading cheap versus their Graham intrinsic value. Backtest pending point-in-time fundamentals — metrics shown honestly.",
    headline: h(null, null, null, null, false, false),
    long_only: true,
    hasCurve: false,
    drift: 0,
    vol: 0,
    syms: [
      ["JPM", 24, 0.5],
      ["CVX", 22, 0.46],
      ["XOM", 20, 0.42],
      ["T", 18, 0.36],
      ["DUK", 16, 0.3],
    ],
  },
  {
    id: "regime-navigator",
    name: "Regime Navigator",
    category: "Macro",
    description:
      "Top-down macro regime read — leans defensive in Recession/Credit-Event regimes and rotates toward risk-on sectors when the systemic backdrop clears.",
    headline: h(null, null, null, null, false, false),
    long_only: false,
    hasCurve: false,
    drift: 0,
    vol: 0,
    syms: [
      ["DUK", 24, 0.44],
      ["PG", 22, 0.4],
      ["LMT", 20, 0.38],
      ["UNH", 18, 0.34],
      ["XOM", 16, 0.3],
    ],
  },
  {
    id: "edge-garch",
    name: "Edge & Volatility",
    category: "Factor",
    description:
      "Per-symbol statistical edge ratio combined with a GARCH tail-risk volatility veto — rewards names with a favorable historical risk/reward profile, penalized in high-volatility regimes.",
    headline: h(0.88, 0.961, 0.35, 0.12, true),
    long_only: false,
    hasCurve: true,
    drift: 0.1,
    vol: 0.09,
    // Validation underlying IS SPY (single-name adapter) -> SPY macro overlay
    // duplicates the benchmark -> null (honest redundancy case).
    macroBenchmark: false,
    syms: [
      ["MSFT", 24, 0.55],
      ["AAPL", 22, 0.5],
      ["V", 20, 0.44],
      ["PG", 18, 0.38],
      ["COST", 16, 0.34],
    ],
  },
  {
    id: "rsi-reversal",
    name: "RSI Reversal",
    category: "Mean Reversion",
    description:
      "Fades short-term extremes with the classic RSI(14) rule — buys oversold washouts and trims overbought spikes back toward the mean.",
    headline: h(0.62, 0.951, 0.41, 0.17, true),
    long_only: false,
    hasCurve: true,
    drift: 0.06,
    vol: 0.12,
    macroBenchmark: false,
    syms: [
      ["HD", 24, 0.48],
      ["COST", 22, 0.44],
      ["V", 20, 0.4],
      ["UNH", 18, 0.36],
      ["AMZN", 16, 0.32],
    ],
  },
  {
    id: "relative-strength",
    name: "Relative Strength",
    category: "Momentum",
    description:
      "Favors the names outrunning the S&P 500 — a relative-strength tilt that holds the market's leaders and sidesteps the laggards.",
    headline: h(0.79, 0.957, 0.36, 0.22, true),
    long_only: false,
    hasCurve: true,
    drift: 0.12,
    vol: 0.14,
    syms: [
      ["NVDA", 26, 0.8],
      ["MSFT", 22, 0.58],
      ["META", 18, 0.5],
      ["AAPL", 16, 0.44],
      ["AMZN", 12, 0.36],
      ["GOOGL", 8, 0.3],
    ],
  },
  {
    id: "news-catalyst",
    name: "News Catalyst",
    category: "Sentiment",
    description:
      "Reacts to fresh headline sentiment and earnings catalysts, dampening signals around scheduled events where the reaction is unpredictable.",
    headline: h(null, null, null, null, false, false),
    long_only: false,
    hasCurve: false,
    drift: 0,
    vol: 0,
    syms: [
      ["NVDA", 26, 0.6],
      ["META", 22, 0.5],
      ["AMZN", 20, 0.44],
      ["AAPL", 18, 0.4],
      ["ADBE", 14, 0.34],
    ],
  },
  {
    id: "forecast-aligned",
    name: "Forecast Aligned",
    category: "Forecast",
    description:
      "Tilts toward names whose projected multi-horizon forecast points to meaningful upside, and away from those forecast to decline.",
    headline: h(null, null, null, null, false, false),
    long_only: false,
    hasCurve: false,
    drift: 0,
    vol: 0,
    syms: [
      ["MSFT", 24, 0.55],
      ["NVDA", 22, 0.62],
      ["GOOGL", 20, 0.44],
      ["V", 18, 0.4],
      ["UNH", 16, 0.34],
    ],
  },
  {
    id: "risk-adjusted",
    name: "Risk-Adjusted",
    category: "Risk",
    description:
      "Rewards durable risk-adjusted performance — favoring high-Sortino names while penalizing deep, painful drawdowns.",
    headline: h(0.71, 0.953, 0.39, 0.11, true),
    long_only: false,
    hasCurve: true,
    drift: 0.08,
    vol: 0.08,
    macroBenchmark: false,
    syms: [
      ["PG", 24, 0.46],
      ["COST", 22, 0.44],
      ["V", 20, 0.4],
      ["UNH", 18, 0.36],
      ["MRK", 16, 0.32],
    ],
  },
  {
    id: "momentum-burst",
    name: "Momentum Burst",
    category: "Momentum",
    description:
      "High-turnover short-horizon momentum. Fails the overfitting gate (PBO high, DSR below threshold) — shown as NOT deployable. Educational example of an honest fail.",
    headline: h(0.41, 0.72, 0.63, 0.34, false, true),
    long_only: false,
    hasCurve: true,
    drift: 0.05,
    vol: 0.26,
    syms: [
      ["NVDA", 34, 0.7],
      ["META", 26, 0.55],
      ["AMZN", 22, 0.48],
      ["ADBE", 18, 0.4],
    ],
  },
];

const CATALOG: MockPilot[] = RAW.map((r) => {
  const hs = holdings(r.syms);
  const summary: PilotSummary = {
    id: r.id,
    name: r.name,
    category: r.category,
    description: r.description,
    headline: r.headline,
    holdings_count: hs.length,
    top_holdings: hs.slice(0, 3),
    long_only: r.long_only,
  };
  return {
    summary,
    holdings: hs,
    hasCurve: r.hasCurve,
    curveDrift: r.drift,
    curveVol: r.vol,
    macroBenchmark: r.macroBenchmark ?? true,
  };
});

function findPilot(id: string): MockPilot | undefined {
  return CATALOG.find((p) => p.summary.id === id);
}

/**
 * GET /pilots/{id}'s `news_coverage` — realistic non-null coverage only for
 * the one Pilot whose strategy actually weights `news_catalyst`
 * ("news-catalyst"); `null` for every other Pilot, matching the real
 * backend's generic, not-special-cased treatment (a Pilot whose strategy
 * doesn't use the news-catalyst signal genuinely has no coverage to report).
 */
function newsCoverageFor(id: string): NewsCoverage | null {
  if (id !== "news-catalyst") return null;
  return {
    archived_score_count: 47,
    headline_volume_7d: 9,
    universe_score_distribution: {
      positive: 0.41,
      neutral: 0.38,
      negative: 0.21,
    },
  };
}

const RANGE_DAYS: Record<PerfRange, number> = {
  "1W": 7,
  "1M": 30,
  "3M": 91,
  "6M": 182,
  "1Y": 365,
  "2Y": 730,
};

// Deterministic pseudo-random for reproducible mock curves.
function seeded(seed: number): () => number {
  let s = seed % 2147483647;
  if (s <= 0) s += 2147483646;
  return () => {
    s = (s * 16807) % 2147483647;
    return (s - 1) / 2147483646;
  };
}

// Symbol Screener fixture universe -- small, deterministic, NOT the tracked
// pipeline universe (this is the whole point: browse/filter/trade symbols
// independent of it). Mirrors data.fmp_screener's reshaped field names
// exactly (snake_case, matching ScreenerResult). One row ("DELISTEDCO") is
// deliberately isActivelyTrading:false to exercise that filter; two rows
// ("NODIVCO", "QQQ") deliberately carry null fields -- never an
// all-populated happy-path-only fixture.
const SCREENER_UNIVERSE: ScreenerResult[] = [
  { symbol: "AAPL", company_name: "Apple Inc.", sector: "Technology", industry: "Consumer Electronics", market_cap: 3_400_000_000_000, price: 227.5, beta: 1.09, last_annual_dividend: 1.0, volume: 54_000_000, exchange: "NASDAQ", exchange_short_name: "NASDAQ", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "MSFT", company_name: "Microsoft Corporation", sector: "Technology", industry: "Software - Infrastructure", market_cap: 3_100_000_000_000, price: 415.2, beta: 0.9, last_annual_dividend: 3.0, volume: 20_000_000, exchange: "NASDAQ", exchange_short_name: "NASDAQ", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "NVDA", company_name: "NVIDIA Corporation", sector: "Technology", industry: "Semiconductors", market_cap: 2_900_000_000_000, price: 118.1, beta: 1.68, last_annual_dividend: 0.04, volume: 250_000_000, exchange: "NASDAQ", exchange_short_name: "NASDAQ", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "JNJ", company_name: "Johnson & Johnson", sector: "Healthcare", industry: "Drug Manufacturers - General", market_cap: 380_000_000_000, price: 158.4, beta: 0.5, last_annual_dividend: 4.8, volume: 6_500_000, exchange: "NYSE", exchange_short_name: "NYSE", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "UNH", company_name: "UnitedHealth Group Inc.", sector: "Healthcare", industry: "Healthcare Plans", market_cap: 460_000_000_000, price: 505.3, beta: 0.6, last_annual_dividend: 8.4, volume: 3_100_000, exchange: "NYSE", exchange_short_name: "NYSE", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "JPM", company_name: "JPMorgan Chase & Co.", sector: "Financial Services", industry: "Banks - Diversified", market_cap: 620_000_000_000, price: 215.6, beta: 1.1, last_annual_dividend: 4.6, volume: 8_200_000, exchange: "NYSE", exchange_short_name: "NYSE", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "XOM", company_name: "Exxon Mobil Corporation", sector: "Energy", industry: "Oil & Gas Integrated", market_cap: 490_000_000_000, price: 112.8, beta: 0.85, last_annual_dividend: 3.8, volume: 15_000_000, exchange: "NYSE", exchange_short_name: "NYSE", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "KO", company_name: "The Coca-Cola Company", sector: "Consumer Defensive", industry: "Beverages - Non-Alcoholic", market_cap: 280_000_000_000, price: 65.2, beta: 0.55, last_annual_dividend: 1.94, volume: 12_000_000, exchange: "NYSE", exchange_short_name: "NYSE", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "NODIVCO", company_name: "NoDiv Growth Corp.", sector: "Technology", industry: "Software - Application", market_cap: 8_500_000_000, price: 42.1, beta: 1.9, last_annual_dividend: null, volume: 2_100_000, exchange: "NASDAQ", exchange_short_name: "NASDAQ", country: "US", is_etf: false, is_fund: false, is_actively_trading: true },
  { symbol: "DELISTEDCO", company_name: "Formerly Traded Inc.", sector: "Technology", industry: "Software - Infrastructure", market_cap: 1_200_000_000, price: 3.1, beta: 2.4, last_annual_dividend: null, volume: 0, exchange: "OTC", exchange_short_name: "OTC", country: "US", is_etf: false, is_fund: false, is_actively_trading: false },
  { symbol: "QQQ", company_name: "Invesco QQQ Trust", sector: null, industry: null, market_cap: null, price: 505.6, beta: 1.15, last_annual_dividend: 2.5, volume: 40_000_000, exchange: "NASDAQ", exchange_short_name: "NASDAQ", country: "US", is_etf: true, is_fund: false, is_actively_trading: true },
];

function matchesScreenerFilters(row: ScreenerResult, f: ScreenerFilters): boolean {
  if (f.sector && row.sector !== f.sector) return false;
  if (f.industry && row.industry !== f.industry) return false;
  if (f.marketCapMoreThan != null && (row.market_cap == null || row.market_cap < f.marketCapMoreThan)) return false;
  if (f.marketCapLowerThan != null && (row.market_cap == null || row.market_cap > f.marketCapLowerThan)) return false;
  if (f.priceMoreThan != null && (row.price == null || row.price < f.priceMoreThan)) return false;
  if (f.priceLowerThan != null && (row.price == null || row.price > f.priceLowerThan)) return false;
  if (f.betaMoreThan != null && (row.beta == null || row.beta < f.betaMoreThan)) return false;
  if (f.betaLowerThan != null && (row.beta == null || row.beta > f.betaLowerThan)) return false;
  if (f.dividendMoreThan != null && (row.last_annual_dividend == null || row.last_annual_dividend < f.dividendMoreThan)) return false;
  if (f.dividendLowerThan != null && (row.last_annual_dividend == null || row.last_annual_dividend > f.dividendLowerThan)) return false;
  if (f.volumeMoreThan != null && (row.volume == null || row.volume < f.volumeMoreThan)) return false;
  if (f.exchange && row.exchange !== f.exchange) return false;
  if (f.country && row.country !== f.country) return false;
  if (f.isActivelyTrading != null && row.is_actively_trading !== f.isActivelyTrading) return false;
  if (f.excludeFunds && (row.is_etf || row.is_fund)) return false;
  return true;
}

function synthCurve(
  id: string,
  range: PerfRange,
  drift: number,
  vol: number,
  base = 100,
) {
  const days = RANGE_DAYS[range];
  const step = days > 200 ? Math.ceil(days / 120) : 1;
  const rng = seeded([...id].reduce((a, c) => a + c.charCodeAt(0), 0) + days);
  const dailyDrift = drift / 252;
  const dailyVol = vol / Math.sqrt(252);
  let v = base;
  const out: { date: string; value: number }[] = [];
  const now = Date.now();
  for (let i = days; i >= 0; i -= step) {
    const shock = (rng() - 0.5) * 2 * dailyVol * step;
    v = v * (1 + dailyDrift * step + shock);
    out.push({
      date: new Date(now - i * 86400000).toISOString().slice(0, 10),
      value: +v.toFixed(2),
    });
  }
  return out;
}

// ---- Portfolio fixture ----
const PORTFOLIO: Portfolio = {
  total_equity: 48213.55,
  buying_power: 6120.4,
  total_unrealized_pl: 3182.19,
  unrealized_pl_missing_count: 0,
  total_dividends: 412.66,
  position_count: 6,
  source: "cache",
  fetched_at: new Date(Date.now() - 3600_000).toISOString(),
  is_stale: false,
  age_hours: 1,
  positions: [
    pos("AAPL", 40, 168.2, 214.9),
    pos("MSFT", 18, 372.5, 431.2),
    pos("NVDA", 22, 88.4, 132.6),
    pos("V", 30, 241.1, 279.8),
    pos("COST", 6, 712.0, 889.4),
    pos("DUK", 55, 96.3, 91.2),
  ],
};

/**
 * A degraded GET /portfolio snapshot: one holding has no live price, so its
 * market value / unrealized P&L are null and -- per the backend contract
 * (pilots/portfolio.py) -- `total_unrealized_pl` is null rather than a partial
 * sum. Exported for the contract test and the screens' degraded rendering.
 */
export const MOCK_PORTFOLIO_UNPRICED: Portfolio = {
  ...PORTFOLIO,
  total_unrealized_pl: null,
  unrealized_pl_missing_count: 1,
  positions: PORTFOLIO.positions.map((p, i) =>
    i === PORTFOLIO.positions.length - 1
      ? { ...p, current_price: null, market_value: null, unrealized_pl: null, unrealized_pl_pct: null }
      : p,
  ),
};

function pos(symbol: string, qty: number, avg: number, price: number) {
  const mv = qty * price;
  const pl = (price - avg) * qty;
  return {
    symbol,
    name: NAMES[symbol] ?? symbol,
    qty,
    avg_cost: avg,
    current_price: price,
    market_value: +mv.toFixed(2),
    unrealized_pl: +pl.toFixed(2),
    unrealized_pl_pct: +((price / avg - 1) * 100).toFixed(2),
  };
}

/**
 * GET /data/account in mock mode: the SAME snapshot GET /portfolio serves,
 * re-shaped as `AccountSnapshot.to_dict()` (positions keyed by symbol, the
 * Robinhood field names, `unrealized_pl_pct` in percent units). Fresh by
 * default, like PORTFOLIO; pass an older `fetchedAt` for the stale case.
 */
export function mockDataAccount(
  fetchedAt: string = PORTFOLIO.fetched_at ?? new Date().toISOString(),
): DataAccountSnapshot {
  const positions: DataAccountSnapshot["positions"] = {};
  for (const p of PORTFOLIO.positions) {
    positions[p.symbol] = {
      symbol: p.symbol,
      quantity: p.qty,
      average_cost: p.avg_cost,
      current_price: p.current_price,
      market_value: p.market_value,
      unrealized_pl: p.unrealized_pl,
      unrealized_pl_pct: p.unrealized_pl_pct,
      dividends_received: null,
      name: p.name ?? p.symbol,
    };
  }
  return {
    positions,
    buying_power: PORTFOLIO.buying_power,
    total_equity: PORTFOLIO.total_equity,
    total_dividends: PORTFOLIO.total_dividends,
    fetched_at: fetchedAt,
  };
}

/** A 31-hour-old snapshot (past the 20 h freshness window the backend's
 *  `AccountSnapshot.is_stale()` uses) whose NaN price was cleaned to null by
 *  the Data API. Exported for the stale-strip tests. */
export const MOCK_DATA_ACCOUNT_STALE: DataAccountSnapshot = (() => {
  const snap = mockDataAccount(new Date(Date.now() - 31 * 3600_000).toISOString());
  const duk = snap.positions["DUK"];
  if (duk) snap.positions["DUK"] = { ...duk, current_price: null, market_value: null, unrealized_pl: null, unrealized_pl_pct: null };
  return snap;
})();

// The set of tickers the mock symbol-detail endpoint recognizes: the union of
// every Pilot's holdings and every open portfolio position. A ticker outside
// this set is a legitimate 404 (mirrors the backend, where a symbol absent from
// the persisted snapshot returns _UNKNOWN_SYMBOL_DETAIL).
const SYMBOL_UNIVERSE: Set<string> = new Set<string>([
  ...CATALOG.flatMap((p) => p.holdings.map((x) => x.symbol)),
  ...PORTFOLIO.positions.map((p) => p.symbol),
]);

// ---- Mock configured universe (settings.DEFAULT_TICKERS) --------------------
// A module-level mutable list so getDataUniverse/updateDataUniverse behave like
// a real read-modify-write within a session (and across a test's add→remove
// steps). Seeded with the same defaults settings.py ships.
let MOCK_DATA_UNIVERSE: string[] = ["AAPL", "MSFT", "JNJ", "AGNC"];

/** Exposed for tests: reset the mock universe between cases. */
export function __resetMockDataUniverse() {
  MOCK_DATA_UNIVERSE = ["AAPL", "MSFT", "JNJ", "AGNC"];
}

// Mock stand-in for a `watchlist.txt`/`WATCHLIST` env watchlist -- deliberately
// NARROWER than MOCK_DATA_UNIVERSE so the mock demonstrates, honestly, the
// exact "DEFAULT_TICKERS is configured but is not the effective per-cycle
// universe" case that `docs/known_issues/universe_count_reporting_mismatch.md`
// documents: `data.portfolio_sync.compute_tracked_universe()` uses
// DEFAULT_TICKERS only as a fallback when watchlist/discovery are both empty.
const MOCK_ACTIVE_WATCHLIST: string[] = ["AAPL", "MSFT"];

// ---- Mock symbol-rating state (rating.symbol_rating_store.SymbolRatingStore) ----
// A module-level mutable map — same pattern as MOCK_DATA_UNIVERSE above — so
// reincludeSymbol() behaves like a real read-modify-write within a session:
// calling it clears the symbol's entry, and the next getSyncReport() call
// honestly reflects that (rating_excluded: false, cycles reset to 0) instead
// of a static fixture the UI interaction can never actually change.
// Seeded with a realistic, MOSTLY-un-excluded spread. Only non-held symbols
// can legitimately be excluded (mirrors SymbolRatingStore.get_excluded_symbols'
// "never exclude a held symbol" rule) -- of getSyncReport's two non-held
// fixture rows (T, XOM), only XOM is over the default drop threshold (5); T
// has some bad cycles but not enough yet. Every held symbol (AAPL, MSFT,
// NVDA, ...) deliberately has NO entry here -- undefined, rendered as a dash
// by the UI, not a fabricated 0 -- since most of this codebase's rating
// history in practice belongs to non-held, screened-and-rejected candidates.
let MOCK_RATING_OVERRIDES: Record<
  string,
  { consecutive_bad_cycles: number; excluded: boolean }
> = {
  XOM: { consecutive_bad_cycles: 6, excluded: true },
  T: { consecutive_bad_cycles: 2, excluded: false },
};

/** Exposed for tests: reset the mock rating overrides between cases. */
export function __resetMockRatingOverrides() {
  MOCK_RATING_OVERRIDES = {
    XOM: { consecutive_bad_cycles: 6, excluded: true },
    T: { consecutive_bad_cycles: 2, excluded: false },
  };
}




// A real (if trivial) 1x1 transparent PNG, base64-encoded — stands in for the
// live endpoint's actual rendered chart image so <img src="data:image/png;..."/>
// has something real to decode in the mock, without needing a chart library
// here just to produce fixture bytes.
const MOCK_CHART_PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";

// ---- Local brokerage-connect simulation (localStorage; never stores the
// actual credential strings — only a boolean "connected" marker, matching the
// real backend's honesty posture of never echoing/persisting secrets client-side) ----
const BROKERAGE_KEY = "stockpy.mock.brokerage";

function readBrokerageConnected(): boolean {
  try {
    return localStorage.getItem(BROKERAGE_KEY) === "1";
  } catch {
    return false;
  }
}
function writeBrokerageConnected(connected: boolean) {
  try {
    if (connected) localStorage.setItem(BROKERAGE_KEY, "1");
    else localStorage.removeItem(BROKERAGE_KEY);
  } catch {
    /* ignore quota */
  }
}

// ---- Local login-job simulation (async device-approval push login) --
// mirrors the POST /brokerage/{connect,refresh} -> poll GET
// /brokerage/login/status/{job_id} contract: no synchronous verify, no
// mfa_code, a believable "running through a few phases, then done" lifecycle
// driven purely off elapsed wall-clock time since the job started (works
// the same whether that's real time or vi.useFakeTimers()' fake clock). No
// dedicated UI control for forcing the timeout branch, same "flip it from
// devtools" convention as the other markers in this file:
//   localStorage.setItem("stockpy.mock.brokerage_login_timeout", "1")  // next login job times out instead of succeeding
//   localStorage.removeItem("stockpy.mock.brokerage_login_timeout")   // back to the happy path
const BROKERAGE_LOGIN_TIMEOUT_KEY = "stockpy.mock.brokerage_login_timeout";

function readBrokerageLoginTimeout(): boolean {
  try {
    return localStorage.getItem(BROKERAGE_LOGIN_TIMEOUT_KEY) === "1";
  } catch {
    return false;
  }
}

// Matches the real backend's default login deadline (see the API contract).
const BROKERAGE_LOGIN_DEADLINE_SECONDS = 180;

interface _MockLoginJob {
  mode: "connect" | "refresh";
  startedAt: number; // Date.now() at creation -- elapsed time drives phase/state below
  cancelled: boolean;
  simulateTimeout: boolean;
  // Refresh-only: true when the job started with nothing to refresh (mirrors
  // the honest "no usable .env credentials" failure the old synchronous
  // refreshBrokerage() used to throw for). Connect always has typed
  // credentials by the time the form's submit button is enabled, so this is
  // never set for a "connect" job.
  noCredentials: boolean;
}
let _mockLoginJobSeq = 0;
const _mockLoginJobs: Record<string, _MockLoginJob> = {};

/** Derives the CURRENT `BrokerageLoginJob` status for a tracked job purely
 *  from elapsed time -- no separate "advance the mock forward" call needed,
 *  so a real 2s-interval poll and a test's `vi.advanceTimersByTime` both
 *  just work. */
function _mockLoginJobStatus(
  jobId: string,
  job: _MockLoginJob,
): BrokerageLoginJob {
  const elapsedSeconds = (Date.now() - job.startedAt) / 1000;
  const secondsRemaining = Math.max(
    0,
    Math.round(BROKERAGE_LOGIN_DEADLINE_SECONDS - elapsedSeconds),
  );
  const connected = readBrokerageConnected();

  if (job.cancelled) {
    return {
      job_id: jobId,
      mode: job.mode,
      state: "cancelled",
      phase: "awaiting_approval",
      error_code: "cancelled",
      seconds_remaining: secondsRemaining,
      connected,
      has_account_snapshot: connected,
    };
  }

  if (job.noCredentials) {
    // A believable brief "starting" beat before the honest failure, rather
    // than a same-tick reject -- matches the real async shape (a job that
    // fails is still a job, discovered through a status poll).
    if (elapsedSeconds < 1) {
      return {
        job_id: jobId,
        mode: job.mode,
        state: "running",
        phase: "starting",
        error_code: null,
        seconds_remaining: secondsRemaining,
        connected,
        has_account_snapshot: connected,
      };
    }
    return {
      job_id: jobId,
      mode: job.mode,
      state: "failed",
      phase: "starting",
      error_code: "no_credentials",
      seconds_remaining: secondsRemaining,
      connected,
      has_account_snapshot: connected,
    };
  }

  if (job.simulateTimeout) {
    if (elapsedSeconds >= BROKERAGE_LOGIN_DEADLINE_SECONDS) {
      return {
        job_id: jobId,
        mode: job.mode,
        state: "timeout",
        phase: "awaiting_approval",
        error_code: "timeout",
        seconds_remaining: 0,
        connected,
        has_account_snapshot: connected,
      };
    }
    return {
      job_id: jobId,
      mode: job.mode,
      state: "running",
      phase: "awaiting_approval",
      error_code: null,
      seconds_remaining: secondsRemaining,
      connected,
      has_account_snapshot: connected,
    };
  }

  // Happy path: starting -> authenticating -> awaiting_approval -> verifying
  // -> fetching_snapshot -> fetching_orders -> succeeded. Timed so a
  // 2s-interval poller sees a couple of "running" polls (awaiting_approval)
  // before success, rather than resolving on the very first poll. Only a
  // "refresh" job goes through fetching_orders -- a "connect" job (mode
  // verification only) jumps straight from verifying to done, matching
  // data/robinhood_login_worker.py's real dispatch.
  let phase: BrokerageLoginPhase;
  if (elapsedSeconds < 1) phase = "starting";
  else if (elapsedSeconds < 2) phase = "authenticating";
  else if (elapsedSeconds < 5) phase = "awaiting_approval";
  else if (elapsedSeconds < 6) phase = "verifying";
  else if (job.mode === "refresh" && elapsedSeconds < 7) phase = "fetching_snapshot";
  else if (job.mode === "refresh" && elapsedSeconds < 8) phase = "fetching_orders";
  else phase = "done";

  if (phase !== "done") {
    return {
      job_id: jobId,
      mode: job.mode,
      state: "running",
      phase,
      error_code: null,
      seconds_remaining: secondsRemaining,
      connected,
      has_account_snapshot: connected,
    };
  }

  if (job.mode === "connect") writeBrokerageConnected(true);
  const nowConnected = readBrokerageConnected();
  return {
    job_id: jobId,
    mode: job.mode,
    state: "succeeded",
    phase: "done",
    error_code: null,
    seconds_remaining: secondsRemaining,
    connected: nowConnected,
    has_account_snapshot: true,
  };
}

interface _MockForecastBackfillJob {
  mode: "run";
  startedAt: number; // Date.now() at creation
  cancelled: boolean;
  // Deterministic "fails partway through" trigger -- same "flip it from
  // devtools" convention as BROKERAGE_LOGIN_TIMEOUT_KEY below (there's no
  // magic ticker/theta_c value here since a bad *value* would legitimately
  // belong in a 422 the real backend's own request validation would catch
  // before start_job() ever runs, not a mid-training failure):
  //   localStorage.setItem("stockpy.mock.forecast_backfill_failure", "1")  // next run fails partway through instead of succeeding
  //   localStorage.removeItem("stockpy.mock.forecast_backfill_failure")   // back to the happy path
  simulateFailure: boolean;
  // Deterministic "deadline SIGKILL mid-training" trigger, same convention.
  // Reproduces ml/forecast_backfill_job.py's _enforce_deadline path: a few
  // step-5 combos already trained (real partial_summary.trained/
  // metrics_so_far entries) before the kill, so the honest
  // "partial results were saved" branch of backfillFailureMessage() is
  // reachable by actually running the app, not only through the test suite:
  //   localStorage.setItem("stockpy.mock.forecast_backfill_timeout", "1")  // next run times out with partial results
  //   localStorage.removeItem("stockpy.mock.forecast_backfill_timeout")    // back to the happy path
  simulateTimeout: boolean;
}

const FORECAST_BACKFILL_FAILURE_KEY = "stockpy.mock.forecast_backfill_failure";
const FORECAST_BACKFILL_TIMEOUT_KEY = "stockpy.mock.forecast_backfill_timeout";

function readForecastBackfillFailure(): boolean {
  try {
    return localStorage.getItem(FORECAST_BACKFILL_FAILURE_KEY) === "1";
  } catch {
    return false;
  }
}

function readForecastBackfillTimeout(): boolean {
  try {
    return localStorage.getItem(FORECAST_BACKFILL_TIMEOUT_KEY) === "1";
  } catch {
    return false;
  }
}

/** Realistic partial checkpoint for the timeout-simulation branch below --
 *  a subset of mockForecastBackfill()'s own metrics, matching the exact
 *  {accuracy, auc, n_train, n_test, split_date, is_active} shape
 *  ml/forecast_backfill.py actually writes to `self.metrics[model_key]`. */
function mockForecastBackfillPartialSummary(): ForecastBackfillJob["partial_summary"] {
  const metrics_so_far = {
    timeseries_momentum_10d: {
      accuracy: 0.5215,
      auc: 0.542,
      n_train: 9480,
      n_test: 0,
      split_date: "CPCV",
      is_active: true,
    },
    timeseries_momentum_30d: {
      accuracy: 0.534,
      auc: 0.558,
      n_train: 9416,
      n_test: 0,
      split_date: "CPCV",
      is_active: true,
    },
    rsi2_mean_reversion_10d: {
      accuracy: 0.518,
      auc: 0.531,
      n_train: 6820,
      n_test: 0,
      split_date: "CPCV",
      is_active: true,
    },
  };
  return {
    trained: Object.keys(metrics_so_far).sort(),
    metrics_so_far,
  };
}

let _mockForecastBackfillJobSeq = 0;
const _mockForecastBackfillJobs: Record<string, _MockForecastBackfillJob> = {};

/** The currently-`"running"` mock job's id, or `null` -- mirrors the real
 *  backend's single-flight guard (`ml/forecast_backfill_job.py::start_job`
 *  returns `None` when `_active_job_id` is still `"running"`) so the mock's
 *  `runForecastBackfill` can 409 the same way, rather than always accepting
 *  a second concurrent "run" and leaving that whole path untestable against
 *  the mock/dev-server UI. */
function _findRunningForecastBackfillJobId(): string | null {
  for (const [jobId, job] of Object.entries(_mockForecastBackfillJobs)) {
    if (_mockForecastBackfillJobStatus(jobId, job).state === "running") {
      return jobId;
    }
  }
  return null;
}

function _mockForecastBackfillJobStatus(
  jobId: string,
  job: _MockForecastBackfillJob,
): ForecastBackfillJob {
  const elapsedSeconds = (Date.now() - job.startedAt) / 1000;
  const SECONDS_PER_PHASE = 2;
  const TOTAL_STEPS = 8;
  const TOTAL_SECONDS = TOTAL_STEPS * SECONDS_PER_PHASE;
  const secondsRemaining = Math.max(
    0,
    Math.round(TOTAL_SECONDS - elapsedSeconds),
  );

  // Time-derived phase/step, shared by every branch below -- including the
  // terminal ones -- so a cancelled/failed job honestly reports whatever
  // phase it had actually reached rather than resetting to the first phase.
  // Mirrors the real backend exactly: `cancel_job()` / the worker's own
  // failure path only ever flip state/error/error_type, never phase/step
  // (see `ml/forecast_backfill_job.py`). The real backend's initial 202
  // response ALSO has `phase: null` (nothing has been drained off the
  // child's events pipe yet) -- reproduced here as a brief `< 1s` window
  // rather than assigning a real phase from the very first status response,
  // which would hide the frontend's own `phase: null` handling from anyone
  // testing against the mock.
  let phase: ForecastBackfillPhase | null;
  let step: number;
  if (elapsedSeconds < 1) {
    phase = null;
    step = 0;
  } else if (elapsedSeconds < 2) {
    phase = "fetching_data";
    step = 1;
  } else if (elapsedSeconds < 4) {
    phase = "technical_features";
    step = 2;
  } else if (elapsedSeconds < 6) {
    phase = "primary_signals";
    step = 3;
  } else if (elapsedSeconds < 8) {
    phase = "meta_targets";
    step = 4;
  } else if (elapsedSeconds < 10) {
    phase = "backtraining";
    step = 5;
  } else if (elapsedSeconds < 12) {
    phase = "backfilling";
    step = 6;
  } else if (elapsedSeconds < 14) {
    phase = "registry_bridge";
    step = 7;
  } else if (elapsedSeconds < 16) {
    phase = "exporting";
    step = 8;
  } else {
    phase = "exporting";
    step = TOTAL_STEPS;
  }

  if (job.cancelled) {
    return {
      job_id: jobId,
      state: "cancelled",
      phase,
      step,
      total_steps: TOTAL_STEPS,
      error: "Forecast backfill run was cancelled.",
      error_type: "cancelled",
      summary: null,
      sample_rows: null,
      partial_summary: null,
      seconds_remaining: secondsRemaining,
    };
  }

  if (job.simulateFailure) {
    // Fails partway through rather than at t=0 -- a job that fails is still
    // a job, discovered through a status poll, matching both the real
    // subprocess-isolated worker's shape and _mockLoginJobStatus's
    // noCredentials precedent above (a believable "running" beat first).
    if (elapsedSeconds < 3) {
      return {
        job_id: jobId,
        state: "running",
        phase,
        step,
        total_steps: TOTAL_STEPS,
        error: null,
        error_type: null,
        summary: null,
        sample_rows: null,
        partial_summary: null,
        seconds_remaining: secondsRemaining,
      };
    }
    return {
      job_id: jobId,
      state: "failed",
      phase: "technical_features",
      step: 2,
      total_steps: TOTAL_STEPS,
      error:
        "Training data contained fewer than the minimum required samples for one or more horizons.",
      error_type: "value_error",
      summary: null,
      sample_rows: null,
      // Killed/failed during step 2 (technical_features), well before step 5
      // (backtraining) ever produces a progress event -- honestly null, not
      // fabricated, matching ml/forecast_backfill_job.py's own contract.
      partial_summary: null,
      seconds_remaining: 0,
    };
  }

  if (job.simulateTimeout) {
    // Reproduces ml/forecast_backfill_job.py's _enforce_deadline: a running
    // job that never reaches a "result" event before the deadline elapses is
    // SIGKILLed and flipped to state: "timeout" -- but a few step-5 combos
    // already trained (and were checkpointed via the on_combo_trained
    // callback) before the kill, so partial_summary is honestly non-empty
    // here, exercising backfillFailureMessage()'s "partial results were
    // saved" branch.
    if (elapsedSeconds < 10) {
      return {
        job_id: jobId,
        state: "running",
        phase,
        step,
        total_steps: TOTAL_STEPS,
        error: null,
        error_type: null,
        summary: null,
        sample_rows: null,
        // The real backend only starts populating partial_summary once
        // step-5 combos begin training (phase: "backtraining"), same as
        // ml/forecast_backfill_worker.py's on_combo_trained callback.
        partial_summary:
          elapsedSeconds >= 8 ? mockForecastBackfillPartialSummary() : null,
        seconds_remaining: secondsRemaining,
      };
    }
    return {
      job_id: jobId,
      state: "timeout",
      phase: "backtraining",
      step: 5,
      total_steps: TOTAL_STEPS,
      error: `Forecast backfill did not complete within the configured deadline.`,
      error_type: "timeout",
      summary: null,
      sample_rows: null,
      partial_summary: mockForecastBackfillPartialSummary(),
      seconds_remaining: 0,
    };
  }

  if (elapsedSeconds >= TOTAL_SECONDS) {
    return {
      job_id: jobId,
      state: "succeeded",
      phase: "exporting",
      step: TOTAL_STEPS,
      total_steps: TOTAL_STEPS,
      error: null,
      error_type: null,
      summary: mockForecastBackfill(),
      sample_rows: 11080,
      partial_summary: null,
      seconds_remaining: 0,
    };
  }

  return {
    job_id: jobId,
    state: "running",
    phase,
    step,
    total_steps: TOTAL_STEPS,
    error: null,
    error_type: null,
    summary: null,
    sample_rows: null,
    partial_summary: null,
    seconds_remaining: secondsRemaining,
  };
}

// ---- Local ROBINHOOD_AUTO_REFRESH_ENABLED server-gate simulation
// (localStorage) -- mirrors the real settings.ROBINHOOD_AUTO_REFRESH_ENABLED
// field GET /brokerage/status now echoes read-only (default True). No
// dedicated UI control (this is a read-only .env-only server setting in the
// real app too), same "flip it from devtools" convention as
// BROKERAGE_REFRESH_DEGRADED_KEY above:
//   localStorage.setItem("stockpy.mock.brokerage_auto_refresh_disabled", "1")  // simulate the server gate off
//   localStorage.removeItem("stockpy.mock.brokerage_auto_refresh_disabled")    // back to the default-True gate
const BROKERAGE_AUTO_REFRESH_DISABLED_KEY =
  "stockpy.mock.brokerage_auto_refresh_disabled";

function readBrokerageAutoRefreshEnabled(): boolean {
  try {
    return localStorage.getItem(BROKERAGE_AUTO_REFRESH_DISABLED_KEY) !== "1";
  } catch {
    return true;
  }
}

// ---- Local kill-switch simulation (localStorage) so pause/resume have a
// visible, persistent round-trip effect in the demo, same convention as the
// brokerage-connect marker above. ----
const KILL_SWITCH_KEY = "stockpy.mock.kill_switch";
const KILL_SWITCH_REASON_KEY = "stockpy.mock.kill_switch_reason";

function readKillSwitch(): { active: boolean; reason: string | null } {
  try {
    return {
      active: localStorage.getItem(KILL_SWITCH_KEY) === "1",
      reason: localStorage.getItem(KILL_SWITCH_REASON_KEY),
    };
  } catch {
    return { active: false, reason: null };
  }
}
function writeKillSwitch(active: boolean, reason: string | null) {
  try {
    if (active) {
      localStorage.setItem(KILL_SWITCH_KEY, "1");
      if (reason) localStorage.setItem(KILL_SWITCH_REASON_KEY, reason);
    } else {
      localStorage.removeItem(KILL_SWITCH_KEY);
      localStorage.removeItem(KILL_SWITCH_REASON_KEY);
    }
  } catch {
    /* ignore quota */
  }
}

// ---- Local macro-regime-gate simulation (localStorage) so the Observability
// screen's toggle (PUT /observability/macro-gate) has a visible, persistent
// round-trip effect in the demo, same convention as the kill-switch marker
// above. `null` (key absent) means "use the default" (true, matching
// settings.MACRO_REGIME_GATE_ENABLED's own default) rather than defaulting to
// false, which would misrepresent the real out-of-box posture. ----
const MACRO_GATE_KEY = "stockpy.mock.macro_regime_gate_enabled";

function readMacroGateEnabled(): boolean {
  try {
    const raw = localStorage.getItem(MACRO_GATE_KEY);
    return raw === null ? true : raw === "1";
  } catch {
    return true;
  }
}
function writeMacroGateEnabled(enabled: boolean) {
  try {
    localStorage.setItem(MACRO_GATE_KEY, enabled ? "1" : "0");
  } catch {
    /* ignore quota */
  }
}

// ---- Local Observability cold-start simulation (localStorage) so the
// System Telemetry / Log Aggregation sections' honest-empty branches
// (psutil unavailable / no log file yet -- see mockSystemTelemetryUnavailable
// / mockEmptyLogAggregation below) are reachable by actually running the app
// with USE_MOCK=true, not only through the test suite. Unlike every other
// localStorage-backed simulation in this file, there is no real WRITE
// endpoint this piggybacks off of -- system_telemetry/log_aggregation are
// read-only diagnostics -- so there's no UI control for it either; flip it
// from the browser devtools console instead:
//   localStorage.setItem("stockpy.mock.observability_cold_start", "1")  // reload
//   localStorage.removeItem("stockpy.mock.observability_cold_start")    // back to happy path
const OBSERVABILITY_COLD_START_KEY = "stockpy.mock.observability_cold_start";

function readObservabilityColdStart(): boolean {
  try {
    return localStorage.getItem(OBSERVABILITY_COLD_START_KEY) === "1";
  } catch {
    return false;
  }
}

// ---- Local configured-interval simulation (localStorage) so a Save in the
// demo visibly reflects on the next GET /automation/schedule read. ----
const INTERVAL_KEY = "stockpy.mock.automation_interval";

function readMockInterval(): number {
  try {
    const raw = localStorage.getItem(INTERVAL_KEY);
    return raw != null ? Number(raw) : 300;
  } catch {
    return 300;
  }
}
function writeMockInterval(seconds: number) {
  try {
    localStorage.setItem(INTERVAL_KEY, String(seconds));
  } catch {
    /* ignore quota */
  }
}

// ---- Local AI Control Center simulation (localStorage) so a toggle flip or
// provider-selector change in the demo is visible on the next GET /llm/status
// read within the mock session, same convention as the interval/strategy
// simulations above. Mirrors gui/ai_control_center.py's CAPABILITIES registry:
// LLM_COMMENTARY_ENABLED gates THREE capabilities at once (claude_commentary,
// gemini_alerts, gemini_vision); GRAVITY_AI_RUNNER_ENABLED and
// OPAL_RESEARCH_ENABLED each gate one. Three capabilities additionally carry a
// provider_selector_setting ("claude"/"gemini"/"openai"/"none" — "none" counts
// as disabled, matching the real backend's `_is_enabled`). ----
const LLM_SETTINGS_KEY = "stockpy.mock.llm_settings";

interface LlmMockOverrides {
  toggles: Record<string, boolean>;
  providers: Record<string, string>;
}

const LLM_TOGGLE_KEYS = new Set([
  "LLM_COMMENTARY_ENABLED",
  "GRAVITY_AI_RUNNER_ENABLED",
  "OPAL_RESEARCH_ENABLED",
]);
const LLM_PROVIDER_SELECTOR_KEYS = new Set([
  "LLM_COMMENTARY_RATIONALE_PROVIDER",
  "LLM_COMMENTARY_ALERT_PROVIDER",
  "OPAL_RESEARCH_PROVIDER",
]);

function readLlmOverrides(): LlmMockOverrides {
  try {
    const raw = localStorage.getItem(LLM_SETTINGS_KEY);
    if (!raw) return { toggles: {}, providers: {} };
    const parsed = JSON.parse(raw);
    return { toggles: parsed.toggles ?? {}, providers: parsed.providers ?? {} };
  } catch {
    return { toggles: {}, providers: {} };
  }
}

function writeLlmOverride(key: string, value: boolean | string) {
  const ov = readLlmOverrides();
  if (LLM_TOGGLE_KEYS.has(key)) {
    ov.toggles[key] = Boolean(value);
  } else if (LLM_PROVIDER_SELECTOR_KEYS.has(key)) {
    ov.providers[key] = String(value);
  }
  try {
    localStorage.setItem(LLM_SETTINGS_KEY, JSON.stringify(ov));
  } catch {
    /* ignore quota */
  }
}

const LLM_PROVIDER_KEY_MAP: Record<LlmProviderName, string> = {
  claude: "ANTHROPIC_API_KEY",
  gemini: "GEMINI_API_KEY",
  openai: "OPENAI_API_KEY",
};

function llmNoCallTelemetry(provider: LlmProviderName): LlmProviderTelemetry {
  return {
    provider,
    ok: null,
    error_kind: null,
    exception_type: null,
    http_status: null,
    checked_at: null,
    age_seconds: null,
    source: "none",
  };
}

/**
 * Builds one capability row from live mock overrides. `key_present` is always
 * `false` in the mock (there is no key-entry surface in this PWA) — so
 * enabling a capability here honestly lands on `missing_key`, exactly the
 * state a real operator hits after flipping a toggle before setting the
 * provider's key in `.env`. This is deliberate, not an oversight: it
 * exercises the real "enabled but unconfigured" UI branch instead of always
 * rendering a clean, unrealistic `ready` state.
 */
function llmRow(
  key: string,
  label: string,
  trigger: "on_demand" | "scheduled",
  toggleKey: string,
  providerSelectorSetting: string | null,
  providerChoice: string | null, // live override or default; null = fixed-provider capability
  fixedProviderKeys: string[],
  overrides: LlmMockOverrides,
): LlmCapabilityRow {
  const masterOn = overrides.toggles[toggleKey] ?? false;
  const activeProvider: LlmProviderName | null =
    providerChoice && providerChoice !== "none"
      ? (providerChoice as LlmProviderName)
      : null;
  const enabled = providerSelectorSetting
    ? masterOn && providerChoice !== "none"
    : masterOn;
  const providerKeys = activeProvider
    ? [LLM_PROVIDER_KEY_MAP[activeProvider]]
    : fixedProviderKeys;
  return {
    key,
    label,
    trigger,
    toggle_key: toggleKey,
    provider_selector_setting: providerSelectorSetting,
    provider_keys: providerKeys,
    active_provider: activeProvider,
    invalid_provider: null,
    enabled,
    key_present: false,
    built: true,
    status: enabled ? "missing_key" : "disabled",
  };
}

function mockLlmStatus(): LlmStatus {
  const ov = readLlmOverrides();
  const providerVal = (k: string, def: string) => ov.providers[k] ?? def;

  const capabilities: LlmCapabilityRow[] = [
    llmRow(
      "claude_commentary",
      "Analyst rationale commentary",
      "on_demand",
      "LLM_COMMENTARY_ENABLED",
      "LLM_COMMENTARY_RATIONALE_PROVIDER",
      providerVal("LLM_COMMENTARY_RATIONALE_PROVIDER", "claude"),
      ["ANTHROPIC_API_KEY"],
      ov,
    ),
    llmRow(
      "gemini_alerts",
      "Alert commentary",
      "scheduled",
      "LLM_COMMENTARY_ENABLED",
      "LLM_COMMENTARY_ALERT_PROVIDER",
      providerVal("LLM_COMMENTARY_ALERT_PROVIDER", "gemini"),
      ["GEMINI_API_KEY"],
      ov,
    ),
    llmRow(
      "gemini_vision",
      "Gemini chart vision",
      "on_demand",
      "LLM_COMMENTARY_ENABLED",
      null,
      null,
      ["GEMINI_API_KEY"],
      ov,
    ),
    llmRow(
      "gravity_ai_runner",
      "Gravity AI runner (Claude + Gemini)",
      "on_demand",
      "GRAVITY_AI_RUNNER_ENABLED",
      null,
      null,
      ["ANTHROPIC_API_KEY", "GEMINI_API_KEY"],
      ov,
    ),
    llmRow(
      "opal_research",
      "Opal research agent",
      "on_demand",
      "OPAL_RESEARCH_ENABLED",
      "OPAL_RESEARCH_PROVIDER",
      providerVal("OPAL_RESEARCH_PROVIDER", "openai"),
      ["OPENAI_API_KEY"],
      ov,
    ),
  ];

  // Mirrors api/pilots_api.py's GET /llm/status attention logic: at least one
  // ENABLED capability misconfigured; invalid_key (unreachable in the mock --
  // there is no key-entry surface) would outrank missing_key.
  let attentionReason: "invalid_key" | "missing_key" | null = null;
  for (const row of capabilities) {
    if (!row.enabled) continue;
    if (row.status === "invalid_key") {
      attentionReason = "invalid_key";
      break;
    }
    if (row.status === "missing_key" && attentionReason === null)
      attentionReason = "missing_key";
  }

  return {
    capabilities,
    capabilities_source: "shared.ai_control_center.control_center_overview",
    providers: {
      claude: llmNoCallTelemetry("claude"),
      gemini: llmNoCallTelemetry("gemini"),
      openai: llmNoCallTelemetry("openai"),
    },
    providers_source: "llm.status_store.read_all",
    telemetry_note:
      "Verdicts are recorded from REAL LLM calls only — this platform never " +
      "probes a provider to test a key. A null last-call record means no LLM " +
      "call has been made with the current key, which is the EXPECTED state " +
      "when LLM commentary is off by default — it does NOT mean the key is broken.",
    attention: attentionReason !== null,
    attention_reason: attentionReason,
    // Always writable in the mock (matches mockStrategyMatrix's convention
    // below) so the demo can exercise the write flow with zero config.
    writable: true,
    writable_note:
      "Toggle and provider writes persist to .env and apply on the next daemon restart.",
  };
}

// ---- Local strategy-matrix simulation. A Save persists weights/disabled to
// localStorage AND sets a drift marker, so a subsequent GET honestly reports
// env_drift.detected=true (a real .env write does NOT reach the running process
// until restart — the mock mirrors that staleness rather than pretending the
// write took effect live). ----
const STRATEGY_KEY = "stockpy.mock.strategy_modules";
const STRATEGY_DRIFT_KEY = "stockpy.mock.strategy_drift";

// ---- Dynamic signal weights fixtures (GET /strategy/dynamic-weights) ----
// Three honest shapes, picked in the browser with
//   localStorage.setItem("stockpy.mock.dynamic_weights", "ok" | "partial" | "unavailable")
// (default "partial": shadow mode, a pinned module, an immature IC, an undefined
// IC, a never-validated gate and nulls -- every honesty branch the panel renders).
export type DynamicWeightsVariant = "ok" | "partial" | "unavailable";
const DYNAMIC_WEIGHTS_KEY = "stockpy.mock.dynamic_weights";

function readDynamicWeightsVariant(): DynamicWeightsVariant {
  try {
    const v = localStorage.getItem(DYNAMIC_WEIGHTS_KEY);
    if (v === "ok" || v === "partial" || v === "unavailable") return v;
  } catch {
    /* ignore */
  }
  return "partial";
}

export function mockDynamicWeights(variant: DynamicWeightsVariant = "partial"): DynamicWeights {
  if (variant === "unavailable") {
    return {
      status: "unavailable",
      reason:
        "The latest snapshot has no dynamic_signal_weights block — the engine has not run since this feature shipped, or the snapshot predates it.",
      mode: null,
      computed_for: null,
      computed_at: null,
      scope_notes: [],
      modules: [],
    };
  }
  const scope = [
    "The replay validation is IC-only: the gate prior cannot be reconstructed point-in-time.",
    "The replay excludes news_catalyst, lgbm_ranker, forecast_alignment and sector_quality_rank.",
  ];
  const computedAt = new Date(Date.now() - 3 * 3_600_000).toISOString();
  const computedFor = computedAt.slice(0, 10);
  const momentum: DynamicWeightsModule = {
    module: "cross_sectional_momentum", base_weight: 15, proposed_weight: 9.1, applied_weight: 15,
    multiplier: 0.61, pinned: false,
    gate: {
      verdict: "failed", strategy_id: "cross_sectional_momentum", proxy: false,
      pbo: 0.867, pbo_basis: "cpcv", dsr: 1.0, sharpe: 0.986, max_drawdown: 0.164, run_date: "2026-11-15", factor: 0.5,
    },
    ic: { status: "ok", mean_ic: -0.18, t_nw: -2.4, n_days: 61, n_eff: 6.1, horizon_days: 10, factor: 0.75 },
    lambda: 0.5,
    paper: {
      strategy_id: "module/cross_sectional_momentum", n_closed: 3, excess_vs_control_pct: null,
      prior_n: 30, factor: null, reason: "sleeve n=3 below min 5",
    },
    reasons: ["gate failed (PBO 0.867 >= 0.50)", "live IC negative (t_NW -2.4, n_eff 6.1)"],
  };
  const trend: DynamicWeightsModule = {
    module: "aroon_trend", base_weight: 15, proposed_weight: 11.3, applied_weight: 15,
    multiplier: 0.75, pinned: false,
    gate: { verdict: "never_validated", strategy_id: null, proxy: null, pbo: null, pbo_basis: null, dsr: null, sharpe: null, max_drawdown: null, run_date: null, factor: 0.75 },
    ic: { status: "immature", mean_ic: 0.02, t_nw: null, n_days: 22, n_eff: 2.2, horizon_days: 10, factor: null },
    lambda: 1.0,
    reasons: ["never validated alone: gate prior only", "IC immature (n_eff 2.2): not used yet"],
  };
  const value: DynamicWeightsModule = {
    // Illustrative numbers; module/verdict pairing matches the live registry
    // (dividend_quality -> dividend_yield_edgar_pit is deployable). A one-trial
    // adapter: its PBO 0.0 passes the gate by convention and is rendered
    // "— (single trial)", never as a measured 0.00.
    module: "dividend_quality", base_weight: 25, proposed_weight: 25, applied_weight: 25,
    multiplier: 1.0, pinned: false,
    gate: { verdict: "deployable", strategy_id: "dividend_yield_edgar_pit", proxy: false, pbo: 0.0, pbo_basis: "single_trial", dsr: 1.0, sharpe: 0.82, max_drawdown: 0.18, run_date: "2026-11-14", factor: 1.0 },
    ic: { status: "ok", mean_ic: 0.01, t_nw: 0.3, n_days: 61, n_eff: 6.1, horizon_days: 10, factor: 1.0 },
    lambda: 0.5,
    reasons: ["gate deployable", "live IC indistinguishable from zero"],
  };
  const macro: DynamicWeightsModule = {
    module: "macro_regime", base_weight: 45, proposed_weight: 45, applied_weight: 45,
    multiplier: 1.0, pinned: true, gate: null,
    ic: { status: "undefined", mean_ic: null, t_nw: null, n_days: null, n_eff: null, horizon_days: 10, factor: null },
    lambda: null,
    reasons: ["pinned at 1.0: cycle-wide score, cross-sectional IC undefined"],
  };
  const regimeMult: DynamicWeightsModule = {
    module: "regime_multiplier", base_weight: 0, proposed_weight: 0, applied_weight: 0,
    multiplier: null, pinned: true, gate: null, ic: null, lambda: null,
    reasons: ["pinned: weight 0, carries information through confidence"],
  };
  if (variant === "ok") {
    return {
      status: "ok", reason: null, mode: "on", computed_for: computedFor, computed_at: computedAt,
      scope_notes: scope,
      modules: [{ ...momentum, applied_weight: 9.1 }, value, macro, regimeMult],
    };
  }
  return {
    status: "partial",
    reason: "Live IC is immature or undefined for 2 of 5 modules; those use the gate prior or stay at 1.0.",
    mode: "shadow", computed_for: computedFor, computed_at: computedAt, scope_notes: scope,
    modules: [momentum, trend, value, macro, regimeMult],
  };
}

// Base module table (a representative subset of the real 17). regime_multiplier
// is pinned to weight 0 and cannot be edited.
const STRATEGY_BASE: {
  name: string;
  weight: number;
  pinned: boolean;
  scored: number;
  // Version registry (backlog item #13a): a fixed 12-hex-char fingerprint +
  // an age-in-days for last_modified. All eight of these are real, currently
  // registered signals/*.py modules, so a real hash/mtime is the honest
  // fixture (CONSTRAINT #4) -- versionHash: null is reserved for a module
  // with no file on disk, which none of these currently are.
  versionHash: string;
  modifiedDaysAgo: number;
}[] = [
  {
    name: "macro_regime",
    weight: 45,
    pinned: false,
    scored: 20,
    versionHash: "a1b2c3d4e5f6",
    modifiedDaysAgo: 12,
  },
  {
    name: "macd_momentum",
    weight: 20,
    pinned: false,
    scored: 20,
    versionHash: "1a2b3c4d5e6f",
    modifiedDaysAgo: 40,
  },
  {
    name: "aroon_trend",
    weight: 15,
    pinned: false,
    scored: 20,
    versionHash: "9f8e7d6c5b4a",
    modifiedDaysAgo: 88,
  },
  {
    name: "graham_value",
    weight: 20,
    pinned: false,
    scored: 18,
    versionHash: "0d1e2f3a4b5c",
    modifiedDaysAgo: 5,
  },
  {
    name: "dividend_quality",
    weight: 15,
    pinned: false,
    scored: 12,
    versionHash: "6c5b4a39281f",
    modifiedDaysAgo: 61,
  },
  {
    name: "multifactor",
    weight: 15,
    pinned: false,
    scored: 19,
    versionHash: "3e4f5a6b7c8d",
    modifiedDaysAgo: 2,
  },
  {
    name: "cross_sectional_momentum",
    weight: 15,
    pinned: false,
    scored: 20,
    versionHash: "7a8b9c0d1e2f",
    modifiedDaysAgo: 30,
  },
  {
    name: "regime_multiplier",
    weight: 0,
    pinned: true,
    scored: 20,
    versionHash: "f1e2d3c4b5a6",
    modifiedDaysAgo: 200,
  },
];

function readStrategyOverrides(): {
  weights: Record<string, number>;
  disabled: string[];
} | null {
  try {
    const raw = localStorage.getItem(STRATEGY_KEY);
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

// Honest fixture (CONSTRAINT #4): reflects the platform's REAL current state,
// not a fabricated pretty spread. As of this writing zero MetaLabelers are
// registered in ml.meta_labeling.global_meta_registry, so meta_label_proba
// defaults to 1.0 (a multiplicative no-op) for every module -> every symbol's
// meta_label_composite is a genuine 1.0. Mirrors the backend's fixed [0,1]
// 20-bin logic exactly: a value of 1.0 lands in the LAST bin (index 19, range
// [0.95, 1.0]), never spread across a fabricated distribution.
function mockMetaLabelDistribution(): MetaLabelDistribution {
  const symbolCount = 20; // matches STRATEGY_BASE's per-module `scored` count
  const binWidth = 1 / 20;
  const bins: MetaLabelBin[] = Array.from({ length: 20 }, (_, i) => ({
    lo: Math.round(i * binWidth * 10000) / 10000,
    hi: Math.round((i + 1) * binWidth * 10000) / 10000,
    count: i === 19 ? symbolCount : 0,
  }));
  return {
    bins,
    count: symbolCount,
    missing: 0,
    n_gated: 0,
    all_unity: true,
    min: 1.0,
    max: 1.0,
    min_confidence: 0.4, // settings.META_LABEL_MIN_CONFIDENCE default
    reason: null,
  };
}

function mockStrategyMatrix(): StrategyMatrix {
  const ov = readStrategyOverrides();
  const disabled = ov?.disabled ?? [];
  let drift = false;
  try {
    drift = localStorage.getItem(STRATEGY_DRIFT_KEY) === "1";
  } catch {
    /* ignore */
  }
  const modules = STRATEGY_BASE.map((b) => {
    const weight = ov?.weights?.[b.name] ?? b.weight;
    return {
      name: b.name,
      weight,
      effective_weight: weight, // no regime overrides in the mock -> effective == configured
      effective_weight_regime: null,
      enabled: !disabled.includes(b.name),
      source: "both" as const,
      contributed_last_run: true,
      symbols_scored: b.scored,
      pinned_zero: b.pinned,
      version_hash: b.versionHash,
      last_modified: new Date(
        Date.now() - b.modifiedDaysAgo * 86_400_000,
      ).toISOString(),
    };
  });
  return {
    as_of: new Date(Date.now() - 5_400_000).toISOString(),
    market_regime: "RISK ON",
    regime_overrides_active: false,
    weights_source: "running_process_settings",
    modules,
    disabled,
    max_weight: 100,
    writable: true,
    note: "Writes persist to .env and apply on the next daemon/pipeline launch.",
    env_drift: drift
      ? {
          detected: true,
          keys: ["SIGNAL_WEIGHTS"],
          note:
            "An .env write is pending — the API and daemon are still running the " +
            "previous values. Restart to apply.",
        }
      : { detected: false, keys: [], note: "" },
    reason: null,
    meta_label: mockMetaLabelDistribution(),
  };
}

// ---- General runtime tunables editor fixture (GET/PUT /settings/tunables) ----
// Mirrors api/pilots_api.py's REAL _TUNABLE_GROUPS exactly (same group names,
// same field set, including the "Advanced / Config" keys the backend
// previously omitted and the portfolio-gross-cap/escalation/audit/alert keys
// added alongside MAX_POSITION_WEIGHT in "Position Sizing") -- every field the
// mock's TUNABLE_DEFS below matches the live backend field-for-field, no
// orphans either direction. Values/defaults/descriptions are pulled from
// settings.py's real pydantic Field(description=) (verified via
// `python3 -c "from settings import Settings; ..."`), not invented placeholders
// -- 17 fields genuinely have no description in settings.py (RISK_FREE_RATE,
// MARKET_RISK_PREMIUM, REQUIRED_RETURN_RATE, MAX_PORTFOLIO_HEAT, KELLY_FRACTION,
// KELLY_CAP, VOL_TARGET, MAX_LEVERAGE, MAX_POSITION_WEIGHT, MAX_PORTFOLIO_GROSS,
// SIZING_CAP_ESCALATION_ENABLED, SIZING_CAP_ESCALATION_THRESHOLD_CYCLES,
// SIZING_CAP_ESCALATION_FACTOR, SIZING_CAP_AUDIT_ENABLED, SIZING_CAP_ALERT_ENABLED,
// SIZING_CAP_ALERT_THRESHOLD_PCT, LOG_LEVEL) and stay `null` here, never
// fabricated (CONSTRAINT #4). MARKET_DATA_PROVIDER is honestly `value: null, default:
// null` too -- its real settings.py default IS None (auto-select; unset until
// an operator forces "fmp"/"yfinance"). Accepted writes persist to
// localStorage so a later GET reflects them AND marks those keys as env_drift
// (a real .env write does not reach the running process until restart --
// mirrors mockStrategyMatrix's STRATEGY_DRIFT_KEY convention above). A value
// out of its declared bounds is rejected with a reason rather than silently
// written. `kind: "json"` fields (e.g. CORS_ALLOWED_ORIGINS)
// surface as TunableFieldType "string" (a JSON blob is still a string on the
// wire) -- the screen's own content-sniffing renders them as a textarea.
const TUNABLES_KEY = "stockpy.mock.tunables";
const TUNABLES_DRIFT_KEY = "stockpy.mock.tunables_drift";

interface MockTunableDef {
  group: string;
  key: string;
  type: TunableFieldType;
  value: number | boolean | string | null;
  default: number | boolean | string | null;
  description: string | null;
  min?: number;
  max?: number;
  step?: number;
  options?: string[];
}

// ---------------------------------------------------------------------------
// Per-field liveness for the mock editors.
//
// These are NOT invented: `MOCK_CAPTURE_SITES` is copied verbatim from the real
// `docs/settings_liveness.json` artifact (generated by
// `scripts/settings_liveness.py`) for exactly the keys these fixtures serve, so
// demo mode shows the same "needs restart" set, with the same checkable
// `file:line` evidence, that the live backend reports. Every key absent from
// this map is `live_safe` in that same artifact and therefore applies
// immediately.
//
// `MOCK_DEMO_ONLY_STATES` below is the one deliberate exception -- see its own
// comment.
// ---------------------------------------------------------------------------
const MOCK_CAPTURE_SITES: Record<string, string[]> = {
  RISK_FREE_RATE: ["processing_engine.py:37", "technical_options_engine.py:24"],
  MARKET_RISK_PREMIUM: ["processing_engine.py:38"],
  REQUIRED_RETURN_RATE: ["processing_engine.py:39"],
  MAX_PORTFOLIO_HEAT: ["execution/risk_gate.py:153"],
  CORRELATION_CLUSTER_LOOKBACK_DAYS: ["api/pilots_api.py:4082"],
  MAX_POSITION_WEIGHT: ["execution/risk_gate.py:150"],
  MAX_CORRELATION: ["execution/risk_gate.py:156"],
  DAILY_LOSS_LIMIT_PCT: ["execution/dynamic_circuit_breaker.py:312", "execution/risk_gate.py:161"],
  MAX_ORDER_RATE_PER_MIN: ["execution/risk_gate.py:166"],
  HMM_RISK_OFF_BLOCK_THRESHOLD: ["execution/risk_gate.py:171"],
  RISK_GATE_ENFORCE_MARKET_HOURS: ["execution/risk_gate.py:176"],
  MARKET_DATA_PROVIDER: ["data/market_data.py:1922"],
  MARKET_DATA_QUOTE_TTL_SECONDS: ["data/market_data.py:1854"],
  MARKET_DATA_BARS_TTL_SECONDS: [
    "data/market_data.py:1859",
    "data/market_data.py:2287",
  ],
  FUNDAMENTALS_SOURCE: ["data/market_data.py:1892"],
  CORS_ALLOWED_ORIGINS: ["api/control_api.py:169", "api/data_api.py:131", "api/metrics_api.py:74", "api/pilots_api.py:342", "api/state_api.py:87"],
  SENTIMENT_SOURCES: ["data/sentiment_sources.py:1932"],
  SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE: ["data/sentiment_sources.py:1962"],
  EDGAR_FULLTEXT_FORMS: ["api/pilots_api.py:4839"],
  EDGAR_FULLTEXT_CHUNK_TOKENS: ["api/pilots_api.py:4840"],
  FMP_QUOTES_REALTIME: ["data/market_data.py:1011"],
  FMP_BARS_ADJUSTMENT: ["data/market_data.py:1942"],
  FMP_ECON_INDICATORS: ["api/pilots_api.py:4981"],
  SYMBOL_RATING_DROP_THRESHOLD_CYCLES: ["ml/forecast_backfill.py:142"],
};

// `settings_keysets.DANGEROUS_KEYS`, in full -- copied from the real set.
// Every real settings_keysets.DANGEROUS_KEYS member is covered here, since
// the Feature Flags screen (webapp/src/api/mock.ts's
// FEATURE_FLAGS_TUNABLE_DEFS) serves every one of them, exercising the
// typed-confirmation flow for all of them in mock mode.
const MOCK_DANGEROUS_KEYS = new Set([
  "BROKER_BACKEND",
  "ADVISORY_ONLY",
  "DRY_RUN",
  "ROBINHOOD_EXECUTION_MODE",
  // 2026-11-25: real-money BUY round-up floor (never above the per-order cap).
  "ROBINHOOD_MIN_NOTIONAL_PER_ORDER",
  // 2026-11-30 (safety sweep sw001): the paper/live posture and the real-money
  // per-order cap.
  "PAPER_TRADING",
  "ROBINHOOD_MAX_NOTIONAL_PER_ORDER",
  "DAEMON_AGENTIC_QUEUE_MODE",
  // 2026-11-21: dynamic signal-weight mode (signals/dynamic_weights.py).
  "DYNAMIC_SIGNAL_WEIGHTS_MODE",
  "CORS_ALLOWED_ORIGINS",
  "FMP_BARS_ENABLED",
  "FMP_BARS_ADJUSTMENT",
  // 2026-08-08: settings_keysets.SAFETY_CRITICAL_KEY_REASONS gained these
  // fields when the fail-closed write/execution gates were reclassified out
  // of EXCLUDED_FROM_GUI into ALLOWED_KEYS -- now all exposed by the Feature
  // Flags screen.
  "MACRO_REGIME_GATE_ENABLED",
  // 2026-11-16: opt-in agentic preflight HMM/regime BUY veto (#1170).
  "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED",
  // 2026-11-23: bear regime sizes BUYs down instead of blocking them.
  "HMM_REGIME_GATE_MODE",
  // 2026-11-23: main_pipeline paper orders skip the HMM/macro regime vetoes.
  "PAPER_PIPELINE_SKIP_REGIME_GATES",
  // 2026-11-24: rule-study auto-adoption (Stage 3) and its two paper-only regime keys.
  "RULE_STUDY_AUTO_ADOPT_ENABLED",
  "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER",
  "PAPER_PIPELINE_REGIME_VETO_ENABLED",
  // 2026-11-28: rule study S6's paper-only adoption key (flat probe sizing).
  "PAPER_PIPELINE_FLAT_PROBE_SIZING",
  // 2026-11-29: rule study S5's two paper-only adoption keys (trailing stop, time stop).
  "PAPER_PIPELINE_TRAILING_STOP_ENABLED",
  "PAPER_PIPELINE_TIME_STOP_SESSIONS",
  // 2026-11-20: opt-in calibrated HMM regime measure (regime-adaptive PR A).
  "HMM_REGIME_CALIBRATION_ENABLED",
  // 2026-11-21: opt-in order-time validation owner for main_pipeline BUYs.
  "RISK_GATE_VALIDATION_OWNER_ENABLED",
  "AI_GENERATION_API_ENABLED",
  "AUTOMATION_WRITES_ENABLED",
  "BROKERAGE_REFRESH_ENABLED",
  "ROBINHOOD_SCHEDULED_LOGIN_ENABLED",
  "COMMAND_EXECUTION_ENABLED",
  "DEAD_LETTER_RETRY_ENABLED",
  "GENERAL_SETTINGS_WRITES_ENABLED",
  "LLM_WRITES_ENABLED",
  "MACRO_GATE_WRITES_ENABLED",
  "MCP_OAUTH_ENABLED",
  "PROMPT_REGISTRY_WRITES_ENABLED",
  "RAG_QUERY_API_ENABLED",
  "STRATEGY_WRITES_ENABLED",
  // 2026-12-01: FMP byte ledger and bulk-job admission (data/fmp_usage.py).
  "FMP_USAGE_METER_ENABLED",
  "FMP_PLAN_30D_LIMIT_MB",
  "FMP_PLAN_BOOST_MB",
  "FMP_PLAN_BOOST_UNTIL",
  "FMP_BULK_DAILY_BUDGET_MB",
  "FMP_BULK_WEEKLY_BUDGET_MB",
]);

// ---------------------------------------------------------------------------
// SYNTHESIZED demo states -- the ONE place this mock deviates from the real
// classifier, and it is deliberate and bounded.
//
// The real artifact classifies every key these five editors serve as either
// `live_safe` or `restart_required`; NEITHER `no_effect` NOR `env_pinned`
// occurs naturally here (`env_pinned` cannot, by construction -- it depends on
// the operator's live shell, which a browser fixture has no access to). Without
// these two entries, two of the UI's four badge states would be unreachable in
// demo mode and effectively unreviewable.
//
// So: these two fields are labelled here for DEMO COVERAGE and do not describe
// the real platform's behaviour for them. Everything else above does.
//   - LOG_LEVEL is shown env-pinned because `LOG_LEVEL=DEBUG python -m desktop.orchestrator_daemon`
//     is the single most plausible real shell export in this repo.
//   - REQUIRED_RETURN_RATE is shown no-effect purely to exercise that badge.
// ---------------------------------------------------------------------------
const MOCK_DEMO_ONLY_STATES: Record<string, "env_pinned" | "no_effect"> = {
  LOG_LEVEL: "env_pinned",
  REQUIRED_RETURN_RATE: "no_effect",
  // Unlike the two above, this ONE entry does describe real platform
  // behaviour: PROMPT_MAX_CHARS is a genuine no_op per
  // docs/settings_liveness.json (read nowhere in production code). Without
  // this override it falls through to the generic live_safe/restart_required
  // mock classification below, which would render it as "Applies now" --
  // the misleading "control that does nothing" trap `writable`'s no_op
  // exclusion (mockSettingsReference()) exists to prevent. (The boolean
  // no_op examples used here before -- OPTIONS_EARNINGS_CRUSH_ENABLED,
  // CIRCUIT_BREAKER_ENABLED -- were retired in 2026-09, step 4f.)
  PROMPT_MAX_CHARS: "no_effect",
};

function mockLiveness(key: string): TunableLiveness {
  const demo = MOCK_DEMO_ONLY_STATES[key];
  const sites = MOCK_CAPTURE_SITES[key] ?? [];
  const dangerous = MOCK_DANGEROUS_KEYS.has(key);

  if (demo === "env_pinned") {
    return {
      applies: "env_pinned",
      restart_reason:
        sites.length > 0
          ? `This value was read once, when its module was first imported (${sites[0]}).`
          : null,
      capture_sites: sites,
      env_pinned: true,
      dangerous,
      source: "env_file",
    };
  }
  if (demo === "no_effect") {
    return {
      applies: "no_effect",
      restart_reason: null,
      capture_sites: [],
      env_pinned: false,
      dangerous,
      source: "env_file",
    };
  }
  if (sites.length > 0) {
    return {
      applies: "next_daemon_restart",
      restart_reason: `This value was read once, when its module was first imported (${sites[0]}).`,
      capture_sites: sites,
      env_pinned: false,
      dangerous,
      source: "env_file",
    };
  }
  return {
    applies: "immediately",
    restart_reason: null,
    // `[]` is the MEASURED answer for a live-safe field -- the classifier
    // looked and found nothing capturing it -- never "we didn't check".
    capture_sites: [],
    env_pinned: false,
    dangerous,
    source: "runtime_store",
  };
}

const TUNABLE_DEFS: MockTunableDef[] = [
  // ---- Financial Constants ----
  {
    group: "Financial Constants",
    key: "RISK_FREE_RATE",
    type: "number",
    value: 0.045,
    default: 0.045,
    min: 0,
    max: 1,
    step: 0.005,
    description: null,
  },
  {
    group: "Financial Constants",
    key: "MARKET_RISK_PREMIUM",
    type: "number",
    value: 0.055,
    default: 0.055,
    min: 0,
    max: 1,
    step: 0.005,
    description: null,
  },
  {
    group: "Financial Constants",
    key: "REQUIRED_RETURN_RATE",
    type: "number",
    value: 0.08,
    default: 0.08,
    min: 0,
    max: 1,
    step: 0.005,
    description: null,
  },
  {
    group: "Financial Constants",
    key: "MAX_PORTFOLIO_HEAT",
    type: "number",
    value: 0.06,
    default: 0.06,
    min: 0,
    max: 1,
    step: 0.01,
    description: null,
  },
  {
    group: "Financial Constants",
    key: "MULTIFACTOR_MICROCAP_THRESHOLD",
    type: "number",
    value: 50000000.0,
    default: 50000000.0,
    description: "Market-cap floor (USD) below which multifactor ranking heavily penalizes a ticker.",
    min: 0.0,
    max: 1000000000000.0,
    step: 1000000.0,
  },
  {
    group: "Financial Constants",
    key: "CORRELATION_CLUSTER_LOOKBACK_DAYS",
    type: "number",
    value: 60,
    default: 60,
    description: "Lookback window in trading days for correlation clustering. 60 days (~1 quarter) balances responsiveness to regime changes against covariance noise.",
    min: 5,
    max: 500,
    step: 5,
  },
  {
    group: "Financial Constants",
    key: "CORRELATION_CLUSTER_THRESHOLD",
    type: "number",
    value: 0.4,
    default: 0.4,
    description: "Dendrogram cut-distance for cluster assignment. Uses the Lopez de Prado distance d=sqrt(0.5*(1-rho)). At 0.4, stocks with |correlation| > 0.68 merge into the same cluster. Lower = tighter (fewer, smaller clusters); higher = looser.",
    min: 0.0,
    max: 1.0,
    step: 0.05,
  },
  {
    group: "Financial Constants",
    key: "FEATURE_DRIFT_PSI_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: "Enable Population Stability Index check for feature drift.",
  },
  // ---- Position Sizing ----
  {
    group: "Position Sizing",
    key: "KELLY_FRACTION",
    type: "number",
    value: 0.5,
    default: 0.5,
    min: 0,
    max: 1,
    step: 0.05,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "KELLY_CAP",
    type: "number",
    value: 0.2,
    default: 0.2,
    min: 0,
    max: 1,
    step: 0.01,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "VOL_TARGET",
    type: "number",
    value: 0.1,
    default: 0.1,
    min: 0,
    max: 1,
    step: 0.01,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "MAX_LEVERAGE",
    type: "number",
    value: 2.0,
    default: 2.0,
    min: 0,
    max: 10,
    step: 0.1,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "MAX_POSITION_WEIGHT",
    type: "number",
    value: 1.0,
    default: 1.0,
    min: 0,
    max: 5,
    step: 0.05,
    description: null,
  },
  // Portfolio-level gross exposure cap + cap-aware escalation + cap-event
  // audit/alerting (sizing/position_sizer.py, sizing/cap_audit_store.py) --
  // same "no description in settings.py" convention as the five sizing
  // fields above.
  {
    group: "Position Sizing",
    key: "MAX_PORTFOLIO_GROSS",
    type: "number",
    value: 3.0,
    default: 3.0,
    min: 0,
    max: 20,
    step: 0.1,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "SIZING_CAP_ESCALATION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "SIZING_CAP_ESCALATION_THRESHOLD_CYCLES",
    type: "number",
    value: 5,
    default: 5,
    min: 1,
    max: 100,
    step: 1,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "SIZING_CAP_ESCALATION_FACTOR",
    type: "number",
    value: 0.5,
    default: 0.5,
    min: 0,
    max: 1,
    step: 0.05,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "SIZING_CAP_AUDIT_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "SIZING_CAP_ALERT_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: null,
  },
  {
    group: "Position Sizing",
    key: "SIZING_CAP_ALERT_THRESHOLD_PCT",
    type: "number",
    value: 0.3,
    default: 0.3,
    min: 0,
    max: 1,
    step: 0.05,
    description: null,
  },
  {
    group: "Position Sizing", key: "USE_DUAL_MOMENTUM_OVERLAY", type: "boolean",
    value: false, default: false,
    description: "When True, the Dual Momentum allocator pre-screens the ticker list each run. If the allocator selects the safe asset (BIL), tickers in the risky universes (SPY, VEU) have their Kelly Target set to 0.0.",
  },
  {
    group: "Position Sizing", key: "DUAL_MOMENTUM_SAFE_ASSET", type: "string",
    value: "BIL", default: "BIL",
    description: "Ticker used as the safe/defensive asset in the Dual Momentum overlay.",
  },
  {
    group: "Position Sizing", key: "DUAL_MOMENTUM_RISKY_ASSETS", type: "string",
    value: '["SPY", "VEU"]', default: '["SPY", "VEU"]',
    description: "Risky ETFs compared in the Dual Momentum cross-sectional filter.",
  },
  // ---- Symbol Rating (Tracked Universe auto-drop, rating/symbol_rating_store.py) ----
  {
    group: "Symbol Rating",
    key: "SYMBOL_RATING_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Compute and persist a per-symbol rating every cycle. Diagnostic-only -- no symbol is excluded by this flag alone.",
  },
  {
    group: "Symbol Rating",
    key: "SYMBOL_RATING_BAD_SCORE_THRESHOLD",
    type: "number",
    value: 35.0,
    default: 35.0,
    min: 0,
    max: 100,
    step: 1,
    description:
      "A symbol's score below this is rated BAD this cycle. Matches strategy_engine.py's own RISK REDUCE cutoff.",
  },
  {
    group: "Symbol Rating",
    key: "SYMBOL_RATING_AUTO_DROP_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Opt-in. When on, a non-held symbol rated BAD for SYMBOL_RATING_DROP_THRESHOLD_CYCLES cycles in a row is dropped from the Tracked Universe. A held position is never dropped.",
  },
  {
    group: "Symbol Rating",
    key: "SYMBOL_RATING_DROP_THRESHOLD_CYCLES",
    type: "number",
    value: 5,
    default: 5,
    min: 1,
    max: 100,
    step: 1,
    description: null,
  },
  // ---- Risk Gate ----
  {
    group: "Risk Gate",
    key: "MAX_CORRELATION",
    type: "number",
    value: 0.85,
    default: 0.85,
    min: 0,
    max: 1,
    step: 0.05,
    description:
      "Max absolute pairwise return correlation before a new position is blocked.",
  },
  {
    group: "Risk Gate",
    key: "DAILY_LOSS_LIMIT_PCT",
    type: "number",
    value: 0.02,
    default: 0.02,
    min: 0,
    max: 1,
    step: 0.005,
    description:
      "Halt new BUY orders when intraday P&L drops below this fraction of start-of-day equity.",
  },
  {
    group: "Risk Gate",
    key: "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION",
    type: "number",
    value: 0.005,
    default: 0.005,
    min: 0,
    max: 1,
    step: 0.001,
    description:
      "Pre-trade risk gate, paper ledgers: the largest share of a ledger's equity that may sit in positions with no live quote (valued at cost by the paper store) while risk-increasing orders still trade. Up to it, the gate writes those positions down to $0 (sizes against equity minus their value, counts their cost as adverse heat, and measures the daily loss from equity minus their value) and start-of-day equity is still recorded; above it, or when one is short or its value cannot be measured, risk-increasing orders are blocked as before. Exits always run. A value equal to the limit passes. Default 0.005 (0.5%), below DAILY_LOSS_LIMIT_PCT, since the daily loss check counts the unpriced value as a loss (execution/unpriced_marks.py, 2026-11-30). Only the paper store reports unpriced marks; the Robinhood queue never does.",
  },
  {
    group: "Risk Gate",
    key: "MAX_ORDER_RATE_PER_MIN",
    type: "number",
    value: 10,
    default: 10,
    min: 1,
    max: 1000,
    step: 1,
    description: "Maximum order submissions in any 60-second rolling window.",
  },
  {
    group: "Regime Model",
    key: "HMM_RISK_OFF_BLOCK_THRESHOLD",
    type: "number",
    value: 0.8,
    default: 0.8,
    min: 0,
    max: 1,
    step: 0.05,
    description:
      "Block new long orders when HMM risk-off probability exceeds this. The Gaussian HMM models the underlying market regime. A higher value means the system is less likely to block trades (more aggressive), while a lower value makes it more sensitive to volatility and bear market conditions, halting long entries sooner.",
  },
  {
    group: "Regime Model",
    key: "HMM_N_STATES",
    type: "number",
    value: 3,
    default: 3,
    min: 2,
    max: 10,
    step: 1,
    description:
      "Number of hidden states for the Gaussian HMM regime detector (bull/sideways/bear). A 3-state model typically classifies high, medium, and low volatility regimes. Changing this alters the fundamental clustering behavior of the regime model.",
  },
  {
    group: "Regime Model",
    key: "HMM_RETRAIN_FREQ_DAYS",
    type: "number",
    value: 7,
    default: 7,
    min: 1,
    max: 30,
    step: 1,
    description:
      "Minimum days between HMM refits; fit() calls within this window of the last real fit are no-ops. A lower number means the model adapts faster to sudden market shifts (like flash crashes), but increases computational overhead and may cause temporary over-sensitivity to noise.",
  },
  // 2026-11-21: the calibrated-measure parameters (#1227), served by the
  // live /settings/tunables "Regime Model" group with the same bounds.
  {
    group: "Regime Model",
    key: "HMM_CALIBRATION_TEMPERATURE",
    type: "number",
    value: 20.0,
    default: 20.0,
    min: 1,
    max: 128,
    step: 1,
    description:
      "Temperature T (>= 1.0) for the calibrated HMM measure: each row's emission log-likelihood is divided by T before the forward pass. Default 20 (2026-11-25, the validated V3X cell; 64 on 11-23..11-25) undoes the evidence inflation of the persistent level features; 1.0 = no tempering. Used only when HMM_REGIME_CALIBRATION_ENABLED is True.",
  },
  // 2026-11-23: transition floor, served by the live "Regime Model" group.
  {
    group: "Regime Model",
    key: "HMM_CALIBRATION_TRANSITION_FLOOR",
    type: "number",
    value: 0.03,
    default: 0.03,
    min: 0,
    max: 0.5,
    step: 0.01,
    description:
      "Floor eps (0..0.5) mixed into the HMM transition matrix for the calibrated measure: (1 - eps) * A + eps / n_states, so no regime is absorbing. 0 = the fitted matrix. Used only when HMM_REGIME_CALIBRATION_ENABLED is True.",
  },
  // 2026-11-23: the HMM credit series, served by the live "Regime Model" group.
  {
    group: "Regime Model",
    key: "HMM_CREDIT_SPREAD_SERIES",
    type: "enum",
    value: "BAA10Y",
    default: "BAA10Y",
    options: ["BAA10Y", "BAMLH0A0HYM2"],
    description:
      "FRED series the HMM uses as its credit spread while HMM_CREDIT_SPREAD_FEATURE_ENABLED. BAA10Y (Moody's Baa minus 10y Treasury, since 1986) is the default since 2026-11-23: FRED serves only ~3 years of the ICE high-yield OAS (BAMLH0A0HYM2), so with it the validation replay had an HMM reading on 10.8% of 2007-2026 days (none before 2024-04). BAA10Y tracks HY OAS changes (21d-change corr 0.67) more than its level (0.40). See docs/regime_model_tuning_guide.md.",
  },
  {
    group: "Regime Model",
    key: "HMM_CALIBRATION_SMOOTHING_SESSIONS",
    type: "number",
    value: 1,
    default: 1,
    min: 1,
    max: 20,
    step: 1,
    description:
      "Number k (1..20) of most recent completed sessions whose filtered HMM posteriors are averaged for the calibrated measure. 1 = the last session only. Used only when HMM_REGIME_CALIBRATION_ENABLED is True.",
  },
  {
    group: "Regime Model",
    key: "HMM_SIDEWAYS_RISK_WEIGHT",
    type: "number",
    value: 0.5,
    default: 0.5,
    min: 0,
    max: 1,
    step: 0.05,
    description:
      "Weight w (0..1) of the 'sideways' state in the calibrated HMM risk score: risk_on = 1 - (w * P(sideways) + P(bear)). Used only when HMM_REGIME_CALIBRATION_ENABLED is True.",
  },
  {
    group: "Risk Gate",
    key: "RISK_GATE_ENFORCE_MARKET_HOURS",
    type: "boolean",
    value: true,
    default: true,
    description: "Block orders outside NYSE RTH (09:30–16:00 ET).",
  },
  {
    group: "Risk Gate",
    key: "META_LABEL_MIN_CONFIDENCE",
    type: "number",
    value: 0.4,
    default: 0.4,
    min: 0,
    max: 1,
    step: 0.05,
    description:
      "Minimum meta-label probability for a primary signal to contribute to sizing. If predict_proba < META_LABEL_MIN_CONFIDENCE, the meta_label_composite is forced to 0.0 (position zeroed for the cycle).",
  },
  {
    group: "Risk Gate",
    key: "DRY_RUN",
    type: "boolean",
    value: false,
    default: false,
    description: "Log orders but do not submit to broker.",
  },
  {
    group: "Risk Gate", key: "EXECUTION_PRIORITY_QUEUE_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Opt-in: route OrderIntents through execution/priority_queue.py's leaky-bucket priority queue before submission, prioritizing risk-reducing (SELL/TRIM) intents over new BUYs when nearing the submission-rate budget. Does NOT replace or bypass MAX_ORDER_RATE_PER_MIN's hard cap (execution/risk_gate.py) or execution/kill_switch.py -- both remain the sole authorization gate, checked at submission exactly as before. False (default) preserves the exact current sequential per-row submission order -- matches the FORECAST_USE_GARCH_SIGMA opt-in convention.",
  },
  {
    group: "Risk Gate", key: "EXECUTION_QUEUE_LEAK_RATE_PER_SEC", type: "number",
    value: 2.0, default: 2.0, min: 0.0, max: 100.0, step: 0.5,
    description: "Leaky-bucket drain rate (order submissions/sec) when EXECUTION_PRIORITY_QUEUE_ENABLED=true. Only paces submission ordering within a single cycle's queue drain. The drain never runs faster than 0.9 x MAX_ORDER_RATE_PER_MIN / 60 (execution/priority_queue.py::effective_leak_rate), so orders are not refused and dropped by that 60s rolling-window cap; <= 0 disables pacing.",
  },
  {
    group: "Risk Gate", key: "FLATTEN_ON_KILL", type: "boolean",
    value: false, default: false,
    description: "Log CRITICAL position-flatten reminder when kill switch activates.",
  },
  // ---- Forecasting ----
  {
    group: "Forecasting",
    key: "FORECAST_USE_GARCH_SIGMA",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Use the GJR-GARCH(1,1) volatility estimate (annualized, converted to daily via /sqrt(252)) as the Monte Carlo sigma instead of naive historical stdev. False restores the pre-GARCH log-return-std behavior.",
  },
  {
    group: "Forecasting",
    key: "FORECAST_PROPHET_WEIGHT",
    type: "number",
    value: 0.25,
    default: 0.25,
    min: 0,
    max: 1,
    step: 0.05,
    description:
      "Weight given to the Prophet 30-day forecast when blending it into the static ensemble at the 30-day horizon: final = base*(1-w) + prophet*w. 0.0 disables Prophet's influence on the blend.",
  },
  {
    group: "Forecasting",
    key: "FORECAST_SKILL_WEIGHTING_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Opt-in activation of inverse-RMSE skill-weighted multi-model forecast blending (ARIMA / Monte Carlo / Holt-Winters weighted by recent realized accuracy via forecasting.forecast_tracker.ForecastTracker). When False (the default) the static sector-preference blend is used unchanged.",
  },
  {
    group: "Forecasting",
    key: "FORECAST_SKILL_WINDOW_DAYS",
    type: "number",
    value: 180,
    default: 180,
    min: 1,
    max: 3650,
    step: 1,
    description:
      "Rolling window (calendar days) over which per-model RMSE is computed for inverse-skill forecast blending. Increase for stability; decrease for faster adaptation.",
  },
  {
    group: "Forecasting",
    key: "FORECAST_MODEL_PERSISTENCE_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Opt-in: persist the trained Prophet model to disk per ticker instead of retraining from scratch every cycle.",
  },
  {
    group: "Forecasting",
    key: "FORECAST_MODEL_RETRAIN_DAYS",
    type: "number",
    value: 7,
    default: 7,
    min: 1,
    max: 3650,
    step: 1,
    description:
      "Days a persisted Prophet model artifact remains valid before the next generate_forecast() call for that ticker triggers a fresh fit. Only consulted when FORECAST_MODEL_PERSISTENCE_ENABLED=True.",
  },
  {
    group: "Forecasting",
    key: "BETA_LOOKBACK_DAYS",
    type: "number",
    value: 504,
    default: 504,
    min: 1,
    max: 3650,
    step: 1,
    description:
      "Trailing calendar days of daily returns used to compute beta in the Yahoo-derived fundamentals engine (Cov(stock,SPY)/Var(SPY)). ~2 years.",
  },
  {
    group: "Forecasting", key: "LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Opt-in: LGBMCrossSectionalRanker.train() calls CombinatorialPurgedCV.split() directly on the (date, ticker) MultiIndex panel (PR #648's native MultiIndex support) instead of flattening to a date-only index first before purging/embargoing. Default False preserves today's exact flatten-path behavior for every existing caller -- train()'s own use_native_multiindex_cv kwarg always overrides this when explicitly passed. The native path additionally REQUIRES an explicit t1 (raises ValueError otherwise), while the flatten path keeps silently synthesizing a default t1 when none is supplied.",
  },
  // ---- Market Data ----
  {
    // Honest absent value: settings.py's real default IS None (auto-select
    // by key availability) -- never fabricated as "fmp"/"yfinance".
    group: "Market Data",
    key: "MARKET_DATA_PROVIDER",
    type: "enum",
    value: null,
    default: null,
    options: ["fmp", "yfinance"],
    description:
      "Force a specific market-data backend: 'fmp' or 'yfinance'. When unset the platform auto-selects based on key availability. Setting FMP_API_KEY alone NEVER auto-elects FMP: FMP is chosen only by explicitly setting this to 'fmp', so an operator who adds the key to enable the analyst or earnings feed does not silently have their quote/bars source change underneath them. FMP quotes/bars additionally require FMP_QUOTES_ENABLED / FMP_BARS_ENABLED (the two-gate convention).",
  },
  {
    group: "Market Data",
    key: "MARKET_DATA_QUOTE_TTL_SECONDS",
    type: "number",
    value: 30,
    default: 30,
    min: 0,
    max: 86400,
    step: 1,
    description:
      "In-process quote cache TTL in seconds (never persisted to disk).",
  },
  {
    group: "Market Data",
    key: "MARKET_DATA_BARS_TTL_SECONDS",
    type: "number",
    value: 900,
    default: 900,
    min: 0,
    max: 86400,
    step: 1,
    description:
      "In-process OHLCV intraday-bars cache TTL in seconds (never persisted to disk).",
  },
  {
    group: "Market Data",
    key: "FUNDAMENTALS_SOURCE",
    type: "enum",
    value: "yahoo",
    default: "yahoo",
    options: ["yahoo", "yfinance_info", "fmp"],
    description:
      "Primary fundamentals backend: 'yahoo' (statement-derived, default), 'yfinance_info' (raw .info fallback), or 'fmp' (Financial Modeling Prep — see section 25). Setting FMP_API_KEY alone NEVER auto-elects FMP: it must be chosen explicitly here, so adding the key for one feed cannot silently change what every valuation metric is computed from. 'fmp' additionally requires FMP_FUNDAMENTALS_ENABLED=true (the two-gate convention); with either half missing the Yahoo path is used, exactly as today.",
  },
  {
    group: "Market Data", key: "HISTORICAL_STORE_ENABLED", type: "boolean",
    value: true, default: true,
    description: "Master flag for HistoricalStore DB routing. When True, OHLCV bars and account snapshots are read from / written to quant_platform.db. First call for a symbol = full BARS_BACKFILL_DAYS backfill; subsequent calls = delta only. Set False to reproduce pre-Tier-2.3 behavior (all fetches go directly to the live provider).",
  },
  // ---- Runtime & Ops ----
  {
    group: "Runtime & Ops",
    key: "LOG_LEVEL",
    type: "enum",
    value: "INFO",
    default: "INFO",
    options: ["DEBUG", "INFO", "WARNING", "ERROR"],
    description: null,
  },
  {
    group: "Runtime & Ops",
    key: "ADVISORY_REUSE_PIPELINE_COMPUTE",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Opt-in, OUTPUT-CHANGING: main_orchestrator.py's advisory overlay reuses run_pipeline's already-computed GARCH/forecast values for that ticker instead of independently refitting a second time. When False (the default), every advisory-overlay call refits independently, reproducing the exact pre-dedup behavior.",
  },
  {
    group: "Runtime & Ops",
    key: "ADVISORY_ONLY",
    type: "boolean",
    value: true,
    default: true,
    description:
      "When True, ALL broker order submission is suppressed. The pipeline still runs end-to-end (signals, sizing, HTML report, JSON payload) but order execution returns immediately. Set False ONLY when broker execution is intentionally re-enabled.",
  },
  {
    group: "Runtime & Ops", key: "ROBINHOOD_AUTO_REFRESH_ENABLED", type: "boolean",
    value: false, default: false,
    description: "When True, fetch_account_snapshot() automatically re-logs-in to Robinhood whenever the cached snapshot exceeds max_age_hours. Default False: device-approval login needs a human to tap approve, so an unattended background attempt can never succeed — live login only happens when explicitly forced (the webapp's Connect/Refresh flows, or the daemon's ROBINHOOD_SCHEDULED_LOGIN_ENABLED weekday-morning login); all other callers get the cached snapshot regardless of staleness.",
  },
  {
    group: "Runtime & Ops", key: "RUNTIME_FLAGS_REFRESH_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Periodically re-check output/runtime_flags.json for changes written by another process and apply them onto this daemon's live settings. False (default) preserves today's exact behavior -- a cross-process write only takes effect on next restart.",
  },
  {
    group: "Runtime & Ops", key: "RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS", type: "number",
    value: 30, default: 30, min: 1, max: 3600, step: 1,
    description: "Seconds between the orchestrator daemon's checks of output/runtime_flags.json for cross-process changes. Only consulted when RUNTIME_FLAGS_REFRESH_ENABLED is True.",
  },
  {
    group: "Runtime & Ops",
    key: "DAEMON_SHUTDOWN_TIMEOUT_SECONDS",
    type: "number",
    value: 25.0,
    default: 25.0,
    description: "Total seconds budgeted for the orchestrator daemon's graceful teardown (Control API + Pilots API drain, timer-thread join, final in-flight-run poll). Does not wait out an in-flight pipeline cycle. Must stay below the outer supervisor timeouts (launch_app.command, launchd ExitTimeOut, systemd TimeoutStopSec) or shutdown gets worse, not better.",
    min: 1.0,
    max: 300.0,
    step: 1.0,
  },
  {
    group: "Runtime & Ops",
    key: "PIPELINE_STALL_ALERT_SECONDS",
    type: "number",
    value: 3600,
    default: 3600,
    description: "Threshold (seconds) of no progress.json update while state='running' before the stall alert fires. Set well above DATA_FETCH_TASK_TIMEOUT_SECONDS's worst case and any legitimate single pipeline-stage duration -- still two orders of magnitude below the multi-hour/multi-day hang this was added to catch. Raised from the original 1800 to 3600 on 2026-08-27, in lockstep with PIPELINE_STEP_TIMEOUT_SECONDS's 900->1800 bump (see that field's own description for the incident that prompted it) -- kept at exactly 2x PIPELINE_STEP_TIMEOUT_SECONDS to preserve the original design margin: the per-step timeout should always fire, and let the daemon reschedule, well before this stall alert would ever need to.",
    min: 60,
    max: 86400,
    step: 60,
  },
  // ---- Advanced / Config (the keys the retired Streamlit tab's own
  // _SETTINGS_LAYOUT, gui/panels/settings_manager.py:36-77, already served) ----
  {
    group: "Advanced / Config",
    key: "PROMPT_REGISTRY_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch. False (default) → baseline-only, zero network calls. Set True to enable remote manifest fetch and cache.",
  },
  {
    group: "Advanced / Config",
    key: "PROMPT_REGISTRY_BACKEND",
    type: "string",
    value: "http",
    default: "http",
    description:
      "Storage backend: 'http' (default, protected HTTPS endpoint), 'local' (LocalJSONStore from a file path), or 'firestore' (lazy import).",
  },
  {
    group: "Advanced / Config",
    key: "ORCHESTRATOR_EXTENDED_HOURS_ONLY",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Skip automatic interval-triggered pipeline cycles (the daemon's timer) outside the 4am-8pm ET weekday window (shared.market_hours.is_extended_hours) -- not strict 9:30-16:00 RTH. Manual/on-demand triggers (webapp buttons, API calls) are never gated. No holiday calendar is applied (same known limitation as is_us_market_open); default True fixes previously-unconditional 24/7 automatic runs.",
  },
  {
    group: "Advanced / Config",
    key: "CORS_ALLOWED_ORIGINS",
    type: "string",
    value:
      '["http://localhost:3000", "http://localhost:5173", "http://127.0.0.1:5173"]',
    default:
      '["http://localhost:3000", "http://localhost:5173", "http://127.0.0.1:5173"]',
    description:
      'Allowed browser origins for the read-only State API / Pilots API CORS policy. JSON array in .env, e.g. ["http://localhost:3000", "https://app.example.com"].',
  },
  {
    key: "USE_DUAL_MOMENTUM_OVERLAY",
    value: true,
    default: true,
    type: "boolean",
    description:
      "When True, the Dual Momentum allocator pre-screens the ticker list each run. If the allocator selects the safe asset (BIL), tickers in the risky universes (SPY, VEU) have their Kelly Target set to 0.0.",
    group: "Position Sizing",
  },
  {
    key: "DUAL_MOMENTUM_SAFE_ASSET",
    value: "BIL",
    default: "BIL",
    type: "string",
    description:
      "Ticker used as the safe/defensive asset in the Dual Momentum overlay.",
    group: "Position Sizing",
  },
  {
    key: "DUAL_MOMENTUM_RISKY_ASSETS",
    value: '["SPY", "VEU"]',
    default: '["SPY", "VEU"]',
    type: "string",
    description:
      "Risky ETFs compared in the Dual Momentum cross-sectional filter.",
    group: "Position Sizing",
  },
  {
    key: "EXECUTION_PRIORITY_QUEUE_ENABLED",
    value: false,
    default: false,
    type: "boolean",
    description:
      "Opt-in: route OrderIntents through execution/priority_queue.py's leaky-bucket priority queue before submission, prioritizing risk-reducing (SELL/TRIM) intents over new BUYs when nearing the submission-rate budget. Does NOT replace or bypass MAX_ORDER_RATE_PER_MIN's hard cap (execution/risk_gate.py) or execution/kill_switch.py -- both remain the sole authorization gate, checked at submission exactly as before. False (default) preserves the exact current sequential per-row submission order -- matches the FORECAST_USE_GARCH_SIGMA opt-in convention.",
    group: "Risk Gate",
  },
  {
    key: "EXECUTION_QUEUE_LEAK_RATE_PER_SEC",
    value: 2.0,
    default: 2.0,
    type: "number",
    description:
      "Leaky-bucket drain rate (order submissions/sec) when EXECUTION_PRIORITY_QUEUE_ENABLED=true. Only paces submission ordering within a single cycle's queue drain. The drain never runs faster than 0.9 x MAX_ORDER_RATE_PER_MIN / 60 (execution/priority_queue.py::effective_leak_rate), so orders are not refused and dropped by that 60s rolling-window cap; <= 0 disables pacing.",
    group: "Risk Gate",
  },
  {
    key: "FLATTEN_ON_KILL",
    value: false,
    default: false,
    type: "boolean",
    description:
      "Log CRITICAL position-flatten reminder when kill switch activates.",
    group: "Risk Gate",
  },
  {
    key: "LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED",
    value: false,
    default: false,
    type: "boolean",
    description:
      "Opt-in: LGBMCrossSectionalRanker.train() calls CombinatorialPurgedCV.split() directly on the (date, ticker) MultiIndex panel (PR #648's native MultiIndex support) instead of flattening to a date-only index first before purging/embargoing. Default False preserves today's exact flatten-path behavior for every existing caller -- train()'s own use_native_multiindex_cv kwarg always overrides this when explicitly passed (True or False); this setting is only consulted when a caller leaves that kwarg unset (None). The native path additionally REQUIRES an explicit t1 (raises ValueError otherwise) -- CombinatorialPurgedCV cannot safely synthesize a default t1 across a MultiIndex -- while the flatten path keeps silently synthesizing a 'next row' default t1 when none is supplied, exactly as it always has.",
    group: "Forecasting",
  },
  {
    key: "HISTORICAL_STORE_ENABLED",
    value: true,
    default: true,
    type: "boolean",
    description:
      "Master flag for HistoricalStore DB routing. When True, OHLCV bars and account snapshots are read from / written to quant_platform.db. First call for a symbol = full BARS_BACKFILL_DAYS backfill; subsequent calls = delta only. Set False to reproduce pre-Tier-2.3 behavior (all fetches go directly to the live provider).",
    group: "Market Data",
  },
  {
    key: "ROBINHOOD_AUTO_REFRESH_ENABLED",
    value: true,
    default: true,
    type: "boolean",
    description:
      "When True, fetch_account_snapshot() automatically re-logs-in to Robinhood whenever the cached snapshot exceeds max_age_hours. Default False: device-approval login needs a human to tap approve, so an unattended background attempt can never succeed — live login only happens when explicitly forced (the webapp's Connect/Refresh flows, or the daemon's ROBINHOOD_SCHEDULED_LOGIN_ENABLED weekday-morning login); all other callers get the cached snapshot regardless of staleness.",
    group: "Runtime & Ops",
  },
  {
    key: "RUNTIME_FLAGS_REFRESH_ENABLED",
    value: false,
    default: false,
    type: "boolean",
    description:
      "Periodically re-check output/runtime_flags.json for changes written by another process and apply them onto this daemon's live settings. False (default) preserves today's exact behavior -- a cross-process write only takes effect on next restart.",
    group: "Runtime & Ops",
  },
  {
    key: "RUNTIME_FLAGS_REFRESH_INTERVAL_SECONDS",
    value: 30,
    default: 30,
    type: "number",
    description:
      "Seconds between the orchestrator daemon's checks of output/runtime_flags.json for cross-process changes. Only consulted when RUNTIME_FLAGS_REFRESH_ENABLED is True.",
    group: "Runtime & Ops",
  },
  {
    key: "GRAVITY_REQUIRE_NATIVE",
    value: false,
    default: false,
    type: "boolean",
    description: "Require native implementation for Gravity Review Suite.",
    group: "Advanced / Config",
  },
  {
    key: "META_LABELING_ENABLED",
    value: true,
    default: true,
    type: "boolean",
    description:
      "Enable startup registration of trained meta-labelers into global_meta_registry (ml/meta_bootstrap.py). No-op when no saved model exists; set False to disable meta-labeling entirely.",
    group: "Advanced / Config",
  },
  {
    key: "NEWS_HISTORY_CAPTURE_ENABLED",
    value: true,
    default: true,
    type: "boolean",
    description:
      "When True, NewsCatalystSignal.pre_compute() writes each cycle's live news-sentiment scores to HistoricalStore's news_history table (via HistoricalStore.save_news_sentiment()), forward-archiving real point-in-time history so a genuine backtest becomes possible after enough history accumulates. No backtest reads this table yet. Dead-lettered: any capture failure is logged and never crashes the pipeline. Set False to disable forward-going capture entirely.",
    group: "Advanced / Config",
  },
  {
    key: "PIT_CAPTURE_ENABLED",
    value: true,
    default: true,
    type: "boolean",
    description:
      "When True, the orchestrator writes TODAY's cross-sectional PIT feature snapshot to ml/data/cache/ (via ml.data.store.PITFeatureStore) right after signal pre_compute, so the ML training panel accumulates real point-in-time snapshots for future incremental retrains. Dead-lettered: any capture failure is logged and never crashes the pipeline. Set False to disable forward-going capture entirely.",
    group: "Advanced / Config",
  },
  {
    key: "SENTIMENT_AUDIT_ENABLED",
    value: true,
    default: true,
    type: "boolean",
    description:
      "When True, sentiment-ingestion sources write each ingested document to HistoricalStore's sentiment_ingestion_audit table (via HistoricalStore.save_sentiment_documents()) -- the per-document point-in-time archive underlying the credibility-weighted sentiment signal (Sentiment Pipeline Phase 2+). Same on/off shape as NEWS_HISTORY_CAPTURE_ENABLED. Dead-lettered: any capture failure is logged and never crashes the pipeline. Has no effect while SENTIMENT_INGESTION_ENABLED is False (nothing is ever fetched to archive in the first place).",
    group: "Advanced / Config",
  },
  {
    key: "SENTIMENT_DESENTENCIZE_ENABLED",
    value: false,
    default: false,
    type: "boolean",
    description:
      "When True, ingested document text has periods replaced with semicolons before FinBERT scoring (a real but marginal trick to discourage sentence-boundary truncation on run-on social posts). Off by default: it can corrupt numerics ($4.50), cashtags ($AAPL), and abbreviations (U.S.) -- see tests/test_sentiment_sources.py's desentencize-safety cases before enabling.",
    group: "Advanced / Config",
  },
  {
    key: "EXCURSION_INTRADAY_ENABLED",
    value: false,
    default: false,
    type: "boolean",
    description:
      "Opt-in (Phase-1 audit item B2): evaluation_engine.calculate_edge_ratio consumes hourly bars (MarketDataProvider.get_intraday_bars(..., interval='1h')) over the trade hold window instead of daily bars, for finer Maximum Favorable/Adverse Excursion (MFE/MAE) resolution on same-day or short holds. Daily bars are already genuine (not fabricated) and adequate for multi-day holds; this only adds intraday precision. Any hourly-fetch failure (provider error, unsupported interval, empty result) degrades to the existing daily-bar path rather than raising -- never blocks the excursion calculation. False (the default) reproduces pre-existing daily-only behavior exactly -- matches the FORECAST_USE_GARCH_SIGMA opt-in convention.",
    group: "Advanced / Config",
  },
  {
    key: "VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED",
    value: false,
    default: false,
    type: "boolean",
    description:
      "Opt-in fix for validation/metrics.py::deflated_sharpe_ratio's n_trials<=1 shortcut, which unconditionally returns 1.0 (a perfect deflated Sharpe) for any single-trial strategy instead of actually computing the DSR test statistic -- so a strategy with only one configuration always passes the 'DSR > 0.95' deployability gate regardless of how weak its observed Sharpe, skew, or kurtosis actually are. This bug is directly relied on today by 5 STRATEGY_REGISTRY strategies that hit DSR=1.000 exactly via this shortcut -- multifactor_lowvol_size, garch_vol_target, cross_sectional_momentum, relative_strength_xsec, timeseries_momentum (confirmed in docs/VALIDATION_STRATEGY_FIX_LOG.md) -- and are currently recorded deployable=True, so the corrected math ships opt-in rather than silently changing any currently-recorded verdict. False (the default) reproduces the pre-existing `return 1.0` shortcut byte-for-byte. True sets sr_0 = 0.0 (mathematically correct: with genuinely only one trial there is no multiple-testing selection-bias penalty to deflate for) and falls through to compute the REAL z_stat/norm.cdf from the actual sr_observed/skew/kurtosis/n_observations, instead of short-circuiting to a hardcoded perfect pass. Flipping this on requires a follow-up session with live-market data access to re-run scripts/refresh_validations.py against the 5 strategies named above and update docs/VALIDATION_STRATEGY_FIX_LOG.md before this can ever change what's actually live -- exactly like this codebase's other opt-in correctness levers (e.g. VALIDATION_HARNESS_OOS_GATE_ENABLED above).",
    group: "Advanced / Config",
  },
  {
    key: "VALIDATION_HARNESS_OOS_GATE_ENABLED",
    value: false,
    default: false,
    type: "boolean",
    description:
      "Opt-in fix for StrategyValidationHarness's deployability gate. Two related integrity gaps: (1) report.sharpe/max_dd/sortino/calmar/hit_rate/avg_trade_pct/turnover were computed from self.strategy_fn(X, y, X, y) -- a 'test' set IDENTICAL to the training set, i.e. an IN-SAMPLE number feeding the 'net-of-cost Sharpe > 0.5' / 'MaxDD < 30%' deployability criteria -- while only PBO/DSR were genuinely out-of-sample (via CombinatorialPurgedCV). (2) CombinatorialPurgedCV's own DSR/PBO Sharpes were computed on GROSS (cost-free) returns even though the in-sample Sharpe/MaxDD leg applied _apply_cost_model's turnover-scaled cost -- an inconsistent cost basis between the two gate legs. When True, run_cpcv_evaluation applies the same turnover-scaled cost model to every CPCV path's train/test returns before any Sharpe/PBO/DSR/drawdown statistic is computed from them, and the harness's reported sharpe/max_dd/sortino/calmar/hit_rate/avg_trade_pct/turnover become the MEAN of each metric computed independently on every CPCV path's own genuinely held-out (purged+embargoed) OOS returns for the DSR-selected strategy, instead of the full-sample in-sample fit -- see run_cpcv_evaluation's docstring for why this is a per-path mean rather than one concatenated equity curve (CPCV's combinatorial test blocks are deliberately reused across paths). equity_curve/benchmark_curve/macro_benchmark_curve are UNCHANGED either way (still the full-sample series) -- a single non-overlapping OOS equity curve needs the AFML CPCV backtest-path-recombination algorithm, not implemented here (a real, separate follow-up, not silently faked). False (the default) reproduces pre-existing behavior exactly: every currently-recorded docs/VALIDATION_STRATEGY_FIX_LOG.md PBO/DSR/Sharpe/MaxDD baseline for the registered STRATEGY_REGISTRY fleet was measured with this flag off, and this sandboxed dev/CI environment has no live-market network access to re-verify the fleet against the corrected numbers -- flipping this on requires re-running scripts/refresh_validations.py against live data and updating that log, exactly like this codebase's other opt-in correctness levers.",
    group: "Advanced / Config",
  },
  {
    group: "Advanced / Config", key: "GRAVITY_REQUIRE_NATIVE", type: "boolean",
    value: false, default: false,
    description: "Require native implementation for Gravity Review Suite.",
  },
  // ---- ML, Data Capture & Audit ----
  {
    group: "ML, Data Capture & Audit", key: "META_LABELING_ENABLED", type: "boolean",
    value: true, default: true,
    description: "Enable startup registration of trained meta-labelers into global_meta_registry (ml/meta_bootstrap.py). No-op when no saved model exists; set False to disable meta-labeling entirely.",
  },
  {
    group: "ML, Data Capture & Audit", key: "NEWS_HISTORY_CAPTURE_ENABLED", type: "boolean",
    value: true, default: true,
    description: "When True, NewsCatalystSignal.pre_compute() writes each cycle's live news-sentiment scores to HistoricalStore's news_history table (via HistoricalStore.save_news_sentiment()), forward-archiving real point-in-time history so a genuine backtest becomes possible after enough history accumulates. No backtest reads this table yet. Dead-lettered: any capture failure is logged and never crashes the pipeline. Set False to disable forward-going capture entirely.",
  },
  {
    group: "ML, Data Capture & Audit", key: "PIT_CAPTURE_ENABLED", type: "boolean",
    value: true, default: true,
    description: "When True, the orchestrator writes TODAY's cross-sectional PIT feature snapshot to ml/data/cache/ (via ml.data.store.PITFeatureStore) right after signal pre_compute, so the ML training panel accumulates real point-in-time snapshots for future incremental retrains. Dead-lettered: any capture failure is logged and never crashes the pipeline. Set False to disable forward-going capture entirely.",
  },
  {
    group: "ML, Data Capture & Audit", key: "SENTIMENT_AUDIT_ENABLED", type: "boolean",
    value: true, default: true,
    description: "When True, sentiment-ingestion sources write each ingested document to HistoricalStore's sentiment_ingestion_audit table (via HistoricalStore.save_sentiment_documents()) -- the per-document point-in-time archive underlying the credibility-weighted sentiment signal. Same on/off shape as NEWS_HISTORY_CAPTURE_ENABLED. Dead-lettered: any capture failure is logged and never crashes the pipeline. Has no effect while SENTIMENT_INGESTION_ENABLED is False (nothing is ever fetched to archive in the first place).",
  },
  {
    group: "ML, Data Capture & Audit", key: "SENTIMENT_DESENTENCIZE_ENABLED", type: "boolean",
    value: false, default: false,
    description: "When True, ingested document text has periods replaced with semicolons before FinBERT scoring (a real but marginal trick to discourage sentence-boundary truncation on run-on social posts). Off by default: it can corrupt numerics ($4.50), cashtags ($AAPL), and abbreviations (U.S.) -- see tests/test_sentiment_sources.py's desentencize-safety cases before enabling.",
  },
  {
    group: "ML, Data Capture & Audit", key: "EXCURSION_INTRADAY_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Opt-in (Phase-1 audit item B2): evaluation_engine.calculate_edge_ratio consumes hourly bars (MarketDataProvider.get_intraday_bars(..., interval='1h')) over the trade hold window instead of daily bars, for finer Maximum Favorable/Adverse Excursion (MFE/MAE) resolution on same-day or short holds. Daily bars are already genuine (not fabricated) and adequate for multi-day holds; this only adds intraday precision. Any hourly-fetch failure degrades to the existing daily-bar path rather than raising -- never blocks the excursion calculation. False (the default) reproduces pre-existing daily-only behavior exactly -- matches the FORECAST_USE_GARCH_SIGMA opt-in convention.",
  },
  // ---- Validation Gates ----
  {
    group: "Validation Gates", key: "VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Opt-in fix for validation/metrics.py::deflated_sharpe_ratio's n_trials<=1 shortcut, which unconditionally returns 1.0 (a perfect deflated Sharpe) for any single-trial strategy instead of actually computing the DSR test statistic -- so a strategy with only one configuration always passes the 'DSR > 0.95' deployability gate regardless of how weak its observed Sharpe, skew, or kurtosis actually are. This bug is directly relied on today by 5 STRATEGY_REGISTRY strategies that hit DSR=1.000 exactly via this shortcut (confirmed in docs/VALIDATION_STRATEGY_FIX_LOG.md) and are currently recorded deployable=True, so the corrected math ships opt-in rather than silently changing any currently-recorded verdict. False (the default) reproduces the pre-existing `return 1.0` shortcut byte-for-byte. True sets sr_0 = 0.0 and falls through to compute the REAL z_stat/norm.cdf from the actual sr_observed/skew/kurtosis/n_observations, instead of short-circuiting to a hardcoded perfect pass. Flipping this on requires a follow-up session with live-market data access to re-run scripts/refresh_validations.py against the 5 strategies named above and update docs/VALIDATION_STRATEGY_FIX_LOG.md before this can ever change what's actually live.",
  },
  {
    group: "Validation Gates", key: "VALIDATION_HARNESS_OOS_GATE_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Opt-in fix for StrategyValidationHarness's deployability gate: report.sharpe/max_dd/sortino/calmar/hit_rate/avg_trade_pct/turnover were computed from an in-sample 'test' set identical to the training set, while only PBO/DSR were genuinely out-of-sample (via CombinatorialPurgedCV); CPCV's own DSR/PBO Sharpes were also computed on gross (cost-free) returns, an inconsistent cost basis vs. the in-sample leg. When True, run_cpcv_evaluation applies the same turnover-scaled cost model to every CPCV path's train/test returns before any Sharpe/PBO/DSR/drawdown statistic is computed, and the harness's reported metrics become the MEAN of each metric computed independently on every CPCV path's own genuinely held-out (purged+embargoed) OOS returns, instead of the full-sample in-sample fit. equity_curve/benchmark_curve/macro_benchmark_curve are unchanged either way (still the full-sample series). False (the default) reproduces pre-existing behavior exactly: every currently-recorded docs/VALIDATION_STRATEGY_FIX_LOG.md PBO/DSR/Sharpe/MaxDD baseline for the registered STRATEGY_REGISTRY fleet was measured with this flag off, and this sandboxed dev/CI environment has no live-market network access to re-verify the fleet against the corrected numbers.",
  },
  // ---- RLHF Calibration ----
  {
    group: "RLHF Calibration", key: "RLHF_CALIBRATION_AUTO_APPROVE_ENABLED", type: "boolean",
    value: false, default: false,
    description: "When True, a proposal whose confidence clears RLHF_CALIBRATION_CONFIDENCE_THRESHOLD is marked reviewed automatically (auto_approved=True, human_rating stays null -- never a fabricated rating) instead of waiting for a human. Default False: this changes what counts as 'reviewed' without a human in the loop, so it stays opt-in rather than defaulting on like RLHF_CALIBRATION_ENABLED.",
  },
  {
    group: "RLHF Calibration", key: "RLHF_CALIBRATION_CONFIDENCE_THRESHOLD", type: "number",
    value: 0.8, default: 0.8, min: 0.0, max: 1.0, step: 0.05,
    description: "Confidence [0,1] at or above which a new proposal is auto-approved (skips mandatory human review) when RLHF_CALIBRATION_AUTO_APPROVE_ENABLED is True.",
  },
  {
    group: "RLHF Calibration", key: "RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED", type: "boolean",
    value: false, default: false,
    description: "When True, a proposal that receives a 5-star human_rating is automatically appended to the SFT JSONL export the moment the review is submitted, instead of requiring a separate POST /rlhf/export-sft call. Default False (opt-in).",
  },
];

function readOverrides(
  storageKey: string,
): Record<string, number | boolean | string> {
  try {
    const raw = localStorage.getItem(storageKey);
    return raw
      ? (JSON.parse(raw) as Record<string, number | boolean | string>)
      : {};
  } catch {
    return {};
  }
}

function readDrift(storageKey: string): string[] {
  try {
    const raw = localStorage.getItem(storageKey);
    return raw ? (JSON.parse(raw) as string[]) : [];
  } catch {
    return [];
  }
}

// Shared by every mock `/settings/*` editor (general tunables, sentiment,
// sector-selection) -- each passes its own defs list + a dedicated pair of
// localStorage keys so their overrides/drift never collide.
function buildTunablesResponse(
  defs: MockTunableDef[],
  overridesKey: string,
  driftKey: string,
): TunablesResponse {
  const ov = readOverrides(overridesKey);
  const groups: TunablesResponse["groups"] = [];
  for (const def of defs) {
    let group = groups.find((g) => g.name === def.group);
    if (!group) {
      group = { name: def.group, fields: [] };
      groups.push(group);
    }
    const field: TunableField = {
      key: def.key,
      value: def.key in ov ? ov[def.key] : def.value,
      type: def.type,
      default: def.default,
      description: def.description,
    };
    if (def.min !== undefined) field.min = def.min;
    if (def.max !== undefined) field.max = def.max;
    if (def.step !== undefined) field.step = def.step;
    if (def.options !== undefined) field.options = def.options;
    field.liveness = mockLiveness(def.key);
    group.fields.push(field);
  }
  const driftKeys = readDrift(driftKey);
  // Roll the per-field states up exactly as `settings_meta.summarize_applies`
  // does: the shared state when they all agree, "mixed" when they don't.
  const counts: Record<AppliesState, number> = {
    immediately: 0,
    next_daemon_restart: 0,
    no_effect: 0,
    env_pinned: 0,
  };
  for (const g of groups) {
    for (const f of g.fields) {
      if (f.liveness) counts[f.liveness.applies] += 1;
    }
  }
  const present = (Object.keys(counts) as AppliesState[]).filter(
    (s) => counts[s] > 0,
  );
  const summary: AppliesSummary =
    present.length === 1
      ? present[0]
      : present.length === 0
        ? "next_daemon_restart"
        : "mixed";
  return {
    applies: summary,
    applies_counts: counts,
    groups,
    env_drift: driftKeys.length
      ? {
          detected: true,
          keys: driftKeys,
          note:
            "An .env write is pending — the API and daemon are still running the " +
            "previous values. Restart to apply.",
        }
      : { detected: false, keys: [], note: "" },
  };
}

function applyTunablesGeneric(
  values: Record<string, number | boolean | string>,
  defs: MockTunableDef[],
  overridesKey: string,
  driftKey: string,
  confirm: Record<string, string> = {},
): TunablesUpdateResult {
  const written: Record<string, number | boolean | string> = {};
  const rejected: Record<string, string> = {};
  const byKey = new Map(defs.map((d) => [d.key, d]));
  for (const [key, val] of Object.entries(values)) {
    const def = byKey.get(key);
    if (!def) {
      rejected[key] = "unknown_key: not a recognized tunable.";
      continue;
    }
    if (def.type === "number") {
      const n = typeof val === "number" ? val : Number(val);
      if (!Number.isFinite(n)) {
        rejected[key] = "type_mismatch: expected a number.";
        continue;
      }
      if (
        (def.min !== undefined && n < def.min) ||
        (def.max !== undefined && n > def.max)
      ) {
        rejected[key] =
          `out_of_range: must be within [${def.min}, ${def.max}].`;
        continue;
      }
      written[key] = n;
    } else if (def.type === "boolean") {
      written[key] = Boolean(val);
    } else if (def.type === "enum") {
      if (def.options && !def.options.includes(String(val))) {
        rejected[key] =
          `invalid_option: must be one of ${def.options.join(", ")}.`;
        continue;
      }
      written[key] = String(val);
    } else {
      // "string" (including JSON-blob fields, e.g. CORS_ALLOWED_ORIGINS) --
      // the mock doesn't re-validate JSON shape server-side; that's the real
      // backend's job (invalid_json), exercised in the Python test suite.
      written[key] = String(val);
    }
  }
  // ---- dangerous-key confirmation gate ----
  // Mirrors the real backend exactly, INCLUDING its ordering: this runs AFTER
  // type validation, so a malformed dangerous value reports its type problem
  // rather than having it masked by a confirmation complaint. It also runs
  // BEFORE anything is persisted below, so a refused key is never half-written.
  // Rejection is strictly per key -- an unconfirmed dangerous key must not stop
  // the ordinary keys in the same batch from being written.
  for (const key of Object.keys(written)) {
    if (!MOCK_DANGEROUS_KEYS.has(key)) continue;
    const echoed = confirm[key];
    if (echoed === undefined) {
      rejected[key] = "confirmation_required";
      delete written[key];
    } else if (echoed !== key) {
      rejected[key] = "confirmation_mismatch";
      delete written[key];
    }
  }

  // What actually happened to each written key. A field the classifier calls
  // live-safe is applied to the "running process"; everything else is a .env
  // write the running process won't see until it restarts.
  const perKeyApplies: Record<string, AppliesState> = {};
  for (const key of Object.keys(written)) {
    perKeyApplies[key] = mockLiveness(key).applies;
  }
  const appliedNow = Object.keys(perKeyApplies).filter(
    (k) => perKeyApplies[k] === "immediately",
  );
  const pending = Object.keys(perKeyApplies).filter(
    (k) => perKeyApplies[k] !== "immediately",
  );

  if (Object.keys(written).length > 0) {
    try {
      localStorage.setItem(
        overridesKey,
        JSON.stringify({ ...readOverrides(overridesKey), ...written }),
      );
      // Only a key that did NOT apply live is drifted: a live-applied key is
      // already in force in the running process, so reporting it as pending a
      // restart would be exactly the false claim this feature removes.
      const drift = new Set([...readDrift(driftKey), ...pending]);
      localStorage.setItem(driftKey, JSON.stringify([...drift]));
    } catch {
      /* ignore quota */
    }
  }

  const counts: Record<AppliesState, number> = {
    immediately: 0,
    next_daemon_restart: 0,
    no_effect: 0,
    env_pinned: 0,
  };
  for (const s of Object.values(perKeyApplies)) counts[s] += 1;
  const present = (Object.keys(counts) as AppliesState[]).filter(
    (s) => counts[s] > 0,
  );
  const summary: AppliesSummary =
    present.length === 1
      ? present[0]
      : present.length === 0
        ? "next_daemon_restart"
        : "mixed";

  let note: string;
  if (Object.keys(written).length === 0) {
    note = "Nothing was written.";
  } else if (appliedNow.length && !pending.length) {
    note =
      "Saved to .env and applied to the running process — no restart needed.";
  } else if (pending.length && !appliedNow.length) {
    note =
      "Saved to .env. The running process keeps the previous values until it restarts (POST /daemon/restart).";
  } else {
    note =
      `Saved to .env. ${appliedNow.length} applied to the running process immediately; ` +
      `${pending.length} take effect on the next restart (${pending.join(", ")}).`;
  }

  return {
    written,
    rejected,
    applies: summary,
    applies_counts: counts,
    per_key_applies: perKeyApplies,
    restart_required: pending.length > 0,
    restart_endpoint: "POST /daemon/restart",
    note,
    // The mock store never holds a runtime-flags override, so a write can
    // never be shadowed by one here.
    store_conflict: null,
  };
}

function mockTunables(): TunablesResponse {
  return buildTunablesResponse(TUNABLE_DEFS, TUNABLES_KEY, TUNABLES_DRIFT_KEY);
}

function applyTunables(
  values: Record<string, number | boolean | string>,
  confirm: Record<string, string> = {},
): TunablesUpdateResult {
  return applyTunablesGeneric(
    values,
    TUNABLE_DEFS,
    TUNABLES_KEY,
    TUNABLES_DRIFT_KEY,
    confirm,
  );
}

// ---------------------------------------------------------------------------
// Dedicated Sentiment & Sector Selection tunables (webapp /settings/sentiment,
// /settings/sector-selection) -- mirrors api/pilots_api.py's _SENTIMENT_GROUPS
// / _SECTOR_SELECTION_GROUPS exactly (same keys, types, bounds, real
// settings.py defaults). Every key here is a REAL settings.py field, verified
// against Settings.model_fields on the backend side -- see that module's
// _SENTIMENT_GROUPS comment for why a fabricated key would be a silent no-op
// were it ever written for real. "Sector Selection" is data/sector_selection_
// heat.py's semantic-similarity feature backing SectorSelection.tsx -- NOT a
// momentum/value/volatility factor rotation.
const SENTIMENT_TUNABLES_KEY = "stockpy.mock.sentiment_tunables";
const SENTIMENT_TUNABLES_DRIFT_KEY = "stockpy.mock.sentiment_tunables_drift";
const SECTOR_SELECTION_TUNABLES_KEY = "stockpy.mock.sector_selection_tunables";
const SECTOR_SELECTION_TUNABLES_DRIFT_KEY =
  "stockpy.mock.sector_selection_tunables_drift";

const SENTIMENT_TUNABLE_DEFS: MockTunableDef[] = [
  // ---- Sentiment Ingestion Core ----
  {
    group: "Sentiment Ingestion Core",
    key: "SENTIMENT_INGESTION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for multi-source sentiment ingestion (Yahoo RSS/GDELT/EDGAR). False is a complete no-op.",
  },
  {
    group: "Sentiment Ingestion Core",
    key: "SENTIMENT_SOURCES",
    type: "string",
    value: "yahoo_rss,gdelt,edgar",
    default: "yahoo_rss,gdelt,edgar",
    description:
      "Comma-separated list of enabled sentiment-source provider names.",
  },
  {
    group: "Sentiment Ingestion Core",
    key: "SENTIMENT_COMMENT_SOURCES",
    type: "string",
    value: "reddit,stocktwits",
    default: "reddit,stocktwits",
    description:
      "Comma-separated subset of SENTIMENT_SOURCES classified as investor-forum comment sources.",
  },
  {
    group: "Sentiment Ingestion Core",
    key: "SENTIMENT_INGESTION_LOOKBACK_DAYS",
    type: "number",
    value: 1,
    default: 1,
    min: 1,
    max: 90,
    step: 1,
    description:
      "Calendar days of lookback each ingestion cycle requests from every enabled source.",
  },
  {
    group: "Sentiment Ingestion Core",
    key: "SENTIMENT_MAX_DOCUMENTS_PER_CYCLE",
    type: "number",
    value: 2000,
    default: 2000,
    min: 1,
    max: 20000,
    step: 1,
    description: "Per-cycle document budget shared across all symbols.",
  },
  {
    group: "Sentiment Ingestion Core",
    key: "SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE",
    type: "number",
    value: 60.0,
    default: 60.0,
    min: 1.0,
    max: 600.0,
    step: 1.0,
    description:
      "Hard wall-clock ceiling (seconds) for the entire per-cycle ingestion run.",
  },
  {
    group: "Sentiment Ingestion Core",
    key: "SENTIMENT_CIRCUIT_BREAKER_THRESHOLD",
    type: "number",
    value: 3,
    default: 3,
    min: 1,
    max: 20,
    step: 1,
    description:
      "Consecutive failures for a single source within one cycle before it's skipped for the rest of the cycle.",
  },
  // ---- Sources — StockTwits, EDGAR, GDELT, Google News ----
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "STOCKTWITS_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for the free, uncredentialed StockTwits source.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "GOOGLE_NEWS_LOOKBACK_WINDOW",
    type: "string",
    value: "7d",
    default: "7d",
    description:
      "Lookback window passed as Google News RSS's `when:` query parameter.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "EDGAR_FULLTEXT_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for the SEC EDGAR full-text search (10-K/10-Q) additions to EdgarSource.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "EDGAR_FULLTEXT_FORMS",
    type: "string",
    value: "8-K,10-K,10-Q",
    default: "8-K,10-K,10-Q",
    description:
      "Comma-separated SEC form types requested from EDGAR full-text search.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "EDGAR_FULLTEXT_CHUNK_TOKENS",
    type: "number",
    value: 512,
    default: 512,
    min: 64,
    max: 4096,
    step: 64,
    description: "Maximum tokens per filing-text chunk for FinBERT scoring.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "GDELT_MIN_REQUEST_INTERVAL_SECONDS",
    type: "number",
    value: 5.0,
    default: 5.0,
    min: 0.0,
    max: 60.0,
    step: 0.5,
    description:
      "Minimum seconds between GDELT DOC API request issuance, shared process-wide.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "GDELT_MAX_RETRIES",
    type: "number",
    value: 2,
    default: 2,
    min: 0,
    max: 10,
    step: 1,
    description:
      "Retries after a GDELT HTTP 429/5xx before the request is given up on.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "GDELT_RETRY_BACKOFF_SECONDS",
    type: "number",
    value: 5.0,
    default: 5.0,
    min: 0.5,
    max: 60.0,
    step: 0.5,
    description: "Base seconds for the GDELT retry backoff.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "GDELT_COOLDOWN_THRESHOLD",
    type: "number",
    value: 3,
    default: 3,
    min: 1,
    max: 10,
    step: 1,
    description:
      "Consecutive failed GDELT requests after which calls are skipped outright for a cooldown period.",
  },
  {
    group: "Sources — StockTwits, EDGAR, GDELT, Google News",
    key: "GDELT_COOLDOWN_SECONDS",
    type: "number",
    value: 300.0,
    default: 300.0,
    min: 10.0,
    max: 3600.0,
    step: 10.0,
    description:
      "How long the GDELT cooldown stays open once the failure threshold is reached.",
  },
  // ---- FinBERT & Catalyst Scoring ----
  {
    group: "FinBERT & Catalyst Scoring",
    key: "FINBERT_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Use ProsusAI/FinBERT for headline sentiment when `transformers` is installed; falls back to a keyword lexicon otherwise.",
  },
  {
    group: "FinBERT & Catalyst Scoring",
    key: "FINBERT_BATCH_SIZE",
    type: "number",
    value: 16,
    default: 16,
    min: 1,
    max: 128,
    step: 1,
    description:
      "Headlines per forward pass when a real FinBERT pipeline is loaded.",
  },
  {
    group: "FinBERT & Catalyst Scoring",
    key: "FINBERT_SCORE_CACHE_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Cache FinBERT/lexicon headline scores by content hash so an unchanged headline is not re-scored.",
  },
  {
    group: "FinBERT & Catalyst Scoring",
    key: "NEWS_LOOKBACK_DAYS",
    type: "number",
    value: 7,
    default: 7,
    min: 1,
    max: 90,
    step: 1,
    description:
      "Calendar days of FMP company-news headlines scored per symbol per cycle.",
  },
  {
    group: "FinBERT & Catalyst Scoring",
    key: "SENTIMENT_SOCIAL_BLEND_WEIGHT",
    type: "number",
    value: 0.4,
    default: 0.4,
    min: 0.0,
    max: 1.0,
    step: 0.05,
    description:
      "Weight on the multi-source social sentiment component of the blended catalyst score.",
  },
  // ---- AI Credibility Verification ----
  {
    group: "AI Credibility Verification",
    key: "SENTIMENT_LLM_VERIFICATION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "When True, borderline-credibility documents are verified via an LLM call instead of the heuristic placeholder.",
  },
  {
    group: "AI Credibility Verification",
    key: "SENTIMENT_LLM_VERIFICATION_PROVIDER",
    type: "enum",
    value: "none",
    default: "none",
    options: ["claude", "gemini", "openai", "none"],
    description: "Which LLM provider backs sentiment-document verification.",
  },
  {
    group: "AI Credibility Verification",
    key: "SENTIMENT_LLM_VERIFICATION_MAX_CALLS_PER_CYCLE",
    type: "number",
    value: 25,
    default: 25,
    min: 0,
    max: 500,
    step: 1,
    description:
      "Per-batch cap on real LLM calls made for credibility verification.",
  },
  // ---- Attention & Sector Heat ----
  {
    group: "Attention & Sector Heat",
    key: "SECTOR_HEAT_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for the GDELT article-volume-based Sector Heat Factor attention feature.",
  },
  {
    group: "Attention & Sector Heat",
    key: "SECTOR_HEAT_SMOOTHING_SIGMA",
    type: "number",
    value: 1.0,
    default: 1.0,
    min: 0.1,
    max: 10.0,
    step: 0.1,
    description:
      "Gaussian smoothing sigma applied to the raw daily GDELT article-volume series.",
  },
  {
    group: "Attention & Sector Heat",
    key: "SECTOR_HEAT_LOOKBACK_DAYS",
    type: "number",
    value: 7,
    default: 7,
    min: 1,
    max: 90,
    step: 1,
    description:
      "Calendar days of GDELT article-volume history used to compute the Sector Heat Factor.",
  },
  {
    group: "Attention & Sector Heat",
    key: "WIKIPEDIA_ATTENTION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for the Wikipedia-pageviews-based retail-attention feature.",
  },
  {
    group: "Attention & Sector Heat",
    key: "WIKIPEDIA_ATTENTION_LOOKBACK_DAYS",
    type: "number",
    value: 30,
    default: 30,
    min: 1,
    max: 365,
    step: 1,
    description:
      "Calendar days of Wikipedia pageview history used to compute the attention baseline/z-score.",
  },
  {
    group: "Attention & Sector Heat",
    key: "PYTRENDS_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Best-effort optional Google Trends overlay on top of the Wikipedia-pageviews attention feature.",
  },
];

const SECTOR_SELECTION_TUNABLE_DEFS: MockTunableDef[] = [
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for the semantic Related Sector Selection feature's Gaussian-response Sector Heat term.",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_TOP_N",
    type: "number",
    value: 3,
    default: 3,
    min: 1,
    max: 11,
    step: 1,
    description:
      "Default number of top-ranked related sectors selected per target symbol.",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_W1",
    type: "number",
    value: 0.4,
    default: 0.4,
    min: 0.0,
    max: 1.0,
    step: 0.05,
    description:
      "Default news-volume weight, mirrored from the composite sentiment index.",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_W2",
    type: "number",
    value: 0.1,
    default: 0.1,
    min: 0.0,
    max: 1.0,
    step: 0.05,
    description: "Default review-volume weight.",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_HEAT_LOOKBACK_DAYS",
    type: "number",
    value: 22,
    default: 22,
    min: 1,
    max: 252,
    step: 1,
    description:
      "Trailing trading days of sentiment volume summed per candidate sector before min-max normalization.",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_HEAT_A",
    type: "number",
    value: 0.8,
    default: 0.8,
    min: 0.0,
    max: 5.0,
    step: 0.05,
    description: "Gaussian amplitude 'a' in SHF = a * exp(-(x-b)^2 / (2c^2)).",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_HEAT_B",
    type: "number",
    value: 1.0,
    default: 1.0,
    min: 0.0,
    max: 5.0,
    step: 0.05,
    description: "Gaussian center 'b' in SHF = a * exp(-(x-b)^2 / (2c^2)).",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SELECTION_HEAT_C",
    type: "number",
    value: 0.6,
    default: 0.6,
    min: 0.05,
    max: 5.0,
    step: 0.05,
    description: "Gaussian width 'c' in SHF = a * exp(-(x-b)^2 / (2c^2)).",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SIMILARITY_EMBEDDER",
    type: "enum",
    value: "sbert",
    default: "sbert",
    options: ["sbert", "openai", "none"],
    description: "Embedding backend for the semantic-similarity term.",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SIMILARITY_MODEL",
    type: "string",
    value: "sentence-transformers/all-MiniLM-L6-v2",
    default: "sentence-transformers/all-MiniLM-L6-v2",
    description:
      "Hugging Face model id loaded when SECTOR_SIMILARITY_EMBEDDER is 'sbert'.",
  },
  {
    group: "Related Sector Selection",
    key: "SECTOR_SIMILARITY_POOLING",
    type: "enum",
    value: "max",
    default: "max",
    options: ["max", "mean"],
    description: "Pooling strategy applied to SBERT token embeddings.",
  },
];

const FMP_TUNABLES_KEY = "stockpy.mock.fmp_tunables";
const FMP_TUNABLES_DRIFT_KEY = "stockpy.mock.fmp_tunables_drift";

const FMP_TUNABLE_DEFS: MockTunableDef[] = [
  {
    group: "Client & Resiliency",
    key: "FMP_BASE_URL",
    type: "string",
    value: "https://financialmodelingprep.com/stable",
    default: "https://financialmodelingprep.com/stable",
    description: "Financial Modeling Prep API base URL.",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_TIMEOUT_SECONDS",
    type: "number",
    value: 10.0,
    default: 10.0,
    min: 1.0,
    max: 120.0,
    step: 1.0,
    description: "Per-request HTTP timeout in seconds.",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_MIN_REQUEST_INTERVAL_SECONDS",
    type: "number",
    value: 0.25,
    default: 0.25,
    min: 0.0,
    max: 60.0,
    step: 0.05,
    description:
      "Minimum interval between requests in seconds (0.25 = 240 req/min).",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_MAX_RETRIES",
    type: "number",
    value: 2,
    default: 2,
    min: 0,
    max: 10,
    step: 1,
    description: "Max retries on rate limit or server error.",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_RETRY_BACKOFF_SECONDS",
    type: "number",
    value: 2.0,
    default: 2.0,
    min: 0.1,
    max: 60.0,
    step: 0.5,
    description: "Base backoff duration in seconds for retries.",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_COOLDOWN_THRESHOLD",
    type: "number",
    value: 5,
    default: 5,
    min: 1,
    max: 20,
    step: 1,
    description: "Consecutive failures before opening the circuit breaker.",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_COOLDOWN_SECONDS",
    type: "number",
    value: 300.0,
    default: 300.0,
    min: 1.0,
    max: 3600.0,
    step: 10.0,
    description: "Duration in seconds the circuit breaker remains open.",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_FALLBACK_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Fall through to secondary providers (yfinance/Yahoo) on FMP failure.",
  },
  {
    group: "Client & Resiliency",
    key: "FMP_MAX_SECONDS_PER_CYCLE",
    type: "number",
    value: 120.0,
    default: 120.0,
    min: 1.0,
    max: 600.0,
    step: 1.0,
    description:
      "Maximum wall-clock seconds allowed for FMP calls in a single pipeline cycle.",
  },
  {
    group: "Primary Feeds",
    key: "FMP_QUOTES_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Use FMP as the quote provider (requires MARKET_DATA_PROVIDER=fmp).",
  },
  {
    group: "Primary Feeds",
    key: "FMP_QUOTES_REALTIME",
    type: "boolean",
    value: false,
    default: false,
    description: "Treat FMP quotes as real-time rather than delayed.",
  },
  {
    group: "Primary Feeds",
    key: "FMP_BARS_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Use FMP for historical OHLCV bars (requires MARKET_DATA_PROVIDER=fmp).",
  },
  {
    group: "Primary Feeds",
    key: "FMP_BARS_ADJUSTMENT",
    type: "enum",
    value: "dividend-adjusted",
    default: "dividend-adjusted",
    options: ["dividend-adjusted", "light", "full", "non-split-adjusted"],
    description: "Adjustment mode for historical EOD bars.",
  },
  {
    group: "Primary Feeds",
    key: "FMP_FUNDAMENTALS_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Use FMP for company fundamental data (requires FUNDAMENTALS_SOURCE=fmp).",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_ANALYST_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Fetch analyst consensus & price targets into diagnostic columns.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_ANALYST_REFRESH_HOURS",
    type: "number",
    value: 24,
    default: 24,
    min: 1,
    max: 168,
    step: 1,
    description: "Refresh interval for analyst consensus data in hours.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_EARNINGS_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: "Fetch earnings calendar & surprises into diagnostic columns.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_EARNINGS_REFRESH_HOURS",
    type: "number",
    value: 12,
    default: 12,
    min: 1,
    max: 168,
    step: 1,
    description: "Refresh interval for earnings data in hours.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_MACRO_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Fetch treasury rates & economic indicators into macro_history.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_ECON_INDICATORS",
    type: "string",
    value: "unemploymentRate",
    default: "unemploymentRate",
    description:
      "Comma-separated list of FMP economic indicator series to fetch.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_INSIDER_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: "Fetch insider trading statistics into diagnostic columns.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_INSIDER_REFRESH_DAYS",
    type: "number",
    value: 7,
    default: 7,
    min: 1,
    max: 30,
    step: 1,
    description: "Refresh interval for insider trading data in days.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_INSIDER_MIN_LAG_DAYS",
    type: "number",
    value: 45,
    default: 45,
    min: 0,
    max: 90,
    step: 1,
    description: "Minimum lag days required before analyzing insider trades.",
  },
  {
    group: "Diagnostic & Supplement Feeds",
    key: "FMP_SECTOR_SNAPSHOT_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: "Fetch sector valuation & performance snapshots.",
  },
  {
    group: "Diagnostic & Supplement Feeds", key: "FMP_NEWS_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Master switch for the FMP company-news feed (data.fmp_client.stock_news, wrapping /news/stock). False (the default) is a complete no-op reproducing today's exact behavior — signals/news_catalyst.py's headline fetch returns no headlines, and data/sentiment_sources.py's 'fmp_news' SentimentSource returns [] without any network call. When True AND FMP_API_KEY is set, FMP becomes the PRIMARY provider for company headlines (fetch_company_headlines is FMP-only) and 'fmp_news' becomes eligible for SENTIMENT_SOURCES. Verified live 2026-08 against a real FMP key: /news/stock returns >=6 months of real history . Deliberately does NOT touch /news/press-releases — that endpoint returned a plan-entitlement rejection ('Restricted Endpoint') against the account this integration was verified with.",
  },
  {
    group: "Diagnostic & Supplement Feeds", key: "FMP_NEWS_PAGE_LIMIT", type: "number",
    value: 100, default: 100, min: 1, max: 1000, step: 1,
    description: "Articles requested per /news/stock page (the 'limit' query param). 100 matches the page size verified live 2026-08 against a real FMP key over a multi-day window. Only consulted when FMP_NEWS_ENABLED is True.",
  },
  {
    group: "Diagnostic & Supplement Feeds", key: "FMP_NEWS_MAX_PAGES", type: "number",
    value: 10, default: 10, min: 1, max: 1000, step: 1,
    description: "Hard ceiling on pages fetched per symbol per call into data.fmp_client.stock_news, bounding a wide backfill window (e.g. scripts/backfill_news_history.py --months 6) so a dense news day/symbol cannot loop indefinitely. Once the ceiling is reached the remaining (older) articles in the window are simply not fetched -- callers that need full coverage should narrow --months or accept the honest gap (CONSTRAINT #4: never a fabricated substitute for the missing pages, just fewer real rows). Only consulted when FMP_NEWS_ENABLED is True.",
  },
  {
    group: "Diagnostic & Supplement Feeds", key: "FMP_PEERS_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Master switch for the on-demand GET /data/peers/{symbol} endpoint (api/data_api.py) — a single, per-click, operator-triggered FMP peer-group lookup (/peers) for the webapp's 'Suggest peers for this ticker' affordance on SymbolComparison. False (the default) is a complete no-op: the endpoint returns an empty peer list + an honest reason, with ZERO network calls.",
  },
  {
    group: "Diagnostic & Supplement Feeds", key: "FMP_UNIVERSE_ENABLED", type: "boolean",
    value: false, default: false,
    description: "Use FMP's historical S&P 500 constituent-changes feed as the primary source for survivorship-bias reconstruction (Wikipedia demoted to fallback).",
  },
];

// Mirrors api/pilots_api.py's _FEATURE_FLAGS_GROUPS exactly: the
// settings_keysets.DANGEROUS_KEYS + the 6 pilots/feature_flags.py
// WRITE_GATE_REASONS keys in one group, the 7 DIAGNOSTIC_FLAG_REASONS keys
// in the other. Values/defaults mirror the real settings.py defaults after
// the 2026-08-07 admin-gate default flip.
const FEATURE_FLAGS_TUNABLE_DEFS: MockTunableDef[] = [
  // -- Write & Execution Gates (settings_keysets.DANGEROUS_KEYS -- typed
  // confirmation required on write) --
  {
    group: "Write & Execution Gates",
    key: "ADVISORY_ONLY",
    type: "boolean",
    value: true,
    default: true,
    description:
      "The execution quarantine -- when True, ALL broker order submission is suppressed.",
  },
  {
    group: "Write & Execution Gates",
    key: "DRY_RUN",
    type: "boolean",
    value: false,
    default: false,
    description:
      "The second execution quarantine -- turning it off is what makes logged orders become submitted orders.",
  },
  {
    group: "Write & Execution Gates",
    key: "ROBINHOOD_EXECUTION_MODE",
    type: "enum",
    value: "off",
    default: "off",
    options: ["off", "review", "live"],
    description:
      "Moving this to 'live' is what lets the Robinhood execution bridge place real orders.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_TRADING",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Platform-wide paper/live posture. False = going live: the automated pipeline places no orders and real money moves only through the Robinhood queue.",
  },
  {
    group: "Write & Execution Gates",
    key: "ROBINHOOD_MAX_NOTIONAL_PER_ORDER",
    type: "number",
    value: 0,
    default: 0,
    min: 0,
    step: 10,
    description:
      "Max USD notional per real-money Robinhood order when the queue is built. 0 = unset (the agentic preflight then vetoes every buy).",
  },
  {
    group: "Write & Execution Gates",
    key: "ROBINHOOD_MIN_NOTIONAL_PER_ORDER",
    type: "number",
    value: 0,
    default: 0,
    min: 0,
    step: 10,
    description:
      "Dollar floor for a real-money Robinhood BUY: a sized BUY below it is rounded up to it, never above ROBINHOOD_MAX_NOTIONAL_PER_ORDER and never for a BUY sized at 0. 0 = off.",
  },
  {
    group: "Write & Execution Gates",
    key: "DAEMON_AGENTIC_QUEUE_MODE",
    type: "enum",
    value: "off",
    default: "off",
    options: ["off", "shadow", "primary"],
    description:
      "Which process writes the Robinhood execution queue. 'shadow' writes a comparison copy under OUTPUT_DIR/shadow/ only; 'primary' (step 5.3) hands the real queue to the daemon.",
  },
  // FMP byte ledger and bulk-job admission (data/fmp_usage.py, PR 2a). The mock
  // shows the defaults: no boost (FMP_PLAN_BOOST_UNTIL null, as the live API sends it).
  {
    group: "Write & Execution Gates",
    key: "FMP_USAGE_METER_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Record every FMP response's bytes in the usage ledger and enforce bulk-job admission and the 500 MB/day EOD runaway cap. Off: nothing is metered and bulk jobs run unmetered.",
  },
  {
    group: "Write & Execution Gates",
    key: "FMP_PLAN_30D_LIMIT_MB",
    type: "number",
    value: 20000,
    default: 20000,
    min: 0,
    step: 1000,
    description:
      "The BASE FMP plan's rolling 30-day data limit in MB. Never edited for a temporary boost: use FMP_PLAN_BOOST_MB / FMP_PLAN_BOOST_UNTIL, which end on their own.",
  },
  {
    group: "Write & Execution Gates",
    key: "FMP_PLAN_BOOST_MB",
    type: "number",
    value: 0,
    default: 0,
    min: 0,
    step: 1000,
    description:
      "Extra 30-day MB a temporary FMP data boost adds until FMP_PLAN_BOOST_UNTIL. 0 = no boost. While active, downloads must still fit 0.9 x the base plan once the boost ends.",
  },
  {
    group: "Write & Execution Gates",
    key: "FMP_PLAN_BOOST_UNTIL",
    type: "string",
    value: null,
    default: null,
    description:
      "When the FMP boost ends (ISO datetime; a naive value is US/Eastern). Empty = no boost. After it, the limit is the base plan again with no edit.",
  },
  {
    group: "Write & Execution Gates",
    key: "FMP_BULK_DAILY_BUDGET_MB",
    type: "number",
    value: 1500,
    default: 1500,
    min: 0,
    step: 100,
    description:
      "MB admitted FMP bulk jobs may reserve per bulk day (noon ET to noon ET).",
  },
  {
    group: "Write & Execution Gates",
    key: "FMP_BULK_WEEKLY_BUDGET_MB",
    type: "number",
    value: 4000,
    default: 4000,
    min: 0,
    step: 100,
    description:
      "MB admitted FMP bulk jobs may reserve over any trailing 7 days.",
  },
  {
    group: "Write & Execution Gates",
    key: "DYNAMIC_SIGNAL_WEIGHTS_MODE",
    type: "enum",
    value: "shadow",
    default: "shadow",
    options: ["off", "shadow", "on"],
    description:
      "Dynamic signal weights. 'shadow' records per-module weight multipliers every cycle without changing any score; 'on' applies them to the live entry score.",
  },
  {
    group: "Write & Execution Gates",
    key: "MACRO_REGIME_GATE_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "The recession/credit-event BUY veto (Sahm Rule, VIX, HY OAS). Setting it False bypasses that veto entirely.",
  },
  {
    group: "Write & Execution Gates",
    key: "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Opt-in agentic preflight regime re-check: re-reads the live HMM risk-on probability and macro regime at preflight time and vetoes BUYs that are now risk-off or whose regime flipped toward risk-off since queueing (fails closed when unavailable). SELLs are never vetoed.",
  },
  {
    group: "Write & Execution Gates",
    key: "HMM_REGIME_GATE_MODE",
    type: "enum",
    value: "size_down",
    default: "size_down",
    options: ["size_down", "block"],
    description:
      "How a bear HMM reading (risk-off above HMM_RISK_OFF_BLOCK_THRESHOLD) treats new BUYs. 'size_down' (default): BUYs that clear every other gate trade at a reduced size -- the regime multiplier is floored at HMM_BEAR_MIN_SIZE_MULTIPLIER, the advisory VIX/Sahm penalty is ADVISORY_MACRO_SCORE_PENALTY and the agentic preflight drops its risk-off veto. 'block': the pre-2026-11-23 behavior (risk-gate veto, raw multiplier, -25 penalty, preflight veto). Unavailable or stale HMM data still blocks new entries in both modes.",
  },
  {
    group: "Write & Execution Gates",
    key: "HMM_REGIME_CALIBRATION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Opt-in calibrated HMM regime measure: states labelled by fitted vol/VIX means, tempered filtered posteriors averaged over the last k completed sessions, risk-on = 1 - (w * P(sideways) + P(bear)). Replaces the raw P(bull) for the sizing multiplier, the RISK ON downgrade, the kill-switch agreement and the hmm_regime BUY veto at once. Ambiguous labels read as unavailable (new entries sized at 0).",
  },
  {
    group: "Write & Execution Gates",
    key: "RISK_GATE_VALIDATION_OWNER_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Opt-in order-time validation owner: each cycle the live paper-rules config is matched to its pre-registered replay variant and judged on its own (family verdict + the variant's own deflated DSR, Sharpe and drawdown). A non-pass withholds every main_pipeline BUY that cycle; exits and stops still run. Fails closed on a missing, stale or unmatched report.",
  },
  {
    group: "Write & Execution Gates",
    key: "FMP_BARS_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Read FMP_BARS_ADJUSTMENT before enabling -- an adjustment-convention mismatch corrupts every return series, indicator, and backtest.",
  },
  {
    group: "Write & Execution Gates",
    key: "FMP_BARS_ADJUSTMENT",
    type: "enum",
    value: "dividend-adjusted",
    default: "dividend-adjusted",
    options: ["dividend-adjusted", "light", "full", "non-split-adjusted"],
    description:
      "The single highest-risk value in the FMP integration -- 'full' looks like the obvious pick and is wrong (split-only, not dividend-adjusted).",
  },
  {
    group: "Write & Execution Gates",
    key: "CORS_ALLOWED_ORIGINS",
    type: "string",
    value:
      '["http://localhost:3000", "http://localhost:5173", "http://127.0.0.1:5173"]',
    default:
      '["http://localhost:3000", "http://localhost:5173", "http://127.0.0.1:5173"]',
    description:
      "Which browser origins the State API and Pilots API accept requests from.",
  },
  {
    group: "Write & Execution Gates",
    key: "AI_GENERATION_API_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Master gate for the three paid Claude/Gemini/Opal generation endpoints on the Data API.",
  },
  {
    group: "Write & Execution Gates",
    key: "AUTOMATION_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates POST /automation/resume, which re-enables live order submission after ADVISORY_ONLY was previously engaged.",
  },
  {
    group: "Write & Execution Gates",
    key: "BROKERAGE_REFRESH_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates POST /brokerage/refresh -- a real live login against the operator's actual brokerage account, bypassing the daily cache.",
  },
  {
    group: "Write & Execution Gates",
    key: "ROBINHOOD_SCHEDULED_LOGIN_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Makes the orchestrator daemon start a real Robinhood device-approval login every weekday at ROBINHOOD_SCHEDULED_LOGIN_TIME_ET, pushing an approval prompt to the operator's phone.",
  },
  {
    group: "Write & Execution Gates",
    key: "COMMAND_EXECUTION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "The highest-risk flag in this group -- enables the 'command' job type, which can execute the kill switch or arbitrary orchestrator flags.",
  },
  {
    group: "Write & Execution Gates",
    key: "DEAD_LETTER_RETRY_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates POST /dead-letter/retry, which triggers a full orchestrator-daemon cycle (network calls, a fresh data fetch, a real advisory evaluation of the whole universe, and the broker step when ADVISORY_ONLY=false) and rewrites dead_letter.json.",
  },
  {
    group: "Write & Execution Gates",
    key: "GENERAL_SETTINGS_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates PUT /settings/tunables -- Kelly sizing, risk-gate, and forecasting knobs.",
  },
  {
    group: "Write & Execution Gates",
    key: "LLM_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates PUT /llm/setting -- which LLM provider narrates a rationale, and whether Gravity AI / Opal research can fire.",
  },
  {
    group: "Write & Execution Gates",
    key: "MACRO_GATE_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates PUT /observability/macro-gate, the write path for MACRO_REGIME_GATE_ENABLED itself.",
  },
  {
    group: "Write & Execution Gates",
    key: "MCP_OAUTH_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Whether investyo_mcp_server.py's OAuth authorization-server endpoints are live.",
  },
  {
    group: "Write & Execution Gates",
    key: "PROMPT_REGISTRY_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates PUT /prompts/pin -- changes which prompt text the platform actually runs.",
  },
  {
    group: "Write & Execution Gates",
    key: "RAG_QUERY_API_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description: "Gates POST /rag/query, a paid external LLM call.",
  },
  {
    group: "Write & Execution Gates",
    key: "STRATEGY_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates PUT /strategy/modules -- signal weights and the disabled-module set, which changes what the platform recommends.",
  },
  {
    group: "Write & Execution Gates",
    key: "BROKER_BACKEND",
    type: "enum",
    value: "fmp_paper",
    default: "fmp_paper",
    options: ["fmp_paper"],
    description:
      "The automated pipeline's broker is the local FMP paper ledger ('fmp_paper', SQLite-backed). Alpaca was removed; real money moves only through the Robinhood execution queue.",
  },
  {
    group: "Write & Execution Gates",
    key: "LIVE_TRADE_EXECUTION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for broker_live_execution_mcp.py's execute_live_trade/confirm_live_trade tool pair -- turning it on permits live order routing to an external broker.",
  },
  {
    group: "Write & Execution Gates",
    key: "LIVE_TRADE_APPROVAL_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Gates the only endpoints that can move a live-trade proposal's status to 'approved' (POST /pilots/execution/proposals/{id}/approve).",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Bridges simulated PaperAccountStore closed trades into the real transactions_store 'trades' ledger.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_PROBE_WEIGHT",
    type: "number",
    value: 0.0,
    default: 0.0,
    min: 0,
    max: 0.05,
    step: 0.005,
    description:
      "Cold-start paper probe: fraction of paper equity per zero-Kelly BUY while the pipeline has fewer than 30 closed trades. 0 = off.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Paper ledger only: after the cold start, a BUY measured Kelly sized to zero still buys PAPER_PIPELINE_PROBE_WEIGHT, so evidence keeps arriving. Never applies to the Robinhood queue.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_FLAT_PROBE_SIZING",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Paper ledger only: size every main_pipeline paper BUY at PAPER_PIPELINE_PROBE_WEIGHT (as the probe applies it) instead of its Kelly Target; a BUY whose probe is unavailable that cycle is skipped. Rule study S6's adoption key, written by rule-study auto-adoption. Never applies to the advisory path or the Robinhood queue.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_TRAILING_STOP_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Paper ledger only: main_pipeline positions also close on a trailing stop at their high-water mark minus PAPER_PIPELINE_ATR_STOP_MULTIPLE x ATR (close_reason stop_trailing), after the signal exits and the ATR stop. Rule study S5's arm B adoption key, written by rule-study auto-adoption. Never applies to the advisory path or the Robinhood queue.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_TIME_STOP_SESSIONS",
    type: "number",
    value: 0,
    default: 0,
    min: 0,
    max: 260,
    step: 1,
    description:
      "Paper ledger only: close a main_pipeline position on the first cycle on or after its Nth NYSE session after entry (close_reason time_stop), at a usable price inside the bad-price guard. Rule study S5's arm C adoption key (it writes 20). 0 = off. Never applies to the advisory path or the Robinhood queue.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_SKIP_REGIME_GATES",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Paper ledger only: main_pipeline paper orders skip the HMM risk-off and macro kill-switch vetoes (missing macro data still blocks). Bear-regime sizing still applies (HMM_REGIME_GATE_MODE size-down). The advisory path and the Robinhood queue keep both vetoes.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY",
    type: "number",
    value: 0,
    default: 0,
    min: 0,
    max: 100,
    step: 1,
    description:
      "Paper ledger only: at most this many new main_pipeline BUY fills per US/Eastern day, tried by Kelly Target descending. Fails closed if the ledger count is unreadable. 0 = unlimited.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
    type: "number",
    value: 0,
    default: 0,
    min: 0,
    max: 100,
    step: 1,
    description:
      "Paper ledger only: at most this many open main_pipeline positions per dashboard sector. A missing sector is its own UNKNOWN bucket, capped too. 0 = off.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
    type: "number",
    value: 0.0,
    default: 0.0,
    min: 0,
    max: 10,
    step: 0.5,
    description:
      "Paper ledger only: close a main_pipeline position when price is at or below entry minus this multiple of ATR(14), close_reason stop_atr. 0 = off.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS",
    type: "number",
    // Off by default since 2026-11-25 (operator: entry filters removed).
    value: 0,
    default: 0,
    min: 0,
    max: 30,
    step: 1,
    description:
      "Paper ledger only, read only while the ATR stop is on: withhold BUYs of a symbol for this many US/Eastern days after an ATR-stop close. Fails closed if the stop history is unreadable. 0 = no cooldown.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS",
    type: "number",
    value: 0,
    default: 0,
    min: 0,
    max: 30,
    step: 1,
    description:
      "Paper ledger only: withhold a main_pipeline BUY when the next scheduled earnings date is 0..N US/Eastern days away. Fails closed on an unreadable or stale (> 72 h) earnings table. Needs FMP_EARNINGS_ENABLED. 0 = off.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_MAX_RUNUP_20D",
    type: "number",
    value: 0.0,
    default: 0.0,
    min: 0,
    max: 2,
    step: 0.01,
    description:
      "Paper ledger only: withhold a main_pipeline BUY whose 20-day run-up (ROC_20) is above this fraction; a missing or NaN ROC_20 is withheld too. 0 = off.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER",
    type: "number",
    value: null,
    default: null,
    min: 0,
    max: 1,
    step: 0.05,
    description:
      "Paper ledger only, main_pipeline BUYs in size_down mode: the regime size floor. Empty = use HMM_BEAR_MIN_SIZE_MULTIPLIER (no change). Written by rule-study auto-adoption when S3 adopts arm D or E. Never applies to the advisory path or the Robinhood queue.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_PIPELINE_REGIME_VETO_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Paper ledger only: withhold every main_pipeline paper BUY the regime vetoes would block (macro kill switch, HMM risk-off, no HMM reading), as S3's arm F measured. Written by rule-study auto-adoption. The advisory path and the Robinhood queue keep their own vetoes.",
  },
  {
    group: "Write & Execution Gates",
    key: "RULE_STUDY_AUTO_ADOPT_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "When a rule study's frozen read says ADOPT, change that arm's one paper-only PAPER_PIPELINE_* setting in the runtime-flags store, audited, with a rollback. Off = decide and report only. Never touches real-money, Robinhood or queue settings.",
  },
  {
    group: "Write & Execution Gates",
    key: "META_LABELING_BACKFILL_BRIDGE_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Master switch for the Forecast Backfill screen's live meta-labeler bridge -- when True, screen-trained models can gate real position sizing if they clear the PBO/DSR deployability check.",
  },
  {
    group: "Write & Execution Gates",
    key: "MCP_OAUTH_MULTI_USER_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Switches the OAuth /login form from the single-passphrase check (MCP_OAUTH_PASSWORD) to per-user credentials.",
  },
  {
    group: "Write & Execution Gates",
    key: "FORECAST_BACKFILL_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Gates POST /pilots/forecast_backfill/run and POST /pilots/forecast_backfill/cancel/{job_id}, which run a full multi-day forecast-history backfill.",
  },
  {
    group: "Write & Execution Gates",
    key: "JULES_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Enables the Jules third-party autonomous coding-agent integration (data/jules_client.py) -- creates PRs against the connected repo.",
  },
  // -- Write gates NOT in DANGEROUS_KEYS (pilots/feature_flags.py's
  // WRITE_GATE_REASONS -- visible, no typed confirmation required) --
  {
    group: "Write & Execution Gates",
    key: "BROKERAGE_CONNECT_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates POST /brokerage/connect and /disconnect -- real brokerage-credential intake.",
  },
  {
    group: "Write & Execution Gates",
    key: "UNIVERSE_SYNC_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates POST /data/sync -- refreshes the tracked ticker universe from the configured sources.",
  },
  {
    group: "Write & Execution Gates",
    key: "AGENTIC_DISCOVERY_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates PUT /agentic/scan-config -- the Robinhood broker-scan configuration for the agentic-discovery skill.",
  },
  {
    group: "Write & Execution Gates",
    key: "JOBS_API_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates background job execution and SSE log-streaming endpoints on the orchestrator Control API.",
  },
  {
    group: "Write & Execution Gates",
    key: "PILOTS_API_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Whether the Pilots API is hosted inside the persistent orchestrator daemon process at all -- a process-startup switch, not a per-request guard.",
  },
  {
    group: "Write & Execution Gates",
    key: "RLHF_CALIBRATION_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates the RLHF Calibration Review Queue's write endpoints -- defaults on since every proposal is hypothetical/paper-only.",
  },
  {
    group: "Write & Execution Gates",
    key: "PAPER_BROKER_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates POST /pilots/paper-broker/reset on the Pilots API -- wipes the local FMP paper account's positions/orders and reseeds cash.",
  },
  // -- Diagnostic & Data Features (read-only measurement/data-source
  // master switches, feed no scoring or sizing decision) --
  // NOTE: all 7 of these default to False in settings.py (each is a data
  // source / diagnostic feature, not an admin/write/execution gate, so
  // none qualify for the 2026-08-03 default-on convention) -- mirror that
  // here, not the mass-flip regression a prior commit briefly introduced.
  {
    group: "Diagnostic & Data Features",
    key: "SECTOR_HEAT_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Enables Sector Heat Factor computation from GDELT article volume.",
  },
  {
    group: "Diagnostic & Data Features",
    key: "WIKIPEDIA_ATTENTION_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description:
      "Enables Attention Score computation from Wikipedia pageviews.",
  },
  {
    group: "Diagnostic & Data Features",
    key: "MARKET_DATA_LATENCY_TRACKING_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: "Tracks and surfaces real-time market data feed latency.",
  },
  {
    group: "Diagnostic & Data Features",
    key: "SENTIMENT_INDEX_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: "Computes composite sentiment index from news and reviews.",
  },
  {
    group: "Diagnostic & Data Features",
    key: "EDGAR_FULLTEXT_ENABLED",
    type: "boolean",
    value: false,
    default: false,
    description: "Enables full-text ingestion of 10-K/10-Q SEC filings.",
  },
  {
    group: "Diagnostic & Data Features",
    key: "PIPELINE_STALL_ALERT_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Fires a WARNING alert if a pipeline cycle stops updating progress.json while state='running' -- read-only, never cancels a run or restarts the daemon.",
  },
];

// Representative multi-domain sample for Settings Reference offline mock.
// Covers all 13 domains with diverse types, secret masking, and liveness states.
// Overrides key for `PUT /settings/reference` boolean toggles — a dedicated
// storage bucket, distinct from the per-editor override keys above, since
// this screen can write a field regardless of which (if any) dedicated
// editor also covers it.
const SETTINGS_REFERENCE_OVERRIDES_KEY = "stockpy_settings_reference_overrides";

function mockSettingsReference(): SettingsReferenceResponse {
  const overrides = readOverrides(SETTINGS_REFERENCE_OVERRIDES_KEY);
  const domains = [
    "Financial/Risk/Sizing",
    "Execution/Brokers",
    "Options Desk",
    "Market Data/DB",
    "Universe/Watchlist",
    "Forecasting/ML",
    "Sentiment/News/Attention",
    "AI/LLM/RAG",
    "Orchestrator/Daemon/Jobs",
    "Alerting/Observability",
    "Strategy Overlays",
    "Filesystem/Bootstrap",
    "RLHF",
  ];
  // `writable` is a computed pass below, not per-literal here, so it can
  // never drift from `type`/`category` the way a hand-typed boolean would —
  // exactly the class of bug the real backend's own `writable = key in
  // _REFERENCE_WRITE_INDEX` derivation exists to prevent (see api/pilots_api.py).
  const baseFields: Omit<SettingsReferenceField, "writable">[] = [
    {
      key: "ADVISORY_ONLY",
      category: "allowed",
      value: true,
      default: true,
      type: "boolean",
      description: "When True, ALL broker order submission is suppressed. The pipeline still runs end-to-end but order execution returns immediately.",
      domain: "Financial/Risk/Sizing",
      dangerous: true,
      liveness: mockLiveness("ADVISORY_ONLY"),
      // ADVISORY_ONLY is listed in BOTH _TUNABLE_GROUPS and (via
      // settings_keysets.DANGEROUS_KEYS) _FEATURE_FLAGS_GROUPS. The real
      // backend's _build_editable_at_index() checks /settings/feature-flags
      // before /settings/tunables, first-match-wins -- this must match.
      editable_at: "/settings/feature-flags",
    },
    {
      // The real GET /settings/reference sends dict/list-valued settings RAW with type "string"
      // (api/pilots_api.py get_settings_reference); a scalar-only mock hid "[object Object]".
      key: "SIGNAL_WEIGHTS",
      category: "allowed",
      value: { technical: 0.4, fundamental: 0.35, sentiment: 0.25 },
      default: { technical: 0.4, fundamental: 0.35, sentiment: 0.25 },
      type: "string",
      description: "Per-module weights for the weighted-sum signal aggregator.",
      domain: "Financial/Risk/Sizing",
      dangerous: false,
      liveness: mockLiveness("SIGNAL_WEIGHTS"),
      editable_at: "/settings/modules",
    },
    {
      key: "KELLY_FRACTION",
      category: "allowed",
      value: 0.5,
      default: 0.5,
      type: "number",
      description: "Fractional Kelly sizing multiplier (e.g. 0.5 for half-Kelly) applied to reduce volatility and avoid overbetting.",
      domain: "Financial/Risk/Sizing",
      dangerous: false,
      liveness: mockLiveness("KELLY_FRACTION"),
      editable_at: "/settings/tunables",
    },
    {
      key: "BROKER_BACKEND",
      category: "allowed",
      value: "fmp_paper",
      default: "fmp_paper",
      type: "string",
      description: "The automated pipeline's broker is the local FMP paper ledger ('fmp_paper', SQLite-backed). Alpaca was removed; real money moves only through the Robinhood execution queue.",
      domain: "Execution/Brokers",
      dangerous: true,
      liveness: mockLiveness("BROKER_BACKEND"),
      // BROKER_BACKEND is also DANGEROUS_KEYS (so it's in
      // _FEATURE_FLAGS_GROUPS too), but it's literally defined in
      // _PAPER_BROKER_GROUPS, whose editor route is checked BEFORE
      // /settings/feature-flags in _build_editable_at_index() -- paper-broker
      // wins in the real backend, so it must win here too.
      editable_at: "/settings/paper-broker",
    },
    {
      key: "OPTIONS_RISK_FREE_RATE",
      category: "allowed",
      value: 0.045,
      default: 0.045,
      type: "number",
      description: "Annualized risk-free interest rate for options pricing and Greeks calculation.",
      domain: "Options Desk",
      dangerous: false,
      liveness: mockLiveness("OPTIONS_RISK_FREE_RATE"),
      editable_at: null,
    },
    {
      key: "PROMPT_MAX_CHARS",
      category: "allowed",
      value: 50000,
      default: 50000,
      type: "number",
      description: "Hard upper bound on prompt body size enforced by guardrails.validate_prompt(). Bodies exceeding this are rejected as a denial-of-service mitigation.",
      domain: "AI/LLM/RAG",
      dangerous: false,
      liveness: mockLiveness("PROMPT_MAX_CHARS"),
      editable_at: null,
    },
    {
      key: "FRED_API_KEY",
      category: "secret",
      value: "•••• (set)",
      default: "",
      type: "string",
      description: "FRED API key. Required for live macroeconomic data.",
      domain: "Market Data/DB",
      dangerous: false,
      liveness: mockLiveness("FRED_API_KEY"),
      editable_at: null,
    },
    {
      key: "WATCHLIST",
      category: "allowed",
      value: "SPY,QQQ,AAPL,NVDA,MSFT",
      default: "",
      type: "string",
      description: "Comma-separated list of symbols to include in the active tracking universe.",
      domain: "Universe/Watchlist",
      dangerous: false,
      liveness: mockLiveness("WATCHLIST"),
      editable_at: null,
    },
    {
      key: "FORECAST_USE_GARCH_SIGMA",
      category: "allowed",
      value: true,
      default: true,
      type: "boolean",
      description: "Use GARCH(1,1) conditional volatility for forecast confidence intervals.",
      domain: "Forecasting/ML",
      dangerous: false,
      liveness: mockLiveness("FORECAST_USE_GARCH_SIGMA"),
      editable_at: "/settings/tunables",
    },
    {
      key: "SENTIMENT_INGESTION_ENABLED",
      category: "allowed",
      value: false,
      default: false,
      type: "boolean",
      description: "Master switch for multi-source sentiment ingestion (Yahoo RSS/GDELT/EDGAR).",
      domain: "Sentiment/News/Attention",
      dangerous: false,
      liveness: mockLiveness("SENTIMENT_INGESTION_ENABLED"),
      editable_at: "/settings/sentiment",
    },
    {
      key: "LLM_COMMENTARY_ENABLED",
      category: "allowed",
      value: true,
      default: true,
      type: "boolean",
      description: "Enable automated LLM narration for daily advisory reports.",
      domain: "AI/LLM/RAG",
      dangerous: false,
      liveness: mockLiveness("LLM_COMMENTARY_ENABLED"),
      editable_at: null,
    },
    {
      key: "ALERT_EMAIL_ENABLED",
      category: "allowed",
      value: false,
      default: false,
      type: "boolean",
      description: "Send operational and trading alerts via SMTP email.",
      domain: "Alerting/Observability",
      dangerous: false,
      liveness: mockLiveness("ALERT_EMAIL_ENABLED"),
      editable_at: null,
    },
    {
      key: "HMM_N_STATES",
      category: "allowed",
      value: 3,
      default: 3,
      type: "number",
      description: "Number of hidden states for the Gaussian HMM regime detector (bull/sideways/bear).",
      domain: "Strategy Overlays",
      dangerous: false,
      liveness: mockLiveness("HMM_N_STATES"),
      editable_at: "/settings/tunables",
    },
    {
      key: "LOCAL_DATA_ROOT",
      category: "excluded",
      value: "~/.stockpy_local",
      default: "~/.stockpy_local",
      type: "string",
      description: "Root directory path for local SQLite databases, logs, and artifacts.",
      domain: "Filesystem/Bootstrap",
      dangerous: false,
      liveness: mockLiveness("LOCAL_DATA_ROOT"),
      editable_at: null,
    },
    {
      key: "RLHF_CALIBRATION_ENABLED",
      category: "allowed",
      value: true,
      default: true,
      type: "boolean",
      description: "Gates the RLHF Calibration Review Queue's write endpoints.",
      domain: "RLHF",
      dangerous: false,
      liveness: mockLiveness("RLHF_CALIBRATION_ENABLED"),
      editable_at: "/settings/feature-flags",
    },
  ];
  // `writable` mirrors the real backend's `key in _REFERENCE_WRITE_INDEX`
  // exactly (non-secret boolean only) -- computed, never hand-typed per
  // field, so it cannot drift the way the two editable_at literals above did.
  // Applies any override an earlier `updateSettingsReference` call persisted,
  // matching `buildTunablesResponse`'s read-overrides convention.
  const fields: SettingsReferenceField[] = baseFields.map((f) => ({
    ...f,
    value: f.key in overrides ? overrides[f.key] : f.value,
    // Mirrors the real backend's exclusion exactly: a no_op field (e.g.
    // PROMPT_MAX_CHARS, read nowhere in production) never gets
    // a live-looking Toggle -- that would imply the control does something
    // when it provably doesn't. `mockLiveness(key).applies === "no_effect"`
    // is this mock's equivalent of the real backend's `no_op` bucket check.
    writable: f.type === "boolean" && f.category === "allowed" && f.liveness.applies !== "no_effect",
  }));
  return {
    fields,
    total: fields.length,
    domains,
  };
}

function applySettingsReference(
  values: Record<string, boolean>,
  confirm: Record<string, string> = {},
): TunablesUpdateResult {
  // The write scope is exactly the writable rows `mockSettingsReference()`
  // itself would report -- reusing that function (rather than re-deriving a
  // second boolean/allowed check here) means this can never drift from what
  // the screen actually shows as toggleable.
  const writableKeys = new Set(
    mockSettingsReference().fields.filter((f) => f.writable).map((f) => f.key),
  );
  const written: Record<string, boolean> = {};
  const rejected: Record<string, string> = {};
  for (const [key, val] of Object.entries(values)) {
    if (!writableKeys.has(key)) {
      rejected[key] = "unknown_key";
      continue;
    }
    if (typeof val !== "boolean") {
      rejected[key] = "expected_boolean";
      continue;
    }
    written[key] = val;
  }
  // Dangerous-key confirmation gate -- identical ordering/semantics to
  // applyTunablesGeneric's (runs after type validation, per-key, never
  // whole-batch).
  for (const key of Object.keys(written)) {
    if (!MOCK_DANGEROUS_KEYS.has(key)) continue;
    const echoed = confirm[key];
    if (echoed === undefined) {
      rejected[key] = "confirmation_required";
      delete written[key];
    } else if (echoed !== key) {
      rejected[key] = "confirmation_mismatch";
      delete written[key];
    }
  }

  const perKeyApplies: Record<string, AppliesState> = {};
  for (const key of Object.keys(written)) {
    perKeyApplies[key] = mockLiveness(key).applies;
  }
  const appliedNow = Object.keys(perKeyApplies).filter((k) => perKeyApplies[k] === "immediately");
  const pending = Object.keys(perKeyApplies).filter((k) => perKeyApplies[k] !== "immediately");

  if (Object.keys(written).length > 0) {
    try {
      localStorage.setItem(
        SETTINGS_REFERENCE_OVERRIDES_KEY,
        JSON.stringify({ ...readOverrides(SETTINGS_REFERENCE_OVERRIDES_KEY), ...written }),
      );
    } catch {
      /* ignore quota */
    }
  }

  const counts: Record<AppliesState, number> = {
    immediately: 0,
    next_daemon_restart: 0,
    no_effect: 0,
    env_pinned: 0,
  };
  for (const s of Object.values(perKeyApplies)) counts[s] += 1;
  const present = (Object.keys(counts) as AppliesState[]).filter((s) => counts[s] > 0);
  const summary: AppliesSummary =
    present.length === 1 ? present[0] : present.length === 0 ? "next_daemon_restart" : "mixed";

  let note: string;
  if (Object.keys(written).length === 0) {
    note = "Nothing was written.";
  } else if (appliedNow.length && !pending.length) {
    note = "Saved to .env and applied to the running process — no restart needed.";
  } else if (pending.length && !appliedNow.length) {
    note =
      "Saved to .env. The running process keeps the previous values until it restarts (POST /daemon/restart).";
  } else {
    note =
      `Saved to .env. ${appliedNow.length} applied to the running process immediately; ` +
      `${pending.length} take effect on the next restart (${pending.join(", ")}).`;
  }

  return {
    written,
    rejected,
    applies: summary,
    applies_counts: counts,
    per_key_applies: perKeyApplies,
    restart_required: pending.length > 0,
    restart_endpoint: "POST /daemon/restart",
    note,
    // The mock store never holds a runtime-flags override, so a write can
    // never be shadowed by one here.
    store_conflict: null,
  };
}

function mockSentimentTunables(): TunablesResponse {
  return buildTunablesResponse(
    SENTIMENT_TUNABLE_DEFS,
    SENTIMENT_TUNABLES_KEY,
    SENTIMENT_TUNABLES_DRIFT_KEY,
  );
}

function applySentimentTunables(
  values: Record<string, number | boolean | string>,
  confirm: Record<string, string> = {},
): TunablesUpdateResult {
  return applyTunablesGeneric(
    values,
    SENTIMENT_TUNABLE_DEFS,
    SENTIMENT_TUNABLES_KEY,
    SENTIMENT_TUNABLES_DRIFT_KEY,
    confirm,
  );
}

function mockSectorSelectionTunables(): TunablesResponse {
  return buildTunablesResponse(
    SECTOR_SELECTION_TUNABLE_DEFS,
    SECTOR_SELECTION_TUNABLES_KEY,
    SECTOR_SELECTION_TUNABLES_DRIFT_KEY,
  );
}

function applySectorSelectionTunables(
  values: Record<string, number | boolean | string>,
  confirm: Record<string, string> = {},
): TunablesUpdateResult {
  return applyTunablesGeneric(
    values,
    SECTOR_SELECTION_TUNABLE_DEFS,
    SECTOR_SELECTION_TUNABLES_KEY,
    SECTOR_SELECTION_TUNABLES_DRIFT_KEY,
    confirm,
  );
}

function mockFmpTunables(): TunablesResponse {
  return buildTunablesResponse(
    FMP_TUNABLE_DEFS,
    FMP_TUNABLES_KEY,
    FMP_TUNABLES_DRIFT_KEY,
  );
}

function applyFmpTunables(
  values: Record<string, number | boolean | string>,
  confirm: Record<string, string> = {},
): TunablesUpdateResult {
  return applyTunablesGeneric(
    values,
    FMP_TUNABLE_DEFS,
    FMP_TUNABLES_KEY,
    FMP_TUNABLES_DRIFT_KEY,
    confirm,
  );
}

const FEATURE_FLAGS_TUNABLES_KEY = "stockpy.mock.feature_flags_tunables";
const FEATURE_FLAGS_TUNABLES_DRIFT_KEY =
  "stockpy.mock.feature_flags_tunables_drift";

function mockFeatureFlagsTunables(): TunablesResponse {
  return buildTunablesResponse(
    FEATURE_FLAGS_TUNABLE_DEFS,
    FEATURE_FLAGS_TUNABLES_KEY,
    FEATURE_FLAGS_TUNABLES_DRIFT_KEY,
  );
}

function applyFeatureFlagsTunables(
  values: Record<string, number | boolean | string>,
  confirm: Record<string, string> = {},
): TunablesUpdateResult {
  return applyTunablesGeneric(
    values,
    FEATURE_FLAGS_TUNABLE_DEFS,
    FEATURE_FLAGS_TUNABLES_KEY,
    FEATURE_FLAGS_TUNABLES_DRIFT_KEY,
    confirm,
  );
}

// ---- Realized broker P&L fixture (FIFO round-trips) ----
const REALIZED_TRADES: RealizedTrade[] = [
  rt("NVDA", 10, 82.4, 132.6, 41),
  rt("AAPL", 20, 172.1, 168.9, 12),
  rt("MSFT", 8, 351.2, 431.0, 63),
  rt("V", 15, 245.0, 279.8, 88),
  rt("COST", 3, 640.0, 889.4, 120),
  rt("DUK", 40, 99.1, 91.2, 22),
];

function rt(
  symbol: string,
  quantity: number,
  entry: number,
  exit: number,
  holdDays: number,
): RealizedTrade {
  const pnl = +((exit - entry) * quantity).toFixed(2);
  const now = Date.now();
  return {
    symbol,
    quantity,
    entry_ts: new Date(now - (holdDays + 5) * 86400000).toISOString(),
    exit_ts: new Date(now - 5 * 86400000).toISOString(),
    entry_price: entry,
    exit_price: exit,
    realized_pnl: pnl,
    return_pct: +(((exit - entry) / entry) * 100).toFixed(2),
    holding_days: holdDays,
  };
}

function realizedSummary(trades: RealizedTrade[]) {
  const pnls = trades.map((t) => t.realized_pnl ?? 0);
  const wins = pnls.filter((p) => p > 0);
  const losses = pnls.filter((p) => p < 0);
  const gp = +wins.reduce((a, b) => a + b, 0).toFixed(2);
  const gl = +losses.reduce((a, b) => a + b, 0).toFixed(2);
  return {
    n_trades: trades.length,
    total_realized_pnl: +pnls.reduce((a, b) => a + b, 0).toFixed(2),
    win_rate: trades.length ? +(wins.length / trades.length).toFixed(4) : null,
    avg_win: wins.length ? +(gp / wins.length).toFixed(2) : null,
    avg_loss: losses.length ? +(gl / losses.length).toFixed(2) : null,
    profit_factor: losses.length ? +(gp / Math.abs(gl)).toFixed(3) : null,
    avg_return_pct: +(
      trades.reduce((a, t) => a + (t.return_pct ?? 0), 0) / (trades.length || 1)
    ).toFixed(2),
    avg_holding_days: +(
      trades.reduce((a, t) => a + (t.holding_days ?? 0), 0) /
      (trades.length || 1)
    ).toFixed(1),
    best_trade_pnl: pnls.length ? Math.max(...pnls) : null,
    worst_trade_pnl: pnls.length ? Math.min(...pnls) : null,
    gross_profit: gp,
    gross_loss: gl,
  };
}

// ---- Trade History fixture (durable-store, full paginated ledger) ----
// A larger, longer-history set than REALIZED_TRADES (which caps at 6 for the
// Portfolio screen's summary panel), plus one row with unresolvable
// return_pct/holding_days -- an honesty branch proving the UI renders "—"
// rather than "0"/"NaN" for a genuinely null field.
const TRADE_HISTORY_TRADES: RealizedTrade[] = [
  ...REALIZED_TRADES,
  rt("TSLA", 5, 210.0, 195.0, 30),
  rt("GOOGL", 12, 138.0, 151.2, 55),
  rt("PBF", 45, 19.08, 38.0, 27),
  rt("ARCC", 10, 18.65, 18.405, 8),
  rt("IVR", 220, 8.375, 8.625, 200),
  rt("CMCL", 17, 10.19, 25.0, 4),
  {
    symbol: "XYZ",
    quantity: null,
    entry_ts: new Date(Date.now() - 400 * 86400000).toISOString(),
    exit_ts: new Date(Date.now() - 370 * 86400000).toISOString(),
    entry_price: null,
    exit_price: null,
    realized_pnl: 0,
    return_pct: null,
    holding_days: null,
  },
];

// ---- Alerts feed fixture ----
function mockAlerts(): AlertsFeed {
  const now = Date.now();
  return {
    reason: null,
    entries: [
      {
        timestamp: new Date(now - 8 * 60000).toISOString(),
        level: "INFO",
        message:
          "Refresh complete — 6 symbols evaluated, 2 BUY / 3 HOLD / 1 SELL.",
        extra: { type: "run_summary", symbols: 6 },
      },
      {
        timestamp: new Date(now - 52 * 60000).toISOString(),
        level: "WARNING",
        message: "Portfolio heat 6.1% exceeds the 5% soft cap.",
        extra: { type: "risk", heat: 0.061 },
      },
      {
        timestamp: new Date(now - 3 * 3600000).toISOString(),
        level: "CRITICAL",
        message: "HMM regime flipped to risk-off (risk_on_probability 0.22).",
        extra: { type: "regime", risk_on: 0.22 },
      },
      {
        timestamp: new Date(now - 26 * 3600000).toISOString(),
        level: "INFO",
        message: "Fill: bought 4 NVDA @ $131.90 (paper).",
        extra: { type: "fill", symbol: "NVDA" },
      },
    ],
  };
}

// ---- Forecast reliability fixture ----
function mockForecast(ticker: string, horizon = 30): ForecastSkill {
  const sym = ticker.toUpperCase();
  if (!SYMBOL_UNIVERSE.has(sym)) {
    return {
      symbol: sym,
      horizon_days: horizon,
      reliability_curve: [],
      skill_weights: {},
      error_by_model: [],
      pending: 0,
      completed: 0,
      reason: "No forecast history yet — run the pipeline to accumulate it.",
    };
  }
  const rng = seeded(
    [...sym].reduce((a, c) => a + c.charCodeAt(0), 0) + horizon,
  );
  // The four forecast-ledger models with scored history (cnn_lstm is retired
  // since 2026-12 but its historical rows are still read).
  const models = ["arima", "monte_carlo", "holt_winters", "cnn_lstm"];
  const curve = models.flatMap((m) =>
    [-0.3, -0.1, 0.1, 0.3].map((center) => ({
      model_name: m,
      horizon_days: horizon,
      bin_center: center,
      // some bins honestly null (too few samples)
      mean_pct_error: rng() < 0.2 ? null : +((rng() - 0.5) * 0.12).toFixed(4),
      count: Math.floor(rng() * 12) + 1,
    })),
  );
  const raw = models.map(() => 0.1 + rng());
  const tot = raw.reduce((a, b) => a + b, 0);
  const skill_weights: Record<string, number> = {};
  // Skill weights cover blend-eligible models only: the Monte Carlo one is
  // monte_carlo_median since the 2026-12 forecast review (monte_carlo, the
  // mean, is measurement-only and keeps its ledger/curve rows).
  models.forEach((m, i) => (skill_weights[m === "monte_carlo" ? "monte_carlo_median" : m] = +(raw[i] / tot).toFixed(3)));
  const completed = Math.floor(rng() * 60) + 20;
  // Per-model RMSE/MAE, sorted ascending (best model first) -- matches the
  // real endpoint's contract (forecasting/forecast_tracker.py::get_error_by_model).
  // MAE is always <= RMSE here (mirrors the real relationship: RMSE penalizes
  // large errors more, so RMSE >= MAE for any non-uniform error distribution).
  const error_by_model = models
    .map((m) => {
      const rmse = +(1 + rng() * 8).toFixed(2);
      const mae = +(rmse * (0.7 + rng() * 0.25)).toFixed(2);
      const n = Math.floor(rng() * completed * 0.6) + 5;
      // Price-return twin (actual_price_raw). The last model has no price
      // outcomes recorded (rows scored before the price column): null, never
      // the total-return figure — the degraded shape the UI must handle.
      const noPrice = m === models[models.length - 1];
      return {
        model_name: m,
        n,
        rmse,
        mae,
        n_price_return: noPrice ? 0 : Math.max(1, n - 3),
        rmse_price_return: noPrice ? null : +(rmse * (0.92 + rng() * 0.06)).toFixed(2),
        mae_price_return: noPrice ? null : +(mae * (0.92 + rng() * 0.06)).toFixed(2),
      };
    })
    .sort((a, b) => a.rmse - b.rmse);
  return {
    symbol: sym,
    horizon_days: horizon,
    reliability_curve: curve,
    skill_weights,
    error_by_model,
    pending: Math.floor(rng() * 5),
    completed,
    reason: null,
  };
}

// ---- Semantic Related Sector Selection fixture ----
// Deliberately an HONESTY fixture, not a happy path: one row fully
// populated, one with cosine_similarity null (no sector description), one
// with sector_heat_factor/correlation_coefficient null (no volume observed
// at all -- excluded from ranking), and every fully-computed row carries
// degraded_reason="review_unavailable" -- the REALISTIC default state for a
// typical deployment (the investor-forum comment channel isn't active by
// default), so the screen's persistent degradation banner has something
// real to render even in the common case.
const SECTOR_SELECTION_CANDIDATES = [
  "New Energy",
  "Automotive Parts",
  "Autonomous Driving",
  "Lithium Battery",
  "Charging Post",
  "Semiconductor",
];

function mockSectorSelection(target: string, n = 3): SectorSelectionView {
  const sym = target.toUpperCase();
  if (!SYMBOL_UNIVERSE.has(sym)) {
    return {
      target_symbol: sym,
      as_of: null,
      top_n: n,
      rows: [],
      embedder: null,
      pooling: null,
      reason: "No sector selection has been computed for this symbol yet.",
    };
  }

  const rng = seeded([...sym].reduce((a, c) => a + c.charCodeAt(0), 0));
  type RawRow = Omit<SectorSelectionRow, "rank" | "selected">;
  const raw: RawRow[] = SECTOR_SELECTION_CANDIDATES.map((sector, i) => {
    if (i === 2) {
      // Honesty branch: no sector description available -> similarity unavailable.
      return {
        sector,
        cosine_similarity: null,
        ingestion_volume: +(rng() * 40).toFixed(1),
        sector_heat_factor: +(rng() * 0.8).toFixed(3),
        correlation_coefficient: null,
        degraded_reason: "no_sector_description",
        pe: +(15 + rng() * 20).toFixed(1),
        change_pct: +((rng() - 0.5) * 0.04).toFixed(4),
      };
    }
    if (i === 4) {
      // Honesty branch: this candidate sector has no FMP valuation snapshot
      // at all (feed disabled, or this sector name isn't covered) -- pe/
      // change_pct must be null, never a fabricated/neighboring value
      // (CONSTRAINT #4), independent of the similarity fields above (which
      // are still fully populated for this row).
      const cos = +(0.2 + rng() * 0.6).toFixed(3);
      const shf = +(0.3 + rng() * 0.5).toFixed(3);
      return {
        sector,
        cosine_similarity: cos,
        ingestion_volume: +(rng() * 60).toFixed(1),
        sector_heat_factor: shf,
        correlation_coefficient: +(cos * shf).toFixed(4),
        degraded_reason: "review_unavailable",
        pe: null,
        change_pct: null,
      };
    }
    if (i === 5) {
      // Honesty branch: this sector's member tickers were never ingested at all.
      return {
        sector,
        cosine_similarity: +(0.2 + rng() * 0.6).toFixed(3),
        ingestion_volume: null,
        sector_heat_factor: null,
        correlation_coefficient: null,
        degraded_reason: "no_volume_observed",
        pe: +(15 + rng() * 20).toFixed(1),
        change_pct: +((rng() - 0.5) * 0.04).toFixed(4),
      };
    }
    const cos = +(0.2 + rng() * 0.6).toFixed(3);
    const shf = +(0.3 + rng() * 0.5).toFixed(3);
    return {
      sector,
      cosine_similarity: cos,
      ingestion_volume: +(rng() * 60).toFixed(1),
      sector_heat_factor: shf,
      correlation_coefficient: +(cos * shf).toFixed(4),
      degraded_reason: "review_unavailable",
      pe: +(15 + rng() * 20).toFixed(1),
      change_pct: +((rng() - 0.5) * 0.04).toFixed(4),
    };
  });

  const ranked = [...raw].sort((a, b) => {
    const av = a.correlation_coefficient;
    const bv = b.correlation_coefficient;
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    return bv - av;
  });

  let rankCounter = 0;
  const rows: SectorSelectionRow[] = ranked.map((r) => {
    if (r.correlation_coefficient == null) {
      return { ...r, rank: null, selected: false };
    }
    rankCounter += 1;
    return { ...r, rank: rankCounter, selected: rankCounter <= n };
  });

  return {
    target_symbol: sym,
    as_of: "2026-07-26",
    top_n: n,
    rows,
    embedder: "sbert",
    pooling: "max",
    reason: null,
  };
}

// ---- Rolling beta vs SPY fixture ----
// A mean-reverting daily walk around a symbol-specific mean beta -- looks like
// a real drifting-but-anchored beta series, not white noise or a flat line.
function mockRollingBeta(ticker: string, window = 60): RollingBeta {
  const sym = ticker.toUpperCase();
  const win = Math.max(5, Math.min(252, Math.trunc(window) || 60));
  if (!SYMBOL_UNIVERSE.has(sym)) {
    return {
      symbol: sym,
      window: win,
      series: [],
      reason: "No cached price history for this symbol yet.",
    };
  }
  const rng = seeded([...sym].reduce((a, c) => a + c.charCodeAt(0), 0) + win);
  const meanBeta = 0.5 + rng() * 1.3; // symbol-specific mean, roughly 0.5-1.8
  const days = 220;
  const now = Date.now();
  let beta = meanBeta;
  const series: { date: string; beta: number }[] = [];
  for (let i = days; i >= 0; i--) {
    beta += (rng() - 0.5) * 0.06 + (meanBeta - beta) * 0.08;
    series.push({
      date: new Date(now - i * 86400000).toISOString().slice(0, 10),
      beta: +beta.toFixed(3),
    });
  }
  return { symbol: sym, window: win, series, reason: null };
}

// Rider 13b (Needs Retrain age flag): mirrors shared.help_content.
// MODEL_RETRAIN_WINDOW_DAYS (30) -- the mock has no live Python process to
// import from, so this is the fixture layer's honest snapshot of that
// constant, not an invented number. daysSinceTrained/age_days/needs_retrain
// below mirror pilots/models.py's own server-side computation exactly.
const MODEL_RETRAIN_WINDOW_DAYS = 30;

function daysSinceTrained(trainedDate: string): number {
  const then = new Date(`${trainedDate}T00:00:00Z`).getTime();
  return Math.floor((Date.now() - then) / 86_400_000);
}

// Fixture dates below are relative to "now" (not hard-coded literals) so the
// fresh-vs-stale badge states this file's tests exercise stay correct
// indefinitely, regardless of what day the suite actually runs on.
function daysAgoString(days: number): string {
  return new Date(Date.now() - days * 86_400_000).toISOString().slice(0, 10);
}

// ---- ML registry fixture (honest: two un-validated / not-deployable; one
// stale -- exercises BOTH the fresh and "Needs Retrain" badge states) ----
const MODEL_FRESH_TRAINED_DATE = daysAgoString(15); // well inside the 30-day window
const MODEL_STALE_TRAINED_DATE = daysAgoString(45); // well outside the 30-day window

const MODELS: ModelRow[] = [
  {
    name: "lgbm_ranker",
    role: "cross_sectional_ranker",
    trained_date: MODEL_FRESH_TRAINED_DATE,
    cpcv_dsr: 0.0019,
    pbo: 0.267,
    n_train: 260,
    deployable: false,
    notes:
      "LightGBM LambdaRank — modest weight until validated at >200 OOS dates.",
    age_days: daysSinceTrained(MODEL_FRESH_TRAINED_DATE),
    needs_retrain:
      daysSinceTrained(MODEL_FRESH_TRAINED_DATE) >= MODEL_RETRAIN_WINDOW_DAYS,
    // Real cpcv_dsr/pbo above -> a real (if unimpressive) CPCV OOS Sharpe/
    // MaxDD too. max_dd is a POSITIVE magnitude fraction (0.28 = 28%),
    // matching compute_max_drawdown's convention -- see ModelRow's doc.
    cpcv_mean_oos_sharpe: 0.31,
    cpcv_mean_oos_max_dd: 0.28,
  },
  {
    name: "meta_labeler_timeseries_momentum",
    role: "meta_labeler",
    trained_date: MODEL_FRESH_TRAINED_DATE,
    cpcv_dsr: null,
    pbo: null,
    n_train: 3499,
    deployable: false,
    notes: "Binary classifier predicting P(timeseries_momentum correct).",
    age_days: daysSinceTrained(MODEL_FRESH_TRAINED_DATE),
    needs_retrain:
      daysSinceTrained(MODEL_FRESH_TRAINED_DATE) >= MODEL_RETRAIN_WINDOW_DAYS,
    // Un-validated (cpcv_dsr/pbo null above) -> both new fields stay null
    // too, matching this fixture's existing honesty pattern.
    cpcv_mean_oos_sharpe: null,
    cpcv_mean_oos_max_dd: null,
  },
  {
    // Deliberately trained well outside the 30-day window (unlike its two
    // siblings above) so the fixture exercises the "Needs Retrain" badge's
    // TRUE branch, not just the fresh/false one.
    name: "meta_labeler_cross_sectional_momentum",
    role: "meta_labeler",
    trained_date: MODEL_STALE_TRAINED_DATE,
    cpcv_dsr: null,
    pbo: null,
    n_train: 3460,
    deployable: false,
    notes: "Binary classifier predicting P(cross_sectional_momentum correct).",
    age_days: daysSinceTrained(MODEL_STALE_TRAINED_DATE),
    needs_retrain:
      daysSinceTrained(MODEL_STALE_TRAINED_DATE) >= MODEL_RETRAIN_WINDOW_DAYS,
    cpcv_mean_oos_sharpe: null,
    cpcv_mean_oos_max_dd: null,
  },
  {
    // A newly-registered model with no training run yet -- trained_date null
    // is a real, valid state (pilots/models.py never fabricates an age/flag
    // for it): age_days/needs_retrain must both be null, not a guessed value.
    name: "cnn_lstm_price_forecaster",
    role: "forecast_overlay",
    trained_date: null,
    cpcv_dsr: null,
    pbo: null,
    n_train: null,
    deployable: false,
    notes:
      "Registered but not yet trained -- no dated run to compute an age from.",
    age_days: null,
    needs_retrain: null,
    cpcv_mean_oos_sharpe: null,
    cpcv_mean_oos_max_dd: null,
  },
  {
    // ml/registry.yaml's meta_labeler_backfill_<signal_id> stubs: trained
    // (if at all) only by the Forecast Backfill screen's own job, never by
    // this screen's "Retrain Now" -> POST /jobs {job_type:"train_meta"}
    // path (that dispatches scripts/train_meta_labelers.py, which has never
    // heard of a "backfill_<signal_id>" identifier and rejects it). This
    // fixture exercises the honest "run a backfill" link Models.tsx renders
    // for a `meta_labeler_backfill_*` row instead of a Retrain Now button
    // that would 400.
    name: "meta_labeler_backfill_cross_sectional_momentum",
    role: "meta_labeler",
    trained_date: null,
    cpcv_dsr: null,
    pbo: null,
    n_train: 0,
    deployable: false,
    notes:
      "Forecast Backfill meta-labeler stub. Distinct from meta_labeler_cross_sectional_momentum. " +
      "AFML takes priority in meta_bootstrap.py if both exist and are deployable.",
    age_days: null,
    needs_retrain: null,
    cpcv_mean_oos_sharpe: null,
    cpcv_mean_oos_max_dd: null,
  },
];

// ---- Strategy Health (deployability-gate breakdown) fixture ----
// Hand-written to exercise every honesty branch pilots/strategy_health.py can
// produce, not just the clean-pass happy path:
//   - all four gates pass (trend-following) with a run-over-run trend
//   - all four gates pass, no history persisted yet (dip-buyer) -> trend: []
//   - a single failing gate blocks an otherwise-clean strategy (edge-garch:
//     Max Drawdown fails; PBO/DSR/Sharpe all pass)
//   - options-selling: every numeric gate passes but the SEPARATE tail-
//     scenario stress gate fails (premium-harvester) -> still not deployable
//   - a genuinely uncomputed gate value (regime-navigator: max_drawdown is
//     null) -> that gate's `passed` stays null (unknown), never guessed
//   - every gate fails (momentum-burst) -- shown honestly, never softened
//   - no validated backtest at all (balanced-blend: strategy_id null)
//   - a real strategy_id whose summary file hasn't been generated yet
//     (forecast-aligned) -- a DIFFERENT honest reason than "no backtest"
const HEALTH_THRESHOLDS: Record<StrategyHealthGate["key"], number> = {
  pbo: 0.5,
  dsr: 0.95,
  sharpe: 0.5,
  max_drawdown: 0.3,
};

const HEALTH_GATE_LABELS: Record<StrategyHealthGate["key"], string> = {
  pbo: "Probability of Backtest Overfitting",
  dsr: "Deflated Sharpe Ratio",
  sharpe: "Net Sharpe Ratio",
  max_drawdown: "Max Drawdown",
};

const HEALTH_GATE_DIRECTIONS: Record<
  StrategyHealthGate["key"],
  "above" | "below"
> = {
  pbo: "below",
  dsr: "above",
  sharpe: "above",
  max_drawdown: "below",
};

function healthGate(
  key: StrategyHealthGate["key"],
  value: number | null,
): StrategyHealthGate {
  const threshold = HEALTH_THRESHOLDS[key];
  const direction = HEALTH_GATE_DIRECTIONS[key];
  const passed =
    value == null || Number.isNaN(value)
      ? null
      : direction === "below"
        ? value < threshold
        : value > threshold;
  return {
    key,
    label: HEALTH_GATE_LABELS[key],
    value,
    threshold,
    direction,
    passed,
  };
}

/** Order matches the real backend's PBO/DSR/Sharpe/MaxDD gate ordering. */
function healthGates(
  sharpe: number | null,
  dsr: number | null,
  pbo: number | null,
  maxDrawdown: number | null,
): StrategyHealthGate[] {
  return [
    healthGate("pbo", pbo),
    healthGate("dsr", dsr),
    healthGate("sharpe", sharpe),
    healthGate("max_drawdown", maxDrawdown),
  ];
}

function healthTrend(
  points: [string, number, number, number, number, boolean, PboBasis?][],
): StrategyHealthTrendPoint[] {
  return points.map(
    ([report_date, pbo, dsr, sharpe, max_drawdown, deployable, pbo_basis = "cpcv"]) => ({
      report_date,
      pbo,
      pbo_basis,
      dsr,
      sharpe,
      max_drawdown,
      deployable,
    }),
  );
}

const STRATEGY_HEALTH_ROWS: StrategyHealthRow[] = [
  {
    pilot_id: "trend-following",
    pilot_name: "Trend Follower",
    strategy_id: "timeseries_momentum",
    deployable: true,
    gates: healthGates(1.12, 0.972, 0.31, 0.19),
    pbo_basis: "cpcv",
    is_options_selling: false,
    stress_gate_passed: true, // gate does not apply to non-options strategies -> trivially true
    report_date: "2026-07-11",
    trend: healthTrend([
      ["2026-05-04", 0.34, 0.951, 0.94, 0.21, true],
      ["2026-06-01", 0.24, 0.964, 1.03, 0.2, true],
      ["2026-07-06", 0.31, 0.972, 1.12, 0.19, true],
    ]),
    reason: null,
  },
  {
    pilot_id: "dip-buyer",
    pilot_name: "Dip Buyer",
    strategy_id: "rsi2_mean_reversion",
    deployable: true,
    gates: healthGates(0.83, 0.961, 0.38, 0.14),
    pbo_basis: "cpcv",
    is_options_selling: false,
    stress_gate_passed: true,
    report_date: "2026-07-09",
    trend: [], // honest "no run-over-run history persisted yet"
    reason: null,
  },
  {
    pilot_id: "macd-trend",
    pilot_name: "MACD Momentum",
    strategy_id: "macd_trend",
    // A one-trial adapter (the common STRATEGY_REGISTRY case): the PBO gate
    // passes on the documented 0.0 convention, which is NOT a measurement --
    // pbo_basis "single_trial" makes the screen render "— (single trial)".
    // The trend's older run was a 3-variant CPCV (a real PBO) for contrast.
    deployable: true,
    gates: healthGates(1.01, 1.0, 0.0, 0.21),
    pbo_basis: "single_trial",
    is_options_selling: false,
    stress_gate_passed: true,
    report_date: "2026-07-10",
    trend: healthTrend([
      ["2026-06-02", 0.41, 0.93, 0.88, 0.24, false, "cpcv"],
      ["2026-07-10", 0.0, 1.0, 1.01, 0.21, true, "single_trial"],
    ]),
    reason: null,
  },
  {
    pilot_id: "deep-value",
    pilot_name: "Deep Value",
    strategy_id: "deep_value_edgar_pit",
    // A one-trial adapter whose CPCV produced no measurable path: PBO is
    // null (unmeasured), its gate's `passed` is null and the strategy fails
    // closed. Never the single-trial 0.0 convention (batch review 13,
    // br012): pilots/strategy_health.py derives pbo_basis null for a null
    // PBO, so the chip reads "PBO —", never "— (single trial)".
    deployable: false,
    gates: healthGates(0.74, 0.962, null, 0.17),
    pbo_basis: null,
    is_options_selling: false,
    stress_gate_passed: true,
    report_date: "2026-07-07",
    trend: [],
    reason: null,
  },
  {
    pilot_id: "edge-garch",
    pilot_name: "Edge & Volatility",
    strategy_id: "garch_vol_target",
    // PBO/DSR/Sharpe all pass; Max Drawdown alone genuinely fails -> the
    // whole strategy is not deployable. A realistic "one gate blocks it" case.
    deployable: false,
    gates: healthGates(0.62, 0.958, 0.44, 0.34),
    pbo_basis: "cpcv",
    is_options_selling: false,
    stress_gate_passed: true,
    report_date: "2026-07-08",
    trend: [],
    reason: null,
  },
  {
    pilot_id: "premium-harvester",
    pilot_name: "Premium Harvester",
    strategy_id: "short_vol_condor_pit",
    // All FOUR numeric gates pass, but the options-selling tail-scenario
    // stress gate fails (a real Lehman/Volmageddon-style blow-up) -> not
    // deployable despite the clean headline numbers. The stress gate is a
    // SEPARATE, additional requirement for options-selling strategies.
    deployable: false,
    gates: healthGates(1.34, 0.981, 0.11, 0.09),
    pbo_basis: "cpcv",
    is_options_selling: true,
    stress_gate_passed: false,
    report_date: "2026-07-05",
    trend: [],
    reason: null,
  },
  {
    pilot_id: "regime-navigator",
    pilot_name: "Regime Navigator",
    strategy_id: "macro_regime_pit",
    // Max Drawdown was genuinely uncomputable for this run -> that gate's
    // `passed` stays null (unknown, never guessed); the strategy fails closed
    // (not deployable) because of it, same as the real harness's own AND gate.
    deployable: false,
    gates: healthGates(0.58, 0.957, 0.42, null),
    pbo_basis: "cpcv",
    is_options_selling: false,
    stress_gate_passed: true,
    report_date: "2026-07-02",
    trend: [],
    reason: null,
  },
  {
    pilot_id: "momentum-burst",
    pilot_name: "Momentum Burst",
    strategy_id: "momentum_burst_intraday",
    // Every gate genuinely fails -> not deployable, shown honestly, never
    // loosened to force a green badge.
    deployable: false,
    gates: healthGates(0.41, 0.72, 0.63, 0.34),
    pbo_basis: "cpcv",
    is_options_selling: false,
    stress_gate_passed: true,
    report_date: "2026-06-20",
    trend: [],
    reason: null,
  },
  {
    pilot_id: "balanced-blend",
    pilot_name: "Balanced Blend",
    // Ensemble of all 17 signal modules -- no single validated backtest
    // honestly represents it (mirrors pilots/catalog.py's own documented
    // caveat), so there is no strategy_id at all.
    strategy_id: null,
    deployable: null,
    gates: [],
    pbo_basis: null,
    is_options_selling: null,
    stress_gate_passed: null,
    report_date: null,
    trend: [],
    reason: "no validated backtest for this pilot",
  },
  {
    pilot_id: "forecast-aligned",
    pilot_name: "Forecast Aligned",
    // Has a real validation_strategy_id, but the summary file itself hasn't
    // been generated on this install yet -- a DEAD-LETTER degrade, distinct
    // from "no validated backtest" above (different, honest reason text).
    strategy_id: "forecast_direction_arima_hw",
    deployable: null,
    gates: [],
    pbo_basis: null,
    is_options_selling: null,
    stress_gate_passed: null,
    report_date: null,
    trend: [],
    reason:
      "no validation summary found for 'forecast_direction_arima_hw' (run the validation pipeline first)",
  },
];

// ---- Validation Trend (cross-strategy snapshot + trend + regime timeline) ----
// Deliberately includes TWO strategies with no pilots.catalog Pilot pointing
// at them (multifactor_lowvol_size, cross_sectional_momentum) -- the exact
// gap GET /strategy/health can never close, since it only iterates catalog
// Pilots. Both are real STRATEGY_REGISTRY names from
// docs/VALIDATION_STRATEGY_FIX_LOG.md's 2026-07 fix pass.
const VALIDATION_TREND_SNAPSHOT: ValidationTrendSnapshot = {
  strategies: [
    {
      strategy_id: "cross_sectional_momentum",
      deployable: true,
      pbo: 0.22,
      pbo_basis: "cpcv",
      dsr: 0.961,
      sharpe: 0.78,
      max_drawdown: 0.18,
      is_options_selling: false,
      stress_gate_passed: true,
      report_date: "2026-07-15",
    },
    {
      strategy_id: "garch_vol_target",
      deployable: false,
      pbo: 0.62,
      pbo_basis: "cpcv",
      dsr: 0.958,
      sharpe: 0.44,
      max_drawdown: 0.34,
      is_options_selling: false,
      stress_gate_passed: true,
      report_date: "2026-07-08",
    },
    {
      // One-trial adapter: PBO 0.0 is the gate's convention, not a
      // measurement (pbo_basis "single_trial" -> "— (single trial)").
      strategy_id: "macd_trend",
      deployable: true,
      pbo: 0.0,
      pbo_basis: "single_trial",
      dsr: 1.0,
      sharpe: 1.01,
      max_drawdown: 0.21,
      is_options_selling: false,
      stress_gate_passed: true,
      report_date: "2026-07-10",
    },
    {
      strategy_id: "multifactor_lowvol_size",
      // Not deployable yet (DSR just under the 0.95 bar) -- no Pilot has
      // been wired to this strategy_id, so it is INVISIBLE on
      // GET /strategy/health entirely. This is the row that demonstrates
      // this section's whole reason for existing.
      deployable: false,
      pbo: 0.28,
      pbo_basis: "cpcv",
      dsr: 0.93,
      sharpe: 0.61,
      max_drawdown: 0.22,
      is_options_selling: false,
      stress_gate_passed: true,
      report_date: "2026-07-14",
    },
    {
      strategy_id: "short_vol_condor_pit",
      deployable: false,
      pbo: 0.11,
      pbo_basis: "cpcv",
      dsr: 0.981,
      sharpe: 1.34,
      max_drawdown: 0.09,
      is_options_selling: true,
      stress_gate_passed: false,
      report_date: "2026-07-05",
    },
    {
      strategy_id: "timeseries_momentum",
      deployable: true,
      pbo: 0.31,
      pbo_basis: "cpcv",
      dsr: 0.972,
      sharpe: 1.12,
      max_drawdown: 0.19,
      is_options_selling: false,
      stress_gate_passed: true,
      report_date: "2026-07-11",
    },
  ],
  strategies_reason: null,
  trend: {
    timeseries_momentum: [
      {
        report_date: "2026-05-04",
        pbo: 0.34,
        pbo_basis: "cpcv",
        dsr: 0.951,
        sharpe: 0.94,
        max_drawdown: 0.21,
        deployable: true,
      },
      {
        report_date: "2026-06-01",
        pbo: 0.24,
        pbo_basis: "cpcv",
        dsr: 0.964,
        sharpe: 1.03,
        max_drawdown: 0.2,
        deployable: true,
      },
      {
        report_date: "2026-07-06",
        pbo: 0.31,
        pbo_basis: "cpcv",
        dsr: 0.972,
        sharpe: 1.12,
        max_drawdown: 0.19,
        deployable: true,
      },
    ],
    multifactor_lowvol_size: [
      {
        report_date: "2026-06-10",
        pbo: 0.41,
        pbo_basis: "cpcv",
        dsr: 0.89,
        sharpe: 0.42,
        max_drawdown: 0.27,
        deployable: false,
      },
      {
        report_date: "2026-06-28",
        pbo: 0.33,
        pbo_basis: "cpcv",
        dsr: 0.91,
        sharpe: 0.52,
        max_drawdown: 0.24,
        deployable: false,
      },
      {
        report_date: "2026-07-14",
        pbo: 0.28,
        pbo_basis: "cpcv",
        dsr: 0.93,
        sharpe: 0.61,
        max_drawdown: 0.22,
        deployable: false,
      },
    ],
    // garch_vol_target, short_vol_condor_pit, cross_sectional_momentum: only
    // 0-1 recorded runs so far -- honestly omitted, not fabricated
    // (CONSTRAINT #4). Mirrors STRATEGY_HEALTH_ROWS's own
    // dip-buyer/edge-garch "trend: []" precedent.
  },
  trend_reason: null,
  regime_timeline: [
    { timestamp: "2026-05-12T14:00:00+00:00", market_regime: "RISK ON" },
    { timestamp: "2026-06-03T09:30:00+00:00", market_regime: "NEUTRAL" },
    { timestamp: "2026-06-19T11:15:00+00:00", market_regime: "RISK OFF" },
    { timestamp: "2026-07-02T08:00:00+00:00", market_regime: "RISK ON" },
  ],
  n_rotated_snapshots: 47,
  regime_reason: null,
};

// ---- AI Gravity audit + legacy structural Gravity Review Suite fixture ----
// Exercises the interesting honesty branches: a "ready" AI-runner status with
// ONE real Claude/Gemini disagreement (so the disagreement badge + warn health
// band both have something to render), and a legacy-suite log with one
// genuinely failing step (so the screen's fail-closed styling is exercised
// too, not just an all-green happy path).
const GRAVITY_AUDIT_STATUS_MOCK: GravityAuditStatus = {
  ai_audit: {
    status: "ready",
    enabled: true,
    generated_at: "2026-07-20T14:32:07+00:00",
    health: "warn",
    health_caption:
      "⚠ 1 model disagreement(s); Claude skipped=0 / Gemini skipped=0.",
    total_steps: 8,
    claude_passed: 8,
    claude_failed: 0,
    claude_skipped: 0,
    gemini_passed: 7,
    gemini_failed: 1,
    gemini_skipped: 0,
    disagreements: 1,
    steps: [
      {
        step_number: 1,
        step_title: "Data & Schema Integrity",
        claude: "✅ PASSED",
        gemini: "✅ PASSED",
        disagreement: false,
        score_claude: 92,
        score_gemini: 90,
        notes: "",
      },
      {
        step_number: 2,
        step_title: "Strategy & Signal Logic",
        claude: "✅ PASSED",
        gemini: "✅ PASSED",
        disagreement: false,
        score_claude: 88,
        score_gemini: 86,
        notes: "",
      },
      {
        step_number: 3,
        step_title: "Options Pricing Engine",
        claude: "✅ PASSED",
        gemini: "❌ FAILED",
        disagreement: true,
        score_claude: 85,
        score_gemini: 61,
        notes: "gemini flagged a delta-tolerance edge case Claude did not",
      },
      {
        step_number: 4,
        step_title: "Forecasting Engine",
        claude: "✅ PASSED",
        gemini: "✅ PASSED",
        disagreement: false,
        score_claude: 90,
        score_gemini: 91,
        notes: "",
      },
      {
        step_number: 5,
        step_title: "Macro Regime Engine",
        claude: "✅ PASSED",
        gemini: "✅ PASSED",
        disagreement: false,
        score_claude: 87,
        score_gemini: 89,
        notes: "",
      },
      {
        step_number: 6,
        step_title: "Sizing & Risk",
        claude: "✅ PASSED",
        gemini: "✅ PASSED",
        disagreement: false,
        score_claude: 93,
        score_gemini: 92,
        notes: "",
      },
      {
        step_number: 7,
        step_title: "Execution & Kill-Switch",
        claude: "✅ PASSED",
        gemini: "✅ PASSED",
        disagreement: false,
        score_claude: 95,
        score_gemini: 94,
        notes: "",
      },
      {
        step_number: 8,
        step_title: "LLM & Advisory Layer",
        claude: "✅ PASSED",
        gemini: "✅ PASSED",
        disagreement: false,
        score_claude: 84,
        score_gemini: 88,
        notes: "",
      },
    ],
  },
  legacy_audit: {
    available: true,
    all_passed: false,
    steps: [
      { step: "step_1_pandera_schema", passed: true, status: "PASSED" },
      { step: "step_2_lookahead_perturbation", passed: true, status: "PASSED" },
      {
        step: "step_3_5_discrepancy_analysis",
        passed: true,
        status: "Perfect Alignment",
      },
      {
        step: "step_4_signal_registry_health",
        passed: false,
        status: "FAILED",
      },
      { step: "step_7_simulation_impact", passed: true, status: "OK / OK" },
    ],
    reason: null,
  },
};




// Factor z-scores for a subset of PORTFOLIO's holdings, deliberately NOT
// covering every symbol -- DUK (held) has no entry, exercising the "held
// symbol never scored by the pipeline" honesty branch (unmatched_symbols).
// Plain numbers (not `FactorExposure`'s nullable fields) -- this fixture
// never has a missing factor for a matched symbol.
const ATTRIBUTION_FACTORS: Record<
  string,
  Record<keyof FactorExposure, number>
> = {
  AAPL: {
    value_z: -0.3,
    quality_z: 1.1,
    lowvol_z: 0.2,
    size_z: -1.8,
    multifactor_composite: 0.25,
  },
  MSFT: {
    value_z: -0.5,
    quality_z: 1.3,
    lowvol_z: 0.3,
    size_z: -1.9,
    multifactor_composite: 0.3,
  },
  NVDA: {
    value_z: -0.9,
    quality_z: 0.8,
    lowvol_z: -1.1,
    size_z: -1.6,
    multifactor_composite: 0.15,
  },
  V: {
    value_z: 0.4,
    quality_z: 1.6,
    lowvol_z: 0.6,
    size_z: -1.2,
    multifactor_composite: 0.55,
  },
  COST: {
    value_z: -0.2,
    quality_z: 1.2,
    lowvol_z: 0.9,
    size_z: -0.3,
    multifactor_composite: 0.5,
  },
};

const ATTRIBUTION_FACTOR_KEYS: (keyof FactorExposure)[] = [
  "value_z",
  "quality_z",
  "lowvol_z",
  "size_z",
  "multifactor_composite",
];

// Hand-grouped clusters over PORTFOLIO's six holdings: mega-cap tech
// co-moves; the payments/staples pair moves together more loosely; DUK (a
// single utility) is a genuine singleton -- avg_intra_corr null, no pair to
// correlate against.
const ATTRIBUTION_CLUSTER_GROUPS: {
  id: number;
  symbols: string[];
  avg_intra_corr: number | null;
}[] = [
  { id: 1, symbols: ["AAPL", "MSFT", "NVDA"], avg_intra_corr: 0.71 },
  { id: 2, symbols: ["V", "COST"], avg_intra_corr: 0.38 },
  { id: 3, symbols: ["DUK"], avg_intra_corr: null },
];

function mockPortfolioAttribution(): PortfolioAttribution {
  // PORTFOLIO's fixture positions always carry a real market_value; the `?? 0`
  // only satisfies PortfolioPositionView's nullable typing (a real account
  // position can lack a live quote) and is never exercised here.
  const heldValues: Record<string, number> = Object.fromEntries(
    PORTFOLIO.positions.map((p) => [p.symbol, p.market_value ?? 0]),
  );
  const heldSymbols = Object.keys(heldValues);
  const totalValue = Object.values(heldValues).reduce((a, b) => a + b, 0);

  const matched = heldSymbols.filter((s) => s in ATTRIBUTION_FACTORS).sort();
  const unmatched = heldSymbols
    .filter((s) => !(s in ATTRIBUTION_FACTORS))
    .sort();
  const matchedValue = matched.reduce((a, s) => a + heldValues[s], 0);

  const exposures = Object.fromEntries(
    ATTRIBUTION_FACTOR_KEYS.map((k) => {
      if (matchedValue <= 0) return [k, null];
      const sum = matched.reduce(
        (a, s) => a + ATTRIBUTION_FACTORS[s][k] * heldValues[s],
        0,
      );
      return [k, sum / matchedValue];
    }),
  ) as unknown as FactorExposure;

  const asOf = new Date(Date.now() - 5_400_000).toISOString();

  const clusters: CorrelationCluster[] = ATTRIBUTION_CLUSTER_GROUPS.map((g) => {
    const symbolsHeld = g.symbols.filter((s) => heldSymbols.includes(s));
    const clusterValue = symbolsHeld.reduce(
      (a, s) => a + (heldValues[s] ?? 0),
      0,
    );
    return {
      cluster_id: g.id,
      symbols: [...symbolsHeld].sort(),
      n_symbols: symbolsHeld.length,
      avg_intra_corr: g.avg_intra_corr,
      weight_pct: totalValue > 0 ? clusterValue / totalValue : null,
      insufficient_history: false,
    };
  })
    .filter((c) => c.n_symbols > 0)
    .sort((a, b) => (b.weight_pct ?? 0) - (a.weight_pct ?? 0));

  return {
    as_of: asOf,
    factor_exposure: {
      as_of: asOf,
      exposures,
      coverage: {
        held_count: heldSymbols.length,
        matched_count: matched.length,
        matched_value_pct: totalValue > 0 ? matchedValue / totalValue : null,
        unmatched_symbols: unmatched,
      },
      reason: null,
    },
    correlation_clusters: {
      clusters,
      lookback_days: 60,
      reason: null,
    },
  };
}

// ---- Manual-input Brinson-Fachler calculator (mock mirrors the real math,
// not a canned fixture -- this is a genuine client-editable calculator, so
// mock/live parity means the ARITHMETIC matches, not just the shape).
// Reimplements evaluation_engine.py::_calculate_brinson_fachler_compat and
// pilots/brinson.py::validate_brinson_fachler_rows in TS. Keep in sync with
// those two if either changes.

function round6(n: number): number {
  return Math.round(n * 1e6) / 1e6;
}

// Sector names (post-trim, non-blank) that appear more than once. Mirrors
// pilots/brinson.py::_find_duplicate_sectors -- see that function's docstring
// for why a duplicate sector name must be rejected rather than silently
// computed (it produces a dict-key collision in Sector Details downstream).
function mockDuplicateSectors(rows: BrinsonFachlerRow[]): string[] {
  const counts = new Map<string, number>();
  for (const r of rows) {
    const name = r.sector.trim();
    if (!name) continue;
    counts.set(name, (counts.get(name) || 0) + 1);
  }
  return [...counts.entries()]
    .filter(([, n]) => n > 1)
    .map(([name]) => name)
    .sort();
}

function mockValidateBrinsonFachlerRows(rows: BrinsonFachlerRow[]): string[] {
  const warnings: string[] = [];
  const validRows = rows.filter((r) => r.sector.trim() !== "");
  if (validRows.length === 0) return ["No rows with a non-blank sector name."];

  const dupes = mockDuplicateSectors(rows);
  if (dupes.length > 0) {
    warnings.push(
      `Duplicate sector name(s) found: ${dupes.join(", ")} — each sector must appear in exactly one row.`,
    );
  }

  const pSum = validRows.reduce((a, r) => a + (r.portfolio_weight_pct || 0), 0);
  const bSum = validRows.reduce((a, r) => a + (r.benchmark_weight_pct || 0), 0);

  if (Math.abs(pSum - 100) > 1) {
    warnings.push(
      `Portfolio weights sum to ${pSum.toFixed(2)}% (expected ~100%).`,
    );
  }
  if (Math.abs(bSum - 100) > 1) {
    warnings.push(
      `Benchmark weights sum to ${bSum.toFixed(2)}% (expected ~100%).`,
    );
  }
  if (validRows.some((r) => (r.portfolio_weight_pct || 0) < 0)) {
    warnings.push(
      "Negative values found in Portfolio Weight — long-only attribution typically requires non-negative weights.",
    );
  }
  if (validRows.some((r) => (r.benchmark_weight_pct || 0) < 0)) {
    warnings.push(
      "Negative values found in Benchmark Weight — long-only attribution typically requires non-negative weights.",
    );
  }
  if (pSum === 0 && bSum === 0) {
    warnings.push("All weights are zero — nothing to attribute.");
  }
  return warnings;
}

function mockComputeBrinsonFachler(
  rows: BrinsonFachlerRow[],
): BrinsonFachlerResult {
  const validRows = rows.filter((r) => r.sector.trim() !== "");
  if (validRows.length === 0) {
    throw new ApiError("No rows with a non-blank sector name.", 422);
  }

  // Hard reject (matches pilots/brinson.py::compute_brinson_fachler): a
  // duplicate sector name would silently collide in sectorDetails[s.sector]
  // below, exactly like the Python dict-comprehension bug this mirrors.
  const dupes = mockDuplicateSectors(rows);
  if (dupes.length > 0) {
    throw new ApiError(
      `Duplicate sector name(s) found: ${dupes.join(", ")}. Each sector must appear in exactly one row -- merge or rename the duplicates before submitting.`,
      422,
    );
  }

  let rP = 0;
  let rB = 0;
  const sectorDetails: Record<string, BrinsonFachlerSectorDetail> = {};
  const perSector = validRows.map((row) => {
    const wP = (row.portfolio_weight_pct || 0) / 100;
    const retP = (row.portfolio_return_pct || 0) / 100;
    const wB = (row.benchmark_weight_pct || 0) / 100;
    const retB = (row.benchmark_return_pct || 0) / 100;
    rP += wP * retP;
    rB += wB * retB;
    return { sector: row.sector, wP, retP, wB, retB };
  });

  let totalAlloc = 0;
  let totalSelect = 0;
  let totalInter = 0;
  for (const s of perSector) {
    const allocationEffect = (s.wP - s.wB) * (s.retB - rB);
    const selectionEffect = s.wB * (s.retP - s.retB);
    const interactionEffect = (s.wP - s.wB) * (s.retP - s.retB);
    totalAlloc += allocationEffect;
    totalSelect += selectionEffect;
    totalInter += interactionEffect;
    sectorDetails[s.sector] = {
      weight_p: round6(s.wP),
      weight_b: round6(s.wB),
      return_p: round6(s.retP),
      return_b: round6(s.retB),
      allocation_effect: round6(allocationEffect),
      selection_effect: round6(selectionEffect),
      interaction_effect: round6(interactionEffect),
      total_attribution: round6(
        allocationEffect + selectionEffect + interactionEffect,
      ),
    };
  }

  return {
    "Portfolio Return": rP,
    "Benchmark Return": rB,
    "Active Return": rP - rB,
    "Allocation Effect": totalAlloc,
    "Selection Effect": totalSelect,
    "Interaction Effect": totalInter,
    "Attribution Sum": totalAlloc + totalSelect + totalInter,
    "Sector Details": sectorDetails,
    validation_warnings: mockValidateBrinsonFachlerRows(rows),
  };
}

// ---- Observability / Mission Control fixture ----
// Portfolio-level risk stats: a healthy, plausible track record (not
// deployable-badge territory — this is account risk, not a strategy gate).
function mockPortfolioRisk(): PortfolioRiskMetrics {
  return {
    sharpe_ratio: 1.18,
    calmar_ratio: 2.4,
    max_drawdown: -0.146,
    max_drawdown_duration_days: 34,
    cagr: 0.187,
    n_snapshots: 87,
    min_snapshots_required: 20,
    reason: null,
  };
}

// Drawdown is derived FROM the same synthesized equity series (running-peak
// math), not an independent random series — keeps the fixture internally
// consistent the way the real endpoint's numbers are.
function mockEquityDrawdownCurve(range: PerfRange): EquityDrawdownCurve {
  const raw = synthCurve("account-equity-drawdown", range, 0.12, 0.09, 44000);
  let peak = -Infinity;
  const points: EquityDrawdownPoint[] = raw.map((p) => {
    peak = Math.max(peak, p.value);
    const drawdown = peak > 0 ? (p.value - peak) / peak : 0;
    return { date: p.date, equity: p.value, drawdown: +drawdown.toFixed(4) };
  });
  return { range, points, reason: null };
}

function mockRegimeOverlay(): RegimeOverlay {
  // kill_switch_active reflects the SAME mock kill-switch state Settings'
  // pause/resume automation controls (readKillSwitch/writeKillSwitch, shared
  // with getAutomationStatus) rather than a hardcoded false — so pausing
  // automation actually flips the "Kill switch ACTIVE" badge here too,
  // making that honesty branch reachable in a live mock session, not just
  // via a test-only override.
  const ks = readKillSwitch();
  return {
    as_of: new Date(Date.now() - 5 * 60_000).toISOString(),
    market_regime: "RISK ON",
    vix: 14.8,
    sahm_rule: 0.13,
    high_yield_oas: 3.21,
    yield_curve: 0.42,
    hmm_risk_on_probability: 0.78,
    kill_switch_active: ks.active,
    macro_regime_gate_enabled: readMacroGateEnabled(),
    // Quiet by default (no live macro kill event in the demo) -- the
    // Models screen's macro-gate banner only lights up when this AND
    // macro_regime_gate_enabled above are both true, exactly like the real
    // gate/kill-switch combination check.
    macro_kill_switch: false,
    reason: null,
    // Always writable in the mock (matches mockLlmStatus's convention above)
    // so the demo can exercise the write flow with zero config.
    macro_gate_writable: true,
    macro_gate_writable_note:
      "Writes persist to .env and apply on the next daemon/pipeline launch.",
  };
}

function mockPortfolioForecastSkill(horizon: number): PortfolioForecastSkill {
  const rng = seeded(horizon * 7919 + 13);
  const models = ["arima", "monte_carlo", "holt_winters", "cnn_lstm"];
  const curve = models.flatMap((m) =>
    [-0.3, -0.1, 0.1, 0.3].map((center) => ({
      model_name: m,
      horizon_days: horizon,
      bin_center: center,
      // Some bins honestly null (too few samples in that bucket) — matches
      // the per-symbol mockForecast's same convention.
      mean_pct_error: rng() < 0.15 ? null : +((rng() - 0.5) * 0.1).toFixed(4),
      count: Math.floor(rng() * 40) + 5,
    })),
  );
  const raw = models.map(() => 0.1 + rng());
  const tot = raw.reduce((a, b) => a + b, 0);
  const skill_weights: Record<string, number> = {};
  // Skill weights cover blend-eligible models only: the Monte Carlo one is
  // monte_carlo_median since the 2026-12 forecast review (monte_carlo, the
  // mean, is measurement-only and keeps its ledger/curve rows).
  models.forEach((m, i) => (skill_weights[m === "monte_carlo" ? "monte_carlo_median" : m] = +(raw[i] / tot).toFixed(3)));
  return {
    horizon_days: horizon,
    window_days: 180,
    min_obs: 30,
    reliability_curve: curve,
    skill_weights,
    pending: Math.floor(rng() * 12) + 2,
    completed: Math.floor(rng() * 300) + 120,
    reason: null,
  };
}

// Same symbol universe mockRiskGateBlocks/mockCircuitBreakers/
// mockSizingCapEvents already use, so mock mode's cross-section stories stay
// consistent (a cap event on NVDA, a risk-gate block on AMD -- and now a
// forecast-skill row for each of them too).
const FORECAST_SKILL_SYMBOLS = ["AAPL", "MSFT", "NVDA", "TSLA", "AMD"];

function mockForecastSkillBySymbol(horizon: number): ForecastSkillBySymbol {
  const models = ["arima", "monte_carlo", "holt_winters", "cnn_lstm"];
  const MC_NOMINAL_COVERAGE_PCT = 90.0;
  const rows: ForecastSkillSymbolRow[] = FORECAST_SKILL_SYMBOLS.map(
    (symbol, i) => {
      const rng = seeded(horizon * 7919 + symbol.charCodeAt(0) * 31 + i);
      // One symbol (the last) is deliberately cold-start -- zero history yet,
      // even though it's part of the requested universe -- to exercise the
      // "never silently omit a requested symbol" rendering path in mock mode
      // too, not just in the backend's own unit tests. Every *_pct/*_score
      // field this cold-start symbol carries stays honestly null, mirroring
      // pilots/observability.py's own "insufficient history" gate.
      if (i === FORECAST_SKILL_SYMBOLS.length - 1) {
        return {
          symbol,
          pending: 0,
          completed: 0,
          skill_weights: {},
          n_by_model: {},
          decay_pct: null,
          decay_reason: "No forecast history yet — run the pipeline to accumulate it.",
          mc_coverage_n: 0,
          mc_coverage_pct: null,
          mc_nominal_coverage_pct: MC_NOMINAL_COVERAGE_PCT,
          mc_interval_score: null,
          mc_coverage_reason: "No forecast history yet — run the pipeline to accumulate it.",
        };
      }
      const raw = models.map(() => 0.1 + rng());
      const tot = raw.reduce((a, b) => a + b, 0);
      const skill_weights: Record<string, number> = {};
      const n_by_model: Record<string, number> = {};
      models.forEach((m, j) => {
        // Blend-eligible MC key since 2026-12 (see mockForecast).
        skill_weights[m === "monte_carlo" ? "monte_carlo_median" : m] = +(raw[j] / tot).toFixed(3);
        n_by_model[m] = Math.floor(rng() * 80) + 30;
      });
      const completed = Math.floor(rng() * 60) + 20;
      // decay_pct: positive = degrading, negative = improving (see the
      // helper's own docstring in pilots/observability.py). Symmetric
      // around 0 so both directions show up across the mocked universe.
      const decayPct = +((rng() - 0.5) * 20).toFixed(1);
      const mcCoverageN = Math.floor(rng() * 30) + 5;
      const mcCoveragePct = +(80 + rng() * 15).toFixed(1);
      const mcIntervalScore = +(5 + rng() * 25).toFixed(2);
      return {
        symbol,
        pending: Math.floor(rng() * 4) + 1,
        completed,
        skill_weights,
        n_by_model,
        decay_pct: decayPct,
        decay_reason: null,
        mc_coverage_n: mcCoverageN,
        mc_coverage_pct: mcCoveragePct,
        mc_nominal_coverage_pct: MC_NOMINAL_COVERAGE_PCT,
        mc_interval_score: mcIntervalScore,
        mc_coverage_reason: null,
      };
    },
  );
  return {
    horizon_days: horizon,
    window_days: 180,
    min_obs: 30,
    rows,
    reason: null,
  };
}

// The honest "no forecast history yet" degrade -- exported for the same
// reason as mockSizingCapAuditDisabled above:
// Observability.test.tsx's COLD_START fixture pins to this canonical shape
// rather than hand-rolling its own copy.
export function mockForecastSkillBySymbolEmpty(): ForecastSkillBySymbol {
  return {
    horizon_days: 30,
    window_days: 180,
    min_obs: 30,
    rows: [],
    reason: "No forecast history yet — run the pipeline to accumulate it.",
  };
}

// Mission Control's data-latency heatmap (market_data_latency.py's
// in-process ring buffer). Tracking is OFF by default in real deployments
// (MARKET_DATA_LATENCY_TRACKING_ENABLED=false) -- mockLatencyHeatmapDisabled
// is the honest cold-start shape most operators will actually see; the
// "on" fixture below is for exercising the populated-table rendering path
// in mock mode.
function mockLatencyHeatmap(): LatencyHeatmap {
  const now = Date.now();
  const rng = seeded(4242);
  const rows: LatencySample[] = FORECAST_SKILL_SYMBOLS.map((symbol, i) => {
    const latency = +(0.3 + rng() * (i === 1 ? 6 : 2)).toFixed(3); // MSFT deliberately slow
    const quoteTs = new Date(now - (i + 1) * 90_000 - latency * 1000);
    return {
      symbol,
      source: i % 2 === 0 ? "fmp" : "yfinance",
      quote_timestamp: quoteTs.toISOString(),
      ingested_at: new Date(quoteTs.getTime() + latency * 1000).toISOString(),
      latency_seconds: latency,
      is_stale: latency > 3,
    };
  }).sort(
    (a, b) =>
      new Date(b.ingested_at).getTime() - new Date(a.ingested_at).getTime(),
  );
  const latencies = rows.map((r) => r.latency_seconds).sort((a, b) => a - b);
  const mid = latencies[Math.floor(latencies.length / 2)];
  const worst = rows.reduce((w, r) =>
    r.latency_seconds > w.latency_seconds ? r : w,
  );
  return {
    tracking_enabled: true,
    count: rows.length,
    p50: mid,
    p95: latencies[latencies.length - 1],
    worst_symbol: worst.symbol,
    worst_p95: worst.latency_seconds,
    rows,
    reason: null,
  };
}

// The honest "tracking disabled" degrade -- exported for the same reason as
// the other mock*Disabled/*Empty helpers: Observability.test.tsx's
// COLD_START fixture pins to this canonical shape.
export function mockLatencyHeatmapDisabled(): LatencyHeatmap {
  return {
    tracking_enabled: false,
    count: 0,
    p50: null,
    p95: null,
    worst_symbol: null,
    worst_p95: null,
    rows: [],
    reason:
      "MARKET_DATA_LATENCY_TRACKING_ENABLED is False — latency samples are not recorded this process.",
  };
}

function mockRiskGateBlocks(): RiskGateBlockLog {
  const now = Date.now();
  const entries: RiskGateBlockEntry[] = [
    {
      ts: new Date(now - 40 * 60_000).toISOString(),
      check: "max_correlation",
      reason:
        "Correlation with the existing NVDA position (0.86) exceeds the 0.80 threshold.",
      symbol: "AMD",
      side: "buy",
      qty: 12,
      strategy_id: "cross-sectional-momentum",
    },
    {
      ts: new Date(now - 6 * 3600_000).toISOString(),
      check: "portfolio_heat",
      reason:
        "Adding this position would raise portfolio heat to 6.4%, above the 5% cap.",
      symbol: "TSLA",
      side: "buy",
      qty: 5,
      strategy_id: "trend-following",
    },
  ];
  return { entries, count: entries.length, reason: null };
}

// Comfortably under the 6% default MAX_PORTFOLIO_HEAT ceiling — a healthy
// steady-state reading, not the alarming edge case (see over_limit tests for
// that branch).
function mockPortfolioHeat(): PortfolioHeatMetric {
  const maxHeat = 0.06;
  const heatPct = 0.021;
  return {
    heat_pct: heatPct,
    max_portfolio_heat: maxHeat,
    over_limit: heatPct > maxHeat,
    n_positions: 4,
    as_of: new Date(Date.now() - 20 * 60_000).toISOString(),
    reason: null,
  };
}

// Deliberately mixes a CRITICAL and two WARNING trips (rather than an
// all-clear fixture) so the severity chips/KPI strip exercise both colors by
// default, matching mockRiskGateBlocks' own AMD/TSLA scenario above (same
// checks, same symbols) -- these are the deduped/classified projection of
// that same underlying block log, not independent data. The third trip
// deliberately has threshold/observed/triggered_at ALL null -- a real,
// legitimate shape (e.g. gui/circuit_breakers.py's max_position_size check
// carries no threshold field, and a kill-switch sentinel with no readable
// mtime carries no triggered_at) -- so mock mode actually demonstrates the
// null-guard rendering path, not just the fully-populated one.
function mockCircuitBreakers(): CircuitBreakerSummary {
  const now = Date.now();
  const trips: CircuitBreakerTrip[] = [
    {
      name: "portfolio_heat",
      severity: "CRITICAL",
      summary: "Portfolio heat exceeded 5%",
      triggered_at: new Date(now - 6 * 3600_000).toISOString(),
      threshold: 0.05,
      observed: 0.064,
    },
    {
      name: "max_correlation",
      severity: "WARNING",
      summary: "Correlation cap blocked AMD",
      triggered_at: new Date(now - 40 * 60_000).toISOString(),
      threshold: 0.8,
      observed: 0.86,
    },
    {
      name: "max_position_size",
      severity: "WARNING",
      summary: "Position size limit blocked NVDA",
      triggered_at: null,
      threshold: null,
      observed: null,
    },
  ];
  return {
    trips,
    counts: { critical: 1, warning: 2, total: 3 },
    window_hours: 24,
    reason: null,
  };
}

// A healthy-but-not-idle host: comfortably below the 75%/90% CPU and 90%
// memory warning thresholds Observability.tsx's legacy-panel-derived
// annotations key off of, but not an all-zero fixture either -- exercises
// the normal rendering path. Unlike mockCircuitBreakers' one-null-trip-among-
// several mixing above, the "psutil unavailable" honesty branch is a
// WHOLE-OBJECT degrade (pilots/observability.py::_empty_system_telemetry --
// psutil_available:false, every metric null), so it can't be folded into
// this happy-path default without blanking the tiles the "renders system
// telemetry tiles from the mock" test below asserts on. See
// mockSystemTelemetryUnavailable() immediately below for the canonical
// mock-owned copy of that shape.
function mockSystemTelemetry(): SystemTelemetry {
  return {
    psutil_available: true,
    cpu_percent: 18.4,
    cpu_count_logical: 10,
    load_avg_1m: 2.3,
    memory_percent: 61.2,
    memory_used_bytes: 10_500_000_000,
    memory_total_bytes: 17_179_869_184,
    disk_percent: 42.7,
    disk_used_bytes: 211_000_000_000,
    disk_total_bytes: 494_353_338_368,
    process_rss_bytes: 182_000_000,
    process_cpu_percent: 3.1,
    process_threads: 6,
    sampled_at: new Date().toISOString(),
    reason: null,
  };
}

// The honest "psutil unavailable" degrade -- an exact mirror of
// pilots/observability.py::_empty_system_telemetry's shape (every metric
// null, psutil_available:false, reason set). Exported (matching the
// __resetMockDataUniverse convention above) for two consumers: (1)
// mockObservabilitySummary below, gated behind the
// stockpy.mock.observability_cold_start devtools toggle (see
// readObservabilityColdStart above) so this branch is reachable by actually
// running the app, not only through tests; (2) Observability.test.tsx's
// cold-start case, so that test is pinned to this canonical, mock-owned copy
// instead of a hand-rolled object that could silently drift from the real
// backend's shape -- closing the gap where PR #427 added mockSystemTelemetry
// with this honest branch reachable only via a test-only hand-built object.
export function mockSystemTelemetryUnavailable(
  reason = "psutil is not available in this environment.",
): SystemTelemetry {
  return {
    psutil_available: false,
    cpu_percent: null,
    cpu_count_logical: null,
    load_avg_1m: null,
    memory_percent: null,
    memory_used_bytes: null,
    memory_total_bytes: null,
    disk_percent: null,
    disk_used_bytes: null,
    disk_total_bytes: null,
    process_rss_bytes: null,
    process_cpu_percent: null,
    process_threads: null,
    sampled_at: null,
    reason,
  };
}

// ---- Sizing Cap-Event Audit Trail (G7) ----
// A mix of capped and uncapped events, plus one with no strategy_id (the
// global-aggregate sizing path) -- exercises the "not every event is a
// cap event" and "strategy_id can be null" rendering paths, not just a
// wall-to-wall capped happy path.
function mockSizingCapEvents(): SizingCapEvent[] {
  const now = Date.now();
  return [
    {
      id: 3,
      timestamp: new Date(now - 30 * 60_000).toISOString(),
      cycle_id: "cycle-118",
      symbol: "NVDA",
      strategy_id: "timeseries_momentum",
      raw_weight: 0.32,
      final_weight: 0.2,
      binding_constraint: "kelly_cap",
      was_capped: true,
    },
    {
      id: 2,
      timestamp: new Date(now - 90 * 60_000).toISOString(),
      cycle_id: "cycle-117",
      symbol: "TSLA",
      strategy_id: null,
      raw_weight: 0.28,
      final_weight: 0.28,
      binding_constraint: null,
      was_capped: false,
    },
    {
      id: 1,
      timestamp: new Date(now - 150 * 60_000).toISOString(),
      cycle_id: "cycle-116",
      symbol: "SPY",
      strategy_id: "multifactor_lowvol_size",
      // Kelly FRACTIONS like the live audit rows (Observability renders them
      // with fromFraction) -- 4.1/3.0 here used to render as 410%/300%.
      raw_weight: 0.041,
      final_weight: 0.03,
      binding_constraint: "portfolio_gross",
      was_capped: true,
    },
  ];
}

function mockSizingCapAuditTrail(): SizingCapAuditTrail {
  const events = mockSizingCapEvents();
  return {
    events,
    count: events.length,
    capped_count: events.filter((e) => e.was_capped).length,
    audit_enabled: true,
    escalation_enabled: true,
    escalation_threshold_cycles: 5,
    escalation_factor: 0.5,
    reason: null,
  };
}

// The honest "audit disabled" degrade -- exported (matching the
// mockSystemTelemetryUnavailable convention above) so both mock-mode devtools
// toggling and the co-located screen test are pinned to the same
// canonical shape.
export function mockSizingCapAuditDisabled(): SizingCapAuditTrail {
  return {
    events: [],
    count: 0,
    capped_count: 0,
    audit_enabled: false,
    escalation_enabled: false,
    escalation_threshold_cycles: 5,
    escalation_factor: 0.5,
    reason:
      "SIZING_CAP_AUDIT_ENABLED is False -- the durable cap-event log is not being written this run.",
  };
}

// ---- Heartbeat Age (G7) ----
// A "Fresh" (<60s) sample by default so mock mode exercises the normal
// rendering path; mockHeartbeatNoData below is the honest cold-start degrade.
function mockHeartbeatSummary(): HeartbeatSummary {
  return {
    age_seconds: 24.0,
    status: "🟢 Fresh",
    history_available: false,
    history_note:
      'The legacy Streamlit "Heartbeat Age Trend" sparkline is a 60-sample ring buffer held only in st.session_state -- never persisted to disk -- so there is no durable history for this endpoint to serve honestly. Only the current sample is real.',
    reason: null,
  };
}

// The honest "no heartbeat file yet" degrade -- exported for the same reason
// as mockSizingCapAuditDisabled above.
export function mockHeartbeatNoData(): HeartbeatSummary {
  return {
    age_seconds: null,
    status: "⚪ No heartbeat",
    history_available: false,
    history_note:
      'The legacy Streamlit "Heartbeat Age Trend" sparkline is a 60-sample ring buffer held only in st.session_state -- never persisted to disk -- so there is no durable history for this endpoint to serve honestly. Only the current sample is real.',
    reason:
      "No heartbeat file yet -- output/heartbeat.txt is written only by main_orchestrator.py's async heartbeat task.",
  };
}

// ---- Strategy P&L (G7) ----
// One tagged-strategy row plus one strategy_id:null row (untagged trades) --
// exercises the "real money grouped under a null bucket" honesty path, not
// just an all-tagged happy path.
function mockStrategyPnlSummary(): StrategyPnlSummary {
  return {
    rows: [
      {
        strategy_id: "timeseries_momentum",
        realized_pnl: 842.15,
        trade_count: 11,
      },
      {
        strategy_id: "cross_sectional_momentum",
        realized_pnl: 213.4,
        trade_count: 4,
      },
      { strategy_id: null, realized_pnl: -58.2, trade_count: 2 },
    ],
    total_realized_pnl: 997.35,
    reason: null,
  };
}

// The honest "no closed trades yet" degrade -- exported for the same reason
// as mockSizingCapAuditDisabled above.
export function mockStrategyPnlEmpty(): StrategyPnlSummary {
  return {
    rows: [],
    total_realized_pnl: null,
    reason: "No closed trades in the transactions store yet.",
  };
}

function mockObservabilitySummary(
  range: PerfRange,
  horizon: number,
): ObservabilitySummary {
  return {
    portfolio_risk: mockPortfolioRisk(),
    portfolio_heat: mockPortfolioHeat(),
    equity_curve: mockEquityDrawdownCurve(range),
    regime: mockRegimeOverlay(),
    forecast_skill: mockPortfolioForecastSkill(horizon),
    forecast_skill_by_symbol: readObservabilityColdStart()
      ? mockForecastSkillBySymbolEmpty()
      : mockForecastSkillBySymbol(horizon),
    risk_gate_blocks: mockRiskGateBlocks(),
    circuit_breakers: mockCircuitBreakers(),
    system_telemetry: readObservabilityColdStart()
      ? mockSystemTelemetryUnavailable()
      : mockSystemTelemetry(),
    // Tracking defaults OFF in real deployments -- mock mode's cold-start
    // toggle mirrors that as the "clean" state, matching every other
    // opt-in-flag section here (sizing_cap_audit).
    latency_heatmap: readObservabilityColdStart()
      ? mockLatencyHeatmapDisabled()
      : mockLatencyHeatmap(),
    sizing_cap_audit: readObservabilityColdStart()
      ? mockSizingCapAuditDisabled()
      : mockSizingCapAuditTrail(),
    heartbeat: readObservabilityColdStart()
      ? mockHeartbeatNoData()
      : mockHeartbeatSummary(),
    strategy_pnl: readObservabilityColdStart()
      ? mockStrategyPnlEmpty()
      : mockStrategyPnlSummary(),
  };
}

// GET /observability/logs fixture -- deliberately mixes levels (INFO through
// CRITICAL) plus one unparseable traceback-continuation line, so mock mode
// exercises the tally KPI strip, the systemic/symbol-specific counts, AND
// the "kept but unparsed" rendering path, not just an all-INFO happy path.
function mockObservabilityLogs(limit: number): LogAggregation {
  const now = Date.now();
  const iso = (minsAgo: number) =>
    new Date(now - minsAgo * 60_000).toISOString();
  const all: LogAggregationEntry[] = [
    {
      timestamp: iso(58),
      level: "INFO",
      logger_name: "main_orchestrator",
      message: "Cycle started (universe=42 symbols)",
      raw: `${iso(58)}  INFO      main_orchestrator — Cycle started (universe=42 symbols)`,
      parsed: true,
    },
    {
      timestamp: iso(52),
      level: "WARNING",
      logger_name: "data_engine",
      message: "Dead-lettered HKIT at stage=strategy: insufficient bars",
      raw: `${iso(52)}  WARNING   data_engine — Dead-lettered HKIT at stage=strategy: insufficient bars`,
      parsed: true,
    },
    {
      timestamp: iso(41),
      level: "ERROR",
      logger_name: "strategy_engine",
      message: "for symbol NVDA: model missing, skipping",
      raw: `${iso(41)}  ERROR     strategy_engine — for symbol NVDA: model missing, skipping`,
      parsed: true,
    },
    {
      timestamp: iso(40),
      level: null,
      logger_name: null,
      message: '  File "strategy_engine.py", line 214, in evaluate_security',
      raw: '  File "strategy_engine.py", line 214, in evaluate_security',
      parsed: false,
    },
    {
      timestamp: iso(12),
      level: "CRITICAL",
      logger_name: "macro_engine",
      message: "FRED unavailable, macro fetch aborted",
      raw: `${iso(12)}  CRITICAL  macro_engine — FRED unavailable, macro fetch aborted`,
      parsed: true,
    },
    {
      timestamp: iso(2),
      level: "INFO",
      logger_name: "main_orchestrator",
      message: "Cycle finished in 38.2s",
      raw: `${iso(2)}  INFO      main_orchestrator — Cycle finished in 38.2s`,
      parsed: true,
    },
  ];
  const entries = all.slice(-limit);
  return {
    log_path: "logs/investyo.log",
    total_lines: all.length,
    tally: {
      CRITICAL: 1,
      ERROR: 1,
      WARNING: 1,
      INFO: 2,
      DEBUG: 0,
      UNPARSED: 1,
    },
    systemic_count: 1,
    symbol_specific_count: 2,
    entries,
    returned_count: entries.length,
    reason: null,
  };
}

// The honest "no log file yet" degrade -- an exact mirror of
// pilots/observability.py::_empty_log_aggregation's shape (zeroed tally,
// empty entries, reason set). Unlike mockObservabilityLogs' own null-guard
// demonstration above (one unparsed traceback line mixed into an otherwise
// populated tail -- a per-ENTRY null-guard), this is a WHOLE-RESPONSE degrade
// (no log file has been written yet at all), so it can't be folded into the
// happy-path default without emptying the list the "renders the log
// aggregation KPI strip and entries from the mock" test asserts on. Exported
// (matching the __resetMockDataUniverse convention above) for two consumers:
// (1) the getObservabilityLogs mock API method below, gated behind the
// stockpy.mock.observability_cold_start devtools toggle (see
// readObservabilityColdStart above) so this branch is reachable by actually
// running the app, not only through tests; (2) Observability.test.tsx's
// empty-log-tail case, so that test is pinned to this canonical, mock-owned
// copy instead of a hand-rolled object that could silently drift from the
// real backend's shape -- closing the gap where PR #427 added
// mockObservabilityLogs with this honest branch reachable only via a
// test-only hand-built object.
export function mockEmptyLogAggregation(
  reason: string,
  logPath: string | null = "logs/investyo.log",
): LogAggregation {
  return {
    log_path: logPath,
    total_lines: 0,
    tally: {
      CRITICAL: 0,
      ERROR: 0,
      WARNING: 0,
      INFO: 0,
      DEBUG: 0,
      UNPARSED: 0,
    },
    systemic_count: 0,
    symbol_specific_count: 0,
    entries: [],
    returned_count: 0,
    reason,
  };
}

// ---- Control API (orchestrator daemon) fixture ----
// An IDLE daemon (is_running:false, current_run_id:null) with a populated,
// most-recent-first run history. Hand-written to exercise the Pipeline
// Dashboard's honesty branches, not just a clean happy path:
//   - varied `mode` (full / data / metrics) rendered as distinct badges
//   - a FAILED run carrying a real `error` string (never softened)
//   - a record with NO `mode` (an interval run predating the param) -> the
//     screen renders "—", never a fabricated "FULL"
//   - terminal records carry finished_at + duration; a null duration only ever
//     appears on a non-terminal (running/queued) record — see the running
//     fixture the test injects, never fabricated here
function controlRun(
  run_id: string,
  state: RunRecord["state"],
  mode: RunRecord["mode"],
  minsAgo: number,
  durationSeconds: number | null,
  reason: string,
  error: string | null,
): RunRecord {
  const now = Date.now();
  const started = now - minsAgo * 60_000;
  const terminal = state === "succeeded" || state === "failed";
  return {
    run_id,
    state,
    mode,
    started_at: new Date(started).toISOString(),
    finished_at:
      terminal && durationSeconds != null
        ? new Date(started + durationSeconds * 1000).toISOString()
        : null,
    duration_seconds: terminal ? durationSeconds : null,
    error,
    reason,
    progress: null,
  };
}

const CONTROL_RUN_HISTORY: RunRecord[] = [
  controlRun("orch-mock-5f2a", "succeeded", "full", 5, 41.8, "manual", null),
  controlRun("orch-mock-5e19", "succeeded", "data", 62, 12.4, "manual", null),
  controlRun(
    "orch-mock-5d07",
    "failed",
    "metrics",
    128,
    6.1,
    "manual",
    "ForecastingEngine: insufficient bars for NVDA (need >=22, got 9)",
  ),
  // An interval-triggered run with no `mode` recorded -> honest "—" in the UI.
  controlRun(
    "orch-mock-5c88",
    "succeeded",
    undefined,
    305,
    44.2,
    "interval",
    null,
  ),
];

// GET /runs/history's durable fixture -- deliberately LONGER than
// CONTROL_RUN_HISTORY (the in-memory 10-run ring GET /status returns) to
// demonstrate the whole point of the durable table: history that outlives a
// daemon restart, not just "the same 4 runs again." Includes one
// "interrupted" row (a cycle killed by a daemon restart, marked by the next
// start; finished_at/duration stay null -- see RunHistoryEntry in types.ts).
const RUN_HISTORY_DURABLE: RunRecord[] = [
  ...CONTROL_RUN_HISTORY,
  controlRun(
    "orch-mock-5c77",
    "interrupted",
    "full",
    300,
    null,
    "interval",
    "interrupted: the daemon stopped (restart/kill) before this run finished; its outcome was never recorded.",
  ),
  controlRun(
    "orch-mock-5b41",
    "succeeded",
    "full",
    365,
    39.7,
    "interval",
    null,
  ),
  controlRun(
    "orch-mock-5a02",
    "succeeded",
    "data",
    425,
    11.9,
    "interval",
    null,
  ),
  controlRun(
    "orch-mock-4f93",
    "failed",
    "full",
    488,
    22.3,
    "manual",
    "DataEngine: Robinhood login failed after 3 retries (session expired)",
  ),
  controlRun(
    "orch-mock-4e6c",
    "succeeded",
    "metrics",
    550,
    9.4,
    "interval",
    null,
  ),
  controlRun(
    "orch-mock-4d21",
    "succeeded",
    "full",
    612,
    43.1,
    "interval",
    null,
  ),
  controlRun(
    "orch-mock-4c05",
    "succeeded",
    "data",
    675,
    13.2,
    "interval",
    null,
  ),
];

function mockControlStatus(): ControlStatus {
  return {
    daemon_alive: true,
    is_running: false,
    current_run_id: null,
    interval_seconds: 300,
    engines_warm: true,
    started_at: new Date(Date.now() - 6 * 3600_000).toISOString(),
    last_run: CONTROL_RUN_HISTORY[0],
    run_history: CONTROL_RUN_HISTORY,
    kill_switch_active: false,
    kill_switch_reason: null,
    advisory_only: true,
    dry_run: false,
  };
}

async function delay<T>(v: T, ms = 260): Promise<T> {
  return new Promise((res) => setTimeout(() => res(v), ms));
}

// In-memory decision journal -- logDecision pushes into it, getDecisions
// reads from it, so a logged decision is genuinely visible on re-fetch within
// the mock session (not persisted across a page reload -- matches this
// module's other ephemeral, non-localStorage mock state).
const MOCK_DECISION_LOG: DecisionEntry[] = [
  {
    symbol: "AAPL",
    action_taken: "acted",
    signal_action: "BUY",
    conviction: 0.72,
    notes: "Sized to half -- position already large.",
    timestamp: new Date(Date.now() - 3 * 86_400_000).toISOString(),
    signal_ts: new Date(Date.now() - 3 * 86_400_000).toISOString(),
    trade_id: 42,
  },
];

/**
 * In-memory RLHF proposal store backing the Agentic Trading screen's "RLHF
 * Review Queue" section (RlhfReviewQueue.tsx) -- NOT the unrelated
 * `/calibration` statistical-reliability screen. Proposals originate only
 * from an AI agent via an MCP tool + the API; submitRlhfReview/exportRlhfSft
 * mutate this array in place (mirrors MOCK_DECISION_LOG's logDecision
 * pattern above) so a review genuinely disappears from the pending queue on
 * refetch within the mock session, not persisted across a page reload.
 *
 * Deliberately exercises every honesty branch: id 1 is pending with a null
 * `price`/`extra_context`/`rsi`/`sentiment_score` (agent couldn't resolve a
 * live quote, attach context, or source either technical input); id 2 is
 * `auto_approved: true` / already `status: "reviewed"` /
 * `human_rating: null` (never appears in the pending list, never shows a
 * rating control -- see getRlhfSummary's pending-only filter below); id 3 is
 * a normal human-reviewed row with both a rating and a corrective comment,
 * already exported to the SFT dataset; id 4 is a second pending row so the
 * KPI counts aren't trivially 0/1; id 5 is reviewed, 5-starred, with no
 * correction needed, and NOT yet exported -- the row exportRlhfSft acts on.
 */
const MOCK_RLHF_PROPOSALS: RlhfProposal[] = [
  {
    id: 1,
    created_at: new Date(Date.now() - 45 * 60_000).toISOString(),
    symbol: "NVDA",
    action: "BUY",
    quantity: 10,
    price: null,
    rationale:
      "RSI(2) deeply oversold with price still above SMA_200 -- a classic Larry Connors mean-reversion setup, no earnings inside the expected holding window.",
    confidence: 0.68,
    rsi: null,
    sentiment_score: null,
    extra_context: null,
    status: "pending",
    human_rating: null,
    human_correction: null,
    reviewed_at: null,
    auto_approved: false,
    sft_exported: false,
  },
  {
    id: 2,
    created_at: new Date(Date.now() - 3 * 3600_000).toISOString(),
    symbol: "TSLA",
    action: "SELL",
    quantity: 5,
    price: 248.31,
    rationale:
      "HMM regime flipped risk-off and momentum decayed below the strong-uptrend filter -- sizing down ahead of a possible macro kill-switch trip.",
    confidence: 0.91,
    rsi: 71.4,
    sentiment_score: -0.34,
    extra_context: { hmm_risk_on_probability: 0.22, vix: 24.8 },
    status: "reviewed",
    human_rating: null,
    human_correction: null,
    reviewed_at: new Date(Date.now() - 2 * 3600_000).toISOString(),
    auto_approved: true,
    sft_exported: false,
  },
  {
    id: 3,
    created_at: new Date(Date.now() - 26 * 3600_000).toISOString(),
    symbol: "AAPL",
    action: "HOLD",
    quantity: null,
    price: 227.55,
    rationale:
      "Multifactor composite is neutral and there's no confirming catalyst -- staying flat rather than chasing a marginal signal.",
    confidence: 0.54,
    rsi: 49.1,
    sentiment_score: 0.05,
    extra_context: { multifactor_composite: 0.11 },
    status: "reviewed",
    human_rating: 4,
    human_correction:
      "Agreed with the hold, but the rationale undersells earnings-date risk -- should flag Days_To_Earnings explicitly next time.",
    reviewed_at: new Date(Date.now() - 25 * 3600_000).toISOString(),
    auto_approved: false,
    sft_exported: true,
  },
  {
    id: 4,
    created_at: new Date(Date.now() - 10 * 60_000).toISOString(),
    symbol: "MSFT",
    action: "BUY",
    quantity: 8,
    price: 412.02,
    rationale:
      "Cross-sectional 12-1M momentum rank in the top decile, low realized vol, quality factor z-score strongly positive.",
    confidence: 0.77,
    rsi: 58.9,
    sentiment_score: 0.21,
    extra_context: { xsec_momentum_rank: 0.94 },
    status: "pending",
    human_rating: null,
    human_correction: null,
    reviewed_at: null,
    auto_approved: false,
    sft_exported: false,
  },
  {
    id: 5,
    created_at: new Date(Date.now() - 30 * 3600_000).toISOString(),
    symbol: "GOOGL",
    action: "BUY",
    quantity: 4,
    price: 178.4,
    rationale:
      "Value + quality composite both strongly positive, sector rotation into Communication Services confirmed by Sector Heat Factor.",
    confidence: 0.83,
    rsi: 55.3,
    sentiment_score: 0.28,
    extra_context: null,
    status: "reviewed",
    human_rating: 5,
    human_correction: null,
    reviewed_at: new Date(Date.now() - 29 * 3600_000).toISOString(),
    auto_approved: false,
    sft_exported: false,
  },
];

/**
 * Honest fixture for the CLI command manifest (GET /commands). Deliberately
 * exercises every branch the command bar must handle: a required option
 * (`validation.harness --strategy`), a variadic option (`preflight --skip`), a
 * flag with no value (`--json`), an option with `choices` (`snapshot_diff
 * --format`), a `null` description, and a subcommand command with an alias and
 * a required positional (`prompt_registry get <id>`). Mirrors the real shape
 * emitted by scripts/build_command_manifest.py.
 */
const MOCK_COMMAND_MANIFEST: CommandManifest = {
  generated_at: "2026-07-17T12:00:00+00:00",
  command_count: 5,
  dead_letters: [],
  reason: null,
  // The live STRATEGY_REGISTRY from scripts/refresh_validations.py, kept in
  // sync with commandParse.ts's REGISTERED_STRATEGIES constant on purpose.
  strategy_registry: [
    "rsi2_mean_reversion",
    "timeseries_momentum",
    "macd_trend",
    "coppock_momentum",
    "multifactor_lowvol_size",
    "garch_vol_target",
    "cross_sectional_momentum",
    "relative_strength_xsec",
    "rsi14_extremes",
    "sortino_drawdown",
    "dividend_yield_edgar_pit",
    "deep_value_edgar_pit",
    "value_quality_edgar_pit",
    "macro_regime_pit",
    "forecast_direction_arima_hw",
    "signal_replay_balanced_blend",
    "sector_quality_rank",
    "lgbm_ranker",
    "pairs_trading",
    "aroon_trend",
  ],
  commands: [
    {
      name: "validation.harness",
      invocation: "python -m validation.harness",
      aliases: [],
      description:
        "Run the strategy validation harness (PBO/DSR/Sharpe/MaxDD gates).",
      positionals: [],
      subcommands: [],
      options: [
        {
          name: "--strategy",
          aliases: ["--strategy"],
          description: "registered strategy name",
          default: null,
          choices: null,
          required: true,
          arg_kind: "required",
          metavar: null,
          takes_value: true,
        },
        {
          name: "--start",
          aliases: ["--start"],
          description: "backtest start date",
          default: "2020-01-01",
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
        {
          name: "--end",
          aliases: ["--end"],
          description: "backtest end date",
          default: "2023-12-31",
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
      ],
    },
    {
      name: "preflight_check.py",
      invocation: "python scripts/preflight_check.py",
      aliases: [],
      description: "Pre-live readiness gate (exit 0 = all pass).",
      positionals: [],
      subcommands: [],
      options: [
        {
          name: "--json",
          aliases: ["--json"],
          description: "machine-readable JSON output",
          default: false,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: false,
        },
        {
          name: "--skip",
          aliases: ["--skip"],
          description: "checks to skip",
          default: null,
          choices: null,
          required: false,
          arg_kind: "variadic",
          metavar: "CHECK",
          takes_value: true,
        },
        {
          name: "--fire-alerts",
          aliases: ["--fire-alerts"],
          description: "send alerts on failure",
          default: false,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: false,
        },
      ],
    },
    {
      name: "snapshot_diff.py",
      invocation: "python scripts/snapshot_diff.py",
      aliases: [],
      description: "Diff two state snapshots.",
      positionals: [
        {
          name: "prev",
          description: "earlier snapshot",
          default: null,
          choices: null,
          arg_kind: "optional",
          metavar: null,
        },
        {
          name: "curr",
          description: "later snapshot",
          default: null,
          choices: null,
          arg_kind: "optional",
          metavar: null,
        },
      ],
      subcommands: [],
      options: [
        {
          name: "--format",
          aliases: ["--format"],
          description: "output format",
          default: "markdown",
          choices: ["markdown", "json"],
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
      ],
    },
    {
      name: "prompt_registry",
      invocation: "python -m prompt_registry",
      aliases: [],
      description: "Manage the LLM prompt registry.",
      positionals: [],
      options: [],
      subcommands: [
        {
          name: "get",
          invocation: "python -m prompt_registry get",
          aliases: ["g"],
          description: "fetch one prompt",
          positionals: [
            {
              name: "id",
              description: "prompt id",
              default: null,
              choices: null,
              arg_kind: "required",
              metavar: null,
            },
          ],
          subcommands: [],
          options: [
            {
              name: "--version",
              aliases: ["--version", "-v"],
              description: "pin a specific version",
              default: null,
              choices: null,
              required: false,
              arg_kind: "optional",
              metavar: null,
              takes_value: true,
            },
            {
              name: "--raw",
              aliases: ["--raw"],
              description: "print the raw template",
              default: false,
              choices: null,
              required: false,
              arg_kind: "optional",
              metavar: null,
              takes_value: false,
            },
          ],
        },
        {
          name: "list",
          invocation: "python -m prompt_registry list",
          aliases: [],
          description: "show all prompts",
          positionals: [],
          subcommands: [],
          options: [],
        },
      ],
    },
    {
      name: "refresh_validations.py",
      invocation: "python -m scripts.refresh_validations",
      aliases: [],
      description: "Run walk-forward validation for registered strategies (monthly cadence).",
      positionals: [],
      subcommands: [],
      options: [
        {
          name: "--strategies",
          aliases: ["--strategies"],
          description: "Comma-separated strategy names to validate. Default: all.",
          default: null,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
        {
          name: "--start",
          aliases: ["--start"],
          description: "Backtest start date (default: 2005-01-01).",
          default: "2005-01-01",
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: "YYYY-MM-DD",
          takes_value: true,
        },
        {
          name: "--end",
          aliases: ["--end"],
          description: "Backtest end date (default: today).",
          default: null,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: "YYYY-MM-DD",
          takes_value: true,
        },
        {
          name: "--output-dir",
          aliases: ["--output-dir"],
          description: "Directory for JSON report output (default: reports/).",
          default: "reports",
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
        {
          name: "--n-cpcv-splits",
          aliases: ["--n-cpcv-splits"],
          description: "Number of CPCV splits (default: 10).",
          default: 10,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
        {
          name: "--n-test-splits",
          aliases: ["--n-test-splits"],
          description: "Walk-forward test splits (default: 2).",
          default: 2,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
        {
          name: "--workers",
          aliases: ["--workers", "-w"],
          description: "Number of concurrent workers for strategy validation (default: 1 for sequential).",
          default: 1,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: true,
        },
        {
          name: "--json",
          aliases: ["--json"],
          description:
            "Also print ONE machine-readable JSON line (the LAST line of stdout) mapping strategy_id -> {deployable, pbo, dsr, sharpe, max_drawdown[, error]}.",
          default: false,
          choices: null,
          required: false,
          arg_kind: "optional",
          metavar: null,
          takes_value: false,
        },
      ],
    },
  ],
};

/**
 * Honest fixture for GET /execution-queue. Exercises: a placeable order
 * (allow_place=true, no gate_reasons), a blocked order (allow_place=false,
 * gate_reasons populated), a null `qty` (BUY sized by target_notional only —
 * the queue never fabricates a share count without a live quote), and
 * `mode: "review"` (the queue is populated but nothing can be placed without
 * ROBINHOOD_EXECUTION_MODE=live) — mirrors execution/queue_builder.py's
 * actual output shape. `follow_type` mirrors the REAL two attribution
 * buckets the backend derives from execution/queue_builder.py's `"strategy"`
 * label (never a guessed/free-text category — CONSTRAINT #4): AAPL is a base
 * advisory-engine intent, TSLA is attributed to the "trend-following" mock
 * Pilot (a real id in MOCK_PILOTS below) to demonstrate the Strategy filter
 * against a genuine follow. `strategy`/`sources`/`proposed_price` are the
 * queue builder's real per-intent attribution fields (never guessed —
 * CONSTRAINT #4): AAPL carries all three so the expanded row's metadata and
 * SignalContributionPanel have something real-looking to show; TSLA omits
 * `sources` (a Pilot-follow intent has no underlying news/sentiment sources
 * of its own) to exercise the "field genuinely absent" rendering path too.
 */
// Honest fixtures for GET /readiness (pilots/readiness.py). The default is the
// REALISTIC state: 7 of the target 50 closed main_pipeline trades (below the old 30 minimum),
// one operator-excluded trade, a low-sample win rate, one open position with
// no stored mark (unmeasured, never 0), and the track-record block UNAVAILABLE
// (PAPER_TRADING_START_DATE unset) so the degraded path always renders.
export const MOCK_READINESS: ReadinessResponse = {
  generated_at: "2026-11-18T16:30:00+00:00",
  freeze: {
    available: true,
    reason: null,
    closed_pipeline_trades: 7,
    excluded_pipeline_trades: [
      {
        trade_id: 2,
        symbol: "SPY",
        reason:
          "2026-10-11 operator: SPY was only fetched as the benchmark and leaked into the daemon universe (docs/known_issues/daemon_benchmark_spy_leak.md)",
      },
    ],
    min_trades: 30,
    target_trades: 50,
    freeze_can_end: false,
    win_rate: 0.5714,
    total_realized_pnl: 182.4,
    unmeasured_pnl_trades: 0,
    open_pipeline_positions: ["AAPL", "MSFT", "NVDA"],
    open_positions_error: null,
    quality: {
      holding_period: {
        n_closed: 7,
        n_measured: 7,
        n_unmeasured: 0,
        median_days: 3.2,
        mean_days: 4.1,
        share_under_1d: 0.1429,
        buckets: { "<1d": 1, "1-3d": 2, "3-7d": 3, ">=7d": 1 },
      },
      close_reasons: { "RISK REDUCE": 4, SELL: 3 },
      // entry_date_stats counts closed + open entries (7 + 3 = 10), ET dates.
      entries: {
        distinct_entry_dates: 6,
        entries_per_date: { "2026-11-03": 2, "2026-11-05": 1, "2026-11-10": 2, "2026-11-12": 2, "2026-11-14": 2, "2026-11-17": 1 },
        max_entries_single_date: 2,
        max_single_date_share: 0.2,
        n_entries_without_ts: 0,
      },
      open_positions: [
        {
          symbol: "AAPL", side: "long", qty: 4, avg_entry_price: 226.1, entry_ts: "2026-11-12T15:02:00+00:00",
          days_held: 6.1, mark_price: 229.4, mark_source: "stored_close", mark_date: "2026-11-17",
          mark_age_days: 1, unrealized_pnl: 13.2, unrealized_pnl_pct: 0.0146, sector: "Technology",
        },
        {
          symbol: "MSFT", side: "long", qty: 2, avg_entry_price: 412.5, entry_ts: "2026-11-14T15:10:00+00:00",
          days_held: 4.1, mark_price: 409.9, mark_source: "stored_close", mark_date: "2026-11-17",
          mark_age_days: 1, unrealized_pnl: -5.2, unrealized_pnl_pct: -0.0063, sector: "Technology",
        },
        {
          symbol: "NVDA", side: "long", qty: 3, avg_entry_price: 141.2, entry_ts: "2026-11-17T15:05:00+00:00",
          days_held: 1.1, mark_price: null, mark_source: "unavailable", mark_date: null,
          mark_age_days: null, unrealized_pnl: null, unrealized_pnl_pct: null, sector: "unavailable",
        },
      ],
      open_summary: { n_open: 3, n_marked: 2, n_unmarked: 1, total_unrealized_pnl: 8.0, median_days_held: 4.1 },
      // Unknown sectors are counted in n_unknown_sector and excluded from the
      // notional (sector_concentration), so Technology is 100% of the known.
      sector_concentration: {
        basis: "cost_basis_notional",
        by_sector: { Technology: { n_positions: 2, share: 1.0 } },
        top_sector: "Technology",
        top_sector_share: 1.0,
        n_unknown_sector: 1,
        closed_trades_by_sector: { Technology: 4, Healthcare: 2, Financials: 1 },
      },
      closed_vs_open: { closed_pipeline_trades: 7, open_pipeline_positions: 3 },
      mark_source: "stored_close",
      // 7 trades over 6 entry sessions: almost independent, so effective N is just under n.
      independence: {
        n_trades: 7,
        n_clusters: 6,
        design_effect: 1.15,
        effective_n: 6.1,
        effective_n_ci: { low: 4.2, high: 7.0 },
        effective_n_caveat:
          "Effective N is a design-effect estimate from one-way ANOVA ICC on entry sessions; with few clusters it is noisy.",
        reasons: {},
        notes: [],
        cluster_unit: "entry session (US/Eastern date of entry_ts)",
      },
    },
    // How fast the Kelly sample fills: a real projection (>= 2 weeks of pace).
    kelly_pace: {
      status: "projected",
      reason: "70 more trades at 1.75/week (straight line from the last 4.0 weeks)",
      kelly_min_trades: 100,
      kelly_sample_start_date: "2026-10-12",
      n_sample: 30,
      trades_needed: 70,
      window_weeks: 4,
      observed_weeks: 4,
      n_closed_in_window: 7,
      n_exit_unknown: 0,
      trades_per_week: 1.75,
      projected_date: "2027-01-06",
    },
    // One open position's entry cost was never recorded (its realized P&L will be gross).
    entry_costs_unrecorded_open: 1,
  },
  track_record: {
    available: false,
    reason: "PAPER_TRADING_START_DATE is not set -- the 90-day gate cannot be measured.",
  },
};

// ---- Phase D2 fixtures: read-only risk / PIT / agentic holdings ----
// Honest shapes: one position without enough stored history (left out of the
// portfolio, weights renormalize over the measured positions), a partial last bar
// disclosed, the PIT table with undated rows, a stale-but-used holdings file
// with one row the daemon would skip.

/**
 * GET /risk/var-es in mock mode, built from the SAME book as PORTFOLIO (and
 * mockDataAccount), so the risk card and the positions table agree. DUK has
 * too little stored history and is left out (graduated degrade: weights
 * renormalize over the measured five; coverage < 100 %). NVDA's newest bar is
 * a mid-session partial; COST's stored bars are a session behind (stale).
 * Per-symbol one-day returns are fixed illustrative
 * values, signed (a loss is negative); every dollar figure is return x market value, as in
 * pilots/var_es.py. 99 % uses deeper losses and a thinner tail so switching
 * the selector shows a different number, not the 95 % figures relabelled.
 */
const MOCK_VAR_ES_RETURNS: Record<string, { 0.95: [number, number]; 0.99: [number, number] }> = {
  // symbol: { conf: [var_return, es_return] }, SIGNED like the backend's
  // validation/var_es.py: the return at the quantile, so a loss is NEGATIVE
  // and ES (the tail mean) is at or below VaR.
  AAPL: { 0.95: [-0.0231, -0.0342], 0.99: [-0.0372, -0.0488] },
  MSFT: { 0.95: [-0.0219, -0.0321], 0.99: [-0.0351, -0.0463] },
  NVDA: { 0.95: [-0.0412, -0.0598], 0.99: [-0.0655, -0.0841] },
  V: { 0.95: [-0.0168, -0.0247], 0.99: [-0.0274, -0.0362] },
  COST: { 0.95: [-0.0177, -0.0262], 0.99: [-0.0289, -0.0388] },
};
// Portfolio-level losses are smaller in magnitude than the weighted average
// of the members (diversification), as a real historical portfolio VaR is.
const MOCK_VAR_ES_PORTFOLIO_RETURNS = { 0.95: [-0.0198, -0.0291], 0.99: [-0.0322, -0.0427] } as const;
const MOCK_VAR_ES_SHORT_HISTORY: Record<string, number> = { DUK: 141 };
const MOCK_VAR_ES_STALE_END = "2026-11-14";

function buildMockVarEs(confidence: 0.95 | 0.99): VarEsResponse {
  const lookback = 252;
  // Observations at or below the quantile in 252 returns.
  const tail = confidence === 0.99 ? 3 : 13;
  // Positions with a positive market value (the backend lists the rest as
  // unavailable; the mock book has none).
  const book = PORTFOLIO.positions.flatMap((p) =>
    p.market_value != null && p.market_value > 0
      ? [{ symbol: p.symbol, market_value: p.market_value }]
      : []
  );
  const measured = book.filter((p) => MOCK_VAR_ES_RETURNS[p.symbol]);
  const covered = measured.reduce((s, p) => s + p.market_value, 0);
  const total = book.reduce((s, p) => s + p.market_value, 0);
  const positions = measured.map((p) => {
    const [v, e] = MOCK_VAR_ES_RETURNS[p.symbol][confidence];
    return {
      symbol: p.symbol,
      market_value: p.market_value,
      weight: p.market_value / covered,
      var_return: v,
      es_return: e,
      var_dollars: v * p.market_value,
      es_dollars: e * p.market_value,
      sample_size: lookback,
      tail_count: tail,
      window_start: "2025-11-17",
      // COST: the store is a session behind (offline read, no top-up), so its
      // own window, like stale_last_bar_date, ends at its last stored bar.
      window_end: p.symbol === "COST" ? MOCK_VAR_ES_STALE_END : "2026-11-17",
      stale_last_bar_date: p.symbol === "COST" ? MOCK_VAR_ES_STALE_END : null,
      partial_last_bar_date: p.symbol === "NVDA" ? "2026-11-17" : null,
    };
  });
  const unavailable = book
    .filter((p) => !MOCK_VAR_ES_RETURNS[p.symbol])
    .map((p) => ({
      symbol: p.symbol,
      market_value: p.market_value,
      reason: `insufficient history: ${MOCK_VAR_ES_SHORT_HISTORY[p.symbol] ?? 0} stored daily returns, need ${lookback}`,
    }));
  const [pv, pe] = MOCK_VAR_ES_PORTFOLIO_RETURNS[confidence];
  return {
    available: true,
    reason: null,
    method: "historical",
    confidence,
    lookback,
    positions_source: "robinhood_account_snapshot",
    as_of: PORTFOLIO.fetched_at,
    snapshot_age_hours: PORTFOLIO.age_hours ?? null,
    computed_at: new Date().toISOString(),
    cached: false,
    portfolio: {
      var_return: pv,
      es_return: pe,
      var_dollars: pv * covered,
      es_dollars: pe * covered,
      sample_size: lookback,
      tail_count: tail,
      window_start: "2025-11-12",
      // pilots/var_es.py inner-joins the measured series, so the stale COST
      // history pulls the portfolio window back to its last bar.
      window_end: MOCK_VAR_ES_STALE_END,
      covered_market_value: covered,
      total_market_value: total,
      coverage_fraction: covered / total,
      n_positions: positions.length + unavailable.length,
      n_included: positions.length,
    },
    positions,
    unavailable,
  };
}

export const MOCK_VAR_ES: VarEsResponse = buildMockVarEs(0.95);
export const MOCK_VAR_ES_99: VarEsResponse = buildMockVarEs(0.99);

export const MOCK_VAR_ES_UNAVAILABLE: VarEsResponse = {
  ...MOCK_VAR_ES,
  available: false,
  reason:
    "no stored Robinhood account snapshot (positions unknown); the daemon stores one when it reads the account",
  as_of: null,
  snapshot_age_hours: null,
  portfolio: null,
  positions: [],
  unavailable: [],
};

export const MOCK_PIT_COVERAGE: PitCoverageResponse = {
  available: true,
  reason: null,
  generated_at: "2026-11-18T18:17:00+00:00",
  source: "fundamentals_history (rows with a report_date)",
  n_symbols: 3,
  // 18 + 12 + 4 = 34 dated rows.
  rows_with_report_date: 34,
  rows_without_report_date: 9,
  rows: [
    { symbol: "AAPL", pit_rows: 18, earliest_report_date: "2022-07-28", latest_report_date: "2026-10-30" },
    { symbol: "MSFT", pit_rows: 12, earliest_report_date: "2023-10-24", latest_report_date: "2026-10-28" },
    { symbol: "NVDA", pit_rows: 4, earliest_report_date: "2025-11-19", latest_report_date: "2026-08-27" },
  ],
};

export const MOCK_PIT_COVERAGE_UNAVAILABLE: PitCoverageResponse = {
  available: false,
  reason: "fundamentals_history unreadable (OperationalError)",
  generated_at: "2026-11-18T18:17:00+00:00",
  source: "fundamentals_history (rows with a report_date)",
  n_symbols: null,
  rows_with_report_date: null,
  rows_without_report_date: null,
  rows: [],
};

/** Dated cached rows per symbol for the "as_of" audit mode (the row that
 *  was current on the decision date). Shapes:
 *  - AAPL 2025-09-01: "latest" FAILs (newest report 2026-10-30), "as_of"
 *    PASSes on the 2025-08-15 row (report 2025-06-30) — the motivating case;
 *  - AAPL before 2023-08-01: no row yet → UNVERIFIABLE;
 *  - NVDA 2025-11-20 row has no report date → UNVERIFIABLE;
 *  - MSFT 2026-10-20 row already carries a 2026-10-28 report → a genuine FAIL. */
export const MOCK_PIT_ROWS: Record<string, { as_of: string; report_date: string | null }[]> = {
  AAPL: [
    { as_of: "2023-08-01", report_date: "2023-07-01" },
    { as_of: "2025-08-15", report_date: "2025-06-30" },
    { as_of: "2026-11-03", report_date: "2026-10-30" },
  ],
  MSFT: [
    { as_of: "2023-10-30", report_date: "2023-10-24" },
    { as_of: "2026-10-20", report_date: "2026-10-28" },
  ],
  NVDA: [
    { as_of: "2025-11-20", report_date: null },
    { as_of: "2026-09-02", report_date: "2026-08-27" },
  ],
};

const PIT_SOURCE: Record<PitAuditMode, string> = {
  latest: "newest cached fundamentals_history row (offline)",
  as_of: "fundamentals_history row current on the decision date (offline)",
};

function pitVerdict(base: PitAuditResponse, reportDate: string, date: string): PitAuditResponse {
  if (reportDate <= date) {
    // Live: a quarter that had ended is not proof its numbers were public; the
    // row must also have been cached by the decision date.
    if (!base.row_as_of || base.row_as_of > date) {
      return {
        ...base,
        report_date: reportDate,
        report_date_source_key: "report_date",
        reason: `Report date ${reportDate} (from report_date) is on/before decision date ${date}, but no filing date and no row cached by then shows the figures were public yet.`,
      };
    }
    return {
      ...base,
      verdict: "PASS",
      passed: true,
      report_date: reportDate,
      report_date_source_key: "report_date",
      reason: `Report date ${reportDate} (from report_date) is on/before decision date ${date} and the figures were cached ${base.row_as_of} — no look-ahead detected.`,
    };
  }
  return {
    ...base,
    verdict: "FAIL",
    report_date: reportDate,
    report_date_source_key: "report_date",
    reason: `Report date ${reportDate} (from report_date) is AFTER decision date ${date} — fundamentals were NOT public knowledge at the decision date (look-ahead bias).`,
  };
}

/** The mock audits only symbols in MOCK_PIT_COVERAGE (latest) / MOCK_PIT_ROWS
 *  (as_of); anything else is UNVERIFIABLE with a reason, as the backend does
 *  with no cached row. */
export function mockPitAudit(symbol: string, date: string, mode: PitAuditMode = "latest"): PitAuditResponse {
  const sym = symbol.trim().toUpperCase();
  const row = MOCK_PIT_COVERAGE.rows.find((r) => r.symbol === sym);
  const base: PitAuditResponse = {
    symbol: sym,
    decision_date: date,
    mode,
    verdict: "UNVERIFIABLE",
    passed: false,
    report_date: null,
    report_date_source_key: null,
    row_as_of: null,
    fields_checked: [],
    reason: `No cached fundamentals_history row found for ${sym}.`,
    error: null,
    generated_at: new Date().toISOString(),
    source: PIT_SOURCE[mode],
  };
  if (mode === "as_of") {
    const current = (MOCK_PIT_ROWS[sym] ?? []).filter((r) => r.as_of <= date).sort((a, b) => (a.as_of < b.as_of ? 1 : -1))[0];
    if (!current) {
      return {
        ...base,
        reason: `No fundamentals_history row for ${sym} was cached on or before ${date}, so there is nothing that was current then to check.`,
      };
    }
    const withRow = { ...base, row_as_of: current.as_of };
    if (!current.report_date) {
      return {
        ...withRow,
        reason:
          "No report/quarter-end date field found in the provider payload. Cannot verify the fundamentals were public knowledge as of the decision date — flagged unverifiable rather than assumed safe.",
      };
    }
    return pitVerdict(withRow, current.report_date, date);
  }
  if (!row || !row.latest_report_date) return base;
  // Live: audit_from_historical_store passes fields_checked=None (so []), and
  // the stored report_date column is the source key. The newest cached row is
  // the last MOCK_PIT_ROWS entry (its day is what row_as_of reports).
  const newest = (MOCK_PIT_ROWS[sym] ?? []).map((r) => r.as_of).sort().pop() ?? null;
  return pitVerdict({ ...base, row_as_of: newest }, row.latest_report_date, date);
}

export const MOCK_AGENTIC_HOLDINGS: AgenticHoldingsResponse = {
  available: true,
  reason: "holdings are 96.0 h old: at the 96 h limit",
  source: "rh-risk-manager",
  // Exactly at the limit: stale (>= 96 h) but still read by the daemon (<= 96 h).
  fetched_at: new Date(Date.now() - 96 * 3600_000).toISOString(),
  age_hours: 96.0,
  stale: true,
  max_age_hours: 96,
  used_by_daemon: true,
  n_positions: 3,
  n_evaluable: 2,
  positions: [
    { symbol: "AMD", quantity: 4, sellable: 4, average_cost: 141.2, current_price: 152.4, market_value: 609.6, evaluable: true, skip_reason: null },
    { symbol: "PLTR", quantity: 10, sellable: 10, average_cost: 61.05, current_price: 58.3, market_value: 583.0, evaluable: true, skip_reason: null },
    { symbol: "SOFI", quantity: 25, sellable: 25, average_cost: null, current_price: 14.1, market_value: 352.5, evaluable: false, skip_reason: "no average_cost" },
  ],
};

export const MOCK_AGENTIC_HOLDINGS_UNAVAILABLE: AgenticHoldingsResponse = {
  available: false,
  reason: "no Agentic holdings file yet (the rh-* agents write it each cycle and the Reviewer daily)",
  source: null,
  fetched_at: null,
  age_hours: null,
  stale: null,
  max_age_hours: 96,
  used_by_daemon: false,
  n_positions: null,
  n_evaluable: null,
  positions: [],
};

/** Both blocks unmeasurable (fresh install: no paper DB table, no start
 * date). Exported for tests of the degraded cockpit rendering. */
export const MOCK_READINESS_UNAVAILABLE: ReadinessResponse = {
  generated_at: "2026-11-18T16:30:00+00:00",
  freeze: {
    available: false,
    reason:
      "the paper_closed_trades table does not exist in the paper account database (no paper trade has been recorded there yet), so the closed-trade count is unknown",
  },
  track_record: {
    available: false,
    reason: "PAPER_TRADING_START_DATE is not set -- the 90-day gate cannot be measured.",
  },
};

// Honest fixture for GET /agentic/approvals: one pending approval WITH a
// validated thesis, one pending WITHOUT one (validator rejected it -> null,
// never invented), one UNCONFIRMED pending row last recorded on an earlier
// day (listed but not counted in n_pending), a decided history including an
// "unknown" state, and a last cycle that FAILED so the degraded shape is
// exercised.
const MOCK_AGENTIC_APPROVALS: AgenticApprovals = {
  pending: [
    {
      approval_id: "mock-appr-1",
      symbol: "T",
      side: "buy",
      qty: 7,
      state: "pending",
      submitted_at: "2026-11-10T15:06:12+00:00",
      recorded_at: "2026-11-10T15:06:40+00:00",
      run_id: "20261110T150000Z",
      thesis: "Conviction 0.95 with momentum 0.42 leads the queue; regime is risk-on.",
      invalidation: "A close below the 50-day average.",
      unconfirmed: false,
    },
    {
      approval_id: "mock-appr-2",
      symbol: "F",
      side: "sell",
      qty: null,
      state: "pending",
      submitted_at: "2026-11-10T14:36:02+00:00",
      recorded_at: "2026-11-10T14:36:30+00:00",
      run_id: null,
      thesis: null,
      invalidation: null,
      unconfirmed: false,
    },
    {
      approval_id: "mock-appr-stale",
      symbol: "AAPL",
      side: "buy",
      qty: 2,
      state: "pending",
      submitted_at: "2026-11-07T15:06:00+00:00",
      recorded_at: "2026-11-07T15:06:30+00:00",
      run_id: "20261107T150000Z",
      thesis: null,
      invalidation: null,
      unconfirmed: true,
    },
  ],
  recent: [
    {
      approval_id: "mock-appr-0",
      symbol: "AAPL",
      side: "buy",
      qty: 1,
      state: "declined",
      submitted_at: "2026-11-07T15:05:00+00:00",
      recorded_at: "2026-11-07T15:35:00+00:00",
      run_id: "20261107T150000Z",
      thesis: null,
      invalidation: null,
    },
    {
      approval_id: "mock-appr-00",
      symbol: "MSFT",
      side: "buy",
      qty: 1,
      state: "unknown",
      submitted_at: "2026-11-06T15:05:00+00:00",
      recorded_at: "2026-11-06T15:20:00+00:00",
      run_id: null,
      thesis: null,
      invalidation: null,
    },
  ],
  n_pending: 2,
  n_unconfirmed: 1,
  last_cycle: {
    run_id: "20261110T153000Z",
    status: "failed",
    mode: "live",
    launched_by: "timer",
    started_at: "2026-11-10T15:31:00+00:00",
    finished_at: "2026-11-10T15:33:10+00:00",
    failed_stage: "risk",
    reason: "preflight.json missing for this queue",
    summary_title: null,
    stalled: false,
  },
  // Mid-burn-in: NOT READY with the unmet items spelled out (never a bare flag).
  burnin: {
    day: "2026-11-10",
    ready: false,
    review_days: 4,
    required_days: 10,
    unmet: [
      "6 more day(s) with a completed review cycle (4/10)",
      "1 failed cycle(s) in the last 3 cycle days: 20261110T153000Z",
    ],
    safety_failures: [],
  },
  note: "States are the last ones the Trader agent recorded; the Robinhood app is the live source. Approve or decline there.",
};

const MOCK_EXECUTION_QUEUE: ExecutionQueue = {
  generated_at: new Date(Date.now() - 5 * 60_000).toISOString(),
  mode: "review",
  kill_switch_active: false,
  max_notional_per_order: 500,
  n_intents: 2,
  n_placeable: 1,
  stale: false,
  age_seconds: 300,
  reason: null,
  intents: [
    {
      symbol: "AAPL",
      action: "BUY",
      side: "buy",
      qty: null,
      target_notional: 250,
      conviction: 0.8,
      gate_allowed: true,
      gate_reasons: [],
      allow_place: true,
      rationale: "Strong momentum, low realized vol, HMM risk-on regime.",
      client_order_id: "advisory-AAPL-buy-1",
      follow_type: "advisory",
      strategy: "timeseries_momentum",
      sources: ["fmp_news", "edgar_8k"],
      proposed_price: 231.42,
    },
    {
      symbol: "TSLA",
      action: "SELL",
      side: "sell",
      qty: 3,
      target_notional: 600,
      conviction: 0.6,
      gate_allowed: false,
      gate_reasons: ["macro_kill_switch"],
      allow_place: false,
      rationale: "Pilot follow (trend-following) risk-reduce exit.",
      client_order_id: "follow-trend-following-TSLA-sell-1",
      follow_type: "trend-following",
      strategy: "trend_following_pilot_mirror",
      proposed_price: 214.9,
    },
  ],
};

// ---- Local scan-config store (localStorage) — a small localStorage-backed
// mock store; backs the Agentic Trading tab's Discovery section. Seeded
// with one enabled config so the demo shows a populated Discovery section by
// default; a fresh browser with a cleared localStorage still degrades
// honestly (readScanConfigs falls back to this same seed, not an empty
// list — there's no server round-trip to distinguish "never configured" from
// "cleared" in the mock, so the seed doubles as both). ----
const SCAN_CONFIG_KEY = "stockpy.mock.scan_configs";

const DEFAULT_SCAN_CONFIGS: ScanConfig[] = [
  {
    name: "high_momentum_breakout",
    filters: { min_price: 5, min_volume: 1_000_000, rsi_min: 50, rsi_max: 70 },
    enabled: true,
    created_at: new Date(Date.now() - 86_400_000).toISOString(),
    updated_at: new Date(Date.now() - 86_400_000).toISOString(),
  },
];

function readScanConfigs(): ScanConfig[] {
  try {
    const raw = localStorage.getItem(SCAN_CONFIG_KEY);
    return raw ? (JSON.parse(raw) as ScanConfig[]) : DEFAULT_SCAN_CONFIGS;
  } catch {
    return DEFAULT_SCAN_CONFIGS;
  }
}
function writeScanConfigs(cs: ScanConfig[]) {
  try {
    localStorage.setItem(SCAN_CONFIG_KEY, JSON.stringify(cs));
  } catch {
    /* ignore quota */
  }
}

// ---- Local watchlist simulation (localStorage) so a repeated "Watch" of the
// same candidate honestly returns already_present, mirroring the real
// pilots.watchlist_writer dedup. The mock has no WATCHLIST-env concept, so the
// 409 precedence branch is not simulated here (exercised in the Python tests). --
const WATCHLIST_KEY = "stockpy.mock.watchlist";
// Same conservative ticker shape as pilots/watchlist_writer.py's _SYMBOL_RE.
// Mirrors shared/advice_label.py for an unproven edge (the mock's fixed state).
const MOCK_EVIDENCE_NOTE =
  "Stockpy's own last 41 paper trades don't show an edge once luck is allowed for.";
function mockHeadline(action: string | null): string | null {
  return action?.includes("BUY") ? "Watch only: not proven" : action;
}

// Mirrors shared/advice_scorecard.py::build_scorecard's shape and wording.
function mockAdviceScorecard(): AdviceScorecard {
  const row = (
    horizon: number,
    logged: number,
    scored?: { n: number; right: number; base: number; vsSpy: number; ret: number; vsNothing: number | null },
  ): AdviceHorizonScore => ({
    horizon,
    calls_logged: logged,
    calls_measured: scored ? scored.n * 3 : 0,
    calls_scored: scored?.n ?? 0,
    periods: scored ? 2 : 0,
    right: scored?.right ?? 0,
    hit_rate: scored ? scored.right / scored.n : null,
    hit_ci: null,
    baseline_rate: scored?.base ?? null,
    avg_vs_spy: scored?.vsSpy ?? null,
    edge: null,
    edge_ci: null,
    right_vs_nothing: scored?.vsNothing ?? null,
    avg_return: scored?.ret ?? null,
    verdict: "not_enough_data",
    verdict_text:
      `Not enough data yet: ${Math.min(scored?.n ?? 0, 30)} of 30 separate calls, ` +
      `${scored ? 2 : 0} of 10 separate ${horizon}-day periods.`,
  });
  const record = (
    action: AdviceAction,
    definition: string,
    logged: number,
    five: { n: number; right: number; base: number; vsSpy: number; ret: number; vsNothing: number | null },
  ): AdviceActionRecord => ({
    definition,
    calls_logged: logged,
    holding_unknown: action === "HOLD" ? 0 : null,
    by_horizon: { "5": row(5, logged, five), "20": row(20, logged), "60": row(60, logged) },
    summary:
      `Past ${action} calls were right ${five.right} of ${five.n} times over 5 days ` +
      `(${Math.round((100 * five.right) / five.n)}%). That's too few to judge: ` +
      `${Math.min(five.n, 30)} of 30 separate calls, 2 of 10 separate 5-day periods.`,
  });
  return {
    horizons: [5, 20, 60],
    main_horizon: 20,
    min_calls: 30,
    min_periods: 10,
    hold_margins: { "5": 0.02, "20": 0.04, "60": 0.07 },
    calls_logged: 3120,
    symbols: 268,
    first_session: "2026-07-01",
    last_session: "2026-07-16",
    last_updated_at: "2026-07-16T22:16:00Z",
    waiting: 3120,
    unmeasurable: 0,
    actions: {
      BUY: record("BUY", "Right when the stock beat SPY.", 212, {
        n: 24, right: 13, base: 0.48, vsSpy: 0.004, ret: 0.007, vsNothing: 14,
      }),
      SELL: record("SELL", "Right when the stock did worse than SPY.", 480, {
        n: 61, right: 30, base: 0.52, vsSpy: 0.001, ret: 0.004, vsNothing: 27,
      }),
      HOLD: record(
        "HOLD",
        "Right when nothing was missed: a stock you own didn't trail SPY by more than the margin, " +
          "and one you don't own didn't beat it by more. The margin is 2% over 5 days, 4% over 20 and 7% over 60.",
        2428,
        { n: 251, right: 168, base: 0.67, vsSpy: -0.001, ret: 0.002, vsNothing: null },
      ),
    },
    caveats: [
      "Trading costs and taxes are not counted.",
      "Repeat calls on one stock count once per window, because their results overlap.",
      "The verdict is looked at every day, so a narrow win can still be luck.",
    ],
    reason: null,
    generated_at: "2026-07-16T22:20:00+00:00",
  };
}

const MOCK_SYMBOL_RE = /^[A-Z]{1,6}([.\-][A-Z]{1,4})?$/;
function readWatched(): string[] {
  try {
    const raw = localStorage.getItem(WATCHLIST_KEY);
    return raw ? (JSON.parse(raw) as string[]) : [];
  } catch {
    return [];
  }
}
function writeWatched(syms: string[]) {
  try {
    localStorage.setItem(WATCHLIST_KEY, JSON.stringify(syms));
  } catch {
    /* ignore quota */
  }
}

/** settings.py field defaults for the discovery auto-watch. */
const MOCK_DISCOVERY_AUTO_WATCH: DiscoveryAutoWatch = {
  enabled: true,
  watchlist_env_set: false,
  max_active: 250,
  sell_days: 5,
};

/**
 * Honest fixture for GET /agentic/discovery. Exercises a scored candidate
 * (action/conviction populated from an advisory cross-reference) alongside
 * one the agentic-discovery skill couldn't cross-reference — action/conviction
 * null, never a fabricated score (CONSTRAINT #4) — mirroring
 * pilots/discovery.py's `_sanitize_candidate`.
 */
const MOCK_DISCOVERY_CANDIDATES: DiscoveryCandidate[] = [
  {
    symbol: "NVDA",
    scan_name: "high_momentum_breakout",
    scan_reason: "Price > 20SMA, volume > 2x avg, RSI(14) 58",
    action: "BUY",
    conviction: 0.71,
    discovered_at: new Date(Date.now() - 3_600_000).toISOString(),
  },
  {
    symbol: "PLTR",
    scan_name: "high_momentum_breakout",
    scan_reason: "Price > 20SMA, volume > 2x avg, RSI(14) 63",
    action: null,
    conviction: null,
    discovered_at: new Date(Date.now() - 3_600_000).toISOString(),
  },
];

/** Honest fixture for GET /agentic/status -> agent_loop. A populated,
 *  mid-cycle advisory-loop agent state (archived: legacy/engine/advisory_agent.py). */
const MOCK_AGENT_LOOP: AgentLoopStatus = {
  cycle_count: 42,
  last_cycle_iso: new Date(Date.now() - 8 * 60_000).toISOString(),
  backlog_count: 1,
  reason: null,
};

// In-memory job bookkeeping for createJob/getJobStatus/cancelJob — just
// enough state so the mock's status-polling story (running -> success, or
// running -> cancelled) is believable rather than always-terminal.
const _mockJobs: Record<
  string,
  {
    jobType: string;
    commandName: string | null;
    startedAt: number;
    createdAt: string;
    cancelled: boolean;
  }
> = {};

// Job types the backend hosts on the orchestrator DAEMON rather than as a
// local subprocess (api/_jobs.py: JobType.ORCHESTRATOR, and since step 5.4
// JobType.ADVISORY -> launch_daemon_cycle). A daemon-hosted cycle has no local
// PID, so the backend reports `cancellable: false`, POST /jobs/{id}/cancel
// answers 400, and the SSE log stream is empty (the daemon never writes
// gui_run.log). Mirrored here so the Console's non-cancellable / empty-log
// branches are exercisable offline.
const _DAEMON_HOSTED_MOCK_JOB_TYPES: ReadonlySet<string> = new Set(["orchestrator", "advisory"]);
function mockJobCancellable(jobType: string): boolean {
  return !_DAEMON_HOSTED_MOCK_JOB_TYPES.has(jobType);
}

// ---------------------------------------------------------------------------
// Prompt Registry (webapp parity gap G4) — GET /prompts, GET /prompts/{id},
// PUT /prompts/pin. Uses the SAME real baseline prompt IDs the backend's
// prompt_registry/baseline/*.md ships (master_preprompt, gravity.system,
// gravity.step_01..07) so a screen exercised against the mock looks
// shape-identical to a real, unconfigured (baseline-only) registry.
// ---------------------------------------------------------------------------

interface _MockPromptFixture {
  /** Resolution state with NO pin set: version + source GET /prompts would
   *  report. "remote"/"cache" ids also carry a believable cachedVersions
   *  list; a pure "baseline" id has none (never synced, never pinned). */
  unpinnedVersion: string;
  unpinnedSource: "remote" | "cache" | "baseline";
  cachedVersions: string[]; // newest first; [] for baseline-only ids
  body: string;
}

const _MOCK_PROMPT_FIXTURES: Record<string, _MockPromptFixture> = {
  master_preprompt: {
    unpinnedVersion: "baseline",
    unpinnedSource: "baseline",
    cachedVersions: [],
    body:
      "You are the InvestYo advisory assistant. Ground every claim in the " +
      "provided DTOs; never fabricate a price, signal, or metric that isn't " +
      "present in the data. (mock baseline body — real text lives in " +
      "prompt_registry/baseline/master_preprompt.md)",
  },
  "gravity.system": {
    unpinnedVersion: "2.1.0",
    unpinnedSource: "remote",
    cachedVersions: ["2.1.0", "2.0.0", "1.0.0"],
    body:
      "You are Gravity, the AI code auditor for the InvestYo quant platform. " +
      "Verify vectorization, lookahead-bias freedom, and honest degradation on " +
      'every changed file. Respond in JSON: {"status": "PASSED/FAILED", ' +
      '"score": 0-100, "findings": []}. (mock remote body)',
  },
  "gravity.step_01": {
    unpinnedVersion: "1.1.0",
    unpinnedSource: "cache",
    cachedVersions: ["1.1.0", "1.0.0"],
    body:
      "Analyze the provided source code for Step 1. Verify vectorized " +
      "Pandas/NumPy operations and a relational database schema. Respond in " +
      'JSON: {"status": "PASSED/FAILED", "score": 0-100}. (mock cached body)',
  },
  "gravity.step_02": {
    unpinnedVersion: "baseline",
    unpinnedSource: "baseline",
    cachedVersions: [],
    body: "Analyze the provided source code for Step 2. (mock baseline body)",
  },
  "gravity.step_03": {
    unpinnedVersion: "baseline",
    unpinnedSource: "baseline",
    cachedVersions: [],
    body: "Analyze the provided source code for Step 3. (mock baseline body)",
  },
  "gravity.step_04": {
    unpinnedVersion: "baseline",
    unpinnedSource: "baseline",
    cachedVersions: [],
    body: "Analyze the provided source code for Step 4. (mock baseline body)",
  },
  "gravity.step_05": {
    unpinnedVersion: "baseline",
    unpinnedSource: "baseline",
    cachedVersions: [],
    body: "Analyze the provided source code for Step 5. (mock baseline body)",
  },
  "gravity.step_06": {
    unpinnedVersion: "baseline",
    unpinnedSource: "baseline",
    cachedVersions: [],
    body: "Analyze the provided source code for Step 6. (mock baseline body)",
  },
  "gravity.step_07": {
    unpinnedVersion: "baseline",
    unpinnedSource: "baseline",
    cachedVersions: [],
    body: "Analyze the provided source code for Step 7. (mock baseline body)",
  },
};

// In-memory pin map -- mutated by putPromptPin, read by getPrompts/getPrompt,
// so a pin set within a mock session is genuinely visible on re-fetch within
// that session (mirrors MOCK_DECISION_LOG's convention). Seeded with ONE
// pre-existing pin so the "already pinned" row/badge renders on first load
// without requiring an interaction first — an honesty-fixture requirement,
// not just a nicety (a screen that only ever sees an all-unpinned registry
// can't be checked against the pinned-row rendering path at all).
const _MOCK_PROMPT_PINS: Record<string, string> = {
  "gravity.system": "2.0.0",
};

const MOCK_PROMPT_REGISTRY_ENABLED = true;
// Mirrors settings.PROMPT_REGISTRY_WRITES_ENABLED — true here so the mock
// exercises the pin/clear-pin write UI by default (the more interesting
// path); co-located tests cover the writable:false / disabled-pin-UI branch
// by overriding this via a mocked api module rather than a second fixture.
const MOCK_PROMPT_REGISTRY_WRITABLE = true;

/**
 * Honest cold-start fixture for GET /metrics/sentiment/{symbol}'s news-feed
 * fields: no news provider configured (FMP_NEWS_ENABLED is off or
 * FMP_API_KEY is unset), so there are no headlines and no earnings-catalyst read
 * at all — never a fabricated headline list or a guessed dampening state.
 * Deliberately independent of the Antigravity-agent `source` field (a
 * different, unrelated data path — see `source: "unavailable"` covered
 * inline in SentimentDynamics.test.tsx) so this fixture isolates the
 * news-provider-not-configured state on its own. Exported so both
 * SentimentDynamics.test.tsx and any other caller can exercise this real
 * state directly, alongside the populated "fmp" example getSentimentDynamics
 * returns by default.
 */
/**
 * The honest "nothing computed yet" shape for SentimentDynamics's five
 * FinBERT/Sector-Heat/Attention fields (source_breakdown/raw_sentiment_avg/
 * dampened_sentiment_score/attention_score/sector_heat_factor) — spread into
 * any fixture that isn't specifically exercising these fields, instead of
 * hand-copying the same five nulls into every fixture literal.
 */
export const emptySentimentDynamicsExtras = {
  source_breakdown: {},
  raw_sentiment_avg: null,
  dampened_sentiment_score: null,
  attention_score: null,
  sector_heat_factor: null,
} satisfies Pick<
  SentimentDynamics,
  | "source_breakdown"
  | "raw_sentiment_avg"
  | "dampened_sentiment_score"
  | "attention_score"
  | "sector_heat_factor"
>;

export const mockNoProviderSentimentFixture: SentimentDynamics = {
  ticker: "ZZZZ",
  date: new Date().toISOString(),
  sentiment_score: 0.15,
  sentiment_intensity: 0.72,
  credibility_score: 0.85,
  volatility_persistence: 0.94,
  source: "antigravity_agent",
  headlines: [],
  earnings_catalyst: null,
  provider_used: "none",
  ...emptySentimentDynamicsExtras,
};

/**
 * Honest empty/degraded "This Week's Digest" fixture -- the view-tracking
 * log had too little history to personalize this cycle, so the digest fell
 * back to a lower rung of the fallback ladder (§4 of the implementation
 * plan). Exported so a dedicated test can override the default happy-path
 * mock for exactly one call, mirroring `mockNoProviderSentimentFixture`'s
 * pattern above.
 */
export const mockDegradedDigestFixture: DigestPayload = {
  items: [
    // confidence_tier: "low" for both -- "Today's Radar" is the honest
    // fallback selection_type (personalization isn't active this cycle),
    // and the real backend's DigestItem.__post_init__ (pilots/digest_models.py)
    // can never pair it with anything but "low". This fixture previously
    // hand-typed "high"/"medium" here, exactly the fabrication this
    // degraded-state fixture exists to demonstrate NOT rendering.
    { symbol: "NVDA", reason: "Highest Multifactor Composite in the tracked universe today (Size Z +2.1, Quality Z +1.9).", selection_type: "Today's Radar", confidence_tier: "low" },
    { symbol: "MSFT", reason: "#2 by Multifactor Composite in the tracked universe today (Size Z +1.8, Quality Z +1.3).", selection_type: "Today's Radar", confidence_tier: "low" },
  ],
  generated_at: new Date().toISOString(),
  personalization_active: false,
  reason: "Not enough browsing history yet to personalize this digest -- showing today's top Radar picks instead.",
};

/** execution/module_sleeve_study.py::WITHHELD_REASON, verbatim. */
export const MOCK_M1_WITHHELD_REASON =
  "withheld until M1's read is frozen: entered after 2026-11-27 (M1's sample; docs/experiments/m1_module_sleeves.md)";

// =============================================================================
// Retrospective Learning Loop Mock Fixtures (R4, R5, R6)
// =============================================================================

export const MOCK_RETROSPECTIVE_TRADES: RetrospectiveTradeRecord[] = [
  // 1. Happy-path signal-driven trade
  {
    trade_id: 101,
    symbol: "AAPL",
    strategy_id: "trend_following",
    pilot_id: "pilot_alpha",
    experiment_arm: "arm_a",
    side: "BUY",
    qty: 100,
    entry_ts: "2026-09-01T10:00:00Z",
    entry_price: 150.0,
    exit_ts: "2026-09-05T15:30:00Z",
    exit_price: 162.5,
    commission: 0.0,
    realized_pnl: 1250.0,
    realized_pnl_pct: 0.0833,
    holding_period_days: 4.23,
    close_reason: "take_profit",
    provenance: "signal_driven",
    snapshot: {
      captured: true,
      decision_context_status: "captured",
      snapshot_id: "snap-aapl-101",
      trade_id: 101,
      symbol: "AAPL",
      strategy_id: "trend_following",
      entry_ts: "2026-09-01T10:00:00Z",
      entry_price: 150.0,
      side: "BUY",
      qty: 100,
      provenance: "signal_driven",
      conviction: 0.85,
      macro_regime: "BULLISH_TREND",
      signal_score: 0.78,
      raw_forecast: 156.75,
      key_indicators_json: JSON.stringify({ rsi: 58.2, macd: 1.45, adx: 28.6 }),
      decision_rationale: null,
    },
    bridge_status: "bridged",
    bridged_trade_id: 20101,
    bridge_error: null,
    bridged_at: "2026-09-05T15:30:01Z",
    excursion: {
      evaluation_status: "available",
      status: "available",
      bridge_reached: true,
      // Fractions of entry price (evaluation_engine.py's contract), never
      // dollar amounts -- MAE is always a positive magnitude.
      mae: 0.008,
      mfe: 0.0966,
      edge_ratio: 12.08,
      realized_slippage: 0.02,
      reason: null,
    },
    calibration: {
      status: "available",
      calibration_status: "available",
      conviction: 0.85,
      bin_range: [0.8, 1.0],
      bin_center: 0.9,
      bin_win_rate: 0.82,
      historical_bin_win_rate: 0.82,
      bin_trade_count: 22,
      calibration_error: 0.03,
      reason: null,
    },
    narrative: "Executed signal-driven BUY on AAPL with 0.85 conviction in BULLISH_TREND regime. Hold-period excursion reached MFE +9.7% vs MAE -0.8% (Edge Ratio: 12.08x).",
  },
  // 2. Manual discretionary trade (calibration not applicable)
  {
    trade_id: 102,
    symbol: "MSFT",
    strategy_id: null,
    pilot_id: null,
    side: "BUY",
    qty: 50,
    entry_ts: "2026-09-03T11:15:00Z",
    entry_price: 320.0,
    exit_ts: "2026-09-06T14:45:00Z",
    exit_price: 328.0,
    commission: 0.0,
    realized_pnl: 400.0,
    realized_pnl_pct: 0.025,
    holding_period_days: 3.15,
    close_reason: "manual_flatten",
    provenance: "manual",
    snapshot: {
      captured: true,
      decision_context_status: "captured",
      snapshot_id: "snap-msft-102",
      trade_id: 102,
      symbol: "MSFT",
      strategy_id: null,
      entry_ts: "2026-09-03T11:15:00Z",
      entry_price: 320.0,
      side: "BUY",
      qty: 50,
      provenance: "manual",
      conviction: null,
      macro_regime: null,
      signal_score: null,
      raw_forecast: null,
      key_indicators_json: null,
      decision_rationale: "Discretionary swing entry ahead of product announcement.",
    },
    bridge_status: "bridged",
    bridged_trade_id: 20102,
    bridge_error: null,
    bridged_at: "2026-09-06T14:45:01Z",
    excursion: {
      evaluation_status: "available",
      status: "available",
      bridge_reached: true,
      mae: 0.0125,
      mfe: 0.0703,
      edge_ratio: 5.63,
      realized_slippage: 0.01,
      reason: null,
    },
    calibration: {
      status: "not_applicable",
      calibration_status: "not_applicable",
      conviction: null,
      bin_range: null,
      bin_center: null,
      bin_win_rate: null,
      historical_bin_win_rate: null,
      // null -- never a fabricated 0 -- no calibration lookup was ever
      // attempted for a manual/not_applicable trade.
      bin_trade_count: null,
      calibration_error: null,
      reason: "Model calibration not applicable for manual or uncalibrated trades",
    },
    narrative: "Manual discretionary BUY on MSFT closed with +$400.00 realized PnL. Note: Discretionary swing entry ahead of product announcement.",
  },
  // 3. Pre-feature historical trade (snapshot not captured)
  {
    trade_id: 103,
    symbol: "NVDA",
    strategy_id: "breakout",
    pilot_id: null,
    side: "BUY",
    qty: 25,
    entry_ts: "2026-02-10T13:00:00Z",
    entry_price: 450.0,
    exit_ts: "2026-02-15T15:00:00Z",
    exit_price: 435.0,
    commission: 0.0,
    realized_pnl: -375.0,
    realized_pnl_pct: -0.0333,
    holding_period_days: 5.08,
    close_reason: "stop_loss",
    provenance: "unknown",
    snapshot: {
      captured: false,
      decision_context_status: "not_captured",
      provenance: "unknown",
      reason: "not captured",
    },
    bridge_status: "bridged",
    bridged_trade_id: 20103,
    bridge_error: null,
    bridged_at: "2026-02-15T15:00:01Z",
    excursion: {
      evaluation_status: "available",
      status: "available",
      bridge_reached: true,
      mae: 0.05,
      mfe: 0.013,
      edge_ratio: 0.26,
      realized_slippage: 0.05,
      reason: null,
    },
    calibration: {
      status: "not_applicable",
      calibration_status: "not_applicable",
      conviction: null,
      bin_range: null,
      bin_center: null,
      bin_win_rate: null,
      historical_bin_win_rate: null,
      bin_trade_count: null,
      calibration_error: null,
      reason: "Snapshot not captured",
    },
    narrative: "Executed BUY on NVDA; entry context not captured. Hold-period excursion reached MAE -5.0% vs MFE +1.3%.",
  },
  // 4. Failed bridge trade (excursion data unavailable)
  {
    trade_id: 104,
    symbol: "TSLA",
    strategy_id: "volatility_breakout",
    pilot_id: "pilot_beta",
    side: "BUY",
    qty: 40,
    entry_ts: "2026-08-20T09:45:00Z",
    entry_price: 210.0,
    exit_ts: "2026-08-22T16:00:00Z",
    exit_price: 218.0,
    commission: 0.0,
    realized_pnl: 320.0,
    realized_pnl_pct: 0.0381,
    holding_period_days: 2.26,
    // Pipeline-style exit: the Action Signal that fired + its exit context.
    close_reason: "signal_risk_reduce",
    exit_context: {
      context_schema_version: 1,
      context_status: "partial",
      exit_signal: "RISK REDUCE",
      score: 31,
      price_at_decision: 218.0,
      macro_status: null,
      dual_momentum_signal: "BIL",
      held_qty: 40,
    },
    exit_context_status: "captured",
    provenance: "signal_driven",
    snapshot: {
      captured: true,
      decision_context_status: "captured",
      snapshot_id: "snap-tsla-104",
      trade_id: 104,
      symbol: "TSLA",
      strategy_id: "volatility_breakout",
      entry_ts: "2026-08-20T09:45:00Z",
      entry_price: 210.0,
      side: "BUY",
      qty: 40,
      provenance: "signal_driven",
      conviction: 0.72,
      macro_regime: "HIGH_VOLATILITY",
    },
    bridge_status: "failed",
    bridged_trade_id: null,
    bridge_error: "Database lock contention during TransactionsStore write",
    bridged_at: null,
    excursion: {
      evaluation_status: "evaluation data unavailable",
      status: "evaluation data unavailable",
      bridge_reached: false,
      mae: null,
      mfe: null,
      edge_ratio: null,
      realized_slippage: null,
      reason: "Evaluation data unavailable: bridge status 'failed'",
    },
    calibration: {
      status: "available",
      calibration_status: "available",
      conviction: 0.72,
      bin_range: [0.6, 0.8],
      bin_center: 0.7,
      bin_win_rate: 0.68,
      historical_bin_win_rate: 0.68,
      bin_trade_count: 18,
      calibration_error: 0.04,
      reason: null,
    },
    narrative: "Executed signal-driven BUY on TSLA with 0.72 conviction. Evaluation data unavailable: bridge status 'failed'.",
  },
  // 5. Worst-Case Combined Failure (WP-H): manual + uncaptured + failed bridge
  {
    trade_id: 105,
    symbol: "GOOGL",
    strategy_id: null,
    pilot_id: null,
    side: "BUY",
    qty: 10,
    entry_ts: null,
    entry_price: 0,
    exit_ts: "2026-09-08T15:00:00Z",
    exit_price: 165.0,
    commission: 0.0,
    realized_pnl: 0.0,
    realized_pnl_pct: null,
    holding_period_days: null,
    close_reason: "unknown",
    // Provenance is "unknown" -- NEVER "manual" -- when captured is false.
    // The composer's own anti-fabrication gate forces this unconditionally
    // for a missing snapshot (it never trusts ANY provenance value absent a
    // genuinely captured snapshot, regardless of what a caller might have
    // separately believed about how the trade was placed) -- this IS the
    // worst-case scenario's whole point: three independent honest
    // "unavailable"/"not captured" signals, never a plausible-sounding guess.
    provenance: "unknown",
    snapshot: {
      captured: false,
      decision_context_status: "not_captured",
      provenance: "unknown",
      reason: "not captured",
    },
    bridge_status: "failed",
    bridged_trade_id: null,
    bridge_error: "Simulated bridge failure on legacy trade",
    bridged_at: null,
    excursion: {
      evaluation_status: "evaluation data unavailable",
      status: "evaluation data unavailable",
      bridge_reached: false,
      mae: null,
      mfe: null,
      edge_ratio: null,
      realized_slippage: null,
      reason: "Evaluation data unavailable: trade not bridged",
    },
    calibration: {
      status: "not_applicable",
      calibration_status: "not_applicable",
      conviction: null,
      bin_range: null,
      bin_center: null,
      bin_win_rate: null,
      historical_bin_win_rate: null,
      bin_trade_count: null,
      calibration_error: null,
      reason: "Model calibration not applicable for manual or uncalibrated trades",
    },
    narrative: "Trade executed with unrecorded provenance; entry context not captured and evaluation data unavailable (bridge failed).",
  },
  // 6. M1-withheld module-sleeve trip (pilots/m1_blind.py::redact_retrospective): entered
  // after M1's cutoff while M1's read is not frozen. Same shape; the outcome, excursion,
  // exit context and outcome-derived narrative are withheld, with the reason.
  {
    trade_id: 501,
    symbol: "AMD",
    strategy_id: "module/macd_momentum",
    pilot_id: null,
    side: "BUY",
    qty: 3,
    entry_ts: "2026-12-01T15:05:00Z",
    entry_price: 142.3,
    exit_ts: "2026-12-04T20:55:00Z",
    exit_price: null,
    commission: 0.12,
    realized_pnl: null,
    realized_pnl_pct: null,
    holding_period_days: 3.24,
    close_reason: "left_top_k",
    exit_context: null,
    exit_context_status: "withheld",
    provenance: "unknown",
    snapshot: {
      captured: false,
      decision_context_status: "not_captured",
      provenance: "unknown",
      reason: "not captured",
    },
    bridge_status: "excluded",
    bridged_trade_id: null,
    bridge_error: null,
    bridged_at: null,
    excursion: {
      evaluation_status: "withheld",
      status: "withheld",
      bridge_reached: true,
      mae: null,
      mfe: null,
      edge_ratio: null,
      realized_slippage: null,
      reason: MOCK_M1_WITHHELD_REASON,
    },
    calibration: {
      status: "not_applicable",
      calibration_status: "not_applicable",
      conviction: null,
      bin_range: null,
      bin_center: null,
      bin_win_rate: null,
      historical_bin_win_rate: null,
      bin_trade_count: null,
      calibration_error: null,
      reason: "Model calibration not applicable for manual or uncalibrated trades",
    },
    narrative: `module/macd_momentum BUY on AMD: the outcome, the hold-period excursion and the exit context are ${MOCK_M1_WITHHELD_REASON}.`,
    outcome_withheld: MOCK_M1_WITHHELD_REASON,
  },
];

export const MOCK_RETROSPECTIVE_INSIGHTS: BatchRetrospectiveInsightsResponse = {
  automated_cohort: {
    cohort_name: "Automated (Signal-Driven)",
    total_trades: 12,
    trade_count: 12,
    winning_trades: 9,
    losing_trades: 3,
    breakeven_trades: 0,
    win_rate: 0.75,
    total_realized_pnl: 4850.0,
    profit_factor: 2.85,
    mean_holding_period_days: 3.8,
    mean_edge_ratio: 4.12,
    // Fractions of entry price, always a positive magnitude for MAE
    // (evaluation_engine.py's F-02 fix) -- never a negative dollar amount.
    mean_mae: 0.095,
    mean_mfe: 0.42,
    symbols: ["AAPL", "NVDA", "TSLA"],
    calibration_brier_score: 0.118,
    strategies: {
      trend_following: {
        trades: 7,
        total_trades: 7,
        winning_trades: 6,
        losing_trades: 1,
        win_rate: 0.857,
        total_pnl: 3200.0,
        total_realized_pnl: 3200.0,
        mean_edge_ratio: 5.4,
      },
      volatility_breakout: {
        trades: 5,
        total_trades: 5,
        winning_trades: 3,
        losing_trades: 2,
        win_rate: 0.6,
        total_pnl: 1650.0,
        total_realized_pnl: 1650.0,
        mean_edge_ratio: 2.84,
      },
    },
  },
  signal_driven_cohort: {
    cohort_name: "Automated (Signal-Driven)",
    total_trades: 12,
    winning_trades: 9,
    losing_trades: 3,
    breakeven_trades: 0,
    win_rate: 0.75,
    total_realized_pnl: 4850.0,
    profit_factor: 2.85,
    mean_holding_period_days: 3.8,
    mean_edge_ratio: 4.12,
    mean_mae: 0.095,
    mean_mfe: 0.42,
    symbols: ["AAPL", "NVDA", "TSLA"],
  },
  manual_cohort: {
    cohort_name: "Manual (Discretionary)",
    total_trades: 6,
    trade_count: 6,
    winning_trades: 3,
    losing_trades: 3,
    breakeven_trades: 0,
    win_rate: 0.5,
    total_realized_pnl: 450.0,
    profit_factor: 1.15,
    mean_holding_period_days: 1.8,
    mean_edge_ratio: 1.75,
    mean_mae: 0.18,
    mean_mfe: 0.22,
    symbols: ["MSFT", "GOOGL"],
    calibration_status: "not_applicable",
  },
  unrecorded_cohort: {
    cohort_name: "Unrecorded (Pre-Feature / Missing Snapshot)",
    total_trades: 3,
    trade_count: 3,
    winning_trades: 1,
    losing_trades: 2,
    breakeven_trades: 0,
    win_rate: 0.333,
    total_realized_pnl: -250.0,
    profit_factor: 0.7,
    mean_holding_period_days: 4.5,
    mean_edge_ratio: 1.1,
    mean_mae: 0.21,
    mean_mfe: 0.18,
    symbols: ["NVDA", "SPY"],
    note: "Historical trades without entry snapshot; excluded from systematic model evaluation.",
  },
  contrastive_insights: [
    "Automated strategies achieved a 75.0% win rate (Edge Ratio: 4.12) over a 3.8-day average holding period (N=12), compared to manual discretionary trading's 50.0% win rate (Edge Ratio: 1.75) over a 1.8-day average holding period (N=6).",
    // Measurement only -- no causal attribution ("indicating wider loss
    // tolerance or delayed stop execution" was an unearned inference this
    // module has no statistical basis for; see pilots/retrospective_
    // insights.py's _build_contrastive_insights).
    "Manual trades measured a higher average adverse excursion than automated trades (MAE 18.0% vs 9.5%; N=6 manual, N=12 automated).",
    "Model conviction calibration is operating with a Brier score of 0.118 across 12 automated trades.",
  ],
  bridge_health: {
    bridge_enabled: true,
    total_closed_trades: 24,
    attempted_count: 21,
    bridged_count: 19,
    failed_count: 2,
    disabled_count: 0,
    excluded_count: 3,
    completeness_pct: 90.48,
    status: "degraded",
    last_failure: {
      trade_id: 104,
      symbol: "TSLA",
      timestamp: "2026-08-22T16:00:00Z",
      error: "Database lock contention during TransactionsStore write",
    },
  },
  // M1 blinding (pilots/m1_blind.py): the one later module-sleeve trip (trade 501) is left out of every cohort.
  m1_blinded: true,
  m1_withheld_trips: 1,
  m1_withheld_reason: MOCK_M1_WITHHELD_REASON,
  m1_as_of_cutoff: "2026-11-27",
};

export const MOCK_BRIDGE_RELIABILITY: BridgeReliabilityResponse = MOCK_RETROSPECTIVE_INSIGHTS.bridge_health;

// ================= Google Trends fixtures (deterministic, internally consistent) =================
// ONE fixed underlying daily series is cut into 6 overlapping 91-day windows
// (same walk as the backend), each normalised to its own max = 100 (1 dp, like
// Google), then chained with a TS port of the stitcher so the seams, rescaled
// windows and stitched line are mathematically consistent. No Math.random.
const TRENDS_NOW_MS = Date.UTC(2026, 9, 11, 12, 0, 0);
const TRENDS_END_MS = Date.UTC(2026, 9, 10);
const TRENDS_DAY_MS = 86_400_000;
const TRENDS_DAYS = 365;
// Same walk as data/google_trends_client.py::plan_windows: a window spans
// start..start+90 days (both ends included) and the next one starts at
// end-30 days, so each window and overlap match the backend's.
const TRENDS_WINDOW = 90;
const TRENDS_OVERLAP = 30;
const TRENDS_ASVI_LOOKBACK = 84;

const TRENDS_CONFIG: TrendsConfig = {
  enabled: true,
  window_days: TRENDS_WINDOW,
  overlap_days: TRENDS_OVERLAP,
  refresh_interval_hours: 24,
  max_terms_per_pass: 10,
  retention_batches: 14,
  stale_after_hours: 48,
  asvi_lookback_days: TRENDS_ASVI_LOOKBACK,
};

const trendsIso = (ms: number): string => new Date(ms).toISOString().slice(0, 10);
const trendsStamp = (ms: number): string => new Date(ms).toISOString().replace(/\.\d{3}Z$/, "Z");

function trendsUnderlying(i: number): number {
  let v = 30 + 10 * Math.sin(i / 20) + 4 * Math.sin(i / 7);
  if (i >= 100 && i <= 102) v += [60, 35, 15][i - 100];
  if (i >= 250 && i <= 251) v += [40, 18][i - 250];
  return Math.max(v, 1);
}

interface TrendsSeries {
  raw: Map<number, number>[];
  starts: number[];
  ends: number[];
  seams: TrendsSeam[];
  rescaled: Map<number, number>[];
  stitched: Map<number, number>;
}

function trendsBuild(degenerateSeam1: boolean): TrendsSeries {
  const t0 = TRENDS_END_MS - (TRENDS_DAYS - 1) * TRENDS_DAY_MS;
  const raw: Map<number, number>[] = [];
  const starts: number[] = [];
  const ends: number[] = [];
  let s = 0;
  while (s < TRENDS_DAYS) {
    const e = Math.min(s + TRENDS_WINDOW, TRENDS_DAYS - 1);
    const vals: [number, number][] = [];
    for (let i = s; i <= e; i++) vals.push([t0 + i * TRENDS_DAY_MS, trendsUnderlying(i)]);
    const mx = Math.max(...vals.map(([, v]) => v));
    const w = new Map<number, number>();
    for (const [ms, v] of vals) w.set(ms, Math.round((v / mx) * 1000) / 10);
    raw.push(w);
    starts.push(t0 + s * TRENDS_DAY_MS);
    ends.push(t0 + e * TRENDS_DAY_MS);
    if (e >= TRENDS_DAYS - 1) break;
    s = e - TRENDS_OVERLAP;
  }
  if (degenerateSeam1) {
    // Zero window 1's overlap with its predecessor so the 1e-9 guard fires.
    for (const ms of raw[1].keys()) if (ms <= ends[0]) raw[1].set(ms, 0);
  }
  const overlapSum = (a: Map<number, number>, b: Map<number, number>) => {
    let sa = 0;
    let sb = 0;
    let n = 0;
    let lo = Infinity;
    let hi = -Infinity;
    for (const [ms, v] of b) {
      const av = a.get(ms);
      if (av === undefined) continue;
      sa += av;
      sb += v;
      n += 1;
      lo = Math.min(lo, ms);
      hi = Math.max(hi, ms);
    }
    return { sa, sb, n, lo, hi };
  };
  let stitched = new Map(raw[0]);
  const rescaled: Map<number, number>[] = [new Map(raw[0])];
  const seams: TrendsSeam[] = [];
  for (let k = 1; k < raw.length; k++) {
    const o = overlapSum(stitched, raw[k]);
    const degenerate = o.sa <= 1e-9 || o.sb <= 1e-9;
    const f = degenerate ? 1 : o.sa / o.sb;
    const p = overlapSum(raw[k - 1], raw[k]);
    const pair = p.sa <= 1e-9 || p.sb <= 1e-9 ? null : p.sa / p.sb;
    const r = new Map<number, number>();
    for (const [ms, v] of raw[k]) r.set(ms, v * f);
    const next = new Map(stitched);
    for (const [ms, v] of r) {
      const av = stitched.get(ms);
      next.set(ms, av === undefined ? v : (av + v) / 2);
    }
    seams.push({
      index: k,
      a_window: k - 1,
      b_window: k,
      overlap_start: trendsIso(o.lo),
      overlap_end: trendsIso(o.hi),
      overlap_days: o.n,
      sum_a: o.sa,
      sum_b: o.sb,
      applied_factor: f,
      pair_factor: pair,
      degenerate_guard: degenerate,
    });
    rescaled.push(r);
    stitched = next;
  }
  return { raw, starts, ends, seams, rescaled, stitched };
}

const trendsPoints = (m: Map<number, number>): TrendsPoint[] =>
  [...m.entries()].sort((a, b) => a[0] - b[0]).map(([ms, v]) => [ms, v] as TrendsPoint);

function trendsAsvi(stitched: TrendsPoint[]): TrendsAsvi {
  const pts: TrendsPoint[] = stitched.map(([ms, v], i) => {
    const prev = stitched
      .slice(Math.max(0, i - TRENDS_ASVI_LOOKBACK), i)
      .map(([, x]) => x)
      .filter((x): x is number => x !== null)
      .sort((a, b) => a - b);
    if (v === null || prev.length < 7) return [ms, null];
    const mid = Math.floor(prev.length / 2);
    const med = prev.length % 2 ? prev[mid] : (prev[mid - 1] + prev[mid]) / 2;
    if (med <= 0) return [ms, null];
    return [ms, Math.log(Math.max(v, 0.1)) - Math.log(med)];
  });
  const valid = pts.filter((p) => p[1] !== null);
  const last = valid.length ? valid[valid.length - 1] : null;
  return {
    points: pts,
    latest: last ? last[1] : null,
    latest_date: last ? trendsIso(last[0]) : null,
    lookback_days: TRENDS_ASVI_LOOKBACK,
  };
}

function trendsBatch(
  id: string,
  status: TrendsBatch["status"],
  ageHours: number,
  fetched: number,
  reason: string | null,
  kind: TrendsBatch["kind"] = "full"
): TrendsBatch {
  const fin = TRENDS_NOW_MS - ageHours * 3_600_000;
  return {
    batch_id: id,
    status,
    reason,
    started_at: trendsStamp(fin - 90_000),
    finished_at: trendsStamp(fin),
    windows_expected: kind === "incremental" ? 1 : 6,
    windows_fetched: fetched,
    kind,
    age_hours: ageHours,
    stale: ageHours > TRENDS_CONFIG.stale_after_hours,
  };
}

const TRENDS_SVI_TERMS = ["AAL", "ABR", "AGNC", "AM", "AQN", "ARCC"] as const;

function trendsSviFor(termIn: string): TrendsSviResponse {
  const term = termIn.trim().toUpperCase();
  const empty = (
    status: TrendsSviResponse["status"],
    reason: string | null,
    enabled = true
  ): TrendsSviResponse => ({
    ...TRENDS_CONFIG,
    enabled,
    term,
    status,
    reason,
    batch: null,
    latest_attempt: null,
    raw_windows: [],
    seams: [],
    rescaled_windows: [],
    stitched: null,
    recompute_check: null,
    asvi: null,
    incremental: null,
  });
  if (term === "ZZZZ") return empty("disabled", "Trends refresh is disabled and no data is stored.", false);
  if (term === "ERR") return empty("error", "RuntimeError");
  if (!(TRENDS_SVI_TERMS as readonly string[]).includes(term)) {
    return empty("no_data", "No Google Trends batch or stitched series stored for this term.");
  }
  if (term === "ARCC") {
    return {
      ...empty(
        "partial_only",
        "Latest batch is partial (3 of 6 windows returned); no complete batch and no stitched series yet."
      ),
      latest_attempt: trendsBatch("mock-arcc-1", "partial", 6, 3, "3 of 6 windows returned"),
    };
  }
  const built = trendsBuild(term === "AQN");
  const stitchedPts = trendsPoints(built.stitched);
  const asvi = trendsAsvi(stitchedPts);
  const ageHours = term === "ABR" ? 70 : 6;
  const stitchedBlock = (fromLatest: boolean, persistedAgeH: number): TrendsSviResponse["stitched"] => ({
    points: stitchedPts,
    first_date: trendsIso(stitchedPts[0][0]),
    last_date: trendsIso(stitchedPts[stitchedPts.length - 1][0]),
    days: stitchedPts.length,
    persisted_at: trendsStamp(TRENDS_NOW_MS - persistedAgeH * 3_600_000),
    from_latest_batch: fromLatest,
  });
  if (term === "AGNC") {
    return {
      ...empty(
        "stitched_only",
        "A stitched series is stored but no complete batch of raw windows remains (retention), so seams cannot be shown."
      ),
      latest_attempt: trendsBatch("mock-agnc-9", "failed", 30, 0, "all windows failed (429)"),
      stitched: stitchedBlock(false, 200),
      asvi,
    };
  }
  const rawWindows: TrendsRawWindow[] = built.raw.map((w, i) => {
    const pts = trendsPoints(w);
    let peak = pts[0];
    for (const p of pts) if ((p[1] ?? -1) > (peak[1] ?? -1)) peak = p;
    return {
      index: i,
      start: trendsIso(built.starts[i]),
      end: trendsIso(built.ends[i]),
      points: pts,
      peak_date: trendsIso(peak[0]),
      peak_value: peak[1],
    };
  });
  const rescaled: TrendsRescaledWindow[] = built.rescaled.map((w, i) => ({
    index: i,
    points: trendsPoints(w),
  }));
  const mismatch = term === "AM";
  // AAL has been refreshed incrementally since its last full download: the
  // batch card shows the newest (one-window) splice, the windows and seams
  // still come from the full download, and the recompute check covers only
  // the days before the first splice.
  const spliced = term === "AAL";
  const incremental: TrendsSviResponse["incremental"] = spliced
    ? {
        splices_since_full: 3,
        last_at: trendsStamp(TRENDS_NOW_MS - ageHours * 3_600_000),
        factor: 0.8731,
        overlap_days: 88,
        window_start: "2026-07-13",
        window_end: "2026-10-10",
        earliest_window_start: "2026-07-11",
      }
    : null;
  const latestBatch = spliced
    ? trendsBatch("inc-mock-aal-4", "complete", ageHours, 1, JSON.stringify({ incremental: { f: 0.8731 } }), "incremental")
    : trendsBatch(`mock-${term.toLowerCase()}-1`, "complete", ageHours, 6, null);
  return {
    ...TRENDS_CONFIG,
    term,
    status: "ok",
    reason: null,
    batch: latestBatch,
    latest_attempt: latestBatch,
    raw_windows: rawWindows,
    seams: built.seams,
    rescaled_windows: rescaled,
    stitched: stitchedBlock(true, ageHours),
    recompute_check: {
      compared_days: stitchedPts.length,
      max_abs_diff: mismatch ? 4.2 : 0,
      same_dates: true,
      matches: !mismatch,
      scope: spliced ? "before_first_splice" : "whole_series",
    },
    asvi,
    incremental,
  };
}

function trendsTermsFixture(): TrendsTermsResponse {
  const rows: TrendsTermRow[] = TRENDS_SVI_TERMS.map((term) => {
    const v = trendsSviFor(term);
    const att = v.latest_attempt;
    const hasComplete = v.batch !== null;
    const days = v.stitched?.days ?? 0;
    const ageH = v.batch?.age_hours ?? (v.stitched ? 200 : null);
    return {
      term,
      in_tracked_universe: true,
      last_attempt_at: att?.started_at ?? null,
      last_attempt_status: att?.status ?? null,
      last_attempt_reason: att?.reason ?? null,
      last_complete_at: v.batch?.finished_at ?? null,
      age_hours: ageH,
      stale: ageH === null ? null : ageH > TRENDS_CONFIG.stale_after_hours,
      stitched_days: days,
      last_date: v.stitched?.last_date ?? null,
      latest_asvi: v.asvi?.latest ?? null,
      latest_asvi_date: v.asvi?.latest_date ?? null,
      has_complete_batch: hasComplete,
    };
  });
  return {
    ...TRENDS_CONFIG,
    status: "ok",
    reason: null,
    tracked_universe_size: 12,
    tracked_with_data: 5,
    terms: rows,
  };
}

// ================= Rule testing fixtures (GET /strategy/rule-studies, /strategy/entry-decisions) =================
// Honest by construction: every state the panels must handle has a fixture. The mock's default is a
// realistic EARLY state (collecting / S1 withheld); tests pick the others with vi.spyOn(api, ...).

const RS_GENERATED_AT = "2026-11-24T15:30:00Z";

const S2_PREREG: NonNullable<RuleStudy["preregistered"]> = {
  start_date: "2026-11-24",
  arms: { A: 2.5, B: 2.0, C: 3.5 },
  control_arm: "A",
  control_setting: "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
  planned_entries: 100,
  min_divergent: 25,
  hard_stop_weeks: 26,
  min_shadow_agreement: 0.9,
  min_comparable_closes: 10,
  one_sided_alpha: 0.025,
  bootstrap_draws: 10000,
  bootstrap_seed: 20261124,
  rebased_at: null,
  starts_at: "2026-11-24T05:00:00+00:00", // 00:00 ET of start_date (never re-based)
};

/** Sample re-base instant of the S3 fixtures (mock only; the live value comes from the registry). */
const S3_MOCK_REBASED_AT = "2026-11-25T19:00:00+00:00";

/** One `SampleEtaRow` (backlog F1); every field explicit so a fixture never relies on a default. */
function etaRow(over: Partial<SampleEtaRow>): SampleEtaRow {
  return {
    unit: "entries",
    n: null,
    planned_n: null,
    progress: null,
    reached: null,
    window_days: null,
    window_start: null,
    window_end: null,
    window_entries: null,
    rate_per_week: null,
    eta_date: null,
    eta_unavailable_reason: null,
    after_hard_stop: null,
    hard_stop_date: null,
    unparsed_dates: 0,
    ...over,
  };
}

const RS_ETA_NOTE =
  "Counts and arrival rate only. No effect estimate, p-value or arm comparison is shown before the planned n (docs/experiments/README.md, Rules).";

/** S2's ETA block: 7 entries in the 3 days since the start (2026-11-22..24 window) projects
 *  93 more at 7/3 a day = 40 days; at the planned n it is `reached` with no date. */
function s2SampleEta(entries: number | null): RuleStudySampleEta {
  const reached = entries != null && entries >= 100;
  const row = (isControl: boolean) =>
    etaRow({
      n: entries,
      planned_n: 100,
      progress: entries == null ? null : entries / 100,
      reached: entries == null ? null : reached,
      hard_stop_date: "2027-05-25",
      is_control: isControl,
      ...(reached || entries == null
        ? entries == null
          ? { eta_unavailable_reason: "current entries count unavailable" }
          : {}
        : {
            window_days: 3,
            window_start: "2026-11-22",
            window_end: "2026-11-24",
            window_entries: 7,
            rate_per_week: 16.333,
            eta_date: "2027-01-03",
            after_hard_stop: false,
          }),
    });
  return {
    unit: "entries",
    planned_n_field: "planned_entries",
    window_days: 28,
    min_entries: 5,
    note: RS_ETA_NOTE,
    study: row(false),
    arms: { A: row(true), B: row(false), C: row(false) },
  };
}

/** S3's ETA block: one observed session is too few to project (fewer than 5), and an arm has
 *  no planned n of its own (every arm reads at the study's 60 sessions). Arm H has no legs row. */
const S3_ARM_NO_PLANNED = "no per-arm planned n: every arm reads at the study's 60 planned observed sessions";
const S3_SAMPLE_ETA: RuleStudySampleEta = {
  unit: "sessions",
  planned_n_field: "planned_days",
  window_days: 28,
  min_entries: 5,
  note: RS_ETA_NOTE,
  study: etaRow({
    unit: "sessions",
    n: 1,
    planned_n: 60,
    progress: 1 / 60,
    reached: false,
    window_days: 1,
    window_start: "2026-11-25",
    window_end: "2026-11-25",
    window_entries: 1,
    rate_per_week: 7,
    eta_unavailable_reason: "too few sessions to project a date: 1 in the last 1 day, fewer than 5",
    hard_stop_date: "2027-05-26",
  }),
  arms: Object.fromEntries(
    (["A", "B", "C", "D", "E", "F", "G", "H"] as const).map((a) => [
      a,
      etaRow({
        unit: "legs",
        n: a === "H" ? null : a === "B" ? 5 : 0,
        eta_unavailable_reason: S3_ARM_NO_PLANNED,
        hard_stop_date: "2027-05-26",
        is_control: a === "A",
      }),
    ]),
  ),
};

function s2Study(over: Partial<RuleStudy>): RuleStudy {
  return {
    study_id: "s2_atr_stop",
    title: "S2: ATR stop multiple (2.5 vs 2.0 vs 3.5)",
    doc_path: "docs/experiments/s2_atr_stop.md",
    status: "active",
    kind: "exit",
    preregistered: S2_PREREG,
    live_control_value: 2.5,
    paused: false,
    pause_reason: null,
    read_state: "collecting",
    read_state_detail: null,
    progress: {
      entries: 7,
      legs_per_arm: {
        A: { open: 5, closed: 2, row_lost: 0, total: 7 },
        B: { open: 5, closed: 2, row_lost: 0, total: 7 },
        C: { open: 6, closed: 1, row_lost: 0, total: 7 },
      },
      divergent_pairs_in_cohort: { B: 1, C: 0 },
      // Honest F3 disclosure: one C leg's 3.5x stop was held by the >50% bad-price guard (a gap down);
      // A and B show a real 0, not a missing value.
      guard_blocked_per_arm: {
        A: { legs: 0, cohort: 0 },
        B: { legs: 0, cohort: 0, cohort_pairs: 0 },
        C: { legs: 1, cohort: 1, cohort_pairs: 1 },
      },
      weeks_elapsed: 0.4,
      row_lost_share: { A: 0, B: 0, C: 0 },
      shadow_agreement: {
        rate: null,
        matches: 2,
        comparable: 2,
        excluded_non_rule_close: 0,
        pending_today: 1,
        threshold: 0.9,
        min_comparable: 10,
        reason: "2 comparable closes < 10 needed",
      },
      read_point: false,
      read_point_reason: null,
    },
    frozen_read: null,
    ...over,
    sample_eta: over.sample_eta !== undefined ? over.sample_eta : s2SampleEta(over.progress === null ? null : (over.progress?.entries ?? 7)),
  };
}

const RS_READ_POINT_PROGRESS: RuleStudy["progress"] = {
  entries: 100,
  legs_per_arm: {
    A: { open: 3, closed: 97, row_lost: 0, total: 100 },
    B: { open: 3, closed: 97, row_lost: 1, total: 100 },
    C: { open: 4, closed: 96, row_lost: 0, total: 100 },
  },
  divergent_pairs_in_cohort: { B: 31, C: 27 },
  guard_blocked_per_arm: {
    A: { legs: 1, cohort: 1 },
    B: { legs: 1, cohort: 1, cohort_pairs: 1 },
    C: { legs: 2, cohort: 2, cohort_pairs: 2 },
  },
  weeks_elapsed: 14.3,
  row_lost_share: { A: 0, B: 0.01, C: 0 },
  shadow_agreement: {
    rate: 0.94,
    matches: 47,
    comparable: 50,
    excluded_non_rule_close: 4,
    pending_today: 0,
    threshold: 0.9,
    min_comparable: 10,
    reason: null,
  },
  read_point: true,
  read_point_reason: "planned entries and divergent pairs reached",
};

const RS_FROZEN_PATH = "~/.stockpy_local/output/rule_studies/s2_atr_stop_read.json";

// ── The rule-study queue (pilots/rule_studies.py::queue_block; D1 PR 3) ──
// Default = the live shape since the 2026-11-30 operator decision (cap 5, S5 no longer waits for S2):
// S2 and S3 hold two of five slots; S4, S6 and S5 (all built) are due and activate together on the
// next daily queue run.
function rsQueueRow(over: Partial<RuleStudyQueueRow> & Pick<RuleStudyQueueRow, "study_id" | "position">): RuleStudyQueueRow {
  return {
    title: over.study_id,
    doc_path: `docs/experiments/${over.study_id}.md`,
    state: "queued",
    reason: null,
    reasons: [],
    waits_for: [],
    activated_at: null,
    start_date: null,
    controls_in_force: null,
    ...over,
  };
}

const RS_Q_S4 = { study_id: "s4_extended_hours_entries", position: 1,
  title: "S4: defer extended-hours BUYs to the next regular open", doc_path: "docs/experiments/s4_extended_hours_entries.md" };
const RS_Q_S6 = { study_id: "s6_sizing", position: 2,
  title: "S6: Kelly lower-bound weight against the flat probe weight", doc_path: "docs/experiments/s6_sizing.md" };
const RS_Q_S5 = { study_id: "s5_exit_rules", position: 3,
  title: "S5: trailing stop and time stop against the 2.5x ATR stop", doc_path: "docs/experiments/s5_exit_rules.md" };

const RS_QUEUE_DEFAULT: RuleStudyQueueRow[] = [
  // Three of five slots are free and all three are built: each is due (no reason), in order.
  rsQueueRow({ ...RS_Q_S4, state: "due" }),
  rsQueueRow({ ...RS_Q_S6, state: "due" }),
  rsQueueRow({ ...RS_Q_S5, state: "due" }),
];

const RS_SLOTS_DEFAULT: RuleStudySlots = {
  max: 5, held: 2, over_cap: false,
  holders: [
    { study_id: "s2_atr_stop", why: "collecting (no_frozen_read)" },
    { study_id: "s3_entry_rules", why: "collecting (no_frozen_read)" },
  ],
};

function ruleStudiesPayload(studies: RuleStudy[], error: string | null = null): RuleStudiesResponse {
  return {
    generated_at: RS_GENERATED_AT, today_et: "2026-11-24", error, studies,
    queue: error ? null : RS_QUEUE_DEFAULT, slots: error ? null : RS_SLOTS_DEFAULT,
    queue_error: error ? "rule studies unavailable" : null,
  };
}

/** Queue shapes for the Rule Tests queue panel: one study activated (with its record), a head
 *  waiting for another study to settle, an unreadable activation record holding a slot, the
 *  queue unreadable, and an older backend with no queue keys at all. */
export const MOCK_RULE_STUDY_QUEUES = {
  activated: {
    ...ruleStudiesPayload([]),
    queue: [
      rsQueueRow({ ...RS_Q_S4, state: "active", activated_at: "2027-05-07T22:15:00+00:00", start_date: "2027-05-08",
        controls_in_force: { PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5, PAPER_PIPELINE_PROBE_WEIGHT: 0.02 } }),
      rsQueueRow({ ...RS_Q_S6, state: "due" }),
      rsQueueRow({ ...RS_Q_S5, state: "due" }),
    ],
    slots: { max: 5, held: 2, over_cap: false, holders: [
      { study_id: "s3_entry_rules", why: "collecting (no_frozen_read)" },
      { study_id: "s4_extended_hours_entries", why: "collecting (no_frozen_read)" },
    ] },
  },
  waiting_for: {
    ...ruleStudiesPayload([]),
    queue: [
      rsQueueRow({ ...RS_Q_S4, state: "active", activated_at: "2027-05-07T22:15:00+00:00", start_date: "2027-05-08" }),
      rsQueueRow({ ...RS_Q_S6, state: "active", activated_at: "2027-09-03T22:15:00+00:00", start_date: "2027-09-04" }),
      // The waits_for mechanism's shape (no study registers a waits_for since 2026-11-30; this keeps
      // the panel's "waiting for <study> to settle" rendering exercised).
      rsQueueRow({ ...RS_Q_S5, waits_for: ["s2_atr_stop"],
        reason: "waiting_for:s2_atr_stop (read frozen, its promotion is still pending)",
        reasons: ["waiting_for:s2_atr_stop (read frozen, its promotion is still pending)"] }),
    ],
    slots: { max: 5, held: 2, over_cap: false, holders: [
      { study_id: "s4_extended_hours_entries", why: "collecting (no_frozen_read)" },
      { study_id: "s6_sizing", why: "collecting (no_frozen_read)" },
    ] },
  },
  unreadable: {
    ...ruleStudiesPayload([]),
    queue: [
      rsQueueRow({ ...RS_Q_S4, state: "activation_unreadable", reason: "JSONDecodeError: Expecting value: line 1 column 1 (char 0)",
        reasons: ["JSONDecodeError: Expecting value: line 1 column 1 (char 0)"] }),
      rsQueueRow({ ...RS_Q_S6, state: "due" }),
      rsQueueRow({ ...RS_Q_S5, state: "due" }),
    ],
    slots: { max: 5, held: 2, over_cap: false, holders: [
      { study_id: "s3_entry_rules", why: "collecting (read_unreadable (JSONDecodeError))" },
      { study_id: "s4_extended_hours_entries", why: "activation_unreadable: JSONDecodeError: Expecting value: line 1 column 1 (char 0)" },
    ] },
  },
  /** S5 heads the queue with every slot free (S4's and S6's reads frozen, S2 settled), but the live
   *  ATR multiple is 0 (stops off): it is held, never activated with nothing to take (operator N4). */
  control_unavailable: {
    ...ruleStudiesPayload([]),
    queue: [
      rsQueueRow({ ...RS_Q_S4, state: "active", activated_at: "2027-05-07T22:15:00+00:00", start_date: "2027-05-08" }),
      rsQueueRow({ ...RS_Q_S6, state: "active", activated_at: "2027-09-03T22:15:00+00:00", start_date: "2027-09-04" }),
      rsQueueRow({ ...RS_Q_S5, reason: "control_unavailable:PAPER_PIPELINE_ATR_STOP_MULTIPLE=0.0",
        reasons: ["control_unavailable:PAPER_PIPELINE_ATR_STOP_MULTIPLE=0.0"] }),
    ],
    slots: { max: 5, held: 0, over_cap: false, holders: [] },
  },
  unavailable: { ...ruleStudiesPayload([]), queue: null, slots: null,
    queue_error: "queue unavailable: PermissionError: [Errno 13] Permission denied: 'rule_studies'" },
  absent: { generated_at: RS_GENERATED_AT, today_et: "2026-11-24", error: null, studies: [] },
} satisfies Record<string, RuleStudiesResponse>;

/** S3 (entry study, re-based: arm A = no caps, B..G each put one rule back): plans in
 *  sessions, not entries; one arm (B, sector cap 2 back on) has legs since the re-base. */
export function s3Study(over: Partial<RuleStudy>): RuleStudy {
  return {
    study_id: "s3_entry_rules",
    title: "S3: entry caps and regime levels (one change per arm vs live)",
    doc_path: "docs/experiments/s3_entry_rules.md",
    status: "active",
    kind: "entry",
    preregistered: {
      start_date: "2026-11-25",
      rebased_at: S3_MOCK_REBASED_AT,
      starts_at: S3_MOCK_REBASED_AT,
      arms: { A: 2.5, B: 2.5, C: 2.5, D: 2.5, E: 2.5, F: 2.5, G: 2.5, H: 2.5 },
      control_arm: "A",
      // Like the live payload: an entry study has no single control_setting.
      planned_days: 60,
      min_divergent_weeks: 8,
      min_agreement_entries: 30,
      max_row_lost_share: 0.1,
      benchmark_symbol: "SPY",
      hard_stop_weeks: 26,
      min_shadow_agreement: 0.9,
      one_sided_alpha: 0.05,
      bootstrap_draws: 10000,
      bootstrap_seed: 20261124,
    },
    live_control_value: 2.5,
    // Live paper entry rules vs arm A (settings only). The sector cap is off
    // live (0), matching arm A's "no caps" control.
    entry_rules_check: [
      { rule: "max_new_entries_per_day", label: "Daily entry cap", setting: "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", live: null, live_readable: true, control: null, matches: true },
      { rule: "max_positions_per_sector", label: "Sector cap", setting: "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", live: null, live_readable: true, control: null, matches: true },
      { rule: "max_runup_20d", label: "20-day run-up cap", setting: "PAPER_PIPELINE_MAX_RUNUP_20D", live: null, live_readable: true, control: null, matches: true },
      { rule: "regime_size_floor", label: "Regime size floor", setting: "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", live: 0.25, live_readable: true, control: 0.25, matches: true },
      { rule: "earnings_blackout_days", label: "Earnings blackout", setting: "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", live: null, live_readable: true, control: null, matches: true },
      { rule: "regime_veto", label: "Regime veto", setting: "PAPER_PIPELINE_REGIME_VETO_ENABLED", live: false, live_readable: true, control: false, matches: true },
    ],
    paused: false,
    pause_reason: null,
    read_state: "collecting",
    read_state_detail: null,
    progress: {
      entries: 0,
      legs_per_arm: {
        A: { open: 0, closed: 0, row_lost: 0, total: 0 },
        B: { open: 5, closed: 0, row_lost: 0, total: 5 },
        C: { open: 0, closed: 0, row_lost: 0, total: 0 },
        D: { open: 0, closed: 0, row_lost: 0, total: 0 },
        E: { open: 0, closed: 0, row_lost: 0, total: 0 },
        F: { open: 0, closed: 0, row_lost: 0, total: 0 },
        G: { open: 0, closed: 0, row_lost: 0, total: 0 },
      },
      divergent_pairs_in_cohort: null,
      weeks_elapsed: 0.14,
      // Honest: arms with no legs have an unmeasured share (null), not 0.
      row_lost_share: { A: null, B: 0, C: null, D: null, E: null, F: null, G: null },
      shadow_agreement: {
        definition: "jaccard of arm A (symbol, ET session) entries vs live taken entry decisions, observed sessions only",
        rate: null,
        matches: 0,
        comparable: 7,
        live_taken: 7,
        shadow_entries: 0,
        threshold: 0.9,
        min_entries: 30,
        reason: "7 live taken entries in observed sessions < 30 needed",
        excluded_non_rule_close: null,
      },
      read_point: false,
      read_point_reason: null,
      sessions: 1,
      planned_days: 60,
      unobserved_sessions: 0,
      divergent_weeks_per_arm: { B: 1, C: 0, D: 0, E: 0, F: 0, G: 0 },
      min_divergent_weeks: 8,
      hard_stop: false,
    },
    sample_eta: S3_SAMPLE_ETA,
    frozen_read: null,
    ...over,
  };
}

/** S4 (deferral study, D2): active after S3's read froze. Its progress carries only the
 *  registered fields (entries, legs per arm, weeks, the read point, pending B rows): the
 *  agreement, divergence and lost-share keys are null by design, never 0. */
export function s4Study(over: Partial<RuleStudy>): RuleStudy {
  return {
    study_id: "s4_extended_hours_entries",
    title: "S4: defer extended-hours BUYs to the next regular open",
    doc_path: "docs/experiments/s4_extended_hours_entries.md",
    status: "active",
    kind: "deferral",
    preregistered: {
      start_date: "2027-05-08",
      rebased_at: null,
      starts_at: "2027-05-08T04:00:00+00:00",
      arms: { A: 2.5, B: 2.5 },
      control_arm: "A",
      control_setting: "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
      planned_entries: 80,
      min_usable_pairs: 40,
      min_effect: 0.005,
      hard_stop_weeks: 40,
      min_shadow_agreement: 0.9,
      min_comparable_closes: 10,
      one_sided_alpha: 0.05,
      bootstrap_draws: 10000,
      bootstrap_seed: 20261127,
    },
    live_control_value: 2.5,
    entry_rules_check: null,
    paused: false,
    pause_reason: null,
    read_state: "collecting",
    read_state_detail: null,
    progress: {
      entries: 6,
      legs_per_arm: {
        A: { open: 3, closed: 3, row_lost: 0, total: 6 },
        B: { open: 3, closed: 1, row_lost: 0, total: 4 },
      },
      divergent_pairs_in_cohort: null,
      weeks_elapsed: 2.1,
      row_lost_share: null,
      shadow_agreement: null,
      read_point: false,
      read_point_reason: null,
      pending_b: 1,
      hard_stop: false,
    },
    sample_eta: null,
    frozen_read: null,
    ...over,
  };
}

/** S6 (sizing study, D2 S6): active behind S4 once S2's and S3's reads froze. Its progress
 *  carries only the registered fields (entries, legs per arm, the divergent count -- weights
 *  only --, weeks, the read point): the agreement and lost-share keys are null by design. */
export function s6Study(over: Partial<RuleStudy>): RuleStudy {
  return {
    study_id: "s6_sizing",
    title: "S6: Kelly lower-bound weight against the flat probe weight",
    doc_path: "docs/experiments/s6_sizing.md",
    status: "active",
    kind: "sizing",
    preregistered: {
      start_date: "2027-09-04",
      rebased_at: null,
      starts_at: "2027-09-04T04:00:00+00:00",
      arms: { A: 2.5, B: 2.5 },
      control_arm: "A",
      control_setting: "PAPER_PIPELINE_PROBE_WEIGHT",
      planned_entries: 100,
      min_divergent: 25,
      reference_equity: 100000,
      max_weight_ratio: 1.25,
      hard_stop_weeks: 26,
      min_shadow_agreement: 0.9,
      min_comparable_closes: 10,
      one_sided_alpha: 0.05,
      bootstrap_draws: 10000,
      bootstrap_seed: 20261127,
    },
    live_control_value: 0.01,
    entry_rules_check: null,
    paused: false,
    pause_reason: null,
    read_state: "collecting",
    read_state_detail: null,
    progress: {
      entries: 14,
      legs_per_arm: {
        A: { open: 9, closed: 5, row_lost: 0, total: 14 },
        B: { open: 9, closed: 5, row_lost: 0, total: 14 },
      },
      divergent_pairs_in_cohort: { B: 5 },
      weeks_elapsed: 1.4,
      row_lost_share: null,
      shadow_agreement: null,
      read_point: false,
      read_point_reason: null,
      hard_stop: false,
    },
    sample_eta: null,
    frozen_read: null,
    ...over,
  };
}

/** S5's registered exit rules (the definition's `exit_profiles`; the 20 is C's registered session count). */
const RS_S5_PROFILES: NonNullable<RuleStudyPreregistered["exit_profiles"]> = {
  A: { trailing: false, time_stop_sessions: null },
  B: { trailing: true, time_stop_sessions: null },
  C: { trailing: false, time_stop_sessions: 20 },
};

/** S5 (exit-rules study, D2 S5): active once S4's read froze and S2 had settled, beside S6. Every arm
 *  stops at k_act = 2.0, the live multiple the activation record saw (not the registration's 2.5).
 *  Its progress is the exit block (counts, divergent pairs, the guard disclosure, the agreement) plus
 *  the hard stop and k_act: no close reason, mark, wait or result before the read. */
export function s5Study(over: Partial<RuleStudy>): RuleStudy {
  return {
    study_id: "s5_exit_rules",
    title: "S5: trailing stop and time stop against the 2.5x ATR stop",
    doc_path: "docs/experiments/s5_exit_rules.md",
    status: "active",
    kind: "exit_rules",
    preregistered: {
      start_date: "2027-11-06",
      rebased_at: null,
      starts_at: "2027-11-06T04:00:00+00:00",
      arms: { A: 2, B: 2, C: 2 },
      control_arm: "A",
      control_setting: "PAPER_PIPELINE_ATR_STOP_MULTIPLE",
      exit_profiles: RS_S5_PROFILES,
      multiple_at_activation: true,
      activation_multiple: 2,
      planned_entries: 120,
      min_divergent: 25,
      hard_stop_weeks: 30,
      min_shadow_agreement: 0.9,
      min_comparable_closes: 10,
      one_sided_alpha: 0.025,
      bootstrap_draws: 10000,
      bootstrap_seed: 20261127,
    },
    live_control_value: 2,
    entry_rules_check: null,
    paused: false,
    pause_reason: null,
    read_state: "collecting",
    read_state_detail: null,
    progress: {
      entries: 34,
      legs_per_arm: {
        A: { open: 30, closed: 4, row_lost: 0, total: 34 },
        B: { open: 26, closed: 8, row_lost: 0, total: 34 },
        C: { open: 30, closed: 4, row_lost: 0, total: 34 },
      },
      // Honest: C has not diverged yet (no leg has reached its time stop).
      divergent_pairs_in_cohort: { B: 5, C: 0 },
      guard_blocked_per_arm: {
        A: { legs: 0, cohort: 0 },
        B: { legs: 0, cohort: 0, cohort_pairs: 0 },
        C: { legs: 0, cohort: 0, cohort_pairs: 0 },
      },
      weeks_elapsed: 3.1,
      row_lost_share: { A: 0, B: 0, C: 0 },
      shadow_agreement: {
        rate: null,
        matches: 4,
        comparable: 4,
        excluded_non_rule_close: 0,
        pending_today: 0,
        threshold: 0.9,
        min_comparable: 10,
        reason: "4 comparable closes < 10 needed",
      },
      read_point: false,
      read_point_reason: null,
      hard_stop: false,
      activation_multiple: 2,
    },
    sample_eta: null,
    frozen_read: null,
    ...over,
  };
}

const RS_DETAIL_WITHHELD =
  "Before the frozen read, an entry shows only how many of its legs are open, closed or lost, never which arm closed (pre-registration: no peeking).";

/** S2 before the read (as the API sends it): its arms are nested ATR stops off one entry, so the
 *  per-entry counts would say which arm stopped out and are withheld (null) with per_arm. */
function s2Entry(symbol: string, entry_ts: string | null = "2026-11-24T15:07:00+00:00"): RuleStudyEntryRow {
  return { symbol, entry_ts, arms_with_leg: ["A", "B", "C"], counts: null, per_arm: null };
}

const RS_DETAIL_S2_WITHHELD =
  "Before the frozen read, an entry shows only its symbol, entry time and that every arm has a leg. The arms are nested ATR stops off the same entry, so how many of an entry's legs are open or closed would show which of an entry's legs stopped out first, before the read; those counts stay withheld with every per-arm status (pre-registration: no peeking; progress shows only the registered aggregates).";

// S4/S6 arm rows as the registry's `arm_labels` describe them: one shared live exit rule, so the
// ATR multiple is null (never shown as the arm's value).
const RS_S4_ARMS: RuleStudyDetailResponse["arms"] = [
  { arm: "A", is_control: true, atr_stop_multiple: null, label: "enter at the extended-hours fill", entry_rules: null, differs_by: null },
  { arm: "B", is_control: false, atr_stop_multiple: null, label: "defer to the regular session", entry_rules: null,
    differs_by: "defer to the regular session (control: enter at the extended-hours fill)" },
];
const RS_S6_ARMS: RuleStudyDetailResponse["arms"] = [
  { arm: "A", is_control: true, atr_stop_multiple: null, label: "Kelly weight", entry_rules: null, differs_by: null },
  { arm: "B", is_control: false, atr_stop_multiple: null, label: "flat paper probe", entry_rules: null,
    differs_by: "flat paper probe (control: Kelly weight)" },
];

// S5 arm rows: labelled by rule, with the multiple k_act once active (real for every arm). Queued, the
// multiple is not known yet: null with the note naming today's live value, never the nominal 2.5.
const RS_S5_LABELS = { A: "fixed ATR stop", B: "fixed ATR stop + trailing stop", C: "fixed ATR stop + 20-session time stop" };
function rsS5Arms(k: number | null, note: string | null = null): RuleStudyDetailResponse["arms"] {
  return (["A", "B", "C"] as const).map((arm) => ({
    arm, is_control: arm === "A", atr_stop_multiple: k, label: RS_S5_LABELS[arm], entry_rules: null,
    differs_by: arm === "A" ? null : `${RS_S5_LABELS[arm]} (control: ${RS_S5_LABELS.A})`,
    ...(note ? { multiple_note: note } : {}),
  }));
}

/** An S5 entry before the read: every arm opens at once, so the arms are shown; the leg counts are
 *  withheld (a closed treatment leg beside an open control names a divergent pair). */
function s5Entry(symbol: string, entry_ts: string | null): RuleStudyEntryRow {
  return { symbol, entry_ts, arms_with_leg: ["A", "B", "C"], counts: null, per_arm: null };
}

/** An S4 entry before the read: symbol and time only. Which arms have a leg and the leg counts
 *  are withheld (null) -- B opens only when the BUY still stands, so they would show which
 *  deferrals the open cancelled. */
function s4Entry(symbol: string, entry_ts: string | null): RuleStudyEntryRow {
  return { symbol, entry_ts, arms_with_leg: null, counts: null, per_arm: null };
}

/** S4 activated by the queue (lab_s4_active), collecting, pre-freeze: every row withheld. */
const RS_DETAIL_S4_ACTIVE: RuleStudyDetailResponse = {
  generated_at: RS_GENERATED_AT,
  study_id: "s4_extended_hours_entries",
  error: null,
  title: "S4: defer extended-hours BUYs to the next regular open",
  kind: "deferral",
  status: "active",
  queue_entry: { ...rsQueueRow({ ...RS_Q_S4, state: "active", activated_at: "2027-05-07T22:15:00+00:00", start_date: "2027-05-08",
    controls_in_force: { ENTRY_DECISION_LOG_ENABLED: true, PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5 } }) },
  not_collecting_reason: null,
  arms_unavailable_reason: null,
  read_state: "collecting",
  per_arm_outcomes_visible: false,
  withheld_reason:
    "Before the frozen read, an entry shows only its symbol and entry time. Which arms have a leg and how many are open or closed would show which deferrals were cancelled at the open, so they stay withheld with every per-arm status (pre-registration: no peeking; progress shows only the registered counts).",
  withheld_fields: ["arms_with_leg", "counts", "per_arm"],
  arms: RS_S4_ARMS,
  entries: [
    s4Entry("CRAI", "2027-05-10T12:05:00+00:00"), s4Entry("NXST", "2027-05-11T20:35:00+00:00"),
    s4Entry("STX", "2027-05-12T12:20:00+00:00"), s4Entry("FIX", "2027-05-13T21:10:00+00:00"),
    s4Entry("PBF", "2027-05-17T12:02:00+00:00"),
    // A leg with no entry time (honest null) renders "unavailable", not a fake date.
    s4Entry("PK", null),
  ],
  entries_error: null,
  amendments: [{ title: "2026-11-28: collection built, activatable", date: "2026-11-28" }],
  amendments_error: null,
  doc_path: "docs/experiments/s4_extended_hours_entries.md",
  rebased_at: null,
  starts_at: "2027-05-08T04:00:00+00:00",
  excluded_before_start: 0,
};

/** S5 activated (lab_s5_active), collecting, pre-freeze: counts and per-arm status withheld. */
const RS_DETAIL_S5_ACTIVE: RuleStudyDetailResponse = {
  generated_at: RS_GENERATED_AT,
  study_id: "s5_exit_rules",
  error: null,
  title: "S5: trailing stop and time stop against the 2.5x ATR stop",
  kind: "exit_rules",
  status: "active",
  queue_entry: { ...rsQueueRow({ ...RS_Q_S5, state: "active", activated_at: "2027-11-05T23:15:00+00:00", start_date: "2027-11-06",
    controls_in_force: { PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2, PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED: true,
      RULE_STUDY_MAX_UNIVERSE_SYMBOLS: 400, PAPER_PIPELINE_TRAILING_STOP_ENABLED: null, PAPER_PIPELINE_TIME_STOP_SESSIONS: null } }) },
  not_collecting_reason: null,
  arms_unavailable_reason: null,
  read_state: "collecting",
  per_arm_outcomes_visible: false,
  withheld_reason:
    "Before the frozen read, an entry shows only its symbol, entry time and that every arm has a leg. A trailing or time stop can only close a leg at or before the control's exit, so how many of an entry's legs are open or closed would show which entries diverged and how, before the read; those counts stay withheld with every per-arm status (pre-registration: no peeking; progress shows only the registered per-arm counts and divergent totals).",
  withheld_fields: ["counts", "per_arm"],
  arms: rsS5Arms(2),
  entries: [
    s5Entry("CRAI", "2027-11-08T15:05:00+00:00"), s5Entry("NXST", "2027-11-09T21:35:00+00:00"),
    s5Entry("STX", "2027-11-10T15:20:00+00:00"), s5Entry("FIX", "2027-11-11T13:10:00+00:00"),
    // A leg with no entry time (honest null) renders "unavailable", not a fake date.
    s5Entry("PK", null),
  ],
  entries_error: null,
  amendments: [{ title: "2026-11-29: collection and read built, activatable", date: "2026-11-29" }],
  amendments_error: null,
  doc_path: "docs/experiments/s5_exit_rules.md",
  rebased_at: null,
  starts_at: "2027-11-06T04:00:00+00:00",
  excluded_before_start: 0,
};

/** S6 activated (lab_s5_active), collecting, pre-freeze: counts shown (both legs are one shared
 *  leg), per-arm status withheld; its weights are never in this payload. */
const RS_DETAIL_S6_ACTIVE: RuleStudyDetailResponse = {
  ...RS_DETAIL_S5_ACTIVE,
  study_id: "s6_sizing",
  title: "S6: Kelly lower-bound weight against the flat probe weight",
  kind: "sizing",
  queue_entry: { ...rsQueueRow({ ...RS_Q_S6, state: "active", activated_at: "2027-09-03T22:15:00+00:00", start_date: "2027-09-04" }) },
  withheld_reason:
    "Before the frozen read, an entry shows only how many of its legs are open, closed or lost, never which arm closed. Both arms are the same leg at different weights; the weights and each entry's divergence stay out until the read (pre-registration: no peeking; progress shows only the divergent count).",
  withheld_fields: ["per_arm"],
  arms: RS_S6_ARMS,
  entries: [
    { symbol: "CRAI", entry_ts: "2027-09-07T15:05:00+00:00", arms_with_leg: ["A", "B"], counts: { open: 2, closed: 0, row_lost: 0 }, per_arm: null },
    { symbol: "NXST", entry_ts: "2027-09-08T15:35:00+00:00", arms_with_leg: ["A", "B"], counts: { open: 0, closed: 2, row_lost: 0 }, per_arm: null },
  ],
  amendments: [{ title: "2026-11-28: collection built, activatable", date: "2026-11-28" }],
  doc_path: "docs/experiments/s6_sizing.md",
  starts_at: "2027-09-04T04:00:00+00:00",
};

/** A queue entry that is not collecting: no legs exist, so `entries` is null (never []) and
 *  there is no read state; its registered arms and doc are real. */
function rsQueuedDetail(over: Partial<RuleStudyDetailResponse> & Pick<RuleStudyDetailResponse, "study_id">): RuleStudyDetailResponse {
  return {
    generated_at: RS_GENERATED_AT,
    error: null,
    title: null,
    kind: null,
    status: "queued",
    queue_entry: null,
    not_collecting_reason: null,
    arms_unavailable_reason: null,
    read_state: null,
    per_arm_outcomes_visible: false,
    withheld_reason: null,
    withheld_fields: [],
    arms: [],
    entries: null,
    entries_error: null,
    amendments: [],
    amendments_error: null,
    doc_path: null,
    rebased_at: null,
    starts_at: null,
    excluded_before_start: null,
    ...over,
  };
}

/** S4 while due but not yet activated (the default `lab` mock: S2 and S3 hold two of five slots). */
const RS_DETAIL_S4_QUEUED = rsQueuedDetail({
  study_id: "s4_extended_hours_entries", title: RS_Q_S4.title, kind: "deferral", doc_path: RS_Q_S4.doc_path,
  queue_entry: rsQueueRow({ ...RS_Q_S4, state: "due" }),
  not_collecting_reason: "Queued at position 1: not collecting. No shadow legs exist until the daily rule-evidence run activates it.",
  arms: RS_S4_ARMS,
});

export const MOCK_RULE_STUDY_DETAIL: Record<string, RuleStudyDetailResponse> = {
  /** Activated (lab_s4_active), collecting, pre-freeze: rows withheld. */
  s4_extended_hours_entries: RS_DETAIL_S4_ACTIVE,
  /** Due, not yet active (the next daily queue run activates it): its registered arms, null entries. */
  s6_sizing: rsQueuedDetail({
    study_id: "s6_sizing", title: RS_Q_S6.title, kind: "sizing", doc_path: RS_Q_S6.doc_path,
    queue_entry: rsQueueRow({ ...RS_Q_S6, state: "due" }),
    not_collecting_reason: "Queued at position 2: not collecting. No shadow legs exist until the daily rule-evidence run activates it.",
    arms: RS_S6_ARMS,
  }),
  /** Due, not yet active (the default `lab` mock): its registered arms, the multiple not known until
   *  activation (null + a note naming today's live value), null entries. */
  s5_exit_rules: rsQueuedDetail({
    study_id: "s5_exit_rules", title: RS_Q_S5.title, kind: "exit_rules", doc_path: RS_Q_S5.doc_path,
    queue_entry: rsQueueRow({ ...RS_Q_S5, state: "due" }),
    not_collecting_reason: "Queued at position 3: not collecting. No shadow legs exist until the daily rule-evidence run activates it.",
    arms: rsS5Arms(null, "the live PAPER_PIPELINE_ATR_STOP_MULTIPLE at activation (now 2.5)"),
  }),
  s2_atr_stop: {
    generated_at: RS_GENERATED_AT,
    study_id: "s2_atr_stop",
    error: null,
    read_state: "collecting",
    per_arm_outcomes_visible: false,
    withheld_reason: RS_DETAIL_S2_WITHHELD,
    withheld_fields: ["counts", "per_arm"],
    arms: [
      { arm: "A", is_control: true, atr_stop_multiple: 2.5, entry_rules: null, differs_by: null },
      { arm: "B", is_control: false, atr_stop_multiple: 2.0, entry_rules: null, differs_by: "ATR stop 2.0× (control 2.5×)" },
      { arm: "C", is_control: false, atr_stop_multiple: 3.5, entry_rules: null, differs_by: "ATR stop 3.5× (control 2.5×)" },
    ],
    entries: [
      s2Entry("CRAI"), s2Entry("NXST"), s2Entry("STX"), s2Entry("FIX"), s2Entry("PBF"), s2Entry("PK"),
      // A leg with no entry time (honest null) renders "unavailable", not a fake date.
      s2Entry("WMT", null),
    ],
    entries_error: null,
    amendments: [],
    amendments_error: null,
    doc_path: "docs/experiments/s2_atr_stop.md",
    rebased_at: null,
    starts_at: "2026-11-24T05:00:00+00:00",
    excluded_before_start: 0,
  },
  s3_entry_rules: {
    generated_at: RS_GENERATED_AT,
    study_id: "s3_entry_rules",
    error: null,
    read_state: "collecting",
    per_arm_outcomes_visible: false,
    withheld_reason: RS_DETAIL_WITHHELD,
    arms: [
      { arm: "A", is_control: true, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: null, regime_size_floor: 0.25, regime_veto: false, earnings_blackout_days: null }, differs_by: null },
      { arm: "B", is_control: false, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: null, max_positions_per_sector: 2, max_runup_20d: null, regime_size_floor: 0.25, regime_veto: false, earnings_blackout_days: null }, differs_by: "sector cap 2 (control off)" },
      { arm: "C", is_control: false, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: 0.1, regime_size_floor: 0.25, regime_veto: false, earnings_blackout_days: null }, differs_by: "run-up cap 0.1 (control off)" },
      { arm: "D", is_control: false, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: null, regime_size_floor: 0.5, regime_veto: false, earnings_blackout_days: null }, differs_by: "regime floor 0.5 (control 0.25)" },
      { arm: "E", is_control: false, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: null, regime_size_floor: 1, regime_veto: false, earnings_blackout_days: null }, differs_by: "regime floor 1.0 (control 0.25)" },
      { arm: "F", is_control: false, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: null, regime_size_floor: 0.25, regime_veto: true, earnings_blackout_days: null }, differs_by: "regime veto on (control off)" },
      { arm: "G", is_control: false, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: 3, max_positions_per_sector: null, max_runup_20d: null, regime_size_floor: 0.25, regime_veto: false, earnings_blackout_days: null }, differs_by: "daily cap 3 (control off)" },
      { arm: "H", is_control: false, atr_stop_multiple: 2.5, entry_rules: { max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: null, regime_size_floor: 0.25, regime_veto: false, earnings_blackout_days: 5 }, differs_by: "earnings blackout days 5 (control off)" },
    ],
    // Honest degraded branch: the shadow ledger could not be read.
    entries: null,
    entries_error: "shadow legs unreadable: OperationalError: database is locked",
    amendments: [
      { title: "2026-11-24, before the start (no leg had opened)", date: "2026-11-24" },
      { title: "2026-11-24, amendment 4: the start moves to 2026-11-24 (operator; before any leg opened)", date: "2026-11-24" },
      { title: "Amendment with no date in its title", date: null },
    ],
    amendments_error: null,
    doc_path: "docs/experiments/s3_entry_rules.md",
    rebased_at: S3_MOCK_REBASED_AT,
    starts_at: S3_MOCK_REBASED_AT,
    // The shadow ledger is unreadable in this branch, so nothing could be counted.
    excluded_before_start: null,
  },
};

export const MOCK_RULE_STUDY_DETAIL_S4_QUEUED = RS_DETAIL_S4_QUEUED;
/** The activated S5 / S6 details of `lab_s5_active` (the default details have them queued). */
export const MOCK_RULE_STUDY_DETAIL_S5_ACTIVE = RS_DETAIL_S5_ACTIVE;
export const MOCK_RULE_STUDY_DETAIL_S6_ACTIVE = RS_DETAIL_S6_ACTIVE;
/** A queue entry with no registered definition (an older registry): no arms at all (never invented). */
export const MOCK_RULE_STUDY_DETAIL_NO_DEFINITION = rsQueuedDetail({
  study_id: "s5_exit_rules", title: RS_Q_S5.title, doc_path: RS_Q_S5.doc_path,
  queue_entry: rsQueueRow({ ...RS_Q_S5, reason: "queued_behind:s6_sizing; collection_not_built",
    reasons: ["queued_behind:s6_sizing", "collection_not_built"] }),
  not_collecting_reason: "Queued at position 3: not collecting. No shadow legs exist until the daily rule-evidence run activates it.",
  arms_unavailable_reason: "collection_not_built: the study has no registered definition yet",
});

// Rule Tests mock scenario (localStorage):
//   localStorage.setItem("stockpy.mock.rule_studies_s4_active", "1")  // S2 + S4 (activated) cards; S6 queued
//   localStorage.removeItem("stockpy.mock.rule_studies_s4_active")   // back to S2 + S3, S4 queued
//   localStorage.setItem("stockpy.mock.rule_studies_s5_active", "1")  // S6 + S5 (activated) cards
const RULE_STUDIES_S4_ACTIVE_KEY = "stockpy.mock.rule_studies_s4_active";
const RULE_STUDIES_S5_ACTIVE_KEY = "stockpy.mock.rule_studies_s5_active";
function mockRuleStudiesS4Active(): boolean {
  try {
    return localStorage.getItem(RULE_STUDIES_S4_ACTIVE_KEY) === "1";
  } catch {
    return false;
  }
}
function mockRuleStudiesS5Active(): boolean {
  try {
    return localStorage.getItem(RULE_STUDIES_S5_ACTIVE_KEY) === "1";
  } catch {
    return false;
  }
}

export const MOCK_RULE_STUDY_PROMOTIONS: Record<"empty" | "history" | "error", RuleStudyPromotionsResponse> = {
  empty: {
    generated_at: RS_GENERATED_AT, error: null, auto_adopt_enabled: true, rollback_writes_enabled: true,
    rows: [], adoptions: 0, cumulative_false_adoption_bound: 0,
    bound_note: "Σα over every adoption so far, capped at 1 (README adoption ledger): the bound holds whether or not the studies' samples are independent; 0 while nothing has been adopted.",
  },
  history: {
    generated_at: RS_GENERATED_AT, error: null, auto_adopt_enabled: true, rollback_writes_enabled: true,
    rows: [
      { id: 2, study_id: "s3_entry_rules", arm: null, key: null, value_before: null, value_after: null, status: "refused",
        reason: "sleeve read disagrees with the shadow read", actor: "rule_study_promotion:s3_entry_rules:B",
        status_since: "2027-02-20T21:00:00+00:00", created_at: "2027-02-20T21:00:00+00:00", updated_at: "2027-02-20T21:00:00+00:00" },
      { id: 1, study_id: "s2_atr_stop", arm: "C", key: "PAPER_PIPELINE_ATR_STOP_MULTIPLE", value_before: 2.5, value_after: 3.5,
        status: "applied", reason: "applied: frozen ADOPT", actor: "rule_study_promotion:s2_atr_stop:C",
        status_since: "2027-03-02T21:00:00+00:00", created_at: "2027-03-02T21:00:00+00:00", updated_at: "2027-03-02T21:00:00+00:00" },
    ],
    adoptions: 1, cumulative_false_adoption_bound: 0.025,
    bound_note: "Σα over every adoption so far, capped at 1 (README adoption ledger): the bound holds whether or not the studies' samples are independent; 0 while nothing has been adopted.",
  },
  error: {
    generated_at: RS_GENERATED_AT, error: "promotion audit unreadable: OperationalError: no such column",
    auto_adopt_enabled: null, rollback_writes_enabled: null, rows: [], adoptions: null,
    cumulative_false_adoption_bound: null, bound_note: null,
  },
};

export const MOCK_RULE_STUDIES = {
  /** Early state: agreement unavailable (fewer than the minimum comparable closes). */
  collecting: ruleStudiesPayload([s2Study({})]),
  /** The Rule Tests screen's default: S2 (exit) beside S3 (entry). */
  lab: ruleStudiesPayload([s2Study({}), s3Study({})]),
  /** After S3's read froze: S4 (deferral) active beside S2; S3's card stays (frozen). */
  lab_s4_active: {
    ...ruleStudiesPayload([s2Study({}), s4Study({})]),
    queue: [
      rsQueueRow({ ...RS_Q_S4, state: "active", activated_at: "2027-05-07T22:15:00+00:00", start_date: "2027-05-08",
        controls_in_force: { ENTRY_DECISION_LOG_ENABLED: true, PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5 } }),
      rsQueueRow({ ...RS_Q_S6, state: "due" }),
      rsQueueRow({ ...RS_Q_S5, state: "due" }),
    ],
    slots: { max: 5, held: 2, over_cap: false, holders: [
      { study_id: "s2_atr_stop", why: "collecting (no_frozen_read)" },
      { study_id: "s4_extended_hours_entries", why: "collecting (no_frozen_read)" },
    ] },
  },
  /** After S2's and S3's reads froze: S4 and S6 (sizing) active; S5 is due (it no longer waits for S2). */
  lab_s6_active: {
    ...ruleStudiesPayload([s4Study({}), s6Study({})]),
    queue: [
      rsQueueRow({ ...RS_Q_S4, state: "active", activated_at: "2027-05-07T22:15:00+00:00", start_date: "2027-05-08",
        controls_in_force: { ENTRY_DECISION_LOG_ENABLED: true, PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5 } }),
      rsQueueRow({ ...RS_Q_S6, state: "active", activated_at: "2027-09-03T22:15:00+00:00", start_date: "2027-09-04",
        controls_in_force: { ENTRY_DECISION_LOG_ENABLED: true, KELLY_SAMPLE_START_DATE: null,
          PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5, PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY: true,
          PAPER_PIPELINE_PROBE_WEIGHT: 0.01 } }),
      rsQueueRow({ ...RS_Q_S5, state: "due" }),
    ],
    slots: { max: 5, held: 2, over_cap: false, holders: [
      { study_id: "s4_extended_hours_entries", why: "collecting (no_frozen_read)" },
      { study_id: "s6_sizing", why: "collecting (no_frozen_read)" },
    ] },
  },
  /** After S4's read froze (S2 settled, nothing to adopt): S6 and S5 (exit rules, at k_act 2.0) active. */
  lab_s5_active: {
    ...ruleStudiesPayload([s6Study({}), s5Study({})]),
    queue: [
      rsQueueRow({ ...RS_Q_S4, state: "active", activated_at: "2027-05-07T22:15:00+00:00", start_date: "2027-05-08",
        controls_in_force: { ENTRY_DECISION_LOG_ENABLED: true, PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5 } }),
      rsQueueRow({ ...RS_Q_S6, state: "active", activated_at: "2027-09-03T22:15:00+00:00", start_date: "2027-09-04",
        controls_in_force: { ENTRY_DECISION_LOG_ENABLED: true, KELLY_SAMPLE_START_DATE: null,
          PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5, PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY: true,
          PAPER_PIPELINE_PROBE_WEIGHT: 0.01 } }),
      rsQueueRow({ ...RS_Q_S5, state: "active", activated_at: "2027-11-05T23:15:00+00:00", start_date: "2027-11-06",
        controls_in_force: { PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2, PAPER_EXT_STOP_EXIT_OLD_QUOTE_ENABLED: true,
          RULE_STUDY_MAX_UNIVERSE_SYMBOLS: 400, PAPER_PIPELINE_TRAILING_STOP_ENABLED: null,
          PAPER_PIPELINE_TIME_STOP_SESSIONS: null } }),
    ],
    slots: { max: 5, held: 2, over_cap: false, holders: [
      { study_id: "s6_sizing", why: "collecting (no_frozen_read)" },
      { study_id: "s5_exit_rules", why: "collecting (no_frozen_read)" },
    ] },
  },
  /** S3 paused: the live sector cap is 2 while arm A (the no-caps control) has it off. */
  lab_sector_cap_differs: ruleStudiesPayload([
    s2Study({}),
    s3Study({
      paused: true,
      pause_reason: "entry_control_changed:PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=2 != arm A off",
      entry_rules_check: [
        { rule: "max_new_entries_per_day", label: "Daily entry cap", setting: "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", live: null, live_readable: true, control: null, matches: true },
        { rule: "max_positions_per_sector", label: "Sector cap", setting: "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", live: 2, live_readable: true, control: null, matches: false },
        { rule: "max_runup_20d", label: "20-day run-up cap", setting: "PAPER_PIPELINE_MAX_RUNUP_20D", live: null, live_readable: false, control: null, matches: null },
        { rule: "regime_size_floor", label: "Regime size floor", setting: "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", live: 0.25, live_readable: true, control: 0.25, matches: true },
        { rule: "earnings_blackout_days", label: "Earnings blackout", setting: "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", live: null, live_readable: true, control: null, matches: true },
        { rule: "regime_veto", label: "Regime veto", setting: "PAPER_PIPELINE_REGIME_VETO_ENABLED", live: false, live_readable: true, control: false, matches: true },
      ],
    }),
  ]),
  /** Live setting 3.0 != arm A 2.5: no new legs open. */
  paused: ruleStudiesPayload([
    s2Study({
      live_control_value: 3.0,
      paused: true,
      // The backend's real reason string (execution/rule_studies.py), not the bare prefix.
      pause_reason: "control_setting_changed:PAPER_PIPELINE_ATR_STOP_MULTIPLE=3.0 != arm A 2.5",
    }),
  ]),
  /** The live setting cannot be read: fails closed (paused), and the value is null, never 0. */
  paused_unreadable: ruleStudiesPayload([
    s2Study({ live_control_value: null, paused: true, pause_reason: "control_setting_unavailable" }),
  ]),
  /** Read point reached, nothing frozen yet: NO results are shown. */
  read_point_reached_unfrozen: ruleStudiesPayload([
    s2Study({
      read_state: "read_point_reached_unfrozen",
      read_state_detail:
        "read point reached (planned entries and divergent pairs reached); not frozen yet: the daily report freezes it (launchd com.investyo.daily-rule-evidence, or python scripts/rule_study_report.py). No results are shown until then.",
      progress: RS_READ_POINT_PROGRESS,
    }),
  ]),
  /** Frozen: arm B ADOPT, arm C KEEP with an unavailable lower bound and an inference note. */
  frozen: ruleStudiesPayload([
    s2Study({
      read_state: "frozen",
      read_state_detail: `frozen read of 2027-03-04 ET (${RS_FROZEN_PATH})`,
      progress: RS_READ_POINT_PROGRESS,
      frozen_read: {
        study_id: "s2_atr_stop",
        start_date: "2026-11-24",
        today_et: "2027-03-04",
        read_point: true,
        read_point_reason: "planned entries and divergent pairs reached",
        recommended_arm: "B",
        results: {
          B: {
            multiple: 2.0,
            pairs: 98,
            dropped: { row_lost: 1, unpriced: 1, missing_leg: 0 },
            divergent: 31,
            marked_to_market: 2,
            mean_d: 0.0042,
            lower_bound: 0.0011,
            lower_bound_level: 0.975,
            clusters: 14,
            inference_note: null,
            p5_arm: -0.061,
            p5_control: -0.074,
            tail_no_worse: true,
            exploratory: { mean_holding_days_arm: 6.1, mean_holding_days_control: 7.4, net_per_capital_day_arm: 0.0007 },
            row_lost_warning: false,
            verdict: "ADOPT",
            verdict_reason: "lower bound > 0 and 5th-percentile trade no worse than control",
          },
          C: {
            multiple: 3.5,
            pairs: 99,
            dropped: { row_lost: 0, unpriced: 1, missing_leg: 0 },
            divergent: 27,
            marked_to_market: 3,
            mean_d: -0.0009,
            lower_bound: null,
            lower_bound_level: 0.975,
            clusters: 14,
            inference_note: "degenerate spread across week clusters: lower bound unavailable",
            p5_arm: -0.088,
            p5_control: -0.074,
            tail_no_worse: false,
            // Unmeasurable exploratory members are null, never 0.
            exploratory: { mean_holding_days_arm: 8.9, mean_holding_days_control: 7.4, net_per_capital_day_arm: null },
            row_lost_warning: false,
            verdict: "KEEP",
            verdict_reason:
              "inference unavailable (degenerate spread across week clusters: lower bound unavailable); cannot adopt, keep the control value",
          },
        },
      },
    }),
  ]),
  /** Read point reached but the read cannot be frozen yet (agreement below threshold): no results. */
  read_pending: ruleStudiesPayload([
    s2Study({
      read_state: "read_pending",
      read_state_detail:
        "read point reached (planned entries and divergent pairs reached) but the read cannot be frozen yet: shadow agreement unavailable: agreement 86.0% < 90% needed. Once it can, the daily report freezes it (launchd com.investyo.daily-rule-evidence, or python scripts/rule_study_report.py). No results are shown until then.",
      progress: {
        ...RS_READ_POINT_PROGRESS,
        shadow_agreement: {
          ...RS_READ_POINT_PROGRESS.shadow_agreement!,
          rate: 0.86,
          matches: 43,
          reason: "agreement 86.0% < 90% needed",
        },
      },
    }),
  ]),
  /** A frozen file exists but is not a valid read for this study: no results, never a partial verdict. */
  frozen_unreadable: ruleStudiesPayload([
    s2Study({
      read_state: "frozen_unreadable",
      read_state_detail: `frozen read unreadable (${RS_FROZEN_PATH}: ValueError: no per-arm results in the frozen read); no results shown`,
      progress: RS_READ_POINT_PROGRESS,
    }),
  ]),
  /** Only the real main_pipeline closes are unreadable: legs are real, agreement rate AND counts are null. */
  closes_unavailable: ruleStudiesPayload([
    s2Study({
      read_state: "data_unavailable",
      read_state_detail: "real main_pipeline closes unreadable",
      progress: {
        ...s2Study({}).progress!,
        shadow_agreement: {
          rate: null,
          matches: null,
          comparable: null,
          excluded_non_rule_close: null,
          pending_today: null,
          threshold: 0.9,
          min_comparable: 10,
          reason: "real main_pipeline closes unreadable",
        },
      },
    }),
  ]),
  /** The legs store is unreadable: leg-derived progress is null, never 0. */
  data_unavailable: ruleStudiesPayload([
    s2Study({
      read_state: "data_unavailable",
      read_state_detail: "shadow legs unreadable: OperationalError: database is locked",
      progress: {
        entries: null,
        legs_per_arm: null,
        divergent_pairs_in_cohort: null,
        weeks_elapsed: 0.4, // date-derived: still known when the legs are unreadable
        row_lost_share: null,
        shadow_agreement: null,
        read_point: null,
        read_point_reason: null,
      },
    }),
  ]),
  /** One study's read failed outright: no parameters, no progress. */
  study_read_failed: ruleStudiesPayload([
    s2Study({
      preregistered: null,
      live_control_value: null,
      paused: null,
      pause_reason: null,
      read_state: "data_unavailable",
      read_state_detail: "study read failed: KeyError: 'A'",
      progress: null,
    }),
  ]),
  /** A study kind this panel has no dedicated view for (e.g. a future entry-rule study). */
  entry_kind: ruleStudiesPayload([
    s2Study({
      study_id: "s3_entry_rules",
      title: "S3: entry rules (six arms)",
      doc_path: "docs/experiments/s3_entry_rules.md",
      kind: "entry",
      preregistered: { ...S2_PREREG, arms: { A: 2.5, B: 2.5, C: 2.5, D: 2.5, E: 2.5, F: 2.5 } },
    }),
  ]),
  /** Top-level read failure: no studies. */
  error: ruleStudiesPayload([], "rule studies unavailable: ImportError: No module named 'pilots.rule_studies'"),
} satisfies Record<string, RuleStudiesResponse>;

function edCounts(rows: number, dates: number, symbols: number, over: Partial<EntryDecisionGroup["treated"]> = {}) {
  return {
    rows,
    distinct_dates: dates,
    distinct_symbols: symbols,
    resolved_rows: Math.max(0, rows - Math.ceil(rows * 0.3)),
    resolved_dates: Math.max(0, dates - 2),
    unresolved_pending: Math.ceil(rows * 0.3),
    unresolved_no_bars: 0,
    not_a_session: 0,
    rows_past_window: Math.floor(rows * 0.4),
    no_bars_share: 0,
    ...over,
  };
}

function edCmp(over: Partial<EntryDecisionComparison> = {}): EntryDecisionComparison {
  return {
    n_treated: 22,
    n_control: 61,
    mean_treated: 0.004,
    mean_control: 0.011,
    diff: -0.007,
    se: 0.0061,
    t: -1.15,
    p: 0.26,
    df: 11,
    se_method: "two_way_cr1",
    n_time_clusters: 12,
    n_symbols: 15,
    n_raw_treated: 41,
    n_raw_control: 118,
    n_thinned_treated: 22,
    n_thinned_control: 61,
    thinned_dates_treated: 12,
    thinned_dates_control: 12,
    treated_summary: { mean: 0.004, median: 0.003 },
    control_summary: { mean: 0.011, median: 0.009 },
    ...over,
  };
}

const ED_NULL_CMP = edCmp({
  n_treated: 0,
  n_control: 40,
  mean_treated: null,
  mean_control: 0.011,
  diff: null,
  se: null,
  t: null,
  p: null,
  df: null,
  se_method: null,
  n_time_clusters: 9,
  n_symbols: 11,
  n_raw_treated: 3,
  n_raw_control: 118,
  n_thinned_treated: 0,
  n_thinned_control: 40,
  thinned_dates_treated: 0,
  thinned_dates_control: 9,
  treated_summary: { mean: null, median: null },
  control_summary: { mean: 0.011, median: 0.009 },
});

const ED_S1_REGISTERED = {
  s1: {
    reason: "runup_20d_above_max",
    rule_column: "rule_runup",
    horizon: 10,
    min_dates: 40,
    min_rows: 100,
    max_no_bars_share: 0.1,
    doc: "docs/experiments/s1_runup_cap.md",
  },
};

/** As served today: the operator retired S1. The gate-met fixture keeps the plain study. */
const ED_S1_RETIRED = {
  s1: {
    ...ED_S1_REGISTERED.s1,
    retired_on: "2026-11-27",
    retired_reason: "the run-up cap has been off since 2026-11-25, so nothing is withheld by it any more; study S3's arm C tests putting it back",
  },
};

const ED_LABEL = "DESCRIPTIVE ONLY: not a causal estimate; forward returns ignore stops and exits.";
const ED_HEADER = `EXPLORATORY: every reason and rule verdict, no multiplicity correction. ${ED_LABEL}`;

function edHorizons(cmp: EntryDecisionComparison): EntryDecisionGroup["by_horizon"] {
  return {
    "5": { pooled: edCmp({ ...cmp, diff: cmp.diff == null ? null : cmp.diff * 0.6, se: cmp.se == null ? null : cmp.se * 0.8 }) },
    "10": { pooled: cmp },
    "20": { pooled: edCmp({ ...cmp, diff: cmp.diff == null ? null : cmp.diff * 1.5, se: cmp.se == null ? null : cmp.se * 1.4 }) },
  };
}

const ED_S1_WITHHELD_TEXT =
  "S1 hypothesis: difference, SE and p withheld until the planned n (docs/experiments/s1_runup_cap.md; see --study s1)";

/** Early state: S1 gate not met (withheld), outcomes never filled, one exploratory group with a null difference. */
const ED_WITHHELD: EntryDecisionsResponse = {
  generated_at: RS_GENERATED_AT,
  error: null,
  label: ED_LABEL,
  raw_rows: 214,
  horizons: [5, 10, 20],
  calendar: "spy_sessions",
  collapsed_rows: 159,
  distinct_dates: 12,
  distinct_symbols: 15,
  taken_rows: 118,
  reason_counts: { taken: 118, runup_20d_above_max: 26, earnings_blackout: 12, cooldown: 3 },
  exploratory_header: ED_HEADER,
  groups: [
    {
      name: "reason=runup_20d_above_max",
      treated: edCounts(26, 9, 11),
      control: edCounts(118, 12, 15),
      withheld: ED_S1_WITHHELD_TEXT,
    },
    {
      name: "reason=earnings_blackout",
      treated: edCounts(12, 7, 8),
      control: edCounts(118, 12, 15),
      by_horizon: edHorizons(edCmp()),
    },
    {
      name: "reason=cooldown",
      treated: edCounts(3, 2, 3),
      control: edCounts(118, 12, 15),
      by_horizon: edHorizons(ED_NULL_CMP),
    },
    {
      name: "rule_runup: would withhold vs pass",
      treated: edCounts(26, 9, 11),
      control: edCounts(133, 12, 15),
      withheld: ED_S1_WITHHELD_TEXT,
    },
  ],
  study: {
    study: "s1",
    horizon: 10,
    floor_met: false,
    gate_met: false,
    gate_failures: [
      "skipped: thinned n below the planned floor",
      "taken: thinned n below the planned floor",
      "skipped: no_bars share unmeasured (no rows past the 20-session + grace window)",
    ],
    floor: {
      min_dates_each: 40,
      min_rows_each: 100,
      applies_to: "thinned rows with the return resolved",
      max_no_bars_share: 0.1,
    },
    skipped: edCounts(26, 9, 11, { thinned_rows: 14, thinned_dates: 6, no_bars_share: null, rows_past_window: 0 }),
    taken: edCounts(118, 12, 15, { thinned_rows: 61, thinned_dates: 12, no_bars_share: null, rows_past_window: 0 }),
    // Honest: the skipped group has too few resolved rows in the window to project (ETA unavailable);
    // the taken group projects 39 more rows at 40 per 28 days = 28 days.
    sample_eta: {
      unit: "thinned rows",
      planned_n_field: "min_rows",
      window_days: 28,
      min_entries: 5,
      lag_days: 15,
      lag_note: "rows count once their 10-session return resolves, so the rate window ends 15 days before today (calendar-day approximation)",
      note: "Counts and arrival rate only. No difference, SE or p-value is shown before the planned n (docs/experiments/README.md, Rules).",
      groups: {
        skipped: {
          ...etaRow({
            unit: "thinned rows", n: 14, planned_n: 100, progress: 0.14, reached: false,
            window_days: 28, window_start: "2026-10-13", window_end: "2026-11-09", window_entries: 3, rate_per_week: 0.75,
            eta_unavailable_reason: "too few thinned rows to project a date: 3 in the last 28 days, fewer than 5",
            is_control: false,
          }),
          dates_n: 6, dates_planned: 40, dates_progress: 0.15,
        },
        taken: {
          ...etaRow({
            unit: "thinned rows", n: 61, planned_n: 100, progress: 0.61, reached: false,
            window_days: 28, window_start: "2026-10-13", window_end: "2026-11-09", window_entries: 40, rate_per_week: 10,
            eta_date: "2026-12-22", is_control: true,
          }),
          dates_n: 12, dates_planned: 40, dates_progress: 0.3,
        },
      },
    },
  },
  fill_freshness: { last_filled_at: null, pending_rows: 159, no_bars_rows: 0, filled_rows: 0 },
  registered_studies: ED_S1_RETIRED,
};

/** Kelly sample pace fixtures (sizing/kelly_pace.py shapes): projected, reached, unavailable. */
const KELLY_PACE_BASIS =
  "transactions `trades` ledger (what production Kelly reads), allowlisted model strategies, no option " +
  "contracts or EXCLUDED_TRADES, entered on/after KELLY_SAMPLE_START_DATE, rows with unusable prices dropped; " +
  "pace = qualifying closes (by exit time) per week over the trailing window; straight-line projection";
export const MOCK_KELLY_PACE: Record<"projected" | "reached" | "unavailable", KellyPace> = {
  unavailable: {
    status: "unavailable",
    reason: "only 1.1 weeks of data in the window (projection needs >= 2)",
    kelly_min_trades: 30, kelly_sample_start_date: "2026-11-17", n_sample: 4, trades_needed: 26,
    window_weeks: 4, window_start: "2026-11-17T00:00:00+00:00", window_end: "2026-11-25T12:00:00+00:00",
    observed_weeks: 1.143, n_closed_in_window: 4, n_exit_unknown: 0, trades_per_week: 3.5,
    projected_date: null, basis: KELLY_PACE_BASIS,
  },
  projected: {
    status: "projected",
    reason: "18 more trades at 3.00/week (straight line from the last 4.0 weeks)",
    kelly_min_trades: 30, kelly_sample_start_date: "2026-11-17", n_sample: 12, trades_needed: 18,
    window_weeks: 4, window_start: "2026-11-21T12:00:00+00:00", window_end: "2026-12-19T12:00:00+00:00",
    observed_weeks: 4, n_closed_in_window: 12, n_exit_unknown: 0, trades_per_week: 3,
    projected_date: "2027-01-30", basis: KELLY_PACE_BASIS,
  },
  reached: {
    status: "reached",
    reason: "the sample already holds 31 >= 30 trades",
    kelly_min_trades: 30, kelly_sample_start_date: "2026-11-17", n_sample: 31, trades_needed: 0,
    window_weeks: 4, window_start: "2026-12-30T12:00:00+00:00", window_end: "2027-01-27T12:00:00+00:00",
    observed_weeks: 4, n_closed_in_window: 13, n_exit_unknown: 0, trades_per_week: 3.25,
    projected_date: null, basis: KELLY_PACE_BASIS,
  },
};

export const MOCK_ENTRY_DECISIONS = {
  withheld: ED_WITHHELD,
  /** Gate met: the pooled S1 result (with SE) is shown. */
  gate_met: {
    ...ED_WITHHELD,
    registered_studies: ED_S1_REGISTERED,
    reason_counts: { taken: 410, runup_20d_above_max: 133, earnings_blackout: 40 },
    groups: [
      {
        name: "reason=runup_20d_above_max",
        treated: edCounts(133, 48, 31),
        control: edCounts(410, 52, 40),
        by_horizon: edHorizons(edCmp({ n_thinned_treated: 104, n_thinned_control: 233, thinned_dates_treated: 44, thinned_dates_control: 50 })),
      },
    ],
    study: {
      study: "s1",
      horizon: 10,
      floor_met: true,
      gate_met: true,
      gate_failures: [],
      floor: ED_WITHHELD.study!.floor,
      skipped: edCounts(133, 48, 31, { thinned_rows: 104, thinned_dates: 44, no_bars_share: 0.02 }),
      taken: edCounts(410, 52, 40, { thinned_rows: 233, thinned_dates: 50, no_bars_share: 0.03 }),
      pooled: edCmp({ n_thinned_treated: 104, n_thinned_control: 233, thinned_dates_treated: 44, thinned_dates_control: 50 }),
    },
    fill_freshness: { last_filled_at: "2027-02-20T21:45:00Z", pending_rows: 12, no_bars_rows: 8, filled_rows: 523 },
  } satisfies EntryDecisionsResponse,
  /** Empty log: no groups, no study, never filled. */
  empty: {
    generated_at: RS_GENERATED_AT,
    error: null,
    label: ED_LABEL,
    raw_rows: 0,
    horizons: [5, 10, 20],
    calendar: "nyse_business_days",
    collapsed_rows: 0,
    groups: [],
    study: null,
    study_scope: "full_log",
    empty_reason: "no main_pipeline entry decisions logged yet",
    fill_freshness: { last_filled_at: null, pending_rows: 0, no_bars_rows: 0, filled_rows: 0 },
    registered_studies: ED_S1_REGISTERED,
  } satisfies EntryDecisionsResponse,
  /** Top-level read failure: the backend's fail-open shape (counts null, never 0). */
  error: {
    generated_at: RS_GENERATED_AT,
    since: null,
    today_et: null,
    error: "entry decisions unavailable: OperationalError: database is locked",
    label: null,
    raw_rows: null,
    collapsed_rows: null,
    groups: [],
    study: null,
    fill_freshness: { last_filled_at: null, pending_rows: null, no_bars_rows: null, filled_rows: null },
    registered_studies: ED_S1_REGISTERED,
    registered_studies_error: null,
  } satisfies EntryDecisionsResponse,
};

// ── FE-2: Experiments + Diagnostics ──────────────────────────────────────────
// Fixtures copy the C-5 / C-6 JSON examples in
// .claude/ui_rewire_cockpit_experiments_diagnostics_implementation_plan.md and add one case per
// honesty branch: lab ledger not started, n_needed null + days + progress null, a failed source,
// control rows, adopted / rolled_back, a detail that is unavailable, independence null + reason;
// diagnostics: computed available, artifact missing (how_to_produce), readiness {error}, null
// headline values. Exported so tests can assert against the exact rows.

function fe2Row(over: Partial<ExperimentRow> & Pick<ExperimentRow, "sleeve_id" | "family" | "ledger">): ExperimentRow {
  return {
    group: null,
    n_closed: 0,
    n_open: 0,
    n_needed: null,
    n_unit: null,
    n_needed_basis: null,
    progress: null,
    eta_date: null,
    eta_reason: null,
    win_rate: null,
    expectancy_pct: null,
    sharpe_proxy: null,
    total_realized_pnl: null,
    metrics_n: null,
    metrics_reason: null,
    control: null,
    status: "collecting",
    status_reason: null,
    verdict: null,
    verdict_reason: null,
    budget: null,
    doc_path: null,
    ...over,
  };
}

// ── M1 (module sleeves vs the random control; pilots/experiments.py::build_m1_block) ──
// The 18 registered modules (execution/module_sleeve_study.py::M1_MODULES).
const M1_MODULES = [
  "aroon_trend", "cross_sectional_momentum", "dividend_quality", "edge_garch", "forecast_alignment", "graham_value",
  "lgbm_ranker", "macd_momentum", "macro_regime", "multifactor", "news_catalyst", "regime_multiplier",
  "relative_strength", "rsi2_mean_reversion", "rsi_extremes", "sector_quality_rank", "sortino_drawdown",
  "timeseries_momentum",
];
const M1_DROPPED = { entry_ts_unknown: 0, before_registration: 0, still_open: 0, not_long: 0, exit_ts_unknown: 0, return_unmeasured: 0 };

export const MOCK_M1_BLINDING: M1Blinding = {
  blinded: true, basis: "seen_before_m1", as_of_cutoff: "2026-11-27", m1_read_state: "not_frozen", detail: null,
  note: "M1 is collecting (docs/experiments/m1_module_sleeves.md): module-sleeve outcomes are shown only for trips entered on or before 2026-11-27, data already seen when M1 was registered. Later trips are M1's sample and stay hidden until its read is frozen; their count is shown, not their outcome.",
};

function m1Base(over: Partial<M1Block>): M1Block {
  return {
    study_id: "m1_module_sleeves", doc_path: "docs/experiments/m1_module_sleeves.md",
    read_state: "collecting", read_state_detail: null,
    registered_on: "2026-11-27", first_entry_date: "2026-11-28", hard_stop: "2027-11-26",
    planned_n: 120, floor_n: 60, m: 18, control_id: "module/control_random",
    blinding: MOCK_M1_BLINDING, progress: null, verdicts: null, read: null,
    ...over,
  };
}

/** Pre-freeze: counts and dates only (no mean, difference or p). */
export const MOCK_M1_COLLECTING: M1Block = m1Base({
  progress: {
    today_et: "2026-12-10", weeks_elapsed: 1.7, weeks_to_hard_stop: 50.1,
    read_point: { d_star: null, read_day: null, reason: null, reached: false },
    control_eta: {
      unit: "round trips", n: 14, planned_n: 120, progress: 14 / 120, reached: false, window_days: 13,
      window_start: "2026-11-28", window_end: "2026-12-10", window_entries: 14, rate_per_week: 7.538,
      eta_date: "2027-02-17", eta_unavailable_reason: null, after_hard_stop: false, hard_stop_date: "2027-11-26",
      unparsed_dates: 0,
    },
    sleeves: [
      ...M1_MODULES.map((m, i) => ({
        strategy_id: `module/${m}`, module: m, is_control: false, n: (i * 5) % 13, planned_n: 120, floor_n: 60,
        dropped: { ...M1_DROPPED, still_open: i % 3 },
      })),
      { strategy_id: "module/control_random", module: null, is_control: true, n: 14, planned_n: 120, floor_n: 60,
        dropped: { ...M1_DROPPED, still_open: 2 } },
    ],
    not_registered: {},
  },
});

/** Frozen: the verdicts from m1_read.json only (d_pct / mean_pct are percent points). */
export const MOCK_M1_FROZEN: M1Block = m1Base({
  read_state: "frozen",
  blinding: { blinded: false, basis: "all_trips", as_of_cutoff: null, m1_read_state: "frozen", detail: null, note: null },
  verdicts: M1_MODULES.map((m, i) => ({
    module: m, strategy_id: `module/${m}`,
    verdict: m === "cross_sectional_momentum" ? "PASS" : i % 5 === 4 ? "UNDERPOWERED" : "NOT_DETECTED",
    verdict_reason: m === "cross_sectional_momentum"
      ? "Holm-adjusted p 0.0210 < 0.05 and D > 0"
      : i % 5 === 4 ? "48 trips, under the 60 floor: not measured"
        : "no edge detected at this n (minimum detectable about 3.7 points per trip); not evidence that the module does not work",
    n: i % 5 === 4 ? 48 : 120 + i, n_control: 120,
    mean_pct: i % 5 === 4 ? null : 0.4 + i * 0.05, d_pct: i % 5 === 4 ? null : m === "cross_sectional_momentum" ? 4.1 : 0.2 - i * 0.03,
    p_holm: i % 5 === 4 ? null : m === "cross_sectional_momentum" ? 0.021 : 1.0,
  })),
  read: {
    read_day: "2027-03-05", read_point_reason: "control_reached_planned_n", frozen_at: "2027-03-08T23:15:04+00:00",
    frozen_read_path: "~/.stockpy_local/output/module_sleeves/m1_read.json", passing: ["cross_sectional_momentum"],
    underpowered: ["forecast_alignment", "multifactor", "rsi_extremes"], alpha: 0.05, control_n: 120,
    control_mean_pct: 0.31, report_only: true,
  },
});

/** The trades could not be read and no read is frozen: no counts, never zeros. */
export const MOCK_M1_UNAVAILABLE: M1Block = m1Base({
  read_state: "data_unavailable",
  read_state_detail: "module sleeve trades unreadable: OperationalError: database is locked",
});

/** The read file exists but is not a usable read: the blinding stays on; progress still shows. */
export const MOCK_M1_FROZEN_UNREADABLE: M1Block = {
  ...MOCK_M1_COLLECTING,
  read_state: "frozen_unreadable",
  read_state_detail: "~/.stockpy_local/output/module_sleeves/m1_read.json: registered module list differs",
  blinding: { ...MOCK_M1_BLINDING, m1_read_state: "frozen_unreadable", detail: "registered module list differs" },
};

const M1_ROW_BLIND = { basis: "seen_before_m1", as_of_cutoff: "2026-11-27" } as const;

export const MOCK_EXPERIMENTS: ExperimentsSnapshot = {
  generated_at: "2026-11-26T19:05:00+00:00",
  basis_note:
    "Counts are position round trips: the partial closes of one position count as one trade (paper_outcomes merges them, as the freeze count does). The main_pipeline count is the track-record (freeze) count. Trade lists show each close.",
  track_record: {
    closed: 38,
    target: 50,
    kelly_pace: {
      status: "projected",
      reason: "12 more trades at 4.20/week (straight line from the last 4.0 weeks)",
      projected_date: "2026-12-18",
      trades_per_week: 4.2,
      n_sample: 38,
      trades_needed: 12,
      kelly_min_trades: 30,
      basis: "Closed main_pipeline trades per week over the last 4 weeks.",
    },
    reason: null,
  },
  ledgers: {
    main: { available: true, reason: null },
    lab: {
      available: true,
      reason: "Lab sleeves are not running yet (phase 2).",
      started: false,
      start_date: "2026-12-01",
      arm_cash: 5000,
    },
    shadow: { available: true, reason: null },
    // The paper-sleeves ledger after its switch (pilots/experiments.py::_sleeves_block): the
    // marker's instant is the honest switch time, not the configured date.
    sleeves: {
      available: true,
      reason: null,
      switch_date: "2026-12-07",
      switched: true,
      switched_at_utc: "2026-12-07T14:31:05+00:00",
    },
  },
  // pilots/experiments.py::FAMILY_META, in display order (the UI keeps no list of its own).
  families: [
    { id: "main_pipeline", label: "Main pipeline", short: "main" },
    { id: "module_sleeve", label: "Module sleeves", short: "module" },
    { id: "forward_test", label: "Forward tests", short: "forward test" },
    { id: "rule_arm", label: "Rule arms", short: "rule arm" },
    { id: "shadow_arm", label: "Shadow arms", short: "shadow" },
    { id: "lab", label: "Lab arms", short: "lab" },
    { id: "other", label: "Other strategies", short: "other" },
  ],
  rows: [
    fe2Row({
      sleeve_id: "main_pipeline", family: "main_pipeline", group: "pipeline", ledger: "main",
      n_closed: 38, n_open: 6, n_needed: 50, n_unit: "trades", n_needed_basis: "freeze.target_trades",
      progress: 0.76, eta_date: "2026-12-18", eta_reason: null,
      win_rate: 0.55, expectancy_pct: 0.006, sharpe_proxy: 0.84, total_realized_pnl: 410.2,
      metrics_n: 36, metrics_reason: null,
      control: { sleeve_id: null, excess_pct: null, reason: "The main pipeline has no random control." },
      status: "collecting", budget: null,
    }),
    fe2Row({
      // Post-switch: new trips on the sleeves ledger, one legacy position still winding down on main.
      sleeve_id: "module/momentum", family: "module_sleeve", group: "modules", ledger: "main+sleeves",
      legacy_open_on_main: 1,
      n_closed: 31, n_open: 2, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 1.0, eta_date: null, eta_reason: "reached",
      win_rate: 0.58, expectancy_pct: 0.009, sharpe_proxy: 1.31, total_realized_pnl: 212.4,
      metrics_n: 27, metrics_reason: MOCK_M1_BLINDING.note ?? null,
      control: { sleeve_id: "module/control_random", excess_pct: 0.004, reason: null },
      status: "ready", status_reason: "min_n.sharpe reached on trips entered on or before 2026-11-27 (already seen): sharpe_proxy is measurable (not a read point)",
      budget: 5000, ...M1_ROW_BLIND, n_withheld: 4,
    }),
    fe2Row({
      sleeve_id: "module/lowvol", family: "module_sleeve", group: "modules", ledger: "main",
      n_closed: 3, n_open: 1, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 0.3, eta_date: null, eta_reason: null,
      win_rate: null, expectancy_pct: null, sharpe_proxy: null, total_realized_pnl: 12.0,
      metrics_n: 3, metrics_reason: "3 closed trades; rate metrics need at least 10.",
      control: { sleeve_id: "module/control_random", excess_pct: null, reason: "Too few closed trades to compare with the control." },
      status: "collecting", budget: 5000, ...M1_ROW_BLIND, n_withheld: 0,
    }),
    fe2Row({
      sleeve_id: "module/value", family: "module_sleeve", group: "modules", ledger: "main",
      n_closed: 4, n_open: 3, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 0.4, eta_date: "2027-01-12", eta_reason: null,
      win_rate: null, expectancy_pct: null, sharpe_proxy: null, total_realized_pnl: -18.5,
      metrics_n: 4, metrics_reason: "4 closed trades; rate metrics need at least 10.",
      control: { sleeve_id: "module/control_random", excess_pct: null, reason: "Too few closed trades to compare with the control." },
      status: "collecting", budget: 5000, ...M1_ROW_BLIND, n_withheld: 0,
    }),
    fe2Row({
      sleeve_id: "module/quality", family: "module_sleeve", group: "modules", ledger: "main",
      n_closed: 22, n_open: 1, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 1.0, eta_date: null, eta_reason: "reached",
      win_rate: 0.41, expectancy_pct: -0.003, sharpe_proxy: -0.4, total_realized_pnl: -64.0,
      metrics_n: 20, metrics_reason: MOCK_M1_BLINDING.note ?? null,
      control: { sleeve_id: "module/control_random", excess_pct: -0.002, reason: null },
      status: "ready", status_reason: "min_n.sharpe reached on trips entered on or before 2026-11-27 (already seen): sharpe_proxy is measurable (not a read point)",
      budget: 5000, ...M1_ROW_BLIND, n_withheld: 2,
    }),
    fe2Row({
      sleeve_id: "module/control_random", family: "module_sleeve", group: "modules", ledger: "main",
      n_closed: 29, n_open: 2, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 1.0, eta_date: null, eta_reason: "reached",
      win_rate: 0.5, expectancy_pct: 0.005, sharpe_proxy: 0.6, total_realized_pnl: 55.1,
      metrics_n: 26, metrics_reason: MOCK_M1_BLINDING.note ?? null,
      control: null, status: "control", status_reason: "The seeded random control the module sleeves are compared with.",
      budget: 5000, ...M1_ROW_BLIND, n_withheld: 3, m1_trips: 14,
    }),
    fe2Row({
      // Forward tests closed SPY on main at the switch and reopened on the sleeves ledger.
      sleeve_id: "forward_test/spy_timing/trend_filter", family: "forward_test", group: "forward_tests", ledger: "sleeves",
      legacy_open_on_main: 0,
      n_closed: 12, n_open: null, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 1.0, eta_date: null, eta_reason: "reached",
      win_rate: 0.5, expectancy_pct: 0.002, sharpe_proxy: 0.7, total_realized_pnl: 33.0,
      metrics_n: 12, metrics_reason: null,
      control: null, status: "ready", budget: 5000,
    }),
    fe2Row({
      sleeve_id: "forward_test/spy_timing/vol_target", family: "forward_test", group: "forward_tests", ledger: "main",
      n_closed: null, n_open: null, n_needed: null, n_unit: null,
      progress: null, eta_reason: "Forward-test sleeve data could not be read.",
      metrics_reason: "Forward-test sleeve data could not be read.",
      status: "unavailable", status_reason: "Forward-test sleeve data could not be read.", budget: 5000,
    }),
    fe2Row({
      sleeve_id: "rulearm/s3_entry_cap/arm_b", family: "rule_arm", group: "s3_entry_cap", ledger: "main",
      n_closed: 9, n_open: 2, n_needed: null, n_unit: "days", n_needed_basis: "sample_eta.unit",
      progress: null, eta_date: "2027-02-02", eta_reason: "S3 registers no per-arm planned sample; its read is date-based.",
      win_rate: null, expectancy_pct: null, sharpe_proxy: null, total_realized_pnl: 12.0,
      metrics_n: null, metrics_reason: "Counts only until the study's read is frozen (pre-registration: no arm comparison before the planned n).",
      control: { sleeve_id: "rulearm/s3_entry_cap/control", excess_pct: null, reason: "Counts only until the study's read is frozen." },
      status: "collecting", doc_path: "docs/experiments/s3_entry_rules.md", budget: 5000,
    }),
    fe2Row({
      sleeve_id: "rulearm/s2_exit/trailing", family: "rule_arm", group: "s2_exit", ledger: "main",
      n_closed: 9, n_open: 1, n_needed: 100, n_unit: "entries", n_needed_basis: "sample_eta.planned_n_field",
      progress: null, eta_date: null, eta_reason: "Progress is not computed: the planned sample counts entries, the closed count counts trades.",
      win_rate: null, expectancy_pct: null, sharpe_proxy: null, total_realized_pnl: 4.0,
      metrics_n: null, metrics_reason: "Counts only until the study's read is frozen (pre-registration: no arm comparison before the planned n).",
      control: { sleeve_id: "rulearm/s2_exit/control", excess_pct: null, reason: "Counts only until the study's read is frozen." },
      status: "collecting", doc_path: "docs/experiments/s2_exit_rules.md", budget: 5000,
    }),
    fe2Row({
      sleeve_id: "rulearm/s3_entry_cap/arm_c", family: "rule_arm", group: "s3_entry_cap", ledger: "main",
      n_closed: 34, n_open: 1, n_needed: 30, n_unit: "entries", n_needed_basis: "sample_eta.planned_n_field",
      progress: null, eta_date: null, eta_reason: "reached",
      win_rate: 0.6, expectancy_pct: 0.011, sharpe_proxy: 1.5, total_realized_pnl: 150.0,
      metrics_n: 34, metrics_reason: null,
      control: { sleeve_id: "rulearm/s3_entry_cap/control", excess_pct: 0.006, reason: null },
      status: "adopted", verdict: "arm_better", verdict_reason: "Pre-registered read: arm beat the control at the read point.",
      doc_path: "docs/experiments/s3_entry_rules.md", budget: 5000,
    }),
    fe2Row({
      sleeve_id: "rulearm/s3_entry_cap/arm_d", family: "rule_arm", group: "s3_entry_cap", ledger: "main",
      n_closed: 31, n_open: 0, n_needed: 30, n_unit: "entries", n_needed_basis: "sample_eta.planned_n_field",
      progress: null, eta_date: null, eta_reason: "reached",
      win_rate: 0.45, expectancy_pct: -0.004, sharpe_proxy: -0.2, total_realized_pnl: -42.0,
      metrics_n: 31, metrics_reason: null,
      control: { sleeve_id: "rulearm/s3_entry_cap/control", excess_pct: -0.009, reason: null },
      status: "rolled_back", verdict: "arm_better", verdict_reason: "Adopted after the read, then rolled back by the operator.",
      doc_path: "docs/experiments/s3_entry_rules.md", budget: 5000,
    }),
    // The same promotion is applied to the shadow/ row of the arm as well: counted once in the tiles.
    fe2Row({
      sleeve_id: "shadow/s3_entry_cap/arm_c", family: "shadow_arm", group: "s3_entry_cap", ledger: "shadow",
      n_closed: 34, n_open: 0, n_needed: 30, n_unit: "legs", n_needed_basis: "sample_eta.planned_n_field",
      progress: null, eta_date: null, eta_reason: "reached",
      win_rate: 0.6, expectancy_pct: 0.011, sharpe_proxy: 1.5, total_realized_pnl: null,
      metrics_n: 34, metrics_reason: null,
      control: { sleeve_id: "shadow/s3_entry_cap/control", excess_pct: 0.006, reason: null },
      status: "adopted", verdict: "arm_better", verdict_reason: "Pre-registered read: arm beat the control at the read point.",
      doc_path: "docs/experiments/s3_entry_rules.md", budget: null,
    }),
    fe2Row({
      sleeve_id: "shadow/s3_entry_cap/arm_d", family: "shadow_arm", group: "s3_entry_cap", ledger: "shadow",
      n_closed: 31, n_open: 0, n_needed: 30, n_unit: "legs", n_needed_basis: "sample_eta.planned_n_field",
      progress: null, eta_date: null, eta_reason: "reached",
      win_rate: 0.45, expectancy_pct: -0.004, sharpe_proxy: -0.2, total_realized_pnl: null,
      metrics_n: 31, metrics_reason: null,
      control: { sleeve_id: "shadow/s3_entry_cap/control", excess_pct: -0.009, reason: null },
      status: "rolled_back", verdict: "arm_better", verdict_reason: "Adopted after the read, then rolled back by the operator.",
      doc_path: "docs/experiments/s3_entry_rules.md", budget: null,
    }),
    fe2Row({
      sleeve_id: "shadow/s1_exit_timing/arm_a", family: "shadow_arm", group: "s1_exit_timing", ledger: "shadow",
      n_closed: 40, n_open: 0, n_needed: 40, n_unit: "legs", n_needed_basis: "sample_eta.planned_n_field",
      progress: null, eta_date: null, eta_reason: "reached",
      win_rate: 0.52, expectancy_pct: 0.003, sharpe_proxy: 0.5, total_realized_pnl: null,
      metrics_n: 40, metrics_reason: null,
      control: { sleeve_id: "shadow/s1_exit_timing/control", excess_pct: 0.001, reason: null },
      status: "decided", verdict: "no_difference", verdict_reason: "Pre-registered read: no difference from the control.",
      doc_path: "docs/experiments/s1_exit_timing.md", budget: null,
    }),
    // Lab arms from execution/lab_registry.py (mirrors docs/experiments/l<N>_*.md): listed before they
    // trade, one block per study group, each with its control and next planned read.
    fe2Row({
      sleeve_id: "lab/l1_momentum/managed", family: "lab", group: "l1_momentum", ledger: "lab",
      n_closed: 0, n_open: 0, n_needed: null, n_unit: "trades", n_needed_basis: null,
      progress: null, eta_date: "2027-02-26", eta_reason: "L1 fidelity read (planned; a group whose backtest read is not written into its file by then starts on the first trading day of the month after its read, and its fidelity and edge reads move by the same amount.)",
      metrics_reason: "Lab arm results stay hidden until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule).",
      control: { sleeve_id: "lab/l1_momentum/raw", excess_pct: null, reason: "L1 reads d_t against lab/l1_momentum/raw; withheld until the study's frozen read" },
      status: "not_started", status_reason: "L1: paper from 2026-12-01 if both arms pass the gate", budget: 5000, doc_path: "docs/experiments/l1_momentum.md",
    }),
    fe2Row({
      sleeve_id: "lab/l1_momentum/raw", family: "lab", group: "l1_momentum", ledger: "lab",
      n_closed: 0, n_open: 0, n_needed: null, n_unit: "trades", n_needed_basis: null,
      progress: null, eta_date: "2027-02-26", eta_reason: "L1 fidelity read (planned; a group whose backtest read is not written into its file by then starts on the first trading day of the month after its read, and its fidelity and edge reads move by the same amount.)",
      metrics_reason: "Lab arm results stay hidden until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule).",
      control: { sleeve_id: null, excess_pct: null, reason: "this row is the control (for L1)" },
      status: "not_started", status_reason: "L1: paper from 2026-12-01 if both arms pass the gate", budget: 5000, doc_path: "docs/experiments/l1_momentum.md",
    }),
    fe2Row({
      sleeve_id: "lab/l4_etf_trend/trend", family: "lab", group: "l4_etf_trend", ledger: "lab",
      n_closed: 0, n_open: 0, n_needed: null, n_unit: "trades", n_needed_basis: null,
      progress: null, eta_date: "2027-04-01", eta_reason: "L4 fidelity read (planned; a group whose backtest read is not written into its file by then starts on the first trading day of the month after its read, and its fidelity and edge reads move by the same amount.)",
      metrics_reason: "Lab arm results stay hidden until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule).",
      control: { sleeve_id: "lab/l4_etf_trend/sixty_forty", excess_pct: null, reason: "L4 reads d_t against lab/l4_etf_trend/sixty_forty; withheld until the study's frozen read" },
      status: "not_started", status_reason: "L4: paper from 2027-01-04 if both arms pass the gate", budget: 5000, doc_path: "docs/experiments/l4_etf_trend.md",
    }),
    fe2Row({
      sleeve_id: "lab/l5_short_term_reversal/losers", family: "lab", group: "l5_short_term_reversal", ledger: "lab",
      n_closed: 0, n_open: 0, n_needed: null, n_unit: "trades", n_needed_basis: null,
      progress: null, eta_date: "2027-02-26", eta_reason: "L5 fidelity read (planned; a group whose backtest read is not written into its file by then starts on the first trading day of the month after its read, and its fidelity and edge reads move by the same amount.)",
      metrics_reason: "Lab arm results stay hidden until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule).",
      control: { sleeve_id: "lab/control/equal_weight", excess_pct: null, reason: "L5 reads d_t against lab/control/equal_weight; withheld until the study's frozen read" },
      status: "not_started", status_reason: "L5: paper from 2026-12-01 only if the treatment arm and lab/control/equal_weight both pass the gate", budget: 5000, doc_path: "docs/experiments/l5_short_term_reversal.md",
    }),
    fe2Row({
      sleeve_id: "lab/control/equal_weight", family: "lab", group: "control", ledger: "lab",
      n_closed: 0, n_open: 0, n_needed: null, n_unit: "trades", n_needed_basis: null,
      progress: null, eta_date: null, eta_reason: "a shared control: it has no read of its own",
      metrics_reason: "Lab arm results stay hidden until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule).",
      control: { sleeve_id: null, excess_pct: null, reason: "this row is the control (for L5, L6, L7, L8, L9)" },
      status: "not_started", status_reason: "paper from 2026-12-01 (Lab sleeves are not running yet (phase 2).)", budget: 5000, doc_path: "docs/experiments/lab_README.md",
    }),
    // A newly registered signal module: listed from the module-sleeve step's plan before its first fill.
    fe2Row({
      sleeve_id: "module/new_signal", family: "module_sleeve", group: "modules", ledger: "main",
      n_closed: 0, n_open: 0, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 0, eta_reason: "no projected date for this family (no pace model)",
      metrics_reason: "no closed trades yet; latest session: no positive scores this session",
      control: { sleeve_id: "module/control_random", excess_pct: null, reason: "no module comparison row in paper_outcomes" },
      status: "collecting", budget: 2000, ...M1_ROW_BLIND, n_withheld: null,
    }),
    // A rule-study arm the registry plans, before its first fill (results stay withheld).
    fe2Row({
      sleeve_id: "rulearm/s3_entry_rules/F", family: "rule_arm", group: "s3_entry_rules", ledger: "main",
      n_closed: 0, n_open: 0, n_unit: "legs", metrics_n: 0,
      metrics_reason: "rate metrics withheld until the study's frozen read",
      control: { sleeve_id: "rulearm/s3_entry_rules/A", excess_pct: null, reason: "withheld until the study's frozen read" },
      status: "collecting", budget: 2000, doc_path: "docs/experiments/s3_entry_rules.md",
    }),
    // A strategy no family claims: shown as "other", never dropped.
    fe2Row({
      sleeve_id: "hedge/spy_put", family: "other", group: "hedge", ledger: "main",
      n_closed: 3, n_open: 1, n_needed: 10, n_unit: "trades", n_needed_basis: "min_n.sharpe",
      progress: 0.3, eta_reason: "no projected date for this family (no pace model)",
      metrics_reason: "n=3 < min 5 for win rate / expectancy / hold time",
      control: { sleeve_id: null, excess_pct: null, reason: "no control sleeve registered for this strategy family" },
      status: "collecting", budget: null,
    }),
  ],
  sources: {
    paper_outcomes: { ok: true, reason: null },
    module_sleeve_targets: { ok: true, reason: null },
    rule_arm_registry: { ok: true, reason: null },
    forward_tests: { ok: true, reason: null },
    rule_studies: { ok: false, reason: "rule studies unavailable: ImportError: No module named 'pilots.rule_studies'" },
    readiness: { ok: true, reason: null },
    promotions: { ok: true, reason: null },
    lab: { ok: true, reason: null },
    // A family whose row builder raised: its rows are missing, the others are intact.
    "rows:shadow_arm": { ok: false, reason: "RuntimeError: shadow ledger read failed" },
  },
  m1: MOCK_M1_COLLECTING,
};

/** After M1's read froze: module rows carry the verdict and full-sample figures (basis all_trips). */
export const MOCK_EXPERIMENTS_M1_FROZEN: ExperimentsSnapshot = {
  ...MOCK_EXPERIMENTS,
  m1: MOCK_M1_FROZEN,
  rows: MOCK_EXPERIMENTS.rows.map((r) =>
    r.family === "module_sleeve"
      ? { ...r, basis: "all_trips", as_of_cutoff: null, n_withheld: null, metrics_n: r.n_closed,
          metrics_reason: null, status_reason: r.status === "control" ? r.status_reason : null }
      : r
  ),
};

/** Honest cold-start shape: nothing reads, every source failed. */
export const MOCK_EXPERIMENTS_EMPTY: ExperimentsSnapshot = {
  generated_at: "2026-11-26T19:05:00+00:00",
  basis_note: null,
  track_record: { closed: null, target: null, kelly_pace: null, reason: "Readiness is unavailable." },
  ledgers: {
    main: { available: false, reason: "paper ledger unreadable" },
    lab: { available: false, reason: "lab ledger unreadable", started: null },
    shadow: { available: false, reason: "shadow ledger unreadable" },
    sleeves: { available: false, reason: "paper-sleeves ledger status unavailable", switch_date: null, switched: null, switched_at_utc: null },
  },
  rows: [],
  sources: { paper_outcomes: { ok: false, reason: "paper outcomes unavailable: OperationalError: no such table" } },
  // pilots/experiments.py::_empty: the whole route fell back; `error` carries the reason.
  error: "experiments could not be computed: OperationalError: database is locked",
  m1: MOCK_M1_UNAVAILABLE,
};

/** Lab ledger availability unknown (`started: null`) with a readable lab, and an unavailable shadow ledger. */
export const MOCK_EXPERIMENTS_LEDGER_STATES: ExperimentsSnapshot = {
  ...MOCK_EXPERIMENTS_EMPTY,
  error: null,
  ledgers: {
    main: { available: false, reason: "paper ledger unreadable" },
    lab: { available: true, reason: null, started: null, start_date: null, arm_cash: null },
    shadow: { available: false, reason: "shadow ledger unreadable" },
    // Disabled or unresolvable sleeves ledger (execution/paper_sleeves_ledger.py::sleeves_ledger_url).
    sleeves: {
      available: false,
      reason: "sleeves ledger disabled (PAPER_SLEEVES_LEDGER_ENABLED=false)",
      switch_date: "2026-12-07",
      switched: null,
      switched_at_utc: null,
    },
  },
};

function fe2Trades(n: number): ExperimentTrade[] {
  const syms = ["NVDA", "AAPL", "MSFT", "AMD", "JPM", "XOM"];
  return Array.from({ length: n }, (_, i) => ({
    symbol: syms[i % syms.length],
    entry_ts: `2026-11-${String(2 + i).padStart(2, "0")}T14:35:00+00:00`,
    exit_ts: `2026-11-${String(4 + i).padStart(2, "0")}T19:50:00+00:00`,
    realized_pnl_pct: i % 3 === 2 ? -0.013 : 0.052 - i * 0.004,
    realized_pnl: i % 3 === 2 ? -9.8 : 41.3 - i * 3,
    close_reason: i % 2 === 0 ? "rotation" : "stop",
    partial_close: i === 1 ? true : i === 3 ? null : false,
    exit_session: i % 2 === 0 ? "regular" : null,
  }));
}

function fe2Curve(vals: number[]): ExperimentCurvePoint[] {
  return vals.map((v, i) => ({ ts: `2026-11-${String(4 + i * 2).padStart(2, "0")}T20:00:00+00:00`, cum_realized_pnl: v }));
}

function fe2Detail(over: Partial<ExperimentDetail> & Pick<ExperimentDetail, "sleeve_id">): ExperimentDetail {
  return {
    ledger: "main",
    available: true,
    reason: null,
    trades: [],
    equity_curve: [],
    control_curve: [],
    control_curve_reason: null,
    control_sleeve_id: null,
    curve_skipped: 0,
    family: null,
    curve_basis: "Cumulative realized P&L of closed trades only (open positions excluded).",
    partial_fills: { orders: null, partial: null, reason: "Order counts are not available for this ledger." },
    impact: {
      bps: null, bps_median: null, adv_participation: null, measured: 0, orders: 12,
      reason: "none of the 12 filled orders recorded a fill context (only paper-broker fills since fill contexts were stored have one; earlier orders and manual Quick Trade orders do not)",
    },
    independence: { effective_n: null, n: null, reason: "Independence is measured for the main pipeline only." },
    backtest: { sharpe: null, win_rate: null, reason: "A backtest comparison exists for forward tests only." },
    ...over,
  };
}

export const MOCK_EXPERIMENT_DETAILS: Record<string, ExperimentDetail> = {
  "module/momentum": fe2Detail({
    sleeve_id: "module/momentum",
    family: "module_sleeve",
    reason: "4 close(s) entered after 2026-11-27 withheld until M1's read is frozen (M1's sample); trades and curves cover already-seen trips only",
    m1_blinding: { ...MOCK_M1_BLINDING, n_withheld: 4 },
    curve_skipped: 2,
    trades: fe2Trades(6),
    equity_curve: fe2Curve([41.3, 60.1, 55.0, 92.4, 150.2, 212.4]),
    control_curve: fe2Curve([12.0, 20.5, 31.0, 28.0, 44.0, 55.1]),
    partial_fills: { orders: 62, partial: 1, reason: null },
    // Measured on the regular-hours fills only; the rest filled at the touch (no impact charged).
    impact: { bps: 3.2, bps_median: 2.7, adv_participation: 0.0041, measured: 41, orders: 62, reason: null },
  }),
  // Curve edge cases: two closes at the same timestamp, a null-ts point, a downsampled curve, a null symbol.
  "module/lowvol": fe2Detail({
    sleeve_id: "module/lowvol",
    family: "module_sleeve",
    curve_skipped: 1,
    curve_downsampled: 480,
    trades: [{ ...fe2Trades(1)[0], symbol: null }],
    equity_curve: [
      { ts: "2026-11-04T20:00:00+00:00", cum_realized_pnl: 10 },
      { ts: "2026-11-04T20:00:00+00:00", cum_realized_pnl: 25 },
      { ts: null, cum_realized_pnl: 30 },
      { ts: "2026-11-09T20:00:00+00:00", cum_realized_pnl: 18 },
    ],
    control_curve: fe2Curve([5, 9]),
  }),
  main_pipeline: fe2Detail({
    sleeve_id: "main_pipeline",
    family: "main_pipeline",
    reason: "Operator-excluded trades are left out of this list and curve.",
    trades: fe2Trades(4),
    equity_curve: fe2Curve([10, 25, 18, 60, 110, 410.2]),
    control_curve: [],
    partial_fills: { orders: 80, partial: 3, reason: null },
    independence: { effective_n: 24, n: 38, reason: null },
  }),
  "module/quality": fe2Detail({
    sleeve_id: "module/quality",
    family: "module_sleeve",
    trades: fe2Trades(3),
    equity_curve: fe2Curve([-5, 12, -20, -44, -64]),
    control_curve: fe2Curve([3, 10, 25, 40, 55.1]),
    partial_fills: { orders: 40, partial: 0, reason: null },
  }),
  "forward_test/spy_timing/trend_filter": fe2Detail({
    sleeve_id: "forward_test/spy_timing/trend_filter",
    family: "forward_test",
    trades: fe2Trades(3),
    equity_curve: fe2Curve([5, 12, 33]),
    partial_fills: { orders: 14, partial: 0, reason: null },
    backtest: { sharpe: 1.1, win_rate: 0.55, reason: null },
  }),
  "rulearm/s2_exit/trailing": fe2Detail({
    sleeve_id: "rulearm/s2_exit/trailing",
    family: "rule_arm",
    ledger: "main",
    reason: "Results stay hidden until this study's pre-registered read (no-peeking rule).",
    trades: [],
    equity_curve: [],
    control_curve: null,
    control_curve_reason: "Counts only until the study's read is frozen.",
    control_sleeve_id: "rulearm/s2_exit/control",
    curve_basis: null,
  }),
  // Shadow leg: available, but the ledger holds no trades; the reason says so.
  "shadow/s1_exit_timing/arm_a": fe2Detail({
    sleeve_id: "shadow/s1_exit_timing/arm_a",
    family: "shadow_arm",
    ledger: "shadow",
    reason: "Shadow legs are virtual: no closed trades are stored for them.",
    curve_basis: null,
  }),
  // Lab arm: counts only, the no-peek reason instead of a curve.
  "lab/l1_momentum/managed": fe2Detail({
    sleeve_id: "lab/l1_momentum/managed",
    family: "lab",
    ledger: "lab",
    reason: "Lab arm results stay hidden until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule).",
    control_curve: null,
    control_curve_reason: "Lab arm results stay hidden until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule).",
    curve_basis: null,
  }),
  // A sleeve whose detail the backend could not read: available false, nothing fabricated.
  "forward_test/spy_timing/vol_target": fe2Detail({
    sleeve_id: "forward_test/spy_timing/vol_target",
    available: false,
    reason: "Unknown sleeve or its closed trades could not be read.",
    ledger: null,
    curve_basis: null,
    partial_fills: { orders: null, partial: null, reason: "Detail unavailable." },
    impact: { bps: null, bps_median: null, adv_participation: null, measured: null, orders: null, reason: "Detail unavailable." },
    independence: { effective_n: null, n: null, reason: "Detail unavailable." },
    backtest: { sharpe: null, win_rate: null, reason: "Detail unavailable." },
  }),
};

export const MOCK_DIAGNOSTICS_INDEX: DiagnosticsIndex = {
  items: [
    { id: "independent_bets", group: "track_record", title: "Independent bets", question: "How many independent bets are in the closed track record, after clustering?", source: "readiness" },
    { id: "record_integrity", group: "track_record", title: "Record integrity", question: "Does the paper ledger still hold synthetic-data leftovers?", source: "artifact" },
    { id: "signal_influence", group: "signals", title: "Signal influence", question: "How much does each module move the combined score?", source: "computed" },
    { id: "sleeve_ic", group: "signals", title: "Sleeve vs panel IC", question: "Does each module's paper sleeve agree with its cross-sectional IC?", source: "computed" },
    { id: "ic_coverage", group: "signals", title: "IC coverage", question: "Which modules have enough IC history for dynamic weights?", source: "snapshot" },
    { id: "forecast_honest_n", group: "signals", title: "Forecast honest N", question: "How many independent outcomes back each horizon's forecast-vs-naive numbers?", source: "computed" },
    { id: "paper_cost_calibration", group: "costs", title: "Paper cost calibration", question: "Do the paper fills' modeled costs match the observed spreads?", source: "artifact" },
    { id: "v3x_tail_attribution", group: "costs", title: "V3X tail attribution", question: "Which days drive the V3X rule's tail losses?", source: "artifact" },
    { id: "fill_realism", group: "costs", title: "Fill realism", question: "How often do paper orders fill only partly, and what market impact do they pay?", source: "store" },
  ],
};

/** The index itself could not be built: no items, and why. */
export const MOCK_DIAGNOSTICS_INDEX_FAILED: DiagnosticsIndex = {
  items: [],
  reason: "diagnostics registry unreadable: ImportError: No module named 'shared.research_diagnostics'",
};

/** The card envelope when the backend module failed to import: group/title/question/source are null. */
export const MOCK_DIAGNOSTIC_IMPORT_FAILED: DiagnosticCard = {
  id: "import_failed_demo",
  group: null,
  title: null,
  question: null,
  source: null,
  available: false,
  reason: "diagnostic module import failed: ImportError: cannot import name 'build_demo'",
  cached: false,
  computed_at: null,
  sample: null,
  headline: [],
  how_to_produce: null,
  detail: null,
};

function fe2Card(
  id: string,
  over: Partial<DiagnosticCard>
): DiagnosticCard {
  const idx = MOCK_DIAGNOSTICS_INDEX.items.find((i) => i.id === id)!;
  return {
    id,
    group: idx.group,
    title: idx.title,
    question: idx.question,
    source: idx.source,
    available: true,
    reason: null,
    cached: false,
    computed_at: "2026-11-26T19:00:00+00:00",
    sample: null,
    headline: [],
    how_to_produce: null,
    detail: null,
    ...over,
  };
}

export const MOCK_DIAGNOSTICS: Record<string, DiagnosticCard> = {
  // readiness source whose library returned {error}: unavailable, never a number.
  independent_bets: fe2Card("independent_bets", {
    available: false,
    reason: "freeze.quality.independence: ValueError: clustering needs at least 2 trades",
    computed_at: null,
    detail: { error: "ValueError: clustering needs at least 2 trades" },
  }),
  // artifact missing: reason + the exact command that produces it.
  record_integrity: fe2Card("record_integrity", {
    source: "artifact",
    available: false,
    reason: "Not produced yet.",
    computed_at: null,
    how_to_produce:
      'python scripts/audit_synthetic_data_leftovers.py --out "$OUTPUT_DIR/diagnostics/record_integrity.json"',
  }),
  // computed + available, with one null headline value (unmeasured, not zero).
  signal_influence: fe2Card("signal_influence", {
    cached: true,
    sample: { n: 240, n_effective: null, note: "Rows of the score panel in the window." },
    headline: [
      { label: "Sessions", value: 38, unit: null, tone: null },
      { label: "Modules", value: 11, unit: null, tone: null },
      { label: "Largest variance share", value: 0.23, unit: null, tone: null },
      { label: "Largest variance module", value: "wide", unit: null, tone: null },
      { label: "Constant modules", value: null, unit: null, tone: null },
    ],
    detail: {
      window: { start: "2026-10-01", end: "2026-11-25" },
      modules: [
        { module: "momentum", mean_abs_contribution: 0.31, missing_pct: 0.02 },
        { module: "value", mean_abs_contribution: 0.12, missing_pct: null },
      ],
      note: null,
    },
  }),
  sleeve_ic: fe2Card("sleeve_ic", {
    sample: { n: 11, n_effective: 4.2, note: "Comparable modules over the last 4 weeks." },
    headline: [
      { label: "Comparable modules", value: 9, unit: null, tone: null },
      { label: "Rank correlation", value: 0.31, unit: null, tone: null },
      { label: "Flagged modules", value: 1, unit: null, tone: "warn" },
    ],
    detail: {
      window_start: "2026-10-29T00:00:00+00:00",
      window_end: "2026-11-26T00:00:00+00:00",
      weeks: 4,
      rank_correlation: 0.31,
      rank_correlation_reason: null,
      control: { sleeve_expectancy_pct: 0.005, reason: null },
      modules: [
        { module: "momentum", sleeve_n_measured: 31, sleeve_expectancy_pct: 0.009, sleeve_excess_vs_control_pct: 0.004, ic_n_days: 18, ic_mean: 0.04, flags: [], comparable: true, sleeve_reason: null, ic_reason: null },
        { module: "quality", sleeve_n_measured: 22, sleeve_expectancy_pct: -0.003, sleeve_excess_vs_control_pct: -0.002, ic_n_days: 18, ic_mean: 0.06, flags: ["ic_positive_sleeve_losing"], comparable: true, sleeve_reason: null, ic_reason: null },
        { module: "value", sleeve_n_measured: null, sleeve_expectancy_pct: null, sleeve_excess_vs_control_pct: null, ic_n_days: 6, ic_mean: null, flags: [], comparable: false, sleeve_reason: "4 closes in the window; at least 10 are needed.", ic_reason: "6 IC days; at least 10 are needed." },
        // A numeric IC but no sleeve expectancy: nothing was compared, so it is "not measurable", never "met".
        { module: "lowvol", sleeve_n_measured: 3, sleeve_expectancy_pct: null, sleeve_excess_vs_control_pct: null, ic_n_days: 18, ic_mean: 0.05, flags: [], comparable: false, sleeve_reason: "3 sleeve closes in the window; at least 10 are needed.", ic_reason: null },
      ],
    },
  }),
  // Before M1's read is frozen the live backend withholds this card whole (operator answer 5;
  // shared/research_diagnostics.py::build_sleeve_ic): MOCK_DIAGNOSTIC_SLEEVE_IC_WITHHELD below.
  // computed: independent outcomes per horizon, not the raw pair count.
  forecast_honest_n: fe2Card("forecast_honest_n", {
    sample: { n: 1260, n_effective: 21, note: "h=5d, matched pairs: 1260 raw (symbol, day) pairs over 105 origin dates ~ 21 independent 5-day windows (dates / h)." },
    headline: [
      { label: "Raw pairs (h=5d)", value: 1260, unit: null, tone: null },
      { label: "Distinct origin dates (h=5d)", value: 105, unit: "dates", tone: null },
      { label: "Independent windows (h=5d)", value: 21, unit: null, tone: null },
    ],
    detail: { window_days: 120, min_price: 5, horizons: [{ horizon_days: 5, basis: "matched", raw_pairs: 1260, distinct_dates: 105, independent_windows: 21, reason: null }] },
  }),
  // snapshot with several null headline values.
  ic_coverage: fe2Card("ic_coverage", {
    source: "snapshot",
    sample: { n: null, n_effective: null, note: null },
    headline: [
      { label: "Modules with IC", value: null, unit: null, tone: null },
      { label: "Median IC days", value: null, unit: "days", tone: null },
      { label: "Missing score share", value: null, unit: null, tone: null },
    ],
    detail: { modules: [] },
  }),
  paper_cost_calibration: fe2Card("paper_cost_calibration", {
    source: "artifact",
    reason: "Artifact is 9 days old.",
    computed_at: "2026-11-17T12:00:00+00:00",
    sample: { n: 140, n_effective: null, note: "Paper fills with a recorded quote." },
    headline: [
      { label: "Measured fills", value: 140, unit: null, tone: null },
      { label: "Unmeasured fills", value: 12, unit: null, tone: null },
      { label: "Realized median (all fills)", value: 4.5, unit: "bps", tone: null },
      { label: "Model median (all fills)", value: 3.1, unit: "bps", tone: null },
      { label: "Verdict (all fills)", value: "within noise", unit: null, tone: null },
    ],
    how_to_produce: 'python scripts/paper_cost_calibration.py --json-out "$OUTPUT_DIR/diagnostics/paper_cost_calibration.json"',
    detail: { by_bucket: [{ bucket: "large_cap", n: 90, modeled_bps: 3.1, observed_bps: 4.5 }] },
  }),
  v3x_tail_attribution: fe2Card("v3x_tail_attribution", {
    source: "artifact",
    available: false,
    reason: "Not produced yet.",
    computed_at: null,
    how_to_produce:
      'python -m validation.paper_rules_tail_attribution --source fmp --out-dir "$OUTPUT_DIR/diagnostics"',
  }),
  fill_realism: fe2Card("fill_realism", {
    source: "store",
    sample: { n: 212, n_effective: null, note: "Paper orders over 30 days, all strategies." },
    headline: [
      { label: "Filled orders (30d)", value: 212, unit: null, tone: null },
      { label: "Partial fills", value: 3, unit: null, tone: null },
      { label: "Partial-fill share", value: 0.014, unit: null, tone: null },
      { label: "Impact (notional-weighted)", value: 2.9, unit: "bps", tone: null },
      { label: "ADV participation (median)", value: 0.0038, unit: "fraction", tone: null },
    ],
    reason: null,
    detail: {
      by_strategy: [
        { strategy_id: "main_pipeline", orders: 80, partial_fills: 3, share: 0.0375, impact_bps: 2.9, impact_measured: 52 },
        { strategy_id: "module/momentum", orders: 62, partial_fills: 1, share: 0.016, impact_bps: 3.2, impact_measured: 41 },
        // Extended-hours fills at the touch only: recorded, but no impact charged.
        { strategy_id: "rulearm/s3_entry/limit", orders: 9, partial_fills: 0, share: 0, impact_bps: null, impact_measured: 0 },
      ],
      impact_bps: 2.9,
      impact_bps_median: 2.4,
      adv_participation: 0.0038,
      adv_participation_max: 0.05,
      impact_measured: 93,
      impact_recorded: 151,
      impact_reason: null,
    },
  }),
};

/** `GET /diagnostics/sleeve_ic` while M1 collects: unavailable with the blinding reason (never cached). */
export const MOCK_DIAGNOSTIC_SLEEVE_IC_WITHHELD: DiagnosticCard = fe2Card("sleeve_ic", {
  available: false,
  reason:
    "Withheld until M1's read is frozen (docs/experiments/m1_module_sleeves.md; operator, 2026-11-27): this card compares each module sleeve's recent trades with the control, and its window holds only trips that are M1's sample. The live IC side is on the dynamic-weights panel.",
  detail: { m1_blinding: { blinded: true, basis: "seen_before_m1", as_of_cutoff: "2026-11-27", m1_read_state: "not_frozen" } },
});

// ── Paper lab scoreboard (GET /strategy/lab-scoreboard) ──────────────────────────────────────
// Healthy (every status, every no-peek branch), degraded (the Experiments sources down) and the
// route's own fallback. A row's `realized_pnl` is null with a reason everywhere the no-peek rules
// apply: rule-study and lab rows, and module sleeves while M1 collects.
const SB_NO_PEEK_NOTE =
  "Paper results: rule-study, lab, options, agent and forecast rows show counts and status only. Outcomes, arm comparisons and P&L stay hidden until each study's pre-registered read is frozen (docs/experiments/README.md Rules, lab_README.md). A lab row's backtest result is shown once it is final; module-sleeve P&L stays hidden until M1's read is frozen.";
const SB_STUDY_PNL =
  "withheld: per-arm results exist only in the study's frozen read (Rule Tests); counts and status only before it";
const SB_LAB_PNL = "paper result withheld until the group's pre-registered read (docs/experiments/lab_README.md, no-peeking rule)";
const SB_M1_PNL =
  "withheld until M1's read is frozen (docs/experiments/m1_module_sleeves.md, operator answer 5); counts only";

function sbRow(over: Partial<LabScoreboardRow> & Pick<LabScoreboardRow, "id" | "kind" | "label">): LabScoreboardRow {
  return {
    group: null,
    sleeve_id: null,
    tests: null,
    control: null,
    is_control: false,
    status: "collecting",
    status_reason: null,
    n_closed: null,
    n_open: null,
    n_unit: null,
    counts_reason: null,
    sample: null,
    planned: null,
    realized_pnl: null,
    realized_pnl_reason: null,
    readable_on: { date: null, kind: null, latest: null, reason: "no read date available" },
    reads: [],
    verdict: null,
    verdict_reason: null,
    skip_reason: null,
    skip_note: null,
    skip_session_date: null,
    arms: [],
    facts: [],
    backtest: null,
    paper_reads: [],
    doc_path: null,
    ...over,
  };
}

const SB_SWITCHES: Record<string, LabScoreboardSection["switches"]> = {
  main_pipeline: [],
  forward_test: [{ setting: "FORWARD_TEST_ENABLED", label: "Forward-test sleeves", enabled: true }],
  module_sleeve: [{ setting: "MODULE_SLEEVES_ENABLED", label: "Module sleeves", enabled: true }],
  rule_study: [
    { setting: "RULE_STUDIES_ENABLED", label: "Rule-study shadow ledger", enabled: true },
    { setting: "RULE_ARM_SLEEVES_ENABLED", label: "Entry-rule paper sleeves", enabled: true },
  ],
  lab: [
    { setting: "PAPER_LAB_LEDGER_ENABLED", label: "Lab ledger", enabled: true },
    { setting: "LAB_SLEEVES_ENABLED", label: "Lab sleeves", enabled: null },
  ],
  standalone_study: [
    { setting: "OPTIONS_SHADOW_ENABLED", label: "Options study", enabled: true },
    { setting: "AGENT_PAPER_ENABLED", label: "Agent test", enabled: true },
  ],
};

const SB_LAB_READ_FIDELITY = "2027-02-26";
const SB_LAB_READ_EDGE = "2027-11-30";
const SB_LAB_AFTER_FREEZE_REASON =
  "not decided yet: starts paper trading at its first fill after its backtest read freezes and passes the gate; its fidelity and edge reads move from the registered dates by the same amount";
const SB_LAB_READ_REASON =
  "planned; a group whose backtest read is not written into its file by then starts on the first trading day of the month after its read, and its fidelity and edge reads move by the same amount.";

/** Invented numbers in the real block's shape (pilots/lab_backtest_results.py). */
function sbBacktest(over: Partial<LabBacktest> = {}): LabBacktest {
  return {
    state: "not_frozen",
    reason: "the backtest has not been read yet",
    outcome: null,
    treatment: null,
    control: null,
    metric: null,
    p_bar: null,
    diff_annualized: null,
    ci90_low: null,
    ci90_high: null,
    p_better: null,
    p_worse: null,
    start: null,
    end: null,
    years: null,
    sharpe_treatment: null,
    sharpe_control: null,
    checks: [],
    guards_as_of: null,
    guards_label: null,
    caveat: null,
    gap_flattered: false,
    ...over,
  };
}

function sbChecks(beats: [boolean, string], holm: [boolean | null, string], lottery: [boolean | null, string]): LabBacktest["checks"] {
  return [
    { id: "gate_treatment", label: "The idea passes the quality gate", passes: true, detail: "Sharpe 0.80; DSR 0.999; worst drop -24.0%; SPY's on the same days -34.0%" },
    { id: "gate_control", label: "Its control passes the quality gate", passes: true, detail: "Sharpe 0.70; DSR 0.998; worst drop -25.0%; SPY's on the same days -34.0%" },
    { id: "beats_control", label: "Beats its control (one-sided p below 0.05)", passes: beats[0], detail: beats[1] },
    { id: "holm", label: "Survives testing many ideas (Holm)", passes: holm[0], detail: holm[1] },
    { id: "lottery", label: "Beats 90% of random strategies", passes: lottery[0], detail: lottery[1] },
  ];
}

const SB_FROZEN: Partial<LabBacktest> = {
  state: "frozen",
  reason: null,
  metric: "return_difference",
  p_bar: 0.05,
  start: "2010-01-04",
  end: "2026-11-27",
  years: 16.9,
  sharpe_treatment: 0.8,
  sharpe_control: 0.7,
  guards_as_of: "2026-12-20T07:30:00+00:00",
  guards_label: "final",
  caveat: "candidates are symbols that exist today; see lab_README.md rule 1",
};

/** Every state: passed, not passed, waiting for its family, no answer, closed, the benchmark, an
 *  unreadable file and (the default) not read yet; L17 has its own stricter bar. */
const SB_BACKTESTS: Record<string, LabBacktest> = {
  L4: sbBacktest({
    ...SB_FROZEN, outcome: "not_passed", treatment: "trend", control: "sixty_forty", diff_annualized: -0.01, ci90_low: -0.04, ci90_high: 0.02,
    p_better: 0.7, p_worse: 0.3, caveat: "the ten ETFs were chosen in 2026; any hindsight in that choice favours the trend arm", gap_flattered: true,
    checks: sbChecks([false, "p 0.7000"], [false, "p 0.7000 against 0.0125, 8 studies in the family"], [true, "+6.0% a year over its benchmark, against a bar of +5.0%"]),
  }),
  L1: sbBacktest({
    ...SB_FROZEN, outcome: "not_passed", treatment: "managed", control: "raw", diff_annualized: -0.04, ci90_low: -0.07, ci90_high: -0.01,
    p_better: 0.985, p_worse: 0.015,
    checks: sbChecks([false, "p 0.9850"], [false, "p 0.9850 against 0.0500, 8 studies in the family"], [false, "-3.0% a year over its benchmark, against a bar of +5.0%"]),
  }),
  L3: sbBacktest({
    ...SB_FROZEN, outcome: "passed", treatment: "quality", control: "multifactor", diff_annualized: 0.06, ci90_low: 0.03, ci90_high: 0.09,
    p_better: 0.002, p_worse: 0.998,
    checks: sbChecks([true, "p 0.0020"], [true, "p 0.0020 against 0.0063, 8 studies in the family"], [true, "+8.0% a year over its benchmark, against a bar of +5.0%"]),
  }),
  L5: sbBacktest({ state: "unavailable", reason: "the saved result is unreadable" }),
  L6: sbBacktest({
    ...SB_FROZEN, outcome: "pending", treatment: "low_vol", control: "equal_weight", metric: "alpha", diff_annualized: 0.03, ci90_low: 0.01, ci90_high: 0.05,
    p_better: 0.02, p_worse: 0.98, guards_label: "provisional (3 of 8 frozen)",
    checks: sbChecks(
      [true, "p 0.0200"],
      [null, "p 0.0200 against 0.0071, 8 studies in the family; not final until the whole family is read"],
      [null, "unavailable: L9's read is not frozen yet"]
    ),
  }),
  L8: sbBacktest({
    ...SB_FROZEN, outcome: "not_measurable", reason: "an arm never held a name", treatment: "cheap", control: "equal_weight",
    start: null, end: null, years: null, sharpe_treatment: null, sharpe_control: null,
    checks: sbChecks([false, ""], [null, "not measured"], [null, "not measured"]).map((c) =>
      c.id === "beats_control" ? { ...c, passes: null, detail: "an arm never held a name" } : c
    ),
  }),
  L9: sbBacktest({ state: "benchmark", reason: "the luck benchmark the other studies are measured against: it cannot pass or fail" }),
  L10: sbBacktest({ state: "closed", reason: "closed on 2026-12-02 before any backtest: too few companies had net insider buying (a median of 23 a quarter, 25 required)" }),
  L17: sbBacktest({
    ...SB_FROZEN, outcome: "not_passed", treatment: "patient_losers", control: "losers", p_bar: 0.05 / 3, diff_annualized: 0.02,
    ci90_low: 0, ci90_high: 0.04, p_better: 0.03, p_worse: 0.97,
    checks: sbChecks([false, "p 0.0300"], [false, "p 0.0300 against 0.0167, 1 study in the family"], [true, "+6.0% a year over its benchmark, against a bar of +5.0%"]).map((c) =>
      c.id === "beats_control" ? { ...c, label: "Beats its control (one-sided p below 0.0167)" } : c
    ),
  }),
};

function sbLabStudy(
  id: string,
  title: string,
  arms: Array<[string, "control" | "treatment"]>,
  group: string,
  control: string | null,
  over: Partial<LabScoreboardRow> = {}
): LabScoreboardRow {
  return sbRow({
    id,
    kind: "lab",
    label: `${id}: ${title}`,
    group: "studies",
    tests: `${title} (${arms.map(([a]) => a).join(" vs ")}).`,
    control: control
      ? { id: control, label: control, reason: "paper results are read against it at the pre-registered read; no comparison before" }
      : { id: null, label: null, reason: "no paper control: backtest only" },
    status: "not_started",
    status_reason: `${id}: paper from 2026-12-01 if both arms pass the gate`,
    n_closed: 0,
    n_open: 0,
    n_unit: "trades",
    planned: "the full backtest, and 12 months of paper days",
    realized_pnl_reason: arms.length ? SB_LAB_PNL : "backtest only: no paper sleeve, so no paper P&L",
    backtest: SB_BACKTESTS[id] ?? sbBacktest(),
    readable_on: { date: SB_LAB_READ_FIDELITY, kind: "fidelity read", latest: SB_LAB_READ_EDGE, reason: SB_LAB_READ_REASON },
    reads: [
      { kind: "fidelity read", date: SB_LAB_READ_FIDELITY },
      { kind: "edge read", date: SB_LAB_READ_EDGE },
    ],
    doc_path: `docs/experiments/${group}.md`,
    arms: arms.map(([a, role]) => ({
      arm: a,
      sleeve_id: `lab/${group}/${a}`,
      role,
      n_closed: 0,
      n_open: 0,
      n_unit: "trades",
      status: "not_started",
      status_reason: null,
    })),
    ...over,
  });
}

const SB_LAB_ROWS: LabScoreboardRow[] = [
  sbLabStudy("L1", "risk-managed momentum", [["raw", "control"], ["managed", "treatment"]], "l1_momentum", "lab/l1_momentum/raw"),
  sbLabStudy("L2", "a gradient-boosted ranker on a stacked monthly panel", [["blend", "control"], ["gbm", "treatment"]], "l2_ml_ranker", "lab/l2_ml_ranker/blend", {
    status_reason: "L2: paper from 2027-02-01 only if both arms pass the gate and the IC gate passes",
    readable_on: { date: "2027-05-03", kind: "fidelity read", latest: "2028-02-01", reason: SB_LAB_READ_REASON },
    reads: [
      { kind: "fidelity read", date: "2027-05-03" },
      { kind: "edge read", date: "2028-02-01" },
    ],
  }),
  sbLabStudy("L3", "a sector-neutral quality tilt", [["multifactor", "control"], ["quality", "treatment"]], "l3_quality", "lab/l3_quality/multifactor"),
  sbLabStudy("L4", "trend following across asset-class ETFs", [["sixty_forty", "control"], ["trend", "treatment"]], "l4_etf_trend", "lab/l4_etf_trend/sixty_forty", {
    status_reason: "L4: paper from 2027-01-04 if both arms pass the gate",
    readable_on: { date: "2027-04-01", kind: "fidelity read", latest: "2028-01-03", reason: SB_LAB_READ_REASON },
    reads: [
      { kind: "fidelity read", date: "2027-04-01" },
      { kind: "edge read", date: "2028-01-03" },
    ],
  }),
  sbLabStudy("L5", "short-term reversal", [["losers", "treatment"]], "l5_short_term_reversal", "lab/control/equal_weight"),
  sbLabStudy("L6", "low volatility", [["low_vol", "treatment"]], "l6_low_volatility", "lab/control/equal_weight"),
  // Operator decision 3 (2026-11-30): L7 and L8 start at their first fill after their read
  // freezes and passes, so they have no read date until eligibility decides them (honest fixture).
  sbLabStudy("L7", "post-earnings-announcement drift", [["all_reporters", "control"], ["top_surprise", "treatment"]], "l7_earnings_drift", "lab/l7_earnings_drift/all_reporters", {
    status_reason: "L7 starts paper trading at its first fill after its backtest read freezes and passes the gate; its fidelity and edge reads move from the registered dates by the same amount, only if both arms pass the gate",
    readable_on: { date: null, kind: null, latest: null, reason: SB_LAB_AFTER_FREEZE_REASON },
    reads: [],
  }),
  sbLabStudy("L8", "sector-neutral value (earnings yield)", [["cheap", "treatment"]], "l8_value", "lab/control/equal_weight", {
    status_reason: "L8 starts paper trading at its first fill after its backtest read freezes and passes the gate; its fidelity and edge reads move from the registered dates by the same amount, only if the treatment arm and lab/control/equal_weight both pass the gate",
    readable_on: { date: null, kind: null, latest: null, reason: SB_LAB_AFTER_FREEZE_REASON },
    reads: [],
  }),
  sbLabStudy("L17", "lower-turnover short-term reversal", [["patient_losers", "treatment"]], "l17_low_turnover_reversal", "lab/l5_short_term_reversal/losers", {
    status_reason: "L17: paper from 2027-01-04 only if the treatment arm and lab/l5_short_term_reversal/losers both pass the gate",
    readable_on: { date: "2027-04-01", kind: "fidelity read", latest: "2028-01-03", reason: SB_LAB_READ_REASON },
    reads: [
      { kind: "fidelity read", date: "2027-04-01" },
      { kind: "edge read", date: "2028-01-03" },
    ],
  }),
  sbLabStudy("L9", "the random-strategy lottery (luck benchmark)", [], "l9_random_lottery", null, {
    tests: "the random-strategy lottery (luck benchmark) (backtest only).",
    status: "backtest_only",
    status_reason: "backtest only: this study has no paper sleeve",
    n_closed: null,
    n_open: null,
    counts_reason: "no paper sleeve",
    planned: null,
    readable_on: { date: null, kind: null, latest: null, reason: "no paper read planned" },
    reads: [],
    arms: [],
  }),
  sbLabStudy("L10", "insider purchase and selling counts (entry tilt and exit flag)", [], "l10_insider", null, {
    tests: "insider purchase and selling counts (entry tilt and exit flag) (backtest only).",
    status: "backtest_only",
    status_reason: "backtest only: this study has no paper sleeve",
    n_closed: null,
    n_open: null,
    counts_reason: "no paper sleeve",
    planned: null,
    readable_on: { date: null, kind: null, latest: null, reason: "no paper read planned" },
    reads: [],
    arms: [],
  }),
  ...(["equal_weight", "random"] as const).map((c) =>
    sbRow({
      id: `lab/control/${c}`,
      kind: "lab",
      label: `lab/control/${c}`,
      group: "controls",
      sleeve_id: `lab/control/${c}`,
      tests: c === "equal_weight" ? "Shared control: every universe member, equal weight, monthly." : "Shared control: 100 random names, monthly: a sanity floor for every stock group, never a primary comparison.",
      is_control: true,
      control: { id: null, label: "this row is the control", reason: c === "equal_weight" ? "primary for L5, L6, L8; also used by L7, L9, L11, L12, L13, L14, L15, L16, L17, L18, L19, L20" : "sanity floor; also used by L1, L2, L3, L5, L6, L7, L8, L11, L12, L13, L14, L15, L16, L17, L18, L19, L20" },
      status: "not_started",
      status_reason: "paper from 2026-12-01",
      n_closed: 0,
      n_open: 0,
      n_unit: "trades",
      realized_pnl_reason: SB_LAB_PNL,
      readable_on: { date: null, kind: null, latest: null, reason: "a shared control has no read of its own" },
      doc_path: "docs/experiments/lab_README.md",
    })
  ),
];

/** F1 and F2 (pilots/lab_scoreboard.py::_forecast_row): F1 before its read, F2 after it. */
const SB_FORECAST_ROWS: LabScoreboardRow[] = [
  sbRow({
    id: "F1", kind: "standalone_study", label: "F1: better volatility forecasts",
    tests: "Do other volatility models forecast the next five days better than the one Stockpy uses today?",
    control: { id: null, label: "gjr (the live model)", reason: null },
    status: "not_started", status_reason: "scored once, on its read date", counts_reason: "a forecast study: no trades",
    realized_pnl_reason: "a forecast study: nothing is traded",
    readable_on: { date: "2027-01-15", kind: "read", latest: null, reason: "its registered read, on or after this date" },
    reads: [{ kind: "read", date: "2027-01-15" }],
    doc_path: "docs/experiments/f1_volatility.md",
  }),
  sbRow({
    id: "F2", kind: "standalone_study", label: "F2: better price-forecast bands",
    tests: "Do self-correcting bands hold the real price 90% of the time, as a 90% band should?",
    control: { id: null, label: "mc (today's bands)", reason: null },
    status: "decided", status_reason: "its result is saved; see the study file", counts_reason: "a forecast study: no trades",
    realized_pnl_reason: "a forecast study: nothing is traded",
    readable_on: { date: "2027-01-15", kind: "read", latest: null, reason: "its registered read, on or after this date" },
    reads: [{ kind: "read", date: "2027-01-15" }],
    doc_path: "docs/experiments/f2_bands.md",
  }),
];

function sbArm(arm: string, role: "control" | "treatment", closed: number, open: number, extra: Partial<LabScoreboardRow["arms"][number]> = {}): LabScoreboardRow["arms"][number] {
  return { arm, role, n_closed: closed, n_open: open, n_unit: "legs", status: "collecting", paper_sleeve: null, verdict: null, verdict_reason: null, ...extra };
}

function sbSummary(sections: LabScoreboardSection[]): LabScoreboardSnapshot["summary"] {
  const by: LabScoreboardSnapshot["summary"]["by_status"] = {};
  let tests = 0;
  for (const sec of sections) {
    for (const r of sec.rows) {
      if (r.is_control) continue;
      tests += 1;
      by[r.status] = (by[r.status] ?? 0) + 1;
    }
  }
  return { tests, by_status: by };
}

// O1 before its first trade (recording already) and A1 mid-study, with a missed day and an unknown
// count: the two shapes pilots/lab_scoreboard.py::_options_row / _agent_row send.
const SB_STANDALONE_PNL = "withheld until the study's pre-registered read; counts and status only before it";
function sbStudyArm(arm: string, role: "control" | "treatment", closed: number, open: number): LabScoreboardRow["arms"][number] {
  return sbArm(arm, role, closed, open, { n_unit: "trades", status: null, status_reason: null });
}
const SB_STANDALONE_ROWS: LabScoreboardRow[] = [
  sbRow({
    id: "O1",
    kind: "standalone_study",
    label: "O1: selling SPY options (no cash, no orders)",
    tests:
      "Whether selling SPY puts, or put spreads, at real quoted prices earns more per trade than holding SPY shares with the same market exposure over the same days.",
    control: { id: null, label: "SPY shares with the same exposure", reason: "fixed when each trade opens, and charged interest on its cost" },
    status: "not_started",
    status_reason: "no trade opens before 2027-01-04; option prices are already being recorded",
    n_closed: 0,
    n_open: 0,
    n_unit: "trades",
    sample: { n: 0, planned_n: 24, unit: "put trades", basis: "closed put trades needed for the read" },
    planned: "24 closed put trades",
    realized_pnl_reason: SB_STANDALONE_PNL,
    readable_on: { date: null, kind: "verdict", latest: "2029-01-31", reason: "after 24 closed put trades or on the latest date, whichever comes first" },
    reads: [{ kind: "verdict", date: "2029-01-31" }],
    arms: [sbStudyArm("put", "treatment", 0, 0), sbStudyArm("spread", "treatment", 0, 0)],
    facts: [
      { label: "Days recorded", value: 3, reason: "2026-12-23 to 2026-12-28" },
      { label: "Days missed", value: 0, reason: null },
      { label: "Decisions missed", value: 0, reason: null },
      { label: "Exited, result pending", value: 0, reason: null },
    ],
    doc_path: "docs/experiments/o1_options_shadow.md",
  }),
  sbRow({
    id: "A1",
    kind: "standalone_study",
    label: "A1: an AI agent's stock picks (paper only)",
    tests:
      "Whether an AI agent that reads the news picks better from the platform's daily candidates than simply taking the highest scores.",
    control: {
      id: "agent/twin",
      label: "the twin: same candidates, picked by score",
      reason: "same cash, limits and exits; compared only at the pre-registered read",
    },
    status: "collecting",
    n_closed: 5,
    n_open: 13,
    n_unit: "trades",
    sample: { n: 11, planned_n: 252, unit: "usable days", basis: "days on which both arms had a value" },
    planned: "252 usable days, then a second and last look at 504 if the first is inconclusive; an operations-only health check after 63",
    realized_pnl_reason: SB_STANDALONE_PNL,
    readable_on: { date: "2028-01-06", kind: "verdict", latest: null, reason: "projected; every day without a usable value moves it a day later" },
    reads: [
      { kind: "health check", date: "2027-04-08" },
      { kind: "verdict", date: "2028-01-06" },
    ],
    arms: [sbStudyArm("agent/picks", "treatment", 2, 5), sbStudyArm("agent/twin", "control", 3, 8)],
    facts: [
      { label: "Days without a usable value", value: 2, reason: "2027-01-08, 2027-01-13" },
      { label: "Days without a valid answer", value: 1, reason: "2027-01-13" },
      { label: "Answers not used", value: 0, reason: null },
    ],
    doc_path: "docs/experiments/a1_agent_picks.md",
  }),
];

export const MOCK_LAB_SCOREBOARD: LabScoreboardSnapshot = {
  generated_at: "2026-11-30T15:00:00+00:00",
  no_peek_note: SB_NO_PEEK_NOTE,
  track_record: { closed: 38, target: 50, kelly_pace: MOCK_EXPERIMENTS.track_record.kelly_pace, reason: null },
  summary: { tests: 0, by_status: {} }, // replaced below by sbSummary
  sources: {
    experiments: { ok: true, reason: null },
    rule_studies: { ok: true, reason: null },
    module_targets: { ok: true, reason: null },
    options_shadow: { ok: true, reason: null },
    agent_paper: { ok: true, reason: null },
    lab_backtests: { ok: true, reason: null },
    forecast_studies: { ok: true, reason: null },
  },
  error: null,
  sections: [
    {
      kind: "main_pipeline",
      label: "Main pipeline",
      blurb: "The live paper strategy. Its closed trades are the paper track record.",
      available: true,
      reason: null,
      switches: SB_SWITCHES.main_pipeline,
      rows: [
        sbRow({
          id: "main_pipeline",
          kind: "main_pipeline",
          label: "main_pipeline",
          sleeve_id: "main_pipeline",
          tests: "The live paper strategy: every pipeline decision, sized and gated as in production. Its closed trades are the paper track record.",
          control: { id: null, label: null, reason: "no control: it is the live strategy" },
          status: "collecting",
          n_closed: 38,
          n_open: 2,
          n_unit: "trades",
          sample: { n: 38, planned_n: 50, unit: "trades", basis: "paper track-record target (the freeze count)" },
          realized_pnl: 212.4,
          realized_pnl_reason: "over 38 closed round trips (paper_outcomes)",
          readable_on: {
            date: "2026-12-18",
            kind: "kelly_sample",
            latest: null,
            reason: "the date the Kelly sample is projected to fill; the 50-trade target itself has no projected date (no pace model)",
          },
        }),
      ],
    },
    {
      kind: "forward_test",
      label: "Forward tests",
      blurb: "Every variant of the SPY timing strategies, paper-traded as its own sleeve and compared with its backtest.",
      available: true,
      reason: null,
      switches: SB_SWITCHES.forward_test,
      rows: [
        ["macd_trend", "macd-trend/MACD_LongOnly", 3, 0, 212.4, null],
        ["macd_trend", "macd-trend/MACD_Gated", 11, 1, 88.1, null],
        ["rsi2_mean_reversion", "dip-buyer/RSI2_Gated", 0, 1, null, "no closed trades yet"],
      ].map(([group, sid, closed, open, pnl, why]) =>
        sbRow({
          id: sid as string,
          kind: "forward_test",
          label: sid as string,
          group: group as string,
          sleeve_id: sid as string,
          tests: `Whether the ${(sid as string).split("/")[1]} variant of the ${group} strategy, paper-traded as its own sleeve, earns what its backtest said.`,
          control: { id: null, label: "its own backtest", reason: "forward-test sleeves are compared with their backtest, not a control sleeve" },
          status: (closed as number) >= 10 ? "ready" : "collecting",
          status_reason: (closed as number) >= 10 ? "min_n.sharpe reached: sharpe_proxy is measurable (not a read point)" : null,
          n_closed: closed as number,
          n_open: open as number,
          n_unit: "trades",
          sample: { n: closed as number, planned_n: 10, unit: "trades", basis: "min_n.sharpe (paper_outcomes' minimum n for sharpe_proxy; not a pre-registered sample size)" },
          realized_pnl: pnl as number | null,
          realized_pnl_reason: (why as string | null) ?? null,
          readable_on: { date: null, kind: "min_sample", latest: null, reason: "no projected date for this family (no pace model)" },
        })
      ),
    },
    {
      kind: "module_sleeve",
      label: "Module sleeves",
      blurb: "Each signal module's top picks against a seeded random-entry control (study M1).",
      available: true,
      reason: null,
      switches: SB_SWITCHES.module_sleeve,
      study: {
        study_id: "m1_module_sleeves",
        read_state: "collecting",
        read_state_detail: null,
        hard_stop: "2027-11-26",
        planned_n: 120,
        floor_n: 60,
        first_entry_date: "2026-11-28",
        doc_path: "docs/experiments/m1_module_sleeves.md",
      },
      rows: [
        ["module/momentum", 31, 3, 7, null, "collecting"],
        ["module/value", 4, 1, 2, null, "collecting"],
        ["module/quality", 0, 0, 0, "no scored universe this cycle", "skipped"],
        ["module/control_random", 12, 2, 9, null, "control"],
      ].map(([sid, closed, open, trips, skip, status]) =>
        sbRow({
          id: sid as string,
          kind: "module_sleeve",
          label: sid as string,
          group: "module sleeves",
          sleeve_id: sid as string,
          tests:
            status === "control"
              ? "The seeded random-entry control every module sleeve is compared with."
              : `Whether the ${(sid as string).split("/")[1]} signal module's top-scored names beat random entries.`,
          is_control: status === "control",
          control:
            status === "control"
              ? { id: null, label: "this row is the control", reason: "this row is the control" }
              : { id: "module/control_random", label: "module/control_random", reason: "excess over the control is withheld until M1's read is frozen" },
          status: status as LabScoreboardRow["status"],
          status_reason: skip ? `latest session (2026-11-27): ${skip}; no position has been opened yet` : null,
          n_closed: closed as number,
          n_open: open as number,
          n_unit: "trades",
          sample: { n: trips as number, planned_n: 120, unit: "trades", basis: "M1 qualifying trips toward the planned n per sleeve (docs/experiments/m1_module_sleeves.md)" },
          planned: "120 trips per sleeve (floor 60)",
          realized_pnl_reason: SB_M1_PNL,
          readable_on: { date: "2027-03-12", kind: "projected", latest: "2027-11-26", reason: null },
          skip_reason: (skip as string | null) ?? null,
          skip_session_date: skip ? "2026-11-27" : null,
          doc_path: "docs/experiments/m1_module_sleeves.md",
        })
      ),
    },
    {
      kind: "rule_study",
      label: "Rule studies",
      blurb: "Pre-registered studies of one trading rule each, run as zero-capital shadow legs and, for entry rules, paper sleeves.",
      available: true,
      reason: null,
      switches: SB_SWITCHES.rule_study,
      slots: { max: 5, held: 2 },
      rows: [
        sbRow({
          id: "s2_atr_stop",
          kind: "rule_study",
          label: "S2: the ATR stop multiple (2.0 / 2.5 / 3.5)",
          group: "exit",
          tests: "S2: the ATR stop multiple (2.0 / 2.5 / 3.5). Control arm A.",
          control: { id: "s2_atr_stop/A", label: "arm A = live setting PAPER_PIPELINE_ATR_STOP_MULTIPLE (2.5)", reason: "arm comparison is read only from the frozen read (Rule Tests)" },
          status: "decided",
          status_reason: "frozen read of 2026-12-20 ET",
          n_closed: 61,
          n_open: 12,
          n_unit: "legs",
          sample: { n: 100, planned_n: 100, unit: "entries", basis: "pre-registered planned_entries (read point)" },
          realized_pnl_reason: SB_STUDY_PNL,
          readable_on: { date: "2026-12-20", kind: "frozen", latest: "2027-05-26", reason: "the read is frozen; results are on Rule Tests" },
          doc_path: "docs/experiments/s2_atr_stop.md",
          arms: [
            sbArm("A", "control", 61, 12, { verdict: "CONTROL", verdict_reason: "the control arm", status: "decided" }),
            sbArm("B", "treatment", 61, 12, { verdict: "NO_EDGE", verdict_reason: "lower bound below zero", status: "decided" }),
            sbArm("C", "treatment", 61, 12, { verdict: "NO_EDGE", verdict_reason: "lower bound below zero", status: "decided" }),
          ],
        }),
        sbRow({
          id: "s3_entry_rules",
          kind: "rule_study",
          label: "S3: entry rules",
          group: "entry",
          tests: "S3: entry rules. Control arm A.",
          control: { id: "s3_entry_rules/A", label: "arm A = live setting PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", reason: "arm comparison is read only from the frozen read (Rule Tests)" },
          status: "paused",
          status_reason: "control setting drifted: PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY is not the arm-A value",
          n_closed: 6,
          n_open: 3,
          n_unit: "legs",
          sample: { n: 2, planned_n: 60, unit: "sessions", basis: "pre-registered planned_days (read point)" },
          realized_pnl_reason: SB_STUDY_PNL,
          readable_on: { date: null, kind: "projected", latest: "2027-05-26", reason: "too few sessions to project a date: 2 in the last 28 days" },
          doc_path: "docs/experiments/s3_entry_rules.md",
          arms: [
            sbArm("A", "control", 6, 3, { paper_sleeve: { sleeve_id: "rulearm/s3_entry_rules/A", n_closed: 2, n_open: 1 }, status: "paused" }),
            sbArm("B", "treatment", 5, 2, { paper_sleeve: { sleeve_id: "rulearm/s3_entry_rules/B", n_closed: 1, n_open: 1 }, status: "paused" }),
          ],
        }),
        sbRow({
          id: "s4_extended_hours_entries",
          kind: "rule_study",
          label: "S4: defer extended-hours BUYs to the next regular open",
          group: "deferral",
          tests: "S4: defer extended-hours BUYs to the next regular open. Control arm A.",
          control: { id: "s4_extended_hours_entries/A", label: "arm A = live setting PAPER_PIPELINE_EXTENDED_HOURS_DEFERRAL", reason: "arm comparison is read only from the frozen read (Rule Tests)" },
          status: "ready",
          status_reason: "read point reached (planned entries); not frozen yet: the daily report freezes it. No results are shown until then.",
          n_closed: 31,
          n_open: 0,
          n_unit: "legs",
          sample: { n: 30, planned_n: 30, unit: "entries", basis: "pre-registered planned_entries (read point)" },
          realized_pnl_reason: SB_STUDY_PNL,
          readable_on: { date: null, kind: "read_point", latest: "2027-05-26", reason: "read point reached; the next daily report freezes the read" },
          doc_path: "docs/experiments/s4_extended_hours_entries.md",
          arms: [sbArm("A", "control", 31, 0, { status: "ready" }), sbArm("B", "treatment", 22, 0, { status: "ready" })],
        }),
        sbRow({
          id: "s6_sizing",
          kind: "rule_study",
          label: "S6: Kelly lower-bound weight against the flat probe weight",
          group: "queued",
          tests: "S6: Kelly lower-bound weight against the flat probe weight",
          control: { id: null, label: null, reason: "set when the study activates" },
          status: "not_started",
          status_reason: "queue state queued: waiting_for_slot; waiting_for:s4_extended_hours_entries (read not frozen)",
          n_unit: "legs",
          counts_reason: "the study has not started: no shadow legs",
          realized_pnl_reason: SB_STUDY_PNL,
          readable_on: { date: null, kind: null, latest: null, reason: "not collecting yet: no read date until the study activates" },
          doc_path: "docs/experiments/s6_sizing.md",
        }),
        sbRow({
          id: "s5_exit_rules",
          kind: "rule_study",
          label: "S5: trailing stop and time stop against the 2.5x ATR stop",
          group: "queued",
          tests: "S5: trailing stop and time stop against the 2.5x ATR stop",
          control: { id: null, label: null, reason: "set when the study activates" },
          status: "not_started",
          status_reason: "queue state queued: collection_not_built",
          n_unit: "legs",
          counts_reason: "the study has not started: no shadow legs",
          realized_pnl_reason: SB_STUDY_PNL,
          readable_on: { date: null, kind: null, latest: null, reason: "not collecting yet: no read date until the study activates" },
          doc_path: "docs/experiments/s5_exit_rules.md",
        }),
      ],
    },
    {
      kind: "lab",
      label: "Paper lab",
      blurb: "The lab's pre-registered strategy studies in their own paper ledger, against shared controls.",
      available: true,
      reason: "The lab ledger has not started.",
      switches: SB_SWITCHES.lab,
      ledger: { started: false, start_date: "2026-12-01", arm_cash: 5000 },
      price_checks: {
        open: 12,
        unmeasured: 1,
        checked: 1843,
        pending: 27,
        latest_checked_at: "2026-12-26T07:41:00+00:00",
        cases: [
          { symbol: "MOCKA", date: "2026-11-03", adj_return: -0.214, raw_return: -0.006 },
          { symbol: "MOCKB", date: "2024-04-02", adj_return: 0.118, raw_return: -0.004 },
        ],
        reason: null,
      },
      rows: SB_LAB_ROWS,
    },
    {
      kind: "standalone_study",
      label: "Options, agent and forecast studies",
      blurb: "Pre-registered studies outside the lab: selling SPY options, an AI agent's stock picks, and two forecast studies.",
      available: true,
      reason: null,
      switches: SB_SWITCHES.standalone_study,
      rows: [...SB_STANDALONE_ROWS, ...SB_FORECAST_ROWS],
    },
  ],
};

MOCK_LAB_SCOREBOARD.summary = sbSummary(MOCK_LAB_SCOREBOARD.sections);

/** The Experiments sources down: hub sections degrade to a reason, the rule studies keep their
 *  cards with unknown (null, never 0) counts, lab rows are unavailable. */
export const MOCK_LAB_SCOREBOARD_DEGRADED: LabScoreboardSnapshot = (() => {
  const why = "RuntimeError: paper account database unreadable (database is locked)";
  const optionsWhy = "OperationalError: unable to open database file";
  const rules = MOCK_LAB_SCOREBOARD.sections.find((s) => s.kind === "rule_study")!;
  return {
    ...MOCK_LAB_SCOREBOARD,
    track_record: { closed: null, target: null, kelly_pace: null, reason: why },
    summary: { tests: 0, by_status: {} },
    sources: {
      experiments: { ok: false, reason: why },
      rule_studies: { ok: true, reason: null },
      module_targets: { ok: true, reason: null },
      options_shadow: { ok: false, reason: optionsWhy },
      agent_paper: { ok: true, reason: null },
    lab_backtests: { ok: true, reason: null },
    forecast_studies: { ok: true, reason: null },
    },
    sections: [
      {
        ...MOCK_LAB_SCOREBOARD.sections[0],
        available: false,
        reason: why,
        rows: [
          sbRow({
            id: "main_pipeline",
            kind: "main_pipeline",
            label: "main_pipeline",
            sleeve_id: "main_pipeline",
            tests: "The live paper strategy: every pipeline decision, sized and gated as in production. Its closed trades are the paper track record.",
            control: { id: null, label: null, reason: "no control: it is the live strategy" },
            status: "unavailable",
            status_reason: "paper account database unreadable",
            n_unit: "trades",
            counts_reason: "counts unavailable: the Experiments sources could not be read",
            realized_pnl_reason: "paper outcomes unavailable",
            readable_on: { date: null, kind: "kelly_sample", latest: null, reason: "no projected date: readiness unavailable" },
          }),
        ],
      },
      { ...MOCK_LAB_SCOREBOARD.sections[1], available: false, reason: why, rows: [] },
      { ...MOCK_LAB_SCOREBOARD.sections[2], available: false, reason: why, rows: [], study: null },
      {
        ...rules,
        reason: "paper-sleeve and shadow counts need the Experiments sources, which could not be read",
        rows: rules.rows.map((r) =>
          r.status === "not_started"
            ? r
            : {
                ...r,
                n_closed: null,
                n_open: null,
                counts_reason: "shadow leg counts unreadable",
                arms: r.arms.map((a) => ({ ...a, n_closed: null, n_open: null, paper_sleeve: null })),
              }
        ),
      },
      {
        ...MOCK_LAB_SCOREBOARD.sections[4],
        reason: why,
        ledger: null,
        rows: SB_LAB_ROWS.map((r) =>
          r.status === "backtest_only"
            ? r
            : {
                ...r,
                status: "unavailable" as const,
                status_reason: why,
                n_closed: null,
                n_open: null,
                counts_reason: why,
                arms: r.arms.map((a) => ({ ...a, n_closed: null, n_open: null, status: null })),
              }
        ),
      },
      {
        // One study's own records down: the other keeps its row.
        ...MOCK_LAB_SCOREBOARD.sections[5],
        rows: [
          {
            ...SB_STANDALONE_ROWS[0],
            status: "unavailable" as const,
            status_reason: optionsWhy,
            n_closed: null,
            n_open: null,
            counts_reason: "counts unavailable: the study's records could not be read",
            sample: null,
            readable_on: { date: null, kind: null, latest: null, reason: "unknown: the study's records could not be read" },
            arms: [],
            facts: [],
          },
          SB_STANDALONE_ROWS[1],
          ...SB_FORECAST_ROWS,
        ],
      },
    ],
  };
})();

MOCK_LAB_SCOREBOARD_DEGRADED.summary = sbSummary(MOCK_LAB_SCOREBOARD_DEGRADED.sections);

/** The route's own fallback (pilots/lab_scoreboard.py::_empty): every section unavailable. */
export const MOCK_LAB_SCOREBOARD_EMPTY: LabScoreboardSnapshot = {
  generated_at: "2026-11-30T15:00:00+00:00",
  no_peek_note: SB_NO_PEEK_NOTE,
  track_record: { closed: null, target: null, kelly_pace: null, reason: "lab scoreboard unavailable: RuntimeError: boom" },
  summary: { tests: 0, by_status: {} },
  sections: MOCK_LAB_SCOREBOARD.sections.map((s) => ({ ...s, available: false, reason: "lab scoreboard unavailable: RuntimeError: boom", rows: [], switches: [] })),
  sources: {},
  error: "lab scoreboard unavailable: RuntimeError: boom",
};

/** After some paper reads are saved (pilots/lab_paper_read_results.py): a passed and a failed 3-month read, a 12-month
 *  "drop", one unreadable file, and the A1 and O1 reads. The healthy fixture above is before any of them. */
export const MOCK_LAB_SCOREBOARD_READS: LabScoreboardSnapshot = (() => {
  const savedPnl = "not shown on this row; see the saved read below";
  const passed: LabPaperRead = {
    kind: "fidelity",
    title: "3-month fidelity read",
    label: "Passed",
    tone: "good",
    headline: "The live sleeves matched their backtest replay, 2026-12-01 to 2027-02-26.",
    details: [
      "lab/l1_momentum/raw, same holdings: passed (lowest overlap 97.80% on 2027-01-04, 3 rebalance(s); limit above 95% on every rebalance)",
      "lab/l1_momentum/raw, tracking error: passed (tracking error 1.10% a year from 60 observations, 0 missing mark(s); limit below 2% a year)",
    ],
  };
  const reads: Record<string, Partial<LabScoreboardRow>> = {
    L1: {
      status: "collecting",
      status_reason: null,
      paper_reads: [passed],
      readable_on: { date: "2027-11-30", kind: "edge read", latest: "2027-11-30", reason: "planned; it moves with a late backtest read" },
      reads: [{ kind: "edge read", date: "2027-11-30" }],
    },
    L3: {
      status: "collecting",
      status_reason: null,
      paper_reads: [
        {
          kind: "fidelity",
          title: "3-month fidelity read",
          label: "Unreadable",
          tone: "warn",
          headline: "A saved read exists but cannot be read, so nothing is shown for it.",
          details: [],
        },
      ],
    },
    L5: {
      status: "collecting",
      status_reason: null,
      paper_reads: [
        {
          ...passed,
          label: "Failed",
          tone: "warn",
          headline: "The live sleeves did not match their backtest replay, 2026-12-01 to 2027-02-26.",
          details: [
            "lab/l5_short_term_reversal/losers, trading cost: FAILED (charged 2.40 times the estimate over 140 trades; limit 0.5 to 1.5 times the model's estimate)",
          ],
        },
      ],
      readable_on: {
        date: null,
        kind: null,
        latest: null,
        reason:
          "the 3-month read failed; the second read and the 12-month read get their dates once the clock is restarted (scripts/lab_paper_read.py --restart)",
      },
      reads: [],
    },
    L6: {
      status: "decided",
      status_reason: "its 12-month read says drop; nothing changes by itself",
      realized_pnl_reason: savedPnl,
      paper_reads: [
        { ...passed, details: [] },
        {
          kind: "edge",
          title: "12-month read",
          label: "Drop",
          tone: "warn",
          headline:
            "lab/l6_low_volatility/low_vol minus lab/control/equal_weight: -4.2% a year over 251 paper observations (2026-12-01 to 2027-11-30). Nothing changes by itself: the sleeves keep trading until you stop them.",
          details: [
            "its paper d_t is significantly negative",
            "90% range -9.0% to -0.4%; one-sided p: better 0.970, worse 0.030",
            "Sessions without both marks: 0; observations across a gap: 0",
          ],
        },
      ],
      readable_on: { date: null, kind: null, latest: null, reason: "every registered read is saved, below" },
      reads: [],
    },
    A1: {
      status: "decided",
      status_reason: "its read is saved, below",
      realized_pnl_reason: savedPnl,
      paper_reads: [
        {
          kind: "verdict",
          title: "Read, look 1 of 2",
          label: "Not shown to be picking",
          tone: "neutral",
          headline: "The agent did better, not shown to be picking; exposure may explain it.",
          details: [
            "Picks minus twin: +3.1% a year; one-sided p: better 0.0021, worse 0.9979",
            "The same, adjusted for how much each had invested: +0.4% a year; one-sided p: better 0.3100, worse 0.6900",
          ],
        },
      ],
      readable_on: { date: null, kind: null, latest: null, reason: "the read is saved, below" },
      reads: [],
    },
    O1: {
      status: "decided",
      status_reason: "its read is saved, below",
      realized_pnl_reason: savedPnl,
      paper_reads: [
        {
          kind: "numbers",
          title: "Read (numbers only)",
          label: "Numbers saved",
          tone: "neutral",
          headline: "Saved at 24 closed put trades, covering trades closed by 2028-11-17. The study gives no verdict.",
          details: ["put: 24 closed; against SPY per trade: mean +0.21%, median +0.40%, above zero 15 of 24; before financing: mean +0.55%"],
        },
      ],
      readable_on: { date: null, kind: null, latest: null, reason: "the read is saved, below" },
      reads: [],
    },
  };
  const sections = MOCK_LAB_SCOREBOARD.sections.map((s) => ({
    ...s,
    rows: s.rows.map((r) => (reads[r.id] ? { ...r, ...reads[r.id] } : r)),
  }));
  return {
    ...MOCK_LAB_SCOREBOARD,
    generated_at: "2028-12-01T15:00:00+00:00",
    sections,
    summary: sbSummary(sections),
    sources: { ...MOCK_LAB_SCOREBOARD.sources, paper_reads: { ok: true, reason: null } },
  };
})();

/** Browser-check switch: `localStorage.setItem("stockpy.mock.lab_scoreboard", "degraded" | "empty" | "reads")`. */
function labScoreboardMockVariant(): LabScoreboardSnapshot {
  try {
    const v = localStorage.getItem("stockpy.mock.lab_scoreboard");
    if (v === "degraded") return MOCK_LAB_SCOREBOARD_DEGRADED;
    if (v === "empty") return MOCK_LAB_SCOREBOARD_EMPTY;
    if (v === "reads") return MOCK_LAB_SCOREBOARD_READS;
  } catch {
    /* storage blocked: the healthy fixture */
  }
  return MOCK_LAB_SCOREBOARD;
}

// ── GET /system/testing-health (pilots/testing_health.py) ─────────────────────
// Honest fixtures: the healthy one still has a null open count (batch review 13 has no footer),
// the degraded ones carry a failed and a deferred nightly run, a held and an errored lab read,
// a paused lab sleeve whose detail is null (the backend never passes its text on), an
// unavailable track record and a missing batch-review doc; the empty one is the route's own
// fallback (every block unknown with a reason). Step ids are local_ci.py's real ones.
const thAgo = (hours: number) => new Date(Date.now() - hours * 3600 * 1000).toISOString();
const TH_NO_FOOTER = "the doc has no machine-readable open count";

export const MOCK_TESTING_HEALTH: TestingHealth = {
  generated_at: thAgo(0),
  nightly_ci: {
    state: "ok", result: "passed", exit_code: 0, stamp_local: "2026-11-29T20:30:00", age_hours: 9.2,
    in_progress: false, log_name: "nightly_ci_20261129_203000.log", failed_steps: [],
    steps: [{ id: "nightly", status: "PASS" }],
    settings_artifacts: { result: "passed", reason: null }, reason: null,
    host: null, head: "0aa2ab2b3b3a", other: null,
  },
  track_record: { closed: 38, target: 50, open: 4, kelly_projected_date: "2027-01-19", reason: null },
  lab_scheduler: {
    state: "ok", started_at: thAgo(12.6), finished_at: thAgo(12.5), exit_code: 0, age_hours: 12.5,
    counts: { waiting: 6, sleeves_targets_written: 1 }, attention: [], guards_log_last_at: null, reason: null,
  },
  experiment_steps: {
    available: true, reason: null, cycle_finished_at: thAgo(0.4),
    steps: ["rule_shadow", "forward_test", "module_sleeves", "rule_arm_sleeves", "lab_sleeves"].map((name) => ({
      name, status: "ran", error: null,
    })),
  },
  batch_review: {
    available: true, reason: null, number: 13, date: "2026-11-30",
    path: "docs/known_issues/batch_review_13_fixes_2026_11.md",
    findings_raised: 19, findings_listed: 18, open: null, open_reason: TH_NO_FOOTER,
  },
  sources: {
    nightly_ci: { ok: true, reason: null }, track_record: { ok: true, reason: null },
    lab_scheduler: { ok: true, reason: null }, experiment_steps: { ok: true, reason: null },
    batch_review: { ok: true, reason: null },
  },
  error: null,
};

const TH_TRACK_UNAVAILABLE = "track-record gate failed (OperationalError: database is locked)";
const TH_BATCH_MISSING = "no batch review doc found (docs/known_issues/batch_review_<N>_fixes_<YYYY>_<MM>.md)";

export const MOCK_TESTING_HEALTH_DEGRADED: TestingHealth = {
  ...MOCK_TESTING_HEALTH,
  nightly_ci: {
    state: "bad", result: "failed", exit_code: 2, stamp_local: "2026-11-29T20:30:00", age_hours: 9.2,
    in_progress: false, log_name: "nightly_ci_20261129_203000.log", failed_steps: ["nightly"],
    steps: [{ id: "nightly", status: "FAIL" }],
    settings_artifacts: { result: "failed", reason: "exit 4" }, reason: "the nightly suite exited 2",
    host: "Kevins-Mac-Studio", head: "0aa2ab2b3b3a",
    other: { host: null, result: "deferred", age_hours: 10.1, head: null, reason: "deferred: the memory precheck never passed, so nothing ran" },
  },
  track_record: { closed: null, target: null, open: null, kelly_projected_date: null, reason: TH_TRACK_UNAVAILABLE },
  lab_scheduler: {
    state: "bad", started_at: thAgo(12.6), finished_at: thAgo(12.5), exit_code: 1, age_hours: 12.5,
    counts: { held: 1, error: 1, waiting: 4 },
    attention: [
      { study: "l5", kind: "held", detail: "coverage frozen (end 2026-11-27, 3 rebalances short of 500); no return computed" },
      { study: "l7", kind: "error", detail: "coverage pass failed (exit 2); retried next pass" },
    ],
    guards_log_last_at: null, reason: "the last pass reported an error",
  },
  experiment_steps: {
    available: true, reason: null, cycle_finished_at: thAgo(0.4),
    steps: [
      { name: "rule_shadow", status: "ran", error: null },
      { name: "forward_test", status: "failed", error: "OperationalError: database is locked" },
      { name: "module_sleeves", status: "ran", error: null },
      { name: "rule_arm_sleeves", status: "skipped", error: null },
      { name: "lab_sleeves", status: "not_reached", error: null },
    ],
  },
  batch_review: {
    available: false, reason: TH_BATCH_MISSING, number: null, date: null, path: null,
    findings_raised: null, findings_listed: null, open: null, open_reason: null,
  },
  sources: {
    ...MOCK_TESTING_HEALTH.sources,
    track_record: { ok: false, reason: TH_TRACK_UNAVAILABLE },
    batch_review: { ok: false, reason: TH_BATCH_MISSING },
  },
};

/** A deferred nightly run (warn, never green), a paused lab sleeve (detail withheld) and a
 *  stale scheduler pass. */
export const MOCK_TESTING_HEALTH_DEFERRED: TestingHealth = {
  ...MOCK_TESTING_HEALTH,
  nightly_ci: {
    state: "warn", result: "deferred", exit_code: null, stamp_local: "2026-11-29T20:30:00", age_hours: 9.2,
    in_progress: false, log_name: "nightly_ci_20261129_203000.log", failed_steps: null, steps: null,
    settings_artifacts: { result: "skipped", reason: "disabled" },
    reason: "deferred: the memory precheck never passed, so nothing ran",
    host: null, head: null,
    other: { host: null, result: "unknown", age_hours: null, head: null, reason: "another Mac sent a nightly report this app can't read, so it is ignored (not JSON)" },
  },
  lab_scheduler: {
    state: "warn", started_at: thAgo(12.6), finished_at: thAgo(12.5), exit_code: 0, age_hours: 12.5,
    counts: { waiting: 5, sleeves_paused: 1 },
    attention: [{ study: "sleeves", kind: "sleeves_paused", detail: null }],
    guards_log_last_at: "2026-11-28T07:31:00+00:00", reason: "a read is held or a lab sleeve is paused",
  },
};

const TH_EMPTY_REASON = "testing health unavailable: RuntimeError: boom";

/** The route's own fallback (api/pilots_api.py::get_system_testing_health). */
export const MOCK_TESTING_HEALTH_EMPTY: TestingHealth = {
  generated_at: "2026-11-30T15:00:00+00:00",
  nightly_ci: {
    state: "unknown", result: "unknown", exit_code: null, stamp_local: null, age_hours: null, in_progress: null,
    log_name: null, failed_steps: null, steps: null,
    settings_artifacts: { result: null, reason: TH_EMPTY_REASON }, reason: TH_EMPTY_REASON,
    host: null, head: null, other: null,
  },
  track_record: { closed: null, target: null, open: null, kelly_projected_date: null, reason: TH_EMPTY_REASON },
  lab_scheduler: {
    state: "unknown", started_at: null, finished_at: null, exit_code: null, age_hours: null, counts: {},
    attention: [], guards_log_last_at: null, reason: TH_EMPTY_REASON,
  },
  experiment_steps: { available: false, reason: TH_EMPTY_REASON, cycle_finished_at: null, steps: [] },
  batch_review: {
    available: false, reason: TH_EMPTY_REASON, number: null, date: null, path: null,
    findings_raised: null, findings_listed: null, open: null, open_reason: null,
  },
  sources: {},
  error: TH_EMPTY_REASON,
};

/** Browser-check switch: `localStorage.setItem("stockpy.mock.testing_health", "degraded" | "deferred" | "empty")`. */
export function testingHealthMockVariant(): TestingHealth {
  try {
    const v = localStorage.getItem("stockpy.mock.testing_health");
    if (v === "degraded") return MOCK_TESTING_HEALTH_DEGRADED;
    if (v === "deferred") return MOCK_TESTING_HEALTH_DEFERRED;
    if (v === "empty") return MOCK_TESTING_HEALTH_EMPTY;
  } catch {
    /* storage blocked: the healthy fixture */
  }
  return MOCK_TESTING_HEALTH;
}

const fe2MockApi = {
  getTestingHealth: async (): Promise<TestingHealth> => {
    await delay(260);
    return testingHealthMockVariant();
  },
  getExperiments: async (): Promise<ExperimentsSnapshot> => {
    await delay(300);
    return MOCK_EXPERIMENTS;
  },
  getLabScoreboard: async (): Promise<LabScoreboardSnapshot> => {
    await delay(300);
    return labScoreboardMockVariant();
  },
  getExperimentDetail: async (sleeveId: string): Promise<ExperimentDetail> => {
    await delay(300);
    return (
      MOCK_EXPERIMENT_DETAILS[sleeveId] ??
      fe2Detail({
        sleeve_id: sleeveId,
        available: false,
        reason: "Unknown sleeve_id.",
        ledger: null,
        curve_basis: null,
        independence: { effective_n: null, n: null, reason: "Detail unavailable." },
        backtest: { sharpe: null, win_rate: null, reason: "Detail unavailable." },
      })
    );
  },
  getDiagnosticsIndex: async (): Promise<DiagnosticsIndex> => {
    await delay(300);
    return MOCK_DIAGNOSTICS_INDEX;
  },
  getDiagnostic: async (id: string): Promise<DiagnosticCard> => {
    await delay(300);
    // The mock's default M1 state is collecting (MOCK_EXPERIMENTS.m1), so sleeve_ic is withheld
    // as the live backend withholds it; MOCK_DIAGNOSTICS.sleeve_ic is the post-freeze shape.
    if (id === "sleeve_ic") return MOCK_DIAGNOSTIC_SLEEVE_IC_WITHHELD;
    const card = MOCK_DIAGNOSTICS[id];
    if (!card) throw new ApiError("unknown diagnostic", 404);
    return card;
  },
};

// ================= public mock API (shape-identical to client.ts) =================
export const mockApi = {
    getWeeklyDigest: async (): Promise<DigestPayload> => {
      await delay(300);
      return {
        items: [
          // confidence_tier here mirrors pilots/digest_models.py's real,
          // structurally-enforced mapping: "Today's Radar" -> "low",
          // "Sector Gap" -> "medium", "Personalized" -> "high" -- this
          // fixture previously (wrongly) paired "Today's Radar" with
          // "high".
          { symbol: "NVDA", reason: "Highest Multifactor Composite in the tracked universe today (Size Z +2.1, Quality Z +1.9).", selection_type: "Today's Radar", confidence_tier: "low" },
          { symbol: "PG", reason: "Added to balance Consumer Staples exposure.", selection_type: "Sector Gap", confidence_tier: "medium" },
          { symbol: "AAPL", reason: "Based on your recent viewing history.", selection_type: "Personalized", confidence_tier: "high" }
        ],
        generated_at: new Date().toISOString(),
        personalization_active: true,
        reason: null,
      };
    },
    getSignalsRadar: async (limit = 10): Promise<RadarFeedResponse> => {
      await delay(300);
      // A realistic mixed-honesty payload, matching the real live shape
      // observed in output/state_snapshot.json -- not every symbol has every
      // sub-factor z-score computed every cycle (SRET-style below has a real
      // composite but a missing lowvol_z), so this exercises the null-safe
      // reason-string rendering path even in mock mode.
      const all: RadarFeedResponse["items"] = [
        {
          symbol: "NVDA", rank: 1, multifactor_composite: 1.42,
          value_z: -0.3, quality_z: 1.9, lowvol_z: -0.8, size_z: 2.1,
          sector: "Technology", price: 118.4,
          reason: "Highest Multifactor Composite in the tracked universe today (Size Z +2.1, Quality Z +1.9).",
        },
        {
          symbol: "MSFT", rank: 2, multifactor_composite: 1.05,
          value_z: 0.4, quality_z: 1.3, lowvol_z: 0.6, size_z: 1.8,
          sector: "Technology", price: 415.2,
          reason: "#2 by Multifactor Composite in the tracked universe today (Size Z +1.8, Quality Z +1.3).",
        },
        {
          symbol: "JNJ", rank: 3, multifactor_composite: 0.87,
          value_z: 0.6, quality_z: 0.7, lowvol_z: null, size_z: 1.1,
          sector: "Healthcare", price: 156.9,
          reason: "#3 by Multifactor Composite in the tracked universe today (Size Z +1.1, Quality Z +0.7).",
        },
        {
          symbol: "AAPL", rank: 4, multifactor_composite: 0.63,
          value_z: -0.4, quality_z: 1.2, lowvol_z: 0.3, size_z: -1.9,
          sector: "Technology", price: 224.2,
          reason: "#4 by Multifactor Composite in the tracked universe today (Size Z -1.9, Quality Z +1.2).",
        },
        {
          symbol: "XOM", rank: 5, multifactor_composite: 0.5,
          value_z: 1.35, quality_z: -0.2, lowvol_z: 0.75, size_z: -1.55,
          sector: "Energy", price: 118.6,
          reason: "#5 by Multifactor Composite in the tracked universe today (Value Z +1.4, Size Z -1.6).",
        },
      ];
      const capped = Math.max(1, Math.min(limit, 50));
      return {
        as_of: new Date().toISOString(),
        items: all.slice(0, capped),
        reason: null,
      };
    },
    getRuleStudies: async (): Promise<RuleStudiesResponse> => {
      await delay(300);
      if (mockRuleStudiesS5Active()) return MOCK_RULE_STUDIES.lab_s5_active;
      return mockRuleStudiesS4Active() ? MOCK_RULE_STUDIES.lab_s4_active : MOCK_RULE_STUDIES.lab;
    },
    getRuleStudyDetail: async (studyId: string): Promise<RuleStudyDetailResponse> => {
      await delay(250);
      // The S5 scenario has S6 and S5 activated; their details must agree with that queue.
      if (mockRuleStudiesS5Active() && studyId === "s5_exit_rules") return RS_DETAIL_S5_ACTIVE;
      if (mockRuleStudiesS5Active() && studyId === "s6_sizing") return RS_DETAIL_S6_ACTIVE;
      // The default `lab` mock has S4 still queued; its detail must agree with that queue.
      if (studyId === "s4_extended_hours_entries" && !mockRuleStudiesS4Active()) return MOCK_RULE_STUDY_DETAIL_S4_QUEUED;
      const d = MOCK_RULE_STUDY_DETAIL[studyId];
      if (!d) throw new ApiError("No registered rule study", 404);
      return d;
    },
    getRuleStudyPromotions: async (): Promise<RuleStudyPromotionsResponse> => {
      await delay(250);
      return MOCK_RULE_STUDY_PROMOTIONS.empty;
    },
    rollbackRuleStudyPromotion: async (promotionId: number, dryRun: boolean): Promise<RuleStudyRollbackResult> => {
      await delay(300);
      if (dryRun) {
        return { study_id: "s2_atr_stop", status: "would_rollback", reason: "live value still equals the promoted value",
          key: "PAPER_PIPELINE_ATR_STOP_MULTIPLE", value_before: 3.5, value_after: 3.5, promotion_id: promotionId,
          wrote: false, dry_run: true, applies: null };
      }
      return { study_id: "s2_atr_stop", status: "refused",
        reason: "live_changed_since_apply: PAPER_PIPELINE_ATR_STOP_MULTIPLE=3.0 != value written 3.5; roll back by hand",
        promotion_id: promotionId, wrote: false, dry_run: false, applies: null };
    },
    getEntryDecisions: async (since?: string): Promise<EntryDecisionsResponse> => {
      await delay(300);
      // Honest error path: `since === "error"` returns the backend's fail-open payload.
      if (since === "error") return MOCK_ENTRY_DECISIONS.error;
      return MOCK_ENTRY_DECISIONS.withheld;
    },
    getPaperOutcomes: async (since?: string): Promise<PaperOutcomesSnapshot> => {
      await delay(300);
      // Honest error path: `since === "error"` returns the backend's fail-open payload.
      if (since === "error") {
        return {
          generated_at: new Date().toISOString(), since, min_n: null,
          strategies: [], modules: [], forward_tests: [], kelly_pace: null,
          error: "paper outcomes unavailable: ImportError: No module named 'pilots.paper_outcomes'",
        };
      }
      const none = { win_rate: null, expectancy_pct: null, median_hold_days: null, sharpe_proxy: null,
        trades_per_day: null, total_realized_pnl: null, first_trade: null, last_trade: null };
      const attrNone = (n: number, reason: string) => ({
        n, spearman_ic: null, top_tercile_expectancy_pct: null, bottom_tercile_expectancy_pct: null, reason,
      });
      return {
        generated_at: new Date().toISOString(),
        since: since ?? null,
        // M1 is collecting: the module sleeves' figures cover already-seen trips only.
        m1_blinding: MOCK_M1_BLINDING,
        min_n: { stats: 5, sharpe: 10, ic: 10 },
        strategies: [
          { strategy_id: "main_pipeline", family: "main_pipeline", n_closed: 31, n_open: 4,
            win_rate: 0.548, expectancy_pct: 0.0061, median_hold_days: 3.5, sharpe_proxy: 0.82,
            trades_per_day: 0.9, total_realized_pnl: 412.35, first_trade: "2026-10-12", last_trade: "2026-11-21",
            reason: null, excluded: 2 },
          { strategy_id: "module/momentum", family: "module_sleeve", n_closed: 18, n_open: 2,
            win_rate: 0.611, expectancy_pct: 0.0094, median_hold_days: 2, sharpe_proxy: 1.31,
            trades_per_day: 1.4, total_realized_pnl: 96.1, first_trade: "2026-11-03", last_trade: "2026-11-21",
            reason: "5 later round trip(s) withheld until M1's read is frozen; figures are over trips entered on or before 2026-11-27 (already seen)",
            basis: "seen_before_m1", as_of_cutoff: "2026-11-27", n_closed_total: 23, n_withheld: 5 },
          { strategy_id: "module/value", family: "module_sleeve", n_closed: 7, n_open: 1,
            win_rate: 0.429, expectancy_pct: -0.0031, median_hold_days: 4, sharpe_proxy: null,
            trades_per_day: 0.6, total_realized_pnl: -12.8, first_trade: "2026-11-05", last_trade: "2026-11-20",
            reason: "Sharpe proxy needs at least 10 closed trades (n=7)" },
          { strategy_id: "module/sentiment", family: "module_sleeve", n_closed: 2, n_open: 3, ...none,
            reason: "insufficient sample (n=2 closed; stats need at least 5)" },
          { strategy_id: "module/control_random", family: "module_sleeve", n_closed: 21, n_open: 2,
            win_rate: 0.476, expectancy_pct: 0.0008, median_hold_days: 2.5, sharpe_proxy: 0.12,
            trades_per_day: 1.6, total_realized_pnl: 8.4, first_trade: "2026-11-03", last_trade: "2026-11-21",
            reason: null },
          { strategy_id: "trend-following/TSMOM_ROC_12M_vol10pct", family: "forward_test", n_closed: 3, n_open: 1, ...none,
            reason: "insufficient sample (n=3 closed; stats need at least 5)" },
          { strategy_id: "manual", family: "manual", n_closed: 6, n_open: 0,
            win_rate: 0.5, expectancy_pct: 0.002, median_hold_days: 6, sharpe_proxy: null,
            trades_per_day: 0.1, total_realized_pnl: 22.0, first_trade: "2026-10-02", last_trade: "2026-11-10",
            reason: "Sharpe proxy needs at least 10 closed trades (n=6)" },
        ],
        modules: [
          { module: "momentum",
            sleeve: { strategy_id: "module/momentum", n_closed: 18, win_rate: 0.611, expectancy_pct: 0.0094,
              excess_vs_control_pct: 0.0086, reason: null,
              basis: "seen_before_m1", as_of_cutoff: "2026-11-27", n_closed_total: 23, n_withheld: 5, control_n_withheld: 4 },
            pipeline_attribution: { n: 31, spearman_ic: 0.18, top_tercile_expectancy_pct: 0.012,
              bottom_tercile_expectancy_pct: -0.002, reason: null } },
          { module: "value",
            sleeve: { strategy_id: "module/value", n_closed: 7, win_rate: 0.429, expectancy_pct: -0.0031,
              excess_vs_control_pct: -0.0039, reason: null },
            pipeline_attribution: { n: 31, spearman_ic: -0.04, top_tercile_expectancy_pct: 0.001,
              bottom_tercile_expectancy_pct: 0.004, reason: null } },
          { module: "sentiment",
            sleeve: { strategy_id: "module/sentiment", n_closed: 2, win_rate: null, expectancy_pct: null,
              excess_vs_control_pct: null, reason: "insufficient sample (n=2 closed; stats need at least 5)" },
            pipeline_attribution: attrNone(4, "insufficient sample (n=4 scored trades; IC needs at least 10)") },
          { module: "quality", sleeve: null,
            pipeline_attribution: attrNone(0, "no module sleeve and no scored main_pipeline trades yet") },
        ],
        forward_tests: [
          { strategy_id: "trend-following/TSMOM_ROC_12M_vol10pct", n_closed: 3, win_rate: null,
            expectancy_pct: null, sharpe_proxy: null, backtest_sharpe: 0.94, backtest_win_rate: null,
            reason: "insufficient sample (n=3 closed; stats need at least 5)" },
          { strategy_id: "macd-trend/MACD_LongShort", n_closed: 12, win_rate: 0.5, expectancy_pct: 0.0042,
            sharpe_proxy: 0.61, backtest_sharpe: null, backtest_win_rate: null,
            reason: "no validated backtest for this variant" },
        ],
        // Default = the honest live shape on 2026-11-25 (sample started 2026-11-17, < 2 weeks of data).
        // `since: "kelly-projected"` / `"kelly-reached"` exercise the other shapes.
        kelly_pace: since === "kelly-projected" ? MOCK_KELLY_PACE.projected
          : since === "kelly-reached" ? MOCK_KELLY_PACE.reached
          : MOCK_KELLY_PACE.unavailable,
      };
    },
    getStrategyForwardTests: async (): Promise<ForwardTestSnapshot> => {
      await delay(300);
      const base = {
        symbol: "SPY", avg_entry_price: null, closed_trades: 0, wins: 0, realized_pnl: 0,
        last_exit_ts: null, target_as_of: "2026-11-20", target_reason: null,
        skip: null, last_orders: [],
      };
      return {
        enabled: true,
        sleeve_cash: 20000,
        targets_available: true,
        generated_at: new Date().toISOString(),
        session_date: "2026-11-23",
        ran: true,
        reason: null,
        skipped_risk_checks: ["hmm_regime", "macro_kill_switch"],
        ledger_error: null,
        sleeves: [
          { ...base, strategy_id: "trend-following/TSMOM_ROC_12M_vol10pct", strategy: "timeseries_momentum",
            variant: "TSMOM_ROC_12M_vol10pct", pilot_id: "trend-following", held_qty: 2.08,
            avg_entry_price: 604.1, closed_trades: 3, wins: 2, realized_pnl: 41.2,
            last_exit_ts: "2026-11-12T19:31:00", target_exposure: 0.63, sleeve_equity: 2041.2,
            target_qty: 2.13, skip: "within rebalance band" },
          // A long/short variant currently short (a cash-collateralised paper short).
          { ...base, strategy_id: "macd-trend/MACD_LongShort", strategy: "macd_trend",
            variant: "MACD_LongShort", pilot_id: "macd-trend", held_qty: -3.31,
            avg_entry_price: 598.7, target_exposure: -1, sleeve_equity: 1987.5, target_qty: -3.31,
            last_orders: [{ side: "sell", qty: 3.31, status: "filled", error: null }] },
          { ...base, strategy_id: "dip-buyer/RSI2_Gated", strategy: "rsi2_mean_reversion",
            variant: "RSI2_Gated", pilot_id: "dip-buyer", held_qty: 0, target_exposure: 0,
            sleeve_equity: 2000, target_qty: 0, skip: "at target" },
          // Unmeasured: exposure null with a reason, never a fabricated 0.
          { ...base, strategy_id: "risk-adjusted/SortinoDD_Combined", strategy: "sortino_drawdown",
            variant: "SortinoDD_Combined", pilot_id: "risk-adjusted", held_qty: 0,
            target_exposure: null, target_reason: "too little SPY history for this strategy",
            sleeve_equity: null, target_qty: null, skip: "too little SPY history for this strategy" },
          // A registry strategy with no Pilot.
          { ...base, strategy_id: "aroon_trend/Aroon_Trend_Gated", strategy: "aroon_trend",
            variant: "Aroon_Trend_Gated", pilot_id: null, held_qty: 0, target_exposure: 0,
            sleeve_equity: 1962.4, closed_trades: 1, wins: 0, realized_pnl: -37.6,
            target_qty: 0, skip: "at target" },
        ],
      };
    },
    getStrategyReportCard: async (): Promise<StrategyReportCardSnapshot> => {
    await delay(600);
    return [
      {
        pilot_id: "trend-following",
        name: "Trend Follower",
        category: "Momentum",
        is_pilot: true,
        predicted: {
          sharpe: 1.12,
          max_drawdown: 0.19,
          pbo: 0.31,
          pbo_basis: "cpcv",
          dsr: 1.8,
          deployable: true,
          reason: null,
          n_trials: 1500,
          is_options_selling: false,
          stress_gate_passed: null,
          report_date: new Date().toISOString(),
        },
        actual: {
          realized_sharpe_proxy: 0.95,
          max_cumulative_drawdown_usd: 12500,
          trade_count: 42,
          unmeasured_trade_count: 0,
          win_rate: 0.55,
          avg_realized_pnl_pct: 0.02,
          total_realized_pnl_usd: 15000,
          first_exit_ts: "2024-01-01T00:00:00Z",
          last_exit_ts: "2024-06-01T00:00:00Z",
          reason: null,
        },
      },
      {
        pilot_id: "iron-condor",
        name: "Iron Condor",
        category: "Retired",
        is_pilot: false,
        // A retired options Pilot (removed from pilots/catalog.py with the
        // options desk, 2026-09 step 4a). Historical paper trades still
        // attribute here; the backend's retired-bucket branch returns the
        // fully-nulled predicted shape with this EXACT reason string, never
        // a fabricated backtest.
        predicted: {
          sharpe: null,
          max_drawdown: null,
          pbo: null,
          pbo_basis: null,
          dsr: null,
          deployable: null,
          reason: "retired options pilot (options desk removed 2026-09)",
          n_trials: null,
          is_options_selling: null,
          stress_gate_passed: null,
          report_date: null,
        },
        actual: {
          realized_sharpe_proxy: 1.35,
          max_cumulative_drawdown_usd: 8400,
          trade_count: 56,
          unmeasured_trade_count: 0,
          win_rate: 0.75,
          avg_realized_pnl_pct: 0.05,
          total_realized_pnl_usd: 25000,
          first_exit_ts: "2024-01-01T00:00:00Z",
          last_exit_ts: "2024-06-01T00:00:00Z",
          reason: null,
        },
      },
      {
        // Real Pilot with a genuine validated backtest but zero paper trades
        // yet -- `is_pilot: true` on purpose: a non-Pilot bucket row can
        // NEVER carry populated `predicted` metrics in the real backend (see
        // "Legacy Discretionary" below), so a deployable=true predicted side
        // only ever appears alongside `is_pilot: true`.
        pilot_id: "zero-trade",
        name: "Zero Trade Strategy",
        category: "Momentum",
        is_pilot: true,
        predicted: {
          sharpe: 1.5,
          max_drawdown: 0.1,
          pbo: 0.1,
          pbo_basis: "cpcv",
          dsr: 2.0,
          deployable: true,
          reason: null,
          n_trials: 500,
          is_options_selling: false,
          stress_gate_passed: null,
          report_date: new Date().toISOString(),
        },
        actual: {
          realized_sharpe_proxy: null,
          max_cumulative_drawdown_usd: null,
          trade_count: 0,
          unmeasured_trade_count: 0,
          win_rate: null,
          avg_realized_pnl_pct: null,
          total_realized_pnl_usd: null,
          first_exit_ts: null,
          last_exit_ts: null,
          reason: "insufficient sample (n=0)",
        },
      },
      {
        // Non-Pilot bucket: a strategy_id seen in closed paper trades that
        // has no matching entry in pilots/catalog.py's list_pilots(). The
        // real backend hardcodes this EXACT reason string ("non-pilot
        // bucket") for every such row -- never a per-row custom explanation.
        pilot_id: "non-pilot-bucket",
        name: "Legacy Discretionary",
        category: "Other",
        is_pilot: false,
        predicted: {
          sharpe: null,
          max_drawdown: null,
          pbo: null,
          pbo_basis: null,
          dsr: null,
          deployable: null,
          reason: "non-pilot bucket",
          n_trials: null,
          is_options_selling: null,
          stress_gate_passed: null,
          report_date: null,
        },
        actual: {
          realized_sharpe_proxy: 0.88,
          max_cumulative_drawdown_usd: 22000,
          trade_count: 315,
          // Honesty fixture: closed trades with no measurable realized_pnl --
          // counted here, excluded from win_rate and the P&L sums.
          unmeasured_trade_count: 3,
          win_rate: 0.65,
          avg_realized_pnl_pct: 0.03,
          total_realized_pnl_usd: 45000,
          first_exit_ts: "2023-01-01T00:00:00Z",
          last_exit_ts: "2024-06-01T00:00:00Z",
          reason: null,
        },
      },
      {
        // Real Pilot, real backtest, just launched -- below the live
        // honesty floor (n=7 < MIN_TRADES_FOR_VERDICT=10) on the actual
        // side. `is_pilot: true` for the same reason as "zero-trade" above.
        pilot_id: "new-strategy",
        name: "New Strategy",
        category: "Blend",
        is_pilot: true,
        predicted: {
          sharpe: 2.1,
          max_drawdown: 0.05,
          // One-trial adapter: PBO 0.0 is the gate's convention, not a
          // measurement -> rendered "— (single trial)".
          pbo: 0.0,
          pbo_basis: "single_trial",
          dsr: 1.0,
          deployable: true,
          reason: null,
          n_trials: 1,
          is_options_selling: false,
          stress_gate_passed: null,
          report_date: new Date().toISOString(),
        },
        actual: {
          realized_sharpe_proxy: null,
          max_cumulative_drawdown_usd: null,
          trade_count: 7,
          unmeasured_trade_count: 0,
          win_rate: null,
          avg_realized_pnl_pct: null,
          total_realized_pnl_usd: null,
          first_exit_ts: null,
          last_exit_ts: null,
          reason: "insufficient sample (n=7)",
        },
      },
      {
        // A module-sleeve bucket while M1 collects (pilots/m1_blind.py): the actual side
        // covers only trips entered on or before the cutoff; 14 later trips are dropped
        // before any stat and counted in m1_blinding.
        pilot_id: "module/macd_momentum",
        name: "module/macd_momentum",
        category: "Other",
        is_pilot: false,
        predicted: {
          sharpe: null, max_drawdown: null, pbo: null, pbo_basis: null, dsr: null, deployable: null,
          reason: "non-pilot bucket", n_trials: null, is_options_selling: null,
          stress_gate_passed: null, report_date: null,
        },
        actual: {
          realized_sharpe_proxy: 0.41,
          max_cumulative_drawdown_usd: 38.5,
          trade_count: 11,
          unmeasured_trade_count: 0,
          win_rate: 0.545,
          avg_realized_pnl_pct: 0.0021,
          total_realized_pnl_usd: 24.1,
          first_exit_ts: "2026-11-03T20:58:00Z",
          last_exit_ts: "2026-11-27T20:58:00Z",
          reason: null,
        },
        m1_blinding: {
          blinded: true,
          basis: "seen_before_m1",
          as_of_cutoff: "2026-11-27",
          withheld_trade_count: 14,
          reason: MOCK_M1_WITHHELD_REASON,
          note: "M1 collecting: these figures cover trips entered on or before 2026-11-27 only (already seen); 14 later trip(s) withheld until M1's read is frozen.",
        },
      },
    ];
  },
  async health() {
    return delay({ status: "ok", mock: true }, 60);
  },

  async listPilots(): Promise<PilotSummary[]> {
    return delay(CATALOG.map((p) => p.summary));
  },

  async getPilot(id: string): Promise<PilotDetail> {
    const p = findPilot(id);
    if (!p) throw notFound(id);
    const detail: PilotDetail = {
      ...p.summary,
      holdings: p.holdings,
      sector_allocation: sectorAlloc(p.holdings),
      // Mirrors api/pilots_api.py: the last 10 of the same trail
      // GET /pilots/{id}/trades serves (most recent last).
      recent_trades: mockPilotTrades(id).slice(-10),
      recent_trades_reason: mockPilotTradesReason(id),
      as_of: new Date(Date.now() - 5400_000).toISOString(),
      news_coverage: newsCoverageFor(id),
    };
    return delay(detail);
  },

  async getPerformance(
    id: string,
    range: PerfRange,
  ): Promise<PerformanceResponse> {
    const p = findPilot(id);
    if (!p) throw notFound(id);
    if (!p.hasCurve) {
      return delay({
        range,
        metrics: p.summary.headline,
        curve: null,
        benchmark: null,
        macro_benchmark: null,
        macro_benchmark_note: null,
        reason:
          "No backtest series yet — this Pilot's validation report has no persisted return curve.",
      });
    }
    return delay({
      range,
      metrics: p.summary.headline,
      curve: synthCurve(id, range, p.curveDrift, p.curveVol),
      benchmark: synthCurve("SPY-benchmark", range, 0.09, 0.09),
      // SEPARATE, distinctly-drifted SPY (broad-market) overlay — null when the
      // Pilot's underlying already IS SPY (redundant), never fabricated.
      macro_benchmark: p.macroBenchmark
        ? synthCurve("SPY-macro", range, 0.08, 0.1)
        : null,
      // synthCurve always ends "today" for every series in mock mode, so
      // there's nothing realistic to disclose here -- see
      // pilots/performance.py::pilot_performance() for the live computation.
      macro_benchmark_note: null,
    });
  },

  async getHoldings(id: string): Promise<Holding[]> {
    const p = findPilot(id);
    if (!p) throw notFound(id);
    return delay(p.holdings);
  },

  /**
   * "What if I allocated $X to this Pilot" projection. `current`/`projected`
   * are deterministically derived from BOTH the Pilot id AND the requested
   * allocation amount (a small per-Pilot seeded random walk, scaled by
   * allocation size) so different Pilots — and different allocation sizes
   * for the same Pilot — genuinely produce different numbers. A mock that
   * returned the same delta for every Pilot would reproduce the exact
   * fabrication bug this feature rebuild exists to fix.
   */
  async simulatePilotAllocation(
    pilotId: string,
    payload: PilotSimulationRequest,
  ): Promise<PilotSimulationResult> {
    const p = findPilot(pilotId);
    if (!p) throw notFound(pilotId);
    const amount = payload.allocation_amount;
    const baseSharpe = p.summary.headline.sharpe;
    const baseDD = p.summary.headline.max_drawdown;
    const symbolsTotal = p.holdings.length;

    if (baseSharpe == null || baseDD == null) {
      // Honest degradation: no backtest series behind this Pilot at all —
      // the same case getPerformance's own curve:null branch reports.
      return delay<PilotSimulationResult>({
        pilot_id: pilotId,
        current: { sharpe_ratio: baseSharpe, max_drawdown: baseDD },
        projected: { sharpe_ratio: null, max_drawdown: null },
        heat_pct_current: null,
        heat_pct_projected: null,
        coverage: { symbols_covered: 0, symbols_total: symbolsTotal },
        reason:
          "No backtest series yet — this Pilot's validation report has no persisted return curve.",
      });
    }

    // Deterministic per Pilot id + allocation size, NOT a fixed delta.
    const rng = seeded(pilotId.length * 97 + Math.round(amount / 100) + 3);
    const sizeFactor = Math.min(1, Math.max(0, amount) / 50_000);
    const sharpeDelta = (rng() - 0.5) * 0.4 * sizeFactor;
    const ddDelta = (rng() - 0.35) * 0.06 * sizeFactor;
    const projectedSharpe = +(baseSharpe + sharpeDelta).toFixed(3);
    const projectedDD = Math.min(
      1,
      Math.max(0, +(baseDD + ddDelta).toFixed(3)),
    );
    // Occasionally an honest partial-coverage Pilot (a symbol missing a
    // live quote this cycle) rather than every Pilot reporting full coverage.
    const symbolsCovered = Math.max(0, symbolsTotal - (rng() < 0.3 ? 1 : 0));
    const heatCurrent = +(0.02 + rng() * 0.03).toFixed(4);

    return delay<PilotSimulationResult>({
      pilot_id: pilotId,
      current: { sharpe_ratio: baseSharpe, max_drawdown: baseDD },
      projected: { sharpe_ratio: projectedSharpe, max_drawdown: projectedDD },
      heat_pct_current: heatCurrent,
      heat_pct_projected: null,
      coverage: {
        symbols_covered: symbolsCovered,
        symbols_total: symbolsTotal,
      },
      reason: null,
    });
  },

  async getUniverse(): Promise<UniverseResponse> {
    // The tracked universe = the same union the mock symbol-detail endpoint
    // recognizes, so every autocomplete suggestion resolves to a real detail
    // page (mirrors the backend's snapshot signals[]). `action` decorates only
    // some rows on purpose — the rest are `null` so the UI's undecorated path is
    // exercised too (honesty fixture, never a fabricated action for all).
    const ACTIONS: Record<string, string> = {
      AAPL: "BUY",
      MSFT: "HOLD",
      NVDA: "STRONG BUY",
      COST: "HOLD",
      DUK: "SELL",
    };
    const symbols: UniverseSymbol[] = [...SYMBOL_UNIVERSE]
      .sort()
      .map((symbol) => ({
        symbol,
        action: ACTIONS[symbol] ?? null,
        headline: mockHeadline(ACTIONS[symbol] ?? null),
      }));
    return delay({ symbols });
  },

  // Google Trends search-attention viewer (see trends fixtures above).
  async getTrendsTerms(): Promise<TrendsTermsResponse> {
    return delay(trendsTermsFixture());
  },

  async getTrendsSvi(term: string): Promise<TrendsSviResponse> {
    return delay(trendsSviFor(term));
  },

  async getSyncReport(): Promise<SyncReportResponse> {
    // A realistic multi-symbol fixture spanning all SIX
    // data.portfolio_sync.CoverageStatus values (not just FULL/EQUITY_ONLY/
    // UNCOVERED), so the component's badge styling and "Coverage gaps only"
    // filter both have something honest to show for every state. Mirrors the
    // shape GET /data/sync-report actually returns: a ticker-keyed map, not a
    // pre-sorted array with server-computed counts (the component reshapes it
    // client-side, same as the live endpoint forces it to).
    const ROWS: Record<
      string,
      { coverage: CoverageStatus; held: boolean; diagnostic: string }
    > = {
      AAPL: { coverage: "full", held: true, diagnostic: "" },
      MSFT: { coverage: "full", held: true, diagnostic: "" },
      NVDA: { coverage: "stale", held: true, diagnostic: "" },
      V: {
        coverage: "quotes_only",
        held: true,
        diagnostic: "fundamentals:empty",
      },
      COST: { coverage: "full", held: true, diagnostic: "" },
      // Held in Robinhood but no live quote — a real position with unknown
      // current price, matching data.portfolio_sync.SymbolStatus (avg_cost is
      // NaN only when not held, not when merely uncovered).
      DUK: {
        coverage: "equity_only",
        held: true,
        diagnostic: "quote:NotFoundError",
      },
      // On a watchlist only (never held) and unreachable on both legs.
      T: {
        coverage: "uncovered",
        held: false,
        diagnostic: "quote:NotFoundError,fundamentals:empty",
      },
      // Probe was skipped entirely (offline/degraded mode) — never a
      // fabricated FULL/UNCOVERED guess when the probe didn't actually run.
      XOM: { coverage: "unknown", held: false, diagnostic: "probe_skipped" },
    };

    const symbols: Record<string, SyncReportSymbol> = {};
    for (const symbol of Object.keys(ROWS).sort()) {
      const { coverage, held, diagnostic } = ROWS[symbol];
      // FULL/STALE/QUOTES_ONLY all mean the quote leg succeeded — only
      // fundamentals coverage (and, for STALE, freshness) differs.
      const covered =
        coverage === "full" ||
        coverage === "stale" ||
        coverage === "quotes_only";
      const rng = seeded([...symbol].reduce((a, c) => a + c.charCodeAt(0), 0));
      const position = PORTFOLIO.positions.find((p) => p.symbol === symbol);
      symbols[symbol] = {
        symbol,
        coverage,
        held,
        quantity: held ? (position?.qty ?? 10) : 0,
        avg_cost: held
          ? (position?.avg_cost ?? +(50 + rng() * 300).toFixed(2))
          : null,
        current_price: covered ? +(50 + rng() * 400).toFixed(2) : null,
        cost_basis_delta_per_share:
          covered && held ? +((rng() - 0.5) * 40).toFixed(2) : null,
        market_value: covered ? +(1000 + rng() * 9000).toFixed(2) : null,
        is_stale_quote: coverage === "stale",
        quote_source: covered ? "fmp" : "",
        has_fundamentals: coverage === "full" || coverage === "stale",
        forecast_available: covered,
        watchlists: held ? [] : ["file:watchlist.txt"],
        diagnostic,
        rating_consecutive_bad_cycles:
          MOCK_RATING_OVERRIDES[symbol]?.consecutive_bad_cycles ?? null,
        rating_excluded: MOCK_RATING_OVERRIDES[symbol]?.excluded ?? false,
      };
    }

    return delay({
      generated_at: new Date(Date.now() - 5_400_000).toISOString(),
      positions: PORTFOLIO.positions.map((p) => p.symbol),
      watchlists: { "file:watchlist.txt": ["T", "XOM"] },
      symbols,
      provider_source: "fmp",
      fundamentals_source: "yahoo_computed",
    });
  },

  async getExplainTicker(symbol: string): Promise<ExplainTickerResponse> {
    const sym = symbol.trim().toUpperCase();

    // Scenario: AAPL (Complete profile & tracking)
    if (sym === "AAPL") {
      return delay({
        symbol: "AAPL",
        company_profile: {
          available: true,
          company_name: "Apple Inc.",
          description:
            "Apple Inc. designs, manufactures, and markets smartphones, personal computers, tablets, wearables, and accessories, and sells a variety of related services.",
          sector: "Technology",
          industry: "Consumer Electronics",
          exchange: "NASDAQ",
          website: "https://www.apple.com",
          ceo: "Tim Cook",
          market_cap: 3450000000000,
          source: "fmp",
          reason: null,
        },
        tracking: {
          tracked: true,
          held: true,
          quantity: 40,
          avg_cost: 168.2,
          market_value: 8596.0,
          watchlists: ["core", "tech_megacap"],
          coverage_status: "full",
          rating_consecutive_bad_cycles: 0,
          rating_excluded: false,
          reasons: ["Held in portfolio (40 shares)", "In watchlists: core, tech_megacap"],
        },
        factor_breakdown: {
          available: true,
          as_of: new Date(Date.now() - 3600_000).toISOString(),
          multifactor: { value_z: 0.62, quality_z: 0.94, low_vol_z: 0.71, size_z: -0.28, composite: 0.68 },
          momentum: { xsec_12_1m: 0.24, xsec_momentum_rank: 0.85 },
          volatility_regime: { regime: "EXPANSION", hmm_risk_on_probability: 0.81, garch_vol: 0.19 },
          tactical: { action: "BUY", kelly_target: 0.08, buy_range: "$208 - $214", sell_range: "$228 - $236" },
          sentiment: { aggregate_score: 0.72 },
          raw_factors: { beta: 1.12, pe_ratio: 31.4, forward_pe: 27.8, gross_margin: 0.46 },
          reason: null,
        },
        price_history_status: {
          available: true,
          bar_count: 252,
          earliest_date: "2025-09-08",
          latest_date: "2026-09-05",
          latest_close: 214.9,
          status: "ok",
          reason: null,
        },
      });
    }

    // Scenario: NVDA (Disabled FMP profile)
    if (sym === "NVDA") {
      return delay({
        symbol: "NVDA",
        company_profile: {
          available: false,
          company_name: null,
          description: null,
          sector: null,
          industry: null,
          exchange: null,
          website: null,
          ceo: null,
          market_cap: null,
          source: null,
          // Live `api/data_api.py` always emits this exact generic template
          // regardless of cause (flag off, missing key, or a live fetch
          // failure all collapse to the identical string) — that
          // cause-blindness is deliberate (see the flag-off-vs-fetch-failure
          // fabrication-risk invariant), so the mock must not invent a
          // more specific, cause-revealing message here (verified against
          // the real endpoint — .claude/explain-this-ticker audit, 2026-09-12).
          reason: "FMP profile unavailable for NVDA",
        },
        tracking: {
          tracked: true,
          held: true,
          quantity: 22,
          avg_cost: 88.4,
          market_value: 2917.2,
          watchlists: ["semis", "ai_growth"],
          coverage_status: "stale",
          rating_consecutive_bad_cycles: 1,
          rating_excluded: false,
          reasons: ["Held in portfolio (22 shares)", "In watchlists: semis, ai_growth"],
        },
        factor_breakdown: {
          available: true,
          as_of: new Date(Date.now() - 7200_000).toISOString(),
          multifactor: { value_z: 0.35, quality_z: 0.88, low_vol_z: -0.41, size_z: 0.52, composite: 0.44 },
          momentum: { xsec_12_1m: 0.61, xsec_momentum_rank: 0.96 },
          volatility_regime: { regime: "RISK_OFF", hmm_risk_on_probability: 0.34, garch_vol: 0.44 },
          tactical: { action: "BUY", kelly_target: 0.05, buy_range: "$118 - $124", sell_range: "$145 - $152" },
          sentiment: { aggregate_score: 0.85 },
          raw_factors: { beta: 1.68, pe_ratio: 62.1, forward_pe: 42.0, gross_margin: 0.75 },
          reason: null,
        },
        price_history_status: {
          available: true,
          bar_count: 252,
          earliest_date: "2025-09-08",
          latest_date: "2026-09-05",
          latest_close: 132.6,
          status: "ok",
          reason: null,
        },
      });
    }

    // Scenario: XYZ (Untracked symbol)
    if (sym === "XYZ") {
      return delay({
        symbol: "XYZ",
        company_profile: {
          available: true,
          company_name: "XYZ Technologies Corp.",
          description: "XYZ Technologies Corp. is a hypothetical enterprise hardware vendor.",
          sector: "Technology",
          industry: "Enterprise Infrastructure",
          exchange: "NYSE",
          website: "https://www.example.com/xyz",
          ceo: "Jane Doe",
          market_cap: 1250000000,
          source: "fmp",
          reason: null,
        },
        tracking: {
          tracked: false,
          held: false,
          quantity: null,
          avg_cost: null,
          market_value: null,
          watchlists: [],
          // "untracked" is the exact literal `api/data_api.py`'s explain
          // endpoint emits for a symbol that is neither held nor
          // watchlisted — a real `CoverageStatus` enum member like
          // "uncovered" is reserved for a *tracked* symbol the data
          // providers can't cover, which is a different fact entirely.
          coverage_status: "untracked",
          rating_consecutive_bad_cycles: null,
          rating_excluded: false,
          // Live `api/data_api.py` always populates at least this one
          // reason for an untracked symbol (verified against the real
          // endpoint — see .claude/explain-this-ticker audit, 2026-09-12);
          // an empty array here would let the drawer's optional "Tracking
          // reasons:" bullet list silently disappear in mock mode only.
          reasons: ["Symbol is not currently held or included in any active watchlist"],
        },
        factor_breakdown: {
          available: false,
          as_of: null,
          multifactor: null,
          momentum: null,
          volatility_regime: null,
          tactical: null,
          sentiment: null,
          raw_factors: {},
          reason: "Symbol XYZ is not tracked in the quantitative pipeline",
        },
        price_history_status: {
          available: false,
          bar_count: 0,
          earliest_date: null,
          latest_date: null,
          latest_close: null,
          status: "no_data",
          reason: "No historical bars stored for XYZ",
        },
      });
    }

    // Scenario: COST (Missing DailySignals / factor breakdown)
    if (sym === "COST") {
      return delay({
        symbol: "COST",
        company_profile: {
          available: true,
          company_name: "Costco Wholesale Corporation",
          description:
            "Costco Wholesale Corporation operates membership warehouses that offer branded and private-label products in a range of merchandise categories.",
          sector: "Consumer Defensive",
          industry: "Discount Stores",
          exchange: "NASDAQ",
          website: "https://www.costco.com",
          ceo: "Ron Vachris",
          market_cap: 395000000000,
          source: "fmp",
          reason: null,
        },
        tracking: {
          tracked: true,
          held: true,
          quantity: 6,
          avg_cost: 712.0,
          market_value: 5336.4,
          watchlists: ["consumer", "defensive"],
          coverage_status: "full",
          rating_consecutive_bad_cycles: 0,
          rating_excluded: false,
          reasons: ["Held in portfolio (6 shares)", "In watchlists: consumer, defensive"],
        },
        factor_breakdown: {
          available: false,
          as_of: null,
          multifactor: null,
          momentum: null,
          volatility_regime: null,
          tactical: null,
          sentiment: null,
          raw_factors: {},
          reason: "No daily signals computed for this cycle",
        },
        price_history_status: {
          available: true,
          bar_count: 252,
          earliest_date: "2025-09-08",
          latest_date: "2026-09-05",
          latest_close: 889.4,
          status: "ok",
          reason: null,
        },
      });
    }

    // Scenario: XOM (Missing historical price bars)
    if (sym === "XOM") {
      return delay({
        symbol: "XOM",
        company_profile: {
          available: true,
          company_name: "Exxon Mobil Corporation",
          description:
            "Exxon Mobil Corporation explores for and produces crude oil and natural gas in North America, South America, Europe, Asia, and Africa.",
          sector: "Energy",
          industry: "Oil & Gas Integrated",
          exchange: "NYSE",
          website: "https://www.corporate.exxonmobil.com",
          ceo: "Darren Woods",
          market_cap: 460000000000,
          source: "fmp",
          reason: null,
        },
        tracking: {
          tracked: true,
          held: false,
          quantity: null,
          avg_cost: null,
          market_value: null,
          watchlists: ["energy", "dividend"],
          coverage_status: "unknown",
          rating_consecutive_bad_cycles: null,
          rating_excluded: false,
          reasons: ["In watchlists: energy, dividend"],
        },
        factor_breakdown: {
          available: true,
          as_of: new Date(Date.now() - 3600_000).toISOString(),
          multifactor: { value_z: 0.88, quality_z: 0.81, low_vol_z: 0.65, size_z: 0.44, composite: 0.71 },
          momentum: { xsec_12_1m: 0.11, xsec_momentum_rank: 0.54 },
          volatility_regime: { regime: "EXPANSION", hmm_risk_on_probability: 0.66, garch_vol: 0.21 },
          tactical: { action: "HOLD", kelly_target: 0.0, buy_range: "$102 - $106", sell_range: "$118 - $124" },
          sentiment: { aggregate_score: 0.55 },
          raw_factors: { beta: 0.78, pe_ratio: 14.2, forward_pe: 12.8, dividend_yield: 0.034 },
          reason: null,
        },
        price_history_status: {
          available: false,
          bar_count: 0,
          earliest_date: null,
          latest_date: null,
          latest_close: null,
          status: "no_data",
          reason: "Historical price bars unavailable in local store",
        },
      });
    }

    // Generic fallback for any other symbol
    const held = PORTFOLIO.positions.find((p) => p.symbol === sym);
    const knownName = NAMES[sym] ?? (SYMBOL_UNIVERSE.has(sym) ? `${sym} Corp.` : null);
    const tracked = Boolean(held || SYMBOL_UNIVERSE.has(sym));
    const reasons: string[] = [];
    if (held) reasons.push(`Held in portfolio (${held.qty} shares)`);
    if (SYMBOL_UNIVERSE.has(sym) && !held) reasons.push("In tracked universe");

    return delay({
      symbol: sym,
      company_profile: knownName
        ? {
            available: true,
            company_name: knownName,
            description: `${knownName} is a tracked entity in the quantitative universe.`,
            sector: SECTOR_OF[sym] ?? "Diversified",
            industry: "General",
            exchange: "US",
            website: null,
            ceo: null,
            market_cap: held && held.market_value != null ? held.market_value * 1000000 : null,
            source: "mock",
            reason: null,
          }
        : {
            available: false,
            company_name: null,
            description: null,
            sector: null,
            industry: null,
            exchange: null,
            website: null,
            ceo: null,
            market_cap: null,
            source: null,
            reason: `Company profile not found for ${sym}`,
          },
      tracking: {
        tracked,
        held: Boolean(held),
        quantity: held?.qty ?? null,
        avg_cost: held?.avg_cost ?? null,
        market_value: held?.market_value ?? null,
        watchlists: tracked ? ["default"] : [],
        coverage_status: held ? "full" : tracked ? "quotes_only" : "uncovered",
        rating_consecutive_bad_cycles: null,
        rating_excluded: false,
        reasons,
      },
      factor_breakdown: tracked
        ? {
            available: true,
            as_of: new Date(Date.now() - 3600_000).toISOString(),
            multifactor: { value_z: 0.5, quality_z: 0.5, low_vol_z: 0.5, size_z: 0.0, composite: 0.5 },
            momentum: { xsec_12_1m: 0.0, xsec_momentum_rank: 0.5 },
            volatility_regime: { regime: "EXPANSION", hmm_risk_on_probability: 0.5, garch_vol: 0.2 },
            tactical: { action: null, kelly_target: null, buy_range: null, sell_range: null },
            sentiment: { aggregate_score: null },
            raw_factors: {},
            reason: null,
          }
        : {
            available: false,
            as_of: null,
            multifactor: null,
            momentum: null,
            volatility_regime: null,
            tactical: null,
            sentiment: null,
            raw_factors: {},
            reason: `Symbol ${sym} is not tracked in the quantitative pipeline`,
          },
      price_history_status: {
        available: tracked,
        bar_count: tracked ? 252 : 0,
        earliest_date: tracked ? "2025-09-08" : null,
        latest_date: tracked ? "2026-09-05" : null,
        latest_close: held ? held.current_price : null,
        status: tracked ? "ok" : "no_data",
        reason: tracked ? null : `No historical bars stored for ${sym}`,
      },
    });
  },


  async getThresholds(): Promise<Thresholds> {
    // Mirrors validation/thresholds.py + settings.py's real current defaults —
    // the mock has no live Python process to import from, so these are the
    // fixture layer's honest snapshot of those values, not an invented number.
    return delay({
      pbo_max: 0.5,
      dsr_min: 0.95,
      net_sharpe_min: 0.5,
      max_drawdown_max: 0.3,
      stress_max_drawdown: 0.5,
      kelly_fraction: 0.5,
      kelly_cap: 0.2,
      robinhood_max_notional_per_order: 0.0,
      agentic_max_candidates: 25,
      // settings.DISCOVERY_AUTO_WATCH_MAX_ACTIVE / _SELL_DAYS field defaults.
      discovery_auto_watch_max_active: MOCK_DISCOVERY_AUTO_WATCH.max_active,
      discovery_auto_watch_sell_days: MOCK_DISCOVERY_AUTO_WATCH.sell_days,
      retrain_window_days: MODEL_RETRAIN_WINDOW_DAYS,
      // settings.FORECAST_NAIVE_GATE_MIN_IMPROVEMENT / _MIN_OBS field defaults.
      forecast_gate_min_improvement: 0.005,
      forecast_gate_min_obs: 60,
      forecast_gate_max_p: 0.05,
      // Dynamic weights settings field defaults (plan 2026-11-21).
      dynamic_weights_min_multiplier: 0.25,
      dynamic_weights_ic_horizon_days: 10,
      dynamic_weights_ic_window_days: 60,
      // Extended-hours paper fills + paper account / sleeve budgets (settings defaults
      // at the $1M paper scale).
      paper_ext_max_spread_bps: 75,
      paper_ext_limit_buffer_bps: 10,
      paper_ext_max_quote_age_seconds: 300,
      paper_ext_exit_limit_buffer_bps: 50,
      fmp_paper_starting_cash: 1000000,
      forward_test_sleeve_cash: 20000,
      module_sleeve_cash: 15000,
      rule_arm_sleeve_cash: 45000,
    });
  },

  async getSymbol(ticker: string): Promise<SymbolDetail> {
    const sym = ticker.trim().toUpperCase();
    if (!SYMBOL_UNIVERSE.has(sym)) throw notFoundSymbol(sym);

    // Reverse cross-link — scan the real CATALOG: every Pilot whose holdings
    // include this symbol, reading its normalized weight, sorted weight-desc.
    const held_by_pilots: SymbolHeldBy[] = CATALOG.map((p) => {
      const hd = p.holdings.find((x) => x.symbol === sym);
      return hd
        ? { pilot_id: p.summary.id, name: p.summary.name, weight: hd.weight }
        : null;
    })
      .filter((x): x is SymbolHeldBy => x !== null)
      .sort((a, b) => b.weight - a.weight);

    // Deterministic per-symbol pseudo-values (stable across navigations).
    const rng = seeded([...sym].reduce((a, c) => a + c.charCodeAt(0), 0));
    const price = +(50 + rng() * 400).toFixed(2);

    // Aggregate signal = mean of this symbol's blended score across holders.
    const scores = CATALOG.flatMap((p) =>
      p.holdings.filter((x) => x.symbol === sym).map((x) => x.score),
    );
    const score = scores.length
      ? +(scores.reduce((a, b) => a + b, 0) / scores.length).toFixed(3)
      : null;
    const position_pct = held_by_pilots.length
      ? +held_by_pilots[0].weight.toFixed(4)
      : null;
    const held = PORTFOLIO.positions.find((p) => p.symbol === sym);
    const conviction = score == null ? null : +(0.55 + score * 0.35).toFixed(2);
    const action = score != null && score >= 0.5 ? "BUY" : "HOLD";

    const detail: SymbolDetail = {
      symbol: sym,
      as_of: new Date(Date.now() - 5_400_000).toISOString(),
      reason: null,
      identity: {
        sector: SECTOR_OF[sym] ?? null,
        price,
        action,
        headline: mockHeadline(action),
        shares: held ? held.qty : null,
      },
      advisory: {
        action,
        headline: mockHeadline(action),
        evidence_note: MOCK_EVIDENCE_NOTE,
        conviction,
        position_pct,
        rationale: held_by_pilots.length
          ? `Held by ${held_by_pilots.length} Pilot(s); largest allocation in ${held_by_pilots[0].name}.`
          : "Portfolio position with no active Pilot signal.",
        kelly_target:
          position_pct == null ? null : +(position_pct * 0.5).toFixed(4),
        score,
      },
      factors: {
        // HONEST nulls — point-in-time fundamentals & cross-sectional inputs the
        // advisory snapshot writer does not carry (mirrors the backend fixture).
        value_z: null,
        quality_z: null,
        xsec_12_1m: null,
        xsec_momentum_rank: null,
        lowvol_z: +((rng() - 0.5) * 2).toFixed(3),
        size_z: +((rng() - 0.5) * 2).toFixed(3),
        multifactor_composite: +((rng() - 0.5) * 1.5).toFixed(3),
        score_components: {
          momentum: +rng().toFixed(3),
          trend: +rng().toFixed(3),
        },
      },
      ranges: {
        buy_range: `Buy Zone: $${(price * 0.97).toFixed(2)} - $${price.toFixed(2)}`,
        sell_range: `Sell Zone: $${(price * 1.08).toFixed(2)} - $${(price * 1.12).toFixed(2)}`,
      },
      risk: {
        // HONEST nulls — no news feed, and realized/excursion metrics need
        // post-fill trade history (matches the advisory writer / backend fixture).
        news_sentiment: null,
        realized_slippage: null,
        mfe: null,
        mae: null,
        edge_ratio: null,
        macro_status: null,
        covar_proxy: +(rng() * 0.5).toFixed(3),
        hmm_risk_on: +(0.5 + rng() * 0.5).toFixed(2),
      },
      // DUK exercises the honest-null branch (mirrors getSymbolsCompare's
      // hasRegimeFields convention) — the strategy engine didn't produce a
      // sizing decomposition for it this cycle. meta_label_composite is a
      // genuine 1.0 for every other symbol (the platform's real current
      // state: no MetaLabelers registered), never a fabricated spread.
      sizing:
        sym === "DUK"
          ? {
              kelly_target_pre_regime: null,
              kelly_target_post_regime: null,
              regime_multiplier: null,
              meta_label_composite: null,
              max_position_weight: 1.0,
            }
          : {
              kelly_target_pre_regime:
                position_pct == null ? null : +(position_pct * 0.55).toFixed(4),
              kelly_target_post_regime:
                position_pct == null ? null : +(position_pct * 0.5).toFixed(4),
              regime_multiplier: +(0.8 + rng() * 0.4).toFixed(3),
              meta_label_composite: 1.0,
              max_position_weight: 1.0,
            },
      held_by_pilots,
    };
    return delay(detail);
  },

  async getSymbolsCompare(tickers: string[]): Promise<SymbolCompareResponse> {
    // Mirrors the real endpoint's own validation (2-5 symbols after
    // upper-case + de-dupe) so the mock/live parity gate exercises the error
    // path too, not just the happy path.
    const deduped = Array.from(
      new Set(tickers.map((t) => t.trim().toUpperCase()).filter(Boolean)),
    );
    if (deduped.length < 2) {
      throw new ApiError("Select at least 2 symbols to compare.", 422);
    }
    if (deduped.length > 5) {
      throw new ApiError("Select at most 5 symbols to compare.", 422);
    }

    const rows: SymbolCompareRow[] = deduped.map((sym) => {
      if (!SYMBOL_UNIVERSE.has(sym)) {
        // Honest "not tracked" row — never a hard failure for the whole
        // request over one bad ticker (mirrors the backend contract).
        return {
          symbol: sym,
          found: false,
          reason: "Not tracked in the latest snapshot.",
          score: null,
          action: null,
          headline: null,
          kelly_target: null,
          conviction: null,
          garch_vol: null,
          meta_label_composite: null,
          regime_multiplier: null,
          score_components: null,
          sector: null,
          sector_pe: null,
          sector_change_pct: null,
        };
      }

      const rng = seeded([...sym].reduce((a, c) => a + c.charCodeAt(0), 0));
      const scores = CATALOG.flatMap((p) =>
        p.holdings.filter((x) => x.symbol === sym).map((x) => x.score),
      );
      const score = scores.length
        ? +(scores.reduce((a, b) => a + b, 0) / scores.length).toFixed(3)
        : null;
      const conviction =
        score == null ? null : +(0.55 + score * 0.35).toFixed(2);
      const action = score != null && score >= 0.5 ? "BUY" : "HOLD";
      const kelly_target =
        score == null ? null : +(Math.max(score, 0) * 0.1).toFixed(4);

      // DUK deliberately carries no meta_label_composite/regime_multiplier —
      // both fields are null whenever the strategy engine didn't produce a
      // value for a symbol that cycle (see pilots/symbols.py::compare_symbols'
      // docstring); this fixture exercises that honest-null branch instead of
      // pretending every symbol always has them.
      const hasRegimeFields = sym !== "DUK";

      // sector_pe/sector_change_pct: bulk-attached by sector name, mirroring
      // the real backend's ONE-call-per-request pattern. DUK's sector
      // ("Utilities") is deliberately absent from SECTOR_SNAPSHOT, so it
      // exercises the honest "sector has no snapshot" null branch here too.
      const sector = SECTOR_OF[sym] ?? null;
      const sectorSnap = sector ? SECTOR_SNAPSHOT[sector] : undefined;

      return {
        symbol: sym,
        found: true,
        reason: null,
        score,
        action,
        headline: mockHeadline(action),
        kelly_target,
        conviction,
        garch_vol: +(0.15 + rng() * 0.35).toFixed(3),
        meta_label_composite: hasRegimeFields ? 1.0 : null,
        regime_multiplier: hasRegimeFields
          ? +(0.8 + rng() * 0.4).toFixed(2)
          : null,
        score_components: {
          momentum: +rng().toFixed(3),
          trend: +rng().toFixed(3),
          value: +((rng() - 0.5) * 2).toFixed(3),
        },
        sector,
        sector_pe: sectorSnap?.pe ?? null,
        sector_change_pct: sectorSnap?.change_pct ?? null,
      };
    });

    const modules = Array.from(
      new Set(
        rows.flatMap((r) =>
          r.score_components ? Object.keys(r.score_components) : [],
        ),
      ),
    ).sort();

    return delay({
      as_of: new Date(Date.now() - 5_400_000).toISOString(),
      symbols: rows,
      modules,
    });
  },

  async getPortfolio(): Promise<Portfolio> {
    return delay(PORTFOLIO);
  },

  async getEquityCurve(range: PerfRange): Promise<EquityCurveResponse> {
    return delay({
      range,
      curve: synthCurve("account-equity", range, 0.1, 0.08, 44000),
      // Buying power drifts far more slowly than equity and dips on new
      // positions -- a distinct (near-flat, lower-vol) series, not a scaled
      // copy of the equity curve, so the overlay toggle visibly shows a
      // DIFFERENT line (G14).
      buying_power_curve: synthCurve(
        "account-buying-power",
        range,
        0.01,
        0.03,
        6100,
      ),
    });
  },

  async getAutomationStatus(): Promise<AutomationStatus> {
    const now = Date.now();
    return delay(
      {
        daemon: {
          alive: true,
          source: "control_api",
          pid: null,
          pid_alive: null, // consistent with pid: null on this branch, mirroring the live path's invariant
          port: 8601,
          started_at: new Date(now - 6 * 3600_000).toISOString(),
          interval_seconds: 300,
          is_running: false,
          current_run_id: null,
          engines_warm: true,
        },
        last_run: {
          run_id: "orch-mock-0417",
          state: "succeeded",
          started_at: new Date(now - 5 * 60_000 - 40_000).toISOString(),
          finished_at: new Date(now - 5 * 60_000).toISOString(),
          duration_seconds: 40.2,
          error: null,
          reason: "interval",
          progress: null,
        },
        last_run_source: "daemon_memory",
        pipeline: {
          snapshot_age_seconds: 300,
          snapshot_age_source: "timestamp",
          heartbeat_age_seconds: null,
          heartbeat_note:
            "heartbeat.txt is written only by a standalone main_orchestrator.py run; the orchestrator daemon never writes it, so null here does not mean the engine is down — see pipeline.snapshot_age_seconds for the cross-mode liveness signal.",
        },
        progress: null,
        kill_switch: readKillSwitch(),
        errors: {
          generated_at: new Date(now - 5 * 60_000).toISOString(),
          entry_count: 0,
          entries: [],
        },
        advisory_only: true,
        dry_run: false,
        paper_trading: false,
      },
      120,
    );
  },

  async getAutomationSchedule(): Promise<AutomationSchedule> {
    const configured = readMockInterval();
    return delay(
      {
        interval: {
          running_value: 300,
          configured_value: configured,
          drift: configured !== 300,
          writable: true,
          note: "Writes persist to .env and apply on the daemon's next restart.",
        },
        cron: {
          source: "deploy/crontab.txt",
          installed: null,
          note: "Parsed from the repo file — the intended schedule. This API never runs `crontab -l`, so it cannot confirm what is actually installed on the host; it may differ.",
          entries: [
            {
              schedule: "0 21 * * 1-5",
              command:
                "cd /opt/investyo && .venv/bin/python scripts/daily_briefing.py >> /opt/investyo/logs/daily_briefing.log 2>&1",
              comment:
                "Daily: Full pipeline refresh (weekdays, 1 hour after market close) Fetches latest price bars, EDGAR filings, macro indicators, and computes composite signals for the active universe.",
            },
            {
              schedule: "0 8 * * *",
              command:
                "cd /opt/investyo && .venv/bin/python scripts/preflight_check.py --validation-staleness-only >> /opt/investyo/logs/validation_staleness.log 2>&1",
              comment:
                "Daily: Strategy validation staleness/deployability alert (08:00 UTC)",
            },
            {
              schedule: "0 6 * * 0",
              command:
                "cd /opt/investyo && .venv/bin/python scripts/backfill_edgar_fundamentals.py --tickers all >> /opt/investyo/logs/edgar_backfill.log 2>&1",
              comment:
                "Weekly: Full EDGAR backfill sweep (Sundays at 06:00 UTC / 2 AM ET)",
            },
            {
              schedule: "0 7 3 * *",
              command:
                "cd /opt/investyo && ./scripts/refresh_validations.sh >> /opt/investyo/logs/validations.log 2>&1",
              comment:
                "Monthly: Strategy validation harness re-run (3rd of month, 07:00 UTC)",
            },
          ],
        },
      },
      80,
    );
  },

  async getControlStatus(): Promise<ControlStatus> {
    return delay(mockControlStatus(), 120);
  },

  async getRunHistory(limit = 50): Promise<RunRecord[]> {
    return delay(RUN_HISTORY_DURABLE.slice(0, limit), 140);
  },

  async postControlRun(): Promise<{ run_id: string; state: string }> {
    return delay({ run_id: `orch-mock-${Date.now()}`, state: "queued" }, 300);
  },

  async postControlPipelineData(): Promise<{
    run_id: string;
    state: string;
    mode: string;
  }> {
    return delay(
      { run_id: `orch-mock-${Date.now()}`, state: "queued", mode: "data" },
      300,
    );
  },

  async postControlPipelineMetrics(): Promise<{
    run_id: string;
    state: string;
    mode: string;
  }> {
    return delay(
      { run_id: `orch-mock-${Date.now()}`, state: "queued", mode: "metrics" },
      300,
    );
  },

  async triggerRun(): Promise<TriggerRunResult> {
    const ks = readKillSwitch();
    if (ks.active) {
      return delay(
        {
          ok: false,
          run_id: null,
          state: null,
          error: "kill_switch_active",
          existing_run_id: null,
          kill_switch_reason: ks.reason,
        },
        150,
      );
    }
    return delay(
      {
        ok: true,
        run_id: `orch-mock-${Date.now()}`,
        state: "queued",
        error: null,
        existing_run_id: null,
        kill_switch_reason: null,
      },
      300,
    );
  },

  async pauseAutomation(reason: string): Promise<KillSwitchActionResult> {
    writeKillSwitch(true, reason);
    return delay({ active: true, reason }, 150);
  },

  async resumeAutomation(_reason: string): Promise<KillSwitchActionResult> {
    writeKillSwitch(false, null);
    return delay({ active: false, reason: null }, 150);
  },

  async setAutomationInterval(seconds: number): Promise<IntervalUpdateResult> {
    writeMockInterval(seconds);
    return delay(
      {
        configured_value: seconds,
        written: String(seconds),
        applies: "next_daemon_restart",
      },
      150,
    );
  },

  async setExecutionMode(
    req: ExecutionModeUpdateRequest,
  ): Promise<ExecutionModeUpdateResult> {
    // Mirrors api/pilots_api.py's _require_dangerous_confirmation: every
    // settings_keysets.DANGEROUS_KEYS field this write is about to touch
    // (ADVISORY_ONLY always; DRY_RUN too when mode != "advisory" -- PAPER_TRADING
    // is written and is a DANGEROUS_KEYS member since the 2026-11 sweep, but the
    // endpoint covers it with the same mode change's DRY_RUN confirmation)
    // must be echoed in `confirm` mapped to its own name, or nothing is written
    // -- same all-or-nothing, same 422. Hardcoded rather than derived (this file
    // has no settings_keysets.py port) -- assumes these stay in DANGEROUS_KEYS,
    // which MOCK_DANGEROUS_KEYS above (copied from the same real set) also does.
    const dangerousKeys =
      req.mode === "advisory"
        ? ["ADVISORY_ONLY"]
        : ["ADVISORY_ONLY", "DRY_RUN"];
    const confirm = req.confirm ?? {};
    const missing = dangerousKeys.filter((k) => !(k in confirm));
    const mismatched = dangerousKeys.filter(
      (k) => k in confirm && confirm[k] !== k,
    );
    if (missing.length || mismatched.length) {
      throw new ApiError(
        `${missing.length ? "confirmation_required" : "confirmation_mismatch"}: this change touches ` +
          `safety-critical setting(s) (${dangerousKeys.join(", ")}) and requires typed confirmation.`,
        422,
      );
    }
    // Mirrors the live endpoint's store write: every written key is also put
    // in the runtime-flags store. The mock's store always accepts, so this is
    // the in-force shape; the degraded `store_conflict` shape (quarantine NOT
    // engaged) is pinned in SettingsGeneral.test.tsx and
    // tests/test_pilots_api.py::TestExecutionModeStoreOverride.
    const written =
      req.mode === "advisory"
        ? ["ADVISORY_ONLY"]
        : ["ADVISORY_ONLY", "DRY_RUN", "PAPER_TRADING"];
    return delay(
      {
        written,
        advisory_only: req.advisory_only,
        mode: req.mode,
        applies: "immediately",
        per_key_applies: Object.fromEntries(
          written.map((k) => [k, "immediately" as const]),
        ),
        ok: true,
        quarantine_engaged: req.advisory_only,
        store_conflict: null,
        note: "Execution mode updated and in force.",
      },
      150,
    );
  },

  async getBrokerageStatus(): Promise<BrokerageStatus> {
    return delay(
      {
        connected: readBrokerageConnected(),
        has_account_snapshot: readBrokerageConnected(),
        auto_refresh_enabled: readBrokerageAutoRefreshEnabled(),
      },
      80,
    );
  },

  async getLlmStatus(): Promise<LlmStatus> {
    // The HONEST default posture: LLM_COMMENTARY_ENABLED / OPAL_RESEARCH_ENABLED
    // / GRAVITY_AI_RUNNER_ENABLED all default False (settings.py), so every
    // capability is `disabled`, no provider has a recorded call (`source:
    // "none"`), and there is nothing to warn about (`attention: false`). This
    // models the real out-of-box state and keeps App.test.tsx dot-free. A
    // toggle/provider write (putLlmSetting, below) persists to localStorage so
    // this reflects the change on the next read within the mock session --
    // see mockLlmStatus() and the LLM_* helpers above.
    return delay(mockLlmStatus(), 80);
  },

  async putLlmSetting(
    key: string,
    value: boolean | string,
  ): Promise<LlmSettingUpdateResult> {
    writeLlmOverride(key, value);
    return delay(
      {
        written: [key],
        value,
        applies: "next_daemon_restart",
        note:
          "Written to .env. settings is not patched in-process — this API " +
          "and any already-launched pipeline still use the previous value " +
          "until restarted.",
      },
      150,
    );
  },

  async connectBrokerage(
    creds: BrokerageConnectRequest,
  ): Promise<BrokerageLoginJob> {
    // Never contacts a real broker and never persists the credential strings
    // themselves -- only a boolean "connected" marker (writeBrokerageConnected,
    // flipped once the job actually SUCCEEDS -- see _mockLoginJobStatus).
    // No synchronous verify anymore: the real POST /brokerage/connect always
    // 202s with a running job; username/password are trusted here purely to
    // seed the mock account, mirroring the real backend never rejecting the
    // POST itself for a bad password (that surfaces later, through a poll,
    // as state: "failed" / error_code: "auth_failed" -- not modeled here
    // since the submit button already requires both fields non-empty).
    void creds;
    const jobId = `mock-login-job-${++_mockLoginJobSeq}`;
    const job: _MockLoginJob = {
      mode: "connect",
      startedAt: Date.now(),
      cancelled: false,
      simulateTimeout: readBrokerageLoginTimeout(),
      noCredentials: false,
    };
    _mockLoginJobs[jobId] = job;
    return delay(_mockLoginJobStatus(jobId, job), 150);
  },

  async disconnectBrokerage(): Promise<BrokerageDisconnectResult> {
    writeBrokerageConnected(false);
    return delay({ connected: false }, 150);
  },

  async refreshBrokerage(): Promise<BrokerageRefreshResult> {
    // Honesty branch, ported from the old synchronous refreshBrokerage():
    // nothing is configured to log back into (never connected) -- mirrors
    // the real backend discovering it has no usable credentials, surfaced
    // through the FIRST status poll as state: "failed" / error_code:
    // "no_credentials" rather than rejecting this call itself (the real
    // POST /brokerage/refresh always 202s with a running job).
    const jobId = `mock-login-job-${++_mockLoginJobSeq}`;
    const job: _MockLoginJob = {
      mode: "refresh",
      startedAt: Date.now(),
      cancelled: false,
      simulateTimeout: readBrokerageLoginTimeout(),
      noCredentials: !readBrokerageConnected(),
    };
    _mockLoginJobs[jobId] = job;
    return delay(_mockLoginJobStatus(jobId, job), 150);
  },

  async getBrokerageLoginStatus(jobId: string): Promise<BrokerageLoginJob> {
    const job = _mockLoginJobs[jobId];
    if (!job) throw new ApiError("Unknown login job.", 404);
    return delay(_mockLoginJobStatus(jobId, job), 80);
  },

  async cancelBrokerageLogin(
    jobId: string,
  ): Promise<BrokerageLoginCancelResult> {
    const job = _mockLoginJobs[jobId];
    if (!job) throw new ApiError("Unknown login job.", 404);
    job.cancelled = true;
    return delay({ ..._mockLoginJobStatus(jobId, job), cancelled: true }, 100);
  },

  async getRealized(): Promise<RealizedPerformance> {
    return delay({
      summary: realizedSummary(REALIZED_TRADES),
      trades: REALIZED_TRADES,
      n_fills: REALIZED_TRADES.length * 2,
      available: true,
    });
  },

  async getTradeHistory(
    opts: { limit?: number; offset?: number; symbol?: string } = {}
  ): Promise<TradeHistoryPage> {
    const limit = opts.limit ?? 50;
    const offset = opts.offset ?? 0;
    const symbol = opts.symbol?.toUpperCase();
    // Newest-exit-first, matching the real backend's ordering.
    const sorted = [...TRADE_HISTORY_TRADES].sort(
      (a, b) => new Date(b.exit_ts ?? 0).getTime() - new Date(a.exit_ts ?? 0).getTime()
    );
    const filtered = symbol ? sorted.filter((t) => t.symbol === symbol) : sorted;
    return delay({
      trades: filtered.slice(offset, offset + limit),
      // Summary over the FULL filtered set, not just the page -- matches
      // the real backend's contract exactly (pilots/trade_history.py).
      summary: realizedSummary(filtered),
      total: filtered.length,
      limit,
      offset,
      symbols: Array.from(new Set(TRADE_HISTORY_TRADES.map((t) => t.symbol))).sort(),
      available: true,
      source: "durable_store",
      last_ingested_at: new Date(Date.now() - 2 * 3600000).toISOString(),
    });
  },

  async getPortfolioAttribution(
    _lookbackDays = 60,
  ): Promise<PortfolioAttribution> {
    return delay(mockPortfolioAttribution());
  },

  async getBrinsonFachlerAttribution(
    rows: BrinsonFachlerRow[],
  ): Promise<BrinsonFachlerResult> {
    // Throws ApiError(..., 422) synchronously on structurally bad input --
    // matches the live endpoint's honesty contract (a 422 shows the server's
    // error message inline, not a generic failure).
    return delay(mockComputeBrinsonFachler(rows));
  },

  async getAlerts(limit = 50): Promise<AlertsFeed> {
    const feed = mockAlerts();
    return delay({ ...feed, entries: feed.entries.slice(0, limit) });
  },

  async getForecast(ticker: string, horizon = 30): Promise<ForecastSkill> {
    return delay(mockForecast(ticker, horizon));
  },

  async getSectorSelection(
    target: string,
    n = 3,
  ): Promise<SectorSelectionView> {
    return delay(mockSectorSelection(target, n));
  },

  async getRollingBeta(ticker: string, window = 60): Promise<RollingBeta> {
    return delay(mockRollingBeta(ticker, window));
  },

  async getModels(): Promise<ModelRow[]> {
    return delay(MODELS);
  },

  // ---- On-demand AI generation (data base, :8603) ----
  // Deliberately keyed off `NVDA` for the honest `available: false` branch of
  // ALL THREE (a different `reason` each time) so a single symbol exercises
  // every disabled/error rendering path; every other symbol gets the
  // available:true happy path. Never automatic — only called from a Generate
  // button click (see SymbolDetail.tsx).
  async generateCommentary(ticker: string): Promise<AiCommentaryResponse> {
    const sym = ticker.trim().toUpperCase();
    if (sym === "NVDA") {
      return delay(
        { available: false, reason: "missing_key", payload: null },
        400,
      );
    }
    return delay(
      {
        available: true,
        reason: null,
        payload: {
          headline: `Mean-reversion entry on a healthy uptrend for ${sym}.`,
          why_now: `${sym} pulled back to its rising 50-day average on below-average volume while the broader regime stays risk-on — the kind of shallow, orderly dip the signal is designed to buy rather than a breakdown to avoid.`,
          key_risks: [
            "A broad market risk-off shift would compress conviction across the whole book, not just this name.",
            "Elevated implied volatility ahead of the next earnings print could reprice the setup quickly.",
          ],
          invalidation: `A daily close below the 200-day SMA invalidates the uptrend thesis for ${sym}.`,
        },
      },
      400,
    );
  },

  async generateChart(ticker: string): Promise<AiChartResponse> {
    const sym = ticker.trim().toUpperCase();
    if (sym === "NVDA") {
      // The chart itself rendered fine — only the AI narrative failed. The
      // image must still render on the card even though available is false.
      return delay(
        {
          available: false,
          reason: "generation_failed",
          payload: null,
          chart_png_base64: MOCK_CHART_PNG_BASE64,
        },
        400,
      );
    }
    return delay(
      {
        available: true,
        reason: null,
        payload: {
          pattern_name: "ascending triangle",
          trend_direction: "bullish",
          support_levels: [
            "recent low near the 50-day average",
            "prior breakout zone",
          ],
          resistance_levels: ["swing high from the last rally"],
          narrative: `${sym} is consolidating in a tightening range with a flat resistance line and rising higher-lows underneath it — a classic ascending-triangle continuation setup. A close above the recent swing high would confirm the breakout; volume has been contracting into the apex, typical ahead of a resolution.`,
          confidence: "medium",
        },
        chart_png_base64: MOCK_CHART_PNG_BASE64,
      },
      400,
    );
  },

  async generateResearch(ticker: string): Promise<AiResearchResponse> {
    const sym = ticker.trim().toUpperCase();
    if (sym === "NVDA") {
      return delay(
        { available: false, reason: "disabled", payload: null },
        400,
      );
    }
    return delay(
      {
        available: true,
        reason: null,
        payload: {
          thesis_context: `${sym}'s setup is grounded in a mix of steady demand trends and a favorable macro backdrop, with no major red flags in the most recently retrieved news or earnings coverage.`,
          catalysts: [
            "Q3 earnings call scheduled in the next few weeks",
            "Analyst day presentation flagged for early next month",
          ],
          risk_factors: [
            "Input cost commentary in the most recent earnings call flagged margin pressure",
          ],
          recent_developments: [
            "Reported quarterly results modestly ahead of consensus estimates",
            "Announced a new product line extension covered by several trade outlets",
          ],
          data_confidence: "medium",
          sources_note:
            "Based on 4 FMP headlines from the past 7 days and the most recent earnings date.",
        },
      },
      400,
    );
  },

  // Equity-only Quick Trade ticket -- options-free counterpart to
  // postOptionsOrder's stock branch above (see EquityOrderTicket.tsx).
  // Shares its fill math with that branch via applyMockStockFill so the two
  // can't silently drift apart.
  async postPaperEquityOrder(req: EquityOrderRequest): Promise<EquityOrderResult> {
    console.log(`[mockApi] postPaperEquityOrder (${req.isLive ? 'LIVE' : 'PAPER'}):`, req);
    if (req.isLive) {
      return delay({
        ok: false,
        order_id: null,
        message: "Live order execution is disabled in Advisory-Only mode. Please use paper mode.",
      }, 500);
    }

    const symbol = (req.symbol || "").trim().toUpperCase();
    if (!symbol) {
      return delay({ ok: false, order_id: null, message: "Symbol is required." }, 200);
    }
    const side: 'BUY' | 'SELL' = req.side?.toLowerCase() === 'sell' ? 'SELL' : 'BUY';

    const result = applyMockStockFill({
      symbol,
      side,
      quantity: req.quantity,
      dollarAmount: req.dollar_amount,
      limitPrice: req.limit_price,
      orderIdPrefix: "eq_ord",
    });
    return delay(result, 600);
  },

  async getObservabilitySummary(
    range: PerfRange,
    horizon = 30,
  ): Promise<ObservabilitySummary> {
    return delay(mockObservabilitySummary(range, horizon));
  },

  async getObservabilityLogs(limit = 300): Promise<LogAggregation> {
    return delay(
      readObservabilityColdStart()
        ? mockEmptyLogAggregation("No log file yet at logs/investyo.log.")
        : mockObservabilityLogs(limit),
    );
  },

  async putMacroGate(
    enabled: boolean,
    _reason: string,
  ): Promise<MacroGateUpdateResult> {
    writeMacroGateEnabled(enabled);
    return delay(
      {
        written: ["MACRO_REGIME_GATE_ENABLED"],
        enabled,
        applies: "next_daemon_restart",
        ok: true,
        store_override_synced: false,
        store_conflict: null,
        note:
          "Written to .env. settings is not patched in-process — this API " +
          "and any already-launched pipeline still use the previous value " +
          "until restarted.",
      },
      150,
    );
  },

  async getStrategyMatrix(): Promise<StrategyMatrix> {
    return delay(mockStrategyMatrix());
  },

  async getDynamicWeights(): Promise<DynamicWeights> {
    return delay(mockDynamicWeights(readDynamicWeightsVariant()));
  },

  async getStrategyHealth(): Promise<StrategyHealthRow[]> {
    return delay(STRATEGY_HEALTH_ROWS);
  },

  async getValidationTrend(): Promise<ValidationTrendSnapshot> {
    return delay(VALIDATION_TREND_SNAPSHOT);
  },

  async getGravityAuditStatus(): Promise<GravityAuditStatus> {
    return delay(GRAVITY_AUDIT_STATUS_MOCK);
  },

  // Early days on purpose: a few scored 5-day calls (too few to judge) and
  // nothing due yet at 20 and 60 days, the state the real log starts in.
  async getAdviceScorecard(): Promise<AdviceScorecard> {
    return delay<AdviceScorecard>(mockAdviceScorecard());
  },

  // ---- Recommendation Tracking & Calibration ----
  // Honest fixture: exercises EVERY null/empty branch the screen must handle —
  // an under-min calibration bin (win_rate: null), an incomplete rec-tracking
  // row (model/actual_return null, trade_id null), an MFE/MAE point with a
  // null edge_ratio, and a decision journal entry with an unlinked trade
  // (trade_id: null). None of these are fabricated defaults (CONSTRAINT #4).
  async getCalibrationSummary(horizon = 30): Promise<CalibrationSummary> {
    return delay<CalibrationSummary>({
      calibration: {
        bins: [
          {
            bin_low: 0.4,
            bin_high: 0.5,
            bin_center: 0.45,
            conviction_mean: 0.46,
            win_rate: 0.42,
            count: 12,
            perfect_calibration: 0.45,
          },
          {
            bin_low: 0.5,
            bin_high: 0.6,
            bin_center: 0.55,
            conviction_mean: 0.55,
            win_rate: 0.58,
            count: 18,
            perfect_calibration: 0.55,
          },
          {
            bin_low: 0.6,
            bin_high: 0.7,
            bin_center: 0.65,
            conviction_mean: 0.66,
            win_rate: 0.71,
            count: 9,
            perfect_calibration: 0.65,
          },
          {
            // under min_trades_per_bin -> win_rate null (insufficient data)
            bin_low: 0.9,
            bin_high: 1.0,
            bin_center: 0.95,
            conviction_mean: 0.95,
            win_rate: null,
            count: 2,
            perfect_calibration: 0.95,
          },
        ],
        total: 41,
        // count-weighted over the 3 scored bins
        overall_win_rate: (0.42 * 12 + 0.58 * 18 + 0.71 * 9) / 39,
        // mean(|0.42-0.45|, |0.58-0.55|, |0.71-0.65|) = 0.04
        calibration_error: (0.03 + 0.03 + 0.06) / 3,
        n_scored_bins: 3,
        n_bins: 10,
        min_trades_per_bin: 5,
        reason: null,
      },
      recommendation_tracking: {
        horizon_days: horizon,
        model_return: 0.041,
        operator_return: 0.028,
        delta: -0.013,
        n_signals: 3,
        n_acted: 1,
        n_completed: 2,
        n_with_exit: 1,
        rows: [
          {
            symbol: "AAPL",
            signal_ts: "2026-06-20T14:00:00Z",
            signal_action: "BUY",
            conviction: 0.72,
            action_taken: "acted",
            model_return: 0.055,
            actual_return: 0.028,
            days_held: 14,
            trade_id: 42,
            completed: true,
          },
          {
            symbol: "MSFT",
            signal_ts: "2026-06-22T14:00:00Z",
            signal_action: "STRONG BUY",
            conviction: 0.81,
            action_taken: "passed",
            model_return: 0.031,
            actual_return: null,
            days_held: null,
            trade_id: null,
            completed: true,
          },
          {
            // horizon not elapsed -> model_return null, not completed
            symbol: "NVDA",
            signal_ts: "2026-07-15T14:00:00Z",
            signal_action: "BUY",
            conviction: 0.66,
            action_taken: "passed",
            model_return: null,
            actual_return: null,
            days_held: null,
            trade_id: null,
            completed: false,
          },
        ],
        reason: null,
      },
      mfe_mae: {
        points: [
          {
            symbol: "AAPL",
            mfe: 0.082,
            mae: 0.031,
            edge_ratio: 2.65,
            conviction: 0.72,
            action: "BUY",
          },
          {
            symbol: "MSFT",
            mfe: 0.054,
            mae: 0.048,
            edge_ratio: 1.13,
            conviction: 0.81,
            action: "HOLD",
          },
          // honest null edge_ratio (MAE was 0 -> undefined ratio, not fabricated)
          {
            symbol: "XOM",
            mfe: 0.026,
            mae: 0.061,
            edge_ratio: null,
            conviction: null,
            action: "SELL",
          },
        ],
        reason: null,
      },
      recent_decisions: {
        decisions: [
          {
            symbol: "AAPL",
            action_taken: "acted",
            signal_action: "BUY",
            conviction: 0.72,
            notes: "took full size",
            timestamp: "2026-07-16T15:12:00Z",
            signal_ts: "2026-06-20T14:00:00Z",
            trade_id: 42,
          },
          {
            // unlinked: no trade matched within 24h -> trade_id null, never fabricated
            symbol: "MSFT",
            action_taken: "passed",
            signal_action: "STRONG BUY",
            conviction: 0.81,
            notes: "",
            timestamp: "2026-07-15T09:03:00Z",
            signal_ts: "2026-06-22T14:00:00Z",
            trade_id: null,
          },
        ],
        reason: null,
      },
    });
  },

  async getEdgeByStrategy(): Promise<EdgeByStrategy> {
    return delay<EdgeByStrategy>({
      rows: [
        {
          strategy: "trend-following",
          n_trades: 8,
          mean_edge_ratio: 2.31,
          median_edge_ratio: 2.05,
          mean_mfe: 0.074,
          mean_mae: 0.033,
          n_zero_mae_trades: 1,
        },
        {
          strategy: "dip-buyer",
          n_trades: 5,
          mean_edge_ratio: 1.42,
          median_edge_ratio: 1.28,
          mean_mfe: 0.051,
          mean_mae: 0.041,
          n_zero_mae_trades: 0,
        },
        {
          strategy: "(untagged)",
          n_trades: 3,
          mean_edge_ratio: 0.88,
          median_edge_ratio: 0.9,
          mean_mfe: 0.029,
          mean_mae: 0.036,
          n_zero_mae_trades: 0,
        },
      ],
      reason: null,
    });
  },

  async logDecision(
    body: DecisionCreateRequest,
  ): Promise<DecisionCreateResult> {
    // Mock trade-link resolution: only an "acted" AAPL decision matches a
    // (mock) trade within 24h -> trade_id set, trade_linked true. Every other
    // case is honestly unlinked (trade_id null) — exercising BOTH render paths
    // ("linked to trade #N" vs "no trade match within 24h").
    const linked =
      body.action_taken === "acted" && body.symbol.toUpperCase() === "AAPL";
    const entry = {
      symbol: body.symbol.toUpperCase(),
      action_taken: body.action_taken,
      signal_action: body.signal_action,
      conviction: body.conviction,
      notes: body.notes,
      timestamp: new Date().toISOString(),
      signal_ts: body.signal_ts ?? "",
      trade_id: linked ? 42 : null,
    };
    MOCK_DECISION_LOG.unshift(entry);
    return delay<DecisionCreateResult>({ ...entry, trade_linked: linked }, 150);
  },

  async getDecisions(opts?: {
    symbol?: string;
    limit?: number;
  }): Promise<DecisionEntry[]> {
    let rows = MOCK_DECISION_LOG;
    if (opts?.symbol) {
      const sym = opts.symbol.toUpperCase();
      rows = rows.filter((r) => r.symbol === sym);
    }
    return delay(rows.slice(0, opts?.limit ?? 20));
  },

  async getCommands(): Promise<CommandManifest> {
    return delay(MOCK_COMMAND_MANIFEST);
  },

  async getExecutionQueue(
    params?: ExecutionQueueParams,
  ): Promise<ExecutionQueue> {
    let items = MOCK_EXECUTION_QUEUE.intents;
    if (params) {
      if (params.action && params.action !== "ALL") {
        items = items.filter(
          (i) => i.action.toUpperCase() === params.action?.toUpperCase(),
        );
      }
      if (params.follow_type && params.follow_type !== "ALL") {
        items = items.filter(
          (i) =>
            i.follow_type?.toLowerCase() === params.follow_type?.toLowerCase(),
        );
      }
      if (params.status_filter && params.status_filter !== "ALL") {
        if (params.status_filter === "Ready") {
          items = items.filter((i) => i.allow_place);
        } else if (params.status_filter === "Blocked") {
          items = items.filter((i) => !i.allow_place);
        }
      }
      if (params.min_conviction !== undefined && params.min_conviction > 0) {
        items = items.filter(
          (i) =>
            i.conviction !== null &&
            i.conviction >= (params.min_conviction ?? 0),
        );
      }
    }
    const available_follow_types = Array.from(
      new Set(
        MOCK_EXECUTION_QUEUE.intents
          .map((i) => i.follow_type)
          .filter((v): v is string => Boolean(v)),
      ),
    ).sort();
    return delay({
      ...MOCK_EXECUTION_QUEUE,
      n_intents: items.length,
      n_placeable: items.filter((i) => i.allow_place).length,
      intents: items,
      available_follow_types,
    });
  },

  async setStrategyModules(
    body: StrategyModulesUpdate,
  ): Promise<StrategyModulesUpdateResult> {
    // Persist so a subsequent GET reflects the change, and set the drift marker
    // (the .env write does not reach the "running process" until restart).
    try {
      localStorage.setItem(
        STRATEGY_KEY,
        JSON.stringify({ weights: body.weights, disabled: body.disabled }),
      );
      localStorage.setItem(STRATEGY_DRIFT_KEY, "1");
    } catch {
      /* ignore quota */
    }
    return delay({
      written: ["SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"],
      configured_weights: body.weights,
      disabled: [...body.disabled].sort(),
      applies: "next_daemon_restart",
      note:
        "Written to .env. settings is not patched in-process — this API, the " +
        "running daemon, and any already-launched pipeline still use the " +
        "previous values until restarted.",
    });
  },

  async getCronStatus(): Promise<CronStatus> {
    return {
      jobs: [
        {
          title: "Daily: Full pipeline refresh + morning digest",
          description: "Runs the master orchestrator",
          schedule: "0 21 * * 1-5",
          command: "cd /opt/investyo && .venv/bin/python main_orchestrator.py",
        },
        {
          title: "Daily: Strategy validation staleness",
          description: "Fires a CRITICAL alert",
          schedule: "0 8 * * *",
          command:
            "cd /opt/investyo && .venv/bin/python scripts/preflight_check.py",
        },
      ],
    };
  },

  async getTunables(): Promise<TunablesResponse> {
    return delay(mockTunables());
  },

  async updateTunables(
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ): Promise<TunablesUpdateResult> {
    return delay(applyTunables(values, confirm));
  },

  async getSentimentSettings(): Promise<TunablesResponse> {
    return delay(mockSentimentTunables());
  },

  async updateSentimentSettings(
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ): Promise<TunablesUpdateResult> {
    return delay(applySentimentTunables(values, confirm));
  },

  async getSectorSelectionSettings(): Promise<TunablesResponse> {
    return delay(mockSectorSelectionTunables());
  },

  async updateSectorSelectionSettings(
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ): Promise<TunablesUpdateResult> {
    return delay(applySectorSelectionTunables(values, confirm));
  },

  async getFmpSettings(): Promise<TunablesResponse> {
    return delay(mockFmpTunables());
  },

  async updateFmpSettings(
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ): Promise<TunablesUpdateResult> {
    return delay(applyFmpTunables(values, confirm));
  },

  async getFeatureFlags(): Promise<TunablesResponse> {
    return delay(mockFeatureFlagsTunables());
  },

  async updateFeatureFlags(
    values: Record<string, any>,
    confirm?: SettingsConfirmMap,
  ): Promise<TunablesUpdateResult> {
    return delay(applyFeatureFlagsTunables(values, confirm ?? {}));
  },

  async getSettingsReference(): Promise<SettingsReferenceResponse> {
    return delay(mockSettingsReference());
  },

  async updateSettingsReference(
    values: Record<string, boolean>,
    confirm: SettingsConfirmMap = {},
  ): Promise<TunablesUpdateResult> {
    return delay(applySettingsReference(values, confirm));
  },

  // ---- Phase-4 Data Explorer / Signal Breakdown / Forecast Viewer ----
  // "ZZZZ" is the honest cold-start / no-coverage fixture symbol across all
  // three: [] bars, 404 fundamentals/forecast, all-null signal breakdown.
  async getDataBars(symbol: string, lookbackDays = 252): Promise<Bar[]> {
    if (symbol.toUpperCase() === "ZZZZ") return delay([]); // empty-state branch
    const n = Math.min(lookbackDays, 120);
    const rng = seeded(symbol.length * 7 + 13);
    const bars: Bar[] = [];
    let close = 100 + symbol.charCodeAt(0);
    const start = Date.now() - n * 86_400_000;
    for (let i = 0; i < n; i++) {
      close = Math.max(1, close * (1 + (rng() - 0.48) * 0.03));
      const open = close * (1 + (rng() - 0.5) * 0.01);
      const high = Math.max(open, close) * (1 + rng() * 0.01);
      const low = Math.min(open, close) * (1 - rng() * 0.01);
      bars.push({
        date: new Date(start + i * 86_400_000).toISOString().slice(0, 10),
        Open: round2(open),
        High: round2(high),
        Low: round2(low),
        Close: round2(close),
        // one honest null-volume row so the table exercises "—", not "0"
        Volume: i === n - 1 ? null : Math.round(1e6 + rng() * 5e6),
      });
    }
    return delay(bars);
  },

  async getDataFundamentals(symbol: string): Promise<Fundamentals> {
    if (symbol.toUpperCase() === "ZZZZ") throw notFoundSymbol(symbol); // 404 branch
    return delay<Fundamentals>({
      shortName: `${symbol.toUpperCase()} Mock Corp`,
      sector: "Technology",
      trailingPE: 24.6,
      priceToBook: 7.1,
      returnOnEquity: 0.34,
      dividendYield: 0.0057,
      debtToEquity: 152.0,
      trailingEps: 6.42,
      // honest null: this symbol's provider didn't compute a payout ratio
      payoutRatio: null,
    });
  },

  // On-demand FMP peer-comparison ticker group -- mirrors the real
  // GET /data/peers/{symbol} contract (settings.FMP_PEERS_ENABLED gate) with
  // a small fixed peer list for a couple of fixture symbols, and an honest
  // empty list + reason for anything else (never a fabricated peer group).
  async getPeers(
    symbol: string,
  ): Promise<{ symbol: string; peers: string[]; reason: string | null }> {
    const sym = symbol.toUpperCase().trim();
    const PEER_GROUPS: Record<string, string[]> = {
      AAPL: ["MSFT", "GOOGL", "AMZN"],
      MSFT: ["AAPL", "GOOGL", "ADBE"],
    };
    const peers = PEER_GROUPS[sym] ?? [];
    return delay({
      symbol: sym,
      peers,
      reason: peers.length ? null : "No peer data available for this symbol.",
    });
  },

  // Free-text name/ticker search over SCREENER_UNIVERSE (defined below, near
  // seeded()). An honest empty result + reason when nothing matches -- never
  // a fabricated hit.
  async getSymbolSearch(query: string, limit?: number): Promise<SymbolSearchResponse> {
    const q = query.trim().toLowerCase();
    const results = q
      ? SCREENER_UNIVERSE
          .filter((r) => r.symbol.toLowerCase().includes(q) || (r.company_name ?? "").toLowerCase().includes(q))
          .slice(0, limit ?? 20)
          .map((r) => ({
            symbol: r.symbol,
            name: r.company_name,
            currency: "USD",
            exchange: r.exchange,
            exchange_full_name: r.exchange_short_name,
          }))
      : [];
    return delay<SymbolSearchResponse>({
      query: query.trim(),
      results,
      reason: results.length ? null : "No matching symbols found.",
    });
  },

  // Sector/industry/market-cap/price/beta/dividend/volume screener over
  // SCREENER_UNIVERSE. An honest empty result + reason when a filter
  // combination matches nothing.
  async getScreenerResults(filters: ScreenerFilters): Promise<ScreenerResultsResponse> {
    const results = SCREENER_UNIVERSE.filter((r) => matchesScreenerFilters(r, filters));
    return delay<ScreenerResultsResponse>({
      results,
      reason: results.length ? null : "No symbols matched these filters.",
    });
  },

  // Sector/industry enums derived from the SAME fixture universe (never a
  // richer list than what the screener above can actually return).
  async getScreenerFilterOptions(): Promise<ScreenerFilterOptions> {
    const sectors = [...new Set(SCREENER_UNIVERSE.map((r) => r.sector).filter((s): s is string => !!s))].sort();
    const industries = [...new Set(SCREENER_UNIVERSE.map((r) => r.industry).filter((s): s is string => !!s))].sort();
    return delay<ScreenerFilterOptions>({ sectors, industries });
  },

  async getMacro(): Promise<MacroSnapshot> {
    return delay<MacroSnapshot>({
      VIXCLS: 17.3,
      T10Y2Y: -0.38,
      sahm_rule: 0.13,
      high_yield_oas: 3.42,
      // honest null: FRED hadn't published today's real yield yet
      real_yield_10y: null,
    });
  },

  async getMacroHistory(
    series = "VIXCLS",
    lookbackDays = 180,
  ): Promise<MacroHistorySeries> {
    const seriesId = series.trim().toUpperCase();
    // macro_history has been backfilled for much longer than news_history
    // (the sentiment archive only started 2026-07 -- see getSentimentHistory
    // below), so a full 180-day VIX series is an honest fixture, not an
    // overstatement of real coverage.
    const rng = seeded(seriesId.length * 11 + lookbackDays);
    const days = Math.min(lookbackDays, 180);
    const points: MacroHistorySeries["points"] = [];
    let vix = 16.5;
    const now = Date.now();
    for (let i = days; i >= 0; i--) {
      vix += (rng() - 0.5) * 1.4 + (16.5 - vix) * 0.06; // mean-reverting walk
      vix = Math.max(9, vix);
      const date = new Date(now - i * 86_400_000).toISOString().slice(0, 10);
      // One honest gap day (FRED hadn't published yet / market holiday) —
      // never a carried-forward or fabricated value.
      const gap = i === 3;
      points.push({ date, value: gap ? null : +vix.toFixed(2) });
    }
    return delay<MacroHistorySeries>({
      series_id: seriesId,
      points,
      reason: null,
    });
  },

  // Mirrors api/data_api.py::get_quotes's real per-symbol dead-letter
  // contract exactly: a symbol the provider can't resolve is simply OMITTED
  // from the response dict, never a fabricated placeholder row (CONSTRAINT
  // #4). "V" is the fixed honesty-fixture symbol for the "unreachable"
  // branch -- it's a real, always-present member of SYMBOL_UNIVERSE (a
  // PORTFOLIO position), so MarketDataHealth's tracked-universe check always
  // exercises it. Every OTHER symbol resolves, alternating realtime-labelled
  // (FMP, fresh) vs. delayed (yfinance, `is_stale: true` by design -- see
  // CLAUDE.md's Market-data layer note) by a deterministic hash so at least
  // one stale row is always present too, never an all-green fixture.
  async getDataQuotes(symbols: string[]): Promise<QuotesResponse> {
    const out: QuotesResponse = {};
    for (const raw of symbols) {
      const sym = raw.trim().toUpperCase();
      if (!sym || sym === "V") continue; // dead-lettered: provider fetch failed
      const rng = seeded(sym.charCodeAt(0) * 31 + sym.length * 7);
      const delayed = sym.charCodeAt(0) % 2 === 1; // odd leading char -> yfinance (delayed feed)
      const base = 40 + (sym.charCodeAt(sym.length - 1) % 40) * 5;
      const price = +(base + rng() * 20).toFixed(2);
      out[sym] = {
        symbol: sym,
        price,
        bid: +(price - 0.05).toFixed(2),
        ask: +(price + 0.05).toFixed(2),
        timestamp: new Date(
          Date.now() - (delayed ? 15 * 60_000 : 2_000),
        ).toISOString(),
        is_stale: delayed,
        source: delayed ? "yfinance" : "fmp",
      };
    }
    // Realistic per-call timing variance: deterministic per the first
    // requested symbol (so a test asserting on a specific symbol's latency
    // bucket is reproducible) rather than the module's flat 260ms default --
    // the whole point of this fixture is to exercise the client's own
    // performance.now() measurement with a genuinely varying number.
    const primary = symbols[0]?.trim().toUpperCase() ?? "";
    const jitter = seeded(primary.length * 17 + 3);
    const ms = 40 + Math.round(jitter() * 220);
    return delay(out, ms);
  },

  async getRecommendations(limit = 25): Promise<RecommendationsResponse> {
    // Ranked BUY picks, conviction-descending. The last row is the honest-null
    // fixture (no conviction/score/price/buy_range/sector) so the UI's "—" path
    // is exercised, never a fabricated 0 (CONSTRAINT #4).
    const all: Recommendation[] = [
      {
        symbol: "NVDA",
        action: "STRONG BUY",
        conviction: 0.88,
        score: 118.4,
        buy_range: "Buy Zone: $118.00 - $126.00",
        sector: "Information Technology",
        price: 128.72,
      },
      {
        symbol: "AAPL",
        action: "BUY",
        conviction: 0.72,
        score: 96.8,
        buy_range: "Buy Zone: $210.00 - $222.00",
        sector: "Information Technology",
        price: 224.15,
      },
      {
        symbol: "JPM",
        action: "BUY",
        conviction: 0.64,
        score: 78.9,
        buy_range: "Buy Zone: $196.00 - $203.00",
        sector: "Financials",
        price: 205.6,
      },
      {
        symbol: "XOM",
        action: "BUY",
        conviction: 0.58,
        score: 71.2,
        buy_range: "Buy Zone: $106.00 - $111.00",
        sector: "Energy",
        price: 112.4,
      },
      {
        symbol: "ZZ",
        action: "BUY",
        conviction: null,
        score: null,
        buy_range: null,
        sector: null,
        price: null,
      },
    ];
    const recommendations = all.map((r) => ({
      ...r,
      headline: mockHeadline(r.action),
      evidence_note: MOCK_EVIDENCE_NOTE,
    })).slice(0, Math.max(1, Math.min(limit, 200)));
    return delay<RecommendationsResponse>({
      recommendations,
      count: recommendations.length,
      as_of: "2026-07-11T21:05:00+00:00",
      reason: recommendations.length
        ? null
        : "No BUY-rated recommendations in the latest snapshot yet.",
    });
  },

  async getDataUniverse(): Promise<UniverseListResponse> {
    const isFallback = MOCK_ACTIVE_WATCHLIST.length === 0;
    const effective = isFallback
      ? [...MOCK_DATA_UNIVERSE].sort()
      : [...MOCK_ACTIVE_WATCHLIST].sort();
    const note = isFallback
      ? `DEFAULT_TICKERS (${MOCK_DATA_UNIVERSE.length} symbol(s)) is very likely the effective ` +
        "per-cycle universe right now (no watchlist/discovery symbols configured), " +
        "though held Robinhood positions -- not reflected here -- are unioned on " +
        "top of it at run time and are never suppressed by it."
      : `DEFAULT_TICKERS (${MOCK_DATA_UNIVERSE.length} symbol(s)) is NOT the effective per-cycle ` +
        `universe: ${effective.length} symbol(s) from your watchlist/discovery ` +
        "take precedence, and DEFAULT_TICKERS is not consulted at all this cycle. " +
        "Held Robinhood positions (not reflected here) may add further symbols on " +
        "top of this.";
    return delay<UniverseListResponse>({
      symbols: [...MOCK_DATA_UNIVERSE],
      count: MOCK_DATA_UNIVERSE.length,
      effective_symbols: effective,
      effective_count: effective.length,
      default_tickers_is_fallback: isFallback,
      note,
    });
  },

  async updateDataUniverse(
    symbols: string[],
  ): Promise<{ status: string; symbols: string[] }> {
    // Mirror the backend PUT: strip/upper/dedupe, then replace the whole list.
    const cleaned = Array.from(
      new Set(symbols.map((s) => s.trim().toUpperCase()).filter(Boolean)),
    );
    MOCK_DATA_UNIVERSE = cleaned;
    return delay({ status: "updated", symbols: [...cleaned] });
  },

  async reincludeSymbol(symbol: string): Promise<SymbolReincludeResult> {
    // Mirror the backend: SymbolRatingStore.reinclude() inserts a synthetic
    // GOOD event rather than deleting history, so the streak becomes 0 (not
    // "no history" / null). Mutates the SAME fixture state getSyncReport()
    // reads (MOCK_RATING_OVERRIDES) so a subsequent reload genuinely shows
    // the symbol no longer excluded -- this is the "make the mock actually
    // mutate its fixture" requirement, not just a canned success response.
    const sym = symbol.trim().toUpperCase();
    MOCK_RATING_OVERRIDES[sym] = { consecutive_bad_cycles: 0, excluded: false };
    return delay({ symbol: sym, reincluded: true });
  },

  async getSignalBreakdown(symbol: string): Promise<SignalBreakdown> {
    const s = symbol.toUpperCase();
    if (s === "ZZZZ") {
      // cold-start honesty: no bars → all-null, empty modules (never fabricated)
      return delay<SignalBreakdown>({
        symbol: s,
        action: null,
        headline: null,
        evidence_note: null,
        conviction: null,
        final_score: null,
        modules: [],
      });
    }
    const modules: SignalModuleScore[] = [
      {
        name: "timeseries_momentum",
        score: 0.62,
        weight: 20,
        contribution: 12.4,
      },
      // honest null: cross-sectional modules need the cycle's universe-wide
      // pre_compute, which this per-symbol endpoint never runs (live
      // api/metrics_api.py::_needs_cycle_context returns null for them)
      {
        name: "cross_sectional_momentum",
        score: null,
        weight: 15,
        contribution: null,
      },
      { name: "multifactor", score: null, weight: 15, contribution: null },
      { name: "macd_momentum", score: 0.44, weight: 12, contribution: 5.28 },
      // honest null: this module didn't run for the symbol this cycle
      {
        name: "rsi2_mean_reversion",
        score: null,
        weight: 10,
        contribution: null,
      },
    ];
    return delay<SignalBreakdown>({
      symbol: s,
      action: "BUY",
      headline: mockHeadline("BUY"),
      evidence_note: MOCK_EVIDENCE_NOTE,
      conviction: 0.58,
      final_score: 20,
      modules,
    });
  },

  async getSignalImportance(symbols: string[]): Promise<SignalImportance> {
    // Deterministic per the request's symbol set so the fixture is stable
    // across re-renders, but varies if the caller's universe changes.
    const requested = symbols
      .map((s) => s.trim().toUpperCase())
      .filter(Boolean);
    const rng = seeded(
      requested.reduce((a, s) => a + s.length, requested.length * 13),
    );
    const names = [
      "timeseries_momentum",
      "cross_sectional_momentum",
      "multifactor",
      "macd_momentum",
      "rsi2_mean_reversion",
      // Honest empty row: a module that scored 0 of the requested symbols
      // this batch (e.g. news_catalyst with no news provider configured) —
      // never a fabricated 0, and never silently absent from the list.
      "news_catalyst",
    ];
    // mean_abs_contribution is in SCORE POINTS, like the live endpoint
    // (api/metrics_api.py::_signal_importance): mean(|score| * weight) with
    // score in [-1, 1] and the settings.SIGNAL_WEIGHTS defaults (10-45
    // points per module), so a value is at most that module's weight. The
    // live rows carry only name / mean_abs_contribution / n_symbols_scored,
    // so this fixture carries nothing else either (no normalized share or
    // config weight the real backend never sends).
    const DEFAULT_WEIGHTS: Record<string, number> = {
      timeseries_momentum: 15,
      cross_sectional_momentum: 15,
      multifactor: 15,
      macd_momentum: 15,
      rsi2_mean_reversion: 10,
    };
    const rows: SignalImportanceRow[] = names.map((name) => {
      if (name === "news_catalyst") {
        return { name, mean_abs_contribution: null, n_symbols_scored: 0 };
      }
      const weight = DEFAULT_WEIGHTS[name] ?? 10;
      return {
        name,
        mean_abs_contribution: +(weight * (0.15 + 0.7 * rng())).toFixed(2),
        n_symbols_scored: Math.max(1, requested.length - Math.floor(rng() * 2)),
      };
    });
    rows.sort(
      (a, b) =>
        (b.mean_abs_contribution ?? -1) - (a.mean_abs_contribution ?? -1),
    );
    return delay<SignalImportance>({
      rows,
      n_symbols_requested: Math.min(requested.length, 25),
      n_symbols_scored:
        requested.length > 0 ? Math.max(1, requested.length - 1) : 0,
    });
  },

  async getSentimentDynamics(symbol: string): Promise<SentimentDynamics> {
    // Illustrative "available" example (this repo's USE_MOCK convention) —
    // the real endpoint can also return source: "unavailable" with all
    // three agent-derived fields null; see SentimentDynamics.test.tsx. Real
    // possible publishers only ("Reuters"/"Bloomberg"/"MarketWatch", or the
    // literal source string "fmp") — NEVER "SEC EDGAR" or any
    // EDGAR/Google-News-flavored publisher, since this data path
    // (signals/news_catalyst.py's FMP-only dispatcher)
    // structurally cannot return those.
    const sym = symbol.toUpperCase();
    return delay<SentimentDynamics>({
      ticker: sym,
      date: new Date().toISOString(),
      sentiment_score: 0.15,
      sentiment_intensity: 0.72,
      credibility_score: 0.85,
      volatility_persistence: 0.94,
      source: "antigravity_agent",
      headlines: [
        {
          title: `${sym} Guidance Beats Estimates as Demand Holds Up`,
          publisher: "Reuters",
          url: "https://example.com/news/1",
          published_at: new Date(Date.now() - 3 * 3_600_000).toISOString(),
          score: 0.62,
          probabilities: { positive: 0.71, neutral: 0.22, negative: 0.07 },
        },
        {
          title: `Analysts Weigh In After ${sym}'s Latest Product Announcement`,
          publisher: "Bloomberg",
          url: "https://example.com/news/2",
          published_at: new Date(Date.now() - 18 * 3_600_000).toISOString(),
          score: 0.08,
          probabilities: { positive: 0.38, neutral: 0.47, negative: 0.15 },
        },
        {
          title: `Supply-Chain Concerns Weigh on ${sym} Shares`,
          publisher: "MarketWatch",
          url: null,
          published_at: new Date(Date.now() - 46 * 3_600_000).toISOString(),
          score: -0.34,
          probabilities: { positive: 0.11, neutral: 0.29, negative: 0.6 },
        },
      ],
      earnings_catalyst: {
        next_earnings_date: new Date(Date.now() + 3 * 86_400_000).toISOString(),
        hours_to_earnings: 72,
        status: "dampened",
        multiplier: 0.5,
      },
      provider_used: "fmp",
      source_breakdown: { Reuters: 1, Bloomberg: 1, MarketWatch: 1 },
      raw_sentiment_avg: 0.12,
      dampened_sentiment_score: 0.06,
      attention_score: 1.45,
      sector_heat_factor: 2.1,
    });
  },

  async getSentimentHistory(
    symbol: string,
    _lookbackDays = 180,
  ): Promise<SentimentHistory> {
    const sym = symbol.toUpperCase();
    if (!SYMBOL_UNIVERSE.has(sym)) {
      return delay<SentimentHistory>({
        symbol: sym,
        points: [],
        reason: `No archived sentiment history for ${sym} yet.`,
      });
    }
    // HONEST fixture depth: news_history is a forward-archive that only
    // started 2026-07 (see HistoricalStore's DDL comment and
    // pilots/catalog.py) -- real coverage today is a few weeks at most, not
    // the full lookback window a caller might request. Mocking a full
    // 180-day series here would misrepresent production reality and hide
    // the honest "not enough data for a lead-lag claim yet" UI path this
    // chart exists to exercise.
    const rng = seeded(sym.length * 7 + 3);
    const daysArchived = 18 + Math.floor(rng() * 8); // ~18-25 archived days
    const points: SentimentHistory["points"] = [];
    const now = Date.now();
    for (let i = daysArchived; i >= 0; i--) {
      const date = new Date(now - i * 86_400_000).toISOString().slice(0, 10);
      // A handful of honest gap days (a real fetch failure or zero
      // headlines that day) -- never a fabricated neutral 0.
      const gap = i === 5 || i === 11;
      const score = gap ? null : +((rng() - 0.45) * 0.9).toFixed(3);
      points.push({ date, score });
    }
    return delay<SentimentHistory>({ symbol: sym, points, reason: null });
  },

  // ---- Forecasts screen (forecasting rebuild F6) ----
  async getForecasts(): Promise<ForecastsView> {
    return delay(mockForecastsView());
  },

  async getForecastSummary(ticker: string): Promise<ForecastSummary> {
    return delay(mockForecastSummary(ticker));
  },

  // ---- Agentic Trading tab ----
  async getAgenticApprovals(): Promise<AgenticApprovals> {
    // The backend only counts a pending row as "waiting" when it was recorded
    // today (UTC); older ones are `unconfirmed`. Re-date the fixture's fresh
    // pending rows to today so the mock never shows a days-old row as waiting.
    const now = Date.now();
    const minsAgo = (m: number) => new Date(now - m * 60_000).toISOString();
    return delay({
      ...MOCK_AGENTIC_APPROVALS,
      pending: MOCK_AGENTIC_APPROVALS.pending.map((r, i) =>
        r.unconfirmed ? r : { ...r, submitted_at: minsAgo(40 + 30 * i), recorded_at: minsAgo(39 + 30 * i) }
      ),
    });
  },

  async getAgenticStatus(): Promise<AgenticStatus> {
    return delay({
      mode: MOCK_EXECUTION_QUEUE.mode,
      advisory_only: false,
      kill_switch: readKillSwitch(),
      queue: {
        mode: MOCK_EXECUTION_QUEUE.mode,
        generated_at: MOCK_EXECUTION_QUEUE.generated_at,
        n_intents: MOCK_EXECUTION_QUEUE.n_intents,
        n_placeable: MOCK_EXECUTION_QUEUE.n_placeable,
        stale: MOCK_EXECUTION_QUEUE.stale,
        age_seconds: MOCK_EXECUTION_QUEUE.age_seconds,
      },
      agent_loop: MOCK_AGENT_LOOP,
      daemon_queue_mode: "primary",
    });
  },

  async getReadiness(): Promise<ReadinessResponse> {
    return delay({ ...MOCK_READINESS, generated_at: new Date().toISOString() });
  },

  async getRiskVarEs(confidence = 0.95, lookback = 252): Promise<VarEsResponse> {
    const base = confidence >= 0.99 ? MOCK_VAR_ES_99 : MOCK_VAR_ES;
    return delay({ ...base, confidence, lookback, computed_at: new Date().toISOString() });
  },

  async getDataAccount(): Promise<DataAccountSnapshot> {
    return delay(mockDataAccount());
  },

  async getPilotTrades(id: string, limit = 100): Promise<PilotTrade[]> {
    if (!findPilot(id)) throw notFound(id);
    return delay(mockPilotTrades(id).slice(-limit));
  },

  async getPitCoverage(): Promise<PitCoverageResponse> {
    return delay({ ...MOCK_PIT_COVERAGE, generated_at: new Date().toISOString() });
  },

  async getPitAudit(symbol: string, date: string, mode: PitAuditMode = "latest"): Promise<PitAuditResponse> {
    // Same 422s as api/pilots_api.py::get_validation_pit_audit (whose
    // `{error, message}` detail client.ts surfaces by its message).
    if (!/^[A-Z][A-Z0-9.-]{0,9}$/.test(symbol.trim().toUpperCase())) {
      throw new ApiError("symbol must be a ticker like AAPL or BRK.B", 422);
    }
    const d = date.trim();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(d) || Number.isNaN(Date.parse(`${d}T00:00:00Z`))) {
      throw new ApiError("date must be YYYY-MM-DD", 422);
    }
    if (mode !== "latest" && mode !== "as_of") {
      throw new ApiError("mode must be latest or as_of", 422);
    }
    return delay(mockPitAudit(symbol, d, mode));
  },

  async getAgenticHoldings(): Promise<AgenticHoldingsResponse> {
    return delay(MOCK_AGENTIC_HOLDINGS);
  },

  async getAgenticDiscovery(): Promise<AgenticDiscovery> {
    const configs = readScanConfigs();
    // Always writable in the mock (matches mockStrategyMatrix's convention
    // above) so the demo can exercise the write flow with zero config.
    const writable = true;
    const note =
      "Scan configs are saved immediately and take effect on the agentic-discovery skill's next run.";
    if (!configs.some((c) => c.enabled)) {
      return delay({
        generated_at: null,
        candidates: [],
        scan_configs: configs,
        reason:
          "No scan candidates yet, and no scan configs are enabled. Add a scan config, then run the agentic-discovery skill.",
        writable,
        note,
        auto_watch: MOCK_DISCOVERY_AUTO_WATCH,
      });
    }
    return delay({
      generated_at: new Date(Date.now() - 3_600_000).toISOString(),
      candidates: MOCK_DISCOVERY_CANDIDATES,
      scan_configs: configs,
      reason: null,
      writable,
      note,
      auto_watch: MOCK_DISCOVERY_AUTO_WATCH,
    });
  },

  async putScanConfig(req: ScanConfigRequest): Promise<ScanConfigResult> {
    const now = new Date().toISOString();
    const configs = readScanConfigs();
    const idx = configs.findIndex((c) => c.name === req.name);
    const row: ScanConfig = {
      name: req.name,
      filters: req.filters,
      enabled: req.enabled,
      created_at: idx >= 0 ? configs[idx].created_at : now,
      updated_at: now,
    };
    const next =
      idx >= 0
        ? configs.map((c, i) => (i === idx ? row : c))
        : [...configs, row];
    writeScanConfigs(next);
    return delay(
      {
        scan_config: row,
        applies: "next_discovery_run",
        note: "Saved to output/scan_configs.json. Takes effect the next time the agentic-discovery skill runs a scan — it is not applied automatically.",
      },
      150,
    );
  },

  async watchCandidate(symbol: string): Promise<WatchResult> {
    const sym = (symbol ?? "").trim().toUpperCase();
    // Mirror the writer's strict validation → 422 invalid_symbol (thrown
    // synchronously, like getEquityFundamentals' bad-input branch above).
    if (!MOCK_SYMBOL_RE.test(sym)) {
      throw new ApiError(
        `invalid_symbol: '${symbol}' is not a valid ticker symbol.`,
        422,
      );
    }
    const watched = readWatched();
    const already = watched.includes(sym);
    if (!already) writeWatched([...watched, sym]);
    return delay(
      {
        symbol: sym,
        added: already ? [] : [sym],
        already_present: already ? [sym] : [],
        watchlist_file: "watchlist.txt",
        applies: "next_pipeline_run",
        note: already
          ? `${sym} is already on the watchlist.`
          : "Added to watchlist.txt — the pipeline will evaluate it on the next run. No order was placed.",
      },
      150,
    );
  },

  // "Spot data download": any syntactically valid, non-delisted ticker gets
  // an honest `status: "ok"` with a fabricated-but-plausible row count --
  // this is a mock, there is no real HistoricalStore to persist into.
  // DELISTEDCO (also used by SCREENER_UNIVERSE's isActivelyTrading=false
  // fixture row) exercises the honest `status: "no_data"` branch so the mock
  // doesn't teach every caller that a backfill always succeeds.
  async triggerSymbolBackfill(symbol: string): Promise<SymbolBackfillResult> {
    const sym = (symbol ?? "").trim().toUpperCase();
    if (!MOCK_SYMBOL_RE.test(sym) || sym === "DELISTEDCO") {
      return delay({ symbol: sym, rows_persisted: 0, last_bar_date: null, status: "no_data" }, 150);
    }
    return delay(
      { symbol: sym, rows_persisted: 504, last_bar_date: "2026-08-21", status: "ok" },
      150,
    );
  },

  // ---- RLHF Calibration Review Queue ----
  async getRlhfSummary(limit = 50): Promise<RlhfSummary> {
    const cap = Math.max(1, Math.min(limit, 200));
    // Newest first -- matches rlhf_calibration_store.get_pending's real
    // `ORDER BY created_at DESC`, not fixture declaration order.
    const pending = MOCK_RLHF_PROPOSALS.filter((p) => p.status === "pending")
      .slice()
      .sort(
        (a, b) =>
          new Date(b.created_at).getTime() - new Date(a.created_at).getTime(),
      )
      .slice(0, cap);
    const reviewed = MOCK_RLHF_PROPOSALS.filter((p) => p.status === "reviewed");
    const rated = reviewed.filter(
      (p): p is RlhfProposal & { human_rating: 1 | 2 | 3 | 4 | 5 } =>
        p.human_rating != null,
    );

    const distribution: Record<string, number> = {
      "1": 0,
      "2": 0,
      "3": 0,
      "4": 0,
      "5": 0,
    };
    for (const p of rated) {
      distribution[String(p.human_rating)] =
        (distribution[String(p.human_rating)] ?? 0) + 1;
    }

    const kpis: RlhfKpis = {
      pending_count: MOCK_RLHF_PROPOSALS.filter((p) => p.status === "pending")
        .length,
      reviewed_count: reviewed.length,
      average_human_rating: rated.length
        ? rated.reduce((sum, p) => sum + p.human_rating, 0) / rated.length
        : null,
      rating_distribution: distribution,
      auto_approved_count: MOCK_RLHF_PROPOSALS.filter((p) => p.auto_approved)
        .length,
      sft_exported_count: MOCK_RLHF_PROPOSALS.filter((p) => p.sft_exported)
        .length,
    };

    return delay({
      proposals: pending,
      kpis,
      writable: true,
      reason:
        pending.length === 0
          ? "No pending proposals -- the agent hasn't proposed a paper trade yet."
          : null,
    });
  },

  async submitRlhfReview(
    id: number,
    body: RlhfReviewSubmitRequest,
  ): Promise<RlhfReviewSubmitResult> {
    const proposal = MOCK_RLHF_PROPOSALS.find((p) => p.id === id);
    if (!proposal) {
      throw new ApiError(`not_found: no RLHF proposal with id ${id}.`, 404);
    }
    if (proposal.status === "reviewed") {
      throw new ApiError(
        `already_reviewed: proposal ${id} was already reviewed.`,
        409,
      );
    }
    if (body.human_rating < 1 || body.human_rating > 5) {
      throw new ApiError(
        "invalid_rating: human_rating must be between 1 and 5.",
        422,
      );
    }

    proposal.status = "reviewed";
    proposal.human_rating = body.human_rating;
    proposal.human_correction = body.human_correction?.trim() || null;
    proposal.reviewed_at = new Date().toISOString();
    // Export happens only via the explicit exportRlhfSft call below -- a
    // freshly reviewed proposal is never silently exported as a side effect
    // of the review itself.
    return delay({ ...proposal, sft_exported: proposal.sft_exported }, 150);
  },

  async exportRlhfSft(): Promise<RlhfSftExportResult> {
    const eligible = MOCK_RLHF_PROPOSALS.filter(
      (p) => p.status === "reviewed" && p.human_rating === 5 && !p.sft_exported,
    );
    for (const p of eligible) p.sft_exported = true;
    return delay(
      {
        exported_count: eligible.length,
        file: "output/rlhf_sft_export.jsonl",
        proposal_ids: eligible.map((p) => p.id),
      },
      200,
    );
  },

  async createJob(
    job_type: string,
    params?: Record<string, unknown>,
  ): Promise<JobRecord> {
    // job_type === "command" mirrors the backend's kill-switch
    // HIGH_STAKES_COMMANDS gate (see commandParse.ts) so the frontend can
    // exercise the full confirm/error flow offline, plus the app_shell.py
    // hard-disallow.
    if (job_type === "command") {
      const command = typeof params?.command === "string" ? params.command : "";
      const args = Array.isArray(params?.args)
        ? (params.args as unknown[])
        : [];
      const confirmed = params?.confirm === true;

      if (command === "app_shell.py") {
        throw new ApiError("app_shell.py cannot be executed remotely.", 400);
      }
      if (
        command === "execution.kill_switch" &&
        (args.includes("--activate") || args.includes("--deactivate")) &&
        !confirmed
      ) {
        throw new ApiError(
          "confirmation required: this command activates/deactivates the global kill switch.",
          400,
        );
      }
    }

    // Live parity (api/_jobs.py start_job -> 400): neither pipeline job can
    // honor refresh_account (a daemon cycle takes no per-run options), so a
    // request for it is rejected loudly rather than silently dropped.
    if ((job_type === "advisory" || job_type === "orchestrator") && params?.refresh_account) {
      throw new ApiError(
        `The ${job_type} job does not accept refresh_account. To force a fresh Robinhood account login use POST /brokerage/refresh (Settings -> Brokers -> Refresh).`,
        400,
      );
    }

    const commandName =
      job_type === "command" && typeof params?.command === "string"
        ? params.command
        : null;
    const singleFlightKey =
      job_type === "train_lgbm" || job_type === "train_meta" ? "train" : null;

    for (const [id, rec] of Object.entries(_mockJobs)) {
      const elapsedMs = Date.now() - rec.startedAt;
      const isRunning = !rec.cancelled && elapsedMs < 30000;
      if (!isRunning) continue;

      if (job_type === "command") {
        if (rec.jobType === "command" && rec.commandName === commandName) {
          throw new JobConflictError(
            `Command '${commandName}' is already running (ID: ${id})`,
            id,
            rec.jobType,
            rec.commandName
          );
        }
      } else {
        const recKey =
          rec.jobType === "train_lgbm" || rec.jobType === "train_meta"
            ? "train"
            : null;
        if ((recKey || rec.jobType) === (singleFlightKey || job_type)) {
          throw new JobConflictError(
            `Job of type '${job_type}' conflicts with already-running job '${rec.jobType}' (ID: ${id})`,
            id,
            rec.jobType,
            rec.commandName
          );
        }
      }
    }

    // Live parity (shared/orchestrator_runner.launch_daemon_cycle, surfaced by
    // POST /jobs as a 409 with a plain STRING detail -- NOT the object detail
    // of a single-flight conflict): the daemon will not start a cycle while the
    // global kill switch is on. Same wording as the backend's message.
    if (job_type === "advisory") {
      const ks = readKillSwitch();
      if (ks.active) {
        throw new ApiError(
          "The global kill switch is active, so the daemon will not start a pipeline cycle." +
            (ks.reason ? ` Reason: ${ks.reason}.` : "") +
            " Deactivate the kill switch to run a cycle.",
          409,
        );
      }
    }

    const job_id = `mock-job-${Object.keys(_mockJobs).length + 1}`;
    const createdAt = new Date().toISOString();
    _mockJobs[job_id] = {
      jobType: job_type,
      commandName,
      startedAt: Date.now(),
      createdAt,
      cancelled: false,
    };
    return delay(
      {
        job_id,
        job_type: job_type as any,
        status: "running",
        cancellable: mockJobCancellable(job_type),
        command_name: commandName,
        created_at: createdAt,
      },
      150,
    );
  },

  async listJobs(activeOnly?: boolean, limit?: number): Promise<JobsListResponse> {
    const jobs = Object.entries(_mockJobs).map(([job_id, job]) => {
      const cancellable = mockJobCancellable(job.jobType);
      const status = job.cancelled
        ? "cancelled"
        : Date.now() - job.startedAt < 30000
          ? "running"
          : "success";
      return {
        job_id,
        job_type: job.jobType as any,
        status,
        exit_code: status === "running" ? null : status === "cancelled" ? -15 : 0,
        is_running: status === "running",
        cancellable,
        command_name: job.commandName,
        created_at: job.createdAt,
      } as JobRecord;
    });

    let filtered = jobs;
    if (activeOnly) {
      filtered = filtered.filter((j) => j.is_running);
    }
    
    // sort newest first
    filtered.sort((a, b) => new Date(b.created_at ?? 0).getTime() - new Date(a.created_at ?? 0).getTime());
    
    if (limit) {
      filtered = filtered.slice(0, limit);
    }

    return delay({ jobs: filtered }, 200);
  },

  async getJobStatus(job_id: string): Promise<JobRecord> {
    const job = _mockJobs[job_id];
    // A believable "running for a couple seconds, then done" lifecycle, so
    // Console.tsx's status-polling loop has something real to demonstrate
    // even against the mock backend rather than reporting terminal on the
    // very first poll.
    const cancellable = job ? mockJobCancellable(job.jobType) : true;
    const status = !job
      ? "success"
      : job.cancelled
        ? "cancelled"
        : Date.now() - job.startedAt < 30000
          ? "running"
          : "success";
    return delay(
      {
        job_id,
        job_type: (job?.jobType ?? "preflight") as any,
        status,
        exit_code:
          status === "running" ? null : status === "cancelled" ? -15 : 0,
        is_running: status === "running",
        cancellable,
        command_name: job?.commandName ?? null,
        created_at: job?.createdAt ?? new Date().toISOString(),
      },
      100,
    );
  },

  async cancelJob(
    job_id: string,
  ): Promise<{ job_id: string; cancelled: boolean }> {
    const job = _mockJobs[job_id];
    if (!job) {
      return delay({ job_id, cancelled: false }, 100);
    }
    if (!mockJobCancellable(job.jobType)) {
      // Live parity (api/_jobs.py cancel_job -> 400): a daemon-hosted run has
      // no local process to signal and is never reported as cancelled.
      throw new ApiError(
        `Job '${job_id}' of type '${job.jobType}' has no local process to cancel (daemon-hosted run — it will run to completion)`,
        400,
      );
    }
    if (job.cancelled) {
      return delay({ job_id, cancelled: true }, 100);
    }
    const isRunning = Date.now() - job.startedAt < 2000;
    if (!isRunning) {
      return delay({ job_id, cancelled: false }, 100);
    }
    job.cancelled = true;
    return delay({ job_id, cancelled: true }, 100);
  },

  async restartDaemon(): Promise<RestartDaemonResult> {
    return delay(
      {
        restarting: true,
        message:
          "(mock) Process exiting in ~0.5s. No real process was restarted.",
      },
      150,
    );
  },

  // ---- G15: durable per-symbol Claude-vs-Gemini disagreement ----
  async getAiDisagreements(): Promise<AiDisagreementsResponse> {
    return delay(mockAiDisagreements());
  },

  async getAiModels(): Promise<AiModelsResponse> {
    return delay({
      default_provider: "gemini",
      default_model: "gemini-2.5-flash",
      providers: [
        {
          id: "gemini",
          name: "Google Gemini",
          available: true,
          default_model: "gemini-2.5-flash",
          models: [
            "gemini-2.5-flash",
            "gemini-2.5-pro",
            "gemini-1.5-pro",
            "gemini-3.1-flash-live-preview",
          ],
        },
        {
          id: "anthropic",
          name: "Anthropic Claude",
          available: true,
          default_model: "claude-3-5-sonnet-20241022",
          models: [
            "claude-3-5-sonnet-20241022",
            "claude-3-5-haiku-20241022",
            "claude-3-opus-20240229",
          ],
        },
        {
          id: "openai",
          name: "OpenAI ChatGPT",
          available: true,
          default_model: "gpt-4o",
          models: ["gpt-4o", "gpt-4o-mini", "o1", "o3-mini"],
        },
        {
          id: "local",
          name: "Local / Open Source (Ollama, vLLM)",
          available: true,
          base_url: "http://localhost:11434/v1",
          default_model: "llama3.3",
          models: ["llama3.3", "deepseek-r1", "qwen2.5", "mistral"],
        },
      ],
    });
  },

  // ---- Report Library (G5) + Dead-Letter Queue (G6) ----
  async getReports(): Promise<ReportManifest> {
    return delay(MOCK_REPORT_MANIFEST);
  },

  async getReport(name: string): Promise<ReportContent> {
    const found = MOCK_REPORT_CONTENT[name];
    if (!found) {
      throw new ApiError(`No report named '${name}'.`, 404);
    }
    return delay(found);
  },

  async getDeadLetter(): Promise<DeadLetterQueue> {
    return delay(MOCK_DEAD_LETTER);
  },

  async retryDeadLetter(symbol: string): Promise<DeadLetterRetryResult> {
    const sym = symbol.trim().toUpperCase();
    // Live parity: the endpoint shares POST /automation/run's error mapping,
    // so an active kill switch rejects with 423 (rendered into the message the
    // same way client.ts's describeTriggerDetail does) instead of a fake
    // success -- the Retry row's inline error branch is exercisable offline.
    const ks = readKillSwitch();
    if (ks.active) {
      await delay(null, 150);
      throw new ApiError(
        `Kill switch active — pipeline triggering is paused.${ks.reason ? ` Reason: ${ks.reason}` : ""}`,
        423,
      );
    }
    return delay(
      {
        symbol: sym,
        run_id: `orch-mock-${Date.now()}`,
        applies: "immediately",
        note:
          `(mock) Triggered a full daemon pipeline cycle — the WHOLE universe is re-run, not just ${sym}. ` +
          `Like any cycle it can place paper orders and write the execution queue per the daemon's settings.`,
      },
      200,
    );
  },

  // ---- Prompt Registry (webapp parity gap G4) ----
  async getPrompts(): Promise<PromptListResponse> {
    const prompts: PromptEntry[] = Object.keys(_MOCK_PROMPT_FIXTURES)
      .sort()
      .map((id) => {
        const fx = _MOCK_PROMPT_FIXTURES[id];
        const pinned = _MOCK_PROMPT_PINS[id] ?? null;
        return {
          id,
          resolved_version: pinned ?? fx.unpinnedVersion,
          source: pinned ? "pin" : fx.unpinnedSource,
          pinned_version: pinned,
          cached_version_count: fx.cachedVersions.length,
        };
      });
    return delay<PromptListResponse>({
      enabled: MOCK_PROMPT_REGISTRY_ENABLED,
      prompts,
      reason: null,
      writable: MOCK_PROMPT_REGISTRY_WRITABLE,
      note: MOCK_PROMPT_REGISTRY_WRITABLE
        ? "Pins persist to .env and apply on the next daemon restart."
        : "Pin writes are disabled (PROMPT_REGISTRY_WRITES_ENABLED=false).",
    });
  },

  async getPrompt(id: string, version?: string): Promise<PromptBody> {
    const fx = _MOCK_PROMPT_FIXTURES[id];
    if (!fx) {
      return delay<PromptBody>({
        id,
        version: version ?? null,
        found: false,
        body: null,
        source: null,
        reason: `No body available for '${id}' in the registry, cache, or committed baseline.`,
        cached_versions: [],
        has_baseline: false,
      });
    }
    // Every fixture id here has a real committed baseline file (they mirror
    // prompt_registry/baseline/*.md's exact set) -- true for every entry,
    // never fabricated for an id that wouldn't actually have one.
    const has_baseline = true;
    if (version) {
      const known =
        version === "baseline" || fx.cachedVersions.includes(version);
      if (!known) {
        return delay<PromptBody>({
          id,
          version,
          found: false,
          body: null,
          source: null,
          reason: `Version '${version}' of '${id}' not found in the manifest, disk cache, or committed baseline.`,
          cached_versions: fx.cachedVersions,
          has_baseline,
        });
      }
      // A specific-version lookup does not re-derive provenance (matches the
      // real endpoint's contract — source is only populated for the
      // full-resolution-chain lookup below).
      return delay<PromptBody>({
        id,
        version,
        found: true,
        body: fx.body,
        source: null,
        reason: null,
        cached_versions: fx.cachedVersions,
        has_baseline,
      });
    }
    const pinned = _MOCK_PROMPT_PINS[id] ?? null;
    return delay<PromptBody>({
      id,
      version: pinned ?? fx.unpinnedVersion,
      found: true,
      body: fx.body,
      source: pinned ? "pin" : fx.unpinnedSource,
      reason: null,
      cached_versions: fx.cachedVersions,
      has_baseline,
    });
  },

  async putPromptPin(req: PromptPinRequest): Promise<PromptPinResult> {
    const id = req.prompt_id.trim();
    if (!id) throw new ApiError("prompt_id must not be empty.", 422);

    if (req.version === null) {
      delete _MOCK_PROMPT_PINS[id];
    } else {
      const fx = _MOCK_PROMPT_FIXTURES[id];
      const known =
        Boolean(fx) &&
        (req.version === "baseline" || fx.cachedVersions.includes(req.version));
      if (!known) {
        throw new ApiError(
          `Version '${req.version}' of '${id}' not found in the manifest, disk cache, or committed baseline.`,
          422,
        );
      }
      _MOCK_PROMPT_PINS[id] = req.version;
    }

    return delay<PromptPinResult>(
      {
        prompt_id: id,
        version: req.version,
        pins: { ..._MOCK_PROMPT_PINS },
        applies: "next_daemon_restart",
        note:
          req.version === null
            ? `Pin cleared for '${id}'. Saved to .env; effective on next daemon restart.`
            : `Pinned '${id}' -> '${req.version}'. Saved to .env; effective on next daemon restart.`,
      },
      150,
    );
  },

  // ---- Universe sync write (webapp parity gap G8) ----
  async postDataSync(): Promise<DataSyncResult> {
    // Reuses the SAME sync-report fixture data getSyncReport() returns, so a
    // "Sync Now" click in the mock renders a believable, internally
    // consistent report rather than a second, drifted fixture. Safe to call
    // as `mockApi.getSyncReport()` here: by the time any mockApi method is
    // actually invoked the object literal below has fully constructed, so
    // this sibling reference resolves normally (not a TDZ hazard — only the
    // *definition*, not the *call*, happens during object construction).
    const report = await mockApi.getSyncReport();
    const default_tickers = Object.keys(report.symbols).sort();
    return delay<DataSyncResult>(
      {
        report,
        default_tickers,
        applies: "next_daemon_restart",
        note: `(mock) Synced ${default_tickers.length} symbol(s). Submitted to DEFAULT_TICKERS in .env; effective on next daemon restart.`,
      },
      600,
    );
  },

  // ---- Market Data provider status (webapp parity gap G9) ----
  async getProviderStatus(): Promise<ProviderStatus> {
    return delay<ProviderStatus>({
      provider: "fmp",
      is_realtime: false,
      mode: "delayed",
      quote_ttl_seconds: 30,
      fundamentals_source: "yahoo_computed",
    });
  },

  // ---- Phase 6 additions ----
  // Mirrors the shape api/data_api.py::get_macro_sentiment actually returns
  // (VIX/Sahm/credit-spread/yield-curve/regime health scores) -- not the
  // old fictional CPI/PMI/Employment categories the live endpoint never
  // computed.
  async getMacroSentiment() {
    return delay({
      // Honesty fixture: the snapshot wrote null for High-Yield OAS (FRED
      // fallback), so the live endpoint OMITS that indicator rather than
      // scoring it -- four rows, not five, and no fabricated OAS score.
      macro_data: [
        { subject: "VIX (Volatility)", value: 78, trend: "up" as const },
        { subject: "Sahm Rule (Recession Signal)", value: 92, trend: "flat" as const },
        { subject: "Yield Curve (10Y-2Y)", value: 61, trend: "flat" as const },
        { subject: "Market Regime", value: 100, trend: "flat" as const },
      ],
      is_synthetic: false,
      reason: null,
    });
  },
  // Mirrors api/data_api.py::get_order_book_ladder: a known symbol gets a
  // quote-anchored (synthetic-depth) ladder; an unknown one gets the live
  // endpoint's no-quote shape (current_price null, no levels, a reason) --
  // never a fixed placeholder price.
  async getOrderBookLadder(symbol: string): Promise<OrderBookLadderResponse> {
    const sym = symbol.toUpperCase();
    const knownQuotes: Record<string, number> = {
      SPY: 588.42,
      QQQ: 505.6,
      AAPL: 227.5,
      MSFT: 415.2,
      NVDA: 118.1,
    };
    const quote = knownQuotes[sym];
    if (quote === undefined) {
      return delay({
        symbol: sym,
        current_price: null,
        bids: [],
        asks: [],
        is_synthetic: true,
        reason: "No live quote available for this symbol; depth levels are not built around an unknown price.",
      });
    }
    const lvl = (offset: number) => Math.round((quote + offset) * 100) / 100;
    return delay({
      symbol: sym,
      current_price: quote,
      bids: [
        { price: lvl(-0.05), size: 1200, type: "bid" as const },
        { price: lvl(-0.1), size: 850, type: "bid" as const },
        { price: lvl(-0.15), size: 2100, type: "bid" as const },
      ],
      asks: [
        { price: lvl(0.05), size: 900, type: "ask" as const },
        { price: lvl(0.1), size: 1500, type: "ask" as const },
        { price: lvl(0.15), size: 600, type: "ask" as const },
      ],
      is_synthetic: true,
      reason: null,
    });
  },
  async getForecastBackfill() {
    return delay(mockForecastBackfill());
  },
  async runForecastBackfill(_params?: {
    tickers?: string[];
    start_date?: string;
    end_date?: string;
    use_fmp?: boolean;
    strategy_ids?: string[];
    theta_c?: number;
  }) {
    // Single-flight, mirrors the real backend's ml/forecast_backfill_job.py
    // guard: reject (409-equivalent) rather than silently starting a second
    // concurrent run -- guarded synchronously (before any job mutation), so
    // no timer advance is needed for the rejection itself to be observed.
    const existingJobId = _findRunningForecastBackfillJobId();
    if (existingJobId) {
      throw new ForecastBackfillConflictError(
        "A forecast backfill run is already in progress.",
        existingJobId,
      );
    }
    _mockForecastBackfillJobSeq++;
    const jobId = `fb-mock-${_mockForecastBackfillJobSeq}`;
    const job: _MockForecastBackfillJob = {
      mode: "run",
      startedAt: Date.now(),
      cancelled: false,
      simulateFailure: readForecastBackfillFailure(),
      simulateTimeout: readForecastBackfillTimeout(),
    };
    _mockForecastBackfillJobs[jobId] = job;
    return delay(_mockForecastBackfillJobStatus(jobId, job));
  },
  async getForecastBackfillJobStatus(jobId: string) {
    const job = _mockForecastBackfillJobs[jobId];
    if (!job) {
      throw new ApiError(`Job not found: ${jobId}`, 404);
    }
    return delay(_mockForecastBackfillJobStatus(jobId, job));
  },
  async cancelForecastBackfillJob(jobId: string) {
    const job = _mockForecastBackfillJobs[jobId];
    if (!job) {
      throw new ApiError(`Job not found: ${jobId}`, 404);
    }
    job.cancelled = true;
    return delay(_mockForecastBackfillJobStatus(jobId, job));
  },

  async getPaperBrokerAccount(ledger?: PaperLedger) {
    if (ledger === "lab") return delay(mockPaperLabAccount());
    if (ledger === "sleeves") return delay(mockPaperSleevesAccount());
    // Seed on first read too: tickets gate orders on this cash figure, so an
    // unseeded $0 account made the very first mock order impossible.
    ensureMockPaperAccountSeeded();
    // Every mock position is marked at its fill price, so nothing is unpriced.
    const account: PaperBrokerAccount = { ...paperAccount, unpriced_symbols: [], error: null };
    return account;
  },
  async getPaperBrokerPositions(ledger?: PaperLedger) {
    if (ledger === "lab") return delay(mockPaperLabRows("positions", MOCK_PAPER_LAB_POSITIONS));
    if (ledger === "sleeves") return delay(mockPaperSleevesRows("positions", MOCK_PAPER_SLEEVES_POSITIONS));
    return paperPositions;
  },
  async getPaperBrokerSession() {
    return delay(structuredClone(mockPaperSession.current));
  },
  async getPaperPortfolio() {
    return delay(mockPaperPortfolioFor(mockPaperSleeves.current));
  },
  async getPaperBookRisk() {
    return delay(structuredClone(MOCK_PAPER_BOOK_RISK));
  },
  async getPaperPositionDetail(symbol: string) {
    const sym = symbol.toUpperCase();
    if (sym === MOCK_PAPER_POSITION_DETAIL.symbol) return delay(MOCK_PAPER_POSITION_DETAIL);
    // Main ledger only, as the live detail route (compute_position_detail reads the main store).
    const legs = MOCK_PAPER_PORTFOLIO.positions.filter((p) => p.symbol === sym && (p.ledger ?? "main") === "main");
    if (legs.length === 0) return delay(mockPaperPositionNotHeld(sym));
    return delay({
      ...mockPaperPositionNotHeld(sym),
      legs: legs.map((l) => ({ ...l, stop: null, stop_reason: l.owner_kind === "main_pipeline" ? "entry ATR unavailable" : "not main_pipeline" })),
      net_qty: legs.reduce((a, l) => a + l.qty, 0),
      net_value: legs.some((l) => l.market_value == null) ? null : legs.reduce((a, l) => a + (l.market_value as number), 0),
      orders: paperOrders.filter((o) => o.symbol === sym),
      closed_trades: paperClosedTrades.filter((t) => t.symbol === sym),
    });
  },
  async getPaperBrokerOrders(_limit?: number, ledger?: PaperLedger) {
    if (ledger === "lab") return delay(mockPaperLabRows("orders", MOCK_PAPER_LAB_ORDERS));
    if (ledger === "sleeves") return delay(mockPaperSleevesRows("orders", MOCK_PAPER_SLEEVES_ORDERS));
    return paperOrders;
  },
  async getPaperBrokerClosedTrades(limit = 100, symbol?: string, ledger?: PaperLedger) {
    if (ledger === "lab") return delay(mockPaperLabRows("closed trades", MOCK_PAPER_LAB_CLOSED).slice(0, limit));
    if (ledger === "sleeves") {
      const rows = mockPaperSleevesRows("closed trades", MOCK_PAPER_SLEEVES_CLOSED);
      return delay((symbol ? rows.filter((t) => t.symbol === symbol.toUpperCase()) : rows).slice(0, limit));
    }
    const rows = symbol ? paperClosedTrades.filter(t => t.symbol === symbol.toUpperCase()) : paperClosedTrades;
    return rows.slice(0, limit);
  },
  async getRetrospectiveTrade(tradeId: number): Promise<RetrospectiveTradeRecord> {
    const match = MOCK_RETROSPECTIVE_TRADES.find(t => t.trade_id === tradeId);
    if (!match) {
      throw new ApiError(`Paper trade ${tradeId} not found`, 404);
    }
    return match;
  },
  async getRetrospectiveInsights(params?: { limit?: number; symbol?: string; strategy_id?: string }): Promise<BatchRetrospectiveInsightsResponse> {
    let result = { ...MOCK_RETROSPECTIVE_INSIGHTS };
    if (params?.symbol) {
      const sym = params.symbol.toUpperCase();
      const filterCohort = (c: import("./types").CohortInsightMetrics) => {
        const hasSym = c.symbols.includes(sym);
        return {
          ...c,
          total_trades: hasSym ? c.total_trades : 0,
          trade_count: hasSym ? c.trade_count : 0,
          winning_trades: hasSym ? c.winning_trades : 0,
          losing_trades: hasSym ? c.losing_trades : 0,
          total_realized_pnl: hasSym ? c.total_realized_pnl : 0,
          symbols: hasSym ? [sym] : [],
        };
      };
      result = {
        ...result,
        automated_cohort: filterCohort(result.automated_cohort),
        manual_cohort: filterCohort(result.manual_cohort),
        unrecorded_cohort: filterCohort(result.unrecorded_cohort),
      };
    }
    return result;
  },
  async getBridgeReliability(): Promise<BridgeReliabilityResponse> {
    return MOCK_BRIDGE_RELIABILITY;
  },
  async resetPaperBroker(cash: number) {
    paperAccount = { equity: cash, cash: cash, buying_power: cash };
    paperAccountInitialized = true;
    paperPositions = [];
    paperOrders = [];
    paperClosedTrades = [];
    return { status: "reset", cash };
  },
  async getPaperBrokerSettings() {
    return buildTunablesResponse(
      PAPER_BROKER_TUNABLE_DEFS,
      "mock_paper_broker_tunables",
      "mock_paper_broker_drift",
    );
  },
  async updatePaperBrokerSettings(update: any, confirm?: any) {
    return applyTunablesGeneric(
      update,
      PAPER_BROKER_TUNABLE_DEFS,
      "mock_paper_broker_tunables",
      "mock_paper_broker_drift",
      confirm,
    );
  },

  // ---- Live Trade Approvals ----


  async getPendingLiveTrades() {
    return delay({
      proposals: mockLiveTradeProposals.filter(
        (p) => p.status === "pending_approval",
      ),
    });
  },
  async approveLiveTrade(token: string) {
    const proposal = mockLiveTradeProposals.find((p) => p.token === token);
    if (!proposal) {
      throw new ApiError("not_found", 404);
    }
    proposal.status = "approved";
    proposal.approved_at = new Date().toISOString();
    proposal.approved_by = "operator";
    return delay({ ...proposal });
  },
  async rejectLiveTrade(token: string) {
    const proposal = mockLiveTradeProposals.find((p) => p.token === token);
    if (!proposal) {
      throw new ApiError("not_found", 404);
    }
    proposal.status = "rejected";
    proposal.approved_at = new Date().toISOString();
    proposal.approved_by = "operator";
    return delay({ ...proposal });
  },
  ...fe2MockApi, // FE-2: Experiments + Diagnostics

  // ── FE-1: Today cycle story ──────────────────────────────────────────────
  // (fixtures: the FE-1 block right after this object)
  async getLastCycle(): Promise<LastCycle> {
    return delay(mockLastCycle);
  },
  async getCorporateActions(_limit = 100): Promise<CorporateActionsResponse> {
    return delay(mockCorporateActions);
  },
  async getTodayChanges(since?: string, limit = 50): Promise<TodayChanges> {
    return delay(fe1FilterChanges(since, limit));
  },
};

// ── FE-1: Today cycle story ──────────────────────────────────────────────────
// Fixtures for GET /pipeline/last-cycle (C-1), /pilots/paper-broker/corporate-actions (C-2) and
// /today/changes (C-3). Honest by construction: every honesty branch of the contracts has a row or
// a variant (failed / timed_out / not_reached steps, an unavailable cycle, a standing ts:null
// attention row, a failed feed source, a missing table vs an empty one, a readiness whose
// `quality` errored, an independence block with a null effective_n and its reason).
import type {
  CorporateActionsResponse,
  FreezeQuality,
  FreezeStatusAvailable,
  CycleStepRecord,
  LastCycle,
  LastCycleAvailable,
  TodayChanges,
} from "./types";

const fe1Ago = (seconds: number) => new Date(Date.now() - seconds * 1000).toISOString();

const FE1_STEP_DEFS: Array<[string, string]> = [
  ["data", "AsyncDataFetchStep"],
  ["paper_corporate_actions", "PaperCorporateActionsStep"],
  ["pipeline", "RunPipelineStep"],
  ["advisory", "AdvisoryOverlayStep"],
  ["agentic_queue", "AgenticQueueStep"],
  ["execution", "BrokerExecutionStep"],
  ["rule_shadow", "RuleShadowStep"],
  ["forward_test", "StrategyForwardTestStep"],
  ["module_sleeve", "ModuleSleeveStep"],
  ["rule_arm_sleeve", "RuleArmSleeveStep"],
  ["state_snapshot", "StateSnapshotStep"],
];

function fe1Steps(
  statuses: Array<[CycleStepRecord["status"], number | null, string | null]>
): CycleStepRecord[] {
  return FE1_STEP_DEFS.map(([name, step_class], index) => {
    const [status, duration_seconds, error] = statuses[index] ?? ["not_reached", null, null];
    return { index, name, step_class, status, duration_seconds, error };
  });
}

const FE1_EXTRAS: LastCycleAvailable["extras"] = {
  paper_corporate_actions: { splits_applied: 1, dividends_booked: 2, split_positions_skipped: 1, session: "2026-11-26" },
  paper_stuck_exits: [{ symbol: "XYZ", strategy_id: "main_pipeline", last_rejected_at: fe1Ago(3600) }],
  paper_partial_exits: [],
  // Honest "unknown": the file is absent, so no count (never entry_count 0).
  dead_letter_count: null,
  dead_letter_reason: "dead_letter.json not found",
  snapshot_timestamp: fe1Ago(6 * 3600),
  snapshot_reason: null,
};

/** The cycle's pipeline hit the step timeout: later steps never ran. */
export const MOCK_LAST_CYCLE_TIMED_OUT: LastCycleAvailable = {
  available: true,
  reason: null,
  cycle_started_at: fe1Ago(2400),
  cycle_finished_at: fe1Ago(1500),
  file_age_seconds: 1500,
  outcome: "timed_out",
  data_is_synthetic: false,
  total_seconds: 900,
  steps: fe1Steps([
    ["ran", 108.2, null],
    ["ran", 3.1, null],
    ["ran", 140.4, null],
    ["ran", 22.0, null],
    ["skipped", null, null],
    ["timed_out", 600.0, "TimeoutError: step exceeded PIPELINE_STEP_TIMEOUT_SECONDS"],
  ]),
  extras: FE1_EXTRAS,
};

export const MOCK_LAST_CYCLE_FAILED: LastCycleAvailable = {
  ...MOCK_LAST_CYCLE_TIMED_OUT,
  outcome: "failed",
  total_seconds: 300.4,
  steps: fe1Steps([
    ["ran", 108.2, null],
    ["ran", 3.1, null],
    ["failed", null, "RuntimeError: forecasting engine returned no frame"],
  ]),
};

export const MOCK_LAST_CYCLE_OK: LastCycleAvailable = {
  ...MOCK_LAST_CYCLE_TIMED_OUT,
  cycle_started_at: fe1Ago(900),
  cycle_finished_at: fe1Ago(648),
  outcome: "succeeded",
  total_seconds: 252.1,
  steps: fe1Steps([
    ["ran", 108.2, null],
    ["ran", 3.1, null],
    ["ran", 140.4, null],
    ["ran", 22.0, null],
    ["ran", 0.4, null],
    ["ran", 9.8, null],
    ["ran", 1.2, null],
    ["ran", 2.2, null],
    ["ran", 1.9, null],
    ["ran", 0.6, null],
    ["ran", 0.8, null],
  ]),
};

/** An all-zero corporate-actions block: nothing was applied, so no link to the tab. */
export const MOCK_LAST_CYCLE_CA_ZERO: LastCycleAvailable = {
  ...MOCK_LAST_CYCLE_OK,
  extras: {
    ...MOCK_LAST_CYCLE_OK.extras,
    paper_corporate_actions: { splits_applied: 0, dividends_booked: 0, split_positions_skipped: 0, session: "2026-11-26" },
  },
};

/** Every nullable field null/odd at once: outcome and ages unknown, snapshot unread, a synthetic
 * cycle, a nameless step, a long underscore name and a cancelled step. */
export const MOCK_LAST_CYCLE_NULLS: LastCycleAvailable = {
  available: true,
  reason: null,
  cycle_started_at: null,
  cycle_finished_at: null,
  file_age_seconds: null,
  outcome: null,
  data_is_synthetic: true,
  total_seconds: null,
  steps: [
    { index: 0, name: "data", step_class: "AsyncDataFetchStep", status: "ran", duration_seconds: 12.3, error: null },
    { index: 1, name: null, step_class: "RunPipelineStep", status: "ran", duration_seconds: 80.1, error: null },
    { index: 2, name: null, step_class: null, status: "ran", duration_seconds: 1.5, error: null },
    { index: 3, name: "strategy_forward_test_paper_sleeves_pre_post_session", step_class: "StrategyForwardTestStep", status: "cancelled", duration_seconds: null, error: null },
    { index: 4, name: "state_snapshot", step_class: "StateSnapshotStep", status: "not_reached", duration_seconds: null, error: null },
  ],
  extras: {
    paper_corporate_actions: null,
    paper_stuck_exits: null,
    paper_partial_exits: null,
    dead_letter_count: null,
    dead_letter_reason: "dead_letter.json not found",
    snapshot_timestamp: null,
    snapshot_reason: "state_snapshot.json not found",
  },
};

/** The cycle was cancelled (shutdown or a newer run): outcome and a step say so. */
export const MOCK_LAST_CYCLE_CANCELLED: LastCycleAvailable = {
  ...MOCK_LAST_CYCLE_TIMED_OUT,
  outcome: "cancelled",
  steps: fe1Steps([
    ["ran", 108.2, null],
    ["cancelled", null, null],
  ]),
};

export const MOCK_LAST_CYCLE_UNAVAILABLE: LastCycle = {
  available: false,
  reason: "No per-step record yet: it is written from the next full cycle on.",
};

let mockLastCycle: LastCycle = MOCK_LAST_CYCLE_TIMED_OUT;
/** Tests / mock-mode operators: pick which cycle `getLastCycle` returns. */
export function __setMockLastCycle(c: LastCycle) {
  mockLastCycle = c;
}

export const MOCK_CORPORATE_ACTIONS: CorporateActionsResponse = {
  available: true,
  reason: null,
  actions: [
    {
      symbol: "AAPL",
      ex_date: "2026-11-10",
      action_type: "dividend",
      ratio: null,
      numerator: null,
      denominator: null,
      amount_per_share: 0.26,
      pay_date: null,
      pay_date_source: null,
      source: "fmp",
      applied_at: fe1Ago(2 * 86400).slice(0, 19), // naive UTC, as the store writes it
      positions_applied: 2,
      positions_skipped: 0,
      shadow_legs_adjusted: 0,
      detail_json: null,
      effects: [
        { strategy_id: "main_pipeline", status: "accrued", reason: null, qty_before: 10, qty_after: 10, amount: 2.6 },
        { strategy_id: "module/momentum", status: "accrued", reason: null, qty_before: 4, qty_after: 4, amount: 1.04 },
      ],
    },
    {
      symbol: "NVDA",
      ex_date: "2026-11-12",
      action_type: "split",
      ratio: 2,
      numerator: 2,
      denominator: 1,
      amount_per_share: null,
      pay_date: null,
      pay_date_source: null,
      source: "fmp",
      applied_at: fe1Ago(86400).slice(0, 19),
      positions_applied: 1,
      positions_skipped: 1,
      shadow_legs_adjusted: 1,
      detail_json: { note: "mock" },
      effects: [
        { strategy_id: "main_pipeline", status: "applied", reason: null, qty_before: 3, qty_after: 6, avg_before: 141.2, avg_after: 70.6, amount: null },
        { strategy_id: "rulearm/S3/cap2", status: "skipped", reason: "position closed before ex-date", qty_before: null, qty_after: null, amount: null },
      ],
    },
    {
      // Honesty: nothing the store could say about the amount or the apply time.
      symbol: "MSFT",
      ex_date: "2026-11-19",
      action_type: "dividend",
      ratio: null,
      numerator: null,
      denominator: null,
      amount_per_share: null,
      pay_date: null,
      applied_at: null,
      positions_applied: null,
      positions_skipped: null,
      effects: [],
    },
  ],
  attention: [
    {
      symbol: "XYZ",
      ex_date: "2026-11-24",
      action_type: "split",
      strategy_id: "main_pipeline",
      status: "skipped",
      reason: "split_type_blank",
    },
  ],
};

/** The table has never been created: a different message from "no actions yet". */
export const MOCK_CORPORATE_ACTIONS_MISSING_TABLE: CorporateActionsResponse = {
  available: false,
  reason: "No corporate actions recorded yet (table not created).",
  actions: [],
  attention: [],
};

/** The table exists and is empty: a real, honest zero. */
export const MOCK_CORPORATE_ACTIONS_EMPTY: CorporateActionsResponse = {
  available: true,
  reason: null,
  actions: [],
  attention: [],
};

let mockCorporateActions: CorporateActionsResponse = MOCK_CORPORATE_ACTIONS;
export function __setMockCorporateActions(c: CorporateActionsResponse) {
  mockCorporateActions = c;
}

function fe1TodayChanges(): TodayChanges {
  return {
    generated_at: new Date().toISOString(),
    since: fe1Ago(86400),
    truncated_info: 3,
    needs_attention_count: 2,
    attention_complete: true,
    notes: ["since was older than the 7-day limit and was clamped"],
    events: [
      {
        ts: fe1Ago(3600),
        kind: "stuck_exit",
        severity: "attention",
        standing: false,
        title: "XYZ exit keeps being rejected",
        detail: "last rejected 1h ago — the position is still open",
        symbol: "XYZ",
        strategy_id: "main_pipeline",
        link: "/paper-broker",
      },
      {
        ts: fe1Ago(2 * 3600),
        kind: "corporate_action",
        severity: "info",
        standing: false,
        title: "NVDA 2-for-1 split applied",
        detail: "1 position adjusted, 1 skipped",
        symbol: "NVDA",
        strategy_id: null,
        link: "/paper-broker?view=corporate-actions",
      },
      {
        ts: fe1Ago(5 * 3600),
        kind: "partial_fill",
        severity: "info",
        standing: false,
        title: "MSFT buy filled partially",
        detail: "module/momentum sleeve: 1 of 2 shares",
        symbol: "MSFT",
        strategy_id: "module/momentum",
        link: null,
      },
      {
        ts: fe1Ago(20 * 3600),
        kind: "agentic_cycle",
        severity: "info",
        standing: false,
        title: "Agentic cycle completed",
        detail: null,
        symbol: null,
        strategy_id: null,
        link: "/agentic",
      },
      {
        // Standing WITH a timestamp (last evaluated 30 min ago): still current state, never "new".
        ts: fe1Ago(1800),
        kind: "stuck_exit",
        severity: "attention",
        standing: true,
        title: "ABC exit has been stuck since yesterday",
        detail: "standing state, re-evaluated each cycle",
        symbol: "ABC",
        strategy_id: "main_pipeline",
        link: null,
      },
      {
        // Standing: an attention row with no timestamp is current state, never "new".
        ts: null,
        kind: "corporate_action_attention",
        severity: "attention",
        standing: true,
        title: "XYZ split flagged for review",
        detail: "split_type_blank — left unapplied",
        symbol: "XYZ",
        strategy_id: "main_pipeline",
        link: "/paper-broker?view=corporate-actions",
      },
    ],
    sources: {
      corporate_actions: { ok: true, reason: null, count: 2 },
      partial_fills: { ok: true, reason: null, count: 1 },
      stuck_exits: { ok: true, reason: null, count: 1 },
      // A failed source is reported, and does not blank the others.
      rule_adoptions: { ok: false, reason: "OperationalError: database is locked", count: null },
      agentic: { ok: true, reason: "no agentic review recorded", count: 1 },
    },
  };
}

/** A source that feeds attention failed: the count is what was found, not the truth. */
export function mockTodayChangesIncomplete(): TodayChanges {
  const b = fe1TodayChanges();
  return {
    ...b,
    needs_attention_count: 1,
    attention_complete: false,
    events: b.events.filter((e) => e.kind !== "stuck_exit"),
    sources: { ...b.sources, stuck_exits: { ok: false, reason: "OperationalError: database is locked", count: null } },
  };
}

/** The whole route fell back: no count at all. */
export function mockTodayChangesFallback(): TodayChanges {
  return { ...fe1TodayChanges(), since: null, truncated_info: 0, needs_attention_count: null, attention_complete: false, events: [], sources: {} };
}

/** An old cycle record (stale file) for the "may not be the latest cycle" caution. */
export const MOCK_LAST_CYCLE_STALE: LastCycleAvailable = { ...MOCK_LAST_CYCLE_OK, file_age_seconds: 8 * 3600 };

let mockTodayChangesOverride: TodayChanges | null = null;
export function __setMockTodayChanges(c: TodayChanges | null) {
  mockTodayChangesOverride = c;
}

function fe1FilterChanges(since: string | undefined, limit: number): TodayChanges {
  const base = mockTodayChangesOverride ?? fe1TodayChanges();
  const sinceMs = since ? new Date(since).getTime() : Date.now() - 86400_000;
  const events = base.events
    .filter((e) => e.ts == null || (Number.isFinite(sinceMs) ? new Date(e.ts).getTime() >= sinceMs : true))
    .slice(0, Math.max(1, limit));
  return { ...base, since: since ?? base.since ?? null, events };
}

// Readiness honesty variants for the expanded track-record card (the default MOCK_READINESS
// carries kelly_pace, entry_costs_unrecorded_open and a measured independence block).
const FE1_FREEZE = MOCK_READINESS.freeze as FreezeStatusAvailable;
const FE1_QUALITY = FE1_FREEZE.quality as FreezeQuality;

/** The whole quality report failed: nothing under it may render as a number. */
export const MOCK_READINESS_QUALITY_ERROR: ReadinessResponse = {
  ...MOCK_READINESS,
  freeze: {
    ...FE1_FREEZE,
    quality: { error: "RuntimeError: sector lookup failed" },
    kelly_pace: {
      status: "unavailable",
      reason: "pace is 0: no qualifying trade closed in the last 4.0 weeks",
      kelly_min_trades: 100,
      kelly_sample_start_date: "2026-10-12",
      n_sample: 30,
      trades_needed: 70,
      trades_per_week: 0,
      projected_date: null,
    },
    entry_costs_unrecorded_open: null,
  },
};

/** Too few independent sessions: effective N is null with the library's reason. */
export const MOCK_READINESS_INDEPENDENCE_UNAVAILABLE: ReadinessResponse = {
  ...MOCK_READINESS,
  freeze: {
    ...FE1_FREEZE,
    quality: {
      ...FE1_QUALITY,
      independence: {
        n_trades: 3,
        n_clusters: 1,
        design_effect: null,
        effective_n: null,
        effective_n_ci: null,
        effective_n_caveat: "Effective N is a design-effect estimate; it needs at least two entry sessions.",
        reasons: { effective_n: "only 1 entry session: the design effect cannot be estimated" },
        notes: [],
      },
    },
  },
};

// ---------------------------------------------------------------------------
// Report Library (G5) + Dead-Letter Queue (G6) fixtures.
//
// Honesty branches covered here: an empty-with-content briefing/summary/html
// happy path, PLUS one manifest row (`corrupt_validation_summary.json`) whose
// listing succeeds (size/mtime present — the file existed when globbed) but
// whose CONTENT read fails (`json: null`, a `reason` string) — the same
// "matched the manifest, failed at read time" shape the real backend returns
// on a race or a malformed JSON file (CONSTRAINT #6, never a 500). A totally
// unknown name throws a 404 ApiError from `getReport` above, covering the
// "not in the manifest at all" branch. `ReportLibrary.test.tsx` additionally
// overrides `api.getReports`/`api.getReport` per-test for the cold-start
// (empty manifest) and hard-error branches, per this file's established
// per-test-override convention (see Commands.test.tsx).
// ---------------------------------------------------------------------------
const MOCK_REPORTS: ReportFile[] = [
  {
    name: "daily_report.html",
    kind: "daily_report",
    size: 48213,
    mtime: "2026-07-30T21:05:11+00:00",
  },
  {
    name: "daily_report_dashboard.html",
    kind: "dashboard",
    size: 1931842,
    mtime: "2026-07-30T06:02:47+00:00",
  },
  {
    name: "volatility_bands_dashboard.html",
    kind: "dashboard",
    size: 512340,
    mtime: "2026-07-30T06:02:51+00:00",
  },
  {
    name: "briefing_2026-07-30.md",
    kind: "briefing",
    size: 2104,
    mtime: "2026-07-30T12:00:03+00:00",
  },
  {
    name: "briefing_2026-07-29.md",
    kind: "briefing",
    size: 1987,
    mtime: "2026-07-29T12:00:04+00:00",
  },
  {
    name: "notebooklm_source.md",
    kind: "notebooklm_export",
    size: 3084,
    mtime: "2026-08-31T14:34:15+00:00",
  },
  {
    name: "trend_following_validation_summary.json",
    kind: "validation_summary",
    size: 918,
    mtime: "2026-07-28T18:22:10+00:00",
  },
  {
    name: "validation_trend-following_20260728183012.html",
    kind: "validation_html",
    size: 76004,
    mtime: "2026-07-28T18:30:12+00:00",
  },
  // Honesty branch: listed successfully (stat succeeded) but unreadable/
  // malformed at content-read time -- see MOCK_REPORT_CONTENT below.
  {
    name: "corrupt_validation_summary.json",
    kind: "validation_summary",
    size: 41,
    mtime: "2026-07-27T09:10:00+00:00",
  },
];

const MOCK_REPORT_MANIFEST: ReportManifest = {
  generated_at: "2026-07-30T21:05:12+00:00",
  reports: MOCK_REPORTS,
  reason: null,
};

const MOCK_REPORT_CONTENT: Record<string, ReportContent> = {
  "daily_report.html": {
    name: "daily_report.html",
    kind: "daily_report",
    content_type: "html",
    text: "<html><body><h1>InvestYo Daily Report — 2026-07-30</h1><p>(mock content)</p></body></html>",
    json: null,
    size: 48213,
    mtime: "2026-07-30T21:05:11+00:00",
    reason: null,
  },
  "daily_report_dashboard.html": {
    name: "daily_report_dashboard.html",
    kind: "dashboard",
    content_type: "html",
    text: "<html><body><h1>Orchestrator Dashboard (mock, real file is ~1.9MB)</h1></body></html>",
    json: null,
    size: 1931842,
    mtime: "2026-07-30T06:02:47+00:00",
    reason: null,
  },
  "volatility_bands_dashboard.html": {
    name: "volatility_bands_dashboard.html",
    kind: "dashboard",
    content_type: "html",
    text: "<html><body><h1>Volatility Bands Dashboard (mock)</h1></body></html>",
    json: null,
    size: 512340,
    mtime: "2026-07-30T06:02:51+00:00",
    reason: null,
  },
  "briefing_2026-07-30.md": {
    name: "briefing_2026-07-30.md",
    kind: "briefing",
    content_type: "markdown",
    text: "# Daily Briefing — 2026-07-30\n\n## Portfolio\n- 3 positions held, 0 dead-lettered symbols.\n\n## Signals\n- NVDA: BUY, conviction 0.71\n- AAPL: HOLD\n",
    json: null,
    size: 2104,
    mtime: "2026-07-30T12:00:03+00:00",
    reason: null,
  },
  "briefing_2026-07-29.md": {
    name: "briefing_2026-07-29.md",
    kind: "briefing",
    content_type: "markdown",
    text: "# Daily Briefing — 2026-07-29\n\n## Portfolio\n- 3 positions held, 1 dead-lettered symbol (ZZZZ, strategy stage).\n",
    json: null,
    size: 1987,
    mtime: "2026-07-29T12:00:04+00:00",
    reason: null,
  },
  "notebooklm_source.md": {
    name: "notebooklm_source.md",
    kind: "notebooklm_export",
    content_type: "markdown",
    text: "# Stockpy System Export\n**Generated At (UTC):** 2026-08-31T14:34:15+00:00\n\n## Macro Context\n- **VIX**: 15.5\n\n## Current Portfolio\n- **Total Equity**: $43,086.18\n",
    json: null,
    size: 3084,
    mtime: "2026-08-31T14:34:15+00:00",
    reason: null,
  },
  "trend_following_validation_summary.json": {
    name: "trend_following_validation_summary.json",
    kind: "validation_summary",
    content_type: "json",
    text: null,
    json: {
      strategy_id: "timeseries_momentum",
      deployable: true,
      pbo: 0.18,
      dsr: 0.972,
      sharpe: 1.14,
      max_drawdown: 0.176,
      report_date: "2026-07-28",
    },
    size: 918,
    mtime: "2026-07-28T18:22:10+00:00",
    reason: null,
  },
  "validation_trend-following_20260728183012.html": {
    name: "validation_trend-following_20260728183012.html",
    kind: "validation_html",
    content_type: "html",
    text: "<html><body><h1>Validation Report — timeseries_momentum (mock)</h1></body></html>",
    json: null,
    size: 76004,
    mtime: "2026-07-28T18:30:12+00:00",
    reason: null,
  },
  "corrupt_validation_summary.json": {
    name: "corrupt_validation_summary.json",
    kind: "validation_summary",
    content_type: "json",
    text: null,
    json: null,
    size: 41,
    mtime: "2026-07-27T09:10:00+00:00",
    reason: "Could not parse corrupt_validation_summary.json.",
  },
};

const MOCK_DEAD_LETTER_ENTRIES: DeadLetterQueueEntry[] = [
  {
    symbol: "ZZZZ",
    stage: "strategy",
    error: "ValueError: insufficient history for RSI(14)",
    timestamp: "2026-07-30T12:03:41+00:00",
  },
];

const MOCK_DEAD_LETTER: DeadLetterQueue = {
  run_id: "run-2026-07-30T12:00:00+00:00",
  generated_at: "2026-07-30T12:05:22+00:00",
  entries: MOCK_DEAD_LETTER_ENTRIES,
  is_clean: false,
  reason: null,
  retry_enabled: true,
};

// ---- G15: durable per-symbol Claude-vs-Gemini disagreement ----
// Mixed on purpose: one clear agreement (AAPL), one clear disagreement
// (NVDA), one Claude-only (MSFT -- gemini_verdict null, never fabricated),
// and one symbol with NEITHER side cached (DUK -- both verdicts null,
// disagreement false) so mock mode exercises every honesty branch, not just
// a wall-to-wall happy path.
function mockAiDisagreements(): AiDisagreementsResponse {
  const rows = [
    {
      symbol: "AAPL",
      advisory_action: "BUY",
      claude_verdict: "bullish",
      gemini_verdict: "bullish",
      disagreement: false,
    },
    {
      symbol: "NVDA",
      advisory_action: "STRONG BUY",
      claude_verdict: "bullish",
      gemini_verdict: "bearish",
      disagreement: true,
    },
    {
      symbol: "MSFT",
      advisory_action: "HOLD",
      claude_verdict: "neutral",
      gemini_verdict: null,
      disagreement: false,
    },
    {
      symbol: "DUK",
      advisory_action: "SELL",
      claude_verdict: null,
      gemini_verdict: null,
      disagreement: false,
    },
  ];
  const bothPresent = rows.filter(
    (r) => r.claude_verdict !== null && r.gemini_verdict !== null,
  ).length;
  const disagreements = rows.filter((r) => r.disagreement).length;
  return {
    rows,
    summary: {
      total_symbols: rows.length,
      both_present: bothPresent,
      agreements: bothPresent - disagreements,
      disagreements,
    },
    reason: null,
  };
}

// The honest "no snapshot yet" degrade -- exported for the same reason as
// mockSizingCapAuditDisabled above (co-located test parity).
export function mockAiDisagreementsEmpty(): AiDisagreementsResponse {
  return {
    rows: [],
    summary: {
      total_symbols: 0,
      both_present: 0,
      agreements: 0,
      disagreements: 0,
    },
    reason:
      "No state snapshot yet — run the pipeline to populate the signal universe.",
  };
}

function round2(n: number): number {
  return Math.round(n * 100) / 100;
}

// ---- Forecasts screen fixtures (forecasting rebuild F6) ---------------------
// Mirrors pilots/forecasts.py's shapes and its verbatim reason strings. One
// symbol per honesty branch, so the screen's null handling is exercised:
//   AAPL — fully populated; gate admitted two models and rejected two with reasons;
//          forecast moved the tier (BUY vs HOLD without it); sell-zone top from the forecast.
//   MSFT — the gate admitted nothing: 30d/60d published naive (`gated_naive`), the
//          gate evaluation falls back to naive; no advisory rule fired ([]).
//   JNJ  — 90d is a fallback forecast with no band; alignment points not recorded
//          (null); no advisory recommendation (null); "Sell Now" -> no sell zone (null);
//          pre-F3 ledger (no recorded gate decision).
//   AGNC — 60d/90d not recorded at all; Case A exit fired; the ledger read errored.
//   any other symbol — not in the snapshot; ledger cold start (empty, with reasons).
//   ZZZZ — the ledger reader is unavailable (empty `horizons`, reason).
// Every row carries z/err/err_n = null with the backend's z_reason (F5 not built).
const MOCK_Z_REASON = "forecast z is not measured yet (forecasting rebuild F5 is not built)";
const MOCK_TIER_NOTE =
  "approximate: score minus the forecast_alignment contribution, cut at the " +
  "StrategyEngine tiers; the choppy-market downgrade and the macro kill-switch " +
  "overlay are not in the snapshot";
const MOCK_FORECAST_GATE: ForecastGateSettings = {
  // settings.py field defaults (gate in shadow; mirrors getThresholds above).
  enabled: false,
  min_improvement: 0.005,
  min_obs: 60,
  max_p_value: 0.05,
  window_days: 180,
};

function mockHorizon(
  forecast: number | null,
  band: number | null,
  opts: { fallback?: boolean | null; naive?: boolean | null } = {},
): ForecastHorizonCell {
  return {
    forecast,
    lower: forecast != null && band != null ? round2(forecast * (1 - band)) : null,
    upper: forecast != null && band != null ? round2(forecast * (1 + band)) : null,
    is_fallback: opts.fallback === undefined ? false : opts.fallback,
    gated_naive: opts.naive === undefined ? false : opts.naive,
    z: null,
    z_reason: MOCK_Z_REASON,
    err: null,
    err_n: null,
  };
}

function mockImpact(p: Partial<ForecastImpact>): ForecastImpact {
  return {
    alignment_points: null,
    score: null,
    action: null,
    action_tier: null,
    action_tier_without_forecast: null,
    tier_changed_by_forecast: null,
    tier_note: MOCK_TIER_NOTE,
    advisory_action: null,
    advisory_effects: null,
    sell_range: null,
    sell_hi_from_forecast: null,
    ...p,
  };
}

export function mockForecastsView(): ForecastsView {
  const rows: ForecastRow[] = [
    {
      symbol: "AAPL",
      price: 190.0,
      held: true,
      horizons: {
        "10": mockHorizon(192.4, 0.03),
        "30": mockHorizon(205.3, 0.06),
        "60": mockHorizon(209.8, 0.09),
        "90": mockHorizon(214.1, 0.12),
      },
      impact: mockImpact({
        alignment_points: 6.0,
        score: 58.0,
        action: "BUY",
        action_tier: "BUY",
        action_tier_without_forecast: "HOLD",
        tier_changed_by_forecast: true,
        advisory_action: "BUY",
        advisory_effects: ["bullish_conviction_boost"],
        // LO = 190 + 1.5*4 = 196; ATR leg HI = 2*196 - 190 = 202; HI 205.30 > 202 -> forecast leg.
        sell_range: "Sell Zone: $196.00 - $205.30 | Stop @ $182.00",
        sell_hi_from_forecast: true,
      }),
    },
    {
      symbol: "MSFT",
      price: 410.0,
      held: false,
      horizons: {
        "10": mockHorizon(412.6, 0.025),
        // The gate admitted no model: the published forecast is naive (= price).
        "30": mockHorizon(410.0, 0.05, { naive: true, fallback: true }),
        "60": mockHorizon(410.0, 0.07, { naive: true, fallback: true }),
        "90": mockHorizon(418.2, 0.1),
      },
      impact: mockImpact({
        alignment_points: 0.0,
        score: 47.0,
        action: "HOLD",
        action_tier: "HOLD",
        action_tier_without_forecast: "HOLD",
        tier_changed_by_forecast: false,
        advisory_action: "HOLD",
        advisory_effects: [],
        // LO = 410 + 1.5*8 = 422; ATR leg = 434 = HI -> not from the forecast.
        sell_range: "Sell Zone: $422.00 - $434.00 | Stop @ $394.00",
        sell_hi_from_forecast: false,
      }),
    },
    {
      symbol: "JNJ",
      price: 152.5,
      held: true,
      horizons: {
        "10": mockHorizon(153.1, 0.02),
        "30": mockHorizon(154.0, 0.04),
        "60": mockHorizon(155.2, 0.06),
        // Fallback forecast with no MC band recorded at 90d.
        "90": mockHorizon(152.5, null, { fallback: true }),
      },
      impact: mockImpact({
        alignment_points: null,
        score: 41.0,
        action: "HOLD",
        action_tier: "HOLD",
        advisory_action: null,
        advisory_effects: null,
        sell_range: "Sell Now",
        sell_hi_from_forecast: null,
      }),
    },
    {
      symbol: "AGNC",
      price: 9.42,
      held: true,
      horizons: {
        "10": mockHorizon(9.31, 0.04),
        "30": mockHorizon(9.05, 0.08),
        // Not recorded on this snapshot at all (null flags too, not false).
        "60": mockHorizon(null, null, { fallback: null, naive: null }),
        "90": mockHorizon(null, null, { fallback: null, naive: null }),
      },
      impact: mockImpact({
        alignment_points: -4.0,
        score: 31.0,
        action: "RISK REDUCE",
        action_tier: "RISK REDUCE",
        action_tier_without_forecast: "HOLD",
        tier_changed_by_forecast: true,
        advisory_action: "SELL",
        advisory_effects: ["case_a_exit"],
        sell_range: null,
        sell_hi_from_forecast: null,
      }),
    },
  ];
  return {
    as_of: new Date(Date.now() - 5_400_000).toISOString(),
    source: "state_snapshot.json",
    gate: { ...MOCK_FORECAST_GATE },
    z: null,
    horizons: [10, 30, 60, 90],
    rows: [...rows].sort((a, b) => a.symbol.localeCompare(b.symbol)),
    reason: null,
  };
}

const MOCK_EVAL_NOTE =
  "what the gate would decide now on matured outcomes, with every model that has stats as a candidate";

function mockSkill(
  model: string,
  n: number,
  err: number,
  naiveErr: number,
  beat: number,
  p: number | null,
  hit: number | null,
): ForecastSkillRow {
  const wins = Math.round(n * beat);
  const ties = 0;
  return {
    model,
    n,
    median_abs_log_error: err,
    naive_median_abs_log_error: naiveErr,
    pct_beating_naive: wins / n,
    wins,
    losses: n - wins - ties,
    ties,
    sign_test_p: p,
    direction_hit_rate: hit,
    direction_n: hit == null ? 0 : n - 3,
  };
}

function mockSummaryHorizon(
  kind: "populated" | "naive" | "preF3" | "error" | "cold",
  h: number,
  asOf: Date,
): ForecastSummaryHorizon {
  const published = MOCK_FORECAST_GATE.enabled ? "gated_blend" : "blend";
  const day = new Date(asOf.getTime() - 86_400_000);
  const lastDecision = (admitted: string[], fallback: boolean) => ({
    forecast_day: day.toISOString().slice(0, 10),
    forecast_ts: day.toISOString(),
    fallback_to_naive: fallback,
    admitted,
  });
  const scale = h / 30;
  if (kind === "error") {
    return {
      published_model: published,
      skill: [],
      skill_reason: "error",
      skill_price_return: [],
      skill_price_return_reason: "error",
      gate: { last_decision: null, evaluation: null, evaluation_note: MOCK_EVAL_NOTE, reason: "error" },
      mc_coverage: { n: 0, empirical: null, nominal: null, reason: "error" },
      mc_coverage_by_convention: { price_return: { n: 0, empirical: null, nominal: null, reason: "error" }, total_return: { n: 0, empirical: null, nominal: null, reason: "error" } },
    };
  }
  if (kind === "cold" || (kind === "populated" && h === 90)) {
    // h=90 on AAPL: the 180-day window cannot yet hold matured 90-day outcomes.
    return {
      published_model: published,
      skill: [],
      skill_reason: "no completed forecasts in window",
      skill_price_return: [],
      skill_price_return_reason: "no completed forecasts in window",
      gate: {
        last_decision: kind === "cold" ? null : lastDecision([], true),
        evaluation: { admitted: [], rejected: {}, fallback_to_naive: true },
        evaluation_note: MOCK_EVAL_NOTE,
        reason: "no completed forecasts in window",
      },
      mc_coverage: { n: 0, empirical: null, nominal: 0.9, reason: "insufficient_history (n=0 < min_obs=5)" },
      mc_coverage_by_convention: {
        price_return: { n: 0, empirical: null, nominal: 0.9, reason: "insufficient_history (n=0 < min_obs=5)" },
        total_return: { n: 0, empirical: null, nominal: 0.9, reason: "insufficient_history (n=0 < min_obs=5)" },
      },
    };
  }
  if (kind === "naive") {
    return {
      published_model: published,
      skill: [
        mockSkill("arima", 72, round2(0.031 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.42, 0.21, 0.49),
        mockSkill("blend", 72, round2(0.029 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.47, 0.72, 0.51),
        mockSkill("monte_carlo", 72, round2(0.034 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.38, 0.05, null),
        mockSkill("monte_carlo_median", 72, round2(0.032 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.41, 0.12, null),
      ],
      skill_reason: null,
      // MSFT barely pays a dividend: the two conventions nearly agree.
      skill_price_return: [
        mockSkill("arima", 72, round2(0.031 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.42, 0.21, 0.49),
        mockSkill("blend", 72, round2(0.029 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.47, 0.7, 0.51),
        mockSkill("monte_carlo", 72, round2(0.033 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.39, 0.06, null),
        mockSkill("monte_carlo_median", 72, round2(0.031 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.42, 0.13, null),
      ],
      skill_price_return_reason: null,
      gate: {
        last_decision: lastDecision([], true),
        evaluation: {
          admitted: [],
          rejected: {
            arima: "does not beat naive by the required margin",
            blend: "does not beat naive by the required margin",
            // The Monte Carlo blend input is the GBM median since the
            // 2026-12 forecast review; monte_carlo (the mean) is
            // measurement-only, so the gate never lists it.
            monte_carlo_median: "does not beat naive by the required margin",
          },
          fallback_to_naive: true,
        },
        evaluation_note: MOCK_EVAL_NOTE,
        reason: null,
      },
      mc_coverage: { n: 72, empirical: 0.93, nominal: 0.9, reason: null },
      mc_coverage_by_convention: {
        price_return: { n: 72, empirical: 0.93, nominal: 0.9, reason: null },
        total_return: { n: 72, empirical: 0.92, nominal: 0.9, reason: null },
      },
    };
  }
  // populated / preF3
  const skill = [
    mockSkill("arima", 84, round2(0.024 * scale * 1000) / 1000, round2(0.029 * scale * 1000) / 1000, 0.6, 0.08, 0.57),
    mockSkill("blend", 84, round2(0.025 * scale * 1000) / 1000, round2(0.029 * scale * 1000) / 1000, 0.56, 0.31, 0.55),
    mockSkill("cnn_lstm", 22, round2(0.027 * scale * 1000) / 1000, round2(0.03 * scale * 1000) / 1000, 0.55, null, null),
    mockSkill("holt_winters", 84, round2(0.026 * scale * 1000) / 1000, round2(0.029 * scale * 1000) / 1000, 0.58, 0.16, 0.54),
    mockSkill("monte_carlo", 84, round2(0.03 * scale * 1000) / 1000, round2(0.029 * scale * 1000) / 1000, 0.45, 0.47, null),
    mockSkill("monte_carlo_median", 84, round2(0.028 * scale * 1000) / 1000, round2(0.029 * scale * 1000) / 1000, 0.51, 0.6, null),
  ];
  // Price-return twin. JNJ (preF3) was scored before the price column
  // existed: no price outcomes, so the price-return side is unavailable
  // (empty + reason / null coverage), never a copy of the total-return side.
  const pricePending = kind === "preF3";
  const skillPrice = pricePending
    ? []
    : [
        mockSkill("arima", 80, round2(0.023 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.61, 0.07, 0.57),
        mockSkill("blend", 80, round2(0.024 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.57, 0.28, 0.55),
        mockSkill("cnn_lstm", 20, round2(0.027 * scale * 1000) / 1000, round2(0.03 * scale * 1000) / 1000, 0.55, null, null),
        mockSkill("holt_winters", 80, round2(0.025 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.59, 0.14, 0.54),
        mockSkill("monte_carlo", 80, round2(0.027 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.5, 0.9, null),
        mockSkill("monte_carlo_median", 80, round2(0.026 * scale * 1000) / 1000, round2(0.028 * scale * 1000) / 1000, 0.53, 0.75, null),
      ];
  return {
    published_model: published,
    skill,
    skill_reason: null,
    skill_price_return: skillPrice,
    skill_price_return_reason: pricePending ? "no completed forecasts in window" : null,
    gate: {
      last_decision: kind === "preF3" ? null : lastDecision(["arima", "holt_winters"], false),
      evaluation: {
        admitted: ["arima", "holt_winters"],
        rejected: {
          blend: "does not beat naive by the required margin",
          cnn_lstm: "retired (archived 2026-12)",
          // monte_carlo (the mean) is measurement-only since 2026-12: the
          // gate lists the blend-eligible monte_carlo_median instead.
          monte_carlo_median: "does not beat naive by the required margin",
        },
        fallback_to_naive: false,
      },
      evaluation_note: MOCK_EVAL_NOTE,
      reason: kind === "preF3" ? "ledger predates F3 (no gated_blend rows yet)" : null,
    },
    mc_coverage: { n: 84, empirical: 0.83, nominal: 0.9, reason: null },
    mc_coverage_by_convention: {
      price_return: pricePending
        ? { n: 0, empirical: null, nominal: 0.9, reason: "insufficient_history (n=0 < min_obs=5)" }
        : { n: 80, empirical: 0.86, nominal: 0.9, reason: null },
      total_return: { n: 84, empirical: 0.79, nominal: 0.9, reason: null },
    },
  };
}

// pilots/forecasts.py::SCORING_CONVENTIONS_NOTE
const MOCK_SCORING_CONVENTIONS: Record<string, string> = {
  skill: "total_return",
  skill_price_return: "price_return",
  mc_coverage: "price_return_with_total_return_fallback",
  mc_coverage_by_convention: "price_return and total_return, each strict",
};

export function mockForecastSummary(ticker: string): ForecastSummary {
  const sym = ticker.trim().toUpperCase();
  const gate = { ...MOCK_FORECAST_GATE };
  if (sym === "ZZZZ") {
    // pilots/forecasts.py::_empty_summary — the ledger reader could not open.
    return {
      symbol: sym,
      as_of: null,
      window_days: gate.window_days,
      gate,
      scoring_conventions: { ...MOCK_SCORING_CONVENTIONS },
      horizons: {},
      reason: "forecast ledger unavailable",
    };
  }
  const asOf = new Date();
  const kind =
    sym === "AAPL" ? "populated" : sym === "MSFT" ? "naive" : sym === "JNJ" ? "preF3" : sym === "AGNC" ? "error" : "cold";
  const horizons: Record<string, ForecastSummaryHorizon> = {};
  for (const h of [10, 30, 60, 90]) horizons[String(h)] = mockSummaryHorizon(kind, h, asOf);
  const anyData = kind === "populated" || kind === "naive" || kind === "preF3";
  return {
    symbol: sym,
    as_of: asOf.toISOString(),
    window_days: gate.window_days,
    gate,
    scoring_conventions: { ...MOCK_SCORING_CONVENTIONS },
    horizons,
    reason: anyData ? null : "No matured forecast history for this symbol yet.",
  };
}

function notFound(id: string) {
  return new ApiError(`Pilot '${id}' not found (run the pipeline first).`, 404);
}

function notFoundSymbol(sym: string) {
  return new ApiError(`No such symbol '${sym}' in the latest snapshot.`, 404);
}

export function mockForecastBackfill(): ForecastBackfillSummary {
  // Model keys mirror ml/forecast_backfill.py's real, registry-driven naming
  // ("{signals.registry.global_registry strategy name}_{horizon}d") rather
  // than the pre-refactor hardcoded "TSMOM"/"CSMOM" scheme -- keeping this
  // mock in sync with what the live backend actually returns.
  return {
    status: "completed",
    timestamp: new Date().toISOString(),
    horizons: [10, 30, 60, 90],
    metrics: {
      // Live meta-labeler bridge (ml/forecast_backfill_registry_bridge.py)
      // example rows -- one registered (gate cleared), one blocked (a
      // realistic DSR/PBO-deployability-gate rejection, the reason a
      // feature-compatible model still fails to register -- the feature-
      // compatibility gate itself now passes for all 6 eligible signals,
      // see docs/plans/FORECAST_BACKFILL_PLAN.md). Exercising both states
      // here is the only way mock-mode development (`npm run dev`, no
      // VITE_USE_MOCK=false) can render the "Live Registry"/"CPCV DSR"/
      // "PBO" columns and the blocked-with-reason styling at all.
      timeseries_momentum_10d: {
        accuracy: 0.5215,
        auc: 0.542,
        n_train: 9480,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
        cpcv_dsr: 0.968,
        pbo: 0.31,
        mean_oos_sharpe: 0.74,
        registry_key: "meta_labeler_backfill_timeseries_momentum",
        registered: true,
        skip_reason: null,
      },
      timeseries_momentum_30d: {
        accuracy: 0.534,
        auc: 0.558,
        n_train: 9416,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
      },
      timeseries_momentum_60d: {
        accuracy: 0.548,
        auc: 0.572,
        n_train: 9320,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
      },
      timeseries_momentum_90d: {
        accuracy: 0.562,
        auc: 0.591,
        n_train: 9224,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
      },
      rsi2_mean_reversion_10d: {
        accuracy: 0.518,
        // Honest degraded fixture: no CPCV fold could measure AUC (the live
        // backend writes null, never a 0.5 stand-in).
        auc: null,
        n_train: 6820,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
      },
      rsi2_mean_reversion_30d: {
        accuracy: 0.541,
        auc: 0.564,
        n_train: 6754,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
      },
      rsi2_mean_reversion_60d: {
        accuracy: 0.559,
        auc: 0.583,
        n_train: 6658,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
      },
      rsi2_mean_reversion_90d: {
        accuracy: 0.574,
        auc: 0.605,
        n_train: 6562,
        n_test: 0,
        split_date: "CPCV",
        is_active: true,
      },
      // Illustrative "Diagnostic" (is_active: false) row -- `is_active` is
      // derived from BACKFILL_ELIGIBLE_SIGNAL_IDS membership (the 6 real
      // Forecast-Backfill-eligible signals), not a fixed 3-name list. This
      // model_type isn't one of them (macd_momentum declares no
      // meta_label_features at all -- it could never really reach this
      // engine's training path), which is exactly why it's the honest
      // "Diagnostic" example: a model_key this mock renders to exercise the
      // badge and bottom-of-table sort, distinct from what a real backend
      // could ever actually train.
      macd_momentum_10d: {
        accuracy: 0.504,
        auc: 0.508,
        n_train: 5210,
        n_test: 0,
        split_date: "CPCV",
        is_active: false,
      },
    },
    // Per-signal eligibility -- WP2's honest "why didn't this signal train"
    // reporting. timeseries_momentum/rsi2_mean_reversion mirror their
    // trained metrics rows above (a real backend never sets trained: true
    // without a corresponding metrics row); sector_quality_rank/
    // cross_sectional_momentum illustrate the genuinely-blocked case this
    // mock doesn't carry metrics rows for -- this fixture is illustrative,
    // not an exhaustive mirror of every eligible signal's live state.
    // (vrp_premium_selling / options_flow_sentiment are no longer eligible:
    // retired from live scoring in 2026-09, step 3d'.)
    eligibility: {
      timeseries_momentum: { declares_meta_label_features: true, trained: true, reason: null },
      rsi2_mean_reversion: { declares_meta_label_features: true, trained: true, reason: null },
      sector_quality_rank: {
        declares_meta_label_features: true,
        trained: false,
        reason: "insufficient_samples:0_for_90d",
      },
      cross_sectional_momentum: {
        declares_meta_label_features: true,
        trained: false,
        reason: "insufficient_samples:0_for_90d",
      },
    },
    tickers: ["AAPL", "MSFT", "AMZN", "NVDA", "JPM", "JNJ", "XOM", "WMT"],
    total_rows: 11080,
    csv_path: "output/agentic_forecast_backfill.csv",
  };
}

export const MOCK_META = {
  mode: MOCK_MODE,
  sectors: SECTORS,
};

// Mirrors the real api/pilots_api.py::_PAPER_BROKER_GROUPS exactly (field
// names, types, and defaults) -- this fixture previously invented fields
// (PAPER_BROKER_ENABLED, PAPER_BROKER_INITIAL_CASH, PAPER_BROKER_SLIPPAGE_BPS)
// that don't exist in settings.py at all, and gave BROKER_BACKEND a fake
// "PAPER"/"ROBINHOOD" enum with a "ROBINHOOD" option that doesn't
// actually work (BROKER_BACKEND recognizes only "fmp_paper" today; real money moves only through the Robinhood execution queue). A mock-mode operator exercising this screen was
// seeing a fictional, unsafe-looking control surface that bore no relation
// to what a real write would do.
const PAPER_BROKER_TUNABLE_DEFS: MockTunableDef[] = [
  {
    group: "Paper Broker Configuration",
    key: "BROKER_BACKEND",
    type: "string",
    value: "fmp_paper",
    default: "fmp_paper",
    description:
      "The automated pipeline's broker is the local FMP paper ledger ('fmp_paper', SQLite-backed). Alpaca was removed; real money moves only through the Robinhood execution queue.",
  },
  {
    group: "Paper Broker Configuration",
    key: "FMP_PAPER_STARTING_CASH",
    type: "number",
    value: 1000000.0,
    default: 1000000.0,
    min: 0,
    max: 10000000,
    step: 1000,
    description:
      "Starting cash balance seeded into a fresh paper trading account the first time it's constructed. Only takes effect when BROKER_BACKEND='fmp_paper'.",
  },
  {
    group: "Paper Broker Configuration",
    key: "PAPER_BROKER_WRITES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description:
      "Gates POST /pilots/paper-broker/reset. If false, resets are blocked.",
  },
  // "Paper-lab ledger" group (api/pilots_api.py::_PAPER_BROKER_GROUPS), added
  // with the lab sleeves (C1 PR 3) so the mock mirrors the live editor again.
  {
    group: "Paper-lab ledger",
    key: "PAPER_LAB_LEDGER_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description: "Open the separate paper-lab ledger (its own database and cash) for the lab sleeves lab/<group>/<arm>.",
  },
  {
    group: "Paper-lab ledger",
    key: "PAPER_LAB_STARTING_CASH",
    type: "number",
    value: 100000.0,
    default: 100000.0,
    min: 500,
    max: 10000000,
    step: 500,
    description: "Cash the paper-lab ledger starts with (seeded once; never re-seeds an existing ledger).",
  },
  {
    group: "Paper-lab ledger",
    key: "PAPER_LAB_ARM_CASH",
    type: "number",
    value: 5000.0,
    default: 5000.0,
    min: 500,
    max: 100000,
    step: 500,
    description: "Notional each lab arm starts with inside the paper-lab ledger.",
  },
  {
    group: "Paper-lab ledger",
    key: "PAPER_LAB_START_DATE",
    type: "string",
    value: "2026-12-01",
    default: "2026-12-01",
    description: "ISO date of the first session the lab sleeves may trade.",
  },
  {
    group: "Paper-lab ledger",
    key: "LAB_SLEEVES_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description: "Paper-trade the paper lab's eligible arms on the lab ledger (LabSleeveStep). Off: no lab order; positions held.",
  },
  {
    group: "Options shadow book",
    key: "OPTIONS_SHADOW_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description: "Record one SPY option-chain snapshot per session and run the no-cash shadow book (study O1). No orders.",
  },
  {
    group: "Paper-lab ledger",
    key: "PAPER_LAB_MAX_ORDER_RATE_PER_MIN",
    type: "number",
    value: 60,
    default: 60,
    min: 1,
    max: 600,
    step: 1,
    description: "The lab ledger's own order-rate limit (orders per minute). The main account's limit is unchanged.",
  },
  // "Paper sleeves ledger" group (api/pilots_api.py::_PAPER_BROKER_GROUPS),
  // added with the paper-sleeves ledger infrastructure (2026-12-01).
  {
    group: "Paper sleeves ledger",
    key: "PAPER_SLEEVES_LEDGER_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description: "Open the separate paper-sleeves ledger (its own database and cash) for the forward-test, module and rule-arm sleeves.",
  },
  {
    group: "Paper sleeves ledger",
    key: "PAPER_SLEEVES_STARTING_CASH",
    type: "number",
    value: 1000000.0,
    default: 1000000.0,
    min: 1000,
    max: 10000000,
    step: 1000,
    description: "Cash the paper-sleeves ledger starts with (seeded once; never re-seeds an existing ledger).",
  },
  {
    group: "Paper sleeves ledger",
    key: "PAPER_SLEEVES_MAX_ORDER_RATE_PER_MIN",
    type: "number",
    value: 60,
    default: 60,
    min: 1,
    max: 600,
    step: 1,
    description: "The forward-test, module and rule-arm sleeves' own order-rate limit (orders per minute). The main account's limit is unchanged.",
  },
  // "Agent paper test" group (api/pilots_api.py::_PAPER_BROKER_GROUPS).
  {
    group: "Agent paper test",
    key: "AGENT_PAPER_ENABLED",
    type: "boolean",
    value: true,
    default: true,
    description: "Run the agent paper test: agent picks against a no-agent twin on their own paper ledger.",
  },
  {
    group: "Agent paper test",
    key: "PAPER_AGENT_ARM_CASH",
    type: "number",
    value: 25000.0,
    default: 25000.0,
    min: 1000,
    max: 1000000,
    step: 1000,
    description: "Cash per arm of the agent paper test (the ledger is seeded once with twice this).",
  },
  {
    group: "Agent paper test",
    key: "PAPER_AGENT_MAX_ORDER_RATE_PER_MIN",
    type: "number",
    value: 60,
    default: 60,
    min: 1,
    max: 600,
    step: 1,
    description: "The agent test ledger's own order-rate limit (orders per minute).",
  },
  {
    group: "Extended-hours paper fills",
    key: "PAPER_EXT_MAX_SPREAD_BPS",
    type: "number",
    value: 75.0,
    default: 75.0,
    min: 0.5,
    max: 1000,
    step: 5,
    description: "Extended-hours paper fills skip a quote whose bid/ask spread over the mid is wider than this (bps).",
  },
  {
    group: "Extended-hours paper fills",
    key: "PAPER_EXT_LIMIT_BUFFER_BPS",
    type: "number",
    value: 10.0,
    default: 10.0,
    min: 0,
    max: 500,
    step: 1,
    description: "Extended-hours paper orders are LIMIT orders: BUY at ask x (1 + buffer), SELL at bid x (1 - buffer) (bps).",
  },
  {
    group: "Extended-hours paper fills",
    key: "PAPER_EXT_MAX_QUOTE_AGE_SECONDS",
    type: "number",
    value: 300.0,
    default: 300.0,
    min: 1,
    max: 3600,
    step: 10,
    description: "An aftermarket bid/ask older than this many seconds is stale: no extended-hours paper fill.",
  },
  {
    group: "Extended-hours paper fills",
    key: "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS",
    type: "number",
    value: 50.0,
    default: 50.0,
    min: 0,
    max: 500,
    step: 5,
    description: "Extended-hours paper exits sell at bid x (1 - buffer), a wider buffer so a falling pre-market gap still fills at the bid (bps).",
  },
  {
    group: "Sleeve budgets",
    key: "FORWARD_TEST_SLEEVE_CASH",
    type: "number",
    value: 20000.0,
    default: 20000.0,
    min: 1,
    max: 1000000,
    step: 500,
    description: "Notional each forward-test (Pilot variant) sleeve starts with.",
  },
  {
    group: "Sleeve budgets",
    key: "MODULE_SLEEVE_CASH",
    type: "number",
    value: 15000.0,
    default: 15000.0,
    min: 1,
    max: 1000000,
    step: 500,
    description: "Notional each signal-module sleeve starts with.",
  },
  {
    group: "Sleeve budgets",
    key: "RULE_ARM_SLEEVE_CASH",
    type: "number",
    value: 45000.0,
    default: 45000.0,
    min: 1,
    max: 1000000,
    step: 500,
    description: "Notional each rule-arm sleeve starts with.",
  },
];

// ---------------------------------------------------------------------------
// Extended-hours paper sessions (pilots/paper_sessions.py). Honest branches:
// a pre-market fill with its full quote, a post-market fill whose quote is
// missing bid_size and spread, a regular order (order_kind null, session from
// the order time), legacy closed trades with both sessions unknown, a closed
// trade exited in the post session and one exited in the regular session.
// ---------------------------------------------------------------------------
export const MOCK_EXT_QUOTE_FULL: PaperExtQuote = {
  bid: 187.42, ask: 187.61, bid_size: 400, ask_size: 300,
  quote_ts: "2026-11-23T13:14:52+00:00", quote_age_s: 8, spread_bps: 10.13,
  limit_price: 187.8, fill_side: "ask", qty_over_touch_size: 0.004,
};
/** A post-session quote the vendor sent without bid_size; spread not computable. */
export const MOCK_EXT_QUOTE_PARTIAL: PaperExtQuote = {
  bid: 712.1, ask: 714.95, bid_size: null, ask_size: 40,
  quote_ts: "2026-11-20T22:09:31+00:00", quote_age_s: 29, spread_bps: null,
  limit_price: 715.66, fill_side: "ask", qty_over_touch_size: null,
};

const MOCK_UNKNOWN_SESSIONS = {
  entry_session: null, entry_session_source: null, entry_ext_quote: null,
  exit_session: null, exit_session_source: null, exit_ext_quote: null,
  session_error: null,
} as const;

/** Mirrors pilots/paper_sessions.py's order-time rule (no holiday calendar in the mock:
 *  weekday 09:30-16:00 ET reads regular, anything else unknown). */
function mockRegularByClock(iso: string): boolean {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York", weekday: "short", hour: "2-digit", minute: "2-digit", hour12: false,
  }).formatToParts(new Date(iso));
  const get = (t: string) => parts.find((p) => p.type === t)?.value ?? "";
  if (get("weekday") === "Sat" || get("weekday") === "Sun") return false;
  const minutes = (Number(get("hour")) % 24) * 60 + Number(get("minute"));
  return minutes >= 570 && minutes <= 960;
}
function mockOrderTimeSession(iso: string): { session: PaperSession | null; session_source: PaperSessionSource | null } {
  return mockRegularByClock(iso) ? { session: "regular", session_source: "order_time" } : { session: null, session_source: null };
}
function mockEntryFromOrderTime(iso: string) {
  return mockRegularByClock(iso)
    ? { entry_session: "regular" as const, entry_session_source: "entry_order" as const, entry_ext_quote: null, session_error: null }
    : { entry_session: null, entry_session_source: null, entry_ext_quote: null, session_error: null };
}

const MOCK_EXT_PAPER_ORDERS: PaperBrokerOrder[] = [
  {
    order_id: "mock_ext_pre_fix_1", symbol: "FIX", side: "BUY", qty: 1.2, price: 187.61,
    status: "filled", filled_qty: 1.2, filled_avg_price: 187.61, created_at: "2026-11-23T13:15:00+00:00",
    strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null,
    order_kind: "ext_pre", session: "pre", session_source: "order_kind", ext_quote: MOCK_EXT_QUOTE_FULL,
    session_error: null,
    fill: { impact_bps: null, impact_reason: "not charged: fill at the displayed touch (spread_paid)", adv_participation: 0.00000027, adv_shares: 4400000, cap_qty: 22000, cap_basis: "ext_adv_participation", cap_budget: "entry", capped: false, liquidity_tier: "large_cap", notes: [] },
  },
  {
    order_id: "mock_ext_post_idxx_1", symbol: "IDXX", side: "BUY", qty: 0.42, price: 714.95,
    status: "filled", filled_qty: 0.42, filled_avg_price: 714.95, created_at: "2026-11-20T22:10:00+00:00",
    strategy_id: "module/news_catalyst", pilot_id: null, experiment_arm: null,
    order_kind: "ext_post", session: "post", session_source: "order_kind", ext_quote: MOCK_EXT_QUOTE_PARTIAL,
    session_error: null,
    fill: { impact_bps: null, impact_reason: "not charged: fill at the displayed touch (spread_paid)", adv_participation: 0.00000064, adv_shares: 660000, cap_qty: 3300, cap_basis: "ext_adv_participation", cap_budget: "entry", capped: false, liquidity_tier: "large_cap", notes: [] },
  },
  {
    // A participation-capped exit: 5,000 of 8,000 shares filled, remainder cancelled.
    order_id: "mock_partial_thin_1", symbol: "THIN", side: "SELL", qty: 8000, price: 10.02,
    status: "partially_filled", filled_qty: 5000, filled_avg_price: 10.02, created_at: "2026-11-24T15:05:00+00:00",
    strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null,
    order_kind: null, session: "regular", session_source: "order_time", ext_quote: null,
    session_error: null,
    // 5,000 sh = 5% of 100k ADV at 4% daily vol: 0.04 * sqrt(0.05) = 89.4 bps.
    fill: {
      impact_bps: 89.44, impact_reason: null, adv_participation: 0.05, adv_shares: 100000, cap_qty: 5000,
      cap_basis: "adv_participation", cap_budget: "exit", capped: true, liquidity_tier: "small_cap", notes: [],
    },
  },
];

const MOCK_EXT_PAPER_CLOSED_TRADES: PaperBrokerClosedTrade[] = [
  {
    trade_id: 106, strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null,
    symbol: "NVDA", side: "BUY", qty: 2, entry_ts: "2026-11-24T15:20:00+00:00", entry_price: 181.2,
    exit_ts: "2026-11-24T22:40:00+00:00", exit_price: 183.05, commission: 0.37,
    realized_pnl: 3.33, realized_pnl_pct: 0.01021, holding_period_days: 0.3,
    close_reason: "signal_sell",
    exit_context_json: JSON.stringify({ exit_session: "post", ext_quote: { bid: 183.05, ask: 183.31, fill_side: "bid", spread_bps: 14.2 } }),
    leg_group_id: null,
    entry_session: "regular", entry_session_source: "entry_snapshot", entry_ext_quote: null,
    exit_session: "post", exit_session_source: "exit_context",
    exit_ext_quote: { bid: 183.05, ask: 183.31, bid_size: null, ask_size: null, quote_ts: null, quote_age_s: null,
                      spread_bps: 14.2, limit_price: null, fill_side: "bid", qty_over_touch_size: null },
    session_error: null,
  },
  {
    trade_id: 107, strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null,
    symbol: "COST", side: "BUY", qty: 0.5, entry_ts: "2026-11-21T12:30:00+00:00", entry_price: 902.4,
    exit_ts: "2026-11-24T16:05:00+00:00", exit_price: 898.1, commission: 0.45,
    realized_pnl: -2.6, realized_pnl_pct: -0.00476, holding_period_days: 3.15,
    close_reason: "stop_atr",
    exit_context_json: JSON.stringify({ exit_session: "regular" }),
    leg_group_id: null,
    entry_session: "pre", entry_session_source: "entry_snapshot",
    entry_ext_quote: { ...MOCK_EXT_QUOTE_FULL, bid: 902.1, ask: 902.4, limit_price: 903.3, quote_ts: "2026-11-21T12:29:50+00:00" },
    exit_session: "regular", exit_session_source: "exit_context", exit_ext_quote: null,
    session_error: null,
  },
];

export const MOCK_PAPER_SESSION_PRE: PaperSessionStatus = {
  generated_at: "2026-11-25T13:00:00+00:00",
  state: "pre",
  session: "pre",
  clock_source: "offline_calendar",
  window_start: "2026-11-25T09:00:00+00:00",
  window_end: "2026-11-25T14:30:00+00:00",
  reason: null,
  settings: { max_spread_bps: 75, limit_buffer_bps: 10, max_quote_age_seconds: 300, exit_limit_buffer_bps: 50 },
  ext_skips_today: [
    { reason: "ext_spread_too_wide", count: 120, symbols: 4 },
    { reason: "ext_stale_quote", count: 2, symbols: 1 },
  ],
  ext_skips_error: null,
  ext_skips_scope: "main_pipeline entry decisions only (names = distinct symbols, decisions = one row per cycle and symbol); blocked extended exits and sleeve skips are not recorded",
};
export const MOCK_PAPER_SESSION_CLOSED: PaperSessionStatus = {
  ...MOCK_PAPER_SESSION_PRE,
  generated_at: "2026-11-26T02:00:00+00:00",
  state: "closed",
  session: null,
  window_start: null,
  window_end: null,
  reason: "outside the paper sessions today (pre 04:00-09:30 ET, regular to 16:00 ET, post 16:00 ET + 4 h)",
  ext_skips_today: [],
};
export const MOCK_PAPER_SESSION_UNKNOWN: PaperSessionStatus = {
  ...MOCK_PAPER_SESSION_PRE,
  state: "unknown",
  session: null,
  window_start: null,
  window_end: null,
  reason: "NYSE holiday calendar unavailable",
  ext_skips_today: null,
  ext_skips_error: "entry_decisions has no session column yet (extended-hours entry decisions are not recorded on this database)",
};
// ---- Paper-lab ledger (?ledger=lab) ----------------------------------------
// The four honest states the live API can return. Default "seeded": the daemon
// has created the ledger with its starting cash and the lab has not traded yet
// (true until PAPER_LAB_START_DATE). Tests and manual checks flip it, e.g.
// `mockPaperLab.current = "unavailable"`.
export type MockPaperLabState = "seeded" | "running" | "not_created" | "unavailable";
export const mockPaperLab: { current: MockPaperLabState } = { current: "seeded" };

const MOCK_LAB_CONFIG = {
  ledger: "lab" as const,
  start_date: "2026-12-01",
  configured_starting_cash: 100000,
  arm_cash: 5000,
};

const MOCK_PAPER_LAB_POSITIONS: PaperBrokerPosition[] = [
  {
    symbol: "MSFT", qty: 1.05, avg_cost: 476.2, current_price: 481.0, market_value: 505.05,
    unrealized_pl: 5.04, unrealized_pl_pct: 0.0101, unpriced: false, strategy_id: "lab/l1_momentum/managed",
    pilot_id: null, experiment_arm: null, entry_session: "regular", entry_session_source: "order_time",
    entry_ext_quote: null,
  },
  {
    symbol: "KO", qty: 7.2, avg_cost: 69.4, current_price: null, market_value: null,
    // No live mark this cycle: price, value and P&L are null, never cost basis.
    unrealized_pl: null, unrealized_pl_pct: null, unpriced: true, strategy_id: "lab/l6_low_volatility/low_vol",
    pilot_id: null, experiment_arm: null, entry_session: "regular", entry_session_source: "order_time",
    entry_ext_quote: null,
  },
];

const MOCK_PAPER_LAB_ORDERS: PaperBrokerOrder[] = [
  {
    order_id: "lab-mock-1", symbol: "MSFT", side: "BUY", qty: 1.05, price: 476.2, status: "filled",
    filled_qty: 1.05, filled_avg_price: 476.2, created_at: "2027-01-04T20:59:00Z",
    strategy_id: "lab/l1_momentum/managed", pilot_id: null, experiment_arm: null, order_kind: null,
    session: "regular", session_source: "order_time", ext_quote: null,
  },
  {
    order_id: "lab-mock-2", symbol: "KO", side: "BUY", qty: 7.2, price: null, status: "rejected",
    filled_qty: 0, filled_avg_price: null, created_at: "2027-01-04T20:59:30Z",
    strategy_id: "lab/l6_low_volatility/low_vol", pilot_id: null, experiment_arm: null, order_kind: null,
    session: "regular", session_source: "order_time", ext_quote: null,
  },
];

const MOCK_PAPER_LAB_CLOSED: PaperBrokerClosedTrade[] = [
  {
    trade_id: 9001, strategy_id: "lab/l5_short_term_reversal/losers", pilot_id: null, experiment_arm: null,
    symbol: "INTC", side: "BUY", qty: 20, entry_ts: "2027-01-04T20:58:00Z", entry_price: 24.1,
    exit_ts: "2027-01-11T20:58:00Z", exit_price: 23.4, commission: 0.02, realized_pnl: -14.02,
    realized_pnl_pct: -0.0291, holding_period_days: 7, close_reason: "flatten", exit_context_json: null,
    leg_group_id: null, entry_session: "regular", entry_session_source: "entry_order", entry_ext_quote: null,
    exit_session: null, exit_session_source: null, exit_ext_quote: null,
  },
];

function mockPaperLabAccount(): PaperBrokerAccount {
  const state = mockPaperLab.current;
  if (state === "not_created" || state === "unavailable") {
    return {
      equity: null, cash: null, buying_power: null, unpriced_symbols: null,
      error: state === "not_created"
        ? "lab ledger not created yet"
        : "lab ledger unavailable: the main database is not a SQLite file; set PAPER_LAB_DATABASE_URL to a separate database for the lab",
      ...MOCK_LAB_CONFIG,
      started: false,
    };
  }
  if (state === "seeded") {
    return { equity: 100000, cash: 100000, buying_power: 100000, unpriced_symbols: [], error: null,
             ...MOCK_LAB_CONFIG, started: false };
  }
  // running: KO has no live mark, so equity values it at cost and says so.
  const cash = 100000 - 476.2 * 1.05 - 14.02 - 69.4 * 7.2;
  const equity = cash + 505.05 + 69.4 * 7.2;
  return { equity, cash, buying_power: cash, unpriced_symbols: ["KO"], error: null,
           ...MOCK_LAB_CONFIG, started: true };
}

function mockPaperLabRows<T>(what: string, rows: T[]): T[] {
  const state = mockPaperLab.current;
  if (state === "not_created") throw new ApiError(`paper ${what} unavailable: lab ledger not created yet`, 503);
  if (state === "unavailable") throw new ApiError(`paper ${what} unavailable: lab ledger unavailable`, 503);
  return state === "running" ? structuredClone(rows) : [];
}

// ---- Paper-sleeves ledger (?ledger=sleeves, execution/paper_sleeves_ledger.py) --------
// From PAPER_SLEEVES_LEDGER_SWITCH_DATE the forward-test, module and rule-arm sleeves open new
// positions on this separate ledger ($1,000,000 of its own cash); legacy positions wind down on
// main. Default "running" (the post-switch, mixed-ledger shape); tests and manual checks flip it,
// e.g. `mockPaperSleeves.current = "unavailable"`. It also drives the portfolio's sleeves rows
// and `ledgers.sleeves` block.
export type MockPaperSleevesState = "running" | "not_created" | "unavailable";
export const mockPaperSleeves: { current: MockPaperSleevesState } = { current: "running" };

const MOCK_SLEEVES_STARTING_CASH = 1000000;
const MOCK_SLEEVES_CONFIG = {
  ledger: "sleeves" as const,
  switch_date: "2026-12-07",
  configured_starting_cash: MOCK_SLEEVES_STARTING_CASH,
};

// Honest states only: WMT is also a main_pipeline name on main (a different owner, so a
// merge-by-symbol must NOT net the two accounts); XLE has no live mark (unpriced).
const MOCK_PAPER_SLEEVES_POSITIONS: PaperBrokerPosition[] = [
  {
    symbol: "SPY", qty: 3, avg_cost: 591.2, current_price: 596.5, market_value: 1789.5,
    unrealized_pl: 15.9, unrealized_pl_pct: 0.008965, unpriced: false, strategy_id: "macd-trend/MACD_TrendFilter",
    pilot_id: "macd-trend", experiment_arm: null, entry_session: "regular", entry_session_source: "entry_order",
    entry_ext_quote: null,
  },
  {
    symbol: "WMT", qty: 10, avg_cost: 101.3, current_price: 102.1, market_value: 1021,
    unrealized_pl: 8, unrealized_pl_pct: 0.007897, unpriced: false, strategy_id: "module/multifactor",
    pilot_id: null, experiment_arm: null, entry_session: "regular", entry_session_source: "entry_snapshot",
    entry_ext_quote: null,
  },
  {
    symbol: "AVGO", qty: 2, avg_cost: 338.5, current_price: 335, market_value: 670,
    unrealized_pl: -7, unrealized_pl_pct: -0.010340, unpriced: false, strategy_id: "module/cross_sectional_momentum",
    pilot_id: null, experiment_arm: null, entry_session: "regular", entry_session_source: "entry_snapshot",
    entry_ext_quote: null,
  },
  {
    symbol: "XLE", qty: 5, avg_cost: 88.4, current_price: null, market_value: null,
    unrealized_pl: null, unrealized_pl_pct: null, unpriced: true, strategy_id: "rulearm/s3_entry_rules/A",
    pilot_id: null, experiment_arm: null, entry_session: null, entry_session_source: null,
    entry_ext_quote: null,
  },
];

const MOCK_PAPER_SLEEVES_ORDERS: PaperBrokerOrder[] = [
  {
    order_id: "sleeves-mock-1", symbol: "SPY", side: "BUY", qty: 3, price: 591.2, status: "filled",
    filled_qty: 3, filled_avg_price: 591.2, created_at: "2026-12-07T14:31:40Z",
    strategy_id: "macd-trend/MACD_TrendFilter", pilot_id: "macd-trend", experiment_arm: null, order_kind: null,
    session: "regular", session_source: "order_time", ext_quote: null,
  },
  {
    order_id: "sleeves-mock-2", symbol: "XLE", side: "BUY", qty: 5, price: 88.4, status: "filled",
    filled_qty: 5, filled_avg_price: 88.4, created_at: "2026-12-07T14:32:10Z",
    strategy_id: "rulearm/s3_entry_rules/A", pilot_id: null, experiment_arm: null, order_kind: null,
    session: "regular", session_source: "order_time", ext_quote: null,
  },
];

const MOCK_PAPER_SLEEVES_CLOSED: PaperBrokerClosedTrade[] = [
  {
    trade_id: 9101, strategy_id: "module/multifactor", pilot_id: null, experiment_arm: null,
    symbol: "HD", side: "BUY", qty: 1, entry_ts: "2026-12-07T14:33:00Z", entry_price: 402.1,
    exit_ts: "2026-12-09T14:33:00Z", exit_price: null, commission: 0.01, realized_pnl: null,
    realized_pnl_pct: null, holding_period_days: 2, close_reason: "module_rank_exit", exit_context_json: null,
    leg_group_id: null, entry_session: "regular", entry_session_source: "entry_order", entry_ext_quote: null,
    exit_session: "regular", exit_session_source: "exit_context", exit_ext_quote: null,
    // M1 blinding applies on this ledger too (pilots/paper_broker.py::blind_m1_closed_trades).
    outcome_withheld: "M1 is collecting: module-sleeve outcomes after 2026-11-27 are withheld until its read freezes",
  },
];

const MOCK_SLEEVES_UNREADABLE =
  "sleeves ledger unavailable: the main database is not a SQLite file; set PAPER_SLEEVES_DATABASE_URL to a separate database";

/** Cash and equity follow from the fixture rows (an unpriced position counts at cost, as the store does). */
function mockSleevesTotals(): { cash: number; equity: number } {
  const cost = MOCK_PAPER_SLEEVES_POSITIONS.reduce((a, p) => a + p.qty * p.avg_cost, 0);
  const cash = MOCK_SLEEVES_STARTING_CASH - cost;
  const equity = cash + MOCK_PAPER_SLEEVES_POSITIONS.reduce((a, p) => a + (p.market_value ?? p.qty * p.avg_cost), 0);
  return { cash, equity };
}

function mockPaperSleevesAccount(): PaperBrokerAccount {
  const state = mockPaperSleeves.current;
  if (state !== "running") {
    return {
      equity: null, cash: null, buying_power: null, unpriced_symbols: null,
      error: state === "not_created" ? "paper-sleeves ledger not created yet (or could not be opened)" : MOCK_SLEEVES_UNREADABLE,
      ...MOCK_SLEEVES_CONFIG,
      entries_moved: state === "not_created" ? false : null,
      switched_at_utc: null,
    };
  }
  const { cash, equity } = mockSleevesTotals();
  return {
    equity, cash, buying_power: cash, error: null, ...MOCK_SLEEVES_CONFIG,
    unpriced_symbols: MOCK_PAPER_SLEEVES_POSITIONS.filter((p) => p.market_value == null).map((p) => p.symbol),
    entries_moved: true, switched_at_utc: "2026-12-07T14:31:05+00:00",
  };
}

function mockPaperSleevesRows<T>(what: string, rows: T[]): T[] {
  const state = mockPaperSleeves.current;
  if (state === "not_created") throw new ApiError(`paper ${what} unavailable: paper-sleeves ledger not created yet (or could not be opened)`, 503);
  if (state === "unavailable") throw new ApiError(`paper ${what} unavailable: ${MOCK_SLEEVES_UNREADABLE}`, 503);
  return structuredClone(rows);
}

/** What mockApi.getPaperBrokerSession serves; tests flip it (e.g. `mockPaperSession.current = MOCK_PAPER_SESSION_CLOSED`). */
export const mockPaperSession: { current: PaperSessionStatus } = { current: MOCK_PAPER_SESSION_PRE };

// The mock's own ledger state is always numeric; getPaperBrokerAccount serves
// it as the PaperBrokerAccount contract (unpriced_symbols / error added).
type MockPaperAccountState = { equity: number; cash: number; buying_power: number };
let paperAccount: MockPaperAccountState = { equity: 0, cash: 0, buying_power: 0 };
// Distinguishes "never seeded" from "legitimately drained to zero by
// trading" -- the account's cash/equity values alone can't tell those apart,
// since both are genuinely 0 in the drained case.
let paperAccountInitialized = false;

function ensureMockPaperAccountSeeded(): void {
  if (!paperAccountInitialized) {
    paperAccount = { equity: 1000000, cash: 1000000, buying_power: 1000000 };
    paperAccountInitialized = true;
  }
}
/**
 * Paper portfolio workbench fixtures (GET /pilots/paper-broker/portfolio,
 * /pilots/paper-broker/positions/{symbol}/detail). A 20-position slice of the live
 * paper book on 2026-11-25, with honest branches: one module position is unpriced
 * (null mark, excluded from P&L sums and counted in unpriced_positions), ABR has no
 * entry time, and the macd-trend SPY leg is a SHORT (negative market value).
 */
export const MOCK_PAPER_PORTFOLIO: import("./types").PaperPortfolioResponse = {
 "generated_at": "2026-11-25T15:00:00+00:00",
 "error": null,
 "account": {
  "equity": 1004624.19,
  "cash": 978337.96,
  "long_value": 9974.57,
  "short_value": -1992.32,
  "gross_exposure": 11966.89,
  "net_exposure": 7982.25,
  "gross_pct": 0.011912,
  "net_pct": 0.007946
 },
 "unrealized_pl": -391.8,
 "unpriced_positions": 1,
 "positions": [
  {
   "symbol": "MFIN",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 24.950032,
   "avg_cost": 9.705,
   "current_price": 9.69,
   "market_value": 241.77,
   "unrealized_pl": -0.37,
   "unrealized_pl_pct": -0.00155,
   "pct_of_equity": 0.000241,
   "entry_ts": "2026-11-17T15:00:00+00:00",
   "holding_days": 8.0,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  },
  {
   "symbol": "WTM",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 0.108726,
   "avg_cost": 2213.084,
   "current_price": 2210.6,
   "market_value": 240.35,
   "unrealized_pl": -0.27,
   "unrealized_pl_pct": -0.00112,
   "pct_of_equity": 0.000239,
   "entry_ts": "2026-11-18T15:01:00+00:00",
   "holding_days": 7.0,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  },
  {
   "symbol": "AM",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 24.82492,
   "avg_cost": 19.77,
   "current_price": 20.1,
   "market_value": 498.98,
   "unrealized_pl": 8.19,
   "unrealized_pl_pct": 0.01669,
   "pct_of_equity": 0.000497,
   "entry_ts": "2026-11-19T15:02:00+00:00",
   "holding_days": 6.0,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  },
  {
   "symbol": "CRAI",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 1.737655,
   "avg_cost": 228.9399,
   "current_price": 224.42,
   "market_value": 389.96,
   "unrealized_pl": -7.85,
   "unrealized_pl_pct": -0.01974,
   "pct_of_equity": 0.000388,
   "entry_ts": "2026-11-20T15:03:00+00:00",
   "holding_days": 5.0,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  },
  {
   "symbol": "NXST",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 1.916984,
   "avg_cost": 205.8178,
   "current_price": 205.13,
   "market_value": 393.23,
   "unrealized_pl": -1.32,
   "unrealized_pl_pct": -0.00334,
   "pct_of_equity": 0.000391,
   "entry_ts": "2026-11-21T15:04:00+00:00",
   "holding_days": 4.0,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null
  },
  {
   "symbol": "STX",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 0.740182,
   "avg_cost": 482.0,
   "current_price": 482.48,
   "market_value": 357.12,
   "unrealized_pl": 0.36,
   "unrealized_pl_pct": 0.001,
   "pct_of_equity": 0.000355,
   "entry_ts": "2026-11-22T15:05:00+00:00",
   "holding_days": 3.0,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null
  },
  {
   "symbol": "FIX",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 0.332291,
   "avg_cost": 1106.61,
   "current_price": 1096.56,
   "market_value": 364.38,
   "unrealized_pl": -3.34,
   "unrealized_pl_pct": -0.00908,
   "pct_of_equity": 0.000363,
   "entry_ts": "2026-11-23T13:15:00+00:00",
   "holding_days": 2.07,
   "entry_session": "pre",
   "entry_session_source": "entry_snapshot",
   "entry_ext_quote": {
    "bid": 187.42,
    "ask": 187.61,
    "bid_size": 400,
    "ask_size": 300,
    "quote_ts": "2026-11-23T13:14:52+00:00",
    "quote_age_s": 8.0,
    "spread_bps": 10.13,
    "limit_price": 187.8,
    "fill_side": "ask",
    "qty_over_touch_size": 0.004
   }
  },
  {
   "symbol": "PBF",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 6.479865,
   "avg_cost": 58.13,
   "current_price": 57.81,
   "market_value": 374.6,
   "unrealized_pl": -2.07,
   "unrealized_pl_pct": -0.0055,
   "pct_of_equity": 0.000373,
   "entry_ts": "2026-11-17T15:07:00+00:00",
   "holding_days": 8.0,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  },
  {
   "symbol": "PK",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 24.143543,
   "avg_cost": 15.94,
   "current_price": 16.02,
   "market_value": 386.78,
   "unrealized_pl": 1.93,
   "unrealized_pl_pct": 0.00502,
   "pct_of_equity": 0.000385,
   "entry_ts": "2026-11-18T15:08:00+00:00",
   "holding_days": 6.99,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  },
  {
   "symbol": "WMT",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 2.971523,
   "avg_cost": 132.37,
   "current_price": 132.31,
   "market_value": 393.16,
   "unrealized_pl": -0.18,
   "unrealized_pl_pct": -0.00045,
   "pct_of_equity": 0.000391,
   "entry_ts": "2026-11-19T15:09:00+00:00",
   "holding_days": 5.99,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  },
  {
   "symbol": "ABR",
   "strategy_id": "Manual Trade",
   "owner_kind": "manual",
   "owner_label": "Manual Trade",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 95.2381,
   "avg_cost": 5.25,
   "current_price": 1.1,
   "market_value": 104.76,
   "unrealized_pl": -395.24,
   "unrealized_pl_pct": -0.79048,
   "pct_of_equity": 0.000104,
   "entry_ts": null,
   "holding_days": null,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null
  },
  {
   "symbol": "GOOG",
   "strategy_id": "Manual Trade",
   "owner_kind": "manual",
   "owner_label": "Manual Trade",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 12.0,
   "avg_cost": 276.58,
   "current_price": 276.58,
   "market_value": 3318.96,
   "unrealized_pl": 0.0,
   "unrealized_pl_pct": 0.0,
   "pct_of_equity": 0.003304,
   "entry_ts": "2026-11-21T15:01:00+00:00",
   "holding_days": 4.0,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null
  },
  {
   "symbol": "SPY",
   "strategy_id": "macd-trend/MACD_LongShort",
   "owner_kind": "pilot",
   "owner_label": "macd-trend/MACD_LongShort",
   "counts_toward_track_record": false,
   "side": "short",
   "qty": -2.77181,
   "avg_cost": 721.55,
   "current_price": 718.78,
   "market_value": -1992.32,
   "unrealized_pl": 7.68,
   "unrealized_pl_pct": -0.00384,
   "pct_of_equity": 0.001983,
   "entry_ts": "2026-11-22T15:02:00+00:00",
   "holding_days": 3.0,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null
  },
  {
   "symbol": "SPY",
   "strategy_id": "rsi-reversal/RSI14_OversoldLong",
   "owner_kind": "pilot",
   "owner_label": "rsi-reversal/RSI14_OversoldLong",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 2.77181,
   "avg_cost": 721.55,
   "current_price": 718.78,
   "market_value": 1992.32,
   "unrealized_pl": -7.68,
   "unrealized_pl_pct": -0.00384,
   "pct_of_equity": 0.001983,
   "entry_ts": "2026-11-23T15:03:00+00:00",
   "holding_days": 2.0,
   "entry_session": "regular",
   "entry_session_source": "entry_snapshot",
   "entry_ext_quote": null
  },
  {
   "symbol": "AGNC",
   "strategy_id": "module/control_random",
   "owner_kind": "module",
   "owner_label": "control_random",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 37.593984,
   "avg_cost": 7.98,
   "current_price": null,
   "market_value": null,
   "unrealized_pl": null,
   "unrealized_pl_pct": null,
   "pct_of_equity": null,
   "entry_ts": "2026-11-17T15:04:00+00:00",
   "holding_days": 8.0,
   "entry_session": "regular",
   "entry_session_source": "entry_snapshot",
   "entry_ext_quote": null
  },
  {
   "symbol": "STX",
   "strategy_id": "module/cross_sectional_momentum",
   "owner_kind": "module",
   "owner_label": "cross_sectional_momentum",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 0.624167,
   "avg_cost": 480.12,
   "current_price": 482.48,
   "market_value": 301.15,
   "unrealized_pl": 1.47,
   "unrealized_pl_pct": 0.00492,
   "pct_of_equity": 0.0003,
   "entry_ts": "2026-11-18T15:05:00+00:00",
   "holding_days": 7.0,
   "entry_session": "regular",
   "entry_session_source": "entry_snapshot",
   "entry_ext_quote": null
  },
  {
   "symbol": "DIV",
   "strategy_id": "module/multifactor",
   "owner_kind": "module",
   "owner_label": "multifactor",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 16.255757,
   "avg_cost": 18.455,
   "current_price": 18.5,
   "market_value": 300.73,
   "unrealized_pl": 0.73,
   "unrealized_pl_pct": 0.00244,
   "pct_of_equity": 0.000299,
   "entry_ts": "2026-11-19T15:06:00+00:00",
   "holding_days": 6.0,
   "entry_session": "regular",
   "entry_session_source": "entry_snapshot",
   "entry_ext_quote": null
  },
  {
   "symbol": "IDXX",
   "strategy_id": "module/news_catalyst",
   "owner_kind": "module",
   "owner_label": "news_catalyst",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 0.430018,
   "avg_cost": 697.6447,
   "current_price": 712.08,
   "market_value": 306.21,
   "unrealized_pl": 6.21,
   "unrealized_pl_pct": 0.02069,
   "pct_of_equity": 0.000305,
   "entry_ts": "2026-11-20T22:10:00+00:00",
   "holding_days": 4.7,
   "entry_session": "post",
   "entry_session_source": "entry_snapshot",
   "entry_ext_quote": {
    "bid": 712.1,
    "ask": 714.95,
    "bid_size": null,
    "ask_size": 40,
    "quote_ts": "2026-11-20T22:09:31+00:00",
    "quote_age_s": 29.0,
    "spread_bps": null,
    "limit_price": 715.66,
    "fill_side": "ask",
    "qty_over_touch_size": null
   }
  },
  {
   "symbol": "CBOE",
   "strategy_id": "rulearm/s3_entry_rules/C",
   "owner_kind": "rulearm",
   "owner_label": "s3_entry_rules/C",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 0.013912,
   "avg_cost": 365.62,
   "current_price": 362.52,
   "market_value": 5.04,
   "unrealized_pl": -0.04,
   "unrealized_pl_pct": -0.00848,
   "pct_of_equity": 5e-06,
   "entry_ts": "2026-11-21T15:08:00+00:00",
   "holding_days": 3.99,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null
  },
  {
   "symbol": "RNR",
   "strategy_id": "rulearm/s3_entry_rules/C",
   "owner_kind": "rulearm",
   "owner_label": "s3_entry_rules/C",
   "counts_toward_track_record": false,
   "side": "long",
   "qty": 0.014796,
   "avg_cost": 343.76,
   "current_price": 342.98,
   "market_value": 5.07,
   "unrealized_pl": -0.01,
   "unrealized_pl_pct": -0.00227,
   "pct_of_equity": 5e-06,
   "entry_ts": "2026-11-22T15:09:00+00:00",
   "holding_days": 2.99,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null
  }
 ],
 "owners": [
  {
   "owner_kind": "main_pipeline",
   "label": "Main pipeline",
   "counts_toward_track_record": true,
   "positions": 10,
   "strategies": 1,
   "long_value": 3640.33,
   "short_value": 0,
   "net_value": 3640.33,
   "pct_of_equity": 0.003624,
   "unrealized_pl": -4.92,
   "unpriced_positions": 0
  },
  {
   "owner_kind": "pilot",
   "label": "Pilot sleeves",
   "counts_toward_track_record": false,
   "positions": 2,
   "strategies": 2,
   "long_value": 1992.32,
   "short_value": -1992.32,
   "net_value": 0.0,
   "pct_of_equity": 0.003966,
   "unrealized_pl": 0.0,
   "unpriced_positions": 0
  },
  {
   "owner_kind": "module",
   "label": "Module sleeves",
   "counts_toward_track_record": false,
   "positions": 4,
   "strategies": 4,
   "long_value": 908.09,
   "short_value": 0,
   "net_value": 908.09,
   "pct_of_equity": 0.000904,
   "unrealized_pl": 8.41,
   "unpriced_positions": 1
  },
  {
   "owner_kind": "rulearm",
   "label": "Rule-arm sleeves",
   "counts_toward_track_record": false,
   "positions": 2,
   "strategies": 1,
   "long_value": 10.11,
   "short_value": 0,
   "net_value": 10.11,
   "pct_of_equity": 1e-05,
   "unrealized_pl": -0.05,
   "unpriced_positions": 0
  },
  {
   "owner_kind": "manual",
   "label": "Manual trades",
   "counts_toward_track_record": false,
   "positions": 2,
   "strategies": 1,
   "long_value": 3423.72,
   "short_value": 0,
   "net_value": 3423.72,
   "pct_of_equity": 0.003408,
   "unrealized_pl": -395.24,
   "unpriced_positions": 0
  }
 ],
 "contributors": [
  {
   "symbol": "AM",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "unrealized_pl": 8.19,
   "unrealized_pl_pct": 0.01669
  },
  {
   "symbol": "SPY",
   "strategy_id": "macd-trend/MACD_LongShort",
   "owner_kind": "pilot",
   "unrealized_pl": 7.68,
   "unrealized_pl_pct": -0.00384
  },
  {
   "symbol": "IDXX",
   "strategy_id": "module/news_catalyst",
   "owner_kind": "module",
   "unrealized_pl": 6.21,
   "unrealized_pl_pct": 0.02069
  },
  {
   "symbol": "PK",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "unrealized_pl": 1.93,
   "unrealized_pl_pct": 0.00502
  },
  {
   "symbol": "STX",
   "strategy_id": "module/cross_sectional_momentum",
   "owner_kind": "module",
   "unrealized_pl": 1.47,
   "unrealized_pl_pct": 0.00492
  }
 ],
 "detractors": [
  {
   "symbol": "ABR",
   "strategy_id": "Manual Trade",
   "owner_kind": "manual",
   "unrealized_pl": -395.24,
   "unrealized_pl_pct": -0.79048
  },
  {
   "symbol": "CRAI",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "unrealized_pl": -7.85,
   "unrealized_pl_pct": -0.01974
  },
  {
   "symbol": "SPY",
   "strategy_id": "rsi-reversal/RSI14_OversoldLong",
   "owner_kind": "pilot",
   "unrealized_pl": -7.68,
   "unrealized_pl_pct": -0.00384
  },
  {
   "symbol": "FIX",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "unrealized_pl": -3.34,
   "unrealized_pl_pct": -0.00908
  },
  {
   "symbol": "PBF",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "unrealized_pl": -2.07,
   "unrealized_pl_pct": -0.0055
  }
 ],
 "concentration": {
  "largest": {
   "symbol": "GOOG",
   "strategy_id": "Manual Trade",
   "market_value": 3318.96,
   "pct_of_equity": 0.003304
  },
  "top5_pct": 0.008158,
  "multi_owner_symbols": [
   {
    "symbol": "STX",
    "strategy_ids": [
     "main_pipeline",
     "module/cross_sectional_momentum"
    ],
    "net_value": 658.27
   },
   {
    "symbol": "SPY",
    "strategy_ids": [
     "macd-trend/MACD_LongShort",
     "rsi-reversal/RSI14_OversoldLong"
    ],
    "net_value": 0.0
   }
  ]
 },
 "realized": {
  "trades": 33,
  "realized_pnl": -5308.19,
  "wins": 10,
  "losses": 23,
  "win_rate": 0.303,
  "by_close_reason": [
   {
    "close_reason": "signal_risk_reduce",
    "trades": 26,
    "realized_pnl": -2909.21
   },
   {
    "close_reason": "stop_atr",
    "trades": 4,
    "realized_pnl": -2397.69
   },
   {
    "close_reason": "flatten",
    "trades": 3,
    "realized_pnl": -1.3
   }
  ],
  "main_pipeline": {
   "trades": 32,
   "realized_pnl": -5307.19,
   "win_rate": 0.3125
  }
 },
 "track_record": {
  "closed": 31,
  "target": 50,
  "reason": null
 }
};

// From the paper-sleeves switch the live portfolio lists BOTH ledgers' legs, each tagged `ledger`
// (pilots/paper_portfolio.py::compute_portfolio); account/owners/concentration stay main-only.
for (const p of MOCK_PAPER_PORTFOLIO.positions) p.ledger = "main";

type _Leg = import("./types").PaperPortfolioPosition;
type _LedgerBlock = import("./types").PaperPortfolioLedgerBlock;

/** pilots/paper_portfolio.py::_ledger_block, over the fixture's own rows. */
function mockLedgerBlock(rows: _Leg[], equity: number | null, cash: number | null,
                         available = true, reason: string | null = null): _LedgerBlock {
  const long_value = rows.reduce((a, r) => a + (r.market_value != null && r.market_value > 0 ? r.market_value : 0), 0);
  const short_value = rows.reduce((a, r) => a + (r.market_value != null && r.market_value < 0 ? r.market_value : 0), 0);
  const gross = long_value - short_value;
  const net = long_value + short_value;
  const pct = (v: number) => (equity != null && Math.abs(equity) >= 1e-12 ? v / equity : null);
  return { available, reason, equity, cash, long_value, short_value, gross_exposure: gross, net_exposure: net,
           gross_pct: pct(gross), net_pct: pct(net), positions: rows.length,
           unpriced_positions: rows.filter((r) => r.market_value == null).length };
}

const _OWNER_KIND: Record<string, import("./types").PaperOwnerKind> = { module: "module", rulearm: "rulearm" };

/** The sleeves ledger's legs as portfolio rows: weights are against the SLEEVES ledger's equity. */
function mockSleevesPortfolioRows(): _Leg[] {
  const { equity } = mockSleevesTotals();
  return MOCK_PAPER_SLEEVES_POSITIONS.map((p) => {
    const sid = p.strategy_id ?? "untagged";
    const prefix = sid.split("/")[0];
    return {
      symbol: p.symbol, strategy_id: p.strategy_id, owner_kind: _OWNER_KIND[prefix] ?? "pilot",
      owner_label: prefix === "module" ? sid.slice("module/".length) : prefix === "rulearm" ? sid.slice("rulearm/".length) : sid,
      counts_toward_track_record: false, side: p.qty < 0 ? "short" : "long", qty: p.qty, avg_cost: p.avg_cost,
      current_price: p.current_price, market_value: p.market_value, unrealized_pl: p.unrealized_pl,
      unrealized_pl_pct: p.unrealized_pl_pct,
      pct_of_equity: p.market_value == null ? null : Math.abs(p.market_value) / equity,
      entry_ts: p.symbol === "XLE" ? "2026-12-07T14:32:10+00:00" : "2026-12-07T14:31:40+00:00", holding_days: 2.0,
      entry_session: p.entry_session, entry_session_source: p.entry_session_source, entry_ext_quote: p.entry_ext_quote,
      ledger: "sleeves",
    };
  });
}

const _MAIN_ROWS = MOCK_PAPER_PORTFOLIO.positions.slice();
const _MAIN_BLOCK = mockLedgerBlock(_MAIN_ROWS, MOCK_PAPER_PORTFOLIO.account!.equity, MOCK_PAPER_PORTFOLIO.account!.cash);

/** The portfolio for a sleeves-ledger state: running = both ledgers' legs; otherwise main legs only,
 *  with an unavailable `ledgers.sleeves` block (never a silent zero). */
export function mockPaperPortfolioFor(state: MockPaperSleevesState): import("./types").PaperPortfolioResponse {
  if (state === "running") {
    const rows = mockSleevesPortfolioRows();
    const { cash, equity } = mockSleevesTotals();
    return { ...MOCK_PAPER_PORTFOLIO, positions: [..._MAIN_ROWS, ...rows],
             ledgers: { main: _MAIN_BLOCK, sleeves: mockLedgerBlock(rows, equity, cash) } };
  }
  const reason = state === "not_created" ? "paper-sleeves ledger not created yet"
    : `paper-sleeves ledger unreadable: SleevesLedgerUnreadable: paper-sleeves ledger unreadable after the switch: ${MOCK_SLEEVES_UNREADABLE}`;
  return { ...MOCK_PAPER_PORTFOLIO, positions: [..._MAIN_ROWS],
           ledgers: { main: _MAIN_BLOCK, sleeves: mockLedgerBlock([], null, null, false, reason) } };
}

// The default (post-switch, mixed-ledger) shape is what MOCK_PAPER_PORTFOLIO holds from here on.
Object.assign(MOCK_PAPER_PORTFOLIO, mockPaperPortfolioFor("running"));

/** GET /pilots/paper-broker/risk. Credit is the honest unavailable branch (no HYG bars yet). */
export const MOCK_PAPER_BOOK_RISK: import("./types").PaperBookRiskResponse = {
  generated_at: "2026-11-25T15:00:00+00:00", error: null, positions: 12, unpriced_positions: 0,
  gross_value: 6120.4, pct_of_equity: 0.0061,
  sectors: [
    { sector: "Financial Services", positions: 5, net_value: 2754.2, share: 0.45 },
    { sector: "Real Estate", positions: 3, net_value: 1407.7, share: 0.23 },
    { sector: "Energy", positions: 2, net_value: 1101.7, share: 0.18 },
    { sector: "Unknown", positions: 2, net_value: 856.8, share: 0.14 },
  ],
  sensitivities: [
    { key: "stocks", label: "Stock market (SPY)", beta: 0.94, std_error: 0.08, usd_per_1pct_fall: -57.53, clear: true, reason: null },
    { key: "rates", label: "Treasury prices (IEF)", beta: 0.21, std_error: 0.19, usd_per_1pct_fall: -12.85, clear: false, reason: null },
    { key: "credit", label: "Credit (HYG minus IEF)", beta: null, std_error: null, usd_per_1pct_fall: null, clear: null, reason: "no HYG or IEF bars" },
  ],
  r_squared: 0.58, sessions: 120, window_sessions: 120, covered_share: 0.97, independent_bets: 3.4,
  groups: [{ symbols: ["ABR", "MFIN", "RITM", "TWO"], share: 0.38, avg_correlation: 0.71 }],
  reason: null,
  correlation_limit: {
    limit: 0.85, lookback_days: 60, entries: 41, checked: 39, would_block: 4, active: false, reason: null,
    examples: [{ symbol: "TWO", held: "RITM", correlation: 0.88, entry_ts: "2026-11-20T15:02:00+00:00" }],
  },
};

export const MOCK_PAPER_POSITION_DETAIL: import("./types").PaperPositionDetailResponse = {
 "generated_at": "2026-11-25T15:00:00+00:00",
 "symbol": "MFIN",
 "error": null,
 "legs": [
  {
   "symbol": "MFIN",
   "strategy_id": "main_pipeline",
   "owner_kind": "main_pipeline",
   "owner_label": "main_pipeline",
   "counts_toward_track_record": true,
   "side": "long",
   "qty": 24.950032,
   "avg_cost": 9.705,
   "current_price": 9.69,
   "market_value": 241.77,
   "unrealized_pl": -0.37,
   "unrealized_pl_pct": -0.00155,
   "pct_of_equity": 0.000241,
   "entry_ts": "2026-11-17T15:00:00+00:00",
   "holding_days": 8.0,
   "stop": {
    "level": 8.9772,
    "distance_pct": 0.0794,
    "multiple": 2.5,
    "atr": 0.2911,
    "atr_source": "entry_snapshot"
   },
   "stop_reason": null,
   "entry_session": "regular",
   "entry_session_source": "entry_order",
   "entry_ext_quote": null
  }
 ],
 "net_qty": 24.950032,
 "net_value": 241.77,
 "sector": "Technology",
 "sector_reason": null,
 "price_history": {
  "points": [
   {
    "date": "2026-10-20",
    "close": 9.67
   },
   {
    "date": "2026-10-21",
    "close": 9.72
   },
   {
    "date": "2026-10-22",
    "close": 9.69
   },
   {
    "date": "2026-10-23",
    "close": 9.74
   },
   {
    "date": "2026-10-26",
    "close": 9.74
   },
   {
    "date": "2026-10-27",
    "close": 9.71
   },
   {
    "date": "2026-10-28",
    "close": 9.67
   },
   {
    "date": "2026-10-29",
    "close": 9.73
   },
   {
    "date": "2026-10-30",
    "close": 9.7
   },
   {
    "date": "2026-11-02",
    "close": 9.69
   },
   {
    "date": "2026-11-03",
    "close": 9.74
   },
   {
    "date": "2026-11-04",
    "close": 9.71
   },
   {
    "date": "2026-11-05",
    "close": 9.68
   },
   {
    "date": "2026-11-06",
    "close": 9.74
   },
   {
    "date": "2026-11-09",
    "close": 9.73
   },
   {
    "date": "2026-11-10",
    "close": 9.7
   },
   {
    "date": "2026-11-11",
    "close": 9.67
   },
   {
    "date": "2026-11-12",
    "close": 9.72
   },
   {
    "date": "2026-11-13",
    "close": 9.69
   },
   {
    "date": "2026-11-16",
    "close": 9.68
   },
   {
    "date": "2026-11-17",
    "close": 9.74
   },
   {
    "date": "2026-11-18",
    "close": 9.71
   },
   {
    "date": "2026-11-19",
    "close": 9.67
   },
   {
    "date": "2026-11-20",
    "close": 9.73
   },
   {
    "date": "2026-11-23",
    "close": 9.72
   },
   {
    "date": "2026-11-24",
    "close": 9.69
   }
  ],
  "source": "historical_store"
 },
 "price_history_reason": null,
 "orders": [
  {
   "order_id": "fef8058be560668a51c6157c294b927821909aa266ed3d61",
   "symbol": "MFIN",
   "side": "BUY",
   "qty": 24.950032,
   "price": 9.705,
   "status": "filled",
   "filled_qty": 24.950032,
   "filled_avg_price": 9.705,
   "created_at": "2026-11-23T19:58:27.348342+00:00",
   "strategy_id": "main_pipeline",
   "pilot_id": null,
   "experiment_arm": null,
   "order_kind": null,
   "session": "regular",
   "session_source": "order_time",
   "ext_quote": null
  },
  {
   "order_id": "c57c92ae9142d517a152bf264ecd8607c876a8743a5f5f78",
   "symbol": "MFIN",
   "side": "SELL",
   "qty": 687.055367,
   "price": 10.0936,
   "status": "filled",
   "filled_qty": 687.055367,
   "filled_avg_price": 10.0936,
   "created_at": "2026-11-06T14:57:37.585392+00:00",
   "strategy_id": "main_pipeline",
   "pilot_id": null,
   "experiment_arm": null,
   "order_kind": null,
   "session": "regular",
   "session_source": "order_time",
   "ext_quote": null
  }
 ],
 "closed_trades": [
  {
   "trade_id": 20,
   "strategy_id": "main_pipeline",
   "pilot_id": null,
   "experiment_arm": null,
   "symbol": "MFIN",
   "side": "BUY",
   "qty": 687.055367,
   "entry_ts": "2026-11-02T14:43:51.166124+00:00",
   "entry_price": 9.86,
   "exit_ts": "2026-11-06T14:57:37.580160+00:00",
   "exit_price": 10.0936,
   "commission": 10.709133434504166,
   "realized_pnl": 149.78700029669648,
   "realized_pnl_pct": 0.02369168356997981,
   "holding_period_days": 4.009564977268518,
   "close_reason": "signal_risk_reduce",
   "leg_group_id": null,
   "entry_session": null,
   "entry_session_source": null,
   "entry_ext_quote": null,
   "exit_session": null,
   "exit_session_source": null,
   "exit_ext_quote": null
  }
 ]
};

/** A symbol not held now: no legs, and an honest reason for the missing history and sector. */
export function mockPaperPositionNotHeld(symbol: string): import("./types").PaperPositionDetailResponse {
  return {
    generated_at: MOCK_PAPER_PORTFOLIO.generated_at,
    symbol,
    error: null,
    legs: [],
    net_qty: 0,
    net_value: null,
    sector: null,
    sector_reason: "no dashboard row for this symbol",
    price_history: null,
    price_history_reason: "no stored bars for this symbol",
    orders: [],
    closed_trades: [],
  };
}

export const MOCK_PAPER_PORTFOLIO_ERROR: import("./types").PaperPortfolioResponse = {
  generated_at: MOCK_PAPER_PORTFOLIO.generated_at,
  error: "paper account unreadable: OperationalError: database is locked",
  account: null,
  unrealized_pl: null,
  unpriced_positions: 0,
  positions: [],
  ledgers: null,
  owners: [],
  contributors: [],
  detractors: [],
  concentration: { largest: null, top5_pct: null, multi_owner_symbols: [] },
  realized: { trades: 0, realized_pnl: null, wins: 0, losses: 0, win_rate: null, by_close_reason: [], main_pipeline: { trades: 0, realized_pnl: null, win_rate: null } },
  track_record: { closed: null, target: null, reason: "paper account unreadable" },
};

let paperPositions: PaperBrokerPosition[] = [];
// Honesty fixture: a REJECTED order (insufficient buying power) has no fill,
// so data/paper_account_store.py::get_full_orders returns price null and
// filled_avg_price null -- the Orders table must render "—", never "$0.00".
let paperOrders: PaperBrokerOrder[] = [
  {
    order_id: "mock_rejected_tsla_1",
    symbol: "TSLA",
    side: "BUY",
    qty: 10000,
    price: null,
    status: "rejected",
    filled_qty: 0,
    filled_avg_price: null,
    created_at: "2026-11-17T15:02:00Z",
    strategy_id: "main_pipeline",
    pilot_id: null,
    experiment_arm: null,
    // order_kind NULL and 10:02 ET on a trading day: regular by the order-time rule.
    order_kind: null,
    session: "regular",
    session_source: "order_time",
    ext_quote: null,
    // A reject never carries a fill context.
    fill: null,
  },
  ...MOCK_EXT_PAPER_ORDERS,
];
let paperClosedTrades: PaperBrokerClosedTrade[] = [...MOCK_EXT_PAPER_CLOSED_TRADES, ...MOCK_RETROSPECTIVE_TRADES.map((t): PaperBrokerClosedTrade => ({
  trade_id: t.trade_id,
  strategy_id: t.strategy_id,
  pilot_id: t.pilot_id,
  experiment_arm: t.experiment_arm ?? null,
  symbol: t.symbol,
  side: (t.side === "SELL" ? "SELL" : "BUY"),
  qty: t.qty,
  entry_ts: t.entry_ts,
  entry_price: t.entry_price,
  exit_ts: t.exit_ts ?? new Date().toISOString(),
  exit_price: t.exit_price,
  commission: t.commission,
  realized_pnl: t.realized_pnl,
  realized_pnl_pct: t.realized_pnl_pct,
  holding_period_days: t.holding_period_days,
  close_reason: t.close_reason,
  exit_context_json: t.exit_context ? JSON.stringify(t.exit_context) : null,
  leg_group_id: null,
  // Legacy rows (before the session tags): entry and exit session unknown.
  ...MOCK_UNKNOWN_SESSIONS,
  // M1 blinding (redact_trade_rows): a withheld module-sleeve trip carries the reason; its
  // outcome fields (exit price, P&L, return, exit quote and context) are already null.
  ...(t.outcome_withheld ? { outcome_withheld: t.outcome_withheld } : {}),
}))];
let paperClosedTradeIdSeq = 105;

/**
 * Records a synthetic realized-PnL row when a mock position fully closes,
 * mirroring the real backend's paper_closed_trades write path
 * (data/paper_account_store.py::_record_closed_trade). `side` is the
 * POSITION's own opening side ("BUY" for a long, "SELL" for a short) --
 * not the closing fill's side -- matching get_full_closed_trades' contract.
 * `qty` is the closed quantity (always positive).
 */
function pushMockClosedTrade(params: {
  symbol: string;
  side: "BUY" | "SELL";
  qty: number;
  entryPrice: number;
  exitPrice: number;
  commission?: number;
  closeReason?: string;
}) {
  const { symbol, side, qty, entryPrice, exitPrice, commission = 0, closeReason = "flatten" } = params;
  const grossPnl = side === "BUY" ? (exitPrice - entryPrice) * qty : (entryPrice - exitPrice) * qty;
  const realizedPnlPct =
    entryPrice > 1e-12
      ? side === "BUY"
        ? exitPrice / entryPrice - 1
        : entryPrice / exitPrice - 1
      : null; // CONSTRAINT #4: never fabricate 0 on a degenerate entry price
  const now = new Date().toISOString();
  paperClosedTradeIdSeq += 1;
  paperClosedTrades.unshift({
    trade_id: paperClosedTradeIdSeq,
    strategy_id: null,
    pilot_id: null,
    experiment_arm: null,
    symbol,
    side,
    qty,
    entry_ts: now,
    entry_price: entryPrice,
    exit_ts: now,
    exit_price: exitPrice,
    commission,
    realized_pnl: grossPnl - commission,
    realized_pnl_pct: realizedPnlPct,
    holding_period_days: 0,
    close_reason: closeReason,
    exit_context_json: null, // manual Quick Trade close: no exit context (live parity)
    leg_group_id: null,
    // No snapshot tag and no exit context on a manual close: both sides unknown.
    ...MOCK_UNKNOWN_SESSIONS,
  });
}

/**
 * Deterministic per-symbol mock spot price -- same seed formula as
 * `getDataQuotes` below, so a market-order fill (no `limit_price` supplied)
 * uses a price consistent with what the rest of the mock surface would quote
 * for that symbol, instead of a flat fallback unrelated to the symbol.
 */
function mockStockQuotePrice(symbol: string): number {
  const sym = symbol.trim().toUpperCase();
  const rng = seeded(sym.charCodeAt(0) * 31 + sym.length * 7);
  const base = 40 + (sym.charCodeAt(sym.length - 1) % 40) * 5;
  return +(base + rng() * 20).toFixed(2);
}

/**
 * Shared equity paper-fill mutation, used by BOTH `postOptionsOrder`'s
 * `asset_type === "stock"` branch (the options desk's Quick Trade path,
 * pre-dating the equity/options split) and `postPaperEquityOrder` (the new,
 * options-free equity ticket) -- factored out so the two mock paths can't
 * drift apart. Mirrors `pilots/paper_equity_order.py::execute_equity_order`'s
 * fill math exactly: an explicit positive `limitPrice` prices the fill,
 * otherwise a live(-looking) quote; a missing/non-positive resolved price or
 * a SELL with insufficient inventory rejects the order rather than fabricating
 * a fill (CONSTRAINT #4); commission is $0.005/share, $1.00 minimum.
 */
function applyMockStockFill(params: {
  symbol: string;
  side: "BUY" | "SELL";
  quantity?: number;
  dollarAmount?: number;
  limitPrice?: number;
  orderIdPrefix: string;
}): { ok: boolean; order_id: string | null; message: string } {
  ensureMockPaperAccountSeeded();

  const orderSymbol = params.symbol.trim().toUpperCase();
  // Mirrors pilots/paper_equity_order.py: always fill at the quote; a limit
  // is fill-or-reject at that quote and is never itself the fill price.
  const fillPrice = mockStockQuotePrice(orderSymbol);

  if (!fillPrice || fillPrice <= 0) {
    return {
      ok: false,
      order_id: null,
      message: `No live quote available for ${orderSymbol}; order rejected rather than filled at a fabricated price.`,
    };
  }

  if (params.limitPrice && params.limitPrice > 0) {
    const limit = params.limitPrice;
    const marketable = params.side === "BUY" ? fillPrice <= limit : fillPrice >= limit;
    if (!marketable) {
      return {
        ok: false,
        order_id: null,
        message:
          "Limit " + params.side + " at $" + limit.toFixed(2) + " not marketable: " + orderSymbol +
          " quote is $" + fillPrice.toFixed(2) + ". Paper limit orders are fill-or-reject at the live quote.",
      };
    }
  }

  // Mirrors the backend: a zero, negative or missing size is refused, never
  // turned into one share.
  let qty: number;
  if (params.dollarAmount !== undefined) {
    if (!(params.dollarAmount > 0)) {
      return { ok: false, order_id: null, message: "Dollar amount must be greater than zero." };
    }
    qty = +(params.dollarAmount / fillPrice).toFixed(4);
  } else if (params.quantity !== undefined && params.quantity > 0) {
    qty = params.quantity;
  } else {
    return { ok: false, order_id: null, message: "Enter a dollar amount or a share quantity greater than zero." };
  }

  if (qty <= 0) {
    return { ok: false, order_id: null, message: "Calculated share quantity must be greater than zero." };
  }

  const orderSide = params.side;
  const existingPos = paperPositions.find((p) => p.symbol === orderSymbol);

  if (orderSide === "SELL" && (!existingPos || existingPos.qty < qty)) {
    return {
      ok: false,
      order_id: null,
      message: `Order rejected: Insufficient funds or inventory for SELL ${qty} ${orderSymbol}.`,
    };
  }

  const commission = Math.max(1.0, +(qty * 0.005).toFixed(2));
  const totalCost = orderSide === "SELL" ? qty * fillPrice - commission : qty * fillPrice + commission;

  if (orderSide === "BUY" && paperAccount.cash < totalCost) {
    return {
      ok: false,
      order_id: null,
      message: `Insufficient paper funds. Required: $${totalCost.toFixed(2)}, Available: $${paperAccount.cash.toFixed(2)}`,
    };
  }

  if (orderSide === "SELL") {
    const closingAvgCost = existingPos!.avg_cost;
    paperAccount.cash += totalCost;
    existingPos!.qty -= qty;
    existingPos!.market_value = Math.max(0, (existingPos!.market_value || 0) - qty * fillPrice);
    if (existingPos!.qty <= 0) {
      paperPositions = paperPositions.filter((p) => p.symbol !== orderSymbol);
      // Equity positions here are always long (no short-sale path), so the
      // position's own opening side is "BUY".
      pushMockClosedTrade({
        symbol: orderSymbol,
        side: "BUY",
        qty,
        entryPrice: closingAvgCost,
        exitPrice: fillPrice,
        commission,
      });
    }
  } else {
    paperAccount.cash -= totalCost;
    if (existingPos) {
      const prevTotal = existingPos.qty * existingPos.avg_cost;
      existingPos.qty += qty;
      existingPos.avg_cost = (prevTotal + qty * fillPrice) / existingPos.qty;
      existingPos.market_value = (existingPos.market_value || 0) + qty * fillPrice;
    } else {
      paperPositions.push({
        symbol: orderSymbol,
        qty,
        avg_cost: fillPrice,
        current_price: fillPrice,
        market_value: qty * fillPrice,
        unrealized_pl: 0,
        unrealized_pl_pct: 0,
        // Every mock position is marked at its fill price.
        unpriced: false,
        strategy_id: null,
        pilot_id: null,
        experiment_arm: null,
        // A manual Quick Trade writes no session tag; the order-time rule decides.
        ...mockEntryFromOrderTime(new Date().toISOString()),
      });
    }
  }
  paperAccount.buying_power = paperAccount.cash;

  const orderId = `${params.orderIdPrefix}_${Date.now()}`;
  paperOrders.unshift({
    order_id: orderId,
    symbol: orderSymbol,
    side: orderSide,
    qty,
    price: fillPrice,
    status: "filled",
    filled_qty: qty,
    filled_avg_price: fillPrice,
    created_at: new Date().toISOString(),
    strategy_id: null,
    pilot_id: null,
    experiment_arm: null,
    order_kind: null,
    ...mockOrderTimeSession(new Date().toISOString()),
    ext_quote: null,
  });

  return {
    ok: true,
    order_id: orderId,
    message: `Paper stock order filled: ${orderSide} ${qty.toFixed(2)} shares of ${orderSymbol} at $${fillPrice.toFixed(2)} (Total: $${totalCost.toFixed(2)}).`,
  };
}

/**
 * Live-trade proposals awaiting human approve/reject -- the ONE place an
 * operator can act on a real order an MCP tool proposed. Module-level and
 * mutable (matches `paperAccount`/`paperPositions`/`paperOrders` above) so
 * approve/reject mutations in mock mode persist across a reload of the
 * pending list within the same session.
 *
 * Deliberately seeded with a mix of statuses (not just `pending_approval`)
 * so a mock-mode operator can see what a decided/expired/failed proposal
 * honestly looks like -- `getPendingLiveTrades` still only ever surfaces
 * the `pending_approval` rows, matching the real backend's `GET
 * /pilots/execution/pending` contract.
 */
let mockLiveTradeProposals: LiveTradeProposal[] = [
  {
    token: "ltp_8f2a1c",
    symbol: "AAPL",
    side: "BUY",
    qty: 25,
    order_type: "limit",
    limit_price: 228.5,
    strategy_id: "momentum_12_1",
    proposed_at: new Date(Date.now() - 4 * 60_000).toISOString(),
    expires_at: new Date(Date.now() + 26 * 60_000).toISOString(),
    status: "pending_approval",
    approved_at: null,
    approved_by: null,
    broker_order_id: null,
    error_message: null,
  },
  {
    token: "ltp_1d9e77",
    symbol: "MSFT",
    side: "SELL",
    qty: 10,
    order_type: "market",
    limit_price: null,
    strategy_id: "multifactor_lowvol_size",
    proposed_at: new Date(Date.now() - 12 * 60_000).toISOString(),
    expires_at: new Date(Date.now() + 18 * 60_000).toISOString(),
    status: "pending_approval",
    approved_at: null,
    approved_by: null,
    broker_order_id: null,
    error_message: null,
  },
  {
    token: "ltp_5b3f02",
    symbol: "NVDA",
    side: "BUY",
    qty: 5,
    order_type: "limit",
    limit_price: 132.75,
    strategy_id: "cross_sectional_momentum",
    proposed_at: new Date(Date.now() - 3600_000).toISOString(),
    expires_at: new Date(Date.now() - 3300_000).toISOString(),
    status: "expired",
    approved_at: null,
    approved_by: null,
    broker_order_id: null,
    error_message: null,
  },
  {
    token: "ltp_a04c19",
    symbol: "JNJ",
    side: "BUY",
    qty: 15,
    order_type: "limit",
    limit_price: 158.2,
    strategy_id: "garch_vol_target",
    proposed_at: new Date(Date.now() - 7200_000).toISOString(),
    expires_at: new Date(Date.now() - 6600_000).toISOString(),
    status: "executed",
    approved_at: new Date(Date.now() - 7000_000).toISOString(),
    approved_by: "operator",
    broker_order_id: "brk_ord_66211a",
    error_message: null,
  },
  {
    token: "ltp_c78d40",
    symbol: "TSLA",
    side: "SELL",
    qty: 8,
    order_type: "market",
    limit_price: null,
    strategy_id: "rsi2_mean_reversion",
    proposed_at: new Date(Date.now() - 9000_000).toISOString(),
    expires_at: new Date(Date.now() - 8400_000).toISOString(),
    status: "rejected",
    approved_at: new Date(Date.now() - 8900_000).toISOString(),
    approved_by: "operator",
    broker_order_id: null,
    error_message: null,
  },
];

/**
 * Exposed for tests (and any mock-mode operator who wants to see the
 * genuinely-quiet-queue empty state): replace the mock live-trade proposal
 * fixture wholesale. Call with `[]` to reach the honest "no pending
 * proposals" branch `LiveTradeApprovals.tsx` must render, matching the
 * `__resetMockDataUniverse`/`__resetMockRatingOverrides` convention above.
 */
export function __setMockLiveTradeProposals(proposals: LiveTradeProposal[]) {
  mockLiveTradeProposals = proposals;
}

