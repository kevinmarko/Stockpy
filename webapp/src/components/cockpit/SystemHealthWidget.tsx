import { Link } from "react-router";
import { Loading } from "../ui";
import { isSourceLive, type CockpitData } from "../../hooks/useCockpitData";
import { fmtAge, timeAgo } from "../../format";
import { theme } from "../../theme";
import { Caption, StateDot, makeCockpitWidget, sourceUnavailableReason, type CheckState } from "./shared";

/**
 * SystemHealthWidget — "is the machine running, and can I trust what it
 * says?" in one card: daemon liveness and last run (`/automation/status`),
 * kill switch, heartbeat, the daemon queue mode and the execution queue's age
 * (`/agentic/status`).
 *
 * Honesty rules (CONSTRAINT #4, plan revision 6):
 *  - an input we could not read is UNKNOWN (grey "?"), never green;
 *  - `queue.generated_at === null` means there is no queue file to judge, so
 *    the queue is unknown, not healthy;
 *  - a null heartbeat in daemon mode is expected (`heartbeat_note`), so it is
 *    "not applicable", not "down";
 *  - an absent `daemon_queue_mode` (older backend) is unknown, never a default;
 *  - the explicit "Systems healthy" appears only when every input is known and
 *    healthy. Any unknown input turns it into "Partially unknown", naming them.
 *
 * Staleness thresholds are not invented here: the queue's `stale` flag is the
 * backend's own, and the heartbeat uses the same 120 s threshold
 * observabilityAttention.ts applies.
 */

export interface HealthCheck {
  id: "daemon" | "last_run" | "kill_switch" | "heartbeat" | "queue_mode" | "queue";
  label: string;
  state: CheckState;
  value: string;
  detail?: string;
}

const HEARTBEAT_STALE_SECONDS = 120; // same threshold as observabilityAttention.ts

