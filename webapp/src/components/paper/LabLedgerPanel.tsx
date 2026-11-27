import type { CSSProperties, ReactNode } from "react";
import { api } from "../../api/client";
import type { PaperBrokerAccount, PaperBrokerClosedTrade, PaperBrokerOrder, PaperBrokerPosition } from "../../api/types";
import { fmtUsd } from "../../format";
import { fillImpactText } from "./FillDetail";
import { useApi } from "../../hooks/useApi";
import { theme } from "../../theme";

/**
 * The separate paper-lab ledger (execution/paper_lab_ledger.py): its own cash and
 * positions, never the main paper account's. Read-only: the lab trades only through
 * its pre-registered sleeves (docs/experiments/lab_README.md), so there is no Quick
 * Trade or Reset here. Every figure comes from `?ledger=lab`; the start date,
 * starting cash and per-arm cash come from the API (settings), never literals.
 */
export function LabLedgerPanel() {
  const account = useApi(() => api.getPaperBrokerAccount("lab"));
  const positions = useApi(() => api.getPaperBrokerPositions("lab"));
  const orders = useApi(() => api.getPaperBrokerOrders(50, "lab"));
  const closed = useApi(() => api.getPaperBrokerClosedTrades(50, undefined, "lab"));
  const a = account.data;

  return (
    <div data-testid="paper-lab-panel" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
      <div style={{ color: theme.textSecondary, fontSize: 13, lineHeight: 1.5 }}>
        The paper lab's own ledger: separate cash that the main paper account and its sleeves
        can never spend, and that the lab can never take from them. Lab trades never count
        toward the paper track record or Kelly. The lab trades only through its pre-registered
        sleeves, so there is no manual trade or reset here.
      </div>

      {account.loading && !a && <Box>Loading lab ledger…</Box>}
      {account.error && !a && (
        <Box testId="paper-lab-error" tone="error">Lab ledger unavailable: {account.error}</Box>
      )}
      {a && <LabAccountStrip account={a} />}

      <Section title="Open positions" state={positions}>
        {(rows: PaperBrokerPosition[]) => (
          <Table
            testId="paper-lab-positions"
            empty="No open lab positions."
            head={["Sleeve", "Symbol", "Qty", "Avg cost", "Value", "Unrealized"]}
            rows={rows.map((p) => [
              p.strategy_id ?? "—", p.symbol, fmtQty(p.qty), fmtUsd(p.avg_cost),
              fmtUsd(p.market_value), fmtUsd(p.unrealized_pl),
            ])}
          />
        )}
      </Section>
      <Section title="Recent orders" state={orders}>
        {(rows: PaperBrokerOrder[]) => (
          <Table
            testId="paper-lab-orders"
            empty="No lab orders yet."
            head={["Time", "Sleeve", "Symbol", "Side", "Qty", "Fill", "Status", "Impact"]}
            rows={rows.map((o) => [
              fmtTs(o.created_at), o.strategy_id ?? "—", o.symbol, o.side, fmtQty(o.qty),
              fmtUsd(o.filled_avg_price), o.status, fillImpactText(o.fill),
            ])}
          />
        )}
      </Section>
      <Section title="Closed trades" state={closed}>
        {(rows: PaperBrokerClosedTrade[]) => (
          <Table
            testId="paper-lab-closed"
            empty="No closed lab trades yet."
            head={["Exit", "Sleeve", "Symbol", "Qty", "Realized P&L"]}
            rows={rows.map((t) => [
              fmtTs(t.exit_ts), t.strategy_id ?? "—", t.symbol, fmtQty(t.qty), fmtUsd(t.realized_pnl),
            ])}
          />
        )}
      </Section>
    </div>
  );
}

