import { useMemo, useState } from "react";
import { Link } from "react-router";
import { api } from "../../api/client";
import { useApi } from "../../hooks/useApi";
import type { TodayChangeEvent, TodayChangeKind } from "../../api/types";
import { timeAgo } from "../../format";
import { theme } from "../../theme";
import { EmptyState, ErrorState, Loading } from "../ui";

/**
 * ChangeFeedWidget — "Since you last looked": `GET /today/changes` events newer than the viewer's
 * last-seen time (kept in this browser's localStorage, default now-24h).
 *
 * Honesty rules:
 * - The "new" count only counts events with a non-null `ts` after last-seen. A standing row
 *   (`ts: null`, current state such as an unapplied split) is always shown but never "new".
 * - A failed source is named with its reason; an empty feed never says "all quiet" while a
 *   source could not be read.
 * - localStorage can be missing or throw (private window, blocked storage): every access is
 *   wrapped and the widget still works for the session.
 */

export const LAST_SEEN_KEY = "stockpy:today:last-seen";
const DAY_MS = 24 * 3600 * 1000;

export function readLastSeen(now: number = Date.now()): string {
  try {
    const raw = localStorage.getItem(LAST_SEEN_KEY);
    if (raw && !Number.isNaN(new Date(raw).getTime())) return raw;
  } catch {
    // storage unavailable: fall through to the default window
  }
  return new Date(now - DAY_MS).toISOString();
}

function writeLastSeen(iso: string) {
  try {
    localStorage.setItem(LAST_SEEN_KEY, iso);
  } catch {
    // storage unavailable: the in-memory state still clears the badge this session
  }
}

type Filter = "all" | "needs" | "trades";
const FILTERS: { id: Filter; label: string }[] = [
  { id: "all", label: "All" },
  { id: "needs", label: "Needs me" },
  { id: "trades", label: "Trades" },
];

// "Trades" = events about orders and positions; rule adoptions and agentic runs are not trades.
const TRADE_KINDS: ReadonlySet<TodayChangeKind> = new Set<TodayChangeKind>([
  "partial_fill",
  "stuck_exit",
  "corporate_action",
  "corporate_action_attention",
]);

function isStanding(e: TodayChangeEvent): boolean {
  return e.ts == null || e.standing === true;
}

export function isNewEvent(e: TodayChangeEvent, lastSeenIso: string): boolean {
  if (isStanding(e) || e.ts == null) return false;
  const t = new Date(e.ts).getTime();
  const seen = new Date(lastSeenIso).getTime();
  return Number.isFinite(t) && Number.isFinite(seen) && t > seen;
}

/** Never a bare "0 need you" when the count may be incomplete: say what was found and what could
 * not be read. A null count (route fell back) is "—". */
export function attentionText(count: number | null, complete: boolean | undefined, failed: string[]): string {
  if (count == null) return "— need you (attention count unavailable)";
  if (complete === false) {
    const n = failed.length;
    return `${count} found · ${n === 0 ? "a source" : `${n} source${n === 1 ? "" : "s"}`} unreadable${n ? ` (${failed.join(", ")})` : ""}`;
  }
  return `${count} need${count === 1 ? "s" : ""} you`;
}

