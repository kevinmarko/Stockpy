import { Fragment, memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useSearchParams } from "react-router";
import { api } from "../api/client";
import { useApi } from "../hooks/useApi";
import { useMutation } from "../hooks/useMutation";
import { CorporateActionsPanel } from "../components/CorporateActionsPanel";
import { TabGuide } from "../components/TabGuide";
import { Modal } from "../components/Modal";
import { RetrospectiveDetailModal } from "../components/RetrospectiveDetailModal";
import { SymbolInput } from "../components/SymbolInput";
import { theme } from "../theme";
import { EquityOrderTicket } from "../components/EquityOrderTicket";
import { TradeQualityControlsPanel } from "../components/TradeQualityControlsPanel";
import type { PaperBrokerClosedTrade, PaperBrokerOrder, PaperOwnerKind, PaperPortfolioResponse, Quote } from "../api/types";
import { PortfolioAnalytics } from "../components/paper/PortfolioAnalytics";
import { PaperBookRisk } from "../components/paper/PaperBookRisk";
import { PositionWorkbench } from "../components/paper/PositionWorkbench";
import { fmtUsd } from "../format";
import { closeReasonLabel } from "../lib/closeReasons";
import { ExtQuoteDetail } from "../components/paper/ExtQuoteDetail";
import { FillDetail, fillImpactText, fillImpactTitle, fmtAdvShare } from "../components/paper/FillDetail";
import { PaperSessionIndicator } from "../components/paper/PaperSessionIndicator";
import { SessionTag } from "../components/paper/SessionTag";
import { LabLedgerPanel, SleevesLedgerPanel } from "../components/paper/LabLedgerPanel";
import { isMainLedgerLeg } from "../components/paper/PositionWorkbench";
import { OutcomeWithheld } from "../components/paper/OutcomeWithheld";

// Loading/error placeholder for the screen's core (always-on) data sections.
function CoreSectionLoading({ label }: { label: string }) {
  return (
    <div style={{ padding: 24, textAlign: "center", color: theme.textSecondary, background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}` }}>
      {label}
    </div>
  );
}

function CoreSectionError({ label, error }: { label: string; error: string }) {
  return (
    <div style={{ padding: 24, textAlign: "center", color: theme.decline, background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}` }}>
      {label}: {error}
    </div>
  );
}

type PaperView = "portfolio" | "trade" | "orders" | "closed" | "controls" | "lab" | "sleeves" | "corporate-actions";
const PAPER_VIEWS: { id: PaperView; label: string }[] = [
  { id: "portfolio", label: "Portfolio" },
  { id: "trade", label: "Trade" },
  { id: "orders", label: "Orders" },
  { id: "closed", label: "Closed trades" },
  { id: "controls", label: "Trade quality controls" },
  // The separate paper-lab ledger (execution/paper_lab_ledger.py): its own cash and rows.
  { id: "lab", label: "Lab ledger" },
  // The separate paper-sleeves ledger (execution/paper_sleeves_ledger.py): the forward-test,
  // module and rule-arm sleeves' new positions from the switch date, with their own cash.
  { id: "sleeves", label: "Sleeves ledger" },
  // Splits and cash dividends the main paper ledger applied (GET /pilots/paper-broker/corporate-actions).
  { id: "corporate-actions", label: "Corporate actions" },
];

// One module-level formatter: building a Date + toLocaleString per row re-created an
// Intl formatter for every row on every render. An unparseable stamp is "—", never "Invalid Date".
const ROW_TS_FORMAT = new Intl.DateTimeFormat(undefined, { dateStyle: "short", timeStyle: "medium" });
function fmtRowTs(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "—" : ROW_TS_FORMAT.format(d);
}

const ORDER_COLS = 10;
const CLOSED_COLS = 12;

