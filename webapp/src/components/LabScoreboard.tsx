import { useMemo } from "react";
import { Link } from "react-router";
import { api } from "../api/client";
import type {
  LabBacktest,
  LabPaperRead,
  LabPriceChecks,
  LabScoreboardArm,
  LabScoreboardRow,
  LabScoreboardSection,
  LabScoreboardSnapshot,
  LabScoreboardStatus,
} from "../api/types";
import { useApi } from "../hooks/useApi";
import { fmtPct, fmtUsd, timeAgo } from "../format";
import { theme } from "../theme";
import { ErrorState, Loading, Notice, StaleDataNotice } from "./ui";

/**
 * Paper lab scoreboard (GET /strategy/lab-scoreboard; backend `pilots/lab_scoreboard.py`): every
 * thing the platform is paper-testing, in six sections, each row with what it tests, its
 * control, its status, closed / open counts and when it becomes readable.
 *
 * No peeking (docs/experiments/README.md Rules, lab_README.md, M1): until a read is saved, rule-study,
 * lab, O1 and A1 rows are counts and status only; the backend sends `realized_pnl` null with a reason for them (and for
 * module sleeves until M1's read is frozen), and a verdict only from a frozen read. This
 * component renders what it is given and never derives an outcome. A lab row's `backtest` is a
 * finished read copied from its saved file (pilots/lab_backtest_results.py), so it is shown. `paper_reads` are the same for
 * the paper reads (pilots/lab_paper_read_results.py), already worded. A value the backend could not
 * measure is null with a reason and renders "—" (CONSTRAINT #4), never 0.
 */

const STATUS_VIEW: Record<LabScoreboardStatus, { glyph: string; text: string; cls: string }> = {
  collecting: { glyph: "●", text: "Collecting", cls: "badge-neutral" },
  ready: { glyph: "●", text: "Ready to read", cls: "badge-good" },
  decided: { glyph: "●", text: "Decided", cls: "badge-good" },
  adopted: { glyph: "●", text: "Adopted", cls: "badge-good" },
  control: { glyph: "●", text: "Control", cls: "badge-neutral" },
  not_started: { glyph: "▲", text: "Not started", cls: "badge-neutral" },
  skipped: { glyph: "▲", text: "Skipped", cls: "badge-warn" },
  paused: { glyph: "▲", text: "Paused", cls: "badge-warn" },
  rolled_back: { glyph: "▲", text: "Rolled back", cls: "badge-warn" },
  backtest_only: { glyph: "●", text: "Backtest only", cls: "badge-neutral" },
  unavailable: { glyph: "▲", text: "Unavailable", cls: "badge-warn" },
};

/** Dates are shown as ISO days (YYYY-MM-DD): a read can fall in a later year (a lab edge read is
 *  in 2027-2028), which a month-day label would hide. null / unparseable is a dash. */
function isoDay(v: string | null | undefined): string {
  return v && /^\d{4}-\d{2}-\d{2}/.test(v) ? v.slice(0, 10) : "—";
}

const muted = { color: theme.textMuted, fontSize: "var(--t-footnote)" } as const;

export function ScoreboardStatusBadge({ status, reason }: { status: LabScoreboardStatus; reason?: string | null }) {
  const v = STATUS_VIEW[status] ?? { glyph: "▲", text: String(status), cls: "badge-neutral" };
  return (
    <span className={`badge ${v.cls}`} title={reason ?? undefined} data-testid={`sb-status-${status}`}>
      <span aria-hidden="true">{v.glyph}</span>
      {v.text}
    </span>
  );
}

/** "n closed · m open" with a dash for a count the backend could not read. */
function countsText(r: Pick<LabScoreboardRow, "n_closed" | "n_open" | "n_unit">): string {
  const c = r.n_closed == null ? "—" : String(r.n_closed);
  const o = r.n_open == null ? "—" : String(r.n_open);
  return `${c} closed · ${o} open${r.n_unit ? ` ${r.n_unit}` : ""}`;
}

