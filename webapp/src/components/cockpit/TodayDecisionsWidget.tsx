import { Link } from "react-router";
import { Loading, Tile } from "../ui";
import {
  COCKPIT_DECISIONS_LIMIT,
  isSourceLive,
  type CockpitData,
} from "../../hooks/useCockpitData";
import type { DecisionEntry } from "../../api/types";
import { timeAgo } from "../../format";
import { theme } from "../../theme";
import { Caption, makeCockpitWidget, sourceUnavailableReason, utcDay, utcDayOf } from "./shared";

/**
 * TodayDecisionsWidget — today's operator decisions from the decision journal
 * (`GET /decisions`), grouped by the journal's REAL `action_taken` values
 * (`acted | passed | modified`, shared/decision_log.py), plus the current
 * execution queue's intent counts (`/agentic/status`).
 *
 * Plan revision 7: no invented "new / vetoed / placed" buckets — the
 * decision journal has no such field, and /agentic/status only carries
 * `n_intents` / `n_placeable`. The day boundary is UTC and labelled so,
 * matching shared/agentic_approvals.py's "today".
 */

const KNOWN_ACTIONS = ["acted", "modified", "passed"] as const;
type KnownAction = (typeof KNOWN_ACTIONS)[number];

export interface TodayDecisionSummary {
  today: DecisionEntry[];
  counts: Record<KnownAction, number>;
  /** Today's rows whose action_taken is null or not one of the three. */
  other: number;
  /** Rows (any day) with no parseable timestamp — cannot be placed on a day. */
  undated: number;
  /** The fetch hit its row limit and the oldest row returned is still from
   * today, so there may be more decisions today than shown. */
  mayBeTruncated: boolean;
}

export function summarizeTodayDecisions(rows: DecisionEntry[], now: Date): TodayDecisionSummary {
  const day = utcDay(now);
  const today: DecisionEntry[] = [];
  let undated = 0;
  for (const r of rows) {
    const d = utcDayOf(r.timestamp);
    if (d == null) undated++;
    else if (d === day) today.push(r);
  }
  const counts: Record<KnownAction, number> = { acted: 0, modified: 0, passed: 0 };
  let other = 0;
  for (const r of today) {
    if (r.action_taken && (KNOWN_ACTIONS as readonly string[]).includes(r.action_taken)) {
      counts[r.action_taken as KnownAction]++;
    } else {
      other++;
    }
  }
  const last = rows[rows.length - 1];
  const mayBeTruncated = rows.length >= COCKPIT_DECISIONS_LIMIT && utcDayOf(last?.timestamp) === day;
  return { today, counts, other, undated, mayBeTruncated };
}

function utcTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toISOString().slice(11, 16);
}