// Memoized rows: with stable props (row object from the API, a boolean, a useCallback toggle),
// toggling one row's quote detail re-renders that row only.
const OrderRow = memo(function OrderRow({ o, open, onToggle }: { o: PaperBrokerOrder; open: boolean; onToggle: (id: string) => void }) {
  const orderExt = o.session === "pre" || o.session === "post";
  return (
    <Fragment>
      <tr style={{ borderBottom: open ? "none" : `1px solid ${theme.border}` }}>
        <td style={{ padding: "12px 16px", whiteSpace: "nowrap" }}>{fmtRowTs(o.created_at)}</td>
        <td style={{ padding: "12px 16px", fontWeight: 500 }}>{o.symbol}</td>
        <td style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 13 }}>{o.strategy_id ?? "—"}</td>
        <td style={{ padding: "12px 16px", whiteSpace: "nowrap" }} data-testid={`paper-order-session-${o.order_id}`}>
          {/* session_error is the fill-quote lookup failing; the order's own session (order_kind / time)
              is still valid, so the error goes to the quote detail only. */}
          <SessionTag session={o.session} source={o.session_source} />
          <button
            type="button"
            aria-expanded={open}
            aria-label={`${open ? "Hide" : "Show"} quote and fill details for order ${o.order_id}`}
            onClick={() => onToggle(o.order_id)}
            style={{ marginLeft: 6, background: "none", border: "none", color: theme.accent, cursor: "pointer", fontSize: 12 }}
          >
            {open ? "Hide details" : "Details"}
          </button>
        </td>
        <td style={{ padding: "12px 16px", color: o.side === "BUY" ? theme.growth : theme.decline }}>{o.side}</td>
        <td style={{ padding: "12px 16px", textAlign: "right" }}>{o.qty}</td>
        {/* price is null for an unfilled/rejected order -- "—", never "$0.00" */}
        <td style={{ padding: "12px 16px", textAlign: "right" }} data-testid={`paper-order-price-${o.order_id}`}>{fmtUsd(o.price)}</td>
        <td style={{ padding: "12px 16px" }} data-testid={`paper-order-status-${o.order_id}`}>
          {o.status === "partially_filled" ? (
            <span title="The paper participation cap filled only part of the order; the remainder was cancelled.">
              partially filled
            </span>
          ) : o.status}
        </td>
        <td style={{ padding: "12px 16px", textAlign: "right" }} data-testid={`paper-order-filled-${o.order_id}`}>
          {/* A partial fill shows filled of ordered, so the cancelled remainder is visible. */}
          {o.status === "partially_filled" ? `${o.filled_qty} of ${o.qty}` : o.filled_qty}
          {o.filled_avg_price != null ? ` @ $${o.filled_avg_price.toFixed(2)}` : ""}
        </td>
        {/* Market impact from the stored fill context: measured bps, else "—" with the reason. */}
        <td style={{ padding: "12px 16px", textAlign: "right", whiteSpace: "nowrap" }} title={fillImpactTitle(o.fill)} data-testid={`paper-order-impact-${o.order_id}`}>
          {fillImpactText(o.fill)}
          {o.fill?.adv_participation != null && (
            <div style={{ color: theme.textSecondary, fontSize: 12 }}>{`${fmtAdvShare(o.fill.adv_participation)} ADV`}</div>
          )}
        </td>
      </tr>
      {open && (
        <tr style={{ borderBottom: `1px solid ${theme.border}` }} data-testid={`paper-order-quote-${o.order_id}`}>
          <td colSpan={ORDER_COLS} style={{ padding: "4px 16px 12px" }}>
            <ExtQuoteDetail quote={o.ext_quote} side={o.side} extended={orderExt} /* SELL-only pointer: an order row cannot tell whether a BUY covers a short */ session={o.session} error={o.session_error} />
            <FillDetail fill={o.fill} />
          </td>
        </tr>
      )}
    </Fragment>
  );
});

