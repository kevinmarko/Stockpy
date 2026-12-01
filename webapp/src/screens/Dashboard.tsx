import { useState, useEffect, type ReactNode } from "react";
import { Link } from "react-router";
import { api } from "../api/client";
import type { Portfolio, PerfRange, CurvePoint } from "../api/types";
import { useApi } from "../hooks/useApi";
import { useAutoPoll } from "../hooks/useAutoPoll";
import { CockpitDataProvider, isSourceLive, useCockpitContext } from "../hooks/useCockpitData";
import { ErrorState, Loading, Notice, Tile } from "../components/ui";
import { TabGuide } from "../components/TabGuide";
import { ActivityFeed } from "../components/ActivityFeed";
import { NotebookMLExport } from "../components/NotebookMLExport";
import { RangeToggle } from "../components/RangeToggle";
import { SystemHealthWidget } from "../components/cockpit/SystemHealthWidget";
import { NeedsAttentionWidget } from "../components/cockpit/NeedsAttentionWidget";
import { TodayDecisionsWidget } from "../components/cockpit/TodayDecisionsWidget";
import { FreezeProgressWidget } from "../components/cockpit/FreezeProgressWidget";
import { CycleStepsWidget } from "../components/cockpit/CycleStepsWidget";
import { ChangeFeedWidget } from "../components/cockpit/ChangeFeedWidget";
import { TestingHealthStrip } from "../components/TestingHealthStrip";
import { theme } from "../theme";
import { fmtUsd, fmtSignedUsd, timeAgo } from "../format";
import { lazyNamed } from "../lazyScreen";

// The two charts are the only things on the first route that need recharts
// (~475 kB raw / ~130 kB gzip): load them in their own chunk so the cockpit's
// tiles and widgets paint first. Each fallback is a skeleton the chart's size.
const AccountPerformanceChart = lazyNamed(
  () => import("../components/AccountPerformanceChart"),
  "default",
  <div className="skeleton" style={{ height: 200 }} />,
);
const PortfolioPieChart = lazyNamed(
  () => import("../components/PortfolioPieChart"),
  "PortfolioPieChart",
  <div className="skeleton" style={{ width: 148, height: 148 }} />,
);

/** Card frame shared by every Today section (same chrome the old Dashboard
 * widgets used). */
function CockpitCard({
  title,
  testId,
  className,
  children,
}: {
  title: string;
  testId: string;
  className?: string;
  children: ReactNode;
}) {
  return (
    <section
      className={`card card-pad ${className ?? ""}`}
      style={{ display: "flex", flexDirection: "column", border: `1px solid ${theme.borderStrong}`, minWidth: 0 }}
      data-testid={testId}
      aria-label={title}
    >
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          borderBottom: `1px solid ${theme.border}`,
          paddingBottom: 8,
          marginBottom: "var(--s-3)",
        }}
      >
        <h2 style={{ fontWeight: 700, fontSize: "var(--t-body)", margin: 0, color: theme.textPrimary }}>{title}</h2>
      </div>
      <div style={{ flex: 1, minWidth: 0 }}>{children}</div>
    </section>
  );
}

/** What the two `/automation/status` flags mean for orders. With both off the automated pipeline
 * places NO orders (`resolve_broker_backend()` returns None): real orders go only through the
 * Robinhood queue, so a bare "live" would overstate what the pipeline does. */
export function executionModeLabel(a: { advisory_only: boolean; paper_trading: boolean }): string {
  if (a.advisory_only) return "Advisory only (no orders)";
  if (a.paper_trading) return "Paper trading";
  return "Live settings: the pipeline places no orders (real orders go through the Robinhood queue)";
}

/** Header line: when the last cycle finished and the execution mode, both from the cockpit's
 * own `/automation/status` read. Unknown is "—" with no guess. */
function CycleHeader() {
  const ctx = useCockpitContext();
  const a = ctx && isSourceLive(ctx.automation) ? ctx.automation.data : null;
  const finished = a?.last_run?.finished_at ?? null;
  const mode = a == null ? null : executionModeLabel(a);
  return (
    <div style={{ color: theme.textSecondary, fontSize: "var(--t-caption)", marginBottom: "var(--s-3)" }} data-testid="today-header">
      Last cycle: {finished ? timeAgo(finished) : "—"} · Mode: {mode ?? "—"}
    </div>
  );
}

/**
 * `/` (and `/today`) — the operator's Today cockpit.
 *
 * Top: the four operator widgets (components/cockpit/*), fed by ONE
 * `CockpitDataProvider` so `/automation/status`, `/agentic/status` and
 * `/agentic/approvals` are each polled once for all four (plan revision 9).
 * Below: the existing portfolio summary, account performance chart, activity
 * feed and NotebookML export.
 *
 * Moved off this screen: Liquidate/Rebalance (now on Portfolio's summary),
 * the count-only attention banner (superseded by NeedsAttentionWidget) and
 * Top Pilots + compare (the Pilots marketplace's "Top Performers" rail and
 * the Compare screen cover both; a link card stays here).
 */
