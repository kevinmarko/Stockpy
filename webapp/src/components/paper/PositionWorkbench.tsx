/**
 * PositionWorkbench — the master–detail part of the paper broker screen
 * (wireframe option 3): a searchable, filterable position list on the left and
 * one symbol's full detail (legs per owner, ATR stop, price since entry, its
 * orders and closed trades, Buy/Sell) on the right.
 *
 * Owner filter and selection are CONTROLLED by the parent so other parts of the
 * screen (the analytics band) can drive them; search, merge and sort are local
 * view state. Auto-selecting a first row is the parent's job.
 *
 * Honesty (CONSTRAINT #4): every null number renders "unavailable" (with the
 * backend's reason when it gives one), never 0. An unpriced position shows
 * "unpriced" and sorts last in the numeric sorts. A merged row's value / P&L is
 * null when any of its legs is unpriced -- a partial sum would look real.
 *
 * MAIN LEDGER ONLY. From the paper-sleeves switch `portfolio.positions` also holds
 * the separate paper-sleeves ledger's legs (`ledger: "sleeves"`). They are left out
 * of this list on purpose: their weights are against a different account's equity,
 * the owner chips / "All" count / merge-by-symbol would add two accounts together,
 * the detail route reads only the main ledger, and Buy/Sell here trades the MAIN
 * account -- so a sleeves leg must never be selectable here. They are counted in a
 * notice that links to the read-only Sleeves ledger view instead.
 */
import { Fragment, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "../../api/client";
import type {
  PaperOwnerKind,
  PaperPortfolioPosition,
  PaperPortfolioResponse,
  PaperPositionDetailResponse,
  PaperPositionLeg,
} from "../../api/types";
import { fmtDate, fmtDateTime, fmtPct, fmtSignedUsd, fmtUsd } from "../../format";
import { useApi } from "../../hooks/useApi";
import { useMediaQuery } from "../../hooks/useMediaQuery";
import { alpha, theme } from "../../theme";
import { ExtQuoteDetail } from "./ExtQuoteDetail";
import { OutcomeWithheld } from "./OutcomeWithheld";
import { SessionTag } from "./SessionTag";
import { Button, Chip, ErrorState, InfoTip, Loading, Notice, Select, Table } from "../ui";

const UNAVAILABLE = "unavailable";

type SortKey = "value" | "pl_usd" | "pl_pct" | "symbol";

const SORT_OPTIONS: { value: SortKey; label: string }[] = [
  { value: "value", label: "Value" },
  { value: "pl_usd", label: "P&L $" },
  { value: "pl_pct", label: "P&L %" },
  { value: "symbol", label: "Symbol" },
];

export interface PositionWorkbenchProps {
  portfolio: PaperPortfolioResponse;
  ownerFilter: PaperOwnerKind | null;
  onOwnerFilter: (k: PaperOwnerKind | null) => void;
  selectedSymbol: string | null;
  onSelect: (symbol: string | null) => void;
  onTrade?: (symbol: string, side: "buy" | "sell") => void;
  /** Opens the read-only Sleeves ledger view (the notice's link); omitted = text only. */
  onShowSleevesLedger?: () => void;
}

/** A leg on the main ledger (a leg from a backend older than the sleeves ledger has no tag: main). */
export function isMainLedgerLeg(p: Pick<PaperPortfolioPosition, "ledger">): boolean {
  return (p.ledger ?? "main") === "main";
}

// ---- formatting helpers (null -> "unavailable", never a dash or 0) ----------

// The legs table's columns; the expanded quote row spans exactly this many.
const LEG_HEADERS: { label: string; num?: boolean }[] = [
  { label: "Owner" }, { label: "Side" }, { label: "Qty", num: true }, { label: "Avg cost", num: true },
  { label: "Price", num: true }, { label: "Value", num: true }, { label: "Weight", num: true },
  { label: "Unrealized", num: true }, { label: "Entry" }, { label: "Session" },
  { label: "Held", num: true }, { label: "Stop" },
];

function usdOr(v: number | null | undefined): string {
  return v == null || !Number.isFinite(v) ? UNAVAILABLE : fmtUsd(v);
}
function signedUsdOr(v: number | null | undefined): string {
  return v == null || !Number.isFinite(v) ? UNAVAILABLE : fmtSignedUsd(v);
}
function pctOr(v: number | null | undefined, signed = false): string {
  return v == null || !Number.isFinite(v) ? UNAVAILABLE : fmtPct(v, 1, { fromFraction: true, signed });
}
function qtyOr(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return UNAVAILABLE;
  return new Intl.NumberFormat("en-US", { maximumFractionDigits: 4 }).format(v);
}
function daysOr(v: number | null | undefined): string {
  return v == null || !Number.isFinite(v) ? UNAVAILABLE : `${v.toFixed(1)}d`;
}
function signColor(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v) || v === 0) return theme.textSecondary;
  return v > 0 ? theme.growth : theme.decline;
}

