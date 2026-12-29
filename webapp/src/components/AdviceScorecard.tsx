import { useState } from "react";
import { api } from "../api/client";
import type { AdviceAction, AdviceHorizonScore, AdviceScorecard as AdviceScorecardT } from "../api/types";
import { useApi } from "../hooks/useApi";
import { EmptyState, ErrorState, Loading, Table, Tile } from "./ui";
import { fmtPct } from "../format";
import { theme } from "../theme";

const ACTIONS: AdviceAction[] = ["BUY", "SELL", "HOLD"];
const pct = (v: number | null, digits = 0, signed = false) => fmtPct(v, digits, { fromFraction: true, signed });

function HitRate({ row }: { row: AdviceHorizonScore }) {
  if (row.calls_scored === 0) return <>—</>;
  return (
    <>
      {pct(row.hit_rate)}
      <div style={{ color: theme.textMuted, fontSize: "var(--t-micro)", fontWeight: 400 }}>
        {row.right} of {row.calls_scored}
        {row.hit_ci && ` · range ${pct(row.hit_ci[0])} to ${pct(row.hit_ci[1])}`}
      </div>
    </>
  );
}

/**
 * The advice scorecard: were past BUY / SELL / HOLD calls right, against SPY
 * and against doing nothing? Every number and verdict comes from
 * GET /calibration/advice-scorecard; an outcome that isn't due, or a sample too
 * small to judge, says so instead of showing a rate as if it meant something.
 */
export function AdviceScorecard() {
  const { data, loading, error, status, reload } = useApi<AdviceScorecardT>(() => api.getAdviceScorecard(), []);
  const [horizon, setHorizon] = useState<number | null>(null);

  if (loading && !data) return <Loading lines={2} />;
  if (error && !data) return <ErrorState message={error} status={status} onRetry={reload} />;
  if (!data) return null;
  if (!data.actions || !data.horizons) {
    return <EmptyState title="Scorecard unavailable" hint={data.reason ?? "The advice log could not be read."} />;
  }
  if (!data.calls_logged) {
    return <EmptyState title="No calls saved yet" hint={data.reason ?? "Calls are saved from the next pipeline run."} />;
  }

  const shown = horizon ?? data.main_horizon ?? data.horizons[0];
  const { actions } = data;
  return (
    <div data-testid="advice-scorecard">
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-3)", marginBottom: "var(--s-3)" }}>
        <Tile label="Calls saved" value={data.calls_logged.toLocaleString()} />
        <Tile label="Stocks" value={data.symbols ?? "—"} />
        <Tile label="Since" value={data.first_session ?? "—"} />
        <Tile label="Results still due" value={(data.waiting ?? 0).toLocaleString()} />
      </div>
      {data.reason && (
        <p style={{ color: theme.textMuted, fontSize: "var(--t-body)", marginTop: 0 }}>{data.reason}</p>
      )}
      <div
        role="group"
        aria-label="Trading days after the call"
        style={{ display: "flex", gap: "var(--s-1-5)", marginBottom: "var(--s-3)", flexWrap: "wrap" }}
      >
        {data.horizons.map((h) => (
          <button
            key={h}
            type="button"
            className="chip"
            aria-pressed={h === shown}
            onClick={() => setHorizon(h)}
            style={{
              cursor: "pointer",
              background: h === shown ? theme.surface3 : undefined,
              borderColor: h === shown ? theme.borderStrong : undefined,
              color: h === shown ? theme.textPrimary : theme.textSecondary,
            }}
          >
            {h} trading days
          </button>
        ))}
      </div>
      <div style={{ overflowX: "auto" }}>
        <Table style={{ fontSize: "var(--t-label)", minWidth: 560 }}>
          <thead>
            <tr>
              <th>Call</th>
              <th className="num">Right</th>
              <th className="num">Any stock</th>
              <th className="num">Vs SPY</th>
              <th className="num">Vs doing nothing</th>
              <th>Verdict</th>
            </tr>
          </thead>
          <tbody>
            {ACTIONS.map((action) => {
              const row = actions[action].by_horizon[String(shown)];
              return (
                <tr key={action} data-testid={`advice-row-${action}`}>
                  <td style={{ fontWeight: 700 }}>{action}</td>
                  <td className="num"><HitRate row={row} /></td>
                  <td className="num">{pct(row.baseline_rate)}</td>
                  <td className="num">{pct(row.avg_vs_spy, 1, true)}</td>
                  <td className="num">
                    {row.right_vs_nothing == null ? "—" : `${row.right_vs_nothing} of ${row.calls_scored}`}
                  </td>
                  <td style={{ color: theme.textSecondary, minWidth: 200 }}>{row.verdict_text}</td>
                </tr>
              );
            })}
          </tbody>
        </Table>
      </div>
      <div style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", marginTop: "var(--s-3)", lineHeight: 1.5 }}>
        {ACTIONS.map((action) => (
          <div key={action}>
            <strong>{action}:</strong> {actions[action].definition}
          </div>
        ))}
        <div>
          <strong>Any stock:</strong> how often every stock Stockpy rated those days passed the same test.
        </div>
        <div>
          <strong>Vs doing nothing:</strong> BUYs that went up, and SELLs that went down.
        </div>
        {(data.caveats ?? []).map((c) => (
          <div key={c}>{c}</div>
        ))}
        {!!data.unmeasurable && <div>{data.unmeasurable} saved calls can't be measured and are left out.</div>}
        {!!actions.HOLD.holding_unknown && (
          <div>{actions.HOLD.holding_unknown} HOLDs are left out: whether you owned the stock wasn't known.</div>
        )}
      </div>
    </div>
  );
}
