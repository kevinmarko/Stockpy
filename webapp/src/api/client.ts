/**
 * client.ts — typed API client for api/pilots_api.py.
 *
 * Swapping mock -> live is a ONE-FLAG change: set VITE_USE_MOCK=false (and point
 * VITE_API_BASE_URL / VITE_API_TOKEN at the running FastAPI service). Every screen
 * imports `api` from here and never talks to fetch/mock directly, so the live
 * cutover touches no component code.
 */

import { MOCK_MODE } from "./mockMode";
import { ApiError, ForecastBackfillConflictError, JobConflictError, JobsListResponse } from "./types";
import { readCacheEntry, writeCacheEntryThrottled } from "./offlineCache";
import type { DiagnosticCard, DiagnosticsIndex, ExperimentDetail, ExperimentsSnapshot, LabScoreboardSnapshot, TestingHealth, LastCycle, CorporateActionsResponse, TodayChanges, EntryDecisionsResponse, RuleStudiesResponse, RuleStudyDetailResponse, RuleStudyPromotionsResponse, RuleStudyRollbackResult, ForwardTestSnapshot, PaperOutcomesSnapshot, StrategyReportCardSnapshot,
  ExplainTickerResponse,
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
  AiChartResponse,
  AiCommentaryResponse,
  AiModelsResponse,
  AiResearchResponse,
  AlertsFeed,
  AutomationSchedule,
  AutomationStatus,
  BrinsonFachlerResult,
  BrinsonFachlerRow,
  BrokerageConnectRequest,
  BrokerageDisconnectResult,
  BrokerageLoginCancelResult,
  BrokerageLoginJob,
  BrokerageRefreshResult,
  BrokerageStatus,
  AdviceScorecard,
  CalibrationSummary,
  ControlStatus,
  CronStatus,
  DecisionCreateRequest,
  DecisionCreateResult,
  DecisionEntry,
  EdgeByStrategy,
  ForecastSkill,
  ForecastBackfillSummary,
  ForecastBackfillJob,
  IntervalUpdateResult,
  ExecutionModeUpdateRequest,
  ExecutionModeUpdateResult,
  ExecutionQueueParams,
  JobRecord,
  KillSwitchActionResult,
  LiveTradeProposal,
  LlmSettingUpdateResult,
  LlmStatus,
  LogAggregation,
  MacroGateUpdateResult,
  ModelRow,
  ObservabilitySummary,
  PerfRange,
  PerformanceResponse,
  PilotDetail,
  PilotTrade,
  PilotSimulationRequest,
  PilotSimulationResult,
  PilotSummary,
  Holding,
  Portfolio,
  PortfolioAttribution,
  RadarFeedResponse,
  RealizedPerformance,
  RollingBeta,
  RunRecord,
  TradeHistoryPage,
  SectorSelectionView,
  StrategyMatrix,
  DynamicWeights,
  StrategyHealthRow,
  GravityAuditStatus,
  StrategyModulesUpdate,
  StrategyModulesUpdateResult,
  ValidationTrendSnapshot,
  SentimentDynamics,
  SentimentHistory,
  TunablesResponse,
  TunablesUpdateResult,
  SettingsReferenceResponse,
  SettingsConfirmMap,
  SymbolDetail,
  SymbolCompareResponse,
  UniverseResponse,
  SymbolSearchResponse,
  ScreenerFilters,
  ScreenerResultsResponse,
  ScreenerFilterOptions,
  SymbolBackfillResult,
  SyncReportResponse,
  TrendsSviResponse,
  TrendsTermsResponse,
  SymbolReincludeResult,
  RecommendationsResponse,
  RestartDaemonResult,
  RlhfSummary,
  RlhfReviewSubmitRequest,
  RlhfReviewSubmitResult,
  RlhfSftExportResult,
  UniverseListResponse,
  Thresholds,
  TriggerRunResult,
  Bar,
  Fundamentals,
  MacroHistorySeries,
  MacroSnapshot,
  QuotesResponse,
  SignalBreakdown,
  SignalImportance,
  ForecastsView,
  ForecastSummary,
  CommandManifest,
  ExecutionQueue,
  ScanConfigRequest,
  ScanConfigResult,
  WatchResult,
  EquityCurveResponse,
  AiDisagreementsResponse,
  ReportManifest,
  ReportContent,
  DeadLetterQueue,
  DeadLetterRetryResult,
  PromptListResponse,
  PromptBody,
  PromptPinRequest,
  PromptPinResult,
  DataSyncResult,
  ProviderStatus,
  MacroSentimentResponse,
  OrderBookLadderResponse,
  PaperBrokerAccount,
  PaperLedger,
  PaperBrokerPosition,
  PaperBrokerOrder,
  PaperBrokerClosedTrade,
  PaperBrokerResetResult,

  EquityOrderRequest,
  EquityOrderResult,
  DigestPayload,
} from "./types";

import { getEffectiveToken } from "../auth/apiToken";
import { config } from "../config/env";

// All five settings below are resolved and VALIDATED once in config/env.ts
// (trailing slashes stripped, protocol/query/fragment checked, and an
// empty-but-present value resolved to the documented default rather than to
// "" — which used to silently turn every fetch into a relative same-origin
// request). This module just reads the already-clean values.
const BASE_URL = config.apiBaseUrl;
// The Phase-4 data/metrics engines are SEPARATE FastAPI processes on their own
// ports (data_api :8603, metrics_api :8604) — they cannot be mounted into the
// Pilots API (its AST guard forbids the heavy-engine imports they require). So
// the client routes by path prefix to the right origin; each falls back to the
// Pilots base's host if unset (i.e. a single-origin reverse-proxy deployment
// where one host proxies /data/* and /metrics/* works with zero extra config).
const DATA_BASE_URL = config.dataApiBaseUrl;
const METRICS_BASE_URL = config.metricsApiBaseUrl;
// The Control API (orchestrator daemon: live status + stage-scoped run
// triggers) is ALSO a separate origin (:8601), not part of the Pilots API. The
// Pipeline Dashboard's /status, /run, /run/{id}/status and /pipeline/* calls
// must route here, or they 404 against the Pilots base in live mode. Falls back
// to the Pilots host if unset (single-origin reverse-proxy deployment).
const CONTROL_BASE_URL = config.controlApiBaseUrl;
// Resolved once at module load. On a non-loopback origin with nothing in
// sessionStorage yet, this is "" and every request goes out unauthenticated
// -- by design: <TokenGate> (rendered before the rest of the app on a
// non-loopback origin) stores a token then reloads the page, so this module
// re-evaluates fresh with the real value rather than needing every call site
// here to re-resolve the token on every request.
const TOKEN = getEffectiveToken();

/** Route a request path to its owning service's base URL by prefix. */
function baseFor(path: string): string {
  if (path.startsWith("/data/")) return DATA_BASE_URL;
  if (path.startsWith("/metrics/")) return METRICS_BASE_URL;
  // Control API (:8601): daemon status, stage-scoped run triggers, the
  // background job runner, and daemon restart. Note "/automation/run" is a
  // PILOTS endpoint and correctly does NOT match here.
  if (
    path === "/status" ||
    path.startsWith("/run") ||
    path.startsWith("/pipeline/") ||
    path.startsWith("/jobs") ||
    path.startsWith("/daemon/") ||
    path.startsWith("/ws/training/")
  ) {
    return CONTROL_BASE_URL;
  }
  // AI chat streaming, live chat WebSocket, and live-tick WS all live on the
  // Data API (:8603) alongside the other "/data/*" Phase-6 endpoints, but
  // keep their own top-level paths ("/api/chat", "/ws/ticks/*", "/ws/chat/*")
  // rather than a "/data/" prefix, so they need an explicit match here.
  // "/risk/*" is NOT here: the only such route, GET /risk/var-es, is served by
  // the Pilots API (api/pilots_api.py); the Data API has no /risk route.
  if (
    path === "/api/chat" ||
    path.startsWith("/ws/ticks/") ||
    path.startsWith("/ws/chat/")
  ) {
    return DATA_BASE_URL;
  }
  return BASE_URL;
}

/**
 * Full ws:// (or wss:// on an https origin) URL for the Gemini Live chat endpoint.
 * The browser WebSocket API cannot set an Authorization header, so the token
 * travels as a `?token=` query param.
 */