const muted: CSSProperties = { color: theme.textMuted, fontSize: "var(--t-caption)" };

// ---- list rows ---------------------------------------------------------------

interface ListRow {
  key: string;
  symbol: string;
  legs: PaperPortfolioPosition[];
  marketValue: number | null;
  pctOfEquity: number | null;
  unrealizedPl: number | null;
  unrealizedPlPct: number | null;
  unpriced: boolean;
}

/** Unique per leg: the same (symbol, strategy_id) can be open on two ledgers at once (a legacy
 *  main leg winding down while the sleeve trades the sleeves ledger). */
export function legKey(p: Pick<PaperPortfolioPosition, "symbol" | "strategy_id" | "ledger">): string {
  return `${p.ledger ?? "main"}::${p.symbol}::${p.strategy_id ?? "untagged"}`;
}

function rowFromLeg(p: PaperPortfolioPosition): ListRow {
  return {
    key: legKey(p),
    symbol: p.symbol,
    legs: [p],
    marketValue: p.market_value,
    pctOfEquity: p.pct_of_equity,
    unrealizedPl: p.unrealized_pl,
    unrealizedPlPct: p.unrealized_pl_pct,
    unpriced: p.market_value == null,
  };
}

/** One row per symbol. Value/P&L are null when ANY leg is unpriced (a partial sum would lie). */
function mergedRow(symbol: string, legs: PaperPortfolioPosition[], equity: number | null): ListRow {
  if (legs.length === 1) return rowFromLeg(legs[0]);
  const unpriced = legs.some((l) => l.market_value == null);
  const marketValue = unpriced ? null : legs.reduce((a, l) => a + (l.market_value as number), 0);
  const plKnown = legs.every((l) => l.unrealized_pl != null);
  const unrealizedPl = plKnown ? legs.reduce((a, l) => a + (l.unrealized_pl as number), 0) : null;
  const basisKnown = legs.every((l) => l.avg_cost != null);
  const basis = basisKnown ? legs.reduce((a, l) => a + Math.abs(l.qty) * (l.avg_cost as number), 0) : null;
  const unrealizedPlPct = unrealizedPl != null && basis != null && basis >= 1e-12 ? unrealizedPl / basis : null;
  const pctOfEquity = marketValue != null && equity != null && equity >= 1e-12 ? Math.abs(marketValue) / equity : null;
  return {
    key: `${symbol}::merged`,
    symbol,
    legs,
    marketValue,
    pctOfEquity,
    unrealizedPl,
    unrealizedPlPct,
    unpriced,
  };
}

function compareNullableDesc(a: number | null, b: number | null): number {
  if (a == null && b == null) return 0;
  if (a == null) return 1;
  if (b == null) return -1;
  return b - a;
}

