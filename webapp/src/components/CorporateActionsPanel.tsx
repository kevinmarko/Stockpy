import { useId, useState } from "react";
import { api } from "../api/client";
import { useApi } from "../hooks/useApi";
import type { CorporateActionRow } from "../api/types";
import { fmtDateTime, fmtNum, fmtUsd } from "../format";
import { theme } from "../theme";
import { EmptyState, ErrorState, Loading } from "./ui";

/**
 * CorporateActionsPanel — Paper Broker "Corporate actions" tab: splits and cash dividends the
 * paper ledger applied (`GET /pilots/paper-broker/corporate-actions`, main ledger only).
 *
 * Honesty: a missing table (`available: false`) is a different message from an existing empty
 * table; null amounts/ratios/times render "—"; the attention list (actions left unapplied) comes
 * first because it is what the operator has to act on.
 */

/** The store's `applied_at` is a naive UTC string (no offset): read as UTC, never as local time. */
export function asUtcIso(s: string): string {
  return /(Z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : `${s.replace(" ", "T")}Z`;
}

const TH: React.CSSProperties = { textAlign: "left", padding: "8px 12px", fontSize: 12, color: theme.textSecondary, fontWeight: 600 };
const TD: React.CSSProperties = { padding: "8px 12px", fontSize: 13, verticalAlign: "top" };

function describe(a: CorporateActionRow): string {
  if (a.action_type === "split") {
    const ratio =
      a.numerator != null && a.denominator != null ? `${a.numerator}-for-${a.denominator}` : a.ratio != null ? `ratio ${fmtNum(a.ratio, 4)}` : "—";
    return `split ${ratio}`;
  }
  if (a.action_type === "dividend") {
    return `dividend ${a.amount_per_share == null ? "—" : fmtUsd(a.amount_per_share)}/share`;
  }
  return a.action_type;
}

function ActionRow({ a, open, onToggle }: { a: CorporateActionRow; open: boolean; onToggle: () => void }) {
  const key = `${a.symbol}-${a.ex_date}-${a.action_type}`;
  return (
    <>
      <tr style={{ borderTop: `1px solid ${theme.border}` }} data-testid={`ca-row-${key}`}>
        <th scope="row" style={{ ...TD, fontWeight: 600 }}>
          {a.symbol}
        </th>
        <td style={TD}>{a.ex_date}</td>
        <td style={TD}>{describe(a)}</td>
        <td style={TD}>{a.positions_applied ?? "—"}</td>
        <td style={TD}>{a.positions_skipped ?? "—"}</td>
        <td style={TD}>{a.applied_at ? fmtDateTime(asUtcIso(a.applied_at)) : "—"}</td>
        <td style={TD}>
          <button type="button" className="btn" aria-expanded={open} onClick={onToggle} data-testid={`ca-toggle-${key}`}>
            {open ? "Hide effects" : `Effects (${a.effects.length})`}
          </button>
        </td>
      </tr>
      {open && (
        <tr data-testid={`ca-effects-${key}`}>
          <td colSpan={7} style={{ ...TD, background: theme.surface2 }}>
            {a.effects.length === 0 ? (
              <span>No per-position effects recorded for this action.</span>
            ) : (
              <ul style={{ margin: 0, paddingLeft: 18 }}>
                {a.effects.map((e, i) => (
                  <li key={i} style={{ overflowWrap: "anywhere" }}>
                    <strong>{e.strategy_id ?? "—"}</strong>: {e.status}
                    {e.reason ? ` (${e.reason})` : ""} · qty {e.qty_before ?? "—"} → {e.qty_after ?? "—"}
                    {e.amount != null ? ` · ${fmtUsd(e.amount)}` : ""}
                  </li>
                ))}
              </ul>
            )}
          </td>
        </tr>
      )}
    </>
  );
}

export function CorporateActionsPanel() {
  const q = useApi(() => api.getCorporateActions(100), []);
  const [openKey, setOpenKey] = useState<string | null>(null);
  const capId = useId();
  const attId = useId();
  const data = q.data;

  if (q.error && !data) return <ErrorState message={q.error} status={q.status} onRetry={q.reload} />;
  if (!data) return <Loading lines={3} />;
  if (!data.available) {
    return (
      <div data-testid="ca-unavailable">
        <EmptyState title="Corporate actions unavailable" hint={data.reason} />
      </div>
    );
  }

  return (
    <div data-testid="ca-panel" style={{ display: "flex", flexDirection: "column", gap: 24 }}>
      <section>
        <div role="region" tabIndex={0} aria-labelledby={attId} style={{ overflow: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse" }} data-testid="ca-attention">
            <caption id={attId} style={{ textAlign: "left", fontWeight: 600, fontSize: 16, padding: "0 0 8px" }}>
              Needs review <span style={{ fontWeight: 400, fontSize: 13, color: theme.textSecondary }}>(unapplied actions, and applied ones flagged for review)</span>
            </caption>
            <thead>
              <tr>
                <th scope="col" style={TH}>Symbol</th>
                <th scope="col" style={TH}>Ex-date</th>
                <th scope="col" style={TH}>Type</th>
                <th scope="col" style={TH}>Strategy</th>
                <th scope="col" style={TH}>Status</th>
                <th scope="col" style={TH}>Reason</th>
              </tr>
            </thead>
            <tbody>
              {data.attention.length === 0 && (
                <tr>
                  <td colSpan={6} style={{ ...TD, color: theme.textSecondary }} data-testid="ca-attention-empty">
                    Nothing is waiting on you.
                  </td>
                </tr>
              )}
              {data.attention.map((r, i) => (
                <tr key={`${r.symbol}-${r.ex_date}-${r.strategy_id ?? ""}-${i}`} style={{ borderTop: `1px solid ${theme.border}` }}>
                  <th scope="row" style={{ ...TD, fontWeight: 600 }}>{r.symbol}</th>
                  <td style={TD}>{r.ex_date}</td>
                  <td style={TD}>{r.action_type}</td>
                  <td style={TD}>{r.strategy_id ?? "—"}</td>
                  <td style={TD}>
                    <span aria-hidden="true">▲</span> {r.status}
                  </td>
                  <td style={TD}>{r.reason ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section>
        <div role="region" tabIndex={0} aria-labelledby={capId} style={{ overflow: "auto" }}>
          <table style={{ width: "100%", borderCollapse: "collapse" }} data-testid="ca-actions">
            <caption id={capId} style={{ textAlign: "left", fontWeight: 600, fontSize: 16, padding: "0 0 8px" }}>
              Recorded corporate actions
            </caption>
            <thead>
              <tr>
                <th scope="col" style={TH}>Symbol</th>
                <th scope="col" style={TH}>Ex-date</th>
                <th scope="col" style={TH}>Action</th>
                <th scope="col" style={TH}>Applied</th>
                <th scope="col" style={TH}>Skipped</th>
                <th scope="col" style={TH}>Applied at</th>
                <th scope="col" style={TH}>Effects</th>
              </tr>
            </thead>
            <tbody>
              {data.actions.length === 0 && (
                <tr>
                  <td colSpan={7} style={{ ...TD, color: theme.textSecondary }} data-testid="ca-actions-empty">
                    No corporate actions have been recorded yet (the table exists and is empty).
                  </td>
                </tr>
              )}
              {data.actions.map((a) => {
                const key = `${a.symbol}-${a.ex_date}-${a.action_type}`;
                return <ActionRow key={key} a={a} open={openKey === key} onToggle={() => setOpenKey(openKey === key ? null : key)} />;
              })}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}
