import { useNavigate } from "react-router";
import { api, apiMeta } from "../api/client";
import type {
  ForwardTestSleeve,
  ForwardTestSnapshot,
  PaperOutcomeForwardTest,
  PaperOutcomesSnapshot,
  StrategyReportCardRow,
  StrategyReportCardSnapshot,
} from "../api/types";
import { ErrorState, InfoTip, Loading } from "../components/ui";
import { useApi } from "../hooks/useApi";
import { useAutoPoll } from "../hooks/useAutoPoll";
import { fmtNum, fmtPbo, fmtPct, fmtUsd } from "../format";
import { theme } from "../theme";
import { TabGuide } from "../components/TabGuide";
import { PaperOutcomesPanel, pctOrDash } from "./PaperOutcomesPanel";
import { RuleStudiesPanel } from "../components/RuleStudiesPanel";
import { EntryDecisionPanel } from "../components/EntryDecisionPanel";

/**
 * Strategy Report Card — every catalog Pilot's honest, PBO/DSR-gated backtest
 * ("Predicted") placed directly alongside its live paper-trading track
 * record ("Actual"), so an operator can see whether real results are
 * tracking what the backtest promised. Also includes non-Pilot "buckets" --
 * a strategy_id seen in closed paper trades with no catalog match (e.g. a
 * manually-run structure) -- which NEVER carry a predicted side (see
 * `pilots/strategy_report_card.py`).
 *
 * Predicted and Actual are two INDEPENDENT measurements with different units
 * and methodology (see `StrategyReportCardActual`'s field comments in
 * types.ts) -- they render as two visually distinct panels, never merged
 * into one combined verdict. A `null` value on either side renders "—",
 * never a fabricated "0"/"N/A" that could read as a real measured zero.
 */
/**
 * `embedded`: rendered as a tab of a tabbed screen (screens/TabbedScreens.tsx),
 * where the tab strip replaces this screen's own back link.
 */
export function StrategyReportCard({ embedded = false }: { embedded?: boolean } = {}) {
  const navigate = useNavigate();
  const { data, loading, error, status, reload } = useApi<StrategyReportCardSnapshot>(
    () => api.getStrategyReportCard(),
    []
  );
  useAutoPoll(reload, "observability", { hasError: error != null });
  // Fetched once; feeds both the Paper outcomes panel and the sleeves' expectancy / backtest columns.
  const outcomes = useApi<PaperOutcomesSnapshot>(() => api.getPaperOutcomes(), []);
  useAutoPoll(outcomes.reload, "observability", { hasError: outcomes.error != null });

  return (
    <div className="screen">
      {!embedded && (
        <button
          className="btn btn-link"
          style={{ paddingLeft: 0, marginBottom: "var(--s-4)" }}
          onClick={() => navigate("/strategies/health")}
        >
          ← Strategy Health
        </button>
      )}

      <div style={{ display: "flex", gap: "var(--s-2)", alignItems: "center", marginBottom: "var(--s-1)" }}>
        <h1 className="screen-title">Strategy Report Card</h1>
        {apiMeta.useMock && (
          <InfoTip triggerClassName="chip" content="Running on mock data">
            demo
          </InfoTip>
        )}
      </div>
      <p className="screen-sub" style={{ marginBottom: "var(--s-4)" }}>
        Predicted (validated backtest) vs. Actual (live paper-trading track record) --
        two independent measurements, shown side by side, never blended into one number.
      </p>

      <TabGuide tabKey="strategy-report-card" />

      <PaperOutcomesPanel
        data={outcomes.data ?? null}
        loading={outcomes.loading}
        error={outcomes.error}
        status={outcomes.status}
        onRetry={outcomes.reload}
      />

      <ForwardTestPanel outcomes={outcomes.data ?? null} />

      {/* Each panel owns its useApi, so one failing endpoint never blanks the other or the report card. */}
      <section aria-labelledby="rule-testing-heading" data-testid="rule-testing-section">
        <h2 id="rule-testing-heading" style={{ fontSize: "var(--t-title)", margin: "0 0 var(--s-1)", color: theme.textPrimary }}>
          Rule testing
        </h2>
        <p className="screen-sub" style={{ marginBottom: "var(--s-3)" }}>
          Pre-registered studies of the paper pipeline's entry and exit rules. Parameters are read-only here;
          live rule settings are edited on the Paper Broker screen.
        </p>
        <RuleStudiesPanel />
        <EntryDecisionPanel />
      </section>

      {loading && !data && <Loading lines={4} />}
      {!loading && error && <ErrorState message={error} status={status} onRetry={reload} />}
      {!error && data && (
        data.length === 0 ? (
          <div className="empty" style={{ padding: "var(--s-7-5)" }}>
            No strategies to report on yet.
          </div>
        ) : (
          <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-4)" }}>
            {data.map((row) => (
              <ReportCardRow key={row.pilot_id} row={row} />
            ))}
          </div>
        )
      )}
    </div>
  );
}

