import type { RuleStudiesResponse, RuleStudyQueueRow, RuleStudySlotHolder } from "../api/types";
import { fmtDateTime } from "../format";
import { theme } from "../theme";
import { Notice } from "./ui";

/**
 * The rule-study queue (GET /strategy/rule-studies `queue` / `slots`; backend
 * `pilots/rule_studies.py::queue_block`, read from `execution/rule_study_queue.py::plan`).
 *
 * Who holds the `max` study slots and why, then the queued studies in registered order with
 * their state and reasons in plain English, and any activation record (when, collection start,
 * controls in force). Read-only: the daily rule-evidence job activates a study, never this screen.
 * An unreadable queue is said so (never shown as an empty queue); an older backend with no queue
 * keys shows nothing.
 */

const STATE_LABEL: Record<string, string> = {
  queued: "Queued",
  due: "Due: the next daily run activates it",
  active: "Active: collecting (it has its own card above)",
  activation_unreadable: "Activation record unreadable: it holds a slot and collects nothing",
  activation_stale: "Activation record stale: it holds a slot and collects nothing",
  activation_orphan: "Activation record without a study definition: it holds a slot and collects nothing",
  would_activate: "Would activate (dry run)",
  activated_now: "Activated on this run",
};

const READ_WHY: Record<string, string> = {
  no_frozen_read: "its read is not frozen yet",
  read_unreadable: "its frozen read is unreadable",
  read_stale: "its frozen read is stale",
  read_not_frozen: "its read did not freeze",
};

export function queueStateLabel(state: string): string {
  return STATE_LABEL[state] ?? state;
}

function stateTone(state: string): string {
  if (state === "active" || state === "activated_now") return theme.growth;
  if (state.startsWith("activation_")) return theme.decline;
  if (state === "due" || state === "would_activate") return theme.caution;
  return theme.textSecondary;
}

/** A reason code from the backend in plain English; unknown codes pass through verbatim. */
export function queueReasonLabel(code: string): string {
  if (code === "collection_not_built") return "Its collection code is not built yet";
  if (code === "waiting_for_slot") return "Waiting for a free slot (every slot is held)";
  if (code.startsWith("control_unavailable:")) {
    // S5 takes the live multiple at activation: held while that value is unusable (e.g. 0, stops off).
    return `Held: the live setting it would take at activation is unusable (${code.slice("control_unavailable:".length)}); any usable value is taken`;
  }
  if (code.startsWith("queued_behind:")) {
    return `Behind ${code.slice("queued_behind:".length)} in the queue (studies start in registered order)`;
  }
  if (code.startsWith("waiting_for:")) {
    const rest = code.slice("waiting_for:".length);
    const m = /^([^\s(]+)\s*(?:\((.*)\))?$/.exec(rest);
    const id = m?.[1] ?? rest;
    const why = m?.[2];
    return `Waiting for ${id} to settle (its read frozen and its adoption decided)${why ? `: ${why}` : ""}`;
  }
  return code;
}

/** A slot holder's reason in plain English ("collecting (no_frozen_read)" etc.). */
export function holderWhyLabel(h: RuleStudySlotHolder): string {
  const m = /^collecting \(([^\s()]+)/.exec(h.why);
  if (m) return `Collecting: ${READ_WHY[m[1]] ?? h.why.slice("collecting ".length)}`;
  const bad = /^(activation_[a-z]+):\s*(.*)$/.exec(h.why);
  if (bad) return `${queueStateLabel(bad[1])} (${bad[2]})`;
  if (h.why === "activated") return "Activated";
  return h.why;
}

function fmtControl(v: unknown): string {
  if (v == null) return "unavailable";
  if (typeof v === "number" || typeof v === "boolean" || typeof v === "string") return String(v);
  return JSON.stringify(v);
}

function QueueRow({ r, onOpen }: { r: RuleStudyQueueRow; onOpen?: (id: string) => void }) {
  const reasons = r.reasons?.length ? r.reasons : r.reason ? [r.reason] : [];
  const controls = r.controls_in_force ? Object.entries(r.controls_in_force) : [];
  return (
    <li
      data-testid={`queue-row-${r.study_id}`}
      style={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 220px), 1fr))",
        gap: "var(--s-2)",
        padding: "var(--s-2) 0",
        borderTop: `1px solid ${theme.border}`,
        minWidth: 0,
      }}
    >
      <div style={{ minWidth: 0 }}>
        <div style={{ color: theme.textPrimary }}>
          <span style={{ color: theme.textMuted }}>{r.position}. </span>
          {r.title}
        </div>
        <div style={{ fontSize: "var(--t-footnote)", color: theme.textMuted, fontFamily: "monospace", overflowWrap: "anywhere" }}>
          {r.doc_path}
        </div>
        {r.waits_for?.length > 0 && (
          <div style={{ fontSize: "var(--t-footnote)", color: theme.textMuted }}>Waits for: {r.waits_for.join(", ")}</div>
        )}
        {onOpen && (
          <button
            type="button"
            onClick={() => onOpen(r.study_id)}
            data-testid={`queue-open-${r.study_id}`}
            style={{
              marginTop: "var(--s-1)",
              padding: 0,
              border: "none",
              background: "none",
              color: theme.accent,
              cursor: "pointer",
              fontSize: "var(--t-caption)",
              textDecoration: "underline",
            }}
          >
            {r.state === "active" ? "Open study" : "View arms"}
          </button>
        )}
      </div>
      <div style={{ minWidth: 0 }}>
        <span style={{ color: stateTone(r.state) }} data-testid={`queue-state-${r.study_id}`}>
          {queueStateLabel(r.state)}
        </span>
        {reasons.length > 0 && (
          <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: "var(--s-4)", fontSize: "var(--t-caption)", color: theme.textSecondary }}>
            {reasons.map((c) => (
              <li key={c} data-testid={`queue-reason-${r.study_id}`} style={{ overflowWrap: "anywhere" }}>
                {queueReasonLabel(c)}
              </li>
            ))}
          </ul>
        )}
      </div>
      <div style={{ fontSize: "var(--t-caption)", minWidth: 0 }}>
        {r.activated_at ? (
          <div data-testid={`queue-activation-${r.study_id}`}>
            <div>Activated {fmtDateTime(r.activated_at)}</div>
            <div>Collection starts {r.start_date ?? "unavailable"}</div>
            {controls.length > 0 && (
              <div style={{ color: theme.textMuted, marginTop: 2, overflowWrap: "anywhere" }}>
                Controls in force:{" "}
                {controls.map(([k, v]) => (
                  <span key={k} style={{ fontFamily: "monospace", marginRight: 6 }}>
                    {k}={fmtControl(v)}
                  </span>
                ))}
              </div>
            )}
          </div>
        ) : (
          <span style={{ color: theme.textMuted }}>Not activated</span>
        )}
      </div>
    </li>
  );
}

