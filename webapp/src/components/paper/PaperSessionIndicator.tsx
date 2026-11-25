/**
 * PaperSessionIndicator -- the paper session clock right now (GET
 * /pilots/paper-broker/session): state, window end, the three live
 * extended-hours settings, and today's ext skips as readable reasons.
 * Polled every 60 s through usePoll; the clock can flip at 04:00/09:30/16:00/20:00 ET
 * so this does not wait on the global auto-refresh toggle. A null is "—",
 * never a guessed value (CONSTRAINT #4).
 */
import { memo, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../../api/client";
import type { PaperSessionStatus } from "../../api/types";
import { fmtDateTime } from "../../format";
import { useApi } from "../../hooks/useApi";
import { usePoll } from "../../hooks/usePoll";
import { describeExtReason } from "../../lib/extReasons";
import { theme } from "../../theme";
import { SessionTag } from "./SessionTag";

export const SESSION_POLL_MS = 60_000;
const DASH = "—";

/** Last good data older than this is shown as "Unknown", never as an old state. */
export const SESSION_MAX_AGE_MS = 5 * 60_000;
const AGE_RECHECK_MS = 30_000;

function useTabVisible(): boolean {
  const [visible, setVisible] = useState(() => typeof document === "undefined" || document.visibilityState !== "hidden");
  useEffect(() => {
    const onChange = () => setVisible(document.visibilityState !== "hidden");
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, []);
  return visible;
}

const STATE_LABEL: Record<string, string> = {
  pre: "Pre-market",
  regular: "Regular",
  post: "After-hours",
  closed: "Closed",
  unknown: "Unknown",
};

export function stateLabel(state: string | null | undefined): string {
  return (state && STATE_LABEL[state]) || "Unknown";
}

function setting(v: number | null | undefined, suffix: string): string {
  return v == null || !Number.isFinite(v) ? DASH : `${v}${suffix}`;
}

export interface SkipRow {
  reason: string;
  label: string;
  count: number;
  symbols: number;
}

export function IndicatorBody({ status }: { status: PaperSessionStatus }) {
  const known = status.state !== "unknown";
  const skipsToday = status.ext_skips_today;
  const skips: SkipRow[] | null = useMemo(
    () => (skipsToday ? skipsToday.map((s) => ({ reason: s.reason, label: describeExtReason(s.reason), count: s.count, symbols: s.symbols })) : null),
    [skipsToday]
  );
  const sessionForTag = status.state === "pre" || status.state === "post" || status.state === "regular" ? status.state : null;
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
      <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 12 }}>
        <span style={{ fontSize: 13, color: theme.textSecondary }}>Paper session</span>
        <span data-testid="paper-session-state" style={{ fontWeight: 700, fontSize: 15 }}>
          {stateLabel(status.state)}
        </span>
        {sessionForTag && <SessionTag session={sessionForTag} testId="paper-session-indicator-tag" />}
        {(status.state === "pre" || status.state === "post") && (
          <span data-testid="paper-session-window-end" style={{ fontSize: 12, color: theme.textSecondary }}>
            {`Window ends ${status.window_end ? fmtDateTime(status.window_end) : DASH}`}
          </span>
        )}
        {!known && (
          <span data-testid="paper-session-window-end" style={{ fontSize: 12, color: theme.textSecondary }}>
            Window unknown
          </span>
        )}
        {status.state === "closed" && (
          <span style={{ fontSize: 12, color: theme.textSecondary }}>No paper session is open; extended-hours orders are not filled.</span>
        )}
      </div>
      <div style={{ display: "flex", flexWrap: "wrap", gap: 12, fontSize: 11, color: theme.textMuted }}>
        <span data-testid="paper-session-as-of">
          as of {status.generated_at ? fmtDateTime(status.generated_at) : DASH}
        </span>
        <span data-testid="paper-session-clock-source">
          clock: {status.clock_source ? status.clock_source.replace(/_/g, " ") : DASH}
        </span>
      </div>
      {(status.state === "unknown" || status.state === "closed") && status.reason && (
        <div data-testid="paper-session-reason" style={{ fontSize: 12, color: theme.textSecondary }}>
          {describeExtReason(status.reason)}
        </div>
      )}
      <div data-testid="paper-session-settings" style={{ display: "flex", flexWrap: "wrap", gap: 16, fontSize: 12, color: theme.textSecondary }}>
        <span>Max spread: <strong style={{ color: theme.textPrimary }}>{setting(status.settings?.max_spread_bps, " bps")}</strong></span>
        <span>Limit buffer: <strong style={{ color: theme.textPrimary }}>{setting(status.settings?.limit_buffer_bps, " bps")}</strong></span>
        <span>Exit limit buffer: <strong style={{ color: theme.textPrimary }}>{setting(status.settings?.exit_limit_buffer_bps, " bps")}</strong></span>
        <span>Max quote age: <strong style={{ color: theme.textPrimary }}>{setting(status.settings?.max_quote_age_seconds, " s")}</strong></span>
      </div>
      <div data-testid="paper-session-skips" style={{ fontSize: 12 }}>
        <span style={{ color: theme.textSecondary }}>Extended-hours skips today: </span>
        {skips === null ? (
          <span style={{ color: theme.caution }}>
            unavailable{status.ext_skips_error ? ` (${status.ext_skips_error})` : ""}
          </span>
        ) : skips.length === 0 ? (
          <span style={{ color: theme.textSecondary }}>none</span>
        ) : (
          <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>
            {skips.map((s) => (
              <li key={s.reason} title={s.reason}>
                {s.label}: <strong>{s.symbols} {s.symbols === 1 ? "name" : "names"}</strong> ({s.count} {s.count === 1 ? "decision" : "decisions"})
              </li>
            ))}
          </ul>
        )}
        {status.ext_skips_scope && (
          <div data-testid="paper-session-skips-scope" style={{ color: theme.textMuted, marginTop: 2 }}>{status.ext_skips_scope}</div>
        )}
      </div>
    </div>
  );
}

