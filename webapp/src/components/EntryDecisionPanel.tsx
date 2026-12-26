import { api } from "../api/client";
import type {
  EntryDecisionComparison,
  EntryDecisionGroup,
  EntryDecisionGroupCounts,
  EntryDecisionsResponse,
  EntryDecisionStudyGate,
} from "../api/types";
import { useApi, type AsyncState } from "../hooks/useApi";
import { useAutoPoll } from "../hooks/useAutoPoll";
import { fmtPct } from "../format";
import { theme } from "../theme";
import { describeExtReason } from "../lib/extReasons";
import { ErrorState, InfoTip, Loading, Notice } from "./ui";

/**
 * Entry decisions -- the skip/take log of the paper pipeline and the S1 study
 * (`GET /strategy/entry-decisions`, `pilots/entry_decisions.py`).
 *
 * Same no-peeking contract as the CLI: S1's skipped-vs-taken difference and SE appear only once
 * its pre-registered gate is met; until then the payload carries `withheld` text. Everything else
 * sits under the payload's `exploratory_header` (no multiplicity correction). Returns are
 * FRACTIONS (excess return of skipped minus taken). A null value renders "unavailable" with the
 * reason, never 0 (CONSTRAINT #4). Floors come from the payload, never literals.
 */

const MONO = { fontFamily: "monospace" } as const;

function pct(v: number | null | undefined, signed = true): string {
  if (v == null || !Number.isFinite(v)) return "unavailable";
  return fmtPct(v, 2, { fromFraction: true, signed });
}

function cmpReason(c: EntryDecisionComparison): string {
  if (c.n_thinned_treated < 1 || c.n_thinned_control < 1) return "no resolved returns in one of the two groups";
  return "difference or standard error not estimable";
}

/** "-0.70% ± 0.61%", or "unavailable: reason" when the difference is null. */
function diffText(c: EntryDecisionComparison): string {
  if (c.diff == null || !Number.isFinite(c.diff)) return `unavailable: ${cmpReason(c)}`;
  if (c.se == null || !Number.isFinite(c.se)) return `${pct(c.diff)} ± unavailable SE`;
  return `${pct(c.diff)} ± ${pct(c.se, false)}`;
}

