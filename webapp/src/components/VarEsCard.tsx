import { useState } from "react";
import { api } from "../api/client";
import type { VarEsPosition, VarEsResponse } from "../api/types";
import { useApi } from "../hooks/useApi";
import { glossaryDef } from "../help/helpContent";
import { fmtDateTime, fmtNum, fmtPct, fmtUsd, timeAgo } from "../format";
import { theme } from "../theme";
import { ErrorState, Loading, Notice, StaleDataNotice, Table, Tile } from "./ui";
import { HelpTip } from "./HelpTip";
import { Caption } from "./cockpit/shared";

/** The two confidence levels the selector offers. They are a display choice
 * (the route accepts any value in (0.5, 0.999]), not a platform threshold. */
const CONFIDENCES = [0.95, 0.99] as const;
/** Trailing daily returns requested; the route's own default. */
const LOOKBACK = 252;

const pct = (v: number | null | undefined) => fmtPct(v, 2, { fromFraction: true });
const confLabel = (c: number) => `${fmtNum(c * 100, 0)}%`;

/**
 * VarEsCard — one-day historical Value-at-Risk and Expected Shortfall for the
 * positions in the latest stored account snapshot (GET /risk/var-es).
 *
 * Honesty (CONSTRAINT #4):
 *  - `available: false` shows the backend's `reason`, never a portfolio
 *    number. Positions the backend still measured (only the aggregate failed)
 *    are listed, because each of those numbers was really measured;
 *  - a position without enough stored history is listed under "Not measured"
 *    with its reason, never as $0;
 *  - coverage says how much of the book the dollar figures describe;
 *  - a partial (intraday) or stale newest bar is disclosed per symbol.
 */
export function VarEsCard() {
  const [confidence, setConfidence] = useState<number>(CONFIDENCES[0]);
  const q = useApi<VarEsResponse>(() => api.getRiskVarEs(confidence, LOOKBACK), [confidence]);

  return (
    <section className="card card-pad" data-testid="var-es-card" style={{ display: "flex", flexDirection: "column" }}>
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          flexWrap: "wrap",
          gap: "var(--s-2)",
          marginBottom: "var(--s-2)",
          paddingBottom: "var(--s-1)",
          borderBottom: `1px solid ${theme.border}`,
        }}
      >
        <h2 style={{ fontSize: "var(--t-input)", margin: 0, display: "flex", alignItems: "center", gap: "var(--s-1)" }}>
          Risk (VaR / ES)
          <HelpTip ariaLabel="What VaR and ES mean" content={<VarEsExplainer />} />
        </h2>
        <div className="segmented" role="tablist" aria-label="Confidence level" style={{ width: "auto" }}>
          {CONFIDENCES.map((c) => (
            <button
              key={c}
              role="tab"
              aria-selected={c === confidence}
              className={c === confidence ? "on" : ""}
              onClick={() => setConfidence(c)}
              style={{ padding: "0 var(--s-3)", whiteSpace: "nowrap" }}
            >
              {confLabel(c)}
            </button>
          ))}
        </div>
      </div>
      <p style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", margin: "0 0 var(--s-3)", lineHeight: 1.5 }}>
        How much the positions in the latest account snapshot could lose in one day, judged from their own past daily moves.
        VaR is the loss a bad day should stay under; ES is the average loss on the days that go past it.
      </p>

      {q.stale && <StaleDataNotice cachedAt={q.cachedAt} onRetry={q.reload} />}
      {q.loading && !q.data ? (
        <Loading lines={2} />
      ) : q.error || !q.data ? (
        <ErrorState message={q.error ?? "No response"} status={q.status} onRetry={q.reload} />
      ) : (
        <VarEsBody d={q.data} />
      )}
    </section>
  );
}