function sortRows(rows: ListRow[], sort: SortKey): ListRow[] {
  const out = [...rows];
  out.sort((a, b) => {
    if (sort === "symbol") return a.symbol.localeCompare(b.symbol) || a.key.localeCompare(b.key);
    // Unpriced rows sort last in every numeric sort.
    if (a.unpriced !== b.unpriced) return a.unpriced ? 1 : -1;
    let c = 0;
    if (sort === "value") {
      c = compareNullableDesc(
        a.marketValue == null ? null : Math.abs(a.marketValue),
        b.marketValue == null ? null : Math.abs(b.marketValue)
      );
    } else if (sort === "pl_usd") {
      c = compareNullableDesc(a.unrealizedPl, b.unrealizedPl);
    } else {
      c = compareNullableDesc(a.unrealizedPlPct, b.unrealizedPlPct);
    }
    return c || a.symbol.localeCompare(b.symbol) || a.key.localeCompare(b.key);
  });
  return out;
}

// ---- small pieces -------------------------------------------------------------

function OwnerChip({ leg }: { leg: Pick<PaperPortfolioPosition, "owner_kind" | "owner_label" | "strategy_id"> }) {
  const isMain = leg.owner_kind === "main_pipeline";
  const color = isMain ? theme.growth : theme.textMuted;
  return (
    <span
      data-testid="owner-chip"
      title={
        isMain
          ? "main_pipeline: counts toward the paper track record and Kelly"
          : `${leg.strategy_id ?? "untagged"}: does not count toward the track record or Kelly`
      }
      style={{
        fontSize: "var(--t-micro)",
        fontWeight: isMain ? 700 : 500,
        padding: "1px 7px",
        borderRadius: "var(--r-pill)",
        border: `1px solid ${color}`,
        background: isMain ? alpha(theme.growth, "1a") : "transparent",
        color,
        whiteSpace: "nowrap",
      }}
    >
      {leg.owner_label}
      {isMain ? " · counts" : ""}
    </span>
  );
}

function FilterChip({
  label,
  count,
  pressed,
  main,
  onClick,
}: {
  label: string;
  count: number;
  pressed: boolean;
  main?: boolean;
  onClick: () => void;
}) {
  const edge = pressed ? theme.accent : main ? theme.growth : theme.border;
  return (
    <button
      type="button"
      aria-pressed={pressed}
      onClick={onClick}
      style={{
        fontSize: "var(--t-micro)",
        padding: "3px 9px",
        borderRadius: "var(--r-pill)",
        border: `1px solid ${edge}`,
        background: pressed ? alpha(theme.accent, "26") : "transparent",
        color: pressed ? theme.textPrimary : main ? theme.growth : theme.textSecondary,
        cursor: "pointer",
        whiteSpace: "nowrap",
      }}
    >
      {label} {count}
    </button>
  );
}

function Section({ title, children }: { title: ReactNode; children: ReactNode }) {
  return (
    <section style={{ display: "flex", flexDirection: "column", gap: "var(--s-1-5)" }}>
      <h3 style={{ margin: 0, fontSize: "var(--t-caption)", fontWeight: 600, color: theme.textSecondary }}>{title}</h3>
      {children}
    </section>
  );
}

function Scroll({ children }: { children: ReactNode }) {
  return <div style={{ overflowX: "auto", maxWidth: "100%" }}>{children}</div>;
}

// ---- list pane ----------------------------------------------------------------

/** Where the sleeves ledger's legs went: counted (or its unreadable reason), never silently dropped. */
function SleevesLedgerNotice({ portfolio, onShow }: { portfolio: PaperPortfolioResponse; onShow?: () => void }) {
  const n = portfolio.positions.filter((p) => !isMainLedgerLeg(p)).length;
  const block = portfolio.ledgers?.sleeves;
  const unreadable = block != null && !block.available && n === 0;
  // "not created yet" before the switch is the normal state: nothing to point at.
  if (n === 0 && (!unreadable || /not created yet/i.test(block?.reason ?? ""))) return null;
  const link = onShow ? (
    <button
      type="button"
      onClick={onShow}
      style={{ background: "none", border: "none", padding: 0, color: theme.accent, cursor: "pointer", font: "inherit" }}
    >
      Sleeves ledger
    </button>
  ) : (
    "Sleeves ledger"
  );
  return (
    <div data-testid="sleeves-ledger-notice" style={{ ...muted, lineHeight: 1.4 }}>
      {unreadable ? (
        <span style={{ color: theme.caution }}>
          Paper-sleeves ledger unavailable: {block?.reason ?? "no reason given"}. Its positions are not shown.
        </span>
      ) : (
        <>
          {n} {n === 1 ? "position" : "positions"} on the separate paper-sleeves ledger {n === 1 ? "is" : "are"} not
          listed here (its own cash; not traded from here): see {link}.
        </>
      )}
    </div>
  );
}