export function liveChatWsUrl(tokenOverride?: string): string {
  const httpBase = baseFor("/ws/chat/live");
  const wsBase = httpBase.replace(/^https:/, "wss:").replace(/^http:/, "ws:");
  const params = new URLSearchParams();
  const token = tokenOverride || TOKEN;
  if (token) params.set("token", token);
  const qs = params.toString();
  return `${wsBase}/ws/chat/live${qs ? `?${qs}` : ""}`;
}

/**
 * Full URL for the streaming chat endpoint. A dedicated helper (matching
 * jobStreamUrl's precedent) because this is a raw `fetch()` + ReadableStream
 * consumer, not a `http<T>()` JSON call — it still needs to resolve against
 * the Data API's base URL rather than the webapp's own origin.
 */
export function chatUrl(): string {
  return `${baseFor("/api/chat")}/api/chat`;
}

/**
 * Full ws:// (or wss:// on an https origin) URL for the live-tick endpoint.
 * The browser WebSocket API cannot set an Authorization header, so the token
 * travels as a `?token=` query param — same convention as jobStreamUrl.
 */
export function liveTickWsUrl(symbol: string): string {
  const httpBase = baseFor("/ws/ticks/");
  const wsBase = httpBase.replace(/^https:/, "wss:").replace(/^http:/, "ws:");
  const params = new URLSearchParams();
  if (TOKEN) params.set("token", TOKEN);
  const qs = params.toString();
  return `${wsBase}/ws/ticks/${encodeURIComponent(symbol.toUpperCase())}${qs ? `?${qs}` : ""}`;
}

/**
 * Full URL (including auth) for a job's SSE log stream. A dedicated helper
 * rather than inlining `${CONTROL_BASE_URL}/jobs/...` at the call site,
 * because the browser's native EventSource can't set an Authorization
 * header — the token has to travel as a `?token=` query param instead, and
 * this is the one place that needs to know that.
 */
export function jobStreamUrl(jobId: string, offset = 0): string {
  const params = new URLSearchParams({ offset: String(offset) });
  if (TOKEN) params.set("token", TOKEN);
  return `${baseFor("/jobs")}/jobs/${encodeURIComponent(jobId)}/stream?${params.toString()}`;
}

/**
 * Full ws:// (or wss:// on an https origin) URL for the training-status
 * broadcast endpoint on the Control API (orchestrator daemon) -- a
 * DIFFERENT origin from the Data API's own /ws/ticks/* used by
 * liveTickWsUrl (see baseFor's routing). Same auth convention as
 * liveTickWsUrl/jobStreamUrl: the token travels as a `?token=` query param
 * since the browser WebSocket API can't set an Authorization header.
 */
export function trainingStatusWsUrl(): string {
  const httpBase = baseFor("/ws/training/status");
  const wsBase = httpBase.replace(/^https:/, "wss:").replace(/^http:/, "ws:");
  const params = new URLSearchParams();
  if (TOKEN) params.set("token", TOKEN);
  const qs = params.toString();
  return `${wsBase}/ws/training/status${qs ? `?${qs}` : ""}`;
}

// Default to MOCK unless explicitly told to go live. This means a fresh checkout
// runs fully offline with zero config; flip VITE_USE_MOCK=false to hit the API.
//
// Parsed strictly in config/env.ts against a closed vocabulary (true/false/
// 1/0/yes/no/on/off). Anything else is a hard config error rather than a
// silent fall-back to mock — the old `!== "false"` test meant `VITE_USE_MOCK=0`
// or a typo left the app rendering fabricated data while the operator believed
// it was live. Stays a top-level `export const` (not a property read) because
// tests spread it over a module mock: see components/LogStream.test.tsx.
export const USE_MOCK = config.useMock;

// Identical GETs already in flight share one request. Several widgets that
// mount together each call api.getPortfolio() (and the like) through their
// own useApi, which used to fire N identical requests. Only plain GETs (no
// body, signal or custom headers) are shared; the entry is dropped when the
// request settles, so this never serves a stale response — it is not a cache.
const inflightGets = new Map<string, Promise<unknown>>();

/** `?ledger=<name>` / `&ledger=<name>` for a separate ledger ("lab", "sleeves"); "" for the main
 *  account, so a main-account read keeps exactly its old URL. Every non-main ledger MUST reach the
 *  query string: dropping one would silently serve the main account under that ledger's name. */
export function ledgerQs(ledger: PaperLedger | undefined, sep: "?" | "&"): string {
  return ledger && ledger !== "main" ? `${sep}ledger=${encodeURIComponent(ledger)}` : "";
}

function http<T>(
  path: string,
  init?: RequestInit & { method?: string }
): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const plainGet =
    method === "GET" && (!init || Object.keys(init).every((k) => k === "method"));
  if (!plainGet) return httpRequest<T>(path, init);
  const key = `${baseFor(path)}${path}`;
  const pending = inflightGets.get(key);
  if (pending) return pending as Promise<T>;
  const request = httpRequest<T>(path, init).finally(() => {
    inflightGets.delete(key);
  });
  inflightGets.set(key, request);
  return request;
}

async function httpRequest<T>(
  path: string,
  init?: RequestInit & { method?: string }
): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  // Only idempotent reads are ever cached/served-from-cache — a POST
  // (connectBrokerage, ...) must never be silently satisfied by a stale value.
  const cacheable = method === "GET";
  const headers: Record<string, string> = {
    Accept: "application/json",
    ...(init?.body ? { "Content-Type": "application/json" } : {}),
  };

  if (TOKEN) headers["Authorization"] = `Bearer ${TOKEN}`;

  const base = baseFor(path);
  let resp: Response;
  try {
    resp = await fetch(`${base}${path}`, { ...init, headers });
  } catch (e) {
    const err = new ApiError(
      `Network error reaching the API at ${base}. Is the owning service running (Pilots :8602, data :8603, metrics :8604)?`,
      0
    );
    // Offline fallback (Web App Resilience gap): the network is genuinely
    // unreachable, not just a server-side error — if we have a previously
    // cached response for this exact GET, attach it so useApi can render it
    // instead of an empty/error screen. See api/offlineCache.ts.
    if (cacheable) {
      const cached = readCacheEntry<T>(path);
      if (cached) {
        err.cachedData = cached.data;
        err.cachedAt = cached.cachedAt;
      }
    }
    throw err;
  }
  if (!resp.ok) {
    let msg = `${resp.status} ${resp.statusText}`;
    try {
      const body = await resp.json();
      const detail = describeErrorDetail(body?.detail);
      if (detail) msg = detail;
    } catch {
      /* non-JSON error body */
    }
    // A reachable server's own error response is a genuine failure, never
    // masked by stale cache data (only a network-unreachable GET falls back).
    throw new ApiError(msg, resp.status);
  }
  if (resp.status === 204) return undefined as T;
  const data = (await resp.json()) as T;
  if (cacheable) writeCacheEntryThrottled(path, data);
  return data;
}

/**
 * Readable text for a FastAPI error body's `detail`: a plain string as-is; a
 * structured `{message}` / `{detail}` object (e.g. GET /validation/pit-audit's
 * 422 `{error, message}`) by its message; FastAPI's own request-validation
 * list (`[{loc, msg, type}]`) by its joined `msg`s. Anything else returns null
 * so the caller keeps the HTTP status line, instead of the old
 * `String(detail)` that rendered "[object Object]".
 */
function describeErrorDetail(detail: unknown): string | null {
  if (detail == null || detail === "") return null;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const msgs = detail
      .map((d) => (d && typeof d === "object" && typeof (d as { msg?: unknown }).msg === "string" ? (d as { msg: string }).msg : null))
      .filter((m): m is string => m !== null);
    return msgs.length > 0 ? msgs.join("; ") : null;
  }
  if (typeof detail === "object") {
    const d = detail as Record<string, unknown>;
    if (typeof d.message === "string") return d.message;
    if (typeof d.detail === "string") return d.detail;
  }
  return null;
}