/** `onOpen` (optional): open a study's detail -- its card when active, else the read-only queued view. */
export function RuleStudyQueuePanel({
  data,
  onOpen,
}: {
  data: RuleStudiesResponse | null | undefined;
  onOpen?: (id: string) => void;
}) {
  if (!data || (!("queue" in data) && !("slots" in data) && !("queue_error" in data))) return null; // older backend
  const queue = data.queue;
  const slots = data.slots;
  return (
    <section
      data-testid="rule-study-queue"
      aria-labelledby="rule-study-queue-heading"
      style={{ border: `1px solid ${theme.border}`, borderRadius: 8, padding: "var(--s-3)", background: theme.surface, minWidth: 0 }}
    >
      <h3 id="rule-study-queue-heading" style={{ fontSize: "var(--t-body)", margin: "0 0 var(--s-1)", color: theme.textPrimary }}>
        Queue
      </h3>
      <p style={{ margin: "0 0 var(--s-2)", color: theme.textSecondary, fontSize: "var(--t-caption)", maxWidth: "75ch" }}>
        Registered studies wait here until a slot frees. A study frees its slot when its read is frozen; the next study
        in registered order then starts on the daily rule-evidence run, once its collection code exists. Nothing here is
        started from this screen.
      </p>
      {queue == null || slots == null ? (
        <Notice variant="warn" data-testid="rule-study-queue-unavailable">
          The queue could not be read: {data.queue_error ?? "no reason given"}
        </Notice>
      ) : (
        <>
          <div data-testid="rule-study-slots" style={{ marginBottom: "var(--s-2)", fontSize: "var(--t-caption)" }}>
            <strong style={{ color: theme.textPrimary }}>
              Slots: {slots.held} of {slots.max ?? "unavailable"} held
            </strong>
            {slots.over_cap && (
              <span style={{ color: theme.decline }} data-testid="rule-study-slots-over-cap">
                {" "}· more holders than slots: nothing activates until one settles (RUNBOOK 3.27)
              </span>
            )}
            {slots.holders.length > 0 ? (
              <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: "var(--s-4)", color: theme.textSecondary }}>
                {slots.holders.map((h) => (
                  <li key={h.study_id} data-testid={`slot-holder-${h.study_id}`}>
                    <span style={{ fontFamily: "monospace", color: theme.textPrimary }}>{h.study_id}</span>: {holderWhyLabel(h)}
                  </li>
                ))}
              </ul>
            ) : (
              <div style={{ color: theme.textMuted }}>No study holds a slot.</div>
            )}
          </div>
          {queue.length === 0 ? (
            <div className="empty">No study is queued.</div>
          ) : (
            <ol data-testid="rule-study-queue-table" aria-label="Queued studies in registered order" style={{ listStyle: "none", margin: 0, padding: 0 }}>
              {queue.map((r) => (
                <QueueRow key={r.study_id} r={r} onOpen={onOpen} />
              ))}
            </ol>
          )}
        </>
      )}
    </section>
  );
}
