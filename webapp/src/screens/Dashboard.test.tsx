import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Dashboard, executionModeLabel } from "./Dashboard";
import { api } from "../api/client";
import { ApiError, type ObservabilitySummary } from "../api/types";
import {
  mockForecastSkillBySymbolEmpty,
  mockHeartbeatNoData,
  mockLatencyHeatmapDisabled,
  mockSizingCapAuditDisabled,
  mockStrategyPnlEmpty,
  mockSystemTelemetryUnavailable,
  MOCK_TESTING_HEALTH,
} from "../api/mock";

// A fully cold-start / all-clear summary -- independent copy of
// Observability.test.tsx's COLD_START (same rationale: that fixture lives in
// a sibling .tsx test file, not a shared module).
const ALL_CLEAR: ObservabilitySummary = {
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

function renderDashboard() {
  return render(
    <MemoryRouter>
      <Dashboard />
    </MemoryRouter>
  );
}

describe("Dashboard screen (R1)", () => {
  beforeEach(() => {
    // The Testing health card fetches on its own: stub it so it is present from the first render.
    vi.spyOn(api, "getTestingHealth").mockResolvedValue(MOCK_TESTING_HEALTH);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    Object.defineProperty(window, "innerWidth", {
      writable: true,
      configurable: true,
      value: 1024,
    });
  });

  // T1.1: Mount and render checking
  it("renders the Today title, the cycle story (strip, feed, track record), the cockpit widgets, and the standard widgets below", async () => {
    renderDashboard();
    const title = await screen.findByTestId("dashboard-title");
    expect(title).toHaveTextContent("Today");
    const grid = screen.getByTestId("cockpit-grid");
    for (const id of [
      "widget-needs-attention",
      "widget-system-health",
      "widget-today-decisions",
    ]) {
      expect(within(grid).getByTestId(id)).toBeInTheDocument();
    }
    const story = screen.getByTestId("today-story-row");
    expect(within(story).getByTestId("widget-change-feed")).toBeInTheDocument();
    expect(within(story).getByTestId("widget-freeze-progress")).toBeInTheDocument();
    expect(screen.getByTestId("widget-cycle-steps")).toBeInTheDocument();
    expect(screen.getByTestId("today-header")).toHaveTextContent("Last cycle:");
    expect(screen.getByTestId("widget-portfolio-summary")).toBeInTheDocument();
    expect(screen.getByTestId("widget-performance-curve")).toBeInTheDocument();
    expect(screen.getByTestId("widget-activity-feed")).toBeInTheDocument();
    expect(screen.getByTestId("widget-notebook-export")).toBeInTheDocument();
    // The cockpit sits ABOVE the portfolio summary.
    expect(
      grid.compareDocumentPosition(screen.getByTestId("widget-portfolio-summary")) &
        Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
  });

  it("shows a separate compact Testing health card in the cockpit grid (no track-record tile)", async () => {
    renderDashboard();
    const grid = await screen.findByTestId("cockpit-grid");
    const card = within(grid).getByTestId("widget-testing-health");
    const strip = await within(card).findByTestId("testing-health-strip");
    expect(strip).toHaveAttribute("data-variant", "compact");
    expect(within(strip).getByTestId("th-tile-nightly")).toBeInTheDocument();
    expect(within(strip).getByTestId("th-tile-lab")).toBeInTheDocument();
    expect(within(strip).getByTestId("th-tile-batch")).toBeInTheDocument();
    expect(within(strip).queryByTestId("th-tile-track")).toBeNull();
    // System health keeps its own card and meaning.
    expect(within(within(grid).getByTestId("widget-system-health")).queryByTestId("testing-health-strip")).toBeNull();
  });

  it("Top Pilots moved off home: only a link card to the marketplace and Compare remains", async () => {
    renderDashboard();
    const card = await screen.findByTestId("widget-top-pilots-link");
    expect(within(card).getByRole("link", { name: /Top Performers/ })).toHaveAttribute("href", "/marketplace");
    expect(within(card).getByRole("link", { name: "compare" })).toHaveAttribute("href", "/compare");
    expect(screen.queryByTestId("compare-selected-btn")).not.toBeInTheDocument();
  });


  // T2.1: Corrupted LocalStorage Handling
  it("does not crash when layout is non-JSON or corrupted", async () => {
    localStorage.setItem("grid-layout-dashboard", "{ invalid json }");
    renderDashboard();
    expect(await screen.findByTestId("dashboard-title")).toBeInTheDocument();
    expect(screen.getByTestId("widget-portfolio-summary")).toBeInTheDocument();
    expect(screen.getByTestId("widget-performance-curve")).toBeInTheDocument();
  });


  // T2.4: Cold-Start 404 handler
  it("renders widget-specific cold-start error when portfolio API fails with 404", async () => {
    vi.spyOn(api, "getPortfolio").mockRejectedValueOnce(
      new ApiError("no account snapshot cached yet", 404)
    );
    renderDashboard();
    expect(await screen.findByText("Nothing here yet")).toBeInTheDocument();
    expect(screen.getByText("Run the Stockpy pipeline to produce data, then pull to refresh.")).toBeInTheDocument();
  });

});

describe("Dashboard screen — Needs attention (replaces the count-only banner)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("lists the actual attention items from the shared derivation (the default mock's circuit-breaker trips + risk-gate blocks), each linking to Mission Control", async () => {
    renderDashboard();
    const critical = await screen.findByTestId("attention-item-obs-circuit-critical");
    expect(critical).toHaveAttribute("href", "/observability");
    expect(screen.getByTestId("attention-item-obs-circuit-warning")).toBeInTheDocument();
    expect(screen.getByTestId("attention-item-obs-risk-gate-blocks")).toBeInTheDocument();
    // The old count-only banner is gone.
    expect(screen.queryByTestId("dashboard-attention-banner")).not.toBeInTheDocument();
  });

  it("adds no Mission Control item when the summary is fully all-clear — never a fabricated alert", async () => {
    vi.spyOn(api, "getObservabilitySummary").mockResolvedValue(ALL_CLEAR);
    renderDashboard();
    await screen.findByTestId("needs-attention-widget");
    // Wait for the phone-approvals item (mock has a pending approval) so every source has resolved.
    await screen.findByTestId("attention-item-approvals-pending");
    expect(screen.queryByTestId("attention-item-obs-circuit-critical")).not.toBeInTheDocument();
    expect(screen.queryByTestId("attention-item-obs-risk-gate-blocks")).not.toBeInTheDocument();
  });
});

describe("Dashboard screen — Liquidate/Rebalance moved to Portfolio", () => {
  afterEach(() => vi.restoreAllMocks());

  it("has no Liquidate or Rebalance button once the portfolio has loaded", async () => {
    renderDashboard();
    await screen.findByTestId("portfolio-refresh-btn");
    expect(screen.queryByRole("button", { name: "Liquidate" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Rebalance" })).not.toBeInTheDocument();
  });
});

describe("Dashboard cycle header: execution mode label", () => {
  it("advisory-only is 'Advisory only (no orders)'", () => {
    expect(executionModeLabel({ advisory_only: true, paper_trading: false })).toBe("Advisory only (no orders)");
    expect(executionModeLabel({ advisory_only: true, paper_trading: true })).toBe("Advisory only (no orders)");
  });

  it("paper is 'Paper trading'", () => {
    expect(executionModeLabel({ advisory_only: false, paper_trading: true })).toBe("Paper trading");
  });

  it("both flags off says the pipeline places no orders, never a bare 'live'", () => {
    const t = executionModeLabel({ advisory_only: false, paper_trading: false });
    expect(t).toContain("the pipeline places no orders");
    expect(t).toContain("Robinhood queue");
    expect(t).not.toBe("live");
  });
});
