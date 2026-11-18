import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SystemHealthWidget } from "./SystemHealthWidget";
import type { CockpitData } from "../../hooks/useCockpitData";
import {
  cached,
  failed,
  healthyAgentic,
  healthyAutomation,
  loading,
  makeCockpitData,
  ok,
} from "./cockpitTestFixtures";

function renderWith(data: CockpitData) {
  return render(
    <MemoryRouter>
      <SystemHealthWidget data={data} />
    </MemoryRouter>
  );
}

const rowState = (id: string) => screen.getByTestId(`health-${id}`).getAttribute("data-state");

describe("SystemHealthWidget", () => {
  afterEach(() => vi.restoreAllMocks());

  it("healthy: every input known and healthy -> explicit All clear; a null heartbeat in daemon mode is 'not applicable', not down", () => {
    renderWith(makeCockpitData());
    expect(screen.getByTestId("system-health-verdict")).toHaveTextContent("Systems healthy");
    expect(rowState("daemon")).toBe("ok");
    expect(screen.getByTestId("health-daemon")).toHaveTextContent("Alive · idle");
    expect(rowState("last_run")).toBe("ok");
    expect(rowState("kill_switch")).toBe("ok");
    expect(rowState("heartbeat")).toBe("na");
    expect(screen.getByTestId("health-heartbeat")).toHaveTextContent(/does not mean the engine is down/);
    expect(rowState("queue_mode")).toBe("ok");
    expect(screen.getByTestId("health-queue_mode")).toHaveTextContent("primary");
    expect(rowState("queue")).toBe("ok");
  });

  it("queue.generated_at === null -> the queue is UNKNOWN, never healthy, and 'Systems healthy' is withheld", () => {
    const ag = healthyAgentic();
    ag.queue = { ...ag.queue, generated_at: null, age_seconds: null };
    renderWith(makeCockpitData({ agentic: ok(ag) }));
    expect(rowState("queue")).toBe("unknown");
    expect(screen.getByTestId("health-queue")).toHaveTextContent("no queue file");
    expect(screen.getByTestId("system-health-verdict")).toHaveTextContent("Partially unknown");
    expect(screen.getByTestId("system-health-unknown")).toHaveTextContent("Execution queue");
    expect(screen.queryByText("Systems healthy")).not.toBeInTheDocument();
  });

  it("missing daemon_queue_mode (older backend) renders 'unknown', never a default mode", () => {
    const ag = healthyAgentic();
    delete ag.daemon_queue_mode;
    renderWith(makeCockpitData({ agentic: ok(ag) }));
    expect(rowState("queue_mode")).toBe("unknown");
    expect(screen.getByTestId("health-queue_mode")).toHaveTextContent("unknown");
    expect(screen.getByTestId("health-queue_mode")).not.toHaveTextContent(/primary|shadow|\boff\b/);
    expect(screen.getByTestId("system-health-verdict")).toHaveTextContent("Partially unknown");
  });

  it("a failing /automation/status degrades only its rows to unknown; the kill switch still reads from /agentic/status", () => {
    renderWith(makeCockpitData({ automation: failed("Network error: daemon API unreachable") }));
    expect(rowState("daemon")).toBe("unknown");
    expect(screen.getByTestId("health-daemon")).toHaveTextContent("Network error: daemon API unreachable");
    expect(rowState("last_run")).toBe("unknown");
    expect(rowState("heartbeat")).toBe("unknown");
    expect(rowState("kill_switch")).toBe("ok");
    expect(rowState("queue")).toBe("ok");
    expect(screen.getByTestId("system-health-verdict")).toHaveTextContent("Partially unknown");
    expect(screen.getByTestId("system-health-unknown")).toHaveTextContent("Daemon, Last run, Heartbeat");
  });

  it("offline-cached data is treated as unknown, not as a live healthy read", () => {
    renderWith(makeCockpitData({ automation: cached(healthyAutomation()) }));
    expect(rowState("daemon")).toBe("unknown");
    expect(screen.getByTestId("health-daemon")).toHaveTextContent("cached");
    expect(screen.queryByText("Systems healthy")).not.toBeInTheDocument();
  });

  it("degraded: kill switch on, daemon unreachable, stale queue, failed last run -> issues, each row red", () => {
    const auto = healthyAutomation();
    auto.daemon = { ...auto.daemon, alive: false, source: "daemon_json", pid_alive: false };
    auto.kill_switch = { active: true, reason: "operator pause" };
    auto.last_run = { ...auto.last_run!, state: "failed", error: "FRED timeout" };
    const ag = healthyAgentic();
    ag.queue = { ...ag.queue, stale: true };
    renderWith(makeCockpitData({ automation: ok(auto), agentic: ok(ag) }));
    expect(screen.getByTestId("system-health-verdict")).toHaveTextContent("4 issues");
    expect(rowState("daemon")).toBe("bad");
    expect(screen.getByTestId("health-daemon")).toHaveTextContent("stopped — process not running");
    expect(rowState("kill_switch")).toBe("bad");
    expect(screen.getByTestId("health-kill_switch")).toHaveTextContent("operator pause");
    expect(rowState("last_run")).toBe("bad");
    expect(screen.getByTestId("health-last_run")).toHaveTextContent("FRED timeout");
    expect(rowState("queue")).toBe("bad");
  });

  it("a measured stale heartbeat (> 120 s) is an issue; a fresh one is healthy", () => {
    const auto = healthyAutomation();
    auto.pipeline = { ...auto.pipeline, heartbeat_age_seconds: 900 };
    renderWith(makeCockpitData({ automation: ok(auto) }));
    expect(rowState("heartbeat")).toBe("bad");
  });

  it("shows a loading skeleton (not a verdict) while both sources are still loading", () => {
    renderWith(makeCockpitData({ automation: loading(), agentic: loading() }));
    expect(screen.queryByTestId("system-health-verdict")).not.toBeInTheDocument();
  });

  it("standalone (no provider, no data prop) fetches for itself from the mock API", async () => {
    render(
      <MemoryRouter>
        <SystemHealthWidget />
      </MemoryRouter>
    );
    expect(await screen.findByTestId("system-health-verdict")).toBeInTheDocument();
    expect(await screen.findByText("primary")).toBeInTheDocument();
  });

  it("no run this daemon session: the snapshot age is shown but the row is UNKNOWN (a snapshot can be days old)", () => {
    const auto = healthyAutomation();
    auto.last_run = null;
    auto.last_run_source = "state_snapshot";
    auto.pipeline = { ...auto.pipeline, snapshot_age_seconds: 3 * 86400 };
    renderWith(makeCockpitData({ automation: ok(auto) }));
    expect(rowState("last_run")).toBe("unknown");
    expect(screen.getByTestId("health-last_run")).toHaveTextContent("No run this daemon session");
    expect(screen.queryByText("Systems healthy")).not.toBeInTheDocument();
  });

  it("daemon queue mode 'off' is not counted as healthy (nothing writes the queue)", () => {
    const ag = healthyAgentic();
    ag.daemon_queue_mode = "off";
    renderWith(makeCockpitData({ agentic: ok(ag) }));
    expect(rowState("queue_mode")).toBe("na");
    expect(screen.getByTestId("health-queue_mode")).toHaveTextContent("nothing writes the execution queue");
  });
});
