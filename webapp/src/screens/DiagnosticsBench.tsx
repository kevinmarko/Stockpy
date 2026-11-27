import { api } from "../api/client";
import type {
  DiagnosticCard,
  DiagnosticGroup,
  DiagnosticHeadlineItem,
  DiagnosticIndexItem,
  DiagnosticsIndex,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { CopyCommandBlock } from "../components/CopyCommandBlock";
import { ErrorState, Loading } from "../components/ui";
import { TabGuide } from "../components/TabGuide";
import { fmtNum, fmtPct, timeAgo } from "../format";
import { theme } from "../theme";

/**
 * Diagnostics bench — one card per read-only diagnostic, in three groups. The index
 * (`GET /diagnostics`) drives the layout; each card fetches its own payload
 * (`GET /diagnostics/{id}`), so one slow or failing diagnostic never blanks the others.
 *
 * A diagnostic that cannot be produced shows its reason and, for artifact-backed ones, the
 * exact command that produces it (copyable). A headline value the library did not measure is
 * null and renders "—", never 0 (CONSTRAINT #4). `tone` is shown only where the backend set it.
 */

const GROUPS: Array<{ id: DiagnosticGroup; title: string; blurb: string }> = [
  { id: "track_record", title: "Track record", blurb: "Can the closed-trade record be trusted?" },
  { id: "signals", title: "Signals", blurb: "Are the signal modules doing what their weights assume?" },
  { id: "costs", title: "Costs", blurb: "Do paper fills look like real ones?" },
];

const TONE_VIEW: Record<NonNullable<DiagnosticHeadlineItem["tone"]>, { glyph: string; word: string; color: string }> = {
  good: { glyph: "●", word: "good", color: theme.growth },
  neutral: { glyph: "●", word: "neutral", color: theme.textSecondary },
  warn: { glyph: "▲", word: "warning", color: theme.caution },
  bad: { glyph: "▲", word: "bad", color: theme.decline },
};

/** Shares and ratios named "share" (or unit "fraction") are fractions; counts print plain; other decimals 1-2 dp. */
export function fmtValue(item: DiagnosticHeadlineItem): string {
  const v = item.value;
  if (v == null) return "—";
  if (typeof v === "string") return v === "" ? "—" : item.unit ? `${v} ${item.unit}` : v;
  if (!Number.isFinite(v)) return "—";
  if (item.unit === "fraction" || /\bshare\b/i.test(item.label)) {
    // A real but tiny share (an order's slice of ADV, say) is "<0.1%", never a "0.0%" that reads as zero.
    if (v > 0 && v * 100 < 0.05) return "<0.1%";
    if (v < 0 && v * 100 > -0.05) return ">-0.1%";
    return fmtPct(v, 1, { fromFraction: true });
  }
  const text = Number.isInteger(v) ? String(v) : fmtNum(v, /effective|bets/i.test(item.label) ? 1 : 2);
  return item.unit ? `${text} ${item.unit}` : text;
}

/** Readable key/value rendering of a library payload (no raw JSON dump). */
export function DetailValue({ value, depth = 0 }: { value: unknown; depth?: number }) {
  if (value == null) return <span className="muted">—</span>;
  if (typeof value === "number") {
    return <span className="num">{Number.isFinite(value) ? (Number.isInteger(value) ? String(value) : fmtNum(value, 4)) : "—"}</span>;
  }
  if (typeof value === "boolean") return <span>{value ? "yes" : "no"}</span>;
  if (typeof value === "string") return <span style={{ overflowWrap: "anywhere" }}>{value === "" ? "—" : value}</span>;
  if (Array.isArray(value)) {
    if (value.length === 0) return <span className="muted">none</span>;
    if (value.every((x) => x == null || typeof x !== "object")) {
      return <span>{value.map((x) => (x == null ? "—" : String(x))).join(", ")}</span>;
    }
    if (depth >= 4) return <span className="muted">{value.length} items</span>;
    const shown = value.slice(0, 50);
    return (
      <ol style={{ margin: 0, paddingLeft: "var(--s-4)" }}>
        {shown.map((x, i) => (
          <li key={i} style={{ marginBottom: "var(--s-1)" }}>
            <DetailValue value={x} depth={depth + 1} />
          </li>
        ))}
        {value.length > shown.length && <li className="muted">… {value.length - shown.length} more</li>}
      </ol>
    );
  }
  if (typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>);
    if (entries.length === 0) return <span className="muted">none</span>;
    if (depth >= 4) return <span className="muted">{entries.length} fields</span>;
    return (
      <dl style={{ margin: 0, display: "grid", gridTemplateColumns: "minmax(110px, auto) 1fr", gap: "var(--s-1) var(--s-3)" }}>
        {entries.map(([k, v]) => (
          <div key={k} style={{ display: "contents" }}>
            <dt className="muted" style={{ overflowWrap: "anywhere" }}>{k.replace(/_/g, " ")}</dt>
            <dd style={{ margin: 0, minWidth: 0 }}>
              <DetailValue value={v} depth={depth + 1} />
            </dd>
          </div>
        ))}
      </dl>
    );
  }
  return <span>{String(value)}</span>;
}