function TodayDecisionsInner({ data }: { data: CockpitData }) {
  const dec = data.decisions;
  const ag = data.agentic;
  const decLive = isSourceLive(dec);
  const nowDate = new Date();

  let decisionsBlock;
  if (!decLive && dec.loading && dec.data == null) {
    decisionsBlock = <Loading lines={1} />;
  } else if (!decLive || dec.data == null) {
    decisionsBlock = (
      <div data-testid="today-decisions-unavailable" style={{ color: theme.caution, fontSize: "var(--t-caption)" }}>
        Decisions unavailable — {sourceUnavailableReason(dec)}
      </div>
    );
  } else {
    const s = summarizeTodayDecisions(dec.data, nowDate);
    decisionsBlock = (
      <>
        <div className="tiles" style={{ gridTemplateColumns: "repeat(3, 1fr)" }}>
          <Tile label="Acted" value={s.counts.acted} />
          <Tile label="Modified" value={s.counts.modified} />
          <Tile label="Passed" value={s.counts.passed} />
        </div>
        {s.other > 0 && (
          <Caption testId="today-decisions-other">
            {s.other} decision{s.other === 1 ? "" : "s"} with an unrecorded action
          </Caption>
        )}
        {s.today.length === 0 ? (
          <div data-testid="today-decisions-empty" style={{ marginTop: "var(--s-2)", color: theme.textMuted, fontSize: "var(--t-caption)" }}>
            No decisions logged today (UTC).
          </div>
        ) : (
          <div className="list" style={{ marginTop: "var(--s-2)" }} data-testid="today-decisions-list">
            {s.today.slice(0, 6).map((r, i) => (
              <div key={`${r.timestamp}-${r.symbol}-${i}`} className="row" style={{ padding: "var(--s-1-5) 0", gap: "var(--s-2)" }}>
                <span style={{ display: "flex", gap: "var(--s-2)", alignItems: "baseline", minWidth: 0 }}>
                  <span className="num" style={{ color: theme.textMuted, fontSize: "var(--t-micro)" }}>{utcTime(r.timestamp)}</span>
                  {r.symbol ? (
                    <Link to={`/symbol/${r.symbol}`} style={{ fontWeight: 700 }}>{r.symbol}</Link>
                  ) : (
                    <span style={{ color: theme.textMuted }}>no symbol</span>
                  )}
                  <span style={{ color: theme.textSecondary, fontSize: "var(--t-caption)" }}>{r.signal_action ?? "—"}</span>
                </span>
                <span style={{ fontSize: "var(--t-caption)", fontWeight: 600 }}>{r.action_taken ?? "unrecorded"}</span>
              </div>
            ))}
          </div>
        )}
        {s.today.length > 6 && <Caption>+{s.today.length - 6} more today</Caption>}
        {s.mayBeTruncated && (
          <Caption testId="today-decisions-truncated">
            Only the latest {COCKPIT_DECISIONS_LIMIT} decisions were read — there may be more today.
          </Caption>
        )}
        {s.undated > 0 && (
          <Caption>
            {s.undated} journal row{s.undated === 1 ? " has" : "s have"} no timestamp and can't be placed on a day.
          </Caption>
        )}
      </>
    );
  }

  let queueBlock;
  const agData = isSourceLive(ag) ? ag.data : null;
  if (!agData) {
    queueBlock = ag.loading && ag.data == null ? null : (
      <span data-testid="today-queue-unavailable">Queue unknown — {sourceUnavailableReason(ag)}</span>
    );
  } else if (agData.queue.generated_at == null) {
    queueBlock = <span data-testid="today-queue-unavailable">Queue unknown — no queue file (generated_at missing)</span>;
  } else {
    const q = agData.queue;
    const notToday = utcDayOf(q.generated_at) !== utcDay(nowDate);
    queueBlock = (
      <span data-testid="today-queue">
        Queue: <strong>{q.n_intents}</strong> intent{q.n_intents === 1 ? "" : "s"}, <strong>{q.n_placeable}</strong> placeable ·
        generated {timeAgo(q.generated_at)}
        {notToday ? " (not today, UTC)" : ""}
        {q.stale ? " · stale" : ""}
      </span>
    );
  }

  return (
    <div data-testid="today-decisions-widget">
      <div style={{ fontSize: "var(--t-micro)", color: theme.textMuted, marginBottom: "var(--s-2)", textTransform: "uppercase", letterSpacing: "0.04em" }}>
        Today (UTC)
      </div>
      {decisionsBlock}
      {queueBlock && (
        <div style={{ marginTop: "var(--s-3)", paddingTop: "var(--s-2)", borderTop: `1px solid ${theme.border}`, fontSize: "var(--t-caption)" }}>
          {queueBlock}
          <div style={{ color: theme.textMuted, fontSize: "var(--t-micro)", marginTop: "var(--s-0-5)" }}>
            Vetoed and placed counts live on the <Link to="/agentic">Agent</Link> screen's queue.
          </div>
        </div>
      )}
    </div>
  );
}

export const TodayDecisionsWidget = makeCockpitWidget(TodayDecisionsInner, ["decisions", "agentic"], "TodayDecisionsWidget");