/** null -> "PASS"/"FAIL" would be dishonest for a row with no backtest at
 * all; "—" (never a fabricated "N/A"/"0") is what renders in that case. */
function GateLabel({ deployable }: { deployable: boolean | null }) {
  if (deployable === true) return <span style={{ color: theme.growth, fontWeight: 600 }}>PASS</span>;
  if (deployable === false) return <span style={{ color: theme.decline, fontWeight: 600 }}>FAIL</span>;
  return <span style={{ color: theme.textSecondary, fontWeight: 600 }}>—</span>;
}

function StatRow({ label, value, tip }: { label: string; value: string; tip?: string }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)" }}>
      <span style={{ color: theme.textSecondary }}>
        {label}
        {tip && (
          <InfoTip content={tip} triggerClassName="chip" triggerStyle={{ marginLeft: 4 }}>
            ?
          </InfoTip>
        )}
      </span>
      <span style={{ color: theme.textPrimary, fontFamily: "monospace" }}>{value}</span>
    </div>
  );
}

function ReportCardRow({ row }: { row: StrategyReportCardRow }) {
  const { predicted, actual } = row;

  return (
    <div
      style={{
        border: `1px solid ${theme.borderStrong}`,
        padding: "var(--s-4)",
        borderRadius: 8,
      }}
      data-testid={`report-card-row-${row.pilot_id}`}
    >
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", marginBottom: "var(--s-3)" }}>
        <h2 style={{ fontSize: "var(--t-title)", margin: 0, color: theme.textPrimary }}>{row.name}</h2>
        <span className="chip">{row.category}</span>
        {!row.is_pilot && (
          <InfoTip
            triggerClassName="chip"
            content="Seen in closed paper trades but has no matching entry in the Pilot catalog -- there is no backtest to report for it."
          >
            non-pilot bucket
          </InfoTip>
        )}
      </div>

      <div
        style={{
          display: "grid",
          gridTemplateColumns: "1fr 1fr",
          gap: "var(--s-4)",
        }}
      >
        {/* Predicted Panel */}
        <div
          style={{
            background: theme.surface2,
            padding: "var(--s-3)",
            borderRadius: 4,
            border: `1px solid ${theme.border}`,
          }}
        >
          <h3
            style={{
              fontSize: "var(--t-caption)",
              textTransform: "uppercase",
              letterSpacing: "0.05em",
              color: theme.textSecondary,
              marginBottom: "var(--s-2)",
            }}
          >
            Predicted (Backtest)
          </h3>

          <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-1)" }}>
            <StatRow label="Sharpe:" value={fmtNum(predicted.sharpe, 2)} />
            <StatRow label="Max DD:" value={fmtPct(predicted.max_drawdown, 1, { fromFraction: true })} />
            {/* A single-trial PBO is the gate's 0.0 convention, not a measurement. */}
            <StatRow
              label="PBO:"
              value={fmtPbo(predicted.pbo, predicted.pbo_basis, 1, { asPct: true })}
            />
            <StatRow label="DSR:" value={fmtNum(predicted.dsr, 2)} />
            {predicted.is_options_selling === true && (
              <StatRow
                label="Stress gate:"
                value={
                  predicted.stress_gate_passed === true
                    ? "passed"
                    : predicted.stress_gate_passed === false
                      ? "failed"
                      : "—"
                }
                tip="Options-selling strategies must also survive the OCT 2008 / FEB 2018 / MAR 2020 / AUG 2024 tail-scenario stress windows."
              />
            )}
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                marginTop: "var(--s-1)",
                paddingTop: "var(--s-1)",
                borderTop: `1px solid ${theme.border}`,
              }}
            >
              <span style={{ color: theme.textSecondary }}>Gate:</span>
              <GateLabel deployable={predicted.deployable} />
            </div>
            {predicted.reason && (
              <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted, marginTop: "var(--s-1)" }}>
                {predicted.reason}
              </div>
            )}
          </div>
        </div>

        {/* Actual Panel */}
        <div
          style={{
            background: theme.surface2,
            padding: "var(--s-3)",
            borderRadius: 4,
            border: `1px solid ${theme.border}`,
          }}
        >
          <h3
            style={{
              fontSize: "var(--t-caption)",
              textTransform: "uppercase",
              letterSpacing: "0.05em",
              color: theme.textSecondary,
              marginBottom: "var(--s-2)",
            }}
          >
            Actual (Live Paper Trading)
          </h3>

          <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-1)" }}>
            <StatRow
              label="Trades:"
              value={
                actual.unmeasured_trade_count > 0
                  ? `${actual.trade_count} (${actual.unmeasured_trade_count} unmeasured)`
                  : String(actual.trade_count)
              }
              tip={
                actual.unmeasured_trade_count > 0
                  ? "Unmeasured trades have no realized P&L on record; they are left out of the win rate and P&L totals, not counted as $0."
                  : undefined
              }
            />
            <StatRow
              label="Realized Sharpe"
              value={fmtNum(actual.realized_sharpe_proxy, 2)}
              tip="Per-trade realized-P&L proxy, annualized by the average holding period; not directly comparable to the Predicted side's backtest Sharpe (different unit and methodology)."
            />
            <StatRow
              label="Max DD (USD)"
              value={fmtUsd(actual.max_cumulative_drawdown_usd)}
              tip="Cumulative USD drawdown across closed paper trades -- not directly comparable to the Predicted side's fractional max_drawdown (dollars vs. a fraction of backtest equity)."
            />
            <StatRow label="Win rate:" value={fmtPct(actual.win_rate, 0, { fromFraction: true })} />
            <StatRow label="Avg P&L:" value={fmtPct(actual.avg_realized_pnl_pct, 2, { fromFraction: true, signed: true })} />
            <StatRow label="Total realized P&L:" value={fmtUsd(actual.total_realized_pnl_usd)} />
            {actual.reason && (
              <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted, marginTop: "var(--s-1)" }}>
                {actual.reason}
              </div>
            )}
            {/* M1 blinding (module sleeves only): the figures above cover already-seen trips only. */}
            {row.m1_blinding && (
              <div
                data-testid={`report-card-m1-blinding-${row.pilot_id}`}
                title={row.m1_blinding.reason}
                style={{ fontSize: "var(--t-caption)", color: theme.textMuted, marginTop: "var(--s-1)" }}
              >
                {row.m1_blinding.note}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

/** "+0.63" / "-1.00" / "—" for a target exposure (fraction of sleeve equity). */
function fmtExposure(x: number | null): string {
  if (x == null || !Number.isFinite(x)) return "—";
  return `${x >= 0 ? "+" : ""}${x.toFixed(2)}`;
}

function fmtQty(x: number | null): string {
  if (x == null || !Number.isFinite(x)) return "—";
  return x.toFixed(x === Math.trunc(x) ? 0 : 2);
}

/**
 * Paper sleeves -- every variant of the SPY timing strategies, paper-traded
 * as its own strategy_id in the paper account (`GET /strategy/forward-tests`).
 * Ledger facts and the latest cycle's target are shown as reported; a null is
 * "—" with its reason, never a 0.
 */
function ForwardTestPanel({ outcomes }: { outcomes: PaperOutcomesSnapshot | null }) {
  const { data, loading, error, status, reload } = useApi<ForwardTestSnapshot>(
    () => api.getStrategyForwardTests(),
    []
  );
  useAutoPoll(reload, "observability", { hasError: error != null });

  return (
    <section
      style={{
        border: `1px solid ${theme.borderStrong}`,
        padding: "var(--s-4)",
        borderRadius: 8,
        marginBottom: "var(--s-4)",
      }}
      data-testid="forward-test-panel"
    >
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", marginBottom: "var(--s-2)" }}>
        <h2 style={{ fontSize: "var(--t-title)", margin: 0, color: theme.textPrimary }}>Paper sleeves</h2>
        <InfoTip
          triggerClassName="chip"
          content="Each variant of the SPY timing strategies trades as its own sleeve in the paper account, from the same position logic its backtest uses (the target is set at the last completed daily close). Sleeve trades never count toward the paper track record and never feed the main pipeline's Kelly sizing or Edge Ratio."
        >
          ?
        </InfoTip>
      </div>
      {loading && !data && <Loading lines={3} />}
      {!loading && error && <ErrorState message={error} status={status} onRetry={reload} />}
      {!error && data && <ForwardTestBody data={data} outcomes={outcomes} />}
    </section>
  );
}

const RISK_CHECK_LABELS: Record<string, string> = {
  hmm_regime: "HMM regime",
  macro_kill_switch: "macro kill switch",
};

function riskCheckLabel(name: string): string {
  return RISK_CHECK_LABELS[name] ?? name;
}

function ForwardTestBody({ data, outcomes }: { data: ForwardTestSnapshot; outcomes: PaperOutcomesSnapshot | null }) {
  const byId = new Map<string, PaperOutcomeForwardTest>(
    (outcomes?.forward_tests ?? []).map((f) => [f.strategy_id, f])
  );
  const meta: string[] = [];
  if (!data.enabled) meta.push("Forward testing is turned off.");
  if (data.sleeve_cash != null) meta.push(`Each sleeve starts with ${fmtUsd(data.sleeve_cash)}.`);
  if (!data.targets_available) meta.push("No cycle has computed targets yet.");
  else if (data.ran === false && data.reason) meta.push(`Last cycle placed nothing: ${data.reason}.`);
  else if (data.session_date) meta.push(`Last targets: session ${data.session_date}.`);
  if (data.skipped_risk_checks && data.skipped_risk_checks.length > 0) {
    meta.push(`Regime gates skipped for sleeves: ${data.skipped_risk_checks.map(riskCheckLabel).join(", ")}.`);
  }
  if (data.ledger_error) meta.push(data.ledger_error);

  return (
    <>
      <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: "0 0 var(--s-3)" }}>
        {meta.join(" ")}
      </p>
      <div style={{ overflowX: "auto" }}>
        <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }}>
          <thead>
            <tr>
              <th style={{ textAlign: "left" }}>Sleeve</th>
              <th style={{ textAlign: "right" }}>Target</th>
              <th style={{ textAlign: "right" }}>Held</th>
              <th style={{ textAlign: "right" }}>Equity</th>
              <th style={{ textAlign: "right" }}>Trades</th>
              <th style={{ textAlign: "right" }}>Realized</th>
              <th style={{ textAlign: "right" }}>Expectancy</th>
              <th style={{ textAlign: "right" }}>Sharpe: paper / backtest</th>
              <th style={{ textAlign: "left" }}>Status</th>
            </tr>
          </thead>
          <tbody>
            {data.sleeves.map((s) => (
              <ForwardTestRow key={s.strategy_id} sleeve={s} outcome={byId.get(s.strategy_id) ?? null} />
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

function ForwardTestRow({ sleeve: s, outcome }: { sleeve: ForwardTestSleeve; outcome: PaperOutcomeForwardTest | null }) {
  const order = s.last_orders.length > 0 ? s.last_orders[s.last_orders.length - 1] : null;
  const status = order
    ? `${order.side} ${fmtQty(order.qty)} ${order.status}${order.error ? ` (${order.error})` : ""}`
    : s.skip ?? s.target_reason ?? "—";
  const pnlColor =
    s.realized_pnl == null || s.realized_pnl === 0
      ? theme.textPrimary
      : s.realized_pnl > 0
        ? theme.growth
        : theme.decline;
  return (
    <tr data-testid={`forward-test-row-${s.strategy_id}`}>
      <td>
        <div style={{ color: theme.textPrimary }}>{s.pilot_id ?? s.strategy}</div>
        <div style={{ color: theme.textMuted }}>{s.variant}</div>
      </td>
      <td style={{ textAlign: "right", fontFamily: "monospace" }} title={s.target_reason ?? undefined}>
        {fmtExposure(s.target_exposure)}
      </td>
      <td style={{ textAlign: "right", fontFamily: "monospace" }}>
        {s.held_qty == null ? "—" : `${fmtQty(s.held_qty)} ${s.symbol}`}
      </td>
      <td style={{ textAlign: "right", fontFamily: "monospace" }}>{fmtUsd(s.sleeve_equity)}</td>
      <td style={{ textAlign: "right", fontFamily: "monospace" }}>
        {s.closed_trades == null ? "—" : `${s.closed_trades}${s.closed_trades > 0 ? ` (${s.wins == null ? "—" : s.wins} won)` : ""}`}
      </td>
      <td style={{ textAlign: "right", fontFamily: "monospace", color: pnlColor }}>{fmtUsd(s.realized_pnl)}</td>
      <td
        style={{ textAlign: "right", fontFamily: "monospace" }}
        title={outcome == null ? "no paper outcomes for this sleeve" : outcome.expectancy_pct == null ? outcome.reason ?? "unavailable" : undefined}
      >
        {pctOrDash(outcome?.expectancy_pct, true)}
      </td>
      <td
        style={{ textAlign: "right", fontFamily: "monospace" }}
        title={outcome == null || outcome.sharpe_proxy == null || outcome.backtest_sharpe == null ? outcome?.reason ?? "unavailable" : undefined}
      >
        {fmtNum(outcome?.sharpe_proxy, 2)} / {fmtNum(outcome?.backtest_sharpe, 2)}
      </td>
      <td style={{ color: theme.textSecondary }}>{status}</td>
    </tr>
  );
}
