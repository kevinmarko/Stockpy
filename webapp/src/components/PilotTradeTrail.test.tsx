/**
 * PilotTradeTrail.test.tsx — the PilotDetail trade trail: recent changes
 * newest first, the on-demand full trail (GET /pilots/{id}/trades), the honest
 * empty state and a load failure.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PilotTradeTrail } from "./PilotTradeTrail";
import { PilotDetail } from "../screens/PilotDetail";
import { api } from "../api/client";
import { mockPilotTrades } from "../api/mock";
import { ApiError, type PilotTrade } from "../api/types";

const RECENT: PilotTrade[] = [
  { date: "2026-11-14T13:30:00Z", symbol: "AAA", side: "ENTER", weight_delta: 0.12 },
  { date: "2026-11-16T13:30:00Z", symbol: "BBB", side: "EXIT", weight_delta: -0.08 },
];

describe("PilotTradeTrail", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders the recent changes newest first (backend sends most recent last)", () => {
    render(<PilotTradeTrail pilotId="trend-following" recent={RECENT} />);
    const rows = screen.getAllByTestId("pilot-trade-row");
    expect(rows[0]).toHaveTextContent("BBB");
    expect(rows[0]).toHaveTextContent("-8.0% weight");
    expect(rows[1]).toHaveTextContent("AAA");
    expect(screen.getByTestId("pilot-trade-trail-count")).toHaveTextContent("Newest 2 changes.");
    expect(screen.getByText(/Not orders\s+placed/)).toBeInTheDocument();
  });

  it("loads the full trail on demand from GET /pilots/{id}/trades", async () => {
    const full = mockPilotTrades("trend-following");
    expect(full.length).toBeGreaterThan(10);
    const spy = vi.spyOn(api, "getPilotTrades").mockResolvedValue(full);
    render(<PilotTradeTrail pilotId="trend-following" recent={full.slice(-10)} />);
    expect(screen.getAllByTestId("pilot-trade-row")).toHaveLength(10);

    await userEvent.click(screen.getByTestId("pilot-trade-trail-load"));
    await waitFor(() => expect(screen.getAllByTestId("pilot-trade-row")).toHaveLength(full.length));
    expect(spy).toHaveBeenCalledWith("trend-following", 500);
    expect(screen.getByTestId("pilot-trade-trail-count")).toHaveTextContent(`All ${full.length} changes`);
    expect(screen.queryByTestId("pilot-trade-trail-load")).toBeNull();
  });

  it("a load failure keeps the recent list and shows the error", async () => {
    vi.spyOn(api, "getPilotTrades").mockRejectedValue(new ApiError("Pilot 'x' not found", 404));
    render(<PilotTradeTrail pilotId="x" recent={RECENT} />);
    await userEvent.click(screen.getByTestId("pilot-trade-trail-load"));
    expect(await screen.findByTestId("pilot-trade-trail-error")).toHaveTextContent("Pilot 'x' not found");
    expect(screen.getAllByTestId("pilot-trade-row")).toHaveLength(2);
  });

  it("an empty trail with no reason means 'no changes', never a fabricated row, and offers no load button", () => {
    render(<PilotTradeTrail pilotId="deep-value" recent={[]} tradesReason={null} />);
    const empty = screen.getByTestId("pilot-trade-trail-empty");
    expect(empty).toHaveTextContent(/No changes in the last 30 days/);
    // The old three-way "maybe no changes, maybe unreadable" copy is gone:
    // a null reason now really means the holdings did not change.
    expect(empty.textContent).not.toMatch(/could not be read|fewer than two/);
    expect(screen.queryByTestId("pilot-trade-row")).toBeNull();
    expect(screen.queryByTestId("pilot-trade-trail-load")).toBeNull();
  });

  it("an empty trail with a reason shows that reason instead of 'no changes'", () => {
    const why = "Only 1 readable snapshot(s) in the last 30 days; the trail needs two to compare.";
    render(<PilotTradeTrail pilotId="value-quality" recent={[]} tradesReason={why} />);
    expect(screen.getByTestId("pilot-trade-trail-reason")).toHaveTextContent(why);
    expect(screen.getByTestId("pilot-trade-trail-empty").textContent).not.toMatch(/No changes/);
  });

  it("a reason alongside real trades (some snapshots unreadable) is shown under the list", () => {
    const why = "2 snapshot file(s) could not be read and were skipped.";
    render(<PilotTradeTrail pilotId="x" recent={RECENT} tradesReason={why} />);
    expect(screen.getAllByTestId("pilot-trade-row")).toHaveLength(RECENT.length);
    expect(screen.getByTestId("pilot-trade-trail-partial")).toHaveTextContent(why);
  });

  it("PilotDetail passes recent_trades_reason through (mock value-quality: thin history)", async () => {
    render(
      <MemoryRouter initialEntries={["/pilots/value-quality"]}>
        <Routes>
          <Route path="/pilots/:id" element={<PilotDetail />} />
        </Routes>
      </MemoryRouter>
    );
    expect(await screen.findByTestId("pilot-trade-trail-reason")).toHaveTextContent(/readable snapshot/);
  });

  it("PilotDetail renders the trail (empty for the mock's deep-value Pilot)", async () => {
    render(
      <MemoryRouter initialEntries={["/pilots/deep-value"]}>
        <Routes>
          <Route path="/pilots/:id" element={<PilotDetail />} />
        </Routes>
      </MemoryRouter>
    );
    expect(await screen.findByTestId("pilot-trade-trail-empty")).toBeInTheDocument();
  });

  it("shows a pending state while the full trail loads", async () => {
    vi.spyOn(api, "getPilotTrades").mockReturnValue(new Promise<PilotTrade[]>(() => {}));
    render(<PilotTradeTrail pilotId="trend-following" recent={RECENT} />);
    await userEvent.click(screen.getByTestId("pilot-trade-trail-load"));
    expect(screen.getByTestId("pilot-trade-trail-load")).toHaveAttribute("aria-busy", "true");
  });

  it("a null or NaN weight_delta renders an em dash, never +0.0% or NaN%", () => {
    const bad = [
      { date: "2026-11-14T13:30:00Z", symbol: "AAA", side: "REWEIGHT", weight_delta: null },
      { date: "2026-11-15T13:30:00Z", symbol: "BBB", side: "REWEIGHT", weight_delta: NaN },
    ] as unknown as PilotTrade[];
    render(<PilotTradeTrail pilotId="p" recent={bad} />);
    for (const row of screen.getAllByTestId("pilot-trade-row")) {
      expect(row).toHaveTextContent("—");
      expect(row.textContent).not.toMatch(/NaN|\+0\.0%/);
    }
  });

  it("when the loaded count equals the 500 cap it says capped, not 'All N changes'", async () => {
    const many: PilotTrade[] = Array.from({ length: 500 }, (_, i) => ({
      date: "2026-11-14T13:30:00Z",
      symbol: `S${i}`,
      side: "ENTER" as const,
      weight_delta: 0.01,
    }));
    vi.spyOn(api, "getPilotTrades").mockResolvedValue(many);
    render(<PilotTradeTrail pilotId="p" recent={many.slice(-10)} />);
    await userEvent.click(screen.getByTestId("pilot-trade-trail-load"));
    await waitFor(() => expect(screen.getAllByTestId("pilot-trade-row")).toHaveLength(500));
    const count = screen.getByTestId("pilot-trade-trail-count");
    expect(count).toHaveTextContent(/capped at 500/);
    expect(count.textContent).not.toMatch(/^All/);
  });

  it("with no recent_trades_reason at all (an older backend) the empty state still allows that history could not be read", () => {
    render(<PilotTradeTrail pilotId="p" recent={[]} />);
    expect(screen.getByTestId("pilot-trade-trail-empty")).toHaveTextContent(/history could\s+not be read/);
  });

  it("a detail-payload reason is shown instead of the generic empty copy", () => {
    render(<PilotTradeTrail pilotId="p" recent={[]} reason="No snapshot stored for this Pilot yet." />);
    const el = screen.getByTestId("pilot-trade-trail-empty");
    expect(el).toHaveTextContent("No snapshot stored for this Pilot yet.");
    expect(el).not.toHaveTextContent(/No trades yet/);
  });
});