/** Total extended-hours skip decisions today, or null when the backend could not say. */
export function totalExtSkips(status: PaperSessionStatus): number | null {
  const rows = status.ext_skips_today;
  return rows ? rows.reduce((n, r) => n + (Number.isFinite(r.count) ? r.count : 0), 0) : null;
}

/** One-line summary: state label, session tag, skip count and (optionally) a stale warning. */
function IndicatorChip({ status, warn }: { status: PaperSessionStatus; warn: boolean }) {
  const sessionForTag = status.state === "pre" || status.state === "post" || status.state === "regular" ? status.state : null;
  const skips = totalExtSkips(status);
  return (
    <div data-testid="paper-session-chip" style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8, minWidth: 0 }}>
      <span style={{ fontSize: 12, color: theme.textSecondary }}>Paper session</span>
      <span data-testid="paper-session-chip-state" style={{ fontWeight: 700, fontSize: 14 }}>{stateLabel(status.state)}</span>
      {sessionForTag && <SessionTag session={sessionForTag} testId="paper-session-chip-tag" />}
      <span data-testid="paper-session-chip-skips" style={{ fontSize: 12, color: skips === null ? theme.caution : theme.textSecondary }}>
        {skips === null ? "ext skips unavailable" : `${skips} ext ${skips === 1 ? "skip" : "skips"} today`}
      </span>
      {warn && (
        <span data-testid="paper-session-chip-warning" style={{ fontSize: 12, color: theme.caution }}>
          &#9888; stale
        </span>
      )}
    </div>
  );
}