export function deriveHealthChecks(data: CockpitData): HealthCheck[] {
  const autoLive = isSourceLive(data.automation);
  const auto = autoLive ? data.automation.data : null;
  const autoWhy = autoLive ? "" : sourceUnavailableReason(data.automation);
  const agLive = isSourceLive(data.agentic);
  const ag = agLive ? data.agentic.data : null;
  const agWhy = agLive ? "" : sourceUnavailableReason(data.agentic);

  const checks: HealthCheck[] = [];

  // Daemon liveness.
  if (!auto) {
    checks.push({ id: "daemon", label: "Daemon", state: "unknown", value: `unknown — ${autoWhy}` });
  } else if (auto.daemon.alive) {
    const run = auto.daemon.is_running;
    checks.push({
      id: "daemon",
      label: "Daemon",
      state: "ok",
      value: run === true ? "Alive · running a cycle" : run === false ? "Alive · idle" : "Alive",
      detail: run == null ? "run state not reported" : undefined,
    });
  } else {
    const d = auto.daemon;
    checks.push({
      id: "daemon",
      label: "Daemon",
      state: "bad",
      value: "Not reachable",
      detail:
        d.source === "none"
          ? "no signal from the Control API or daemon.json"
          : d.source === "daemon_json"
            ? d.pid_alive === false
              ? "stopped — process not running"
              : d.pid_alive === true
                ? "process alive, API not responding"
                : "last known state only"
            : undefined,
    });
  }

  // Last run.
  if (!auto) {
    checks.push({ id: "last_run", label: "Last run", state: "unknown", value: `unknown — ${autoWhy}` });
  } else if (auto.last_run) {
    const r = auto.last_run;
    const when = timeAgo(r.finished_at ?? r.started_at);
    if (r.state === "failed") {
      checks.push({
        id: "last_run",
        label: "Last run",
        state: "bad",
        value: `Failed ${when}`,
        detail: r.error ?? undefined,
      });
    } else if (r.state === "interrupted") {
      // Defensive: last_run comes from the daemon's in-memory ring, which
      // never holds "interrupted" (only the durable pipeline_runs table
      // does). Kept so a widened RunRecord.state never renders "Succeeded".
      checks.push({
        id: "last_run",
        label: "Last run",
        state: "bad",
        value: `Interrupted ${when}`,
        detail: r.error ?? "The daemon stopped before this run finished.",
      });
    } else if (r.state === "running" || r.state === "queued") {
      checks.push({ id: "last_run", label: "Last run", state: "ok", value: `${r.state === "running" ? "Running" : "Queued"} since ${timeAgo(r.started_at)}` });
    } else {
      checks.push({ id: "last_run", label: "Last run", state: "ok", value: `Succeeded ${when}`, detail: r.reason || undefined });
    }
  } else if (auto.pipeline.snapshot_age_seconds != null) {
    // last_run_source === "state_snapshot": the daemon has not run a cycle
    // this process lifetime. The snapshot age is shown, but it is NOT
    // evidence the pipeline is healthy now (it can be days old), so this row
    // is unknown and withholds "Systems healthy" until a run is recorded.
    checks.push({
      id: "last_run",
      label: "Last run",
      state: "unknown",
      value: `No run this daemon session · state snapshot ${fmtAge(auto.pipeline.snapshot_age_seconds)}`,
    });
  } else {
    checks.push({
      id: "last_run",
      label: "Last run",
      state: "unknown",
      value: "unknown — no run recorded and no state snapshot",
    });
  }

  // Kill switch: /automation/status first, /agentic/status as the fallback
  // (both read the same kill-switch file).
  const ks = auto?.kill_switch ?? ag?.kill_switch ?? null;
  if (!ks) {
    checks.push({ id: "kill_switch", label: "Kill switch", state: "unknown", value: `unknown — ${autoWhy || agWhy}` });
  } else if (ks.active) {
    checks.push({ id: "kill_switch", label: "Kill switch", state: "bad", value: "ACTIVE", detail: ks.reason ?? "no reason recorded" });
  } else {
    checks.push({ id: "kill_switch", label: "Kill switch", state: "ok", value: "Off" });
  }

  // Heartbeat.
  if (!auto) {
    checks.push({ id: "heartbeat", label: "Heartbeat", state: "unknown", value: `unknown — ${autoWhy}` });
  } else if (auto.pipeline.heartbeat_age_seconds == null) {
    checks.push({
      id: "heartbeat",
      label: "Heartbeat",
      state: "na",
      value: "Not applicable — see note",
      detail: auto.pipeline.heartbeat_note,
    });
  } else if (auto.pipeline.heartbeat_age_seconds > HEARTBEAT_STALE_SECONDS) {
    checks.push({ id: "heartbeat", label: "Heartbeat", state: "bad", value: `Stale · ${fmtAge(auto.pipeline.heartbeat_age_seconds)}` });
  } else {
    checks.push({ id: "heartbeat", label: "Heartbeat", state: "ok", value: fmtAge(auto.pipeline.heartbeat_age_seconds) });
  }

  // Daemon queue mode (off | shadow | primary).
  if (!ag) {
    checks.push({ id: "queue_mode", label: "Queue mode", state: "unknown", value: `unknown — ${agWhy}` });
  } else if (ag.daemon_queue_mode == null) {
    checks.push({ id: "queue_mode", label: "Queue mode", state: "unknown", value: "unknown — the backend did not report it" });
  } else if (ag.daemon_queue_mode === "off") {
    // A valid setting, not a fault -- but nothing writes the execution queue,
    // so it is not evidence of a working agentic path either: "na", never ok.
    checks.push({
      id: "queue_mode",
      label: "Queue mode",
      state: "na",
      value: "off",
      detail: "nothing writes the execution queue in this mode (as this API process reads it)",
    });
  } else {
    checks.push({
      id: "queue_mode",
      label: "Queue mode",
      state: "ok",
      value: ag.daemon_queue_mode,
      detail: "as this API process reads it; a running daemon may hold a different value until it re-reads its flags",
    });
  }

  // Execution queue age / staleness.
  if (!ag) {
    checks.push({ id: "queue", label: "Execution queue", state: "unknown", value: `unknown — ${agWhy}` });
  } else if (ag.queue.generated_at == null) {
    checks.push({ id: "queue", label: "Execution queue", state: "unknown", value: "unknown — no queue file (generated_at missing)" });
  } else if (ag.queue.stale) {
    checks.push({
      id: "queue",
      label: "Execution queue",
      state: "bad",
      value: `Stale · generated ${timeAgo(ag.queue.generated_at)}`,
      detail: `${ag.queue.n_intents} intents · mode ${ag.queue.mode}`,
    });
  } else {
    checks.push({
      id: "queue",
      label: "Execution queue",
      state: "ok",
      value: `Fresh · generated ${timeAgo(ag.queue.generated_at)}`,
      detail: `${ag.queue.n_intents} intents · mode ${ag.queue.mode}`,
    });
  }

  return checks;
}

