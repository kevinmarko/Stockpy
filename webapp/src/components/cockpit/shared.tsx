import type { ComponentType, ReactNode } from "react";
import type { AsyncState } from "../../hooks/useApi";
import {
  useCockpitContext,
  useCockpitData,
  type CockpitData,
  type CockpitSource,
} from "../../hooks/useCockpitData";
import { theme } from "../../theme";

/**
 * Shared plumbing for the four Today-cockpit widgets.
 *
 * `makeCockpitWidget` gives every widget the same data contract: an explicit
 * `data` prop wins, then a surrounding `CockpitDataProvider` (the Dashboard,
 * or a custom view holding cockpit widgets), and only with neither does the
 * widget fetch the sources it reads itself. The self-fetching path is a
 * separate component, not a conditional hook call.
 */
export function makeCockpitWidget(
  Inner: ComponentType<{ data: CockpitData }>,
  sources: readonly CockpitSource[],
  displayName: string
) {
  function Standalone() {
    const data = useCockpitData(sources);
    return <Inner data={data} />;
  }
  Standalone.displayName = `${displayName}Standalone`;

  function Widget({ data }: { data?: CockpitData }) {
    const ctx = useCockpitContext();
    // A provider that does not fetch every source this widget reads cannot
    // serve it (the missing source would read as "no response"), so fall
    // back to fetching for itself.
    const ctxCovers = ctx != null && sources.every((s) => ctx.sources.includes(s));
    const resolved = data ?? (ctxCovers ? ctx : null);
    if (resolved) return <Inner data={resolved} />;
    return <Standalone />;
  }
  Widget.displayName = displayName;
  return Widget;
}

/** Why a source has no usable live answer right now — never "" and never a
 * fabricated default. Only meaningful when `isSourceLive` is false. */
export function sourceUnavailableReason(state: AsyncState<unknown>): string {
  if (state.stale) return "showing cached data — the live read failed";
  if (state.error) return state.error;
  if (state.loading) return "still loading";
  return "no response";
}

export type CheckState = "ok" | "bad" | "unknown" | "na";

const DOT: Record<CheckState, { color: string; glyph: string; label: string }> = {
  ok: { color: "var(--growth)", glyph: "●", label: "healthy" },
  bad: { color: "var(--decline)", glyph: "●", label: "needs attention" },
  unknown: { color: "var(--text-muted)", glyph: "?", label: "unknown" },
  na: { color: "var(--text-muted)", glyph: "○", label: "not applicable" },
};

export function StateDot({ state }: { state: CheckState }) {
  const d = DOT[state];
  return (
    <span
      aria-label={d.label}
      title={d.label}
      style={{
        color: d.color,
        fontWeight: 800,
        width: 14,
        display: "inline-block",
        textAlign: "center",
        flexShrink: 0,
      }}
    >
      {d.glyph}
    </span>
  );
}

/** Small muted caption line used under widget sections. */
export function Caption({ children, testId }: { children: ReactNode; testId?: string }) {
  return (
    <div
      data-testid={testId}
      style={{ color: theme.textMuted, fontSize: "var(--t-caption)", marginTop: "var(--s-1)" }}
    >
      {children}
    </div>
  );
}

/** Today's calendar date in UTC (YYYY-MM-DD) — the day boundary
 * shared/agentic_approvals.py uses for `n_pending`. */
export function utcDay(d: Date): string {
  return d.toISOString().slice(0, 10);
}

/** UTC calendar day of an ISO timestamp, or null when unparseable. */
export function utcDayOf(iso: string | null | undefined): string | null {
  if (!iso) return null;
  const t = new Date(iso);
  if (Number.isNaN(t.getTime())) return null;
  return utcDay(t);
}
