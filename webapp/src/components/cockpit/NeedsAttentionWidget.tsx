import { Link } from "react-router";
import { Loading } from "../ui";
import { deriveAttentionItems } from "../../observabilityAttention";
import {
  COCKPIT_SOURCE_LABELS,
  isSourceLive,
  type CockpitData,
  type CockpitSource,
} from "../../hooks/useCockpitData";
import { timeAgo } from "../../format";
import { theme } from "../../theme";
import { Caption, StateDot, makeCockpitWidget, sourceUnavailableReason } from "./shared";

/**
 * NeedsAttentionWidget — the actual list of things waiting on the operator,
 * each linking to the screen that resolves it. It supersedes the old
 * count-only Dashboard banner.
 *
 * Sources and what each contributes:
 *  - /observability/summary → `deriveAttentionItems` (the exact function
 *    Mission Control uses, so the two screens never disagree);
 *  - /automation/status → daemon not reachable, kill switch active, last
 *    pipeline run failed;
 *  - /agentic/status → stale execution queue;
 *  - /agentic/approvals → approvals waiting on the phone (`n_pending`),
 *    unconfirmed ones (`n_unconfirmed`), burn-in safety failures, a failed or
 *    stalled agentic cycle.
 *
 * "Nothing needs you right now" is said only when every source loaded live.
 * When a source failed, the widget names what is unknown instead — an empty
 * list from a partial read is not an all-clear (CONSTRAINT #4).
 */

export interface CockpitAttentionItem {
  id: string;
  severity: "critical" | "warning";
  label: string;
  to: string;
}

export interface CockpitAttention {
  items: CockpitAttentionItem[];
  /** Plain-words list of what could not be checked. */
  unknown: string[];
}

const ATTENTION_SOURCES: readonly CockpitSource[] = ["automation", "agentic", "approvals", "observability"];

function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

export function deriveCockpitAttention(data: CockpitData): CockpitAttention {
  const items: CockpitAttentionItem[] = [];
  const unknown: string[] = [];

  for (const s of ATTENTION_SOURCES) {
    if (!isSourceLive(data[s])) {
      unknown.push(`${COCKPIT_SOURCE_LABELS[s]}: ${sourceUnavailableReason(data[s])}`);
    }
  }

  const obs = isSourceLive(data.observability) ? data.observability.data : null;
  if (obs) {
    for (const a of deriveAttentionItems(obs)) {
      items.push({ id: `obs-${a.id}`, severity: a.severity, label: a.label, to: "/observability" });
    }
  }

  const auto = isSourceLive(data.automation) ? data.automation.data : null;
  const ag = isSourceLive(data.agentic) ? data.agentic.data : null;
  if (auto) {
    if (!auto.daemon.alive) {
      items.push({ id: "daemon-down", severity: "critical", label: "Orchestrator daemon is not reachable", to: "/pipeline" });
    }
    if (auto.last_run?.state === "failed") {
      items.push({
        id: "last-run-failed",
        severity: "warning",
        label: `Last pipeline run failed ${timeAgo(auto.last_run.finished_at ?? auto.last_run.started_at)}`,
        to: "/pipeline",
      });
    }
  }
  const ks = auto?.kill_switch ?? ag?.kill_switch ?? null;
  if (ks?.active) {
    items.push({
      id: "kill-switch",
      severity: "critical",
      label: `Kill switch is active${ks.reason ? ` — ${ks.reason}` : ""}`,
      to: "/pipeline",
    });
  }

  if (ag) {
    if (ag.queue.generated_at == null) {
      unknown.push("execution queue state: no queue file (generated_at missing)");
    } else if (ag.queue.stale) {
      items.push({
        id: "queue-stale",
        severity: "warning",
        label: `Execution queue is stale (generated ${timeAgo(ag.queue.generated_at)})`,
        to: "/agentic",
      });
    }
  }

  const ap = isSourceLive(data.approvals) ? data.approvals.data : null;
  if (ap) {
    if (ap.n_pending > 0) {
      items.push({
        id: "approvals-pending",
        severity: "critical",
        label: `${plural(ap.n_pending, "trade approval")} waiting on your phone`,
        to: "/agentic",
      });
    }
    if (ap.n_unconfirmed > 0) {
      items.push({
        id: "approvals-unconfirmed",
        severity: "warning",
        label: `${plural(ap.n_unconfirmed, "approval")} unconfirmed since an earlier day (probably expired)`,
        to: "/agentic",
      });
    }
    const failures = ap.burnin?.safety_failures ?? [];
    if (failures.length > 0) {
      items.push({
        id: "burnin-safety",
        severity: "critical",
        label: `Burn-in safety check failed: ${failures.join(", ")}`,
        to: "/agentic",
      });
    }
    const cyc = ap.last_cycle;
    if (cyc?.status === "failed") {
      items.push({
        id: "cycle-failed",
        severity: "warning",
        label: `Last agentic cycle failed${cyc.failed_stage ? ` at ${cyc.failed_stage}` : ""}`,
        to: "/agentic",
      });
    } else if (cyc?.stalled) {
      items.push({ id: "cycle-stalled", severity: "warning", label: "Last agentic cycle looks stalled", to: "/agentic" });
    }
  }

  items.sort((a, b) => (a.severity === b.severity ? 0 : a.severity === "critical" ? -1 : 1));
  return { items, unknown };
}

function NeedsAttentionInner({ data }: { data: CockpitData }) {
  const firstLoad = ATTENTION_SOURCES.every((s) => data[s].loading && data[s].data == null);
  if (firstLoad) return <Loading lines={2} />;

  const { items, unknown } = deriveCockpitAttention(data);

  return (
    <div data-testid="needs-attention-widget">
      {items.length === 0 && unknown.length === 0 && (
        <div style={{ fontWeight: 700, color: theme.growth }} data-testid="needs-attention-clear">
          Nothing needs you right now
        </div>
      )}
      {items.length === 0 && unknown.length > 0 && (
        <div style={{ fontWeight: 700, color: theme.caution }} data-testid="needs-attention-partial">
          Nothing flagged in what loaded — but some inputs are unknown
        </div>
      )}
      {items.length > 0 && (
        <div className="list">
          {items.map((it) => (
            <Link
              key={it.id}
              to={it.to}
              className="row"
              style={{ padding: "var(--s-2) 0", gap: "var(--s-2)", textDecoration: "none", color: "inherit" }}
              data-testid={`attention-item-${it.id}`}
              data-severity={it.severity}
            >
              <span style={{ display: "flex", gap: "var(--s-1-5)", alignItems: "baseline", minWidth: 0 }}>
                <StateDot state="bad" />
                <span
                  style={{
                    fontSize: "var(--t-caption)",
                    fontWeight: it.severity === "critical" ? 700 : 500,
                    color: it.severity === "critical" ? theme.decline : theme.textPrimary,
                    overflowWrap: "anywhere",
                  }}
                >
                  {it.label}
                </span>
              </span>
              <span aria-hidden style={{ color: theme.accent, flexShrink: 0 }}>→</span>
            </Link>
          ))}
        </div>
      )}
      {unknown.length > 0 && (
        <Caption testId="needs-attention-unknown">
          Unknown:
          <ul style={{ margin: "var(--s-1) 0 0", paddingLeft: "var(--s-4)" }}>
            {unknown.map((u) => (
              <li key={u} style={{ overflowWrap: "anywhere" }}>{u}</li>
            ))}
          </ul>
        </Caption>
      )}
    </div>
  );
}

export const NeedsAttentionWidget = makeCockpitWidget(NeedsAttentionInner, ATTENTION_SOURCES, "NeedsAttentionWidget");