export type HealthVerdict =
  | { kind: "issues"; bad: HealthCheck[]; unknown: HealthCheck[] }
  | { kind: "partial"; unknown: HealthCheck[] }
  | { kind: "clear" };

export function healthVerdict(checks: HealthCheck[]): HealthVerdict {
  const bad = checks.filter((c) => c.state === "bad");
  const unknown = checks.filter((c) => c.state === "unknown");
  if (bad.length > 0) return { kind: "issues", bad, unknown };
  if (unknown.length > 0) return { kind: "partial", unknown };
  return { kind: "clear" };
}

function SystemHealthInner({ data }: { data: CockpitData }) {
  const firstLoad =
    data.automation.loading && data.automation.data == null && data.agentic.loading && data.agentic.data == null;
  if (firstLoad) return <Loading lines={2} />;

  const checks = deriveHealthChecks(data);
  const verdict = healthVerdict(checks);

  const headline =
    verdict.kind === "clear" ? (
      <span style={{ color: theme.growth }}>Systems healthy</span>
    ) : verdict.kind === "partial" ? (
      <span style={{ color: theme.caution }}>Partially unknown</span>
    ) : (
      <span style={{ color: theme.decline }}>
        {verdict.bad.length} issue{verdict.bad.length === 1 ? "" : "s"}
      </span>
    );

  return (
    <div data-testid="system-health-widget">
      <div style={{ fontWeight: 800, fontSize: "var(--t-subhead)" }} data-testid="system-health-verdict">
        {headline}
      </div>
      {verdict.kind !== "clear" && verdict.unknown.length > 0 && (
        <Caption testId="system-health-unknown">
          Unknown: {verdict.unknown.map((c) => c.label).join(", ")}
        </Caption>
      )}
      {verdict.kind === "clear" && (
        <Caption>Every input below was read live and is healthy.</Caption>
      )}
      <div className="list" style={{ marginTop: "var(--s-2)" }}>
        {checks.map((c) => (
          <div
            key={c.id}
            className="row"
            style={{ padding: "var(--s-1-5) 0", alignItems: "flex-start", gap: "var(--s-2)" }}
            data-testid={`health-${c.id}`}
            data-state={c.state}
          >
            <div style={{ display: "flex", gap: "var(--s-1-5)", alignItems: "baseline", minWidth: 0 }}>
              <StateDot state={c.state} />
              <span style={{ fontWeight: 600, fontSize: "var(--t-caption)", whiteSpace: "nowrap" }}>{c.label}</span>
            </div>
            <div style={{ textAlign: "right", minWidth: 0 }}>
              <div style={{ fontSize: "var(--t-caption)", overflowWrap: "anywhere" }}>{c.value}</div>
              {c.detail && (
                <div style={{ fontSize: "var(--t-micro)", color: theme.textMuted, overflowWrap: "anywhere" }}>{c.detail}</div>
              )}
            </div>
          </div>
        ))}
      </div>
      <Caption>
        Details: <Link to="/pipeline">Pipeline</Link> · <Link to="/agentic">Agent</Link>
      </Caption>
    </div>
  );
}

export const SystemHealthWidget = makeCockpitWidget(SystemHealthInner, ["automation", "agentic"], "SystemHealthWidget");
