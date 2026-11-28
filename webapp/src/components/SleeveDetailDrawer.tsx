import { useEffect, useId, useMemo, useRef, type ReactNode } from "react";
import { Link } from "react-router";
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../api/client";
import type {
  DiagnosticCard,
  ExperimentCurvePoint,
  ExperimentDetail,
  ExperimentRow,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { fmtDate, fmtDateTime, fmtNum, fmtPct, fmtUsd } from "../format";
import { theme } from "../theme";
import { chartAxisLine, chartAxisTick, chartCursorProps, chartGridProps, chartTooltipStyle } from "./charts";
import { fmtAdvShare } from "./paper/FillDetail";
import { Loading, Notice } from "./ui";

/**
 * SleeveDetailDrawer — the per-sleeve drawer opened from an Experiments leaderboard row.
 *
 * A native modal `<dialog>` opened with `showModal()`: the platform supplies the dialog role,
 * modality, focus trap, Escape handling and top-layer stacking, so there is deliberately NO
 * `role="dialog"` / `aria-modal` here. Its accessible name comes from `aria-labelledby` on the
 * heading. `closedby="any"` (light dismiss: Escape, backdrop click) is a progressive
 * enhancement set through an attribute because TypeScript's JSX types don't know it yet; a
 * backdrop-click handler covers browsers that ignore it. Only the `close` event is synced to
 * the parent's state (it fires after the dialog has closed and the platform restored focus; a
 * `cancel` listener would unmount the dialog first and leave focus on <body>), and the parent
 * restores focus to the row button that opened it.
 *
 * Rendered only while a sleeve is selected (mount → `showModal()`), so it never holds stale
 * detail for a previous sleeve.
 */

export type CheckGlyph = "●" | "▲" | "—";

interface EdgeCheck {
  key: string;
  label: string;
  glyph: CheckGlyph;
  text: string;
}

const GLYPH_COLOR: Record<CheckGlyph, string> = {
  "●": theme.growth,
  "▲": theme.caution,
  "—": theme.textMuted,
};

const GLYPH_WORD: Record<CheckGlyph, string> = { "●": "met", "▲": "not met", "—": "not measurable" };

/** Pure: the "Is the edge real?" checklist. Exported for the tests. */
export function buildEdgeChecks(
  row: ExperimentRow,
  detail: ExperimentDetail | null,
  ic: { card: DiagnosticCard | null; error: string | null; loading: boolean }
): EdgeCheck[] {
  const out: EdgeCheck[] = [];

  // 1. Sample reached.
  if (row.n_needed == null) {
    out.push({
      key: "sample",
      label: "Sample reached",
      glyph: "—",
      text: row.eta_reason ?? "No registered minimum sample for this sleeve.",
    });
  } else if (row.n_unit !== "trades" || row.progress == null) {
    out.push({
      key: "sample",
      label: "Sample reached",
      glyph: "—",
      text: `${fmtNum(row.n_closed, 0)} closed against ${row.n_needed} ${row.n_unit ?? "units"}: not the same unit, so no progress is computed.`,
    });
  } else {
    const reached = row.progress >= 1;
    out.push({
      key: "sample",
      label: "Sample reached",
      glyph: reached ? "●" : "▲",
      text: `${fmtNum(row.n_closed, 0)} of ${row.n_needed} ${row.n_unit} closed${row.n_needed_basis ? ` (${row.n_needed_basis})` : ""}.`,
    });
  }

  // 2. Independence (main_pipeline only).
  const ind = detail?.independence;
  if (row.family !== "main_pipeline") {
    out.push({
      key: "independence",
      label: "Independence",
      glyph: "—",
      text: ind?.reason ?? "Measured for the main pipeline only.",
    });
  } else if (!ind || ind.effective_n == null) {
    out.push({
      key: "independence",
      label: "Independence",
      glyph: "—",
      text: ind?.reason ?? (detail ? "Not measured." : "Detail not loaded."),
    });
  } else {
    const text = `${fmtNum(ind.effective_n, 0)} effective of ${fmtNum(ind.n, 0)} trades.`;
    out.push(
      row.n_needed == null
        ? { key: "independence", label: "Independence", glyph: "—", text: `${text} No target to compare against.` }
        : {
            key: "independence",
            label: "Independence",
            glyph: ind.effective_n >= row.n_needed ? "●" : "▲",
            text: `${text} Target is ${row.n_needed}.`,
          }
    );
  }

  // 3. Panel IC agreement (module sleeves).
  if (row.family !== "module_sleeve" || row.status === "control") {
    out.push({
      key: "ic",
      label: "Panel IC agreement",
      glyph: "—",
      text: "Applies to module sleeves only.",
    });
  } else if (ic.loading && !ic.card) {
    out.push({ key: "ic", label: "Panel IC agreement", glyph: "—", text: "Loading the cross-check." });
  } else if (!ic.card || !ic.card.available) {
    out.push({
      key: "ic",
      label: "Panel IC agreement",
      glyph: "—",
      text: ic.card?.reason ?? ic.error ?? "The sleeve-vs-IC diagnostic is unavailable.",
    });
  } else {
    const name = row.sleeve_id.replace(/^module\//, "");
    const modules = (ic.card.detail?.modules ?? []) as Array<Record<string, unknown>>;
    const m = Array.isArray(modules) ? modules.find((x) => x.module === name) : undefined;
    if (!m) {
      out.push({ key: "ic", label: "Panel IC agreement", glyph: "—", text: "This module is not in the cross-check window." });
    } else if (m.comparable !== true || typeof m.ic_mean !== "number") {
      // Nothing was compared (no IC, or no sleeve expectancy to put beside it): never "met".
      out.push({
        key: "ic",
        label: "Panel IC agreement",
        glyph: "—",
        text:
          [m.sleeve_reason, m.ic_reason].filter((r): r is string => typeof r === "string" && r !== "").join(" ") ||
          "Not comparable: the sleeve and the panel IC were not both measured.",
      });
    } else {
      const flags = Array.isArray(m.flags) ? (m.flags as string[]) : [];
      out.push({
        key: "ic",
        label: "Panel IC agreement",
        glyph: flags.length === 0 ? "●" : "▲",
        text:
          flags.length === 0
            ? `Mean IC ${fmtNum(m.ic_mean, 3)}; no disagreement flags.`
            : `Mean IC ${fmtNum(m.ic_mean, 3)}; flagged: ${flags.join(", ")}.`,
      });
    }
  }

  // 4. Paper vs backtest (forward tests only).
  const bt = detail?.backtest;
  if (row.family !== "forward_test") {
    out.push({
      key: "backtest",
      label: "Paper vs backtest",
      glyph: "—",
      text: bt?.reason ?? "Compared for forward tests only.",
    });
  } else if (!bt || bt.sharpe == null) {
    out.push({
      key: "backtest",
      label: "Paper vs backtest",
      glyph: "—",
      text: bt?.reason ?? (detail ? "No backtest Sharpe recorded." : "Detail not loaded."),
    });
  } else if (row.sharpe_proxy == null) {
    out.push({
      key: "backtest",
      label: "Paper vs backtest",
      glyph: "—",
      text: `Backtest Sharpe ${fmtNum(bt.sharpe)}; paper Sharpe not yet measurable${row.metrics_reason ? ` (${row.metrics_reason})` : ""}.`,
    });
  } else {
    out.push({
      key: "backtest",
      label: "Paper vs backtest",
      glyph: row.sharpe_proxy >= bt.sharpe ? "●" : "▲",
      text: `Paper Sharpe proxy ${fmtNum(row.sharpe_proxy)} against backtest ${fmtNum(bt.sharpe)}.`,
    });
  }
  return out;
}

interface CurveRow {
  ts: string;
  equity: number | null;
  control: number | null;
}

/** Line the two curves up by sequence, not by timestamp: two closes can share a timestamp and
 * must stay two points. Points without a timestamp are dropped (the backend counts them in
 * `curve_skipped`). Rows are ordered by time (stable, so equal timestamps keep their order). */
export function mergeCurves(equity: ExperimentCurvePoint[], control: ExperimentCurvePoint[]): CurveRow[] {
  const eq = equity.filter((p): p is ExperimentCurvePoint & { ts: string } => p.ts != null);
  const ct = control.filter((p): p is ExperimentCurvePoint & { ts: string } => p.ts != null);
  // Each point becomes its own row so a shared timestamp never collapses two closes.
  const rows: CurveRow[] = [
    ...eq.map((p) => ({ ts: p.ts, equity: p.cum_realized_pnl, control: null as number | null })),
    ...ct.map((p) => ({ ts: p.ts, equity: null as number | null, control: p.cum_realized_pnl })),
  ];
  return rows
    .map((r, i) => ({ r, i, t: Date.parse(r.ts) }))
    .sort((a, b) => (Number.isNaN(a.t) || Number.isNaN(b.t) ? a.i - b.i : a.t - b.t || a.i - b.i))
    .map((x) => x.r);
}

function Section({ title, children, testId }: { title: string; children: ReactNode; testId?: string }) {
  return (
    <section style={{ marginBottom: "var(--s-5)" }} data-testid={testId}>
      <h3 style={{ fontSize: "var(--t-subhead)", margin: "0 0 var(--s-2)", color: theme.textPrimary }}>{title}</h3>
      {children}
    </section>
  );
}

export function SleeveDetailDrawer({ row, onClose }: { row: ExperimentRow; onClose: () => void }) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const headingId = useId();
  const detailQ = useApi<ExperimentDetail>(() => api.getExperimentDetail(row.sleeve_id), [row.sleeve_id]);
  const isModule = row.family === "module_sleeve" && row.status !== "control";
  const icQ = useApi<DiagnosticCard | null>(
    () => (isModule ? api.getDiagnostic("sleeve_ic") : Promise.resolve(null)),
    [row.sleeve_id, isModule]
  );

  const onCloseRef = useRef(onClose);
  const closedRef = useRef(false);
  useEffect(() => {
    onCloseRef.current = onClose;
  });

  // The parent hears about a close once, whichever of the button / backdrop / `close` event gets there first.
  const fireClose = () => {
    if (closedRef.current) return;
    closedRef.current = true;
    onCloseRef.current();
  };

  // Open as a native modal on mount; light dismiss + event sync.
  useEffect(() => {
    const dlg = dialogRef.current;
    if (!dlg) return;
    dlg.setAttribute("closedby", "any");
    if (!dlg.open && typeof dlg.showModal === "function") dlg.showModal();
    const sync = () => fireClose();
    dlg.addEventListener("close", sync);
    return () => {
      dlg.removeEventListener("close", sync);
    };
  }, []);

  const requestClose = () => {
    const dlg = dialogRef.current;
    if (dlg?.open) dlg.close();
    fireClose();
  };

  const detail = detailQ.currentData;
  const checks = useMemo(
    () =>
      buildEdgeChecks(row, detail, {
        card: icQ.currentData ?? null,
        error: icQ.error,
        loading: icQ.loading,
      }),
    [row, detail, icQ.currentData, icQ.error, icQ.loading]
  );
  const curve = useMemo(
    () => (detail ? mergeCurves(detail.equity_curve, detail.control_curve ?? []) : []),
    [detail]
  );
  // A rule/shadow/lab arm whose read is not frozen: the backend returns no trades or curve, only a reason.
  const hidden =
    !!detail &&
    detail.available &&
    !!detail.reason &&
    detail.trades.length === 0 &&
    detail.equity_curve.length === 0 &&
    (row.family === "rule_arm" || row.family === "shadow_arm" || row.family === "lab");
  const hasControlCurve = !!detail && !!detail.control_curve && detail.control_curve.length > 0;

  return (
    <dialog
      ref={dialogRef}
      className="sleeve-drawer"
      aria-labelledby={headingId}
      data-testid="sleeve-drawer"
      onClick={(e) => {
        // Backdrop click (the click target is the dialog itself, outside its content box).
        if (e.target === dialogRef.current) requestClose();
      }}
    >
      <div className="sleeve-drawer-body">
        <header style={{ display: "flex", alignItems: "flex-start", gap: "var(--s-3)", marginBottom: "var(--s-4)" }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <h2 id={headingId} style={{ margin: 0, fontSize: "var(--t-title)", overflowWrap: "anywhere" }}>
              {row.sleeve_id}
            </h2>
            <div className="muted" style={{ fontSize: "var(--t-footnote)" }}>
              {row.family.replace(/_/g, " ")} · {row.ledger} ledger
            </div>
          </div>
          <button type="button" className="btn" onClick={requestClose} data-testid="sleeve-drawer-close">
            Close
          </button>
        </header>

        <Section title="Key numbers" testId="sleeve-key-tiles">
          <div className="tiles">
            <KeyTile label="Closed" value={fmtNum(row.n_closed, 0)} />
            <KeyTile label="Open" value={fmtNum(row.n_open, 0)} />
            <KeyTile label="Win rate" value={fmtPct(row.win_rate, 1, { fromFraction: true })} />
            <KeyTile label="Expectancy" value={fmtPct(row.expectancy_pct, 2, { fromFraction: true, signed: true })} />
            <KeyTile label="Sharpe proxy" value={fmtNum(row.sharpe_proxy)} />
            <KeyTile label="Realized P&L" value={fmtUsd(row.total_realized_pnl)} />
            <KeyTile
              label="vs control"
              value={fmtPct(row.control?.excess_pct, 2, { fromFraction: true, signed: true })}
            />
            <KeyTile label="Budget" value={fmtUsd(row.budget)} />
          </div>
          {row.metrics_reason && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "var(--s-2) 0 0" }}>
              {row.metrics_reason}
            </p>
          )}
          {row.control?.reason && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "var(--s-1) 0 0" }}>
              vs control: {row.control.reason}
            </p>
          )}
        </Section>

        {detailQ.loading && !detail ? (
          <Loading lines={3} />
        ) : detailQ.error && !detail ? (
          <p className="muted" data-testid="sleeve-detail-error">
            Couldn’t load this sleeve’s detail: {detailQ.error}
          </p>
        ) : detail && !detail.available ? (
          <p className="muted" data-testid="sleeve-detail-unavailable">
            Detail unavailable{detail.reason ? `: ${detail.reason}` : "."}
          </p>
        ) : null}

        {hidden && detail && (
          <Notice variant="info" style={{ marginBottom: "var(--s-3)" }} data-testid="sleeve-hidden-notice">
            <span>No curve or trades are shown for this arm. {detail.reason}</span>
          </Notice>
        )}
        {detail?.m1_blinding?.blinded && (
          <Notice variant="info" style={{ marginBottom: "var(--s-3)" }} data-testid="sleeve-m1-blinding-notice">
            <span>
              M1 is collecting: these trades and curves cover trips entered on or before{" "}
              {detail.m1_blinding.as_of_cutoff ?? "M1's cutoff"} only (already seen).{" "}
              {detail.m1_blinding.n_withheld ?? 0} later close(s) are M1&apos;s sample and stay hidden until its read is frozen.
            </span>
          </Notice>
        )}
        {!hidden && detail && detail.available && detail.reason && (
          <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "0 0 var(--s-3)" }} data-testid="sleeve-detail-reason">
            {detail.reason}
          </p>
        )}

        {!hidden && (
        <Section title="Equity vs control" testId="sleeve-equity-section">
          {curve.length === 0 ? (
            <p className="muted" data-testid="sleeve-equity-empty" style={{ margin: 0 }}>
              {detail && !detail.available
                ? "No curve: detail unavailable."
                : detail
                  ? "No closed trades to draw yet."
                  : "—"}
            </p>
          ) : (
            <div
              role="img"
              aria-label={`Cumulative realized P&L of ${row.sleeve_id}${hasControlCurve ? " against its control" : ""}`}
              style={{ width: "100%", height: 200 }}
              data-testid="sleeve-equity-chart"
            >
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={curve} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
                  <CartesianGrid {...chartGridProps} />
                  <XAxis dataKey="ts" tickFormatter={(v: string) => fmtDate(v)} tick={chartAxisTick} {...chartAxisLine} />
                  <YAxis tick={chartAxisTick} {...chartAxisLine} width={48} tickFormatter={(v: number) => fmtUsd(v, { compact: true })} />
                  <Tooltip
                    contentStyle={chartTooltipStyle}
                    cursor={chartCursorProps}
                    formatter={(v: unknown) => fmtUsd(typeof v === "number" ? v : null)}
                    labelFormatter={(v: unknown) => fmtDateTime(String(v))}
                  />
                  <Legend />
                  <Line type="stepAfter" dataKey="equity" name={row.sleeve_id} stroke={theme.accent} strokeWidth={2} dot={false} connectNulls />
                  {hasControlCurve && (
                    <Line type="stepAfter" dataKey="control" name="Control" stroke={theme.textMuted} strokeWidth={2} strokeDasharray="4 4" dot={false} connectNulls />
                  )}
                </LineChart>
              </ResponsiveContainer>
            </div>
          )}
          {detail && !detail.control_curve && detail.control_curve_reason && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "var(--s-1-5) 0 0" }} data-testid="sleeve-control-curve-reason">
              Control curve: {detail.control_curve_reason}
            </p>
          )}
          {detail && (detail.curve_skipped ?? 0) > 0 && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "var(--s-1-5) 0 0" }} data-testid="sleeve-curve-skipped">
              {detail.curve_skipped} closed trade{detail.curve_skipped === 1 ? "" : "s"} left out of the curve (P&amp;L not recorded).
            </p>
          )}
          {detail?.curve_downsampled != null && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "var(--s-1-5) 0 0" }} data-testid="sleeve-curve-downsampled">
              Showing {detail.equity_curve.length} of {detail.curve_downsampled} points.
            </p>
          )}
          {detail?.curve_basis && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "var(--s-1-5) 0 0" }}>
              {detail.curve_basis}
            </p>
          )}
        </Section>

        )}

        <Section title="Is the edge real?" testId="sleeve-edge-checklist">
          <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
            {checks.map((c) => (
              <li key={c.key} data-testid={`edge-check-${c.key}`} style={{ display: "flex", gap: "var(--s-2)", alignItems: "baseline" }}>
                <span aria-hidden="true" style={{ color: GLYPH_COLOR[c.glyph], width: "1.2em", flexShrink: 0 }} data-testid={`edge-glyph-${c.key}`}>
                  {c.glyph}
                </span>
                <span>
                  <strong>{c.label}</strong> <span className="muted">({GLYPH_WORD[c.glyph]})</span>
                  <br />
                  <span style={{ color: theme.textSecondary, fontSize: "var(--t-footnote)" }}>{c.text}</span>
                </span>
              </li>
            ))}
          </ul>
        </Section>

        <Section title="Fill realism" testId="sleeve-fill-realism">
          {detail ? (
            <dl style={{ margin: 0, display: "grid", gridTemplateColumns: "auto 1fr", gap: "var(--s-1) var(--s-3)", fontSize: "var(--t-footnote)" }}>
              <dt className="muted">Partial fills</dt>
              <dd style={{ margin: 0 }} data-testid="fill-partial">
                {detail.partial_fills.orders != null && detail.partial_fills.partial != null
                  ? `${detail.partial_fills.partial} of ${detail.partial_fills.orders} orders`
                  : `— ${detail.partial_fills.reason ?? ""}`.trim()}
              </dd>
              <dt className="muted">Impact</dt>
              <dd style={{ margin: 0 }} data-testid="fill-impact">
                {detail.impact.bps != null
                  ? `${fmtNum(detail.impact.bps, 1)} bps` +
                    (detail.impact.measured != null && detail.impact.orders != null
                      ? ` (notional-weighted, ${detail.impact.measured} of ${detail.impact.orders} orders measured)`
                      : "")
                  : `— ${detail.impact.reason ?? ""}`.trim()}
              </dd>
              <dt className="muted">ADV participation</dt>
              <dd style={{ margin: 0 }} data-testid="fill-adv-participation">
                {detail.impact.adv_participation != null
                  ? `${fmtAdvShare(detail.impact.adv_participation)} of ADV (median order)`
                  : "—"}
              </dd>
            </dl>
          ) : (
            <p className="muted" style={{ margin: 0 }}>—</p>
          )}
        </Section>

        <Section title="Recent trades" testId="sleeve-trades">
          {!detail || detail.trades.length === 0 ? (
            <p className="muted" style={{ margin: 0 }}>
              {hidden || (detail && !detail.available) || !detail ? "—" : "No closed trades yet."}
            </p>
          ) : (
            <div
              role="region"
              tabIndex={0}
              aria-label={`Recent closed trades of ${row.sleeve_id}`}
              style={{ overflow: "auto", maxWidth: "100%" }}
            >
              <table className="table" style={{ minWidth: 520, fontSize: "var(--t-footnote)" }} data-testid="sleeve-trades-table">
                <thead>
                  <tr>
                    <th scope="col">Symbol</th>
                    <th scope="col">Exited</th>
                    <th scope="col" className="num">P&amp;L %</th>
                    <th scope="col" className="num">P&amp;L</th>
                    <th scope="col">Reason</th>
                    <th scope="col">Partial</th>
                    <th scope="col">Session</th>
                  </tr>
                </thead>
                <tbody>
                  {detail.trades.slice(0, 25).map((t, i) => (
                    <tr key={`${t.symbol ?? "—"}-${t.exit_ts}-${i}`}>
                      <th scope="row" style={{ textAlign: "left" }}>{t.symbol ?? "—"}</th>
                      <td>{fmtDate(t.exit_ts)}</td>
                      <td className="num">{fmtPct(t.realized_pnl_pct, 2, { fromFraction: true, signed: true })}</td>
                      <td className="num">{fmtUsd(t.realized_pnl)}</td>
                      <td>{t.close_reason ?? "—"}</td>
                      <td>{t.partial_close == null ? "—" : t.partial_close ? "yes" : "no"}</td>
                      <td>{t.exit_session ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {detail && detail.trades.length > 25 && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "var(--s-1-5) 0 0" }}>
              Showing the newest 25 of {detail.trades.length}.
            </p>
          )}
        </Section>

        {(row.family === "rule_arm" || row.family === "shadow_arm") && (
          <p style={{ margin: 0 }}>
            <Link to="/strategies/rule-tests" data-testid="sleeve-rule-tests-link">
              Open the pre-registration and reads in Rule Tests
            </Link>
            {row.doc_path && (
              <span className="muted" style={{ display: "block", fontSize: "var(--t-footnote)" }}>
                Study notes: {row.doc_path}
              </span>
            )}
          </p>
        )}
        {/* Any other family with a pre-registration doc (lab arms: their study file). */}
        {row.family !== "rule_arm" && row.family !== "shadow_arm" && row.doc_path && (
          <p className="muted" style={{ margin: 0, fontSize: "var(--t-footnote)" }} data-testid="sleeve-study-doc">
            Study notes: {row.doc_path}
          </p>
        )}
      </div>
    </dialog>
  );
}

function KeyTile({ label, value }: { label: string; value: string }) {
  return (
    <div className="tile">
      <div className="tile-label">{label}</div>
      <div className="tile-value num" style={{ fontSize: "var(--t-subhead)" }}>{value}</div>
    </div>
  );
}