function PaperSessionIndicatorImpl() {
  const { data, error, loading, reload, stale, cachedAt } = useApi<PaperSessionStatus>(() => api.getPaperBrokerSession());
  const visible = useTabVisible();
  usePoll(reload, SESSION_POLL_MS, visible);
  // The poll does not fire on re-enable, so refetch the moment the tab becomes visible again
  // (after hours hidden the held payload is old; the age check below covers the gap until it lands).
  const wasVisible = useRef(visible);
  useEffect(() => {
    if (visible && !wasVisible.current) reload();
    wasVisible.current = visible;
  }, [visible, reload]);
  // Re-render periodically so the age check runs on every render path even with no new data.
  const [, setNowTick] = useState(0);
  useEffect(() => {
    if (!visible) return;
    const id = setInterval(() => setNowTick((n) => n + 1), AGE_RECHECK_MS);
    return () => clearInterval(id);
  }, [visible]);

  // useApi nulls `data` on a hard error: hold the last live payload ourselves.
  const lastGood = useRef<{ data: PaperSessionStatus; at: number } | null>(null);
  // Stamp only a NEW payload object: a re-render of the same one (e.g. while a reload is in flight) is not fresh data.
  if (data && !stale && !error && lastGood.current?.data !== data) lastGood.current = { data, at: Date.now() };
  const [failedAt, setFailedAt] = useState<Date | null>(null);
  useEffect(() => {
    setFailedAt(error ? new Date() : null);
  }, [error]);

  const shown = data ?? lastGood.current?.data ?? null;
  const refMs = stale ? (cachedAt ? Date.parse(cachedAt) : Number.NaN) : (lastGood.current?.at ?? Number.NaN);
  const degraded = Boolean(error) || stale;
  const tooOld = degraded && !(Date.now() - refMs <= SESSION_MAX_AGE_MS);
  // Applies to every render, not only a degraded one: a payload older than the limit (or with an
  // unreadable generated_at) can no longer say what the session clock is now.
  const payloadOld = shown != null && !(Date.now() - Date.parse(shown.generated_at) <= SESSION_MAX_AGE_MS);
  const [expanded, setExpanded] = useState(false);
  const body: PaperSessionStatus | null = shown && (tooOld || payloadOld)
    ? { ...shown, state: "unknown", session: null, window_start: null, window_end: null, reason: null }
    : shown;

  return (
    <div
      data-testid="paper-session-indicator"
      style={{ padding: "8px 12px", background: theme.surface, borderRadius: 8, border: `1px solid ${theme.border}` }}
    >
      {body ? (
        <>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8 }}>
            <IndicatorChip status={body} warn={payloadOld || tooOld || degraded} />
            <button
              type="button"
              data-testid="paper-session-toggle"
              aria-expanded={expanded}
              aria-controls="paper-session-details"
              onClick={() => setExpanded((e) => !e)}
              style={{ background: "none", border: "none", color: theme.accent, cursor: "pointer", fontSize: 12, flexShrink: 0 }}
            >
              {expanded ? "Hide details" : "Details"}
            </button>
          </div>
          {expanded && (
            <div id="paper-session-details" style={{ marginTop: 8 }}>
              <IndicatorBody status={body} />
            </div>
          )}
          {payloadOld && (
            <div data-testid="paper-session-age-note" style={{ marginTop: 8, fontSize: 12, color: theme.caution }}>
              Status is older than 5 minutes
            </div>
          )}
          {degraded && (
            <div data-testid="paper-session-stale-note" style={{ marginTop: 8, fontSize: 12, color: theme.caution }}>
              {error
                ? `Last update failed${failedAt ? ` at ${fmtDateTime(failedAt.toISOString())}` : ""} (${error}); showing data as of ${fmtDateTime(shown!.generated_at)}.`
                : `Offline: showing cached data${cachedAt ? ` from ${fmtDateTime(cachedAt)}` : ""}.`}
              {tooOld && " The data is too old to trust, so the session state is shown as Unknown."}
            </div>
          )}
        </>
      ) : error ? (
        <div data-testid="paper-session-error" style={{ color: theme.decline, fontSize: 13 }}>
          Paper session status unavailable: {error}
        </div>
      ) : (
        <div style={{ color: theme.textSecondary, fontSize: 13 }}>{loading ? "Loading paper session…" : "Paper session unknown"}</div>
      )}
    </div>
  );
}

export const PaperSessionIndicator = memo(PaperSessionIndicatorImpl);