export function Dashboard() {
  return (
    <CockpitDataProvider>
      <DashboardBody />
    </CockpitDataProvider>
  );
}

function DashboardBody() {
  const [range, setRange] = useState<PerfRange>("3M");
  const port = useApi<Portfolio>(() => api.getPortfolio(), []);
  const equity = useApi<{ range: PerfRange; curve: CurvePoint[] | null }>(
    () => api.getEquityCurve(range),
    [range]
  );

  useAutoPoll(
    () => {
      port.reload();
      equity.reload();
    },
    "dashboard",
    { hasError: port.error != null }
  );

  // Retain the last successfully-loaded portfolio so a FAILED refresh keeps the
  // stale snapshot on screen behind an "offline: using cached data" notice,
  // rather than blanking to an error (useApi clears `data` on error).
  const [lastGoodPortfolio, setLastGoodPortfolio] = useState<Portfolio | null>(null);
  useEffect(() => {
    if (port.data) setLastGoodPortfolio(port.data);
  }, [port.data]);
  const shownPortfolio = port.data ?? lastGoodPortfolio;
  // A live fetch failed but we still hold a cached snapshot to display —
  // either this session's in-memory `lastGoodPortfolio`, or (surviving a
  // fresh page reload too) client.ts's localStorage offline-cache fallback,
  // flagged via `port.stale`.
  const portfolioIsOffline =
    !port.loading &&
    (port.stale || (!port.data && !!port.error && !!lastGoodPortfolio));
  
  // Local for clean type-narrowing of the (nullable) equity curve in the JSX.
  const equityCurve: CurvePoint[] | null = equity.data?.curve ?? null;

  return (
    <div className="screen" data-testid="dashboard-screen">
      <div style={{ marginBottom: "var(--s-4)" }}>
        <h1 className="screen-title" data-testid="dashboard-title">Today</h1>
      </div>

      <TabGuide tabKey="dashboard" />

      <CycleHeader />

      <CockpitCard title="Last cycle, step by step" testId="widget-cycle-steps" className="cockpit-wide">
        <CycleStepsWidget />
      </CockpitCard>

      <div className="today-story-row" style={{ margin: "var(--s-4) 0" }} data-testid="today-story-row">
        <CockpitCard title="Since you last looked" testId="widget-change-feed">
          <ChangeFeedWidget />
        </CockpitCard>
        <CockpitCard title="Paper track record" testId="widget-freeze-progress">
          <FreezeProgressWidget />
        </CockpitCard>
      </div>

      <div className="cockpit-grid" style={{ marginBottom: "var(--s-4)" }} data-testid="cockpit-grid">
        <CockpitCard title="Needs attention" testId="widget-needs-attention">
          <NeedsAttentionWidget />
        </CockpitCard>
        <CockpitCard title="System health" testId="widget-system-health">
          <SystemHealthWidget />
        </CockpitCard>
        <CockpitCard title="Today's decisions" testId="widget-today-decisions">
          <TodayDecisionsWidget />
        </CockpitCard>
        <CockpitCard title="Testing health" testId="widget-testing-health">
          <TestingHealthStrip variant="compact" />
        </CockpitCard>
      </div>

      <div className="dashboard-layout" style={{ display: "flex", flexDirection: "column", gap: "var(--s-4)" }}>
        {/* Portfolio Summary */}
        <div
          key="portfolio"
          className="card card-pad dashboard-widget-wide"
          style={{
            display: "flex",
            flexDirection: "column",
            border: `1px solid ${theme.borderStrong}`,
            height: "100%",
          }}
          data-testid={`widget-portfolio-summary`}
        >
          <div className="drag-handle" style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            borderBottom: `1px solid ${theme.border}`,
            paddingBottom: 8,
            marginBottom: "var(--s-3)",
          }}>
            <span style={{ fontWeight: 700, color: theme.textPrimary }}>Portfolio Summary</span>
          </div>
          <div style={{ flex: 1, overflow: "auto" }}>
            {port.loading && !shownPortfolio ? (
              <Loading lines={2} />
            ) : !shownPortfolio ? (
              port.status === 404 ? (
                <div data-testid="portfolio-empty-state" style={{ padding: "var(--s-2)" }}>
                  <h3>Nothing here yet</h3>
                  <p>Run the Stockpy pipeline to produce data, then pull to refresh.</p>
                </div>
              ) : (
                <ErrorState message={port.error ?? "No data"} status={port.status} onRetry={port.reload} />
              )
            ) : (
              <div>
                {portfolioIsOffline && (
                  <Notice
                    variant="warn"
                    style={{ marginBottom: "var(--s-3)", fontSize: "var(--t-caption)" }}
                    data-testid="portfolio-offline-warning"
                  >
                    Offline: using cached data. <button onClick={port.reload} style={{ background: "none", border: "none", color: theme.accent, cursor: "pointer", textDecoration: "underline", padding: 0 }}>Retry</button>
                  </Notice>
                )}
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                  <div className="num" style={{ fontSize: 24, fontWeight: 800 }}>
                    {fmtUsd(shownPortfolio.total_equity)}
                  </div>
                  <div style={{ display: 'flex', gap: 'var(--s-1)' }}>
                    <button
                      className="btn"
                      onClick={port.reload}
                      style={{ fontSize: 10, padding: "var(--s-0-5) var(--s-1-5)" }}
                      data-testid="portfolio-refresh-btn"
                    >
                      Refresh
                    </button>
                  </div>
                </div>
                <div className="num" style={{ color: shownPortfolio.total_unrealized_pl == null ? undefined : shownPortfolio.total_unrealized_pl >= 0 ? theme.growth : theme.decline, fontSize: "var(--t-body)", marginBottom: "var(--s-3)" }}
                  title={shownPortfolio.total_unrealized_pl == null ? `Unavailable: ${shownPortfolio.unrealized_pl_missing_count ?? "some"} position(s) have no live price` : undefined}>
                  {fmtSignedUsd(shownPortfolio.total_unrealized_pl)} unrealized
                </div>
                <div className="tiles">
                  <Tile label="Buying Power" value={fmtUsd(shownPortfolio.buying_power)} />
                  <Tile label="Positions" value={shownPortfolio.position_count} />
                </div>
                <PortfolioPieChart positions={shownPortfolio.positions} />
              </div>
            )}
          </div>
        </div>

        {/* Account Performance */}
        <div
          key="performance"
          className="card card-pad dashboard-widget-full"
          style={{
            display: "flex",
            flexDirection: "column",
            border: `1px solid ${theme.borderStrong}`,
            height: "100%",
          }}
          data-testid={`widget-performance-curve`}
        >
          <div className="drag-handle" style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            borderBottom: `1px solid ${theme.border}`,
            paddingBottom: 8,
            marginBottom: "var(--s-3)",
          }}>
            <span style={{ fontWeight: 700, color: theme.textPrimary }}>Account Performance</span>
          </div>
          <div style={{ flex: 1, overflow: "auto", display: "flex", flexDirection: "column" }}>
            {equity.loading ? (
              <div className="skeleton" style={{ height: 150 }} />
            ) : Array.isArray(equityCurve) && equityCurve.length > 0 ? (
              <AccountPerformanceChart data={equityCurve} />
            ) : (
              <AccountPerformanceChart data={[]} />
            )}
            <div style={{ marginTop: "var(--s-2)" }}>
              <RangeToggle value={range} onChange={setRange} />
            </div>
          </div>
        </div>

        {/* Activity Feed */}
        <div
          key="activity"
          className="card card-pad dashboard-widget-wide"
          style={{
            display: "flex",
            flexDirection: "column",
            border: `1px solid ${theme.borderStrong}`,
            height: "100%",
          }}
          data-testid={`widget-activity-feed`}
        >
          <div className="drag-handle" style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            borderBottom: `1px solid ${theme.border}`,
            paddingBottom: 8,
            marginBottom: "var(--s-3)",
          }}>
            <span style={{ fontWeight: 700, color: theme.textPrimary }}>Activity Feed</span>
          </div>
          <div style={{ flex: 1, overflow: "auto" }}>
            <ActivityFeed limit={5} />
          </div>
        </div>

        {/* Top Pilots + compare moved to the Pilots marketplace ("Top
            Performers" rail) and the Compare screen; this card points there. */}
        <div className="card card-pad" style={{ border: `1px solid ${theme.borderStrong}` }} data-testid="widget-top-pilots-link">
          <div style={{ fontWeight: 700, marginBottom: "var(--s-1)" }}>Top Pilots</div>
          <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
            Ranked strategies live on <Link to="/marketplace">Pilots → Top Performers</Link>; pick several to{" "}
            <Link to="/compare">compare</Link>.
          </div>
        </div>

        {/* NotebookML Export */}
        <div
          key="notebook"
          className="card card-pad"
          style={{
            display: "flex",
            flexDirection: "column",
            border: `1px solid ${theme.borderStrong}`,
            height: "100%",
          }}
          data-testid={`widget-notebook-export`}
        >
          <div className="drag-handle" style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            borderBottom: `1px solid ${theme.border}`,
            paddingBottom: 8,
            marginBottom: "var(--s-3)",
          }}>
            <span style={{ fontWeight: 700, color: theme.textPrimary }}>NotebookML Export</span>
          </div>
          <div style={{ flex: 1, overflow: "auto" }}>
            <NotebookMLExport portfolio={port.data} />
          </div>
        </div>
      </div>

    </div>
  );
}
