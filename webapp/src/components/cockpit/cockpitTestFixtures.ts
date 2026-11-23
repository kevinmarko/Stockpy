/**
 * Test-only builders for the cockpit widgets: a `CockpitData` assembled from
 * hand-set per-source states, so each widget test controls exactly which
 * source is healthy, degraded, failed or still loading. Imported only by
 * *.test.tsx files.
 */
import type { AsyncState } from "../../hooks/useApi";
import type { CockpitData } from "../../hooks/useCockpitData";
import { ALL_COCKPIT_SOURCES } from "../../hooks/useCockpitData";
import type {
  AgenticApprovals,
  AgenticStatus,
  AutomationStatus,
  DecisionEntry,
  ObservabilitySummary,
  ReadinessResponse,
} from "../../api/types";
import {
  MOCK_READINESS,
  mockForecastSkillBySymbolEmpty,
  mockHeartbeatNoData,
  mockLatencyHeatmapDisabled,
  mockSizingCapAuditDisabled,
  mockStrategyPnlEmpty,
  mockSystemTelemetryUnavailable,
} from "../../api/mock";

const noop = () => {};

export function ok<T>(data: T): AsyncState<T> {
  return { data, loading: false, error: null, status: null, stale: false, cachedAt: null, refreshing: false, reload: noop };
}

export function failed<T>(error: string, status: number | null = 500): AsyncState<T> {
  return { data: null, loading: false, error, status, stale: false, cachedAt: null, refreshing: false, reload: noop };
}

export function loading<T>(): AsyncState<T> {
  return { data: null, loading: true, error: null, status: null, stale: false, cachedAt: null, refreshing: false, reload: noop };
}

/** Served from the offline cache: real-looking data that is NOT live. */
export function cached<T>(data: T): AsyncState<T> {
  return { data, loading: false, error: null, status: null, stale: true, cachedAt: "2026-11-17T10:00:00Z", refreshing: false, reload: noop };
}

const isoAgo = (seconds: number) => new Date(Date.now() - seconds * 1000).toISOString();

export function healthyAutomation(): AutomationStatus {
  return {
    daemon: {
      alive: true,
      source: "control_api",
      pid: null,
      pid_alive: null,
      port: 8601,
      started_at: isoAgo(6 * 3600),
      interval_seconds: 300,
      is_running: false,
      current_run_id: null,
      engines_warm: true,
    },
    last_run: {
      run_id: "orch-1",
      state: "succeeded",
      started_at: isoAgo(340),
      finished_at: isoAgo(300),
      duration_seconds: 40,
      error: null,
      reason: "interval",
      progress: null,
    },
    last_run_source: "daemon_memory",
    pipeline: {
      snapshot_age_seconds: 300,
      snapshot_age_source: "timestamp",
      heartbeat_age_seconds: null,
      heartbeat_note: "heartbeat.txt is written only by a standalone run; null here does not mean the engine is down.",
    },
    progress: null,
    kill_switch: { active: false, reason: null },
    errors: { generated_at: null, entry_count: 0, entries: [] },
    advisory_only: true,
    dry_run: false,
    paper_trading: true,
  };
}

export function healthyAgentic(): AgenticStatus {
  return {
    mode: "review",
    advisory_only: true,
    kill_switch: { active: false, reason: null },
    queue: { mode: "review", generated_at: isoAgo(600), n_intents: 4, n_placeable: 2, stale: false, age_seconds: 600 },
    agent_loop: { cycle_count: 3, last_cycle_iso: isoAgo(600), backlog_count: 0, reason: null },
    daemon_queue_mode: "primary",
  };
}

export function quietApprovals(): AgenticApprovals {
  return {
    pending: [],
    recent: [],
    n_pending: 0,
    n_unconfirmed: 0,
    last_cycle: {
      run_id: "cyc-1",
      status: "completed",
      mode: "review",
      launched_by: "timer",
      started_at: isoAgo(3600),
      finished_at: isoAgo(3500),
      failed_stage: null,
      reason: null,
      summary_title: null,
      stalled: false,
    },
    burnin: { day: "2026-11-18", ready: false, review_days: 3, required_days: 10, unmet: ["needs more days"], safety_failures: [] },
    note: "",
  };
}

export const ALL_CLEAR_OBSERVABILITY: ObservabilitySummary = {
  portfolio_risk: {
    sharpe_ratio: null, calmar_ratio: null, max_drawdown: null,
    max_drawdown_duration_days: null, cagr: null, n_snapshots: 0,
    min_snapshots_required: 20, reason: "No account snapshots yet.",
  },
  portfolio_heat: {
    heat_pct: null, max_portfolio_heat: 0.06, over_limit: null,
    n_positions: 0, as_of: null, reason: "No account snapshot yet.",
  },
  equity_curve: { range: "1Y", points: [], reason: "No account snapshots yet." },
  regime: {
    as_of: null, market_regime: null, vix: null, sahm_rule: null,
    high_yield_oas: null, yield_curve: null, hmm_risk_on_probability: null,
    kill_switch_active: null, macro_regime_gate_enabled: null,
    macro_kill_switch: null, reason: "No state snapshot yet.",
    macro_gate_writable: false, macro_gate_writable_note: "Writes are disabled.",
  },
  forecast_skill: {
    horizon_days: 30, window_days: 180, min_obs: 30, reliability_curve: [],
    skill_weights: {}, pending: 0, completed: 0, reason: "No forecast history yet.",
  },
  forecast_skill_by_symbol: mockForecastSkillBySymbolEmpty(),
  risk_gate_blocks: { entries: [], count: 0, reason: "No risk-gate blocks logged yet." },
  latency_heatmap: mockLatencyHeatmapDisabled(),
  circuit_breakers: {
    trips: [], counts: { critical: 0, warning: 0, total: 0 }, window_hours: 24,
    reason: "No active circuit-breaker trips.",
  },
  system_telemetry: mockSystemTelemetryUnavailable(),
  sizing_cap_audit: mockSizingCapAuditDisabled(),
  heartbeat: mockHeartbeatNoData(),
  strategy_pnl: mockStrategyPnlEmpty(),
};

export function makeCockpitData(overrides: Partial<{
  automation: AsyncState<AutomationStatus>;
  agentic: AsyncState<AgenticStatus>;
  approvals: AsyncState<AgenticApprovals>;
  readiness: AsyncState<ReadinessResponse>;
  observability: AsyncState<ObservabilitySummary>;
  decisions: AsyncState<DecisionEntry[]>;
}> = {}): CockpitData {
  return {
    automation: ok(healthyAutomation()),
    agentic: ok(healthyAgentic()),
    approvals: ok(quietApprovals()),
    readiness: ok(MOCK_READINESS),
    observability: ok(ALL_CLEAR_OBSERVABILITY),
    decisions: ok<DecisionEntry[]>([]),
    sources: ALL_COCKPIT_SOURCES,
    reloadAll: noop,
    ...overrides,
  };
}
