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

  it("an empty trail says why, never a fabricated row, and offers no load button", () => {
    render(<PilotTradeTrail pilotId="deep-value" recent={[]} />);
    expect(screen.getByTestId("pilot-trade-trail-empty")).toHaveTextContent(/No changes found/);
    expect(screen.queryByTestId("pilot-trade-row")).toBeNull();
    expect(screen.queryByTestId("pilot-trade-trail-load")).toBeNull();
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

  it("the empty state allows that history could not be read", () => {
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