/**
 * Readable message from a FastAPI error `detail` that is either a plain string
 * or the structured object POST /automation/run (and POST /dead-letter/retry,
 * which shares its error mapping) returns for a documented runtime outcome:
 * `{detail, run_id}` (409 already running -- the in-flight run's id) or
 * `{detail, kill_switch_reason}` (423). Returns null when there is nothing
 * usable, so the caller falls back to the HTTP status line rather than a
 * fabricated sentence. `existing_run_id` is accepted as an alias of `run_id`
 * (the name `TriggerRunResult` uses).
 */
function describeTriggerDetail(detail: unknown): string | null {
  if (typeof detail === "string") return detail;
  if (detail === null || typeof detail !== "object") return null;
  const d = detail as Record<string, unknown>;
  const text =
    typeof d.detail === "string" ? d.detail : typeof d.message === "string" ? d.message : null;
  if (text === null) return null;
  const runId =
    typeof d.run_id === "string"
      ? d.run_id
      : typeof d.existing_run_id === "string"
        ? d.existing_run_id
        : null;
  const reason = typeof d.kill_switch_reason === "string" ? d.kill_switch_reason : null;
  return [text, runId ? `In-flight run: ${runId}.` : null, reason ? `Reason: ${reason}` : null]
    .filter((part): part is string => part !== null)
    .join(" ");
}

