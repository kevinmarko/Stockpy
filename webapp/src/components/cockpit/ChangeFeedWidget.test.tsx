import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { mockTodayChangesFallback, mockTodayChangesIncomplete } from "../../api/mock";
import { ChangeFeedWidget, LAST_SEEN_KEY } from "./ChangeFeedWidget";
import { api } from "../../api/client";
import type { TodayChanges, TodayChangeEvent } from "../../api/types";

const ago = (s: number) => new Date(Date.now() - s * 1000).toISOString();

function ev(over: Partial<TodayChangeEvent>): TodayChangeEvent {
  return { ts: ago(3600), kind: "partial_fill", severity: "info", standing: false, title: "an event", ...over };
}

function feed(events: TodayChangeEvent[], sources: TodayChanges["sources"] = { a: { ok: true, reason: null, count: 1 } }): TodayChanges {
  return {
    generated_at: new Date().toISOString(),
    since: ago(86400),
    needs_attention_count: events.filter((e) => e.severity === "attention").length,
    events,
    sources,
  };
}

function renderFeed(data: TodayChanges) {
  vi.spyOn(api, "getTodayChanges").mockResolvedValue(data);
  return render(
    <MemoryRouter>
      <ChangeFeedWidget />
    </MemoryRouter>
  );
}

describe("ChangeFeedWidget", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("'new' counts only non-null ts after last-seen; a standing ts:null row is shown but never new", async () => {
    localStorage.setItem(LAST_SEEN_KEY, ago(2 * 3600));
    renderFeed(
      feed([
        ev({ ts: ago(3600), title: "recent" }),
        ev({ ts: ago(5 * 3600), title: "older than last seen" }),
        ev({ ts: null, standing: true, severity: "attention", kind: "corporate_action_attention", title: "standing row" }),
      ])
    );
    expect(await screen.findByTestId("change-feed-widget")).toBeInTheDocument();
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("1 new");
    expect(screen.getAllByTestId("change-feed-new-badge")).toHaveLength(1);
    const rows = screen.getAllByTestId("change-feed-row");
    expect(rows).toHaveLength(3);
    const standing = rows.find((r) => r.textContent?.includes("standing row"))!;
    expect(standing).toHaveAttribute("data-standing", "true");
    expect(standing).toHaveTextContent("standing");
    expect(standing).not.toHaveTextContent("new");
  });

  it("default last-seen is now-24h when nothing is stored", async () => {
    renderFeed(feed([ev({ ts: ago(3600) }), ev({ ts: ago(30 * 3600) })]));
    await screen.findByTestId("change-feed-widget");
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("1 new");
  });

  it("'Mark all seen' clears the badge, keeps the rows and stores the time", async () => {
    renderFeed(feed([ev({ ts: ago(3600) })]));
    await screen.findByTestId("change-feed-widget");
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("1 new");
    fireEvent.click(screen.getByTestId("change-feed-mark-seen"));
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("0 new");
    expect(screen.queryByTestId("change-feed-new-badge")).not.toBeInTheDocument();
    expect(screen.getAllByTestId("change-feed-row")).toHaveLength(1);
    expect(localStorage.getItem(LAST_SEEN_KEY)).not.toBeNull();
  });

  it("works when localStorage throws on read and write", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    renderFeed(feed([ev({ ts: ago(3600) })]));
    await screen.findByTestId("change-feed-widget");
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("1 new");
    fireEvent.click(screen.getByTestId("change-feed-mark-seen"));
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("0 new");
  });

  it("filters: Needs me = attention rows, Trades = order/position kinds", async () => {
    renderFeed(
      feed([
        ev({ title: "fill", kind: "partial_fill" }),
        ev({ title: "stuck", kind: "stuck_exit", severity: "attention" }),
        ev({ title: "agentic run", kind: "agentic_cycle" }),
      ])
    );
    await screen.findByTestId("change-feed-widget");
    fireEvent.click(screen.getByTestId("change-feed-filter-needs"));
    expect(screen.getAllByTestId("change-feed-row")).toHaveLength(1);
    expect(screen.getByText("stuck")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("change-feed-filter-trades"));
    expect(screen.getAllByTestId("change-feed-row")).toHaveLength(2);
    expect(screen.queryByText("agentic run")).not.toBeInTheDocument();
  });

  it("a failed source is named with its reason, and an empty feed does not claim 'nothing new'", async () => {
    renderFeed(feed([], { rule_studies: { ok: false, reason: "database is locked", count: null } }));
    expect(await screen.findByTestId("change-feed-failed-sources")).toHaveTextContent("rule_studies (database is locked)");
    expect(screen.getByTestId("change-feed-empty")).toHaveTextContent("Nothing to show from the sources that could be read");
    expect(screen.queryByText("Nothing new since you last looked")).not.toBeInTheDocument();
  });

  it("incomplete attention: '1 found · N sources unreadable', never a bare count", async () => {
    renderFeed(mockTodayChangesIncomplete());
    const t = await screen.findByTestId("change-feed-attention-count");
    expect(t).toHaveTextContent("1 found · 2 sources unreadable (stuck_exits, rule_adoptions)");
    expect(t).not.toHaveTextContent("needs you");
  });

  it("a null attention count renders '—'", async () => {
    renderFeed(mockTodayChangesFallback());
    expect(await screen.findByTestId("change-feed-attention-count")).toHaveTextContent("— need you");
    expect(screen.getByTestId("change-feed-attention-count")).not.toHaveTextContent(/\b0\b/);
  });

  it("complete attention keeps the plain count", async () => {
    renderFeed(feed([ev({ severity: "attention" })]));
    expect(await screen.findByTestId("change-feed-attention-count")).toHaveTextContent("1 needs you");
  });

  it("server notes (e.g. a clamped since) are shown", async () => {
    renderFeed({ ...feed([ev({})]), notes: ["since was in the future and was clamped"] });
    expect(await screen.findByTestId("change-feed-notes")).toHaveTextContent("clamped");
  });

  it("an empty feed with every source healthy says nothing new", async () => {
    renderFeed(feed([]));
    expect(await screen.findByTestId("change-feed-empty")).toHaveTextContent("Nothing new since you last looked");
    expect(screen.queryByTestId("change-feed-failed-sources")).not.toBeInTheDocument();
  });

  it("a failed read is an error state", async () => {
    vi.spyOn(api, "getTodayChanges").mockRejectedValue(new Error("HTTP 500"));
    render(
      <MemoryRouter>
        <ChangeFeedWidget />
      </MemoryRouter>
    );
    expect(await screen.findByText(/HTTP 500/)).toBeInTheDocument();
    expect(screen.queryByTestId("change-feed-widget")).not.toBeInTheDocument();
  });
});

