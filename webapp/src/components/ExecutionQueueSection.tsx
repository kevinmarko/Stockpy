import { useState } from "react";
import { Link } from "react-router";
import { api } from "../api/client";
import { useApi } from "../hooks/useApi";
import { useMutation } from "../hooks/useMutation";
import { useExecutionMode } from "../hooks/useExecutionMode";
import type { ExecutionQueue, ExecutionQueueIntent, DecisionCreateRequest } from "../api/types";
import { Chip, EmptyState, ErrorState, Loading, StaleDataNotice, Notice } from "./ui";
import { timeAgo } from "../format";
import { theme, alpha } from "../theme";
import { ChevronDown, ChevronRight, Check, X } from "lucide-react";
import { SignalContributionPanel } from "./SignalContributionPanel";
import { ExplainTickerButton } from "./ExplainTickerButton";

/**
 * Read-only view of the gated Robinhood execution queue
 * (`output/execution_queue.json` via GET /execution-queue). This is
 * deliberately NOT an order-placement UI: per execution/queue_builder.py's
 * module contract, only a live Claude Code agent session (the
 * robinhood-execution skill, paper-first with per-trade confirmation) ever
 * calls the Robinhood MCP's place_equity_order tool — there is no server-side
 * path for this component to trigger a real order even if it wanted to.
 *
 * Shared between the Commands screen and the Agentic Trading screen — lifted
 * out of Commands.tsx so the queue view isn't duplicated across both.
 */
