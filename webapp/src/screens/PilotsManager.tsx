import { ScanConfigCard } from "../components/Pilots/ScanConfigCard";
import { ExecutionQueue } from "../components/Pilots/ExecutionQueue";
import { PerformanceMetricsCard } from "../components/Pilots/PerformanceMetricsCard";
import { TabGuide } from "../components/TabGuide";

/**
 * Pilots Manager -- a composition of three independent cards. The screen owns
 * no data of its own: each card fetches its own endpoint and renders its own
 * Loading / ErrorState / EmptyState (components/ui.tsx), so one failing
 * endpoint degrades only its card instead of blanking the whole screen.
 */
export function PilotsManager() {
  return (
    <div className="screen">
      <h1 className="screen-title" style={{ marginBottom: "var(--s-1)" }}>
        Pilots Manager
      </h1>
      <p className="screen-sub" style={{ marginBottom: "var(--s-4)" }}>
        Scanner profiles, realized performance and the gated execution queue in one place.
      </p>

      <TabGuide tabKey="pilots-manager" />

      <div style={{ display: "flex", flexDirection: "column", gap: "var(--s-4)" }}>
        <ScanConfigCard />
        <PerformanceMetricsCard />
        <ExecutionQueue />
      </div>
    </div>
  );
}
