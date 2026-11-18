import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { NeedsAttentionWidget } from "./NeedsAttentionWidget";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { ObservabilitySummary } from "../../api/types";
import {
  ALL_CLEAR_OBSERVABILITY,
  failed,
  healthyAgentic,
  healthyAutomation,
  loading,
  makeCockpitData,
  ok,
  quietApprovals,
} from "./cockpitTestFixtures";

function renderWith(data: CockpitData) {
  return render(
    <MemoryRouter>
      <NeedsAttentionWidget data={data} />
    </MemoryRouter>
  );
}

const href = (id: string) => screen.getByTestId(`attention-item-${id}`).getAttribute("href");

describe("NeedsAttentionWidget", () => {
  it("empty + every source live -> the explicit 'Nothing needs you right now'", () => {
    renderWith(makeCockpitData());
    expect(screen.getByTestId("needs-attention-clear")).toHaveTextContent("Nothing needs you right now");
    expect(screen.queryByTestId("needs-attention-unknown")).not.toBeInTheDocument();
  });

  it("lists pending and unconfirmed phone approvals, linked to the Agent screen", () => {
    const ap = { ...quietApprovals(), n_pending: 2, n_unconfirmed: 1 };
    renderWith(makeCockpitData({ approvals: ok(ap) }));
    expect(screen.getByTestId("attention-item-approvals-pending")).toHaveTextContent("2 trade approvals waiting on your phone");
    expect(href("approvals-pending")).toBe("/agentic");
    expect(screen.getByTestId("attention-item-approvals-unconfirmed")).toHaveTextContent("1 approval unconfirmed");
    expect(href("approvals-unconfirmed")).toBe("/agentic");
    expect(screen.queryByTestId("needs-attention-clear")).not.toBeInTheDocument();
  });

  it("daemon not reachable and kill switch active link to Pipeline; a stale queue links to Agent", () => {
    const auto = healthyAutomation();
    auto.daemon = { ...auto.daemon, alive: false, source: "none" };
    auto.kill_switch = { active: true, reason: "manual pause" };
    const ag = healthyAgentic();
    ag.queue = { ...ag.queue, stale: true };
    renderWith(makeCockpitData({ automation: ok(auto), agentic: ok(ag) }));
    expect(href("daemon-down")).toBe("/pipeline");
    expect(screen.getByTestId("attention-item-kill-switch")).toHaveTextContent("Kill switch is active — manual pause");
    expect(href("kill-switch")).toBe("/pipeline");
    expect(href("queue-stale")).toBe("/agentic");
  });

  it("burn-in safety failures are listed by name, as critical", () => {
    const ap = quietApprovals();
    ap.burnin = { ...ap.burnin!, safety_failures: ["order_without_phone_approval"] };
    renderWith(makeCockpitData({ approvals: ok(ap) }));
    const row = screen.getByTestId("attention-item-burnin-safety");
    expect(row).toHaveTextContent("order_without_phone_approval");
    expect(row.getAttribute("data-severity")).toBe("critical");
  });

  it("surfaces the actual deriveAttentionItems rows (not a count), linked to Mission Control, critical first", () => {
    const obs: ObservabilitySummary = {
      ...ALL_CLEAR_OBSERVABILITY,
      circuit_breakers: { ...ALL_CLEAR_OBSERVABILITY.circuit_breakers, counts: { critical: 1, warning: 2, total: 3 } },
    };
    renderWith(makeCockpitData({ observability: ok(obs) }));
    expect(screen.getByTestId("attention-item-obs-circuit-critical")).toHaveTextContent("1 critical circuit breaker tripped");
    expect(screen.getByTestId("attention-item-obs-circuit-warning")).toHaveTextContent("2 circuit breaker warnings");
    expect(href("obs-circuit-critical")).toBe("/observability");
    const rows = screen.getAllByTestId(/^attention-item-/);
    expect(rows[0].getAttribute("data-severity")).toBe("critical");
  });

  it("a failed source is named as unknown — never the all-clear message", () => {
    renderWith(makeCockpitData({ approvals: failed("HTTP 503") }));
    expect(screen.queryByTestId("needs-attention-clear")).not.toBeInTheDocument();
    expect(screen.getByTestId("needs-attention-partial")).toBeInTheDocument();
    expect(screen.getByTestId("needs-attention-unknown")).toHaveTextContent("phone approvals (/agentic/approvals): HTTP 503");
  });

  it("a queue with no generated_at is listed as unknown rather than silently passing", () => {
    const ag = healthyAgentic();
    ag.queue = { ...ag.queue, generated_at: null };
    renderWith(makeCockpitData({ agentic: ok(ag) }));
    expect(screen.queryByTestId("needs-attention-clear")).not.toBeInTheDocument();
    expect(screen.getByTestId("needs-attention-unknown")).toHaveTextContent("no queue file");
  });

  it("items from live sources still render while another source failed", () => {
    const ap = { ...quietApprovals(), n_pending: 1 };
    renderWith(makeCockpitData({ approvals: ok(ap), observability: failed("timeout") }));
    expect(screen.getByTestId("attention-item-approvals-pending")).toBeInTheDocument();
    expect(screen.getByTestId("needs-attention-unknown")).toHaveTextContent("Mission Control summary");
  });

  it("shows a skeleton while every source is still on its first load", () => {
    renderWith(
      makeCockpitData({ automation: loading(), agentic: loading(), approvals: loading(), observability: loading() })
    );
    expect(screen.queryByTestId("needs-attention-widget")).not.toBeInTheDocument();
  });
});