function VarEsExplainer() {
  return (
    <div style={{ maxWidth: 320, lineHeight: 1.5 }}>
      <p style={{ margin: "0 0 var(--s-1-5)" }}>{glossaryDef("value at risk")}</p>
      <p style={{ margin: 0 }}>{glossaryDef("expected shortfall")}</p>
    </div>
  );
}

/** Age past which the stored account snapshot counts as stale: 20 h is the
 * `max_age_hours=20.0` default of `AccountSnapshot.is_stale()`
 * (data/robinhood_portfolio.py). */
const SNAPSHOT_STALE_HOURS = 20;

export function VarEsBody({ d }: { d: VarEsResponse }) {
  const port = d.portfolio;
  const snapshotStale = d.snapshot_age_hours != null && d.snapshot_age_hours > SNAPSHOT_STALE_HOURS;
  // Positions with old bars set the portfolio window (the common-date range),
  // so the headline tiles inherit their staleness.
  const staleSymbols = d.positions.filter((p) => p.stale_last_bar_date).map((p) => p.symbol);
  const showAggregate = d.available && port != null;
  const flagged = d.positions.filter((p) => p.partial_last_bar_date || p.stale_last_bar_date);

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)" }}>
      {!showAggregate && (
        <Notice variant="info" data-testid="var-es-unavailable">
          <span>
            <strong>Portfolio VaR/ES not measured.</strong> {d.reason ?? "The backend gave no reason."}
          </span>
        </Notice>
      )}

      {snapshotStale && d.snapshot_age_hours != null && (
        <Notice variant="warn" data-testid="var-es-snapshot-stale">
          <span>
            <strong>Stale snapshot.</strong> These positions are as of {fmtDateTime(d.as_of)} (
            {fmtNum(d.snapshot_age_hours, 1)} h old, past the {SNAPSHOT_STALE_HOURS} h the platform treats as fresh), not
            what you hold now.
          </span>
        </Notice>
      )}

      {showAggregate && port && (
        <>
          {staleSymbols.length > 0 && (
            <Notice variant="warn" data-testid="var-es-stale-window">
              <span>
                <strong>Window set by stale bars.</strong> {staleSymbols.join(", ")} {staleSymbols.length === 1 ? "has" : "have"}{" "}
                old price history, so the portfolio window ends {port.window_end ?? "on an unknown date"} and the VaR/ES
                below may not reflect recent days.
              </span>
            </Notice>
          )}
          <div className="tiles">
            <Tile
              label={`1-day VaR (${confLabel(d.confidence)})`}
              value={
                <span data-testid="var-es-portfolio-var">
                  {pct(port.var_return)} · {fmtUsd(port.var_dollars)}
                </span>
              }
              tone="neg"
            />
            <Tile
              label={`1-day ES (${confLabel(d.confidence)})`}
              value={
                <span data-testid="var-es-portfolio-es">
                  {pct(port.es_return)} · {fmtUsd(port.es_dollars)}
                </span>
              }
              tone="neg"
            />
          </div>
          <div style={{ fontSize: "var(--t-body)", color: theme.textSecondary }} data-testid="var-es-coverage">
            Measured {fmtUsd(port.covered_market_value)} of {fmtUsd(port.total_market_value)} held
            {port.coverage_fraction != null ? ` (${fmtPct(port.coverage_fraction, 0, { fromFraction: true })})` : ""}
            {" "}— {port.n_included} of {port.n_positions} positions.
            {/* A zero/unknown-value position is left out of the total (and may
                not be in n_positions), so the percentage can read 100% while a
                position is dropped: key the caveat on the counts AND the list. */}
            {(port.n_included < port.n_positions || d.unavailable.length > 0) &&
              " The dollar figures describe the measured part only."}
          </div>
          <Caption>
            {port.sample_size} daily returns{port.window_start && port.window_end ? `, ${port.window_start} → ${port.window_end}` : ""}
            {` · ${port.tail_count} days in the tail · method: ${d.method}`}
          </Caption>
        </>
      )}

      {d.positions.length > 0 && <PositionsTable positions={d.positions} />}

      {flagged.length > 0 && (
        <Notice variant="info" data-testid="var-es-bar-disclosure">
          <span>
            {flagged.map((p) => (
              <span key={p.symbol} style={{ display: "block" }}>
                <strong>{p.symbol}</strong>:{" "}
                {p.partial_last_bar_date &&
                  `the newest stored bar (${p.partial_last_bar_date}) is a partial, still-forming day, so its last return is incomplete.`}
                {p.partial_last_bar_date && p.stale_last_bar_date && " "}
                {p.stale_last_bar_date &&
                  `the newest stored bar is from ${p.stale_last_bar_date}; its price history is not current.`}
              </span>
            ))}
          </span>
        </Notice>
      )}

      {d.unavailable.length > 0 && (
        <div data-testid="var-es-not-measured">
          <div style={{ fontSize: "var(--t-label)", fontWeight: 700, marginBottom: "var(--s-1)" }}>Not measured</div>
          <div className="list">
            {d.unavailable.map((u) => (
              <div className="row" key={u.symbol}>
                <div className="row-main">
                  <span className="row-title">{u.symbol}</span>
                  <span className="row-sub" style={{ whiteSpace: "normal" }}>{u.reason}</span>
                </div>
                <div className="row-end num">{u.market_value == null ? "value unknown" : fmtUsd(u.market_value)}</div>
              </div>
            ))}
          </div>
        </div>
      )}

      <Caption testId="var-es-provenance">
        Positions from the account snapshot as of {fmtDateTime(d.as_of)}
        {d.snapshot_age_hours != null ? ` (${fmtNum(d.snapshot_age_hours, 1)} h old)` : ""}. Computed{" "}
        {timeAgo(d.computed_at)}
        {d.cached ? " · cached (a recent server-side result, not recomputed for this view)" : ""}.
      </Caption>
    </div>
  );
}

