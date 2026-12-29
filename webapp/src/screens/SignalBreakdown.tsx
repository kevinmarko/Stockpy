import { useEffect, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router";
import { api } from "../api/client";
import type {
  SignalBreakdown as SignalBreakdownData,
  SignalImportance,
  SignalModuleScore,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { useAutoPoll } from "../hooks/useAutoPoll";
import { Button, ErrorState, Loading, Table, Tile } from "../components/ui";
import { SymbolInput } from "../components/SymbolInput";
import { TabGuide } from "../components/TabGuide";
import { fmtNum } from "../format";
import { pnlColor, theme } from "../theme";
import { exportCsv } from "../utils/csv";
import { isWatchOnly, shownAction } from "../utils/advice";

const DASH = "—";

/** Signed magnitude bar for a module's contribution, centered on zero. */
function ContributionBar({ contribution, max }: { contribution: number | null; max: number }) {
  if (contribution == null || max <= 0) {
    return <span style={{ color: theme.textMuted }}>{DASH}</span>;
  }
  const pct = Math.min(100, (Math.abs(contribution) / max) * 100);
  const pos = contribution >= 0;
  return (
    <div
      style={{ position: "relative", height: 10, background: "var(--surface-2)", borderRadius: 5 }}
      aria-hidden
    >
      <div
        style={{
          position: "absolute",
          left: "50%",
          transform: pos ? "none" : "translateX(-100%)",
          width: `${pct / 2}%`,
          height: "100%",
          background: pnlColor(contribution),
          borderRadius: 5,
        }}
      />
    </div>
  );
}

function ModuleRow({ m, max }: { m: SignalModuleScore; max: number }) {
  const contribTone = m.contribution == null ? undefined : pnlColor(m.contribution);
  return (
    <tr>
      <td style={{ fontFamily: "monospace", fontSize: "var(--t-body)" }}>{m.name}</td>
      <td className="num">
        {m.score == null ? DASH : fmtNum(m.score, 2)}
      </td>
      <td className="num" style={{ color: theme.textMuted }}>
        {fmtNum(m.weight, 0)}
      </td>
      <td className="num" style={{ color: contribTone, fontWeight: 600 }}>
        {m.contribution == null ? DASH : fmtNum(m.contribution, 2)}
      </td>
      <td style={{ width: "28%", minWidth: 90 }}>
        <ContributionBar contribution={m.contribution} max={max} />
      </td>
    </tr>
  );
}

function actionColor(action: string | null): string {
  if (action === "BUY") return theme.growth;
  if (action === "SELL") return theme.decline;
  return theme.textSecondary;
}

function Breakdown({ d }: { d: SignalBreakdownData }) {
  // Sort by contribution magnitude desc so the biggest drivers read first
  // (visual hierarchy); null contributions sink to the bottom, never fabricated.
  const modules = [...d.modules].sort(
    (a, b) => Math.abs(b.contribution ?? 0) - Math.abs(a.contribution ?? 0)
  );
  const max = Math.max(0, ...modules.map((m) => Math.abs(m.contribution ?? 0)));

  return (
    <>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(120px, 1fr))", gap: "var(--s-2-5)", marginBottom: "var(--s-4)" }}>
        <Tile
          label="Action"
          value={<span style={{ color: isWatchOnly(d) ? theme.textSecondary : actionColor(d.action) }}>{shownAction(d) ?? DASH}</span>}
        />
        <Tile label="Conviction" value={d.conviction == null ? DASH : fmtNum(d.conviction, 2)} />
        <Tile label="Blended score" value={d.final_score == null ? DASH : fmtNum(d.final_score, 0)} />
      </div>
      {d.evidence_note && isWatchOnly(d) && (
        <p style={{ color: theme.textMuted, fontSize: "var(--t-caption)", margin: "0 0 var(--s-3)" }}>{d.evidence_note}</p>
      )}

      {modules.length === 0 ? (
        <div className="empty" style={{ padding: "var(--s-6)" }}>
          No signal modules ran for {d.symbol} yet — this symbol has no usable price
          or its newest daily bar is missing. Run the pipeline, then reload.
        </div>
      ) : (
        <section className="card card-pad" style={{ display: "flex", flexDirection: "column", height: "100%", padding: 0 }}>
          <div className="drag-handle" style={{ padding: "var(--s-3)", borderBottom: `1px solid rgba(255, 255, 255, 0.08)` }}>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap" }}>
              <h2 style={{ fontSize: "var(--t-subhead)", margin: 0 }}>Module contributions</h2>
              <Button
                variant="neutral"
                onClick={() =>
                exportCsv(
                  modules,
                  [
                    { key: "name", header: "Module" },
                    { key: "score", header: "Score" },
                    { key: "weight", header: "Weight" },
                    { key: "contribution", header: "Contribution" },
                  ],
                  `signal_breakdown_${d.symbol}`
                )
              }
              data-testid="export-signal-breakdown-csv"
              onMouseDown={(e) => e.stopPropagation()}
              onTouchStart={(e) => e.stopPropagation()}
            >
              ⬇️ Export CSV
            </Button>
          </div>
          </div>
          <div style={{ padding: "var(--s-3)", flex: 1, overflowX: "auto" }}>
            <Table>
              <thead>
                <tr>
                  <th>Module</th>
                  <th className="num">Score</th>
                  <th className="num">Weight</th>
                  <th className="num">Contribution</th>
                  <th aria-label="magnitude" />
                </tr>
              </thead>
              <tbody>
                {modules.map((m) => (
                  <ModuleRow key={m.name} m={m} max={max} />
                ))}
              </tbody>
            </Table>
            <p style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", marginTop: "var(--s-3)", lineHeight: 1.5 }}>
              Contribution = score × weight. A module with no score this cycle shows {DASH},
              never a fabricated 0.
            </p>
          </div>
        </section>
      )}
    </>
  );
}

/**
 * GlobalImportancePanel — "Signal driver weights (universe-wide)": mean
 * |contribution| per module across the tracked universe.
 *
 * Deliberately NOT labeled SHAP or "feature importance" anywhere in this
 * component. It's a linear, configured-weight decomposition (see the
 * "signal driver weight" glossary entry) — the same honesty distinction
 * api/metrics_api.py::_signal_importance's docstring makes server-side.
 * A module with n_symbols_scored === 0 renders "—", never a 0 bar (a 0 bar
 * would misread as "measured and found unimportant" rather than "no data
 * this batch").
 */
function GlobalImportancePanel() {
  const { data, loading, error, status, reload } = useApi<SignalImportance>(async () => {
    const universe = await api.getUniverse();
    const symbols = universe.symbols.map((s) => s.symbol);
    if (symbols.length === 0) {
      return { rows: [], n_symbols_requested: 0, n_symbols_scored: 0 };
    }
    return api.getSignalImportance(symbols);
  }, []);
  useAutoPoll(reload, "signals", { hasError: error != null });

  const maxAbs = Math.max(0, ...(data?.rows.map((r) => r.mean_abs_contribution ?? 0) ?? []));

  return (
    <section className="card card-pad" style={{ display: "flex", flexDirection: "column", height: "100%", padding: 0 }} data-testid="global-importance-panel">
      <div className="drag-handle" style={{ padding: "var(--s-3)", borderBottom: `1px solid rgba(255, 255, 255, 0.08)` }}>
        <h2 style={{ fontSize: "var(--t-subhead)", margin: "0 0 var(--s-1)" }}>Signal driver weights (universe-wide)</h2>
        <p style={{ color: theme.textMuted, fontSize: "var(--t-caption)", margin: 0, lineHeight: 1.5 }}>
          Mean absolute contribution per module, averaged across every symbol currently
          tracked. This is a configured-weight breakdown (score × weight), not a
          feature-importance or SHAP measure — it shows no interaction effects between
          modules.
        </p>
      </div>
      <div style={{ padding: "var(--s-3)", flex: 1, overflow: "auto" }}>
      {loading && !data && <Loading lines={3} />}
      {!loading && error && <ErrorState message={error} status={status} onRetry={reload} />}
      {!error && data && data.rows.length === 0 && (
        <div className="empty" style={{ padding: "var(--s-5)" }}>
          No tracked symbols yet — run the pipeline, then reload.
        </div>
      )}
      {!error && data && data.rows.length > 0 && (
        <>
          <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
            {data.rows.map((r) => (
              <div key={r.name} style={{ display: "flex", alignItems: "center", gap: "var(--s-2)" }}>
                <span
                  style={{
                    width: 150,
                    flex: "0 0 auto",
                    fontFamily: "monospace",
                    fontSize: "var(--t-caption)",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {r.name}
                </span>
                <div
                  style={{ flex: 1, position: "relative", height: 10, background: "var(--surface-2)", borderRadius: 5 }}
                  aria-hidden
                >
                  {r.mean_abs_contribution != null && maxAbs > 0 && (
                    <div
                      style={{
                        position: "absolute",
                        left: 0,
                        top: 0,
                        height: "100%",
                        width: `${Math.min(100, (r.mean_abs_contribution / maxAbs) * 100)}%`,
                        background: theme.accent,
                        borderRadius: 5,
                      }}
                    />
                  )}
                </div>
                <span
                  className="num"
                  style={{ width: 60, flex: "0 0 auto", textAlign: "right", fontSize: "var(--t-caption)", fontWeight: 600 }}
                >
                  {r.mean_abs_contribution == null ? DASH : fmtNum(r.mean_abs_contribution, 2)}
                </span>
              </div>
            ))}
          </div>
          <p style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", marginTop: "var(--s-3)", lineHeight: 1.5 }}>
            Based on {data.n_symbols_scored} of {data.n_symbols_requested} tracked symbols with a
            score this cycle. A module with no data this batch shows {DASH}, never a fabricated 0.
          </p>
        </>
      )}
      </div>
    </section>
  );
}

export function SignalBreakdown() {
  const nav = useNavigate();
  const [searchParams] = useSearchParams();
  const [symbol, setSymbol] = useState("AAPL");

  // Cross-screen handoff from "Today's Radar" (Marketplace.tsx) and any
  // other future caller — `?symbol=` preselects the ticker on first mount,
  // mirroring the codebase's existing `?quickTradeSymbol=`/`?builder=`
  // handoff pattern (PaperBroker.tsx/Commands.tsx). A `useRef` guard (not
  // `searchParams` itself, which is a fresh object every render) ensures
  // this fires at most once per mount.
  const symbolHandoffDone = useRef(false);
  useEffect(() => {
    if (symbolHandoffDone.current) return;
    const handoff = searchParams.get("symbol");
    if (handoff) {
      symbolHandoffDone.current = true;
      setSymbol(handoff.trim().toUpperCase());
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const { currentData: data, loading, error, status, reload } = useApi<SignalBreakdownData>(
    () => api.getSignalBreakdown(symbol),
    [symbol]
  );
  useAutoPoll(reload, "signals", { hasError: error != null });
  const back = () => (window.history.length > 1 ? nav(-1) : nav("/"));

  return (
    <div className="screen">
      <button
        onClick={back}
        style={{ background: "none", border: "none", padding: 0, cursor: "pointer", color: theme.textSecondary, fontSize: "var(--t-callout)", marginBottom: "var(--s-2)" }}
      >
        ← Back
      </button>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start" }}>
        <div>
          <h1 className="screen-title" style={{ marginTop: "var(--s-2)" }}>Signal breakdown</h1>
          <p className="screen-sub">
            Per-module contributions to a symbol's blended signal — which signals are
            driving the call, and by how much. The action and conviction come from the
            advisory engine; the module split from the signal aggregator.
          </p>
        </div>
      </div>

      <TabGuide tabKey="signals" />

      {/* key={symbol}: SymbolInput reads `initial` only on mount, so remount it
          when the symbol changes from outside the box (the ?symbol= handoff), or the box keeps
          showing the previous ticker (same pattern as ForecastViewer/PaperBroker). */}
      <SymbolInput key={symbol} initial={symbol} onSubmit={setSymbol} pending={loading} />

      {loading && !data && <Loading lines={3} />}
      {!loading && error && <ErrorState message={error} status={status} onRetry={reload} />}
      {!error && data && (
        <div style={{ flex: 1, minHeight: 0 }}>
          <div className="dashboard-layout" style={{ display: "flex", flexDirection: "column", gap: "var(--s-4)" }}>
            <div key="breakdown">
              <Breakdown d={data} />
            </div>
            <div key="importance">
              <GlobalImportancePanel />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