// ---- Live client (shape-identical to mockApi) ----
const liveApi = {
  getStrategyReportCard: () => http<StrategyReportCardSnapshot>("/strategy/report-card"),
  getStrategyForwardTests: () => http<ForwardTestSnapshot>("/strategy/forward-tests"),
  getPaperOutcomes: (since?: string) =>
    http<PaperOutcomesSnapshot>(
      since ? `/strategy/paper-outcomes?since=${encodeURIComponent(since)}` : "/strategy/paper-outcomes"
    ),
  getRuleStudies: () => http<RuleStudiesResponse>("/strategy/rule-studies"),
  getRuleStudyDetail: (studyId: string) =>
    http<RuleStudyDetailResponse>(`/strategy/rule-studies/${encodeURIComponent(studyId)}/detail`),
  getRuleStudyPromotions: () => http<RuleStudyPromotionsResponse>("/strategy/rule-studies/promotions"),
  rollbackRuleStudyPromotion: (promotionId: number, dryRun: boolean) =>
    http<RuleStudyRollbackResult>(`/strategy/rule-studies/promotions/${promotionId}/rollback`, {
      method: "POST",
      body: JSON.stringify({ dry_run: dryRun }),
    }),
  getEntryDecisions: (since?: string) =>
    http<EntryDecisionsResponse>(
      since ? `/strategy/entry-decisions?since=${encodeURIComponent(since)}` : "/strategy/entry-decisions"
    ),
  getSignalsRadar: (limit = 10) =>
    http<RadarFeedResponse>(`/signals/radar?limit=${limit}`),
  health: () => http<{ status: string }>("/health"),
  getWeeklyDigest: () => http<DigestPayload>("/pilots/weekly-digest"),
  listPilots: () => http<PilotSummary[]>("/pilots"),
  getPilot: (id: string) =>
    http<PilotDetail>(`/pilots/${encodeURIComponent(id)}`),
  getPerformance: (id: string, range: PerfRange) =>
    http<PerformanceResponse>(
      `/pilots/${encodeURIComponent(id)}/performance?range=${range}`
    ),
  getHoldings: (id: string) =>
    http<Holding[]>(`/pilots/${encodeURIComponent(id)}/holdings`),
  simulatePilotAllocation: (pilotId: string, payload: PilotSimulationRequest) =>
    http<PilotSimulationResult>(`/pilots/${encodeURIComponent(pilotId)}/simulate`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getUniverse: () => http<UniverseResponse>("/universe"),
  // Ranked BUY picks from the latest snapshot (pilots base, :8602).
  getRecommendations: (limit = 25) =>
    http<RecommendationsResponse>(`/recommendations?limit=${limit}`),
  getThresholds: () => http<Thresholds>("/thresholds"),
  getSymbol: (ticker: string) =>
    http<SymbolDetail>(`/symbols/${encodeURIComponent(ticker)}`),
  // Symbol-vs-symbol comparison (2-5 tickers); server de-dupes/upper-cases,
  // so the raw list is passed through as-is.
  getSymbolsCompare: (tickers: string[]) =>
    http<SymbolCompareResponse>(
      `/symbols/compare?symbols=${encodeURIComponent(tickers.join(","))}`
    ),
  getPortfolio: () => http<Portfolio>("/portfolio"),
  getEquityCurve: (range: PerfRange) =>
    http<EquityCurveResponse>(`/portfolio/equity-curve?range=${range}`),
  getRealized: () => http<RealizedPerformance>("/portfolio/realized"),
  getTradeHistory: (opts: { limit?: number; offset?: number; symbol?: string } = {}) => {
    const params = new URLSearchParams();
    params.set("limit", String(opts.limit ?? 50));
    params.set("offset", String(opts.offset ?? 0));
    if (opts.symbol) params.set("symbol", opts.symbol);
    return http<TradeHistoryPage>(`/portfolio/trade-history?${params.toString()}`);
  },
  getPortfolioAttribution: (lookbackDays = 60) =>
    http<PortfolioAttribution>(
      `/portfolio/attribution?lookback_days=${lookbackDays}`
    ),
  // Manual-input calculator (POST-with-a-body, but a stateless read-tier
  // endpoint -- nothing is persisted). Distinct from getPortfolioAttribution
  // above, which is auto-derived from real holdings.
  getBrinsonFachlerAttribution: (rows: BrinsonFachlerRow[]) =>
    http<BrinsonFachlerResult>("/portfolio/attribution/brinson-fachler", {
      method: "POST",
      body: JSON.stringify({ rows }),
    }),
  getAlerts: (limit = 50) => http<AlertsFeed>(`/alerts?limit=${limit}`),
  getForecast: (ticker: string, horizon = 30) =>
    http<ForecastSkill>(
      `/symbols/${encodeURIComponent(ticker)}/forecast?horizon=${horizon}`
    ),
  // Forecasts screen (forecasting rebuild F6): persisted reads only, no refit.
  getForecasts: () => http<ForecastsView>("/forecasts"),
  getForecastSummary: (ticker: string) =>
    http<ForecastSummary>(
      `/symbols/${encodeURIComponent(ticker)}/forecast-summary`
    ),
  getRollingBeta: (ticker: string, window = 60) =>
    http<RollingBeta>(
      `/symbols/${encodeURIComponent(ticker)}/rolling-beta?window=${window}`
    ),
  // `n` re-derives `selected` server-side from the already-persisted rank
  // ordering (no recompute) -- cheap enough to refetch on every N-slider
  // change rather than re-ranking client-side.
  getSectorSelection: (target: string, n = 3) =>
    http<SectorSelectionView>(
      `/sector/selection?target=${encodeURIComponent(target)}&n=${n}`
    ),
  getModels: () => http<ModelRow[]>("/models"),
  postPaperEquityOrder: (req: EquityOrderRequest) =>
    http<EquityOrderResult>("/pilots/paper-broker/order", {
      method: "POST",
      body: JSON.stringify(req),
    }),
  getObservabilitySummary: (range: PerfRange, horizon = 30) =>
    http<ObservabilitySummary>(
      `/observability/summary?range=${range}&horizon=${horizon}`
    ),
  putMacroGate: (enabled: boolean, reason: string) =>
    http<MacroGateUpdateResult>("/observability/macro-gate", {
      method: "PUT",
      body: JSON.stringify({ enabled, reason }),
    }),
  getObservabilityLogs: (limit = 300) =>
    http<LogAggregation>(`/observability/logs?limit=${limit}`),
  getStrategyMatrix: () => http<StrategyMatrix>("/strategy/matrix"),
  getDynamicWeights: () => http<DynamicWeights>("/strategy/dynamic-weights"),
  getStrategyHealth: () => http<StrategyHealthRow[]>("/strategy/health"),
  getValidationTrend: () => http<ValidationTrendSnapshot>("/strategy/validation-trend"),
  // Read-only -- deliberately no trigger endpoint (see GravityAuditStatus's
  // doc comment in types.ts / the backend endpoint's own docstring for why).
  getGravityAuditStatus: () => http<GravityAuditStatus>("/gravity/audit-status"),
  // ---- Recommendation Tracking & Calibration (default pilots base, :8602) ----
  getCalibrationSummary: (horizon = 30) =>
    http<CalibrationSummary>(`/calibration/summary?horizon=${horizon}`),
  getAdviceScorecard: () => http<AdviceScorecard>("/calibration/advice-scorecard"),
  getEdgeByStrategy: () =>
    http<EdgeByStrategy>("/calibration/edge-by-strategy"),
  logDecision: (body: DecisionCreateRequest) =>
    http<DecisionCreateResult>("/decisions", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  // Standalone, paginated, symbol-filterable read -- distinct from
  // getCalibrationSummary's bundled, fixed-size recent-decisions preview.
  // Used by SymbolDetail's per-symbol decision journal section.
  getDecisions: (opts?: { symbol?: string; limit?: number }) => {
    const params = new URLSearchParams();
    if (opts?.symbol) params.set("symbol", opts.symbol);
    params.set("limit", String(opts?.limit ?? 20));
    return http<DecisionEntry[]>(`/decisions?${params.toString()}`);
  },
  getCommands: () => http<CommandManifest>("/commands"),
  getExecutionQueue: (params?: ExecutionQueueParams) => {
    const q = new URLSearchParams();
    if (params?.action && params.action !== "ALL") q.set("action", params.action);
    if (params?.follow_type && params.follow_type !== "ALL") q.set("follow_type", params.follow_type);
    if (params?.status_filter && params.status_filter !== "ALL") q.set("status_filter", params.status_filter);
    if (params?.min_conviction !== undefined && params.min_conviction > 0)
      q.set("min_conviction", String(params.min_conviction));
    const queryStr = q.toString();
    return http<ExecutionQueue>(`/execution-queue${queryStr ? `?${queryStr}` : ""}`);
  },
  // ---- Data API (data_api.py, :8603) + Metrics API (metrics_api.py, :8604) ----
  // Routed by path prefix (see baseFor); these are the Phase-4 Data Explorer,
  // Signal Breakdown, and Forecast Viewer screens' data sources.
  getDataBars: (symbol: string, lookbackDays = 252) =>
    http<Bar[]>(
      `/data/bars/${encodeURIComponent(symbol)}?lookback_days=${lookbackDays}`
    ),
  getDataFundamentals: (symbol: string) =>
    http<Fundamentals>(`/data/fundamentals/${encodeURIComponent(symbol)}`),
  // On-demand FMP peer-comparison ticker group (settings.FMP_PEERS_ENABLED,
  // default False -> {peers: [], reason: "..."} with zero network calls).
  // Powers SymbolComparison.tsx's "Suggest peers for this ticker" affordance
  // -- a single per-click user-triggered lookup.
  getPeers: (symbol: string) =>
    http<{ symbol: string; peers: string[]; reason: string | null }>(
      `/data/peers/${encodeURIComponent(symbol)}`
    ),
  getMacro: () => http<MacroSnapshot>("/data/macro"),
  getMacroHistory: (series = "VIXCLS", lookbackDays = 180) =>
    http<MacroHistorySeries>(
      `/data/macro/history?series=${encodeURIComponent(series)}&lookback_days=${lookbackDays}`
    ),
  // The operator's configured universe (settings.DEFAULT_TICKERS) — read + PUT
  // (full-list replace). The Data Explorer's add/remove control does a
  // read-modify-write against these two (data base, :8603).
  getDataUniverse: () => http<UniverseListResponse>("/data/universe"),
  updateDataUniverse: (symbols: string[]) =>
    http<{ status: string; symbols: string[] }>("/data/universe", {
      method: "PUT",
      body: JSON.stringify(symbols),
    }),
  // Latest quote(s) for a comma-separated symbol list (data base, :8603). The
  // Market Data connection diagnostic (Data Explorer) calls this ONE symbol
  // at a time so it can time each round trip independently with
  // `performance.now()` and build a genuine per-symbol latency/health picture
  // -- see components/MarketDataHealth.tsx for the full rationale.
  getDataQuotes: (symbols: string[]) =>
    http<QuotesResponse>(
      `/data/quotes?symbols=${encodeURIComponent(symbols.join(","))}`
    ),
  // Symbol Screener: free-text name/ticker search, independent of the
  // tracked watchlist/pipeline universe (data base, :8603, FMP-backed,
  // FMP_SCREENER_ENABLED-gated -- degrades to an honest empty `results` +
  // `reason` string, never a 500).
  getSymbolSearch: (query: string, limit?: number) => {
    const q = new URLSearchParams({ query });
    if (limit != null) q.set("limit", String(limit));
    return http<SymbolSearchResponse>(`/data/symbol-search?${q.toString()}`);
  },
  // Symbol Screener: sector/industry/market-cap/price/beta/dividend/volume
  // filter query. Only non-omitted filters are sent.
  getScreenerResults: (filters: ScreenerFilters) => {
    const q = new URLSearchParams();
    if (filters.sector) q.set("sector", filters.sector);
    if (filters.industry) q.set("industry", filters.industry);
    if (filters.marketCapMoreThan != null) q.set("market_cap_more_than", String(filters.marketCapMoreThan));
    if (filters.marketCapLowerThan != null) q.set("market_cap_lower_than", String(filters.marketCapLowerThan));
    if (filters.priceMoreThan != null) q.set("price_more_than", String(filters.priceMoreThan));
    if (filters.priceLowerThan != null) q.set("price_lower_than", String(filters.priceLowerThan));
    if (filters.betaMoreThan != null) q.set("beta_more_than", String(filters.betaMoreThan));
    if (filters.betaLowerThan != null) q.set("beta_lower_than", String(filters.betaLowerThan));
    if (filters.dividendMoreThan != null) q.set("dividend_more_than", String(filters.dividendMoreThan));
    if (filters.dividendLowerThan != null) q.set("dividend_lower_than", String(filters.dividendLowerThan));
    if (filters.volumeMoreThan != null) q.set("volume_more_than", String(filters.volumeMoreThan));
    if (filters.exchange) q.set("exchange", filters.exchange);
    if (filters.country) q.set("country", filters.country);
    if (filters.isActivelyTrading != null) q.set("is_actively_trading", String(filters.isActivelyTrading));
    if (filters.excludeFunds) q.set("exclude_funds", "true");
    if (filters.limit != null) q.set("limit", String(filters.limit));
    if (filters.page != null) q.set("page", String(filters.page));
    const qs = q.toString();
    return http<ScreenerResultsResponse>(`/data/screener${qs ? `?${qs}` : ""}`);
  },
  // Symbol Screener: sector/industry enum lists for the filter dropdowns.
  getScreenerFilterOptions: () => http<ScreenerFilterOptions>("/data/screener/filters"),
  // "Spot data download": force a write-mode bar backfill for one arbitrary
  // symbol (data base, :8603, require_write_token -- fails CLOSED, matching
  // updateDataUniverse's posture rather than every read endpoint's fail-open
  // default). Never throws on an unfetchable symbol -- returns
  // `status: "no_data"` with 200, so callers branch on the body, not a catch.
  triggerSymbolBackfill: (symbol: string) =>
    http<SymbolBackfillResult>(`/data/backfill/${encodeURIComponent(symbol)}`, {
      method: "POST",
    }),
  // Live portfolio & watchlist coverage-reconciliation report — computed
  // fresh on every call from data.portfolio_sync.build_sync_report (data
  // base, :8603). Distinct from getDataUniverse's plain add/remove list:
  // this is the FULL/EQUITY_ONLY/UNCOVERED market-data coverage breakdown.
  getSyncReport: () => http<SyncReportResponse>("/data/sync-report"),
  // Google Trends search-attention viewer (data base, :8603): per-term coverage
  // table and the full raw-windows -> seams -> stitched -> ASVI breakdown.
  getTrendsTerms: () => http<TrendsTermsResponse>("/data/trends/terms"),
  getTrendsSvi: (term: string) =>
    http<TrendsSviResponse>(`/data/trends/svi?term=${encodeURIComponent(term)}`),
  // Reusable multi-factor, provenance, company profile, and price history
  // summary for a single symbol (data base, :8603).
  getExplainTicker: (symbol: string) =>
    http<ExplainTickerResponse>(`/data/explain/${encodeURIComponent(symbol)}`),
  // Manual escape hatch to undo an automated symbol-rating exclusion
  // (pilots base, :8602 — NOT under "/data/", so baseFor() routes it to
  // BASE_URL, not DATA_BASE_URL). require_command_token-gated on the server.
  reincludeSymbol: (symbol: string) =>
    http<SymbolReincludeResult>(`/universe/${encodeURIComponent(symbol)}/reinclude`, {
      method: "POST",
    }),
  getSignalBreakdown: (symbol: string) =>
    http<SignalBreakdown>(`/metrics/signals/${encodeURIComponent(symbol)}`),
  getSignalImportance: (symbols: string[]) =>
    http<SignalImportance>(
      `/metrics/signals/importance?symbols=${symbols.map(encodeURIComponent).join(",")}`
    ),
  getSentimentDynamics: (symbol: string) =>
    http<SentimentDynamics>(`/metrics/sentiment/${encodeURIComponent(symbol)}`),
  getSentimentHistory: (symbol: string, lookbackDays = 180) =>
    http<SentimentHistory>(
      `/data/sentiment/${encodeURIComponent(symbol)}/history?lookback_days=${lookbackDays}`
    ),
  // ---- On-demand AI generation (data base, :8603) — operator-triggered only,
  // never auto-run. Each POST returns an honest available/reason/payload
  // envelope (llm/schemas.py-backed); a non-2xx still throws ApiError the
  // normal way via http()'s shared error path.
  generateCommentary: (symbol: string) =>
    http<AiCommentaryResponse>(`/data/ai/commentary/${encodeURIComponent(symbol)}`, {
      method: "POST",
    }),
  generateChart: (symbol: string) =>
    http<AiChartResponse>(`/data/ai/chart/${encodeURIComponent(symbol)}`, {
      method: "POST",
    }),
  generateResearch: (symbol: string) =>
    http<AiResearchResponse>(`/data/ai/research/${encodeURIComponent(symbol)}`, {
      method: "POST",
    }),
  setStrategyModules: (body: StrategyModulesUpdate) =>
    http<StrategyModulesUpdateResult>("/strategy/modules", {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  // ---- General runtime tunables editor (pilots base, :8602) ----
  // Read the allowlisted, non-secret settings grouped for display; write only
  // the changed keys back.
  //
  // Whether a PUT reaches the RUNNING process is now per key, not a blanket
  // "no": see each field's `liveness.applies` on the GET, and the write's own
  // `per_key_applies` for what actually happened.
  //
  // `confirm` echoes each DANGEROUS_KEYS field's own name back
  // (`{ ADVISORY_ONLY: "ADVISORY_ONLY" }`). Omitting it for such a key rejects
  // that key with `confirmation_required` — per key, so the rest of the batch
  // still writes.
  getCronStatus: () => http<CronStatus>("/system/cron-status"),
  getTunables: () => http<TunablesResponse>("/settings/tunables"),
  updateTunables: (
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ) =>
    http<TunablesUpdateResult>("/settings/tunables", {
      method: "PUT",
      body: JSON.stringify({ values, confirm }),
    }),
  getSentimentSettings: () => http<TunablesResponse>("/settings/sentiment"),
  updateSentimentSettings: (
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ) =>
    http<TunablesUpdateResult>("/settings/sentiment", {
      method: "PUT",
      body: JSON.stringify({ values, confirm }),
    }),
  getSectorSelectionSettings: () => http<TunablesResponse>("/settings/sector-selection"),
  updateSectorSelectionSettings: (
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ) =>
    http<TunablesUpdateResult>("/settings/sector-selection", {
      method: "PUT",
      body: JSON.stringify({ values, confirm }),
    }),
  getFmpSettings: () => http<TunablesResponse>("/settings/fmp"),
  updateFmpSettings: (
    values: Record<string, number | boolean | string>,
    confirm: SettingsConfirmMap = {},
  ) =>
    http<TunablesUpdateResult>("/settings/fmp", {
      method: "PUT",
      body: JSON.stringify({ values, confirm }),
    }),
  
  getFeatureFlags: () => http<TunablesResponse>("/settings/feature-flags"),
  updateFeatureFlags: (values: Record<string, any>, confirm?: import("./types").SettingsConfirmMap) =>
    http<TunablesUpdateResult>("/settings/feature-flags", {
      method: "PUT",
      body: JSON.stringify({ values, confirm }),
    }),

  getSettingsReference: () => http<SettingsReferenceResponse>("/settings/reference"),
  // Toggle any non-secret BOOLEAN field directly from the Settings Reference
  // screen. `confirm` echoes a DANGEROUS_KEYS field's own name back, exactly
  // like `updateTunables`/`updateFeatureFlags` above — see those for the
  // full contract.
  updateSettingsReference: (
    values: Record<string, boolean>,
    confirm: SettingsConfirmMap = {},
  ) =>
    http<TunablesUpdateResult>("/settings/reference", {
      method: "PUT",
      body: JSON.stringify({ values, confirm }),
    }),
  getAutomationStatus: () => http<AutomationStatus>("/automation/status"),
  getAutomationSchedule: () => http<AutomationSchedule>("/automation/schedule"),
  // ---- Control API (orchestrator daemon, port 8601) — the Pipeline Dashboard's
  // live daemon status + stage-scoped run triggers. A non-2xx (409 already
  // running / 423 kill-switch-paused / 401/403 auth) throws ApiError the normal
  // way; the screen branches on ApiError.status to render each honestly.
  getControlStatus: () => http<ControlStatus>("/status"),
  postControlRun: () =>
    http<{ run_id: string; state: string }>("/run", { method: "POST" }),
  postControlPipelineData: () =>
    http<{ run_id: string; state: string; mode: string }>("/pipeline/data", {
      method: "POST",
    }),
  postControlPipelineMetrics: () =>
    http<{ run_id: string; state: string; mode: string }>("/pipeline/metrics", {
      method: "POST",
    }),
  /**
   * GET /runs/history — durable run history read from the daemon's
   * pipeline_runs DB table (desktop/run_history_store.py), independent of
   * GET /status's in-memory run_history ring. Survives a daemon restart.
   * Routes to CONTROL_BASE_URL via baseFor's `/run` prefix match.
   */
  getRunHistory: (limit = 50) =>
    http<RunRecord[]>(`/runs/history?limit=${limit}`),
  /**
   * POST /automation/run. Mirrors gui/daemon_client.py's own non-raising
   * TriggerResponse contract: a documented RUNTIME outcome (queued, already
   * running, kill-switch-paused, daemon unreachable) resolves as data here,
   * NEVER throws -- only a genuine config/auth problem with THIS request
   * (this API's own FOLLOW_API_TOKEN gate returning 401/403, or a network
   * failure) throws ApiError the normal way, same as every other endpoint.
   * Deliberately bypasses the shared `http()` helper (a bare fetch instead)
   * because http()'s generic error path does `String(body.detail)`, which
   * would mangle the STRUCTURED detail objects the 409/423 responses carry
   * (`{detail, run_id}` / `{detail, kill_switch_reason}`) into "[object Object]".
   */
  triggerRun: async (): Promise<TriggerRunResult> => {
    const headers: Record<string, string> = {};
    if (TOKEN) headers["Authorization"] = `Bearer ${TOKEN}`;

    let resp: Response;
    try {
      resp = await fetch(`${BASE_URL}/automation/run`, { method: "POST", headers });
    } catch {
      return {
        ok: false, run_id: null, state: null, error: "unavailable",
        existing_run_id: null, kill_switch_reason: null,
      };
    }

    let body: { detail?: unknown; run_id?: string; state?: string } | null = null;
    try {
      body = await resp.json();
    } catch {
      /* non-JSON body */
    }

    if (resp.status === 202) {
      return {
        ok: true, run_id: body?.run_id ?? null, state: body?.state ?? null,
        error: null, existing_run_id: null, kill_switch_reason: null,
      };
    }
    if (resp.status === 409) {
      const detail = body?.detail as { run_id?: string } | undefined;
      return {
        ok: false, run_id: null, state: null, error: "already_running",
        existing_run_id: detail?.run_id ?? null, kill_switch_reason: null,
      };
    }
    if (resp.status === 423) {
      const detail = body?.detail as { kill_switch_reason?: string } | undefined;
      return {
        ok: false, run_id: null, state: null, error: "kill_switch_active",
        existing_run_id: null, kill_switch_reason: detail?.kill_switch_reason ?? null,
      };
    }
    if (resp.status === 503) {
      return {
        ok: false, run_id: null, state: null, error: "unavailable",
        existing_run_id: null, kill_switch_reason: null,
      };
    }
    // 401/403 (this API's own auth gate) or anything else undocumented is a
    // genuine configuration problem for THIS request, not a documented
    // daemon-runtime outcome -- surface it like every other endpoint's error.
    const detailStr = typeof body?.detail === "string" ? body.detail : undefined;
    throw new ApiError(detailStr ?? `${resp.status} ${resp.statusText}`, resp.status);
  },
  pauseAutomation: (reason: string) =>
    http<KillSwitchActionResult>("/automation/pause", {
      method: "POST",
      body: JSON.stringify({ reason }),
    }),
  resumeAutomation: (reason: string) =>
    http<KillSwitchActionResult>("/automation/resume", {
      method: "POST",
      body: JSON.stringify({ confirm: true, reason }),
    }),
  setAutomationInterval: (seconds: number) =>
    http<IntervalUpdateResult>("/automation/schedule/interval", {
      method: "PUT",
      body: JSON.stringify({ interval_seconds: seconds }),
    }),
  setExecutionMode: (req: ExecutionModeUpdateRequest) =>
    http<ExecutionModeUpdateResult>("/automation/execution-mode", {
      method: "PUT",
      body: JSON.stringify(req),
    }),
  getBrokerageStatus: () => http<BrokerageStatus>("/brokerage/status"),
  getLlmStatus: () => http<LlmStatus>("/llm/status"),
  putLlmSetting: (key: string, value: boolean | string) =>
    http<LlmSettingUpdateResult>("/llm/setting", {
      method: "PUT",
      body: JSON.stringify({ key, value }),
    }),
  connectBrokerage: (creds: BrokerageConnectRequest) =>
    http<BrokerageLoginJob>("/brokerage/connect", {
      method: "POST",
      body: JSON.stringify(creds),
    }),
  disconnectBrokerage: () =>
    http<BrokerageDisconnectResult>("/brokerage/disconnect", {
      method: "POST",
      body: JSON.stringify({}),
    }),
  // No body -- the backend re-authenticates with whatever RH_USERNAME/
  // RH_PASSWORD is already configured server-side.
  refreshBrokerage: () =>
    http<BrokerageRefreshResult>("/brokerage/refresh", { method: "POST" }),
  getBrokerageLoginStatus: (jobId: string) =>
    http<BrokerageLoginJob>(`/brokerage/login/status/${encodeURIComponent(jobId)}`),
  cancelBrokerageLogin: (jobId: string) =>
    http<BrokerageLoginCancelResult>(`/brokerage/login/cancel/${encodeURIComponent(jobId)}`, {
      method: "POST",
    }),
  // ---- Agentic Trading tab ----
  getAgenticStatus: () => http<AgenticStatus>("/agentic/status"),
  getAgenticApprovals: () => http<AgenticApprovals>("/agentic/approvals"),
  /** GET /readiness — the paper track record (closed-trade count) + the 90-day track-record gate
   * (read tier). Each block may be `{available:false, reason}`. */
  getReadiness: () => http<ReadinessResponse>("/readiness"),
  /** GET /risk/var-es — one-day historical VaR/ES per held position and for
   * the portfolio (read tier, stored data only, 300 s server cache). */
  getRiskVarEs: (confidence = 0.95, lookback = 252) =>
    http<VarEsResponse>(`/risk/var-es?confidence=${confidence}&lookback=${lookback}`),
  /** GET /validation/pit-coverage — point-in-time fundamentals coverage. */
  getPitCoverage: () => http<PitCoverageResponse>("/validation/pit-coverage"),
  /** GET /validation/pit-audit — offline PASS / FAIL / UNVERIFIABLE audit.
   *  `mode` "latest" checks the newest cached row, "as_of" the row current on
   *  the decision date. */
  getPitAudit: (symbol: string, date: string, mode: PitAuditMode = "latest") =>
    http<PitAuditResponse>(
      `/validation/pit-audit?symbol=${encodeURIComponent(symbol)}&date=${encodeURIComponent(date)}&mode=${encodeURIComponent(mode)}`
    ),
  /** GET /agentic/holdings — the Agentic account's saved holdings file. */
  getAgenticHoldings: () => http<AgenticHoldingsResponse>("/agentic/holdings"),
  /** GET /data/account (Data API, :8603) — the cached Robinhood account
   * snapshot (never a live login). 404 = none stored, 503 = read failed. */
  getDataAccount: () => http<DataAccountSnapshot>("/data/account"),
  /** GET /pilots/{id}/trades — the Pilot's model-portfolio change trail
   * (ENTER/EXIT/REWEIGHT diffed across daily snapshots, 30-day window, most
   * recent LAST). `[]` = fewer than two snapshots or no change (GET
   * /pilots/{id}'s `recent_trades_reason` says which). 404 = unknown Pilot,
   * 503 = the history could not be read (shown as the trail's load error).
   * Server caps `limit` at 500. */
  getPilotTrades: (id: string, limit = 100) =>
    http<PilotTrade[]>(`/pilots/${encodeURIComponent(id)}/trades?limit=${limit}`),
  getAgenticDiscovery: () => http<AgenticDiscovery>("/agentic/discovery"),
  putScanConfig: (req: ScanConfigRequest) =>
    http<ScanConfigResult>("/agentic/scan-config", {
      method: "PUT",
      body: JSON.stringify(req),
    }),
  // POST /agentic/watch returns a STRUCTURED error detail on its two honest
  // failure tags (409 watchlist_env_precedence, 422 invalid_symbol --
  // api/pilots_api.py's post_agentic_watch) -- `{"error": tag, "message":
  // "..."}` , not a plain string. The shared http() helper's generic
  // `String(body.detail)` would stringify that object literally
  // ("[object Object]"), which defeats the point of surfacing an honest
  // server error to the operator, so this bypasses it and extracts
  // `detail.message` directly -- same pattern runForecastBackfill above uses
  // for its own structured 409 body.
  watchCandidate: async (symbol: string): Promise<WatchResult> => {
    const path = "/agentic/watch";
    const headers: Record<string, string> = {
      Accept: "application/json",
      "Content-Type": "application/json",
    };
    if (TOKEN) headers["Authorization"] = `Bearer ${TOKEN}`;

    const base = baseFor(path);
    let resp: Response;
    try {
      resp = await fetch(`${base}${path}`, {
        method: "POST",
        headers,
        body: JSON.stringify({ symbol }),
      });
    } catch {
      throw new ApiError(
        `Network error reaching the API at ${base}. Is the owning service running (Pilots :8602)?`,
        0
      );
    }

    let body: { detail?: unknown } | null = null;
    try {
      body = await resp.json();
    } catch {
      /* non-JSON body */
    }

    if (!resp.ok) {
      const detail = body?.detail as { error?: string; message?: string } | string | undefined;
      const message =
        typeof detail === "string"
          ? detail
          : (detail?.message ?? detail?.error) ?? `${resp.status} ${resp.statusText}`;
      throw new ApiError(message, resp.status);
    }
    return body as unknown as WatchResult;
  },
  // ---- RLHF Calibration Review Queue (nested inside Agentic Trading; pilots
  // base, :8602) — rating an AI-proposed hypothetical paper trade, never a
  // live order. See types.ts's RlhfProposal/RlhfSummary doc comments.
  getRlhfSummary: (limit = 50) => http<RlhfSummary>(`/rlhf/summary?limit=${limit}`),
  submitRlhfReview: (id: number, body: RlhfReviewSubmitRequest) =>
    http<RlhfReviewSubmitResult>(`/rlhf/proposals/${id}/review`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  exportRlhfSft: () => http<RlhfSftExportResult>("/rlhf/export-sft", { method: "POST" }),
  // ---- Job Execution & Streaming ----
  createJob: async (job_type: string, params?: Record<string, unknown>): Promise<JobRecord> => {
    const path = "/jobs";
    const headers: Record<string, string> = {
      Accept: "application/json",
      "Content-Type": "application/json",
    };
    if (TOKEN) headers["Authorization"] = `Bearer ${TOKEN}`;

    const base = baseFor(path);
    let resp: Response;
    try {
      resp = await fetch(`${base}${path}`, {
        method: "POST",
        headers,
        body: JSON.stringify({ job_type, params }),
      });
    } catch {
      throw new ApiError(
        `Network error reaching the API at ${base}. Is the owning service running?`,
        0
      );
    }

    let body: { detail?: unknown } | null = null;
    try {
      body = await resp.json();
    } catch {
      /* non-JSON body */
    }

    // 409 has two meanings. A single-flight conflict carries an OBJECT detail
    // ({detail, job_id, job_type, ...}); a launcher refusal (JobType.ADVISORY
    // when the kill switch is on, the daemon is down or its token is wrong)
    // carries a plain STRING detail. Only the first is "already running".
    if (resp.status === 409 && typeof body?.detail === "string") {
      throw new ApiError(body.detail, 409);
    }
    if (resp.status === 409) {
      const detail = body?.detail as { detail?: string; job_id?: string; job_type?: string; command_name?: string } | undefined;
      throw new JobConflictError(
        detail?.detail ?? `Job of type ${job_type} is already running.`,
        detail?.job_id ?? null,
        detail?.job_type ?? null,
        detail?.command_name ?? null
      );
    }
    if (!resp.ok) {
      const detailStr = typeof body?.detail === "string" ? body.detail : undefined;
      throw new ApiError(detailStr ?? `${resp.status} ${resp.statusText}`, resp.status);
    }
    return body as unknown as JobRecord;
  },
  listJobs: (activeOnly?: boolean, limit?: number) => {
    const params = new URLSearchParams();
    if (activeOnly) params.append("active_only", "true");
    if (limit) params.append("limit", limit.toString());
    const qs = params.toString();
    return http<JobsListResponse>(`/jobs${qs ? "?" + qs : ""}`);
  },
  getJobStatus: (job_id: string) => http<JobRecord>(`/jobs/${job_id}`),
  cancelJob: (job_id: string) =>
    http<{ job_id: string; cancelled: boolean }>(`/jobs/${job_id}/cancel`, {
      method: "POST",
    }),
  restartDaemon: () =>
    http<RestartDaemonResult>("/daemon/restart", {
      method: "POST",
    }),
  // ---- G15: durable per-symbol Claude-vs-Gemini disagreement (data base, :8603) ----
  getAiDisagreements: () => http<AiDisagreementsResponse>("/data/ai/disagreements"),
  // ---- AI Models listing (data base, :8603) ----
  getAiModels: () => http<AiModelsResponse>("/data/ai/models"),
  // ---- Report Library (G5) + Dead-Letter Queue (G6) ----
  getReports: () => http<ReportManifest>("/reports"),
  getReport: (name: string) =>
    http<ReportContent>(`/reports/${encodeURIComponent(name)}`),
  getDeadLetter: () => http<DeadLetterQueue>("/dead-letter"),
  /**
   * POST /dead-letter/retry. Triggers a FULL daemon pipeline cycle (not a
   * per-symbol re-run) and returns `{symbol, run_id, applies, note}`. Its error
   * contract mirrors POST /automation/run -- 409 already-running and 423
   * kill-switch carry a STRUCTURED detail (`{detail, run_id}` /
   * `{detail, kill_switch_reason}`), which the shared http() helper's
   * `String(body.detail)` would flatten to "[object Object]" (and lose the
   * in-flight run id). So, like triggerRun()/watchCandidate() above, this
   * bypasses http() and renders those details into the ApiError message;
   * every non-2xx still THROWS (unlike triggerRun(), the Retry row's inline
   * Notice + toast branch on a rejected promise).
   */
  retryDeadLetter: async (symbol: string): Promise<DeadLetterRetryResult> => {
    const path = "/dead-letter/retry";
    const headers: Record<string, string> = {
      Accept: "application/json",
      "Content-Type": "application/json",
    };
    if (TOKEN) headers["Authorization"] = `Bearer ${TOKEN}`;

    const base = baseFor(path);
    let resp: Response;
    try {
      resp = await fetch(`${base}${path}`, {
        method: "POST",
        headers,
        body: JSON.stringify({ symbol }),
      });
    } catch {
      throw new ApiError(
        `Network error reaching the API at ${base}. Is the owning service running (Pilots :8602)?`,
        0
      );
    }

    let body: { detail?: unknown } | null = null;
    try {
      body = await resp.json();
    } catch {
      /* non-JSON body */
    }

    if (!resp.ok) {
      throw new ApiError(
        describeTriggerDetail(body?.detail) ?? `${resp.status} ${resp.statusText}`,
        resp.status
      );
    }
    return body as unknown as DeadLetterRetryResult;
  },
  // ---- Prompt Registry (pilots base, :8602) — webapp parity gap G4 ----
  getPrompts: () => http<PromptListResponse>("/prompts"),
  getPrompt: (id: string, version?: string) =>
    http<PromptBody>(
      `/prompts/${encodeURIComponent(id)}${version ? `?version=${encodeURIComponent(version)}` : ""}`
    ),
  putPromptPin: (req: PromptPinRequest) =>
    http<PromptPinResult>("/prompts/pin", {
      method: "PUT",
      body: JSON.stringify(req),
    }),
  // ---- Universe sync write (data base, :8603) — webapp parity gap G8 ----
  postDataSync: () => http<DataSyncResult>("/data/sync", { method: "POST" }),
  // ---- Market Data provider status (data base, :8603) — webapp parity gap G9 ----
  getProviderStatus: () => http<ProviderStatus>("/data/provider-status"),
  // ---- Phase 6 additions ----
  getMacroSentiment: () => http<MacroSentimentResponse>("/data/macro/sentiment"),
  getOrderBookLadder: (symbol: string) =>
    http<OrderBookLadderResponse>(`/data/ladder/${encodeURIComponent(symbol)}`),
  getForecastBackfill: () => http<ForecastBackfillSummary>("/pilots/forecast_backfill"),
  /**
   * POST /pilots/forecast_backfill/run. Deliberately bypasses the shared
   * http() helper (a bespoke fetch instead), mirroring triggerRun()'s own
   * precedent above: http()'s generic error path does `String(body.detail)`,
   * which would mangle the STRUCTURED 409 body
   * (`{"detail": {"detail": "...", "job_id": "<id>"}}`) the backend's
   * single-flight guard (`ml/forecast_backfill_job.py::start_job`) returns
   * into the literal string "[object Object]" and lose the existing job's
   * id entirely. A 409 here throws `ForecastBackfillConflictError`
   * (carrying that job_id) instead of a generic ApiError, so
   * useBackfillJob's start() can catch it specifically and start polling
   * the already-running job -- see api/pilots_api.py's
   * run_forecast_backfill_endpoint docstring for why the id is included in
   * the 409 body at all. Every other non-2xx (or a network failure) still
   * throws the normal ApiError, same as every http()-backed endpoint.
   */
  runForecastBackfill: async (params?: { tickers?: string[]; start_date?: string; end_date?: string; use_fmp?: boolean; strategy_ids?: string[]; theta_c?: number }): Promise<ForecastBackfillJob> => {
    const path = "/pilots/forecast_backfill/run";
    const headers: Record<string, string> = {
      Accept: "application/json",
      "Content-Type": "application/json",
    };
    if (TOKEN) headers["Authorization"] = `Bearer ${TOKEN}`;

    const base = baseFor(path);
    let resp: Response;
    try {
      resp = await fetch(`${base}${path}`, {
        method: "POST",
        headers,
        body: JSON.stringify(params ?? {}),
      });
    } catch {
      throw new ApiError(
        `Network error reaching the API at ${base}. Is the owning service running (Pilots :8602)?`,
        0
      );
    }

    let body: { detail?: unknown } | null = null;
    try {
      body = await resp.json();
    } catch {
      /* non-JSON body */
    }

    if (resp.status === 409) {
      const detail = body?.detail as { detail?: string; job_id?: string } | undefined;
      throw new ForecastBackfillConflictError(
        detail?.detail ?? "A forecast backfill run is already in progress.",
        detail?.job_id ?? null
      );
    }
    if (!resp.ok) {
      const detailStr = typeof body?.detail === "string" ? body.detail : undefined;
      throw new ApiError(detailStr ?? `${resp.status} ${resp.statusText}`, resp.status);
    }
    return body as unknown as ForecastBackfillJob;
  },
  getForecastBackfillJobStatus: (jobId: string) =>
    http<ForecastBackfillJob>(`/pilots/forecast_backfill/status/${encodeURIComponent(jobId)}`),
  cancelForecastBackfillJob: (jobId: string) =>
    http<ForecastBackfillJob>(`/pilots/forecast_backfill/cancel/${encodeURIComponent(jobId)}`, {
      method: "POST",
    }),
    
  // ---- Paper Broker ----
  // `ledger` omitted = the main account, today's exact URL; "lab" = the paper-lab ledger;
  // "sleeves" = the paper-sleeves ledger (unreadable = a 503 on the list routes, `error` on account).
  getPaperBrokerAccount: (ledger?: PaperLedger) =>
    http<PaperBrokerAccount>(`/pilots/paper-broker/account${ledgerQs(ledger, "?")}`),
  getPaperPortfolio: () => http<import("./types").PaperPortfolioResponse>("/pilots/paper-broker/portfolio"),
  getPaperBookRisk: () => http<import("./types").PaperBookRiskResponse>("/pilots/paper-broker/risk"),
  getPaperPositionDetail: (symbol: string) =>
    http<import("./types").PaperPositionDetailResponse>(
      `/pilots/paper-broker/positions/${encodeURIComponent(symbol)}/detail`
    ),
  getPaperBrokerPositions: (ledger?: PaperLedger) =>
    http<PaperBrokerPosition[]>(`/pilots/paper-broker/positions${ledgerQs(ledger, "?")}`),
  getPaperBrokerSession: () => http<import("./types").PaperSessionStatus>("/pilots/paper-broker/session"),
  getPaperBrokerOrders: (limit = 100, ledger?: PaperLedger) =>
    http<PaperBrokerOrder[]>(`/pilots/paper-broker/orders?limit=${limit}${ledgerQs(ledger, "&")}`),
  getPaperBrokerClosedTrades: (limit = 100, symbol?: string, ledger?: PaperLedger) =>
    http<PaperBrokerClosedTrade[]>(
      `/pilots/paper-broker/closed-trades?limit=${limit}${symbol ? `&symbol=${encodeURIComponent(symbol)}` : ""}${ledgerQs(ledger, "&")}`
    ),
  getRetrospectiveTrade: (tradeId: number) =>
    http<RetrospectiveTradeRecord>(`/pilots/paper-broker/trades/${tradeId}/retrospective`),
  getRetrospectiveInsights: (params?: { limit?: number; symbol?: string; strategy_id?: string }) => {
    const q = new URLSearchParams();
    if (params?.limit != null) q.set("limit", String(params.limit));
    if (params?.symbol) q.set("symbol", params.symbol);
    if (params?.strategy_id) q.set("strategy_id", params.strategy_id);
    const qs = q.toString() ? `?${q.toString()}` : "";
    return http<BatchRetrospectiveInsightsResponse>(`/pilots/paper-broker/retrospective/insights${qs}`);
  },
  getBridgeReliability: () =>
    http<BridgeReliabilityResponse>("/pilots/paper-broker/bridge/metrics"),
  resetPaperBroker: (cash: number) =>
    http<PaperBrokerResetResult>("/pilots/paper-broker/reset", {
      method: "POST",
      body: JSON.stringify({ cash }),
    }),
  getPaperBrokerSettings: () => http<TunablesResponse>("/settings/paper-broker"),
  updatePaperBrokerSettings: (
    values: Record<string, number | boolean | string>,
    confirm: import("./types").SettingsConfirmMap = {},
  ) =>
    http<TunablesUpdateResult>("/settings/paper-broker", {
      method: "PUT",
      body: JSON.stringify({ values, confirm }),
    }),

  // ---- Live Trade Approvals ----


  getPendingLiveTrades: () => http<{ proposals: LiveTradeProposal[] }>("/pilots/execution/pending"),
  approveLiveTrade: (token: string) =>
    http<LiveTradeProposal>(`/pilots/execution/${encodeURIComponent(token)}/approve`, { method: "POST" }),
  rejectLiveTrade: (token: string) =>
    http<LiveTradeProposal>(`/pilots/execution/${encodeURIComponent(token)}/reject`, { method: "POST" }),

  // ── FE-2: Experiments + Diagnostics ──
  getExperiments: () => http<ExperimentsSnapshot>("/strategy/experiments"),
  getLabScoreboard: () => http<LabScoreboardSnapshot>("/strategy/lab-scoreboard"),
  getTestingHealth: () => http<TestingHealth>("/system/testing-health"),
  getExperimentDetail: (sleeveId: string) =>
    http<ExperimentDetail>(`/strategy/experiments/detail?sleeve_id=${encodeURIComponent(sleeveId)}`),
  getDiagnosticsIndex: () => http<DiagnosticsIndex>("/diagnostics"),
  getDiagnostic: (id: string) => http<DiagnosticCard>(`/diagnostics/${encodeURIComponent(id)}`),
  // ── FE-1: Today cycle story ──────────────────────────────────────────────
  getLastCycle: () => http<LastCycle>("/pipeline/last-cycle"),
  getCorporateActions: (limit = 100) =>
    http<CorporateActionsResponse>(`/pilots/paper-broker/corporate-actions?limit=${limit}`),
  getTodayChanges: (since?: string, limit = 50) =>
    http<TodayChanges>(
      `/today/changes?limit=${limit}${since ? `&since=${encodeURIComponent(since)}` : ""}`
    ),
};

// mock.ts (~420 kB of offline fixtures) is fetched only in mock mode, on the
// first API call, instead of shipping in every build's entry bundle. Every
// `api` member returns a Promise, so a wrapper that awaits the module and
// then calls the real mock method has the same call semantics. The method is
// looked up at call time, so a test's vi.spyOn(mockApi, ...) still applies.
let mockModule: Promise<typeof import("./mock")> | null = null;
function loadMock(): Promise<typeof import("./mock")> {
  return (mockModule ??= import("./mock"));
}
function lazyMockApi(): typeof liveApi {
  const wrapped: Record<string, (...args: unknown[]) => Promise<unknown>> = {};
  for (const key of Object.keys(liveApi)) {
    wrapped[key] = (...args: unknown[]) =>
      loadMock().then((m) =>
        (m.mockApi as unknown as Record<string, (...a: unknown[]) => Promise<unknown>>)[key](...args),
      );
  }
  return wrapped as unknown as typeof liveApi;
}

/**
 * Mock/live parity gate, type-only (erased at build, so it does not pull
 * mock.ts back into the bundle): `mockApi` must be assignable to `liveApi`'s
 * shape, so a mock method with the wrong return type, or a missing method,
 * fails `tsc --noEmit`.
 * (A real bug once shipped from exactly this gap — see docs/AUTOPILOT_PLAN.md.)
 */
export type MockApiParity = typeof import("./mock")["mockApi"] extends typeof liveApi ? true : never;
const _mockApiParity: MockApiParity = true;
void _mockApiParity;

/**
 * The single API surface every screen consumes.
 *
 * The `: typeof liveApi` annotation is load-bearing: `api = USE_MOCK ? mockApi
 * : liveApi` would otherwise let `mockApi` and `liveApi` drift out of shape
 * silently (a mock method with the wrong return type, or a missing/extra
 * method, would typecheck). Annotating the union to `liveApi`'s shape makes
 * `tsc --noEmit` reject any such drift in the one place both are in scope.
 * (A real bug once shipped from exactly this gap — see docs/AUTOPILOT_PLAN.md.)
 */
export const api: typeof liveApi = USE_MOCK ? lazyMockApi() : liveApi;

/** Small runtime banner metadata for the UI (mode label etc.). */
export const apiMeta = {
  useMock: USE_MOCK,
  baseUrl: BASE_URL,
  hasToken: Boolean(TOKEN),
  mockMode: MOCK_MODE,
};

export { ApiError };
