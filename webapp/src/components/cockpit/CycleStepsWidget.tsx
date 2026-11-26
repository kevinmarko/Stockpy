import { Link } from "react-router";
import { api } from "../../api/client";
import { useApi } from "../../hooks/useApi";
import type { CycleStepRecord, CycleStepStatus, LastCycleAvailable } from "../../api/types";
import { fmtNum, timeAgo } from "../../format";
import { theme } from "../../theme";
import { EmptyState, ErrorState, Loading } from "../ui";
import { Caption } from "./shared";

/**
 * CycleStepsWidget — "Last cycle, step by step": one tile per pipeline step from
 * `GET /pipeline/last-cycle` (the per-step record the orchestrator writes even when a cycle fails
 * or times out).
 *
 * Honesty rules:
 * - Rows are keyed by `index`, never `name` (two steps share the name "execution").
 * - A status is never colour-only: every tile shows a glyph AND its words.
 * - "ran" means the step returned, not that it did useful work, so the UI never says "healthy".
 * - A timed-out step may still be running in a leftover thread: it says so.
 * - A missing duration is "—" (skipped / not_reached steps), never 0 s.
 * - The extras (stuck exits, dead letters…) describe the last state *snapshot*, which can be
 *   older than a failed cycle, so they sit under their own "as of the last snapshot" label.
 */

// The expected cycle cadence is not known here, so this is a fixed display threshold, not a gate.
const STALE_RECORD_SECONDS = 6 * 3600;

const STATUS: Record<CycleStepStatus, { glyph: string; label: string; color: string }> = {
  ran: { glyph: "●", label: "ran", color: theme.growth },
  failed: { glyph: "▲", label: "failed", color: theme.decline },
  timed_out: { glyph: "▲", label: "timed out (may still be running)", color: theme.decline },
  skipped: { glyph: "–", label: "skipped", color: theme.textMuted },
  not_reached: { glyph: "○", label: "not reached", color: theme.textMuted },
};

const OUTCOME_TEXT: Record<LastCycleAvailable["outcome"], string> = {
  succeeded: "finished",
  failed: "stopped by a failed step",
  timed_out: "stopped by a step timeout",
};

function StepTile({ s }: { s: CycleStepRecord }) {
  const st = STATUS[s.status];
  return (
    <li className="cycle-tile" data-testid={`cycle-step-${s.index}`} data-status={s.status}>
      <div style={{ fontWeight: 600, fontSize: "var(--t-caption)" }}>{s.name}</div>
      <div style={{ color: st.color, fontWeight: 600, fontSize: "var(--t-caption)" }} data-testid={`cycle-step-${s.index}-status`}>
        <span aria-hidden="true">{st.glyph}</span> {st.label}
      </div>
      <div className="num" style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
        {s.duration_seconds == null ? "—" : `${fmtNum(s.duration_seconds, 1)} s`}
      </div>
      {s.error && (
        <div style={{ color: theme.decline, fontSize: "var(--t-caption)", marginTop: "var(--s-1)" }} data-testid={`cycle-step-${s.index}-error`}>
          {s.error}
        </div>
      )}
    </li>
  );
}

function countText(v: unknown[] | null): string {
  return v == null ? "—" : String(v.length);
}

function CycleBody({ c }: { c: LastCycleAvailable }) {
  const ex = c.extras;
  return (
    <div>
      <div style={{ fontWeight: 700, marginBottom: "var(--s-1)" }} data-testid="cycle-age">
        {c.cycle_finished_at ? `Cycle finished ${timeAgo(c.cycle_finished_at)}` : `Cycle started ${timeAgo(c.cycle_started_at)}, no finish time recorded`}
      </div>
      {c.file_age_seconds != null && c.file_age_seconds > STALE_RECORD_SECONDS && (
        <div data-testid="cycle-stale" style={{ color: theme.caution, fontSize: "var(--t-caption)", marginBottom: "var(--s-2)" }}>
          This may not be the latest cycle: synthetic or failed-to-record cycles leave no new record.
        </div>
      )}
      <div style={{ fontSize: "var(--t-caption)", marginBottom: "var(--s-2)" }} data-testid="cycle-summary">
        Started {timeAgo(c.cycle_started_at)} · {OUTCOME_TEXT[c.outcome]}
        {c.total_seconds != null && ` · ${fmtNum(c.total_seconds, 1)} s in total`}
        {c.cycle_finished_at == null && " · no finish time recorded"}
      </div>
      {c.data_is_synthetic && (
        <Caption testId="cycle-synthetic">Synthetic-data cycle: it computed, but nothing durable was written.</Caption>
      )}
      <ol className="cycle-strip" aria-label="Pipeline steps of the last cycle">
        {c.steps.map((s) => (
          <StepTile key={s.index} s={s} />
        ))}
      </ol>
      <section style={{ marginTop: "var(--s-3)", fontSize: "var(--t-caption)" }} data-testid="cycle-extras" aria-label="Facts from the last snapshot">
        <div style={{ fontWeight: 600 }}>
          As of the last snapshot ({ex.snapshot_timestamp ? timeAgo(ex.snapshot_timestamp) : "no snapshot time"}), which can be older than this cycle
        </div>
        {ex.snapshot_reason && (
          <div style={{ color: theme.caution }} data-testid="cycle-extras-reason">
            Snapshot facts unavailable: {ex.snapshot_reason}
          </div>
        )}
        <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: "var(--s-4)" }}>
          <li data-testid="cycle-extra-stuck">Stuck exits: {countText(ex.paper_stuck_exits)}</li>
          <li data-testid="cycle-extra-partial">Partial exits: {countText(ex.paper_partial_exits)}</li>
          <li data-testid="cycle-extra-deadletter">
            Dead-lettered symbols: {ex.dead_letter_count == null ? `— (${ex.dead_letter_reason ?? "unknown"})` : ex.dead_letter_count}
          </li>
          <li data-testid="cycle-extra-ca">
            Corporate actions:{" "}
            {ex.paper_corporate_actions == null ? (
              "—"
            ) : (
              <Link to="/paper-broker?view=corporate-actions">recorded — open the Corporate actions tab</Link>
            )}
          </li>
        </ul>
      </section>
    </div>
  );
}

export function CycleStepsWidget() {
  const q = useApi(() => api.getLastCycle(), []);
  const data = q.data;
  if (q.error && !data) return <ErrorState message={q.error} status={q.status} onRetry={q.reload} />;
  if (!data) return <Loading lines={2} />;
  if (!data.available) {
    return (
      <div data-testid="cycle-unavailable">
        <EmptyState title="No cycle record yet" hint={data.reason} />
      </div>
    );
  }
  return (
    <div data-testid="cycle-steps-widget">
      <CycleBody c={data} />
    </div>
  );
}
