import { useState } from "react";
import { api } from "../api/client";
import type { PilotTrade } from "../api/types";
import { useMutation } from "../hooks/useMutation";
import { fmtDateTime } from "../format";
import { theme } from "../theme";
import { Button } from "./ui";
import { Caption } from "./cockpit/shared";

const SIDE_STYLE: Record<string, string> = {
  ENTER: "badge-good",
  EXIT: "badge-bad",
  REWEIGHT: "badge-neutral",
};

/** Largest trail the route serves (`limit` le=500 in api/pilots_api.py). */
const FULL_TRAIL_LIMIT = 500;

/**
 * PilotTradeTrail — the Pilot's model-portfolio change trail: ENTER / EXIT /
 * REWEIGHT events diffed between consecutive daily snapshots over the last
 * 30 days (`pilots/scoring.py::pilot_trades`). These are changes to what the
 * Pilot would hold, not orders anyone placed.
 *
 * Starts from GET /pilots/{id}'s `recent_trades` (the newest few, no extra
 * request) and loads the whole trail from GET /pilots/{id}/trades on demand.
 * Both lists come from the backend most-recent-LAST; they render newest first.
 * An empty list is "no change recorded", never a fabricated row.
 */
export function PilotTradeTrail({
  pilotId,
  recent,
  reason,
  tradesReason,
}: {
  pilotId: string;
  recent: PilotTrade[];
  /** `GET /pilots/{id}`'s `reason` (no snapshot) — shown instead of "No trades yet". */
  reason?: string | null;
  /**
   * `GET /pilots/{id}`'s `recent_trades_reason`: why the trail is empty or partial
   * (thin, partly unreadable or unreadable history). `null` means two or more
   * snapshots were read, so an empty trail really is "no changes"; `undefined`
   * (a backend older than the field) keeps the hedged "maybe unreadable" copy.
   */
  tradesReason?: string | null;
}) {
  const [full, setFull] = useState<PilotTrade[] | null>(null);
  const load = useMutation((id: string) => api.getPilotTrades(id, FULL_TRAIL_LIMIT));

  const shown = [...(full ?? recent)].reverse();

  async function loadFull() {
    const r = await load.run(pilotId);
    if (r) setFull(r);
  }

  return (
    <section className="card card-pad" style={{ marginBottom: "var(--s-4)" }} data-testid="pilot-trade-trail">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", flexWrap: "wrap", gap: "var(--s-2)" }}>
        <h2 style={{ fontSize: "var(--t-input)", margin: 0 }}>Trade trail</h2>
        {full == null && recent.length > 0 && (
          <Button variant="neutral" onClick={loadFull} pending={load.pending} data-testid="pilot-trade-trail-load">
            Show full 30-day trail
          </Button>
        )}
      </div>
      <p style={{ color: theme.textMuted, fontSize: "var(--t-footnote)", margin: "var(--s-1) 0 var(--s-2)", lineHeight: 1.5 }}>
        Changes to this Pilot's model holdings between daily snapshots — what it would buy, sell or resize. Not orders
        placed.
      </p>
      {load.error && (
        <p style={{ color: theme.decline, fontSize: "var(--t-caption)" }} data-testid="pilot-trade-trail-error">
          Couldn't load the full trail: {load.error}
        </p>
      )}
      {shown.length === 0 ? (
        <div className="empty" style={{ padding: "var(--s-5)" }} data-testid="pilot-trade-trail-empty">
          {reason ? (
            reason
          ) : tradesReason ? (
            <span data-testid="pilot-trade-trail-reason">{tradesReason}</span>
          ) : tradesReason === null ? (
            // null = two or more snapshots were read, so [] really is "no change".
            <>No changes in the last 30 days: this Pilot's holdings were the same in every daily snapshot compared.</>
          ) : (
            // undefined = a backend older than recent_trades_reason: it can't
            // say which of these it is, so neither can we.
            <>
              No changes found — either holdings haven't changed, fewer than two snapshots exist, or the history could
              not be read. The trail compares consecutive daily snapshots from the last 30 days.
            </>
          )}
        </div>
      ) : (
        <>
          <div className="list">
            {shown.map((t, i) => (
              <div className="row" key={`${t.date}-${t.symbol}-${t.side}-${i}`} data-testid="pilot-trade-row">
                <div className="row-main">
                  <span className="row-title">
                    <span
                      className={`badge ${SIDE_STYLE[t.side] ?? "badge-neutral"}`}
                      style={{ marginRight: 6, padding: "2px 7px" }}
                    >
                      {t.side}
                    </span>
                    {t.symbol}
                  </span>
                  <span className="row-sub">{fmtDateTime(t.date)}</span>
                </div>
                <div className="row-end">
                  {t.weight_delta == null || !Number.isFinite(t.weight_delta) ? (
                    <div className="num" style={{ color: theme.textMuted }}>
                      —
                    </div>
                  ) : (
                    <div className="num" style={{ color: t.weight_delta >= 0 ? theme.growth : theme.decline }}>
                      {t.weight_delta >= 0 ? "+" : ""}
                      {(t.weight_delta * 100).toFixed(1)}% weight
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>
          <Caption testId="pilot-trade-trail-count">
            {full == null
              ? `Newest ${shown.length} change${shown.length === 1 ? "" : "s"}.`
              : shown.length >= FULL_TRAIL_LIMIT
                ? `Newest ${shown.length} changes — the trail is capped at ${FULL_TRAIL_LIMIT}, so older changes may be missing.`
                : `All ${shown.length} change${shown.length === 1 ? "" : "s"} in the 30-day window.`}
          </Caption>
          {tradesReason && (
            <p
              style={{ color: theme.caution, fontSize: "var(--t-caption)", margin: "var(--s-1) 0 0" }}
              data-testid="pilot-trade-trail-partial"
            >
              {tradesReason}
            </p>
          )}
        </>
      )}
    </section>
  );
}
