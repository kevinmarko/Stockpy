import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { TodayDecisionsWidget, summarizeTodayDecisions } from "./TodayDecisionsWidget";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { DecisionEntry } from "../../api/types";
import { failed, healthyAgentic, makeCockpitData, ok } from "./cockpitTestFixtures";

function renderWith(data: CockpitData) {
  return render(
    <MemoryRouter>
      <TodayDecisionsWidget data={data} />
    </MemoryRouter>
  );
}

function dec(overrides: Partial<DecisionEntry>): DecisionEntry {
  return {
    symbol: "AAPL",
    action_taken: "acted",
    signal_action: "BUY",
    conviction: 0.7,
    notes: "",
    timestamp: new Date().toISOString(),
    signal_ts: new Date().toISOString(),
    trade_id: null,
    ...overrides,
  };
}

describe("summarizeTodayDecisions (UTC day boundary, real action_taken values)", () => {
  const now = new Date("2026-11-18T15:00:00Z");

  it("groups today's rows by acted / modified / passed and excludes other days", () => {
    const rows = [
      dec({ action_taken: "acted", timestamp: "2026-11-18T14:00:00Z" }),
      dec({ action_taken: "passed", timestamp: "2026-11-18T01:00:00Z" }),
      dec({ action_taken: "passed", timestamp: "2026-11-18T00:00:00Z" }),
      dec({ action_taken: "modified", timestamp: "2026-11-18T09:00:00Z" }),
      // 23:59 UTC the day before: yesterday in UTC even though it is "today"
      // in US time zones -- the label says UTC.
      dec({ action_taken: "acted", timestamp: "2026-11-17T23:59:00Z" }),
    ];
    const s = summarizeTodayDecisions(rows, now);
    expect(s.counts).toEqual({ acted: 1, modified: 1, passed: 2 });
    expect(s.today).toHaveLength(4);
    expect(s.other).toBe(0);
  });

  it("counts a null/unexpected action_taken as 'other' (never folded into a real bucket) and undated rows separately", () => {
    const rows = [
      dec({ action_taken: null, timestamp: "2026-11-18T10:00:00Z" }),
      dec({ action_taken: "vetoed", timestamp: "2026-11-18T10:00:00Z" }),
      dec({ timestamp: null }),
      dec({ timestamp: "not-a-date" }),
    ];
    const s = summarizeTodayDecisions(rows, now);
    expect(s.counts).toEqual({ acted: 0, modified: 0, passed: 0 });
    expect(s.other).toBe(2);
    expect(s.undated).toBe(2);
  });

  it("flags possible truncation only when the row limit was hit and the oldest row is still today", () => {
    const full = Array.from({ length: 50 }, () => dec({ timestamp: "2026-11-18T10:00:00Z" }));
    expect(summarizeTodayDecisions(full, now).mayBeTruncated).toBe(true);
    const endsYesterday = [...full.slice(0, 49), dec({ timestamp: "2026-11-17T10:00:00Z" })];
    expect(summarizeTodayDecisions(endsYesterday, now).mayBeTruncated).toBe(false);
  });
});

describe("TodayDecisionsWidget", () => {
  it("renders today's counts, the 'Today (UTC)' label, the rows, and the queue intent counts", () => {
    const rows = [
      dec({ symbol: "AAPL", action_taken: "acted" }),
      dec({ symbol: "MSFT", action_taken: "passed", signal_action: "SELL" }),
    ];
    renderWith(makeCockpitData({ decisions: ok(rows) }));
    expect(screen.getByText("Today (UTC)")).toBeInTheDocument();
    expect(screen.getByText("Acted").nextElementSibling).toHaveTextContent("1");
    expect(screen.getByText("Passed").nextElementSibling).toHaveTextContent("1");
    expect(screen.getByText("Modified").nextElementSibling).toHaveTextContent("0");
    expect(screen.getByTestId("today-decisions-list")).toHaveTextContent("MSFT");
    expect(screen.getByTestId("today-queue")).toHaveTextContent("4 intents, 2 placeable");
  });

  it("empty: an honest 'No decisions logged today (UTC).' — yesterday's rows do not count", () => {
    const yesterday = new Date(Date.now() - 2 * 86_400_000).toISOString();
    renderWith(makeCockpitData({ decisions: ok([dec({ timestamp: yesterday })]) }));
    expect(screen.getByTestId("today-decisions-empty")).toHaveTextContent("No decisions logged today (UTC).");
  });

  it("a failed /decisions read says unavailable with the reason — never zero counts", () => {
    renderWith(makeCockpitData({ decisions: failed("HTTP 500: decision log unreadable") }));
    expect(screen.getByTestId("today-decisions-unavailable")).toHaveTextContent(
      "Decisions unavailable — HTTP 500: decision log unreadable"
    );
    expect(screen.queryByText("Acted")).not.toBeInTheDocument();
  });

  it("a queue with no generated_at is 'Queue unknown', not 0 intents", () => {
    const ag = healthyAgentic();
    ag.queue = { ...ag.queue, generated_at: null, n_intents: 0, n_placeable: 0 };
    renderWith(makeCockpitData({ agentic: ok(ag) }));
    expect(screen.getByTestId("today-queue-unavailable")).toHaveTextContent("Queue unknown — no queue file");
    expect(screen.queryByTestId("today-queue")).not.toBeInTheDocument();
  });

  it("a failed /agentic/status read says the queue is unknown", () => {
    renderWith(makeCockpitData({ agentic: failed("timeout") }));
    expect(screen.getByTestId("today-queue-unavailable")).toHaveTextContent("Queue unknown — timeout");
  });
});