export function ExecutionQueueSection({ refreshToken = 0 }: { refreshToken?: number } = {}) {
  const [isQueueMinimized, setIsQueueMinimized] = useState(false);
  const [filterAction, setFilterAction] = useState("ALL");
  const [filterFollowType, setFilterFollowType] = useState("ALL");
  const [filterStatus, setFilterStatus] = useState("ALL");
  const [minConviction, setMinConviction] = useState(0);

  const { data, loading, error, status, stale, cachedAt, reload } =
    useApi<ExecutionQueue>(
      () =>
        api.getExecutionQueue({
          action: filterAction,
          follow_type: filterFollowType,
          status_filter: filterStatus,
          min_conviction: minConviction > 0 ? minConviction / 100 : 0,
        }),
      [filterAction, filterFollowType, filterStatus, minConviction, refreshToken]
    );
  const filtersActive =
    filterAction !== "ALL" || filterFollowType !== "ALL" || filterStatus !== "ALL" || minConviction > 0;

  return (
    <div style={{ marginTop: 40 }} className="card card-pad">
      {/*
        "drag-handle" had a role in the old customizable grid layout. It is now
        mostly obsolete beyond the global `.drag-handle { cursor: default !important; }`
        rule in index.css, but is retained for layout consistency. The minimize button
        below is guarded against the drag capture this class used to enable.
      */}
      <div className="rail-head drag-handle" style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
        <div>
          <h2 style={{ margin: 0, fontSize: "var(--t-title)" }}>Robinhood execution queue</h2>
        </div>
        <button
          onClick={() => setIsQueueMinimized((prev) => !prev)}
          className="btn btn-neutral"
          style={{ padding: "4px 10px", fontSize: "var(--t-caption)" }}
          title={isQueueMinimized ? "Expand Queue" : "Minimize Queue"}
          onMouseDown={(e) => e.stopPropagation()}
          onTouchStart={(e) => e.stopPropagation()}
        >
          {isQueueMinimized ? "Expand ▲" : "Minimize ▼"}
        </button>
      </div>
      <p style={{ color: theme.textSecondary, marginTop: "var(--s-1)", marginBottom: "var(--s-3)" }}>
        What's currently staged to trade. To place any of these, ask me in Claude
        Code — I'll run the paper-first, per-trade-confirmed Robinhood flow
        (skills/robinhood-execution). Nothing here is ever placed automatically.
      </p>

      {/* Multi-attribute Filter Controls Bar */}
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          gap: "var(--s-3)",
          padding: "var(--s-2-5) var(--s-3)",
          marginBottom: "var(--s-4)",
          background: theme.surface,
          border: `1px solid ${theme.border}`,
          borderRadius: "var(--r-sm)",
          fontSize: "var(--t-caption)",
        }}
      >
        <span style={{ fontWeight: 600, color: theme.textPrimary }}>Filters:</span>

        {/* Side Filter */}
        <div style={{ display: "flex", alignItems: "center", gap: "var(--s-1-5)" }}>
          <label htmlFor="queue-filter-side" style={{ color: theme.textSecondary }}>Side:</label>
          <select
            id="queue-filter-side"
            value={filterAction}
            onChange={(e) => setFilterAction(e.target.value)}
            style={{
              background: theme.base,
              color: theme.textPrimary,
              border: `1px solid ${theme.border}`,
              borderRadius: "var(--r-sm)",
              padding: "3px 8px",
              fontSize: "var(--t-caption)",
            }}
          >
            <option value="ALL">All Sides</option>
            <option value="BUY">BUY</option>
            <option value="SELL">SELL</option>
          </select>
        </div>

        {/* Strategy Filter — options are the REAL attribution values present in
            the queue (advisory / composed / a followed Pilot's id), read from
            `available_follow_types` (always the unfiltered set, so this list
            stays stable across filter changes). Never a hardcoded guess at
            pilot names — those vary per-operator. */}
        <div style={{ display: "flex", alignItems: "center", gap: "var(--s-1-5)" }}>
          <label htmlFor="queue-filter-strategy" style={{ color: theme.textSecondary }}>Strategy:</label>
          <select
            id="queue-filter-strategy"
            value={filterFollowType}
            onChange={(e) => setFilterFollowType(e.target.value)}
            style={{
              background: theme.base,
              color: theme.textPrimary,
              border: `1px solid ${theme.border}`,
              borderRadius: "var(--r-sm)",
              padding: "3px 8px",
              fontSize: "var(--t-caption)",
            }}
          >
            <option value="ALL">All Strategies</option>
            {(data?.available_follow_types ?? []).map((ft) => (
              <option key={ft} value={ft}>
                {formatFollowType(ft)}
              </option>
            ))}
          </select>
        </div>

        {/* Status Filter */}
        <div style={{ display: "flex", alignItems: "center", gap: "var(--s-1-5)" }}>
          <label htmlFor="queue-filter-status" style={{ color: theme.textSecondary }}>Status:</label>
          <select
            id="queue-filter-status"
            value={filterStatus}
            onChange={(e) => setFilterStatus(e.target.value)}
            style={{
              background: theme.base,
              color: theme.textPrimary,
              border: `1px solid ${theme.border}`,
              borderRadius: "var(--r-sm)",
              padding: "3px 8px",
              fontSize: "var(--t-caption)",
            }}
          >
            <option value="ALL">All Statuses</option>
            <option value="Blocked">Blocked</option>
            <option value="Ready">Ready</option>
          </select>
        </div>

        {/* Min Conviction Range Slider */}
        <div style={{ display: "flex", alignItems: "center", gap: "var(--s-1-5)", minWidth: 180 }}>
          <label htmlFor="queue-filter-min-conviction" style={{ color: theme.textSecondary }}>
            Min Conviction: {minConviction}%
          </label>
          <input
            id="queue-filter-min-conviction"
            type="range"
            min="0"
            max="100"
            step="5"
            value={minConviction}
            onChange={(e) => setMinConviction(Number(e.target.value))}
            style={{ flex: 1, accentColor: theme.accent }}
          />
        </div>
      </div>

      {!isQueueMinimized && (
        <>
          {stale && <StaleDataNotice cachedAt={cachedAt} onRetry={reload} />}
          {loading && !data && <Loading lines={2} />}
          {error && !data && <ErrorState message={error} status={status} onRetry={reload} />}
          {!error && data && (
            data.intents.length === 0 ? (
              <EmptyState
                title="No queued orders"
                hint={
                  data.reason ??
                  (filtersActive
                    ? "No execution items match the selected filter criteria."
                    : "The execution queue is empty.")
                }
              />
            ) : (
              <div>
                <div style={{ display: "flex", gap: "var(--s-2)", flexWrap: "wrap", marginBottom: "var(--s-3)" }}>
                  <ModeBadge mode={data.mode} />
                  {data.kill_switch_active && <Chip label="Kill switch ACTIVE" tone="decline" />}
                  {data.stale && <Chip label="Queue is stale" tone="caution" />}
                  <Chip label={`${data.n_placeable}/${data.n_intents} placeable`} tone="muted" />
                  <Chip label={`as of ${timeAgo(data.generated_at)}`} tone="muted" />
                </div>
                <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
                  {data.intents.map((intent) => (
                    <IntentRow key={intent.client_order_id || `${intent.symbol}-${intent.side}`} intent={intent} mode={data.mode} queueGeneratedAt={data.generated_at} />
                  ))}
                </div>
              </div>
            )
          )}
        </>
      )}
    </div>
  );
}