function PositionsTable({ positions }: { positions: VarEsPosition[] }) {
  // Layout lives in index.css (.var-es-table): stacked cards until the card
  // itself is 520px wide, then a table (a container query on the wrapper; an
  // inline style cannot hold a breakpoint).
  return (
    <div className="var-es-table-wrap" data-testid="var-es-positions">
      <Table className="table var-es-table" style={{ fontSize: "var(--t-caption)" }}>
        <thead>
          <tr>
            <th>Symbol</th>
            <th className="num">Value</th>
            <th className="num">Weight</th>
            <th className="num">VaR</th>
            <th className="num">ES</th>
            <th className="num">Days</th>
          </tr>
        </thead>
        <tbody>
          {positions.map((p) => (
            <tr key={p.symbol} data-testid="var-es-position-row">
              <td className="var-es-sym">
                {p.symbol}
                {(p.partial_last_bar_date || p.stale_last_bar_date) && (
                  <span className="badge badge-warn" style={{ marginLeft: 6, padding: "1px 6px" }}>
                    {[p.partial_last_bar_date ? "partial bar" : null, p.stale_last_bar_date ? "old bars" : null]
                      .filter(Boolean)
                      .join(" + ")}
                  </span>
                )}
              </td>
              <td className="num var-es-value" data-label="Value">
                {fmtUsd(p.market_value)}
              </td>
              <td className="num var-es-weight" data-label="Weight">
                {p.weight == null ? "—" : fmtPct(p.weight, 0, { fromFraction: true })}
              </td>
              <td className="num var-es-var" data-label="VaR">
                {pct(p.var_return)} · {fmtUsd(p.var_dollars)}
              </td>
              <td className="num var-es-es" data-label="ES">
                {pct(p.es_return)} · {fmtUsd(p.es_dollars)}
              </td>
              <td className="num var-es-days" data-label="Days">
                {p.sample_size}
              </td>
            </tr>
          ))}
        </tbody>
      </Table>
    </div>
  );
}