function Fact({ label, children, testId }: { label: string; children: React.ReactNode; testId?: string }) {
  return (
    <div className="sb-fact" data-testid={testId}>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Arms({ rowId, arms }: { rowId: string; arms: LabScoreboardArm[] }) {
  if (arms.length === 0) return null;
  return (
    <details className="sb-arms">
      <summary>Arms ({arms.length})</summary>
      <ul style={{ listStyle: "none", margin: "var(--s-2) 0 0", padding: 0, display: "grid", gap: "var(--s-1)" }}>
        {arms.map((a) => (
          <li key={a.arm} data-testid={`sb-arm-${rowId}-${a.arm}`} style={{ fontSize: "var(--t-footnote)" }}>
            <strong>{a.arm}</strong> <span style={muted}>({a.role})</span> · {countsText(a)}
            {a.paper_sleeve && (
              <span style={muted}>
                {" "}
                · paper sleeve {a.paper_sleeve.sleeve_id}: {a.paper_sleeve.n_closed ?? "—"} closed, {a.paper_sleeve.n_open ?? "—"} open
              </span>
            )}
            {a.verdict && (
              <span data-testid={`sb-arm-verdict-${rowId}-${a.arm}`}>
                {" "}
                · verdict <strong>{a.verdict}</strong>
                {a.verdict_reason ? ` (${a.verdict_reason})` : ""}
              </span>
            )}
          </li>
        ))}
      </ul>
    </details>
  );
}

const OUTCOME_VIEW: Record<NonNullable<LabBacktest["outcome"]>, { glyph: string; text: string; cls: string }> = {
  passed: { glyph: "✓", text: "Passed", cls: "badge-good" },
  not_passed: { glyph: "✕", text: "Not passed", cls: "badge-warn" },
  pending: { glyph: "…", text: "Waiting on a check", cls: "badge-neutral" },
  not_measurable: { glyph: "—", text: "No answer", cls: "badge-neutral" },
};

/** Shown under every result, so a pass is never read without it. */
export const SURVIVORSHIP_WARNING =
  "Survivorship bias: the test uses companies that exist today, which makes the past look better than it was.";
/** For a study whose bias does not cancel between the idea and its control (`gap_flattered`). */
export const GAP_FLATTERED_WARNING =
  "Survivorship bias: the funds were picked with hindsight, and that helps the idea more than its control, so the gap itself looks better than it was.";

/** The yearly gap in one sentence, judged on the study's own one-sided bar (`p_bar`), either way.
 *  A small p says such a gap is rare by chance; it is not the chance that the idea works. */
export function backtestSentence(b: LabBacktest): string {
  if (b.diff_annualized == null) return b.reason ?? "The saved result has no yearly difference.";
  const gap = `${pct(b.diff_annualized)} a year against ${b.control ?? "its control"}${b.metric === "alpha" ? ", after adjusting for market risk" : ""}`;
  if (b.p_better == null || b.p_worse == null || b.p_bar == null) return `${gap}.`;
  if (b.p_better < b.p_bar) return `${gap}: better. Chance alone would rarely give a gap this large in a single test.`;
  if (b.p_worse < b.p_bar) return `${gap}: worse. Chance alone would rarely give a gap this large in a single test.`;
  return `${gap}: too small to tell from chance.`;
}

function BacktestResult({ rowId, b }: { rowId: string; b: LabBacktest }) {
  const v = b.outcome ? OUTCOME_VIEW[b.outcome] : null;
  const met = b.checks.filter((c) => c.passes === true).length;
  return (
    <div data-testid={`sb-backtest-${rowId}`} style={{ marginTop: "var(--s-2)", fontSize: "var(--t-footnote)" }}>
      <div style={{ display: "flex", gap: "var(--s-2)", flexWrap: "wrap", alignItems: "center" }}>
        <strong>Backtest result</strong>
        {v && (
          <span className={`badge ${v.cls}`}>
            <span aria-hidden="true">{v.glyph}</span>
            {v.text}
          </span>
        )}
      </div>
      {b.state !== "frozen" ? (
        <div style={muted}>{b.reason ?? "unavailable"}</div>
      ) : (
        <>
          <p style={{ margin: "var(--s-1) 0 0" }}>{backtestSentence(b)}</p>
          <p style={{ ...muted, margin: "var(--s-1) 0 0" }}>{b.gap_flattered ? GAP_FLATTERED_WARNING : SURVIVORSHIP_WARNING}</p>
          <details className="sb-arms">
            <summary>
              Checks met: {met} of {b.checks.length}
            </summary>
            <ul style={{ listStyle: "none", margin: "var(--s-2) 0 0", padding: 0, display: "grid", gap: "var(--s-1)" }}>
              {b.checks.map((c) => (
                <li key={c.id} data-testid={`sb-check-${rowId}-${c.id}`}>
                  <strong>{c.passes == null ? "Not known yet" : c.passes ? "Yes" : "No"}</strong> · {c.label}
                  {c.detail && <span style={muted}> ({c.detail})</span>}
                </li>
              ))}
            </ul>
            <div style={{ ...muted, marginTop: "var(--s-2)" }}>
              {b.treatment ?? "—"} against {b.control ?? "—"}, {isoDay(b.start)} to {isoDay(b.end)}. 90% range of the yearly gap:{" "}
              {pct(b.ci90_low)} to {pct(b.ci90_high)}. Sharpe {num(b.sharpe_treatment)} against {num(b.sharpe_control)}.
              {b.guards_label ? ` Luck checks: ${b.guards_label}${b.guards_as_of ? `, as of ${isoDay(b.guards_as_of)}` : ""}.` : ""}
            </div>
            {b.caveat && <div style={muted}>From the saved result: {b.caveat}</div>}
          </details>
        </>
      )}
    </div>
  );
}

const pct = (v: number | null) => fmtPct(v, 1, { fromFraction: true, signed: true });
const num = (v: number | null) => (v == null ? "—" : v.toFixed(2));

const TONE_VIEW: Record<LabPaperRead["tone"], { glyph: string; cls: string }> = {
  good: { glyph: "✓", cls: "badge-good" },
  warn: { glyph: "▲", cls: "badge-warn" },
  neutral: { glyph: "●", cls: "badge-neutral" },
};

/** The saved reads, oldest first. A label the backend adds later is shown as sent. */
function PaperReads({ rowId, reads }: { rowId: string; reads: LabPaperRead[] }) {
  if (reads.length === 0) return null;
  return (
    <div data-testid={`sb-reads-${rowId}`} style={{ marginTop: "var(--s-2)", fontSize: "var(--t-footnote)", overflowWrap: "anywhere" }}>
      {reads.map((p) => {
        const v = TONE_VIEW[p.tone] ?? TONE_VIEW.neutral;
        return (
          <div key={p.title} style={{ marginTop: "var(--s-2)" }}>
            <div style={{ display: "flex", gap: "var(--s-2)", flexWrap: "wrap", alignItems: "center" }}>
              <strong>{p.title}</strong>
              <span className={`badge ${v.cls}`}>
                <span aria-hidden="true">{v.glyph}</span>
                {p.label}
              </span>
            </div>
            <p style={{ margin: "var(--s-1) 0 0" }}>{p.headline}</p>
            {p.details.length > 0 && (
              <details className="sb-arms">
                <summary>Details ({p.details.length})</summary>
                <ul style={{ listStyle: "none", margin: "var(--s-2) 0 0", padding: 0, display: "grid", gap: "var(--s-1)" }}>
                  {p.details.map((d) => (
                    <li key={d}>{d}</li>
                  ))}
                </ul>
              </details>
            )}
          </div>
        );
      })}
    </div>
  );
}

function RowCard({ r }: { r: LabScoreboardRow }) {
  const s = r.sample;
  const progress = s && s.n != null && s.planned_n != null && s.planned_n > 0 ? Math.min(1, s.n / s.planned_n) : null;
  const labelId = `sb-label-${r.id}`;
  return (
    <li className="card card-pad sb-row" data-testid={`sb-row-${r.id}`} aria-labelledby={labelId}>
      <div style={{ display: "flex", justifyContent: "space-between", gap: "var(--s-2)", flexWrap: "wrap", alignItems: "baseline" }}>
        <strong id={labelId} style={{ overflowWrap: "anywhere" }}>
          {r.label}
        </strong>
        <ScoreboardStatusBadge status={r.status} reason={r.status_reason} />
      </div>
      {r.tests && <p style={{ margin: "var(--s-1) 0 0", fontSize: "var(--t-footnote)", color: theme.textSecondary }}>{r.tests}</p>}
      {r.status_reason && (
        <p style={{ ...muted, margin: "var(--s-1) 0 0" }} data-testid={`sb-status-reason-${r.id}`}>
          {r.status_reason}
        </p>
      )}
      {r.backtest && <BacktestResult rowId={r.id} b={r.backtest} />}
      <dl className="sb-facts">
        <Fact label="Control" testId={`sb-control-${r.id}`}>
          {r.control?.label ?? (r.is_control ? "this row" : "—")}
          {r.control?.reason && <div style={muted}>{r.control.reason}</div>}
        </Fact>
        <Fact label="Trades" testId={`sb-counts-${r.id}`}>
          {countsText(r)}
          {r.counts_reason && <div style={muted}>{r.counts_reason}</div>}
        </Fact>
        <Fact label="Sample" testId={`sb-sample-${r.id}`}>
          {s ? (
            <>
              <span className="num">
                {s.n ?? "—"} / {s.planned_n ?? "—"}
              </span>
              {s.unit ? ` ${s.unit}` : ""}
              {progress != null && (
                <progress className="runway-progress" max={1} value={progress} aria-labelledby={labelId} style={{ marginTop: 4 }} />
              )}
              {s.basis && <div style={muted}>{s.basis}</div>}
            </>
          ) : (
            <>
              —{r.planned ? "" : <div style={muted}>no registered sample</div>}
            </>
          )}
          {r.planned && <div style={muted}>Planned: {r.planned}</div>}
        </Fact>
        <Fact label="Realized P&L" testId={`sb-pnl-${r.id}`}>
          <span className="num">{fmtUsd(r.realized_pnl)}</span>
          {r.realized_pnl_reason && <div style={muted}>{r.realized_pnl_reason}</div>}
        </Fact>
        <Fact label="Readable on" testId={`sb-readable-${r.id}`}>
          {r.readable_on.date ? (
            <>
              <span className="num">{isoDay(r.readable_on.date)}</span>
              {r.readable_on.kind ? ` (${r.readable_on.kind.replace(/_/g, " ")})` : ""}
            </>
          ) : (
            "—"
          )}
          {r.readable_on.latest && <div style={muted}>Latest: {isoDay(r.readable_on.latest)}</div>}
          {r.readable_on.reason && <div style={muted}>{r.readable_on.reason}</div>}
          {r.reads.length > 1 && (
            <div style={muted}>{r.reads.map((x) => `${x.kind.replace(/_/g, " ")} ${isoDay(x.date)}`).join(" · ")}</div>
          )}
        </Fact>
        {/* `?? []`: a cached response from before this field existed. */}
        {(r.facts ?? []).map((f) => (
          <Fact key={f.label} label={f.label} testId={`sb-fact-${r.id}-${f.label.toLowerCase().replace(/[^a-z]+/g, "-")}`}>
            <span className="num">{f.value ?? "—"}</span>
            {f.reason && <div style={muted}>{f.reason}</div>}
          </Fact>
        ))}
      </dl>
      {/* `?? []`: a cached response from before this field existed. */}
      <PaperReads rowId={r.id} reads={r.paper_reads ?? []} />
      {r.verdict && (
        <p style={{ margin: "var(--s-2) 0 0", fontSize: "var(--t-footnote)" }} data-testid={`sb-verdict-${r.id}`}>
          Verdict <strong>{r.verdict}</strong>
          {r.verdict_reason ? `: ${r.verdict_reason}` : ""}
        </p>
      )}
      {r.skip_reason && (
        <p style={{ margin: "var(--s-2) 0 0", fontSize: "var(--t-footnote)", color: theme.caution }} data-testid={`sb-skip-${r.id}`}>
          Latest session{r.skip_session_date ? ` (${r.skip_session_date})` : ""}: {r.skip_reason}
        </p>
      )}
      {r.skip_note && (
        <p style={muted} data-testid={`sb-skip-note-${r.id}`}>
          {r.skip_note}
        </p>
      )}
      <Arms rowId={r.id} arms={r.arms} />
      {r.doc_path && <div style={{ ...muted, marginTop: "var(--s-1)" }}>{r.doc_path}</div>}
    </li>
  );
}

/** Sections whose switches the Paper Broker settings page edits (api/pilots_api.py::
 *  _PAPER_BROKER_GROUPS). No settings page edits the others, so they get no link. */
const EDITABLE_SECTIONS = new Set<string>(["lab", "standalone_study"]);

/** The lab's price warnings: "none found" is only said together with how many stocks were checked. */
function PriceChecks({ p }: { p: LabPriceChecks }) {
  const more = (p.open ?? 0) - p.cases.length;
  return (
    <div style={{ ...muted, margin: "0 0 var(--s-2)" }} data-testid="sb-price-checks">
      Price checks:{" "}
      {p.open == null
        ? `unavailable (${p.reason ?? "no reason given"})`
        : !p.checked
          ? "no stock has been checked yet"
          : `${p.open} ${p.open === 1 ? "day" : "days"} where a heavily traded stock's adjusted and real prices disagree, ${p.checked.toLocaleString("en-US")} ${p.checked === 1 ? "stock" : "stocks"} checked so far${p.pending ? `, ${p.pending.toLocaleString("en-US")} waiting` : ""}${p.unmeasured ? `; ${p.unmeasured} more on stocks whose trading volume could not be judged` : ""}`}
      .
      {p.cases.length > 0 && (
        <details>
          <summary style={{ cursor: "pointer" }}>Show the days</summary>
          <p style={{ margin: "var(--s-1) 0" }}>
            The vendor&apos;s adjusted price moved by a different amount than the stock really did that day, so a backtest that held it can be
            off. Nothing is corrected automatically.
          </p>
          <ul style={{ margin: 0, paddingLeft: "var(--s-4)" }}>
            {p.cases.map((c) => (
              <li key={`${c.symbol}-${c.date}`}>
                {c.symbol} on <span className="num">{c.date ?? "—"}</span>: adjusted <span className="num">{fmtPct(c.adj_return, 1, { fromFraction: true, signed: true })}</span>, real{" "}
                <span className="num">{fmtPct(c.raw_return, 1, { fromFraction: true, signed: true })}</span>
              </li>
            ))}
          </ul>
          {more > 0 && <p style={{ margin: "var(--s-1) 0 0" }}>and {more} more.</p>}
        </details>
      )}
    </div>
  );
}

function Section({ s }: { s: LabScoreboardSection }) {
  // Forward tests are grouped by their strategy: a block per group when there is more than one.
  const groups = useMemo(() => {
    if (s.kind !== "forward_test") return [{ group: null as string | null, rows: s.rows }];
    const keys = Array.from(new Set(s.rows.map((r) => r.group ?? "")));
    if (keys.length <= 1) return [{ group: null as string | null, rows: s.rows }];
    return keys.map((k) => ({ group: k || "ungrouped", rows: s.rows.filter((r) => (r.group ?? "") === k) }));
  }, [s]);
  const headingId = `sb-heading-${s.kind}`;
  return (
    <section aria-labelledby={headingId} data-testid={`sb-section-${s.kind}`} style={{ marginTop: "var(--s-5)" }}>
      <h2 id={headingId} style={{ fontSize: "var(--t-title)", margin: "0 0 var(--s-1)" }}>
        {s.label} <span style={{ ...muted, fontWeight: 400 }}>({s.rows.length})</span>
      </h2>
      <p className="screen-sub" style={{ marginBottom: "var(--s-2)" }}>
        {s.blurb}
      </p>
      {s.switches.length > 0 && (
        <div style={{ display: "flex", gap: "var(--s-2)", flexWrap: "wrap", marginBottom: "var(--s-2)", alignItems: "center" }} data-testid={`sb-switches-${s.kind}`}>
          {s.switches.map((w) => (
            <span key={w.setting} className="chip" title={w.setting}>
              {w.label}: {w.enabled == null ? "unknown" : w.enabled ? "on" : "off"}
            </span>
          ))}
          {EDITABLE_SECTIONS.has(s.kind) && (
            <Link to="/settings/paper-broker" className="muted" style={{ fontSize: "var(--t-footnote)" }}>
              Change in Paper Broker settings
            </Link>
          )}
        </div>
      )}
      {s.study && (
        <p style={{ ...muted, margin: "0 0 var(--s-2)" }} data-testid="sb-m1-line">
          M1 ({s.study.read_state ?? "state unknown"}): {s.study.planned_n ?? "—"} trips per sleeve (floor {s.study.floor_n ?? "—"}), hard stop{" "}
          {isoDay(s.study.hard_stop)}.
          {s.study.read_state_detail ? ` ${s.study.read_state_detail}` : ""}
        </p>
      )}
      {s.slots && (
        <p style={{ ...muted, margin: "0 0 var(--s-2)" }} data-testid="sb-slots">
          Study slots held: {s.slots.held ?? "—"} of {s.slots.max ?? "—"}.
        </p>
      )}
      {s.ledger && (
        <p style={{ ...muted, margin: "0 0 var(--s-2)" }} data-testid="sb-lab-ledger">
          Lab ledger: {s.ledger.started == null ? "start unknown" : s.ledger.started ? "started" : "not started"}
          {s.ledger.start_date ? `, planned start ${isoDay(s.ledger.start_date)}` : ""}; {fmtUsd(s.ledger.arm_cash)} per arm, separate from the main
          account.
        </p>
      )}
      {s.price_checks && <PriceChecks p={s.price_checks} />}
      {s.reason && (
        <Notice variant={s.available ? "info" : "warn"} style={{ marginBottom: "var(--s-2)" }} data-testid={`sb-reason-${s.kind}`}>
          <span>
            {s.available ? "" : `${s.label} unavailable: `}
            {s.reason}
          </span>
        </Notice>
      )}
      {s.available && s.rows.length === 0 && !s.reason && (
        <p style={muted} data-testid={`sb-empty-${s.kind}`}>
          Nothing in this section yet.
        </p>
      )}
      {groups.map((g) => (
        <div key={g.group ?? "all"} data-testid={g.group ? `sb-group-${s.kind}-${g.group}` : undefined}>
          {g.group != null && <h3 style={{ fontSize: "var(--t-subhead)", margin: "var(--s-3) 0 var(--s-1)", color: theme.textSecondary }}>{g.group}</h3>}
          <ul className="sb-list">
            {g.rows.map((r) => (
              <RowCard key={r.id} r={r} />
            ))}
          </ul>
        </div>
      ))}
    </section>
  );
}

// Every status the backend counts (pilots/lab_scoreboard.py::STATUSES), so the breakdown always
// sums to the tile's test count (batch review 13, br008). A key the backend adds later and this
// list lacks is still rendered, after these, by `summaryParts`.
const SUMMARY_ORDER: Array<[LabScoreboardStatus, string]> = [
  ["collecting", "Collecting"],
  ["ready", "Ready to read"],
  ["decided", "Decided"],
  ["adopted", "Adopted"],
  ["rolled_back", "Rolled back"],
  ["backtest_only", "Backtest only"],
  ["not_started", "Not started"],
  ["skipped", "Skipped"],
  ["paused", "Paused"],
  ["control", "Control"],
  ["unavailable", "Unavailable"],
];

/** "N label" parts for every non-zero status in `by`: known ones in SUMMARY_ORDER, then any
 *  unknown key verbatim (never dropped, so the parts always sum to the test count). */
export function summaryParts(by: Record<string, number | undefined>): string[] {
  const known = new Set<string>(SUMMARY_ORDER.map(([k]) => k));
  const parts = SUMMARY_ORDER.filter(([k]) => (by[k] ?? 0) > 0).map(
    ([k, label]) => `${by[k]} ${label.toLowerCase()}`
  );
  for (const [k, n] of Object.entries(by)) {
    if (!known.has(k) && (n ?? 0) > 0) parts.push(`${n} ${k.replace(/_/g, " ")}`);
  }
  return parts;
}

function Summary({ data }: { data: LabScoreboardSnapshot }) {
  const tr = data.track_record;
  const by = data.summary.by_status;
  return (
    <div className="tiles" data-testid="sb-summary" style={{ marginBottom: "var(--s-3)" }}>
      <div className="tile" data-testid="sb-tile-track-record">
        <div className="tile-label">Main track record</div>
        <div className="tile-value num">{tr.closed == null || tr.target == null ? "—" : `${tr.closed} / ${tr.target}`}</div>
        <div style={{ ...muted, marginTop: 4 }}>{tr.closed == null || tr.target == null ? (tr.reason ?? "Track record unavailable.") : "closed paper trades toward the target"}</div>
      </div>
      <div className="tile" data-testid="sb-tile-tests">
        <div className="tile-label">Tests (ex. controls)</div>
        <div className="tile-value num">{data.summary.tests}</div>
        <div style={{ ...muted, marginTop: 4 }}>
          {summaryParts(by).join(" · ") || "None."}
        </div>
      </div>
    </div>
  );
}

export function LabScoreboard() {
  const q = useApi<LabScoreboardSnapshot>(() => api.getLabScoreboard(), []);
  const data = q.data;
  return (
    <div data-testid="lab-scoreboard">
      {q.stale && <StaleDataNotice cachedAt={q.cachedAt} onRetry={q.reload} />}
      {q.loading && !data ? (
        <Loading lines={4} />
      ) : q.error || !data ? (
        <ErrorState message={q.error ?? "No response"} status={q.status} onRetry={q.reload} />
      ) : (
        <>
          {data.error && (
            <Notice variant="warn" style={{ marginBottom: "var(--s-3)" }} data-testid="sb-error-notice">
              <span>The scoreboard could not be read, so nothing below is complete: {data.error}</span>
            </Notice>
          )}
          <Summary data={data} />
          {data.no_peek_note && (
            <p className="muted" style={{ fontSize: "var(--t-footnote)", margin: "0 0 var(--s-2)" }} data-testid="sb-no-peek-note">
              {data.no_peek_note}
            </p>
          )}
          {Object.entries(data.sources).filter(([, s]) => !s.ok).length > 0 && (
            <Notice variant="warn" style={{ marginBottom: "var(--s-3)" }} data-testid="sb-source-notice">
              <span>
                Some sources could not be read, so the sections that need them are incomplete:
                <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: "var(--s-4)" }}>
                  {Object.entries(data.sources)
                    .filter(([, s]) => !s.ok)
                    .map(([name, s]) => (
                      <li key={name} data-testid={`sb-source-failed-${name}`}>
                        <strong>{name}</strong>: {s.reason ?? "unavailable"}
                      </li>
                    ))}
                </ul>
              </span>
            </Notice>
          )}
          <span className="muted" style={{ fontSize: "var(--t-footnote)" }}>
            Updated {timeAgo(data.generated_at)}
          </span>
          {data.sections.map((s) => (
            <Section key={s.kind} s={s} />
          ))}
        </>
      )}
    </div>
  );
}
