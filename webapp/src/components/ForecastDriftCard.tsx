import { Link } from "react-router";
import type { ForecastSkillBySymbol } from "../api/types";
import { fmtPct } from "../format";
import { theme } from "../theme";
import { ErrorState, Loading, Table } from "./ui";
import { Caption } from "./cockpit/shared";

/** How many measured symbols the card lists (most degraded first). The full
 * table, every symbol and both diagnostics, is on Mission Control. */
const TOP_N = 8;

/** Positive decay = forecast skill getting worse (bad); negative = improving. */
function decayColor(pct: number): string {
  if (pct > 0) return theme.decline;
  if (pct < 0) return theme.growth;
  return theme.textSecondary;
}

/**
 * ForecastDriftCard — model drift on the Models tab, read from
 * `/observability/summary`'s `forecast_skill_by_symbol` (`decay_pct`,
 * `decay_reason`): how much each symbol's pooled forecast error in the recent
 * part of the window has moved against an older baseline part.
 *
 * Symbols with too little history (`decay_pct: null`) are counted and their
 * reason shown, never ranked as "no drift" (CONSTRAINT #4).
 */
export function ForecastDriftCard({
  bySymbol,
  loading,
  error,
  status,
  onRetry,
  observabilityLoaded = false,
}: {
  bySymbol: ForecastSkillBySymbol | null;
  loading: boolean;
  error: string | null;
  status: number | null;
  onRetry?: () => void;
  /** True when the observability read succeeded (so an absent `bySymbol` means
   * the backend doesn't report it, not that the request failed). */
  observabilityLoaded?: boolean;
}) {
  return (
    <section className="card card-pad" data-testid="forecast-drift-card" style={{ marginTop: "var(--s-4)", flexShrink: 0 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", flexWrap: "wrap", gap: "var(--s-2)" }}>
        <h2 style={{ fontSize: "var(--t-subhead)", margin: 0 }}>Forecast drift</h2>
        <Link to="/observability" style={{ fontSize: "var(--t-footnote)" }}>
          Full table on Mission Control →
        </Link>
      </div>
      <p style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", margin: "var(--s-1) 0 var(--s-3)", lineHeight: 1.5 }}>
        Compares each symbol's recent forecast error with an older stretch of the same window. Positive means the
        forecasts are getting worse.
      </p>
      {loading && !bySymbol ? (
        <Loading lines={1} />
      ) : error ? (
        <ErrorState message={error} status={status} onRetry={onRetry} />
      ) : !bySymbol ? (
        <div className="empty" style={{ padding: "var(--s-4)" }} data-testid="forecast-drift-not-reported">
          {observabilityLoaded
            ? "Forecast skill not reported by this backend."
            : "No response."}
        </div>
      ) : (
        <DriftBody b={bySymbol} />
      )}
    </section>
  );
}

export function DriftBody({ b }: { b: ForecastSkillBySymbol }) {
  if (b.rows.length === 0) {
    return (
      <div className="empty" style={{ padding: "var(--s-4)" }} data-testid="forecast-drift-empty">
        {b.reason ?? "No symbols with forecast history yet."}
      </div>
    );
  }
  const measured = b.rows
    .filter((r): r is typeof r & { decay_pct: number } => r.decay_pct != null)
    .sort((a, c) => c.decay_pct - a.decay_pct);
  const unmeasured = b.rows.filter((r) => r.decay_pct == null);
  const degrading = measured.filter((r) => r.decay_pct > 0).length;

  return (
    <div>
      <div style={{ fontSize: "var(--t-body)", color: theme.textSecondary, marginBottom: "var(--s-2)" }} data-testid="forecast-drift-summary">
        {measured.length} of {b.rows.length} symbols measured · {degrading} getting worse
      </div>
      {measured.length > 0 && (
        <div style={{ overflowX: "auto" }}>
          <Table style={{ fontSize: "var(--t-caption)" }}>
            <thead>
              <tr>
                <th>Symbol</th>
                <th className="num">Skill decay</th>
                <th className="num">Completed</th>
              </tr>
            </thead>
            <tbody>
              {measured.slice(0, TOP_N).map((r) => (
                <tr key={r.symbol} data-testid="forecast-drift-row">
                  <td>{r.symbol}</td>
                  <td className="num" style={{ color: decayColor(r.decay_pct), fontWeight: 600 }}>
                    {fmtPct(r.decay_pct, 1, { signed: true })}
                  </td>
                  <td className="num">{r.completed}</td>
                </tr>
              ))}
            </tbody>
          </Table>
        </div>
      )}
      {unmeasured.length > 0 && (
        <div style={{ marginTop: "var(--s-2)" }} data-testid="forecast-drift-unmeasured">
          <div style={{ fontSize: "var(--t-label)", fontWeight: 700 }}>Not measured ({unmeasured.length})</div>
          {unmeasured.map((r) => (
            <div key={r.symbol} style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>
              {r.symbol}: {r.decay_reason ?? "insufficient history"}
            </div>
          ))}
        </div>
      )}
      <Caption>
        {b.horizon_days}-day forecasts · {b.window_days}-day window · at least {b.min_obs} completed forecasts per part
      </Caption>
    </div>
  );
}