describe("ChangeFeedWidget: truncation, label and null since", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
  });

  it("says how many older info events were cut, and labels the new count as 'of the latest events'", async () => {
    renderFeed({ ...feed([ev({ ts: ago(3600) })]), truncated_info: 7 });
    expect(await screen.findByTestId("change-feed-truncated")).toHaveTextContent("7 older info events not shown");
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("1 new (of the latest events)");
  });

  it("shows no truncation line when nothing was cut (or the field is absent)", async () => {
    const { unmount } = renderFeed({ ...feed([ev({})]), truncated_info: 0 });
    await screen.findByTestId("change-feed-widget");
    expect(screen.queryByTestId("change-feed-truncated")).not.toBeInTheDocument();
    unmount();
    renderFeed(feed([ev({})]));
    await screen.findByTestId("change-feed-widget");
    expect(screen.queryByTestId("change-feed-truncated")).not.toBeInTheDocument();
  });

  it("a standing attention row WITH a ts is shown as standing and never counted as new", async () => {
    localStorage.setItem(LAST_SEEN_KEY, ago(2 * 3600));
    renderFeed(
      feed([
        ev({ ts: ago(1800), standing: true, severity: "attention", kind: "stuck_exit", title: "stuck since yesterday" }),
      ])
    );
    await screen.findByTestId("change-feed-widget");
    expect(screen.getByTestId("change-feed-new-count")).toHaveTextContent("0 new");
    const row = screen.getByTestId("change-feed-row");
    expect(row).toHaveAttribute("data-standing", "true");
    expect(row).toHaveTextContent("standing");
    expect(screen.queryByTestId("change-feed-new-badge")).not.toBeInTheDocument();
  });

  it("the route fallback (since: null) renders without crashing", async () => {
    renderFeed(mockTodayChangesFallback());
    expect(mockTodayChangesFallback().since).toBeNull();
    expect(await screen.findByTestId("change-feed-widget")).toBeInTheDocument();
    expect(screen.getByTestId("change-feed-attention-count")).toHaveTextContent("—");
  });
});