/** Title-cases a real `follow_type` value ("trend-following" -> "Trend Following")
 * for display — the underlying filter value stays the raw string. */
function formatFollowType(value: string): string {
  return value
    .split(/[-_]/)
    .filter(Boolean)
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ");
}

export function ModeBadge({ mode }: { mode: string }) {
  const tone = mode === "live" ? "decline" : mode === "review" ? "caution" : "muted";
  return (
    <Chip
      label={`Robinhood: ${mode}`}
      tone={tone}
      title="Robinhood execution-queue mode (ROBINHOOD_EXECUTION_MODE): off / review / live. 'live' means queued intents that pass every gate may be placed on the real Robinhood account via the robinhood-execution skill."
    />
  );
}

function IntentRow({ intent, mode, queueGeneratedAt }: { intent: ExecutionQueueIntent; mode: string; queueGeneratedAt: string | null }) {
  const [expanded, setExpanded] = useState(false);
  const [reviewed, setReviewed] = useState<"acted" | "passed" | null>(null);
  const { advisoryOnly } = useExecutionMode();
  const logDecision = useMutation(
    (body: DecisionCreateRequest) => api.logDecision(body)
  );

  const size =
    intent.qty !== null
      ? `${intent.qty} sh`
      : intent.target_notional !== null
      ? `$${intent.target_notional.toLocaleString()}`
      : "—";

  const handleReview = (actionTaken: "acted" | "passed") => {
    logDecision.run({
      symbol: intent.symbol,
      action_taken: actionTaken,
      signal_action: intent.action,
      conviction: intent.conviction,
      notes: actionTaken === "acted"
        ? `Reviewed and marked for execution via queue (mode: ${mode})`
        : `Passed on queued ${intent.action} intent`,
      signal_ts: queueGeneratedAt ?? new Date().toISOString(),
    });
    setReviewed(actionTaken);
  };

  return (
    <div
      data-testid="execution-intent-row"
      className="intent-card-mobile"
      style={{
        padding: "var(--s-2-5) var(--s-3)",
        background: reviewed ? alpha(theme.surface, "88") : theme.surface,
        border: `1px solid ${reviewed ? theme.borderStrong : theme.border}`,
        borderRadius: "var(--r-sm)",
        opacity: reviewed ? 0.7 : 1,
        transition: "opacity 0.2s ease, background 0.2s ease",
      }}
    >
      {/* Summary row — always visible */}
      <div
        style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap", cursor: "pointer" }}
        onClick={() => setExpanded((v) => !v)}
        role="button"
        tabIndex={0}
        aria-expanded={expanded}
        aria-label={`Toggle details for ${intent.symbol}`}
        onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setExpanded((v) => !v); } }}
      >
        <span style={{ color: theme.textMuted, display: "flex", alignItems: "center" }}>
          {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        </span>
        <Link
          to={`/symbol/${encodeURIComponent(intent.symbol)}`}
          style={{ fontWeight: 700, color: theme.textPrimary, textDecoration: "none" }}
          onClick={(e) => e.stopPropagation()}
          onKeyDown={(e) => e.stopPropagation()}
        >
          {intent.symbol}
        </Link>
        <ExplainTickerButton symbol={intent.symbol} />
        <span style={{ color: intent.action === "BUY" ? theme.growth : theme.decline, fontWeight: 600, fontSize: "var(--t-caption)" }}>
          {intent.action}
        </span>
        <span style={{ color: theme.textSecondary, fontSize: "var(--t-caption)" }}>{size}</span>
        {intent.conviction !== null && (
          <span style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
            conviction {(intent.conviction * 100).toFixed(0)}%
          </span>
        )}
        {intent.follow_type && (
          <Chip label={formatFollowType(intent.follow_type)} tone="muted" />
        )}
        <span style={{ marginLeft: "auto", display: "flex", gap: "var(--s-2)", alignItems: "center" }}>
          {reviewed && (
            <Chip label={reviewed === "acted" ? "✓ Reviewed" : "✗ Passed"} tone={reviewed === "acted" ? "growth" : "muted"} />
          )}
          {intent.allow_place ? (
            <Chip label="Ready to place" tone="growth" />
          ) : (
            <Chip label="Blocked" tone="caution" />
          )}
        </span>
      </div>

      {/* Gate reasons — always shown for blocked intents */}
      {!intent.allow_place && intent.gate_reasons.length > 0 && (
        <div style={{ color: theme.caution, fontSize: "var(--t-caption)", marginTop: "var(--s-1)", paddingLeft: 22 }}>
          {intent.gate_reasons.join(", ")}
        </div>
      )}

      {/* Expanded rationale drawer */}
      {expanded && (
        <div
          style={{
            marginTop: "var(--s-3)",
            paddingTop: "var(--s-3)",
            borderTop: `1px solid ${theme.border}`,
          }}
        >
          {/* Rationale */}
          {intent.rationale && (
            <div style={{ marginBottom: "var(--s-3)" }}>
              <div style={{ fontSize: "var(--t-micro)", fontWeight: 600, color: theme.textMuted, textTransform: "uppercase", letterSpacing: "0.05em", marginBottom: "var(--s-1)" }}>
                AI Rationale
              </div>
              <div style={{ color: theme.textSecondary, fontSize: "var(--t-caption)", lineHeight: 1.5, whiteSpace: "pre-wrap" }}>
                {intent.rationale}
              </div>
            </div>
          )}

          {/* Metadata row */}
          <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-3)", fontSize: "var(--t-micro)", color: theme.textMuted, marginBottom: "var(--s-3)" }}>
            {intent.follow_type && <span><strong>Attribution:</strong> {formatFollowType(intent.follow_type)}</span>}
            {intent.strategy && <span><strong>Strategy:</strong> {intent.strategy}</span>}
            {intent.sources && intent.sources.length > 0 && (
              <span><strong>Sources:</strong> {intent.sources.join(", ")}</span>
            )}
            {intent.proposed_price != null && (
              <span><strong>Proposed price:</strong> ${intent.proposed_price.toFixed(2)}</span>
            )}
            {intent.client_order_id && <span><strong>Order ID:</strong> {intent.client_order_id}</span>}
            {queueGeneratedAt && <span><strong>Generated:</strong> {timeAgo(queueGeneratedAt)}</span>}
          </div>

          {/* Signal Contribution Panel */}
          <div style={{ marginBottom: "var(--s-4)" }}>
            <SignalContributionPanel symbol={intent.symbol} compact />
          </div>

          {/* Action buttons — gated by execution mode */}
          {!reviewed && (
            <div
              style={{
                padding: "var(--s-3)",
                borderRadius: "var(--r-sm)",
                background: advisoryOnly ? "rgba(245, 158, 11, 0.06)" : "rgba(220, 38, 38, 0.05)",
                border: `1px solid ${advisoryOnly ? theme.caution : theme.decline}`,
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                flexWrap: "wrap",
                gap: "var(--s-3)",
              }}
            >
              <div>
                <div style={{ color: theme.textPrimary, fontWeight: 700, fontSize: "var(--t-caption)", marginBottom: 4 }}>
                  {advisoryOnly ? "Paper Review" : "Operator Review Required"}
                </div>
                <div style={{ color: theme.textSecondary, fontSize: "var(--t-caption)" }}>
                  {advisoryOnly
                    ? "Advisory mode — reviewing logs your intent. No orders are placed."
                    : "To execute, run the robinhood-execution skill in Claude Code after marking as reviewed."}
                </div>
              </div>
              <div style={{ display: "flex", gap: "var(--s-2)" }}>
                <button
                  className="btn"
                  disabled={logDecision.pending}
                  onClick={() => handleReview("passed")}
                  style={{
                    padding: "8px 16px",
                    borderRadius: "var(--r-sm)",
                    background: "transparent",
                    color: theme.textSecondary,
                    fontWeight: 600,
                    border: `1px solid ${theme.border}`,
                    cursor: "pointer",
                    fontSize: "var(--t-caption)",
                    display: "flex",
                    alignItems: "center",
                    gap: 6,
                    minHeight: 44,
                  }}
                >
                  <X size={14} /> Pass
                </button>
                <button
                  className="btn"
                  disabled={logDecision.pending}
                  onClick={() => handleReview("acted")}
                  style={{
                    padding: "8px 16px",
                    borderRadius: "var(--r-sm)",
                    background: "transparent",
                    color: theme.growth,
                    fontWeight: 700,
                    border: `1px solid ${theme.growth}`,
                    cursor: "pointer",
                    fontSize: "var(--t-caption)",
                    display: "flex",
                    alignItems: "center",
                    gap: 6,
                    minHeight: 44,
                  }}
                >
                  <Check size={14} /> Mark as Reviewed
                </button>
              </div>
            </div>
          )}
          {logDecision.error && (
            <Notice variant="warn" style={{ marginTop: "var(--s-2)" }}>
              Failed to log decision: {String(logDecision.error)}
            </Notice>
          )}
        </div>
      )}
    </div>
  );
}
