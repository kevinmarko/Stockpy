import { useEffect } from "react";
import { api } from "../api/client";
import type { AgenticHoldingsResponse } from "../api/types";
import { useApi } from "../hooks/useApi";
import { glossaryDef } from "../help/helpContent";
import { fmtDateTime, fmtNum, fmtUsd } from "../format";
import { theme } from "../theme";
import { ErrorState, Loading, Notice, StaleDataNotice, Table } from "./ui";
import { HelpTip } from "./HelpTip";
import { Caption } from "./cockpit/shared";

/**
 * AgenticHoldingsSection — the Agentic account's holdings file as the rh-*
 * agents last saved it (GET /agentic/holdings), and what the daemon does with
 * it: the file's age and a stale badge (`stale`, the backend's own `>=
 * max_age_hours` verdict), whether the daemon still reads it
 * (`used_by_daemon`), and which rows it skips (`evaluable: false`, greyed out
 * with the `skip_reason`). A missing file shows its reason and no rows.
 */
export function AgenticHoldingsSection({ refreshToken }: { refreshToken?: number }) {
  const q = useApi<AgenticHoldingsResponse>(() => api.getAgenticHoldings(), []);
  const { reload } = q;
  useEffect(() => {
    if (refreshToken) reload();
  }, [refreshToken, reload]);

  return (
    <section className="card card-pad" data-testid="agentic-holdings" style={{ display: "flex", flexDirection: "column", height: "100%" }}>
      <div style={{ marginBottom: "var(--s-2)", paddingBottom: "var(--s-1)", borderBottom: `1px solid ${theme.border}` }}>
        <h2 style={{ margin: 0, fontSize: "var(--t-title)", display: "flex", alignItems: "center", gap: "var(--s-1)" }}>
          Agentic holdings
          <HelpTip ariaLabel="What Agentic holdings are" content={glossaryDef("agentic holdings")} />
        </h2>
        <p style={{ color: theme.textSecondary, fontSize: "var(--t-body)", marginTop: "var(--s-1)", marginBottom: 0 }}>
          The Agentic account's positions as the agents last saved them, and whether the daemon still uses them.
        </p>
      </div>
      {q.stale && <StaleDataNotice cachedAt={q.cachedAt} onRetry={q.reload} />}
      {q.loading && !q.data ? (
        <Loading lines={2} />
      ) : q.error || !q.data ? (
        <ErrorState message={q.error ?? "No response"} status={q.status} onRetry={q.reload} />
      ) : (
        <HoldingsBody d={q.data} />
      )}
    </section>
  );
}

export function HoldingsBody({ d }: { d: AgenticHoldingsResponse }) {
  if (!d.available) {
    return (
      <div data-testid="agentic-holdings-unavailable">
        <Notice variant="info">
          <span>
            <strong>No usable holdings file.</strong> {d.reason ?? "The backend gave no reason."}
          </span>
        </Notice>
        {!d.used_by_daemon && <Caption>The daemon is not using any Agentic holdings.</Caption>}
      </div>
    );
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)" }}>
      <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "var(--s-2)", fontSize: "var(--t-body)" }}>
        <span data-testid="agentic-holdings-fetched">
          Saved {fmtDateTime(d.fetched_at)}
          {d.age_hours != null ? ` · ${fmtNum(d.age_hours, 1)} h old` : " · age unknown"}
          {d.source ? ` · by ${d.source}` : ""}
        </span>
        {d.stale === true ? (
          <span className="badge badge-warn" data-testid="agentic-holdings-stale">
            Stale{d.max_age_hours != null ? ` (limit ${fmtNum(d.max_age_hours, 0)} h)` : ""}
          </span>
        ) : d.stale === false ? (
          <span className="badge badge-good">Fresh</span>
        ) : (
          <span className="badge badge-neutral">Freshness unknown</span>
        )}
        <span className={`badge ${d.used_by_daemon ? "badge-good" : "badge-bad"}`} data-testid="agentic-holdings-used">
          {d.used_by_daemon ? "Daemon uses this file" : "Daemon ignores this file"}
        </span>
      </div>
      {d.reason && (
        <Notice variant={d.used_by_daemon ? "info" : "warn"} data-testid="agentic-holdings-reason">
          <span>{d.reason}</span>
        </Notice>
      )}

      {d.positions.length === 0 ? (
        <div className="empty" style={{ padding: "var(--s-4)" }}>
          The file lists no positions.
        </div>
      ) : (
        <div style={{ overflowX: "auto" }}>
          <Table style={{ fontSize: "var(--t-caption)", minWidth: 520 }}>
            <thead>
              <tr>
                <th>Symbol</th>
                <th className="num">Qty</th>
                <th className="num">Sellable</th>
                <th className="num">Avg cost</th>
                <th className="num">Price</th>
                <th className="num">Value</th>
                <th>Daemon</th>
              </tr>
            </thead>
            <tbody>
              {d.positions.map((p) => (
                <tr
                  key={p.symbol}
                  data-testid="agentic-holding-row"
                  data-evaluable={p.evaluable ? "true" : "false"}
                  style={p.evaluable ? undefined : { opacity: 0.55 }}
                >
                  <td>{p.symbol}</td>
                  <td className="num">{fmtNum(p.quantity, 2)}</td>
                  <td className="num">{fmtNum(p.sellable, 2)}</td>
                  <td className="num">{fmtUsd(p.average_cost)}</td>
                  <td className="num">{fmtUsd(p.current_price)}</td>
                  <td className="num">{fmtUsd(p.market_value)}</td>
                  <td>{p.evaluable ? "uses" : `skips: ${p.skip_reason ?? "no reason given"}`}</td>
                </tr>
              ))}
            </tbody>
          </Table>
        </div>
      )}
      <Caption>
        {d.n_evaluable == null || d.n_positions == null
          ? "Row counts unknown."
          : `${d.n_evaluable} of ${d.n_positions} position${d.n_positions === 1 ? "" : "s"} usable by the daemon.`}
      </Caption>
    </div>
  );
}