const ClosedTradeRow = memo(function ClosedTradeRow({
  t, open, onToggle, onAutopsy,
}: { t: PaperBrokerClosedTrade; open: boolean; onToggle: (id: number) => void; onAutopsy: (id: number) => void }) {
  // M1 blinding: a module-sleeve trip entered after M1's cutoff arrives with its outcome
  // fields null and `outcome_withheld` set (redact_trade_rows); render "withheld", never $0.00.
  const withheld = t.outcome_withheld ?? null;
  return (
    <Fragment>
      <tr style={{ borderBottom: open ? "none" : `1px solid ${theme.border}` }}>
        <td style={{ padding: "12px 16px", whiteSpace: "nowrap" }}>{fmtRowTs(t.exit_ts)}</td>
        <td style={{ padding: "12px 16px", fontWeight: 500 }}>{t.symbol}</td>
        <td style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 13 }}>{t.strategy_id ?? "—"}</td>
        <td style={{ padding: "12px 16px", whiteSpace: "nowrap" }} data-testid={`paper-trade-session-${t.trade_id}`}>
          <div style={{ display: "flex", flexDirection: "column", gap: 4, alignItems: "flex-start" }}>
            <SessionTag prefix="entry" session={t.entry_session} source={t.entry_session_source} error={t.session_error} testId="session-tag-entry" />
            <SessionTag prefix="exit" session={t.exit_session} source={t.exit_session_source} testId="session-tag-exit" />
            <button
              type="button"
              aria-expanded={open}
              aria-label={`${open ? "Hide" : "Show"} extended-hours quotes for trade ${t.trade_id}`}
              onClick={() => onToggle(t.trade_id)}
              style={{ background: "none", border: "none", padding: 0, color: theme.accent, cursor: "pointer", fontSize: 12 }}
            >
              {open ? "Hide quotes" : "Quotes"}
            </button>
          </div>
        </td>
        <td style={{ padding: "12px 16px", color: t.side === "BUY" ? theme.growth : theme.decline }}>{t.side}</td>
        <td style={{ padding: "12px 16px", textAlign: "right" }}>{t.qty}</td>
        <td style={{ padding: "12px 16px", textAlign: "right" }}>${t.entry_price.toFixed(2)}</td>
        <td style={{ padding: "12px 16px", textAlign: "right" }} data-testid={`paper-trade-exit-${t.trade_id}`}>
          {withheld ? <OutcomeWithheld reason={withheld} /> : t.exit_price != null ? `$${t.exit_price.toFixed(2)}` : "—"}
        </td>
        <td
          style={{ padding: "12px 16px", textAlign: "right", color: t.realized_pnl == null ? theme.textMuted : t.realized_pnl >= 0 ? theme.growth : theme.decline }}
          data-testid={`paper-trade-pnl-${t.trade_id}`}
        >
          {withheld ? <OutcomeWithheld reason={withheld} /> : t.realized_pnl != null ? `$${t.realized_pnl.toFixed(2)}` : "—"}
        </td>
        <td style={{ padding: "12px 16px", textAlign: "right", color: t.realized_pnl_pct == null ? theme.textMuted : t.realized_pnl_pct >= 0 ? theme.growth : theme.decline }}>
          {withheld ? <OutcomeWithheld reason={withheld} /> : t.realized_pnl_pct != null ? `${(t.realized_pnl_pct * 100).toFixed(2)}%` : "—"}
        </td>
        <td style={{ padding: "12px 16px", color: theme.textSecondary }} title={t.close_reason}>{closeReasonLabel(t.close_reason)}</td>
        <td style={{ padding: "12px 16px", textAlign: "center" }}>
          {/* No autopsy for a withheld trip: its outcome, excursion and narrative are M1's sample. */}
          {withheld ? (
            <OutcomeWithheld reason={withheld} testId={`paper-trade-autopsy-withheld-${t.trade_id}`} />
          ) : (
            <button
              type="button"
              className="btn btn-neutral"
              onClick={() => onAutopsy(t.trade_id)}
              style={{ padding: "4px 8px", fontSize: 11 }}
            >
              Autopsy &rarr;
            </button>
          )}
        </td>
      </tr>
      {open && (
        <tr style={{ borderBottom: `1px solid ${theme.border}` }} data-testid={`paper-trade-quote-${t.trade_id}`}>
          <td colSpan={CLOSED_COLS} style={{ padding: "4px 16px 12px", display: "table-cell" }}>
            <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              <ExtQuoteDetail title="Entry quote" quote={t.entry_ext_quote} session={t.entry_session} error={t.session_error} />
              {/* session_error covers the entry lookup only; the exit session is read from the row itself. */}
              <ExtQuoteDetail title="Exit quote" quote={t.exit_ext_quote} session={t.exit_session} />
            </div>
          </td>
        </tr>
      )}
    </Fragment>
  );
});

/**
 * Refetch a kept-mounted section when its tab is shown again (or when dataVersion bumps while
 * shown). While hidden nothing fetches; the hidden bump is covered by the refetch on next show.
 * Existing rows stay on screen during the reload (useApi keeps `data`).
 */
function useRefreshWhenShown<T>(state: { data: T | null; reload: () => void }, active: boolean, dataVersion: number) {
  const reloadRef = useRef(state.reload);
  reloadRef.current = state.reload;
  const mounted = useRef(false);
  useEffect(() => {
    if (!mounted.current) { mounted.current = true; return; } // first mount: useApi already fetches
    if (active) reloadRef.current();
  }, [active, dataVersion]);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  useEffect(() => { if (state.data) setUpdatedAt(new Date()); }, [state.data]);
  return updatedAt;
}

function FreshnessCaption({ loading, hasData, updatedAt, testId }: { loading: boolean; hasData: boolean; updatedAt: Date | null; testId: string }) {
  if (!hasData) return null;
  return (
    <div data-testid={testId} style={{ fontSize: 11, color: theme.textSecondary, marginTop: 6 }}>
      {loading ? "refreshing\u2026" : updatedAt ? `updated ${updatedAt.toLocaleTimeString()}` : null}
    </div>
  );
}