function DiagnosticCardView({ item }: { item: DiagnosticIndexItem }) {
  const q = useApi<DiagnosticCard>(() => api.getDiagnostic(item.id), [item.id]);
  const c = q.data;
  const headingId = `diag-title-${item.id}`;
  return (
    <article
      className="card card-pad"
      aria-labelledby={headingId}
      data-testid={`diag-card-${item.id}`}
      style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)" }}
    >
      <header>
        <h3 id={headingId} style={{ margin: 0, fontSize: "var(--t-subhead)" }}>{item.title}</h3>
        <p className="muted" style={{ margin: "var(--s-0-5) 0 0", fontSize: "var(--t-footnote)" }}>{item.question}</p>
      </header>

      {q.loading && !c ? (
        <Loading lines={1} />
      ) : q.error || !c ? (
        <div data-testid={`diag-error-${item.id}`}>
          <ErrorState message={q.error ?? "No response"} status={q.status} onRetry={q.reload} />
        </div>
      ) : (
        <>
          {!c.available ? (
            <div data-testid={`diag-unavailable-${item.id}`}>
              <p style={{ margin: 0 }}>
                <span aria-hidden="true" style={{ color: theme.textMuted }}>— </span>
                Unavailable{c.reason ? `: ${c.reason}` : "."}
              </p>
              {c.how_to_produce && (
                <div style={{ marginTop: "var(--s-2)" }}>
                  <CopyCommandBlock command={c.how_to_produce} label="How to produce it" testIdPrefix={`diag-${item.id}`} />
                </div>
              )}
            </div>
          ) : (
            <>
              {c.headline.length > 0 && (
                <dl
                  data-testid={`diag-headline-${item.id}`}
                  style={{ margin: 0, display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(130px, 1fr))", gap: "var(--s-2)" }}
                >
                  {c.headline.map((h) => {
                    const tone = h.tone ? TONE_VIEW[h.tone] : null;
                    return (
                      <div key={h.label} className="tile" data-testid={`diag-headline-item-${item.id}`}>
                        <dt className="tile-label">{h.label}</dt>
                        <dd className="tile-value num" style={{ margin: 0, fontSize: "var(--t-subhead)", color: tone?.color }}>
                          {tone && (
                            <>
                              <span aria-hidden="true">{tone.glyph} </span>
                              <span className="sr-only" style={{ position: "absolute", width: 1, height: 1, overflow: "hidden", clip: "rect(0 0 0 0)" }}>
                                {tone.word}:{" "}
                              </span>
                            </>
                          )}
                          {fmtValue(h)}
                        </dd>
                      </div>
                    );
                  })}
                </dl>
              )}
              {c.reason && (
                <p className="muted" style={{ margin: 0, fontSize: "var(--t-footnote)" }} data-testid={`diag-reason-${item.id}`}>
                  {c.reason}
                </p>
              )}
              {c.how_to_produce && (
                <details data-testid={`diag-refresh-${item.id}`}>
                  <summary style={{ cursor: "pointer", fontSize: "var(--t-footnote)" }}>How to refresh</summary>
                  <div style={{ marginTop: "var(--s-2)" }}>
                    <CopyCommandBlock command={c.how_to_produce} testIdPrefix={`diag-${item.id}`} />
                  </div>
                </details>
              )}
            </>
          )}

          {c.available && c.sample && (
            <p className="muted" style={{ margin: 0, fontSize: "var(--t-footnote)" }} data-testid={`diag-sample-${item.id}`}>
              Sample n {c.sample.n == null ? "—" : c.sample.n}
              {" · "}effective n {c.sample.n_effective == null ? "—" : fmtNum(c.sample.n_effective, 1)}
              {c.sample.note ? ` · ${c.sample.note}` : ""}
            </p>
          )}

          <p className="muted" style={{ margin: 0, fontSize: "var(--t-footnote)" }} data-testid={`diag-meta-${item.id}`}>
            {c.computed_at ? `Computed ${timeAgo(c.computed_at)}` : "Not computed"}
            {c.cached ? " · cached" : ""}
            {" · source: "}
            {c.source ?? item.source}
          </p>

          {c.detail && Object.keys(c.detail).length > 0 && (
            <details data-testid={`diag-details-${item.id}`}>
              <summary style={{ cursor: "pointer", fontSize: "var(--t-footnote)" }}>Details</summary>
              <div style={{ marginTop: "var(--s-2)", fontSize: "var(--t-footnote)", overflowX: "auto" }}>
                <DetailValue value={c.detail} />
              </div>
            </details>
          )}
        </>
      )}
    </article>
  );
}

