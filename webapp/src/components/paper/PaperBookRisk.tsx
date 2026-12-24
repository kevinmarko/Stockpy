import type { CSSProperties, ReactNode } from "react";
import { api } from "../../api/client";
import type { PaperBookRiskResponse } from "../../api/types";
import { fmtNum, fmtPct, fmtSignedUsd } from "../../format";
import { useApi } from "../../hooks/useApi";
import { theme } from "../../theme";
import { InfoTip, Notice, Tile } from "../ui";
import { TIP_TRIGGER } from "./tipTrigger";

/**
 * PaperBookRisk: what the main_pipeline paper book is betting on, whatever the
 * position names say (`GET /pilots/paper-broker/risk`). Descriptive only: it
 * blocks and sizes nothing. A null renders "unavailable" with its reason,
 * never 0 (CONSTRAINT #4).
 */

const UNAVAILABLE = "unavailable";
const SECTORS_SHOWN = 6;
const GROUPS_SHOWN = 4;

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
const HEADING: CSSProperties = {
  fontSize: "var(--t-caption)", fontWeight: 600, color: theme.textMuted, margin: "0 0 var(--s-2)",
};
const LIST: CSSProperties = { listStyle: "none", margin: 0, padding: 0, display: "grid", gap: "var(--s-2)" };
const ROW: CSSProperties = { display: "flex", justifyContent: "space-between", gap: "var(--s-2)" };
const muted: CSSProperties = { fontSize: "var(--t-caption)", color: theme.textMuted };

const share = (v: number | null) => (v == null ? UNAVAILABLE : fmtPct(v, 0, { fromFraction: true }));

function Sub({ children }: { children: ReactNode }) {
  return <div style={{ ...muted, fontWeight: 400, marginTop: 2 }}>{children}</div>;
}