function OrdersSection({ dataVersion, active }: { dataVersion: number; active: boolean }) {
  const orders = useApi(() => api.getPaperBrokerOrders(100));
  const updatedAt = useRefreshWhenShown(orders, active, dataVersion);
  const [openOrders, setOpenOrders] = useState<ReadonlySet<string>>(() => new Set());
  const toggleOrder = useCallback((id: string) =>
    setOpenOrders((prev) => {
      const next = new Set(prev);
      if (!next.delete(id)) next.add(id);
      return next;
    }), []);
  return (
    <div>
  
            <h2 style={{ fontSize: 18, fontWeight: 600, marginBottom: 12 }}>Orders (Last 100)</h2>
            <div style={{ background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}`, overflowX: "auto" }}>
              <table style={{ width: "100%", borderCollapse: "collapse", textAlign: "left" }}>
                <thead>
                  <tr style={{ borderBottom: `1px solid ${theme.border}` }}>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Date</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Symbol</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Strategy</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Session</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Side</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Qty</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Price</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Status</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Filled</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }} title="Square-root market impact the paper broker charged, from each order's stored fill context">Impact</th>
                  </tr>
                </thead>
                <tbody>
                  {orders.loading && !orders.data && (
                    <tr>
                      <td colSpan={ORDER_COLS} style={{ padding: 24, textAlign: "center", color: theme.textSecondary }}>Loading orders...</td>
                    </tr>
                  )}
                  {orders.error && !orders.data && (
                    <tr>
                      <td colSpan={ORDER_COLS} style={{ padding: 24, textAlign: "center", color: theme.decline }}>Failed to load orders: {orders.error}</td>
                    </tr>
                  )}
                  {orders.data?.length === 0 && (
                    <tr>
                      <td colSpan={ORDER_COLS} style={{ padding: 24, textAlign: "center", color: theme.textSecondary }}>No recent orders</td>
                    </tr>
                  )}
                  {orders.data?.map(o => (
                    <OrderRow key={o.order_id} o={o} open={openOrders.has(o.order_id)} onToggle={toggleOrder} />
                  ))}
                </tbody>
              </table>
            </div>
            <FreshnessCaption loading={orders.loading} hasData={!!orders.data} updatedAt={updatedAt} testId="paper-orders-fresh" />
          </div>);
}

function ClosedTradesSection({ dataVersion, active, onAutopsy }: { dataVersion: number; active: boolean; onAutopsy: (id: number) => void }) {
  const closedTrades = useApi(() => api.getPaperBrokerClosedTrades(100));
  const updatedAt = useRefreshWhenShown(closedTrades, active, dataVersion);
  const [openTrades, setOpenTrades] = useState<ReadonlySet<number>>(() => new Set());
  const toggleTrade = useCallback((id: number) =>
    setOpenTrades((prev) => {
      const next = new Set(prev);
      if (!next.delete(id)) next.add(id);
      return next;
    }), []);
  return (
    <div>
            <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 12 }}>
              <h2 style={{ fontSize: 18, fontWeight: 600, margin: 0 }}>Closed Trades</h2>
              <Link
                to="/retrospective"
                style={{
                  fontSize: 13,
                  color: "#818cf8",
                  textDecoration: "none",
                  fontWeight: 600,
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 4,
                }}
              >
                View Retrospective Journal &rarr;
              </Link>
            </div>
            <div style={{ background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}`, overflowX: "auto" }}>
              <table style={{ width: "100%", borderCollapse: "collapse", textAlign: "left" }}>
                <thead>
                  <tr style={{ borderBottom: `1px solid ${theme.border}` }}>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Exit Time</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Symbol</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Strategy</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Session (entry / exit)</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Side</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Qty</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Entry Price</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Exit Price</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Realized P&L</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "right" }}>Realized P&L %</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600 }}>Close Reason</th>
                    <th style={{ padding: "12px 16px", color: theme.textSecondary, fontSize: 12, fontWeight: 600, textAlign: "center" }}>Autopsy</th>
                  </tr>
                </thead>
                <tbody>
                  {closedTrades.loading && !closedTrades.data && (
                    <tr>
                      <td colSpan={CLOSED_COLS} style={{ padding: 24, textAlign: "center", color: theme.textSecondary }}>Loading closed trades...</td>
                    </tr>
                  )}
                  {closedTrades.error && !closedTrades.data && (
                    <tr>
                      <td colSpan={CLOSED_COLS} style={{ padding: 24, textAlign: "center", color: theme.decline }}>Failed to load closed trades: {closedTrades.error}</td>
                    </tr>
                  )}
                  {closedTrades.data?.length === 0 && (
                    <tr>
                      <td colSpan={CLOSED_COLS} style={{ padding: 24, textAlign: "center", color: theme.textSecondary }}>No closed trades</td>
                    </tr>
                  )}
                  {closedTrades.data?.map(t => (
                    <ClosedTradeRow key={t.trade_id} t={t} open={openTrades.has(t.trade_id)} onToggle={toggleTrade} onAutopsy={onAutopsy} />
                  ))}
                </tbody>
              </table>
            </div>
            <FreshnessCaption loading={closedTrades.loading} hasData={!!closedTrades.data} updatedAt={updatedAt} testId="paper-closed-fresh" />
          </div>);
}