export function DiagnosticsBench() {
  const q = useApi<DiagnosticsIndex>(() => api.getDiagnosticsIndex(), []);
  const items = q.data?.items ?? [];

  return (
    <div className="screen" data-testid="diagnostics-screen">
      <h1 className="screen-title">Diagnostics bench</h1>
      <p className="screen-sub" style={{ marginBottom: "var(--s-4)" }}>
        Read-only checks on whether the numbers can be trusted. Each card states its question, its honest sample size and,
        when it cannot be answered yet, why and how to produce it.
      </p>

      <TabGuide tabKey="diagnostics" />

      {q.loading && !q.data ? (
        <Loading lines={3} />
      ) : q.error || !q.data ? (
        <ErrorState message={q.error ?? "No response"} status={q.status} onRetry={q.reload} />
      ) : items.length === 0 ? (
        <div className="empty" data-testid="diagnostics-empty">
          {q.data.reason ? `The diagnostics index could not be built: ${q.data.reason}` : "No diagnostics are registered."}
        </div>
      ) : (
        GROUPS.map((g) => {
          const inGroup = items.filter((i) => i.group === g.id);
          if (inGroup.length === 0) return null;
          return (
            <section key={g.id} aria-labelledby={`diag-group-${g.id}`} data-testid={`diag-group-${g.id}`} style={{ marginBottom: "var(--s-5)" }}>
              <h2 id={`diag-group-${g.id}`} style={{ fontSize: "var(--t-title)", margin: "0 0 var(--s-1)" }}>{g.title}</h2>
              <p className="screen-sub" style={{ marginBottom: "var(--s-3)" }}>{g.blurb}</p>
              <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 340px), 1fr))", gap: "var(--s-3)", alignItems: "start" }}>
                {inGroup.map((it) => (
                  <DiagnosticCardView key={it.id} item={it} />
                ))}
              </div>
            </section>
          );
        })
      )}
    </div>
  );
}