function PositionList({
  portfolio,
  ownerFilter,
  onOwnerFilter,
  selectedSymbol,
  onSelect,
  onShowSleevesLedger,
}: Omit<PositionWorkbenchProps, "onTrade">) {
  const [query, setQuery] = useState("");
  const [merge, setMerge] = useState(false);
  const [sort, setSort] = useState<SortKey>("value");
  // account.equity is the MAIN account's: only main legs may be weighted or merged against it.
  const equity = portfolio.account?.equity ?? null;
  const mainLegs = useMemo(() => portfolio.positions.filter(isMainLedgerLeg), [portfolio.positions]);

  const rows = useMemo(() => {
    const q = query.trim().toUpperCase();
    const legs = mainLegs.filter(
      (p) => (ownerFilter == null || p.owner_kind === ownerFilter) && (q === "" || p.symbol.toUpperCase().includes(q))
    );
    let built: ListRow[];
    if (merge) {
      const bySymbol = new Map<string, PaperPortfolioPosition[]>();
      for (const l of legs) {
        const arr = bySymbol.get(l.symbol);
        if (arr) arr.push(l);
        else bySymbol.set(l.symbol, [l]);
      }
      built = [...bySymbol.entries()].map(([sym, ls]) => mergedRow(sym, ls, equity));
    } else {
      built = legs.map(rowFromLeg);
    }
    return sortRows(built, sort);
  }, [mainLegs, ownerFilter, query, merge, sort, equity]);

  const hasPositions = mainLegs.length > 0;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)", minWidth: 0 }}>
      <input
        className="input"
        type="search"
        aria-label="Search positions by symbol"
        placeholder="Search symbol…"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
      />
      <div role="group" aria-label="Filter by owner" style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-1)" }}>
        <FilterChip
          label="All"
          count={mainLegs.length}
          pressed={ownerFilter == null}
          onClick={() => onOwnerFilter(null)}
        />
        {portfolio.owners.map((o) => (
          <FilterChip
            key={o.owner_kind}
            label={o.label}
            count={o.positions}
            main={o.owner_kind === "main_pipeline"}
            pressed={ownerFilter === o.owner_kind}
            onClick={() => onOwnerFilter(ownerFilter === o.owner_kind ? null : o.owner_kind)}
          />
        ))}
      </div>
      <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "var(--s-2)", justifyContent: "space-between" }}>
        <label style={{ ...muted, display: "flex", alignItems: "center", gap: "var(--s-1)", cursor: "pointer" }}>
          <input type="checkbox" checked={merge} onChange={(e) => setMerge(e.target.checked)} />
          Merge same symbol
        </label>
        <div style={{ minWidth: 120 }}>
          <Select
            label="Sort positions"
            hideLabel
            value={sort}
            onChange={(e) => setSort(e.target.value as SortKey)}
            options={SORT_OPTIONS}
          />
        </div>
      </div>

      <SleevesLedgerNotice portfolio={portfolio} onShow={onShowSleevesLedger} />

      {!hasPositions ? (
        <div style={muted}>No open paper positions on the main account.</div>
      ) : rows.length === 0 ? (
        <div style={muted}>No positions match these filters.</div>
      ) : (
        <ul aria-label="Paper positions" style={{ listStyle: "none", margin: 0, padding: 0, display: "flex", flexDirection: "column" }}>
          {rows.map((r) => (
            <li key={r.key}>
              <PositionRow row={r} selected={r.symbol === selectedSymbol} onSelect={onSelect} />
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function PositionRow({ row, selected, onSelect }: { row: ListRow; selected: boolean; onSelect: (s: string) => void }) {
  const multi = row.legs.length > 1;
  const owners = new Set(row.legs.map((l) => l.strategy_id ?? "untagged")).size;
  const shorts = row.legs.filter((l) => l.side === "short").length;
  return (
    <button
      type="button"
      data-testid="position-row"
      aria-current={selected ? "true" : undefined}
      onClick={() => onSelect(row.symbol)}
      style={{
        width: "100%",
        display: "grid",
        gridTemplateColumns: "minmax(0,1fr) auto",
        gap: "0 var(--s-2)",
        textAlign: "left",
        padding: "var(--s-1-5) var(--s-2)",
        border: "none",
        borderBottom: `1px solid ${theme.border}`,
        borderLeft: `3px solid ${selected ? theme.accent : "transparent"}`,
        background: selected ? alpha(theme.accent, "1f") : "transparent",
        color: theme.textPrimary,
        cursor: "pointer",
        font: "inherit",
      }}
    >
      <span style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "var(--s-1)", minWidth: 0 }}>
        <span style={{ fontWeight: 700 }}>{row.symbol}</span>
        {multi ? (
          <span style={{ ...muted, fontSize: "var(--t-micro)" }} title={row.legs.map((l) => l.strategy_id ?? "untagged").join(", ")}>
            {owners} owners
          </span>
        ) : (
          <OwnerChip leg={row.legs[0]} />
        )}
        {!multi && <SessionTag prefix="opened in" session={row.legs[0].entry_session} source={row.legs[0].entry_session_source} error={row.legs[0].session_error} />}
        {!multi && row.legs[0].side === "short" && <Chip label="SHORT" tone="decline" />}
        {multi && shorts > 0 && <Chip label={`${shorts} short`} tone="decline" />}
      </span>
      <span className="num" style={{ textAlign: "right", fontWeight: 600 }}>
        {row.unpriced ? <span style={{ color: theme.caution, fontWeight: 500 }}>unpriced</span> : usdOr(row.marketValue)}
      </span>
      <span style={muted}>
        {row.pctOfEquity == null ? "weight unavailable" : `${fmtPct(row.pctOfEquity, 1, { fromFraction: true })} of equity`}
      </span>
      <span className="num" style={{ textAlign: "right", fontSize: "var(--t-caption)", color: signColor(row.unrealizedPlPct) }}>
        {row.unpriced ? "" : pctOr(row.unrealizedPlPct, true)}
      </span>
    </button>
  );
}

// ---- detail pane --------------------------------------------------------------

function StopCell({ leg }: { leg: PaperPositionLeg }) {
  if (leg.owner_kind === "main_pipeline" && leg.stop) {
    const s = leg.stop;
    return (
      <span style={{ display: "inline-flex", alignItems: "center", gap: 4, whiteSpace: "nowrap" }}>
        <span data-testid="stop-level">{fmtUsd(s.level)}</span>
        <span style={muted}>({s.distance_pct == null ? "distance unavailable" : `${fmtPct(s.distance_pct, 1, { fromFraction: true })} away`})</span>
        <InfoTip
          ariaLabel="How the stop is set"
          content={`${s.multiple}× ATR below entry. ATR ${fmtUsd(s.atr)} from the ${s.atr_source} ATR.`}
        />
      </span>
    );
  }
  return <span style={muted}>{leg.stop_reason ?? UNAVAILABLE}</span>;
}

function PriceChart({ detail }: { detail: PaperPositionDetailResponse }) {
  const ph = detail.price_history;
  if (!ph || ph.points.length === 0) {
    return (
      <div style={{ ...muted, color: theme.caution }}>
        price history unavailable: {detail.price_history_reason ?? "no stored closes"}
      </div>
    );
  }
  const mainLeg = detail.legs.find((l) => l.owner_kind === "main_pipeline");
  const avgCost = mainLeg?.avg_cost ?? null;
  const stopLevel = mainLeg?.stop?.level ?? null;
  const values = [...ph.points.map((p) => p.close), ...(avgCost != null ? [avgCost] : []), ...(stopLevel != null ? [stopLevel] : [])];
  const lo = Math.min(...values);
  const hi = Math.max(...values);
  const pad = Math.max((hi - lo) * 0.08, Math.abs(hi) * 0.002, 1e-6);
  return (
    <div data-testid="price-chart" style={{ width: "100%", height: 150 }}>
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={ph.points} margin={{ top: 6, right: 8, bottom: 0, left: 0 }}>
          <CartesianGrid stroke={theme.chartGrid} vertical={false} />
          <XAxis dataKey="date" tickFormatter={(d: string) => fmtDate(d)} tick={{ fill: theme.textMuted, fontSize: 10 }} axisLine={false} tickLine={false} minTickGap={24} />
          <YAxis domain={[lo - pad, hi + pad]} tickFormatter={(v: number) => fmtUsd(v)} tick={{ fill: theme.textMuted, fontSize: 10 }} axisLine={false} tickLine={false} width={64} />
          <Tooltip
            contentStyle={{ background: theme.surface3, border: `1px solid ${theme.border}`, fontSize: 12 }}
            labelFormatter={(d) => fmtDate(String(d))}
            formatter={(v) => [fmtUsd(Number(v)), "Close"]}
          />
          {avgCost != null && (
            <ReferenceLine y={avgCost} stroke={theme.textMuted} strokeDasharray="4 3" label={{ value: "avg cost", fill: theme.textMuted, fontSize: 10, position: "insideTopLeft" }} />
          )}
          {stopLevel != null && (
            <ReferenceLine y={stopLevel} stroke={theme.decline} strokeDasharray="4 3" label={{ value: "stop", fill: theme.decline, fontSize: 10, position: "insideBottomLeft" }} />
          )}
          <Line type="monotone" dataKey="close" stroke={theme.accent} strokeWidth={2} dot={false} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
      <div style={{ ...muted, fontSize: "var(--t-micro)" }}>source: {ph.source}</div>
    </div>
  );
}

function PositionDetail({ symbol, onTrade }: { symbol: string; onTrade?: (symbol: string, side: "buy" | "sell") => void }) {
  const { currentData: detail, error, status, reload } = useApi(() => api.getPaperPositionDetail(symbol), [symbol]);
  const [openLegs, setOpenLegs] = useState<ReadonlySet<string>>(() => new Set());
  const toggleLeg = (k: string) =>
    setOpenLegs((prev) => {
      const next = new Set(prev);
      if (!next.delete(k)) next.add(k);
      return next;
    });

  if (error) return <ErrorState message={error} status={status} onRetry={reload} notFound={`No paper detail for ${symbol}.`} />;
  if (!detail) return <Loading lines={3} />;

  const held = detail.legs.length > 0;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)", minWidth: 0 }}>
      {detail.error && <Notice variant="warn">{detail.error}</Notice>}

      <header style={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", gap: "var(--s-1) var(--s-4)" }}>
        <h2 style={{ margin: 0, fontSize: "var(--t-title, 20px)" }}>{detail.symbol}</h2>
        <span style={detail.sector ? { color: theme.textSecondary } : { ...muted, color: theme.caution }}>
          {detail.sector ?? `sector unavailable: ${detail.sector_reason ?? "no reason given"}`}
        </span>
        {held ? (
          <span style={{ color: theme.textSecondary }}>
            Net {qtyOr(detail.net_qty)} sh · {usdOr(detail.net_value)}
            {detail.legs.length > 1 ? ` across ${detail.legs.length} owners` : ""}
          </span>
        ) : (
          <span style={muted}>Not held now</span>
        )}
      </header>

      {onTrade && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-2)" }}>
          <Button variant="primary" onClick={() => onTrade(detail.symbol, "buy")}>
            Buy
          </Button>
          <Button onClick={() => onTrade(detail.symbol, "sell")}>Sell</Button>
        </div>
      )}

      <Section title={`Legs (${detail.legs.length})`}>
        {held ? (
          <Scroll>
            <Table style={{ minWidth: 900, fontSize: "var(--t-caption)" }}>
              <thead>
                <tr>
                  {LEG_HEADERS.map((h) => (
                    <th key={h.label} className={h.num ? "num" : undefined}>{h.label}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {detail.legs.map((l) => {
                  const k = legKey(l);
                  const open = openLegs.has(k);
                  return (
                  <Fragment key={k}>
                  <tr>
                    <td><OwnerChip leg={l} /></td>
                    <td>{l.side === "short" ? <Chip label="SHORT" tone="decline" /> : "long"}</td>
                    <td className="num">{qtyOr(l.qty)}</td>
                    <td className="num">{usdOr(l.avg_cost)}</td>
                    <td className="num">{l.current_price == null ? "unpriced" : fmtUsd(l.current_price)}</td>
                    <td className="num">{usdOr(l.market_value)}</td>
                    <td className="num">{pctOr(l.pct_of_equity)}</td>
                    <td className="num" style={{ color: signColor(l.unrealized_pl) }}>
                      {signedUsdOr(l.unrealized_pl)} ({pctOr(l.unrealized_pl_pct, true)})
                    </td>
                    <td>{l.entry_ts ? fmtDate(l.entry_ts) : UNAVAILABLE}</td>
                    <td style={{ whiteSpace: "nowrap" }}>
                      <SessionTag prefix="opened in" session={l.entry_session} source={l.entry_session_source} error={l.session_error} />
                      <button
                        type="button"
                        aria-expanded={open}
                        aria-label={`${open ? "Hide" : "Show"} entry quote for ${l.strategy_id ?? "untagged"} leg`}
                        onClick={() => toggleLeg(k)}
                        style={{ marginLeft: 6, background: "none", border: "none", color: theme.accent, cursor: "pointer", fontSize: 12 }}
                      >
                        {open ? "Hide quote" : "Quote"}
                      </button>
                    </td>
                    <td className="num">{daysOr(l.holding_days)}</td>
                    <td><StopCell leg={l} /></td>
                  </tr>
                  {open && (
                    <tr data-testid="leg-quote-row">
                      <td colSpan={LEG_HEADERS.length}>
                        <ExtQuoteDetail title="Entry quote" quote={l.entry_ext_quote} session={l.entry_session} error={l.session_error} />
                      </td>
                    </tr>
                  )}
                  </Fragment>
                  );
                })}
              </tbody>
            </Table>
          </Scroll>
        ) : (
          <div style={muted}>No open legs for {detail.symbol}.</div>
        )}
      </Section>

      <Section title="Price since entry">
        <PriceChart detail={detail} />
      </Section>

      <Section title={`Orders for ${detail.symbol} (${detail.orders.length})`}>
        {detail.orders.length === 0 ? (
          <div style={muted}>No paper orders for {detail.symbol}.</div>
        ) : (
          <Scroll>
            <Table style={{ minWidth: 520, fontSize: "var(--t-caption)" }}>
              <thead>
                <tr>
                  <th>When</th>
                  <th>Owner</th>
                  <th>Side</th>
                  <th className="num">Qty</th>
                  <th className="num">Fill</th>
                  <th>Status</th>
                </tr>
              </thead>
              <tbody>
                {detail.orders.map((o) => (
                  <tr key={o.order_id}>
                    <td>{fmtDateTime(o.created_at)}</td>
                    <td>{o.strategy_id ?? "untagged"}</td>
                    <td>{o.side}</td>
                    <td className="num">{qtyOr(o.qty)}</td>
                    <td className="num">{usdOr(o.filled_avg_price)}</td>
                    <td>{o.status}</td>
                  </tr>
                ))}
              </tbody>
            </Table>
          </Scroll>
        )}
      </Section>

      <Section title={`Closed trades for ${detail.symbol} (${detail.closed_trades.length})`}>
        {detail.closed_trades.length === 0 ? (
          <div style={muted}>No closed paper trades for {detail.symbol}.</div>
        ) : (
          <Scroll>
            <Table style={{ minWidth: 560, fontSize: "var(--t-caption)" }}>
              <thead>
                <tr>
                  <th>Owner</th>
                  <th>Entry → exit</th>
                  <th className="num">Held</th>
                  <th className="num">Realized</th>
                  <th>Why</th>
                </tr>
              </thead>
              <tbody>
                {detail.closed_trades.map((t) => (
                  <tr key={t.trade_id}>
                    <td>{t.strategy_id ?? "untagged"}</td>
                    <td>
                      {t.entry_ts ? fmtDate(t.entry_ts) : UNAVAILABLE} → {fmtDate(t.exit_ts)}
                    </td>
                    <td className="num">{daysOr(t.holding_period_days)}</td>
                    <td className="num" style={{ color: signColor(t.realized_pnl) }}>
                      {/* M1 blinding: a withheld module-sleeve trip says so, not "unavailable". */}
                      {t.outcome_withheld ? (
                        <OutcomeWithheld reason={t.outcome_withheld} />
                      ) : (
                        <>{signedUsdOr(t.realized_pnl)} ({pctOr(t.realized_pnl_pct, true)})</>
                      )}
                    </td>
                    <td>{t.close_reason}</td>
                  </tr>
                ))}
              </tbody>
            </Table>
          </Scroll>
        )}
      </Section>
    </div>
  );
}

// ---- workbench ----------------------------------------------------------------

export function PositionWorkbench({
  portfolio,
  ownerFilter,
  onOwnerFilter,
  selectedSymbol,
  onSelect,
  onTrade,
  onShowSleevesLedger,
}: PositionWorkbenchProps) {
  const wide = useMediaQuery("(min-width: 1100px)");
  // Stacked (narrow) layout: the detail sits below the whole list, so a tap on a row
  // scrolls to it; otherwise the selection would change off screen.
  const detailRef = useRef<HTMLDivElement | null>(null);
  const selectAndReveal = (symbol: string | null) => {
    onSelect(symbol);
    if (symbol && !wide) detailRef.current?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  };
  const pane: CSSProperties = {
    background: theme.surface,
    border: `1px solid ${theme.border}`,
    borderRadius: "var(--r-md, 8px)",
    padding: "var(--s-3)",
    minWidth: 0,
  };
  return (
    <div
      data-testid="position-workbench"
      style={{
        display: "grid",
        gridTemplateColumns: wide ? "340px minmax(0, 1fr)" : "minmax(0, 1fr)",
        gap: "var(--s-3)",
        alignItems: "start",
        maxWidth: "100%",
      }}
    >
      <div style={pane}>
        <PositionList
          portfolio={portfolio}
          ownerFilter={ownerFilter}
          onOwnerFilter={onOwnerFilter}
          selectedSymbol={selectedSymbol}
          onSelect={selectAndReveal}
          onShowSleevesLedger={onShowSleevesLedger}
        />
      </div>
      <div
        ref={detailRef}
        // Wide: the detail sits beside the list and stays in view while the list scrolls.
        style={{
          ...pane,
          scrollMarginTop: 16,
          ...(wide ? { position: "sticky", top: 0, maxHeight: "calc(100vh - 32px)", overflowY: "auto" } : null),
        }}
        data-testid="position-detail-pane"
        aria-label="Position detail"
        role="region"
      >
        {selectedSymbol ? (
          <PositionDetail key={selectedSymbol} symbol={selectedSymbol} onTrade={onTrade} />
        ) : (
          <div style={muted}>Select a position to see its legs, stop, price and trades.</div>
        )}
      </div>
    </div>
  );
}