export function PaperBroker() {
  const account = useApi(() => api.getPaperBrokerAccount());
  const portfolio = useApi<PaperPortfolioResponse>(() => api.getPaperPortfolio());
  // Bumped after a reset / ticket clear so the lazily mounted Orders and Closed trades sections refetch.
  const [dataVersion, setDataVersion] = useState(0);

  const [showResetModal, setShowResetModal] = useState(false);
  // Reset cash comes from the live FMP_PAPER_STARTING_CASH setting (GET /thresholds),
  // never a guessed number: the field stays empty/disabled until it loads, and empty
  // when the setting is unavailable. `resetCashInput` holds only what the operator typed.
  // Deliberately a fresh GET /thresholds, not help/thresholds.ts's session-cached loader: a reset
  // must show the starting cash as it is now, and the cached copy can be stale after a settings change.
  // It is fetched when the modal opens, not at mount, so the prefill is current.
  const [thresholdsData, setThresholdsData] = useState<Awaited<ReturnType<typeof api.getThresholds>> | null>(null);
  const [thresholdsLoading, setThresholdsLoading] = useState(false);
  const thresholdsSeq = useRef(0);
  const loadThresholds = useCallback(() => {
    const seq = ++thresholdsSeq.current;
    setThresholdsData(null);
    setThresholdsLoading(true);
    api.getThresholds().then(
      (d) => { if (seq === thresholdsSeq.current) { setThresholdsData(d); setThresholdsLoading(false); } },
      () => { if (seq === thresholdsSeq.current) { setThresholdsData(null); setThresholdsLoading(false); } },
    );
  }, []);
  const [resetCashInput, setResetCashInput] = useState<string | null>(null);
  const liveStartingCash = thresholdsData?.fmp_paper_starting_cash ?? null;
  const resetCashText = resetCashInput ?? (liveStartingCash != null ? String(liveStartingCash) : "");
  const resetCash = resetCashText.trim() === "" ? null : Number(resetCashText);
  const resetCashValid = resetCash != null && Number.isFinite(resetCash) && resetCash > 0;
  const resetCashLoading = thresholdsLoading;
  // Opening starts from the live setting and closing discards what was typed, so a stale value never persists.
  // Both also clear the previous attempt's mutation error so a reopened modal starts clean.
  const resetMutation = useMutation((cash: number) => api.resetPaperBroker(cash));
  const resetMutationReset = resetMutation.reset;
  const openResetModal = () => { resetMutationReset(); setResetCashInput(null); setShowResetModal(true); loadThresholds(); };
  const closeResetModal = () => { resetMutationReset(); thresholdsSeq.current++; setThresholdsLoading(false); setResetCashInput(null); setShowResetModal(false); };
  const [retroTradeId, setRetroTradeId] = useState<number | null>(null);

  // Quick Trade state -- a free-text "trade any FMP-quotable symbol" entry
  // point. Everything else on this screen (positions, orders) only ever
  // surfaces symbols the platform already tracks; this is the one path that
  // lets the operator paper-trade a ticker outside the pipeline's
  // watchlist/universe, which the backend has always allowed
  // (execution/fmp_paper_broker.py has no watchlist/universe gate).
  const [searchParams, setSearchParams] = useSearchParams();
  const [quickTradeSymbol, setQuickTradeSymbol] = useState<string | null>(null);
  const [quickTradeQuote, setQuickTradeQuote] = useState<Quote | null>(null);
  const [quickTradeError, setQuickTradeError] = useState<string | null>(null);
  const [quickTradeLoading, setQuickTradeLoading] = useState(false);

  const handleReset = async () => {
    if (!resetCashValid || resetCash == null) return;
    // run() resolves undefined when the request failed (the error is on the hook); a stale
    // `resetMutation.error` read after the await would still be the previous render's value.
    const result = await resetMutation.run(resetCash);
    if (result !== undefined) {
      closeResetModal();
      account.reload();
      portfolio.reload();
      setDataVersion((v) => v + 1);
    }
  };

  // Which section is open. `?view=` keeps it linkable; the old
  // `#trade-quality-controls` anchor (RuleStudiesPanel's CONTROLS_LINK) opens Controls.
  const location = useLocation();
  const viewParam = searchParams.get("view");
  const view: PaperView =
    PAPER_VIEWS.find((v) => v.id === viewParam)?.id ??
    (location.hash === "#trade-quality-controls"
      ? "controls"
      : searchParams.get("quickTradeSymbol")
        ? "trade"
        : "portfolio");
  // Lab / Sleeves ledger: separate accounts, so the MAIN account's strip and Reset are hidden there.
  const separateLedgerView = view === "lab" || view === "sleeves";
  const [ordersSeen, setOrdersSeen] = useState(false);
  const [closedSeen, setClosedSeen] = useState(false);
  useEffect(() => {
    if (view === "orders") setOrdersSeen(true);
    if (view === "closed") setClosedSeen(true);
  }, [view]);
  const setView = (v: PaperView) => {
    const next = new URLSearchParams(searchParams);
    next.set("view", v);
    setSearchParams(next, { replace: true });
  };

  // Workbench selection and owner filter live here so the analytics band can drive them.
  const [ownerFilter, setOwnerFilter] = useState<PaperOwnerKind | null>(null);
  const [selectedSymbol, setSelectedSymbol] = useState<string | null>(null);
  const defaultSymbol = useMemo(() => {
    // Main ledger only: the workbench lists (and trades) the main account, never the sleeves ledger.
    const rows = (portfolio.data?.positions ?? []).filter(isMainLedgerLeg);
    const priced = rows.filter((r) => r.market_value != null);
    const main = priced.filter((r) => r.owner_kind === "main_pipeline");
    const pool = main.length ? main : priced.length ? priced : rows;
    return [...pool].sort((a, b) => Math.abs(b.market_value ?? 0) - Math.abs(a.market_value ?? 0))[0]?.symbol ?? null;
  }, [portfolio.data]);
  const activeSymbol = selectedSymbol ?? defaultSymbol;
  const tradeFromWorkbench = (symbol: string) => {
    setView("trade");
    void handleQuickTradeSubmit(symbol);
  };

  // Last-request-wins: SymbolInput's Enter (and its exact-match auto-submit)
  // can fire while an earlier quote lookup is still in flight. Without this,
  // whichever response landed LAST would win, so a slow lookup for the
  // previous ticker could overwrite the one just asked for. Each submit takes
  // a sequence number and only the newest one may write state.
  const quickTradeSeq = useRef(0);

  const handleQuickTradeSubmit = async (symbol: string) => {
    const seq = ++quickTradeSeq.current;
    const isLatest = () => seq === quickTradeSeq.current;
    setQuickTradeError(null);
    setQuickTradeQuote(null);
    setQuickTradeSymbol(null);
    setQuickTradeLoading(true);
    try {
      const quotes = await api.getDataQuotes([symbol]);
      if (!isLatest()) return; // superseded by a newer submit
      const quote = quotes[symbol];
      // Fail closed (CONSTRAINT #6): no quote, or a quote with a null price,
      // must never open an order ticket seeded with a fabricated $0 spot
      // price -- surface an honest error instead.
      if (!quote || quote.price == null) {
        setQuickTradeError(`No live quote available for "${symbol}". Check the ticker and try again.`);
      } else {
        setQuickTradeQuote(quote);
        setQuickTradeSymbol(symbol);
      }
    } catch (e) {
      if (isLatest()) setQuickTradeError(e instanceof Error ? e.message : "Quote lookup failed.");
    } finally {
      if (isLatest()) setQuickTradeLoading(false);
    }
  };

  // One-way, fire-and-forget handoff from webapp/src/screens/SymbolScreener.tsx
  // -- the only cross-screen data-passing pattern already used in this
  // codebase (matches Commands.tsx's `?builder=` param), so no new
  // store/context is introduced. Fires at most once per mount (a `useRef`
  // guard, not the `searchParams` object itself, since a fresh
  // `URLSearchParams` instance is constructed on every render and would
  // otherwise refire the quote lookup on every re-render).
  const quickTradeHandoffDone = useRef(false);
  useEffect(() => {
    if (quickTradeHandoffDone.current) return;
    const symbol = searchParams.get("quickTradeSymbol");
    if (symbol) {
      quickTradeHandoffDone.current = true;
      void handleQuickTradeSubmit(symbol.trim().toUpperCase());
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", width: "100%", overflow: "hidden" }}>
      <div style={{
        padding: "10px 16px",
        borderBottom: `1px solid ${theme.border}`,
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
        flexShrink: 0
      }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 20, fontWeight: 600 }}>Paper Broker</h1>
          <div style={{ fontSize: 12, color: theme.textSecondary, marginTop: 2 }}>
            Simulated execution against real market quotes
          </div>
        </div>
        <div style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
          {/* Resets the MAIN account only, so it is hidden on the separate-ledger tabs. */}
          {!separateLedgerView && (
          <button
            onClick={openResetModal}
            style={{
              padding: "8px 14px",
              background: theme.surface,
              border: `1px solid ${theme.border}`,
              color: theme.textPrimary,
              borderRadius: 4,
              cursor: "pointer",
              fontWeight: 500,
              fontSize: 13,
            }}
          >
            Reset Paper Account
          </button>
          )}
        </div>
      </div>


      <div style={{ flex: 1, overflowY: "auto", padding: "12px 16px 24px", display: "flex", flexDirection: "column", gap: 12 }}>
        <PaperSessionIndicator />

        {account.loading && !account.data && !separateLedgerView && (
          <CoreSectionLoading label="Loading account summary..." />
        )}
        {account.error && !account.data && !separateLedgerView && (
          <CoreSectionError label="Failed to load account summary" error={account.error} />
        )}
        {/* The strip is the MAIN account; the Lab / Sleeves ledger tabs show their own numbers instead. */}
        {account.data && !separateLedgerView && (
          <div
            data-testid="paper-account-strip"
            style={{ padding: "10px 16px", background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}` }}
          >
            <div style={{ display: "flex", flexWrap: "wrap", gap: "8px 28px", alignItems: "baseline" }}>
              {([
                { label: "Equity", value: account.data.equity, id: "equity" },
                { label: "Cash", value: account.data.cash, id: "cash" },
                { label: "Buying Power", value: account.data.buying_power, id: "buying-power" },
              ] as const).map((m) => (
                <div key={m.id} style={{ display: "flex", flexDirection: "column", minWidth: 0 }} data-testid={`paper-account-${m.id}`}>
                  <span style={{ color: theme.textSecondary, fontSize: 12 }}>{m.label}</span>
                  {/* null = the backend could not value it: "—", never $0.00 */}
                  <span style={{ fontSize: 20, fontWeight: 600 }}>{fmtUsd(m.value)}</span>
                </div>
              ))}
            </div>
            {account.data.unpriced_symbols && account.data.unpriced_symbols.length > 0 && (
              <div data-testid="paper-account-unpriced" style={{ fontSize: 12, color: theme.caution, marginTop: 4 }}>
                Equity partly at cost: {account.data.unpriced_symbols.join(", ")}
              </div>
            )}
            {account.data.error && (
              <div data-testid="paper-account-error" role="alert" style={{ fontSize: 12, color: theme.caution, marginTop: 4 }}>
                &#9888; {account.data.error}
              </div>
            )}
          </div>
        )}

        <div role="tablist" aria-label="Paper Broker sections" style={{ display: "flex", gap: 4, flexWrap: "wrap", borderBottom: `1px solid ${theme.border}` }}>
          {PAPER_VIEWS.map((v) => (
            <button
              key={v.id}
              type="button"
              role="tab"
              aria-selected={view === v.id}
              data-testid={`paper-view-${v.id}`}
              onClick={() => setView(v.id)}
              style={{
                border: "none",
                background: "none",
                padding: "8px 14px",
                cursor: "pointer",
                fontSize: 14,
                color: view === v.id ? theme.textPrimary : theme.textSecondary,
                fontWeight: view === v.id ? 600 : 400,
                borderBottom: `2px solid ${view === v.id ? theme.accent : "transparent"}`,
                marginBottom: -1,
              }}
            >
              {v.label}
            </button>
          ))}
        </div>

        <TabGuide tabKey="paper-broker" />

        {view === "trade" && (
          <div role="tabpanel">
        {/* Quick Trade -- paper-trade ANY FMP-quotable symbol, not just what's
            already tracked in your watchlist/pipeline universe. Everything
            else on this screen (positions, orders)
            only ever surfaces symbols the platform already knows about. */}
        <div data-testid="paper-quick-trade" style={{
          padding: 20,
          background: theme.surface,
          borderRadius: 8,
          border: `1px solid ${theme.border}`,
          display: "flex",
          flexDirection: "column",
          gap: 12
        }}>
          <div>
            <h2 style={{ fontSize: 18, fontWeight: 600, margin: "0 0 4px 0" }}>🔍 Quick Trade — Any Symbol</h2>
            <div style={{ color: theme.textSecondary, fontSize: 13 }}>
              Paper-trade any FMP-quotable ticker, even one outside your tracked watchlist.
            </div>
            <div style={{ color: theme.textMuted, fontSize: 12, marginTop: 4 }}>
              This is a manual, paper-only trade — Autopilot's automated signals only act on
              symbols in your tracked universe (watchlist, holdings, or discovered scan
              candidates), so a Quick Trade here doesn't change what it does on its own.
            </div>
          </div>
          <SymbolInput
            key={searchParams.get("quickTradeSymbol") ?? "quick-trade"}
            initial={searchParams.get("quickTradeSymbol")?.trim().toUpperCase() ?? ""}
            label="Symbol"
            hint="Enter any ticker FMP can quote — not limited to your tracked watchlist."
            onSubmit={handleQuickTradeSubmit}
            pending={quickTradeLoading}
            buttonText="Get Quote"
            testId="quick-trade-symbol-input"
            requireExactMatch
            autoSubmitOnExactMatch
          />
          {quickTradeError && (
            <div style={{
              padding: "10px 14px",
              background: "rgba(239, 68, 68, 0.15)",
              color: theme.decline,
              borderRadius: 6,
              fontSize: 13,
              fontWeight: 500
            }}>
              {quickTradeError}
            </div>
          )}
          {quickTradeSymbol && quickTradeQuote && quickTradeQuote.price != null && (
            <>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                <div style={{ fontSize: 13, color: theme.textSecondary }}>
                  {quickTradeSymbol}: <strong style={{ color: theme.textPrimary }}>${quickTradeQuote.price.toFixed(2)}</strong>
                  {quickTradeQuote.is_stale && <span style={{ color: theme.caution, marginLeft: 6 }}>(delayed)</span>}
                </div>
              </div>
              <EquityOrderTicket
                key={`quick-trade-${quickTradeSymbol}`}
                symbol={quickTradeSymbol}
                spotPrice={quickTradeQuote.price}
                onClear={() => {
                  setQuickTradeSymbol(null);
                  setQuickTradeQuote(null);
                  account.reload();
                  portfolio.reload();
                  setDataVersion((v) => v + 1);
                }}
              />
            </>
          )}
        </div>

          </div>
        )}

        {view === "portfolio" && (
          <div role="tabpanel" style={{ display: "flex", flexDirection: "column", gap: 24, minWidth: 0 }}>
            {portfolio.loading && !portfolio.data && <CoreSectionLoading label="Loading portfolio..." />}
            {portfolio.error && <CoreSectionError label="Failed to load portfolio" error={portfolio.error} />}
            {!portfolio.error && portfolio.data && (
              <>
                <PortfolioAnalytics
                  data={portfolio.data}
                  activeOwner={ownerFilter}
                  onOwnerSelect={setOwnerFilter}
                  onSymbolSelect={(sym) => setSelectedSymbol(sym)}
                />
                <PaperBookRisk />
                {!portfolio.data.error && (
                  <PositionWorkbench
                    portfolio={portfolio.data}
                    ownerFilter={ownerFilter}
                    onOwnerFilter={setOwnerFilter}
                    selectedSymbol={activeSymbol}
                    onSelect={setSelectedSymbol}
                    onTrade={(sym) => tradeFromWorkbench(sym)}
                    onShowSleevesLedger={() => setView("sleeves")}
                  />
                )}
              </>
            )}
          </div>
        )}

        {view === "controls" && (
          <div role="tabpanel" id="trade-quality-controls">
            {/* main_pipeline entry/exit rules (#1224/#1227/#1236): status plus a
                typed-confirmation on/off. */}
            <TradeQualityControlsPanel />
          </div>
        )}

        {/* Orders / Closed trades load the first time their tab opens and then stay mounted
            (hidden); each refetches in the background when its tab is shown again (rows stay on
            screen) and never while hidden. */}
        {view === "corporate-actions" && (
          <div role="tabpanel" data-testid="paper-corporate-actions">
            <CorporateActionsPanel />
          </div>
        )}

        {view === "lab" && (
          <div role="tabpanel">
            <LabLedgerPanel />
          </div>
        )}

        {view === "sleeves" && (
          <div role="tabpanel">
            <SleevesLedgerPanel />
          </div>
        )}

        {(view === "orders" || ordersSeen) && (
          <div style={{ display: view === "orders" ? "block" : "none" }} data-testid="paper-orders-section">
            <OrdersSection dataVersion={dataVersion} active={view === "orders"} />
          </div>
        )}

        {(view === "closed" || closedSeen) && (
          <div style={{ display: view === "closed" ? "block" : "none" }} data-testid="paper-closed-section">
            <ClosedTradesSection dataVersion={dataVersion} active={view === "closed"} onAutopsy={setRetroTradeId} />
          </div>
        )}
      </div>


      {showResetModal && (
        <Modal ariaLabel="Reset Paper Broker" onClose={closeResetModal}>
          <div style={{ padding: 24 }}>
            <h2 style={{ margin: "0 0 16px 0" }}>Reset Paper Broker</h2>
            <p style={{ margin: "0 0 16px 0", color: theme.textSecondary, lineHeight: 1.5 }}>
              This will wipe all paper positions and orders and reset your account to the specified starting cash.
            </p>
            <div style={{ marginBottom: 24 }}>
              <label style={{ display: "block", marginBottom: 8, fontSize: 14, fontWeight: 500 }}>Starting Cash</label>
              <input 
                type="number" 
                value={resetCashText}
                aria-label="Starting cash"
                disabled={resetCashLoading}
                placeholder={resetCashLoading ? "Loading…" : liveStartingCash == null ? "Enter starting cash" : undefined}
                onChange={e => setResetCashInput(e.target.value)}
                style={{
                  width: "100%",
                  padding: "8px 12px",
                  background: theme.base,
                  border: `1px solid ${theme.border}`,
                  color: theme.textPrimary,
                  borderRadius: 4
                }}
              />
            </div>
            {resetMutation.error && (
              <div style={{ padding: 12, background: "rgba(239, 68, 68, 0.1)", color: theme.decline, borderRadius: 4, marginBottom: 16 }}>
                {resetMutation.error}
              </div>
            )}
            <div style={{ display: "flex", gap: 12, justifyContent: "flex-end" }}>
              <button 
                onClick={closeResetModal}
                style={{
                  padding: "8px 16px",
                  background: "transparent",
                  border: "none",
                  color: theme.textSecondary,
                  cursor: "pointer",
                  fontWeight: 500
                }}
              >
                Cancel
              </button>
              <button 
                onClick={handleReset}
                disabled={resetMutation.pending || !resetCashValid}
                style={{
                  padding: "8px 16px",
                  background: theme.decline,
                  border: "none",
                  color: "#fff",
                  borderRadius: 4,
                  cursor: resetMutation.pending || !resetCashValid ? "not-allowed" : "pointer",
                  fontWeight: 500
                }}
              >
                {resetMutation.pending ? "Resetting..." : "Reset"}
              </button>
            </div>
          </div>
        </Modal>
      )}

      {/* Retrospective Autopsy Modal */}
      <RetrospectiveDetailModal
        isOpen={retroTradeId !== null}
        tradeId={retroTradeId}
        onClose={() => setRetroTradeId(null)}
      />
    </div>
  );
}