function LabAccountStrip({ account }: { account: PaperBrokerAccount }) {
  const startText = account.start_date
    ? account.started
      ? `Lab paper trading started ${account.start_date}.`
      : `Lab paper trading starts ${account.start_date}.`
    : "Lab start date unavailable.";
  return (
    <div
      data-testid="paper-lab-account"
      style={{ padding: "10px 16px", background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}` }}
    >
      <div style={{ display: "flex", flexWrap: "wrap", gap: "8px 28px", alignItems: "baseline" }}>
        {([
          { label: "Lab equity", value: account.equity, id: "equity" },
          { label: "Lab cash", value: account.cash, id: "cash" },
          { label: "Lab buying power", value: account.buying_power, id: "buying-power" },
        ] as const).map((m) => (
          <div key={m.id} style={{ display: "flex", flexDirection: "column" }} data-testid={`paper-lab-${m.id}`}>
            <span style={{ color: theme.textSecondary, fontSize: 12 }}>{m.label}</span>
            {/* null = the backend could not read it: "—", never $0.00 */}
            <span style={{ fontSize: 20, fontWeight: 600 }}>{fmtUsd(m.value)}</span>
          </div>
        ))}
      </div>
      <div data-testid="paper-lab-config" style={{ fontSize: 12, color: theme.textSecondary, marginTop: 6 }}>
        {startText} Starting cash {fmtUsd(account.configured_starting_cash)}, {fmtUsd(account.arm_cash)} per arm.
      </div>
      {account.unpriced_symbols && account.unpriced_symbols.length > 0 && (
        <div data-testid="paper-lab-unpriced" style={{ fontSize: 12, color: theme.caution, marginTop: 4 }}>
          Equity partly at cost: {account.unpriced_symbols.join(", ")}
        </div>
      )}
      {account.error && (
        <div data-testid="paper-lab-account-error" role="alert" style={{ fontSize: 12, color: theme.caution, marginTop: 4 }}>
          &#9888; {account.error}
        </div>
      )}
    </div>
  );
}

interface RowState<T> { data: T | null; loading: boolean; error: string | null }

function Section<T>({ title, state, children }: { title: string; state: RowState<T>; children: (rows: T) => ReactNode }) {
  return (
    <div style={{ background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}`, padding: "12px 16px" }}>
      <h2 style={{ fontSize: 16, fontWeight: 600, margin: "0 0 8px 0" }}>{title}</h2>
      {state.loading && state.data == null && <div style={{ color: theme.textSecondary, fontSize: 13 }}>Loading…</div>}
      {/* An unreadable ledger is an error, never an empty table ("no rows" would be a claim). */}
      {state.error && state.data == null && (
        <div role="alert" style={{ color: theme.caution, fontSize: 13 }}>&#9888; {state.error}</div>
      )}
      {state.data != null && children(state.data)}
    </div>
  );
}

function Table({ head, rows, empty, testId }: { head: string[]; rows: ReactNode[][]; empty: string; testId: string }) {
  if (rows.length === 0) {
    return <div data-testid={`${testId}-empty`} style={{ color: theme.textSecondary, fontSize: 13 }}>{empty}</div>;
  }
  const cell: CSSProperties = { padding: "6px 10px", borderBottom: `1px solid ${theme.border}`, textAlign: "left", whiteSpace: "nowrap" };
  return (
    <div style={{ overflowX: "auto" }}>
      <table data-testid={testId} style={{ width: "100%", borderCollapse: "collapse", fontSize: 13 }}>
        <thead>
          <tr>{head.map((h) => <th key={h} style={{ ...cell, color: theme.textSecondary, fontWeight: 500 }}>{h}</th>)}</tr>
        </thead>
        <tbody>
          {rows.map((r, i) => <tr key={i}>{r.map((c, j) => <td key={j} style={cell}>{c}</td>)}</tr>)}
        </tbody>
      </table>
    </div>
  );
}

function Box({ children, tone, testId }: { children: ReactNode; tone?: "error"; testId?: string }) {
  return (
    <div data-testid={testId} role={tone === "error" ? "alert" : undefined} style={{
      padding: 16, background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}`,
      color: tone === "error" ? theme.caution : theme.textSecondary,
    }}>
      {children}
    </div>
  );
}

const QTY = new Intl.NumberFormat("en-US", { maximumFractionDigits: 4 });
function fmtQty(q: number | null | undefined): string {
  return q == null || !Number.isFinite(q) ? "—" : QTY.format(q);
}

const TS = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "short" });
function fmtTs(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "—" : TS.format(d);
}