function fmtWhen(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return `${d.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

function countOrUnavailable(v: number | null | undefined): string {
  return v == null ? "unavailable" : String(v);
}

/** The slice of a parent's `useApi<EntryDecisionsResponse>` the panel renders from. */
export type EntryDecisionsState = Pick<AsyncState<EntryDecisionsResponse>, "data" | "loading" | "error" | "reload"> &
  Partial<Pick<AsyncState<EntryDecisionsResponse>, "status">>;

/**
 * With `prefetched` the panel renders the parent's fetch (the parent owns loading and polling, so there
 * is one request, not two). Without it the panel fetches and auto-polls itself.
 */
export function EntryDecisionPanel({ prefetched }: { prefetched?: EntryDecisionsState } = {}) {
  return prefetched ? <EntryDecisionView state={prefetched} /> : <SelfFetchingEntryDecisionPanel />;
}

function SelfFetchingEntryDecisionPanel() {
  const state = useApi<EntryDecisionsResponse>(() => api.getEntryDecisions(), []);
  useAutoPoll(state.reload, "observability", { hasError: state.error != null });
  return <EntryDecisionView state={state} />;
}

function EntryDecisionView({ state }: { state: EntryDecisionsState }) {
  const { data, loading, error, status = null, reload } = state;
  return (
    <section
      style={{
        border: `1px solid ${theme.borderStrong}`,
        padding: "var(--s-4)",
        borderRadius: 8,
        marginBottom: "var(--s-4)",
      }}
      data-testid="entry-decision-panel"
    >
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", marginBottom: "var(--s-2)" }}>
        <h2 style={{ fontSize: "var(--t-title)", margin: 0, color: theme.textPrimary }}>Entry decisions</h2>
        <InfoTip
          triggerClassName="chip"
          content="Every candidate entry the paper pipeline took or skipped, with the reason. Skipped vs taken forward returns are descriptive only, not causal. S1, the study of the run-up cap, was retired on 2026-11-27, so its result will not be read."
        >
          ?
        </InfoTip>
      </div>
      {loading && !data && <Loading lines={3} />}
      {!loading && error && <ErrorState message={error} status={status} onRetry={reload} />}
      {!error && data && <EntryDecisionBody data={data} />}
    </section>
  );
}

function EntryDecisionBody({ data }: { data: EntryDecisionsResponse }) {
  const ff = data.fill_freshness;
  const reasons = Object.entries(data.reason_counts ?? {}).sort((a, b) => b[1] - a[1]);
  return (
    <>
      {data.error && (
        <Notice variant="warn" data-testid="entry-decision-error" style={{ marginBottom: "var(--s-3)" }}>
          {data.error}
        </Notice>
      )}

      <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: "0 0 var(--s-3)" }} data-testid="entry-decision-freshness">
        {data.error || ff.pending_rows == null
          ? "Outcome fill status unavailable."
          : ff.last_filled_at
            ? `Outcomes last filled ${fmtWhen(ff.last_filled_at)} (${ff.filled_rows} filled, ${ff.pending_rows} pending, ${ff.no_bars_rows} without bars).`
            : (data.raw_rows ?? 0) > 0
              ? `Outcomes never filled (${ff.pending_rows} pending) — is the daily rule-evidence timer installed?`
              : "No outcomes to fill yet."}
      </p>

      {data.raw_rows === 0 && !data.error && (
        <div className="empty" data-testid="entry-decision-empty">
          {data.empty_reason ? `${data.empty_reason[0].toUpperCase()}${data.empty_reason.slice(1)}.` : "No entry decisions have been logged yet."}
        </div>
      )}

      {data.since && data.study_scope === "full_log" && (
        <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: "0 0 var(--s-3)" }} data-testid="entry-decision-since-scope">
          Filtered from {data.since}. Registered studies are still read on the full log, and their own comparison is
          withheld from a filtered view.
        </p>
      )}

      {reasons.length > 0 && (
        <div style={{ overflowX: "auto", marginBottom: "var(--s-3)" }}>
          <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }} data-testid="entry-decision-reasons">
            <thead>
              <tr>
                <th style={{ textAlign: "left" }}>Reason</th>
                <th style={{ textAlign: "right" }}>Decisions</th>
              </tr>
            </thead>
            <tbody>
              {reasons.map(([reason, n]) => (
                <tr key={reason} data-testid={`entry-decision-reason-${reason}`}>
                  <td title={reason}>{describeExtReason(reason)}</td>
                  <td style={{ ...MONO, textAlign: "right" }}>{n}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <div style={{ fontSize: "var(--t-caption)", color: theme.textMuted, marginTop: "var(--s-1)" }}>
            {data.collapsed_rows} decisions after collapsing duplicates, {data.raw_rows} raw rows, {data.distinct_dates ?? "unavailable"} dates.
          </div>
        </div>
      )}

      {data.study && <GateCard gate={data.study} data={data} />}

      {data.groups.length > 0 && (
        <details style={{ marginTop: "var(--s-3)" }} data-testid="entry-decision-exploratory">
          <summary style={{ cursor: "pointer", fontSize: "var(--t-caption)", color: theme.textSecondary }}>Exploratory</summary>
          {data.exploratory_header && (
            <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: "var(--s-2) 0" }}>{data.exploratory_header}</p>
          )}
          <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-3)" }}>
            {data.groups.map((g) => (
              <GroupCard key={g.name} group={g} horizons={data.horizons ?? []} />
            ))}
          </div>
        </details>
      )}
    </>
  );
}

function GateCard({ gate, data }: { gate: EntryDecisionStudyGate; data: EntryDecisionsResponse }) {
  const reg = data.registered_studies?.[gate.study];
  const f = gate.floor;
  const rows: Array<[string, EntryDecisionGroupCounts]> = [
    ["Skipped", gate.skipped],
    ["Taken", gate.taken],
  ];
  return (
    <div
      style={{ border: `1px solid ${theme.border}`, borderRadius: 6, padding: "var(--s-3)", background: theme.surface2 }}
      data-testid="entry-decision-gate"
    >
      <div style={{ display: "flex", alignItems: "baseline", gap: "var(--s-2)", flexWrap: "wrap", marginBottom: "var(--s-2)" }}>
        <h3 style={{ fontSize: "var(--t-body)", margin: 0, color: theme.textPrimary }}>
          {gate.study.toUpperCase()} gate{reg ? `: ${reg.reason}` : ""}
        </h3>
        <span className="chip" data-testid="entry-decision-gate-state">
          {reg?.retired_on ? "Retired: no result will be read" : gate.gate_met ? "Gate met" : "Gate not met: result withheld"}
        </span>
      </div>
      {reg?.retired_on && (
        <p style={{ fontSize: "var(--t-caption)", color: theme.textSecondary, margin: "0 0 var(--s-2)" }} data-testid="entry-decision-gate-retired">
          Retired on {reg.retired_on}{reg.retired_reason ? `: ${reg.retired_reason}` : ""}.
        </p>
      )}
      <p style={{ fontSize: "var(--t-caption)", color: theme.textMuted, margin: "0 0 var(--s-2)" }}>
        Pre-registered, read-only{reg ? ` (${reg.doc})` : ""}. Floor: at least {f.min_dates_each} dates and {f.min_rows_each} rows in each
        group ({f.applies_to}), horizon {gate.horizon} sessions, no_bars share at most {pct(f.max_no_bars_share, false)}.
      </p>
      <div style={{ overflowX: "auto" }}>
        <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)" }}>
          <thead>
            <tr>
              <th style={{ textAlign: "left" }}>Group</th>
              <th style={{ textAlign: "right" }}>Thinned dates (floor {f.min_dates_each})</th>
              <th style={{ textAlign: "right" }}>Thinned rows (floor {f.min_rows_each})</th>
              <th style={{ textAlign: "right" }}>no_bars share (max {pct(f.max_no_bars_share, false)})</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(([label, c]) => (
              <tr key={label} data-testid={`entry-decision-gate-${label.toLowerCase()}`}>
                <td>{label}</td>
                <td style={{ ...MONO, textAlign: "right" }}>{countOrUnavailable(c.thinned_dates)}</td>
                <td style={{ ...MONO, textAlign: "right" }}>{countOrUnavailable(c.thinned_rows)}</td>
                <td style={{ ...MONO, textAlign: "right" }}>{c.no_bars_share == null ? "unavailable" : pct(c.no_bars_share, false)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {gate.gate_failures.length > 0 && (
        <ul style={{ margin: "var(--s-2) 0 0", paddingLeft: "var(--s-4)", fontSize: "var(--t-caption)", color: theme.textSecondary }} data-testid="entry-decision-gate-failures">
          {gate.gate_failures.map((m) => (
            <li key={m}>{m}</li>
          ))}
        </ul>
      )}
      {gate.gate_met && gate.pooled && !reg?.retired_on && (
        <div style={{ marginTop: "var(--s-2)", fontSize: "var(--t-caption)", color: theme.textPrimary }} data-testid="entry-decision-gate-pooled">
          Pooled, skipped minus taken at {gate.horizon} sessions: <span style={MONO}>{diffText(gate.pooled)}</span> (thinned n{" "}
          {gate.pooled.n_thinned_treated} skipped / {gate.pooled.n_thinned_control} taken). {data.label}
        </div>
      )}
      {!gate.gate_met && !reg?.retired_on && (
        <div style={{ marginTop: "var(--s-2)", fontSize: "var(--t-caption)", color: theme.textMuted }}>
          No difference or SE is shown until the gate is met.
        </div>
      )}
    </div>
  );
}

function GroupCard({ group: g, horizons }: { group: EntryDecisionGroup; horizons: number[] }) {
  return (
    <div style={{ border: `1px solid ${theme.border}`, borderRadius: 4, padding: "var(--s-2)" }} data-testid={`entry-decision-group-${g.name}`}>
      <div style={{ color: theme.textPrimary, fontSize: "var(--t-caption)", fontWeight: 600 }} title={g.name}>{describeExtReason(g.name)}</div>
      <div style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
        skipped: {g.treated.rows} rows on {g.treated.distinct_dates} dates; taken: {g.control.rows} rows on {g.control.distinct_dates} dates
      </div>
      {g.withheld && (
        <div style={{ color: theme.textSecondary, fontSize: "var(--t-caption)", marginTop: "var(--s-1)" }} data-testid="entry-decision-withheld">
          {g.withheld}
        </div>
      )}
      {!g.withheld && g.by_horizon && (
        <div style={{ overflowX: "auto" }}>
          <table className="table" style={{ width: "100%", fontSize: "var(--t-caption)", marginTop: "var(--s-1)" }}>
            <thead>
              <tr>
                <th style={{ textAlign: "left" }}>Horizon</th>
                <th style={{ textAlign: "right" }}>Skipped minus taken (± SE)</th>
                <th style={{ textAlign: "right" }}>Raw n (skipped / taken)</th>
                <th style={{ textAlign: "right" }}>Thinned n (skipped / taken)</th>
              </tr>
            </thead>
            <tbody>
              {horizons.map((h) => {
                const c = g.by_horizon?.[String(h)]?.pooled;
                if (!c) {
                  return (
                    <tr key={h}>
                      <td>{h} sessions</td>
                      <td colSpan={3} style={{ color: theme.textMuted }}>
                        unavailable: no result for this horizon
                      </td>
                    </tr>
                  );
                }
                return (
                  <tr key={h} data-testid={`entry-decision-h-${g.name}-${h}`}>
                    <td>{h} sessions</td>
                    <td style={{ ...MONO, textAlign: "right" }}>{diffText(c)}</td>
                    <td style={{ ...MONO, textAlign: "right" }}>
                      {c.n_raw_treated} / {c.n_raw_control}
                    </td>
                    <td style={{ ...MONO, textAlign: "right" }}>
                      {c.n_thinned_treated} / {c.n_thinned_control}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