export function PaperBookRisk() {
  const { data, error, loading } = useApi<PaperBookRiskResponse>(() => api.getPaperBookRisk());
  if (loading && !data) return <div style={muted}>Loading what the book is betting on...</div>;
  const failure = error ?? data?.error;
  if (failure || !data) {
    return (
      <Notice variant="warn" data-testid="paper-book-risk-error">
        <span>Paper book risk unavailable: {failure ?? "no data"}</span>
      </Notice>
    );
  }
  const limit = data.correlation_limit;
  const top = data.sectors.slice(0, SECTORS_SHOWN);
  const rest = data.sectors.slice(SECTORS_SHOWN);
  return (
    <section
      aria-labelledby="paper-book-risk-title"
      data-testid="paper-book-risk"
      style={{ display: "grid", gap: "var(--s-3)", minWidth: 0, fontVariantNumeric: "tabular-nums" }}
    >
      <div>
        <h2 id="paper-book-risk-title" style={{ fontSize: "var(--t-body)", margin: 0 }}>
          What the book is really betting on
        </h2>
        <div style={muted}>
          Main pipeline positions only, at today&apos;s sizes over the last {data.window_sessions} sessions. This
          describes the book; it does not change any trade.
        </div>
      </div>
      {data.reason && <div style={muted} data-testid="paper-book-risk-reason">{data.reason}</div>}
      <div style={GRID}>
        <Tile
          label="Independent bets"
          value={
            <>
              {data.independent_bets == null ? UNAVAILABLE : fmtNum(data.independent_bets, 1)}
              <Sub>
                from {data.positions} {data.positions === 1 ? "position" : "positions"}{" "}
                <InfoTip
                  triggerStyle={TIP_TRIGGER}
                  ariaLabel="How independent bets are counted"
                  content="The squared diversification ratio. If every holding rose and fell together this would be 1, however many you own. If they were unrelated and equally risky it would equal the number of positions."
                >
                  what this means
                </InfoTip>
              </Sub>
            </>
          }
        />
        <Tile
          label="Entries a correlation limit would stop"
          value={
            <>
              {limit?.would_block == null ? UNAVAILABLE : `${limit.would_block} of ${limit.checked}`}
              <Sub>
                {limit == null ? null : limit.would_block == null
                  ? limit.reason
                  : `last ${limit.lookback_days} days, above ${fmtNum(limit.limit, 2)}${
                      limit.entries !== limit.checked ? `; ${limit.entries! - limit.checked!} not measurable` : ""}`}{" "}
                {limit && !limit.active && (
                  <InfoTip
                  triggerStyle={TIP_TRIGGER}
                    ariaLabel="Why the correlation limit does not act"
                    content="The limit refuses a buy that moves almost exactly like something already held. It is written, but the paper pipeline gives it no price history, so today it lets every order through. Each entry here is judged on its own, against what was held at that moment."
                  >
                    not active today
                  </InfoTip>
                )}
              </Sub>
            </>
          }
        />
      </div>
      <div style={GRID}>
        <div style={PANEL} data-testid="book-risk-sensitivities">
          <h3 style={HEADING}>If one market falls 1% and the others hold still</h3>
          {data.sensitivities.length === 0 ? (
            <div style={muted}>{UNAVAILABLE}</div>
          ) : (
            <ul style={LIST}>
              {data.sensitivities.map((s) => (
                <li key={s.key}>
                  <div style={ROW}>
                    <span>{s.label}</span>
                    <strong className={s.usd_per_1pct_fall == null ? "" : s.usd_per_1pct_fall < 0 ? "neg" : "pos"}>
                      {s.usd_per_1pct_fall == null ? UNAVAILABLE : fmtSignedUsd(s.usd_per_1pct_fall)}
                    </strong>
                  </div>
                  <div style={muted}>
                    {s.beta == null
                      ? s.reason
                      : `beta ${fmtNum(s.beta, 2)} (± ${fmtNum(s.std_error!, 2)})${
                          s.clear ? "" : ", too small to tell from zero"}`}
                  </div>
                </li>
              ))}
            </ul>
          )}
          {data.r_squared != null && (
            <div style={{ ...muted, marginTop: "var(--s-2)" }}>
              Together these explain {share(data.r_squared)} of the book&apos;s daily moves.
            </div>
          )}
        </div>
        <div style={PANEL} data-testid="book-risk-sectors">
          <h3 style={HEADING}>Sectors (share of invested money)</h3>
          {top.length === 0 ? <div style={muted}>{UNAVAILABLE}</div> : (
            <ul style={LIST}>
              {top.map((s) => (
                <li key={s.sector}>
                  <div style={ROW}>
                    <span>{s.sector} <span style={muted}>{s.positions}</span></span>
                    <span>{share(s.share)}</span>
                  </div>
                  <div aria-hidden="true" style={{ height: 4, marginTop: 4, background: theme.surface2, borderRadius: 2 }}>
                    <div style={{ height: "100%", width: `${Math.min(100, s.share * 100)}%`, background: theme.accent, borderRadius: 2 }} />
                  </div>
                </li>
              ))}
              {rest.length > 0 && (
                <li style={muted}>{rest.length} more: {share(rest.reduce((t, s) => t + s.share, 0))}</li>
              )}
            </ul>
          )}
        </div>
        <div style={PANEL} data-testid="book-risk-groups">
          <h3 style={HEADING}>Holdings that move together</h3>
          {data.groups.length === 0 ? (
            <div style={muted}>{data.independent_bets == null ? UNAVAILABLE : "No holdings move closely together."}</div>
          ) : (
            <ul style={LIST}>
              {data.groups.slice(0, GROUPS_SHOWN).map((g) => (
                <li key={g.symbols.join("-")}>
                  <div style={ROW}>
                    <span style={{ minWidth: 0, overflowWrap: "anywhere" }}>
                      {g.symbols.slice(0, 8).join(", ")}
                      {g.symbols.length > 8 && ` and ${g.symbols.length - 8} more`}
                    </span>
                    <span>{share(g.share)}</span>
                  </div>
                  <div style={muted}>
                    average correlation {g.avg_correlation == null ? UNAVAILABLE : fmtNum(g.avg_correlation, 2)}
                  </div>
                </li>
              ))}
              {data.groups.length > GROUPS_SHOWN && (
                <li style={muted}>{data.groups.length - GROUPS_SHOWN} smaller groups not listed</li>
              )}
            </ul>
          )}
        </div>
      </div>
    </section>
  );
}
