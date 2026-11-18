/**
 * AgenticHoldingsSection.test.tsx — the Agent tab's holdings file view:
 * stale-but-used with a skipped (greyed) row, ignored by the daemon, missing
 * file (reason, no rows) and loading.
 */
import { render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgenticHoldingsSection } from "./AgenticHoldingsSection";
import { api } from "../api/client";
import { MOCK_AGENTIC_HOLDINGS, MOCK_AGENTIC_HOLDINGS_UNAVAILABLE } from "../api/mock";
import type { AgenticHoldingsResponse } from "../api/types";

describe("AgenticHoldingsSection", () => {
  afterEach(() => vi.restoreAllMocks());

  it("shows fetched_at, age, the stale badge, daemon use, and greys out the row the daemon skips", async () => {
    vi.spyOn(api, "getAgenticHoldings").mockResolvedValue(MOCK_AGENTIC_HOLDINGS);
    render(<AgenticHoldingsSection />);

    expect(await screen.findByTestId("agentic-holdings-fetched")).toHaveTextContent(/96\.0 h old · by rh-risk-manager/);
    expect(screen.getByTestId("agentic-holdings-stale")).toHaveTextContent("Stale (limit 96 h)");
    expect(screen.getByTestId("agentic-holdings-used")).toHaveTextContent("Daemon uses this file");
    expect(screen.getByTestId("agentic-holdings-reason")).toHaveTextContent(/at the 96 h limit/);

    const rows = screen.getAllByTestId("agentic-holding-row");
    const sofi = rows.find((r) => within(r).queryByText("SOFI"))!;
    expect(sofi).toHaveAttribute("data-evaluable", "false");
    expect(sofi).toHaveStyle({ opacity: "0.55" });
    expect(sofi).toHaveTextContent("skips: no average_cost");
    // A null cost renders as a dash, never $0.
    expect(sofi).not.toHaveTextContent("$0.00");
    const amd = rows.find((r) => within(r).queryByText("AMD"))!;
    expect(amd).toHaveAttribute("data-evaluable", "true");
    expect(screen.getByText("2 of 3 positions usable by the daemon.")).toBeInTheDocument();
  });

  it("a file past the limit reads 'Daemon ignores this file' with the backend's reason", async () => {
    const ignored: AgenticHoldingsResponse = {
      ...MOCK_AGENTIC_HOLDINGS,
      age_hours: 120.5,
      used_by_daemon: false,
      reason: "holdings are 120.5 h old (> 96 h): the daemon ignores them until the agents save a fresh file",
    };
    vi.spyOn(api, "getAgenticHoldings").mockResolvedValue(ignored);
    render(<AgenticHoldingsSection />);
    expect(await screen.findByTestId("agentic-holdings-used")).toHaveTextContent("Daemon ignores this file");
    expect(screen.getByTestId("agentic-holdings-reason")).toHaveTextContent(/ignores them until/);
  });

  it("a missing file shows the reason and no rows", async () => {
    vi.spyOn(api, "getAgenticHoldings").mockResolvedValue(MOCK_AGENTIC_HOLDINGS_UNAVAILABLE);
    render(<AgenticHoldingsSection />);
    expect(await screen.findByTestId("agentic-holdings-unavailable")).toHaveTextContent(/no Agentic holdings file yet/);
    expect(screen.getByText("The daemon is not using any Agentic holdings.")).toBeInTheDocument();
    expect(screen.queryByTestId("agentic-holding-row")).toBeNull();
  });

  it("shows loading before the response", () => {
    vi.spyOn(api, "getAgenticHoldings").mockReturnValue(new Promise<AgenticHoldingsResponse>(() => {}));
    const { container } = render(<AgenticHoldingsSection />);
    expect(container.querySelector(".skeleton")).not.toBeNull();
  });
});
