import type { CSSProperties, ReactNode } from "react";
import type {
  PaperOwnerKind,
  PaperPortfolioMover,
  PaperPortfolioResponse,
} from "../../api/types";
import { fmtPct, fmtSignedUsd, fmtUsd } from "../../format";
import { SECTOR_PALETTE, theme } from "../../theme";
import { InfoTip, Notice, Tile } from "../ui";
import { TIP_TRIGGER } from "./tipTrigger";

/**
 * PortfolioAnalytics — the KPI row and analysis band of the paper portfolio
 * workbench ("analytics first"). Purely presentational: the parent fetches
 * `GET /pilots/paper-broker/portfolio` and passes it in. Every null renders
 * "unavailable" (CONSTRAINT #4), never 0 / $0.
 */

const UNAVAILABLE = "unavailable";

const OWNER_COLOR: Record<PaperOwnerKind, string> = {
  main_pipeline: theme.accent,
  pilot: SECTOR_PALETTE[0],
  module: SECTOR_PALETTE[1],
  rulearm: SECTOR_PALETTE[3],
  manual: theme.caution,
  other: theme.textMuted,
};

const num: CSSProperties = { fontVariantNumeric: "tabular-nums" };

const GRID: CSSProperties = {
  display: "grid",
  gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 260px), 1fr))",
  gap: "var(--s-3)",
};

const PANEL: CSSProperties = {
  background: theme.surface,
  border: `1px solid ${theme.border}`,
  borderRadius: "var(--r-md)",
  padding: "var(--s-3)",
  minWidth: 0,
};

const MULTI_OWNER_SHOWN = 6;

const HEADING: CSSProperties = {
  fontSize: "var(--t-caption)",
  fontWeight: 600,
  color: theme.textMuted,
  margin: "0 0 var(--s-2)",
};

const ROW_BUTTON: CSSProperties = {
  display: "block",
  width: "100%",
  textAlign: "left",
  font: "inherit",
  color: "inherit",
  background: "transparent",
  border: "1px solid transparent",
  borderRadius: "var(--r-sm)",
  padding: "var(--s-1-5) var(--s-2)",
  cursor: "pointer",
};

const usd = (v: number | null | undefined) => (v == null || Number.isNaN(v) ? UNAVAILABLE : fmtUsd(v));
const signedUsd = (v: number | null | undefined) =>
  v == null || Number.isNaN(v) ? UNAVAILABLE : fmtSignedUsd(v);
const pct = (v: number | null | undefined, digits = 1) =>
  v == null || Number.isNaN(v) ? UNAVAILABLE : fmtPct(v, digits, { fromFraction: true });
const plTone = (v: number | null | undefined): "pos" | "neg" | undefined =>
  v == null || Number.isNaN(v) || v === 0 ? undefined : v > 0 ? "pos" : "neg";

function Sub({ children }: { children: ReactNode }) {
  return (
    <div style={{ fontSize: "var(--t-caption)", fontWeight: 400, color: theme.textMuted, marginTop: 2 }}>
      {children}
    </div>
  );
}

function Empty({ children }: { children: ReactNode }) {
  return <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted }}>{children}</div>;
}