export function ChangeFeedWidget() {
  const [lastSeen, setLastSeen] = useState<string>(() => readLastSeen());
  // The window is fixed at mount: marking everything seen must not refetch and blank the list.
  const [since] = useState(lastSeen);
  const q = useApi(() => api.getTodayChanges(since, 50), [since]);
  const [filter, setFilter] = useState<Filter>("all");
  const data = q.data;

  const newCount = useMemo(() => (data ? data.events.filter((e) => isNewEvent(e, lastSeen)).length : 0), [data, lastSeen]);

  if (q.error && !data) return <ErrorState message={q.error} status={q.status} onRetry={q.reload} />;
  if (!data) return <Loading lines={3} />;

  const shown = data.events.filter((e) =>
    filter === "needs" ? e.severity === "attention" : filter === "trades" ? TRADE_KINDS.has(e.kind) : true
  );
  const failedSources = Object.entries(data.sources).filter(([, s]) => !s.ok);
  const failedSourceNames = failedSources.map(([n]) => n);

  return (
    <div data-testid="change-feed-widget">
      <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--s-2)", alignItems: "center", marginBottom: "var(--s-2)" }}>
        <span data-testid="change-feed-new-count" style={{ fontWeight: 700, fontSize: "var(--t-caption)" }}>
          {newCount} new (of the latest events)
        </span>
        <span data-testid="change-feed-attention-count" style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
          {attentionText(data.needs_attention_count, data.attention_complete, failedSourceNames)}
        </span>
        <button
          type="button"
          className="btn"
          data-testid="change-feed-mark-seen"
          onClick={() => {
            const now = new Date().toISOString();
            writeLastSeen(now);
            setLastSeen(now);
          }}
          style={{ marginLeft: "auto", fontSize: "var(--t-caption)" }}
        >
          Mark all seen
        </button>
      </div>

      <div role="group" aria-label="Filter changes" style={{ display: "flex", gap: "var(--s-1)", marginBottom: "var(--s-2)" }}>
        {FILTERS.map((f) => (
          <button
            key={f.id}
            type="button"
            className="btn"
            aria-pressed={filter === f.id}
            data-testid={`change-feed-filter-${f.id}`}
            onClick={() => setFilter(f.id)}
            style={{ fontSize: "var(--t-caption)", fontWeight: filter === f.id ? 700 : 400 }}
          >
            {f.label}
          </button>
        ))}
      </div>

      {(data.notes ?? []).length > 0 && (
        <div data-testid="change-feed-notes" style={{ color: theme.textMuted, fontSize: "var(--t-caption)", marginBottom: "var(--s-2)" }}>
          {(data.notes ?? []).join(" · ")}
        </div>
      )}

      {(data.truncated_info ?? 0) > 0 && (
        <div data-testid="change-feed-truncated" style={{ color: theme.textMuted, fontSize: "var(--t-caption)", marginBottom: "var(--s-2)" }}>
          {data.truncated_info} older info event{data.truncated_info === 1 ? "" : "s"} not shown.
        </div>
      )}

      {failedSources.length > 0 && (
        <div data-testid="change-feed-failed-sources" style={{ color: theme.caution, fontSize: "var(--t-caption)", marginBottom: "var(--s-2)" }}>
          Could not read: {failedSources.map(([name, s]) => `${name} (${s.reason ?? "unknown reason"})`).join("; ")}. Events from
          these sources are missing.
        </div>
      )}

      {shown.length === 0 ? (
        <div data-testid="change-feed-empty">
          <EmptyState
            title={failedSources.length > 0 ? "Nothing to show from the sources that could be read" : "Nothing new since you last looked"}
            hint={filter === "all" ? undefined : "Try the All filter."}
          />
        </div>
      ) : (
        <ul className="change-feed-list" aria-label="Changes">
          {shown.map((e, i) => {
            const standing = isStanding(e);
            const isNew = isNewEvent(e, lastSeen);
            const attention = e.severity === "attention";
            return (
              <li
                key={`${e.kind}-${e.ts ?? "standing"}-${e.symbol ?? ""}-${i}`}
                data-testid="change-feed-row"
                data-standing={standing ? "true" : "false"}
                style={{ padding: "var(--s-1-5) 0", borderBottom: `1px solid ${theme.border}`, fontSize: "var(--t-caption)", overflowWrap: "anywhere" }}
              >
                <div style={{ display: "flex", gap: "var(--s-2)", alignItems: "baseline", flexWrap: "wrap" }}>
                  <span style={{ color: attention ? theme.caution : theme.textMuted, fontWeight: 700 }}>
                    <span aria-hidden="true">{attention ? "▲" : "●"}</span> {attention ? "Needs attention" : "Info"}
                  </span>
                  {isNew && (
                    <span data-testid="change-feed-new-badge" style={{ fontWeight: 700, color: theme.accent }}>
                      new
                    </span>
                  )}
                  <span style={{ marginLeft: "auto", color: theme.textMuted }}>{standing || e.ts == null ? "standing" : timeAgo(e.ts)}</span>
                </div>
                <div style={{ fontWeight: 600 }}>
                  {e.link && e.link.startsWith("/") ? <Link to={e.link}>{e.title}</Link> : e.title}
                </div>
                {e.detail && <div style={{ color: theme.textSecondary }}>{e.detail}</div>}
                {(e.symbol || e.strategy_id) && (
                  <div style={{ color: theme.textMuted }}>{[e.symbol, e.strategy_id].filter(Boolean).join(" · ")}</div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
