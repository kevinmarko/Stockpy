import { createContext, createElement, useContext, type ReactNode } from "react";
import { api } from "../api/client";
import type {
  AgenticApprovals,
  AgenticStatus,
  AutomationStatus,
  DecisionEntry,
  ObservabilitySummary,
  ReadinessResponse,
} from "../api/types";
import { useApi, type AsyncState } from "./useApi";
import { useAutoPoll } from "./useAutoPoll";

/**
 * useCockpitData — the ONE fetch + auto-poll for the Today cockpit's four
 * operator widgets (components/cockpit/*). Revision 9 of
 * .claude/operator_cockpit_ui_overhaul_implementation_plan.md: the widgets
 * share `/automation/status`, `/agentic/status` and `/agentic/approvals`, so
 * the Dashboard polls each once and hands the result down through
 * `CockpitDataProvider` instead of every widget fetching its own copy.
 *
 * Every source is an independent `useApi` state with its own loading/error,
 * so one failed endpoint degrades only the tiles that read it (graduated
 * degrade — never an all-or-nothing gate across the six reads).
 *
 * A widget dropped into a custom view outside any provider fetches only the
 * sources it reads (`sources`), so a standalone Freeze widget does not pull
 * the observability summary it never renders.
 */

export type CockpitSource =
  | "automation"
  | "agentic"
  | "approvals"
  | "readiness"
  | "observability"
  | "decisions";

export const ALL_COCKPIT_SOURCES: readonly CockpitSource[] = [
  "automation",
  "agentic",
  "approvals",
  "readiness",
  "observability",
  "decisions",
];

/** Human label per source — used when a widget says which input is unknown. */
export const COCKPIT_SOURCE_LABELS: Record<CockpitSource, string> = {
  automation: "daemon status (/automation/status)",
  agentic: "queue status (/agentic/status)",
  approvals: "phone approvals (/agentic/approvals)",
  readiness: "paper track record (/readiness)",
  observability: "Mission Control summary (/observability/summary)",
  decisions: "decision journal (/decisions)",
};

/** Same `limit` the cockpit asks /decisions for; a widget that sees exactly
 * this many rows from today says the count may be truncated. */
export const COCKPIT_DECISIONS_LIMIT = 50;

export interface CockpitData {
  automation: AsyncState<AutomationStatus>;
  agentic: AsyncState<AgenticStatus>;
  approvals: AsyncState<AgenticApprovals>;
  readiness: AsyncState<ReadinessResponse>;
  observability: AsyncState<ObservabilitySummary>;
  decisions: AsyncState<DecisionEntry[]>;
  /** Sources this instance actually fetches. A source outside this list is
   * never read by a widget rendered against it. */
  sources: readonly CockpitSource[];
  reloadAll: () => void;
}

// A disabled source resolves to null without any network call; the widgets
// never read a source they did not ask for, so the null is never rendered.
function skip<T>(): Promise<T> {
  return Promise.resolve(null as unknown as T);
}

export function useCockpitData(sources: readonly CockpitSource[] = ALL_COCKPIT_SOURCES): CockpitData {
  const want = (s: CockpitSource) => sources.includes(s);
  const key = sources.join(",");

  const automation = useApi<AutomationStatus>(
    () => (want("automation") ? api.getAutomationStatus() : skip()),
    [key]
  );
  const agentic = useApi<AgenticStatus>(
    () => (want("agentic") ? api.getAgenticStatus() : skip()),
    [key]
  );
  const approvals = useApi<AgenticApprovals>(
    () => (want("approvals") ? api.getAgenticApprovals() : skip()),
    [key]
  );
  const readiness = useApi<ReadinessResponse>(
    () => (want("readiness") ? api.getReadiness() : skip()),
    [key]
  );
  // range/horizon do not affect any field deriveAttentionItems reads (only
  // equity_curve/forecast_skill vary by them) — same choice the old
  // Dashboard attention banner made.
  const observability = useApi<ObservabilitySummary>(
    () => (want("observability") ? api.getObservabilitySummary("1M", 30) : skip()),
    [key]
  );
  const decisions = useApi<DecisionEntry[]>(
    () => (want("decisions") ? api.getDecisions({ limit: COCKPIT_DECISIONS_LIMIT }) : skip()),
    [key]
  );

  const states = { automation, agentic, approvals, readiness, observability, decisions };
  const reloadAll = () => {
    for (const s of sources) states[s].reload();
  };
  const anyError = sources.some((s) => states[s].error != null);

  useAutoPoll(reloadAll, "dashboard", { hasError: anyError });

  return { ...states, sources, reloadAll };
}

const CockpitDataContext = createContext<CockpitData | null>(null);

/** Fetches once and shares the result with every cockpit widget below it. */
export function CockpitDataProvider({
  children,
  sources,
}: {
  children: ReactNode;
  sources?: readonly CockpitSource[];
}) {
  const data = useCockpitData(sources);
  return createElement(CockpitDataContext.Provider, { value: data }, children);
}

export function useCockpitContext(): CockpitData | null {
  return useContext(CockpitDataContext);
}

/** "Has this source actually produced a usable, live answer?" — false while
 * still loading, on error, when the source was not fetched, or when the data
 * came from the offline cache (`stale`), which is old and therefore unknown. */
export function isSourceLive(state: AsyncState<unknown>): boolean {
  return state.data != null && !state.stale && state.error == null;
}