function MoverList({
  title,
  rows,
  scale,
  color,
  emptyText,
  onSymbolSelect,
  testId,
}: {
  title: string;
  rows: PaperPortfolioMover[];
  scale: number;
  color: string;
  emptyText: string;
  onSymbolSelect?: (symbol: string) => void;
  testId: string;
}) {
  return (
    <div style={PANEL} data-testid={testId}>
      <h3 style={HEADING}>{title}</h3>
      {rows.length === 0 ? (
        <Empty>{emptyText}</Empty>
      ) : (
        <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: "var(--s-1)" }}>
          {rows.map((m, i) => {
            const width = scale > 0 ? Math.min(100, (Math.abs(m.unrealized_pl) / scale) * 100) : 0;
            return (
              <li key={`${m.symbol}-${m.strategy_id ?? "none"}-${i}`}>
                <button
                  type="button"
                  style={ROW_BUTTON}
                  onClick={() => onSymbolSelect?.(m.symbol)}
                  aria-label={`${m.symbol} ${signedUsd(m.unrealized_pl)}`}
                >
                  <span style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)" }}>
                    <span>
                      <strong>{m.symbol}</strong>{" "}
                      <span style={{ fontSize: "var(--t-micro)", color: theme.textMuted }}>
                        {m.strategy_id ?? m.owner_kind}
                      </span>
                    </span>
                    <span style={num}>
                      {signedUsd(m.unrealized_pl)}{" "}
                      <span style={{ fontSize: "var(--t-micro)", color: theme.textMuted }}>
                        {m.unrealized_pl_pct == null ? UNAVAILABLE : fmtPct(m.unrealized_pl_pct, 1, { fromFraction: true, signed: true })}
                      </span>
                    </span>
                  </span>
                  <span
                    aria-hidden="true"
                    style={{ display: "block", height: 4, marginTop: 4, background: theme.surface2, borderRadius: 2 }}
                  >
                    <span
                      style={{ display: "block", height: "100%", width: `${width}%`, background: color, borderRadius: 2 }}
                    />
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

export function PortfolioAnalytics({
  data,
  activeOwner,
  onOwnerSelect,
  onSymbolSelect,
}: {
  data: PaperPortfolioResponse;
  activeOwner?: PaperOwnerKind | null;
  onOwnerSelect?: (k: PaperOwnerKind | null) => void;
  onSymbolSelect?: (symbol: string) => void;
}) {
  if (data.error) {
    return (
      <Notice variant="warn" data-testid="portfolio-analytics-error">
        <span>Paper portfolio unavailable: {data.error}</span>
      </Notice>
    );
  }

  const { account, realized, track_record: tr, concentration } = data;

  // Owner allocation, to scale by gross |long| + |short|.
  const grossOf = (o: { long_value: number; short_value: number }) =>
    Math.abs(o.long_value) + Math.abs(o.short_value);
  const totalGross = data.owners.reduce((s, o) => s + grossOf(o), 0);

  // Contributors / detractors share one scale.
  const moverScale = Math.max(
    0,
    ...[...data.contributors, ...data.detractors].map((m) => Math.abs(m.unrealized_pl)).filter(Number.isFinite)
  );

  const unrealizedSub =
    data.unpriced_positions > 0 ? (
      <Sub>
        {data.unpriced_positions} {data.unpriced_positions === 1 ? "position" : "positions"} unpriced, excluded
      </Sub>
    ) : null;

  return (
    <div style={{ display: "grid", gap: "var(--s-3)", minWidth: 0, ...num }} data-testid="portfolio-analytics">
      {/* KPI row */}
      <div style={GRID} data-testid="portfolio-kpis">
        <Tile
          label="Net invested"
          value={
            <>
              {usd(account?.net_exposure)}
              <Sub>{pct(account?.net_pct)} of equity</Sub>
            </>
          }
        />
        <Tile
          label="Gross exposure"
          value={
            <>
              {usd(account?.gross_exposure)}
              <Sub>
                {pct(account?.gross_pct)} of equity{" "}
                <InfoTip
                  triggerStyle={TIP_TRIGGER}
                  ariaLabel="Gross versus net exposure"
                  content="Gross is every long plus the absolute value of every short; net is longs minus shorts. A short counts against net exposure but adds to gross, so a hedged book can show high gross and low net."
                >
                  gross vs net
                </InfoTip>
              </Sub>
            </>
          }
        />
        <Tile
          label="Unrealized P&L"
          tone={plTone(data.unrealized_pl)}
          value={
            <>
              {signedUsd(data.unrealized_pl)}
              {unrealizedSub}
            </>
          }
        />
        <Tile
          label="Realized P&L"
          tone={plTone(realized.realized_pnl)}
          value={
            <>
              {signedUsd(realized.realized_pnl)}
              <Sub>
                {realized.trades} closed {realized.trades === 1 ? "trade" : "trades"}, win rate {pct(realized.win_rate)}
              </Sub>
            </>
          }
        />
        <Tile
          label="Track record"
          value={
            <>
              {tr.closed == null ? UNAVAILABLE : tr.closed} of {tr.target == null ? UNAVAILABLE : tr.target}
              <Sub>
                closed main_pipeline trades{tr.closed == null && tr.reason ? ` (${tr.reason})` : ""}{" "}
                <InfoTip
                  triggerStyle={TIP_TRIGGER}
                  ariaLabel="What counts toward the track record"
                  content="Only closed main_pipeline paper trades count toward the track record and Kelly sizing. Sleeves, shadow legs, rule arms, manual and hedge trades never do."
                >
                  what counts
                </InfoTip>
              </Sub>
            </>
          }
        />
      </div>

      <div style={GRID}>
        {/* Allocation by owner */}
        <div style={{ ...PANEL, gridColumn: "1 / -1" }} data-testid="owner-allocation">
          <h3 style={HEADING}>Allocation by owner (gross exposure, to scale)</h3>
          {data.owners.length === 0 || totalGross <= 0 ? (
            <Empty>No open positions.</Empty>
          ) : (
            <div
              role="img"
              aria-label="Gross exposure by owner"
              style={{
                display: "flex",
                height: 14,
                borderRadius: "var(--r-xs)",
                overflow: "hidden",
                background: theme.surface2,
                marginBottom: "var(--s-2)",
              }}
            >
              {data.owners.map((o) => (
                <div
                  key={o.owner_kind}
                  data-testid={`owner-segment-${o.owner_kind}`}
                  title={`${o.label}: ${usd(grossOf(o))}`}
                  style={{
                    width: `${(grossOf(o) / totalGross) * 100}%`,
                    background: OWNER_COLOR[o.owner_kind],
                    opacity: activeOwner && activeOwner !== o.owner_kind ? 0.35 : 1,
                  }}
                />
              ))}
            </div>
          )}
          <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: "var(--s-1)" }}>
            {data.owners.map((o) => {
              const active = activeOwner === o.owner_kind;
              return (
                <li key={o.owner_kind}>
                  <button
                    type="button"
                    data-testid={`owner-row-${o.owner_kind}`}
                    aria-pressed={active}
                    onClick={() => onOwnerSelect?.(active ? null : o.owner_kind)}
                    style={{
                      ...ROW_BUTTON,
                      borderColor: active ? theme.accent : "transparent",
                      background: active ? theme.surface2 : "transparent",
                    }}
                  >
                    <span
                      style={{
                        display: "grid",
                        gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 110px), 1fr))",
                        gap: "var(--s-1) var(--s-2)",
                        alignItems: "center",
                      }}
                    >
                      <span>
                        <span
                          aria-hidden="true"
                          style={{
                            display: "inline-block",
                            width: 10,
                            height: 10,
                            borderRadius: 2,
                            background: OWNER_COLOR[o.owner_kind],
                            marginRight: "var(--s-1-5)",
                          }}
                        />
                        <strong>{o.label}</strong>
                        {o.counts_toward_track_record && (
                          <span style={{ marginLeft: "var(--s-1-5)", fontSize: "var(--t-micro)", color: theme.growth }}>
                            counts
                          </span>
                        )}
                      </span>
                      <span style={num}>
                        {o.positions} {o.positions === 1 ? "position" : "positions"}, {o.strategies}{" "}
                        {o.strategies === 1 ? "strategy" : "strategies"}
                      </span>
                      <span style={num}>net {usd(o.net_value)}</span>
                      <span style={num}>{pct(o.pct_of_equity)} of equity</span>
                      <span style={num} className={plTone(o.unrealized_pl) ?? ""}>
                        {signedUsd(o.unrealized_pl)}
                        {o.unpriced_positions > 0 && (
                          <span style={{ fontSize: "var(--t-micro)", color: theme.textMuted }}>
                            {" "}
                            ({o.unpriced_positions} unpriced)
                          </span>
                        )}
                      </span>
                    </span>
                  </button>
                </li>
              );
            })}
          </ul>
        </div>

        <MoverList
          title="Top contributors (unrealized)"
          rows={data.contributors}
          scale={moverScale}
          color={theme.growth}
          emptyText="No positions in profit."
          onSymbolSelect={onSymbolSelect}
          testId="contributors"
        />
        <MoverList
          title="Top detractors (unrealized)"
          rows={data.detractors}
          scale={moverScale}
          color={theme.decline}
          emptyText="No positions at a loss."
          onSymbolSelect={onSymbolSelect}
          testId="detractors"
        />

        {/* Concentration */}
        <div style={PANEL} data-testid="concentration">
          <h3 style={HEADING}>Concentration</h3>
          <dl style={{ margin: 0, display: "grid", gap: "var(--s-1)" }}>
            <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)" }}>
              <dt>Largest position</dt>
              <dd style={{ margin: 0, ...num }}>
                {concentration.largest == null ? (
                  UNAVAILABLE
                ) : (
                  <>
                    <button
                      type="button"
                      onClick={() => onSymbolSelect?.(concentration.largest!.symbol)}
                      style={{ ...ROW_BUTTON, display: "inline", width: "auto", padding: 0, fontWeight: 600 }}
                    >
                      {concentration.largest.symbol}
                    </button>{" "}
                    {pct(concentration.largest.pct_of_equity)} of equity
                  </>
                )}
              </dd>
            </div>
            <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)" }}>
              <dt>Top-5 share</dt>
              <dd style={{ margin: 0, ...num }}>{pct(concentration.top5_pct)}</dd>
            </div>
          </dl>
          <h4 style={{ ...HEADING, marginTop: "var(--s-3)" }}>Held by more than one owner</h4>
          {concentration.multi_owner_symbols.length === 0 ? (
            <Empty>No symbol is held by more than one owner.</Empty>
          ) : (
            <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: "var(--s-1)" }}>
              {/* The 6 largest by |net value| (unpriced last); the rest are counted, not listed,
                  so a book with many shared symbols doesn't stretch the whole row. */}
              {[...concentration.multi_owner_symbols]
                .sort((a, b) => Math.abs(b.net_value ?? -1) - Math.abs(a.net_value ?? -1))
                .slice(0, MULTI_OWNER_SHOWN)
                .map((m) => (
                <li key={m.symbol}>
                  <button
                    type="button"
                    style={ROW_BUTTON}
                    onClick={() => onSymbolSelect?.(m.symbol)}
                    aria-label={`${m.symbol}, ${m.strategy_ids.length} owners`}
                  >
                    <span style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)" }}>
                      <strong>{m.symbol}</strong>
                      <span style={num}>
                        {m.strategy_ids.length} owners, net {usd(m.net_value)}
                      </span>
                    </span>
                  </button>
                </li>
              ))}
              {concentration.multi_owner_symbols.length > MULTI_OWNER_SHOWN && (
                <li style={{ fontSize: "var(--t-caption)", color: theme.textMuted }} data-testid="multi-owner-more">
                  +{concentration.multi_owner_symbols.length - MULTI_OWNER_SHOWN} more symbols held by several owners
                  (filter the list below by symbol to see them).
                </li>
              )}
            </ul>
          )}
        </div>

        {/* Closed trades */}
        <div style={PANEL} data-testid="closed-trades">
          <h3 style={HEADING}>Closed trades by close reason</h3>
          {realized.by_close_reason.length === 0 ? (
            <Empty>No closed trades yet.</Empty>
          ) : (
            <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: "var(--s-1)" }}>
              {realized.by_close_reason.map((r) => (
                <li
                  key={r.close_reason}
                  style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)", ...num }}
                >
                  <span>{r.close_reason}</span>
                  <span>
                    {r.trades} {r.trades === 1 ? "trade" : "trades"}, {signedUsd(r.realized_pnl)}
                  </span>
                </li>
              ))}
            </ul>
          )}
          <div
            style={{ marginTop: "var(--s-3)", fontSize: "var(--t-caption)", color: theme.textSecondary, ...num }}
            data-testid="closed-main-pipeline"
          >
            main_pipeline only (counts): {realized.main_pipeline.trades}{" "}
            {realized.main_pipeline.trades === 1 ? "trade" : "trades"}, {signedUsd(realized.main_pipeline.realized_pnl)},
            win rate {pct(realized.main_pipeline.win_rate)}
          </div>
        </div>
      </div>
    </div>
  );
}
