/**
 * AdviceScorecard.test.tsx — the record of past calls. A small sample says "not
 * enough data", an undue horizon shows dashes, and unreadable is never "empty".
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AdviceScorecard } from "./AdviceScorecard";
import { api } from "../api/client";
import type { AdviceScorecard as AdviceScorecardT } from "../api/types";

describe("AdviceScorecard", () => {
  afterEach(() => vi.restoreAllMocks());

  it("opens on 20 days and shows dashes, not zeros, while nothing is due", async () => {
    render(<AdviceScorecard />);
    const buy = await screen.findByTestId("advice-row-BUY");
    expect(buy).toHaveTextContent("—");
    expect(buy).not.toHaveTextContent("0%");
    expect(buy).toHaveTextContent("0 of 30 separate calls");
  });

  it("shows the sample size and says it is too small to judge", async () => {
    render(<AdviceScorecard />);
    await screen.findByTestId("advice-row-BUY");
    fireEvent.click(screen.getByRole("button", { name: "5 trading days" }));
    const buy = screen.getByTestId("advice-row-BUY");
    expect(buy).toHaveTextContent("54%");
    expect(buy).toHaveTextContent("13 of 24");
    expect(buy).toHaveTextContent("Not enough data yet: 24 of 30 separate calls, 2 of 10 separate 5-day periods.");
    // HOLD is "doing nothing", so it has no second yardstick.
    expect(screen.getByTestId("advice-row-HOLD")).toHaveTextContent("168 of 251");
  });

  it("explains what right means for each kind of call", async () => {
    render(<AdviceScorecard />);
    expect(await screen.findByText(/Right when the stock beat SPY/)).toBeInTheDocument();
    expect(screen.getByText(/Right when the stock did worse than SPY/)).toBeInTheDocument();
    expect(screen.getByText(/Trading costs and taxes are not counted/)).toBeInTheDocument();
  });

  it("says unavailable when the log can't be read", async () => {
    vi.spyOn(api, "getAdviceScorecard").mockResolvedValue({
      calls_logged: null, actions: null, reason: "The advice log could not be read.", generated_at: "",
    });
    render(<AdviceScorecard />);
    expect(await screen.findByText("Scorecard unavailable")).toBeInTheDocument();
    expect(screen.queryByTestId("advice-scorecard")).toBeNull();
  });

  it("says nothing is saved yet on a new install", async () => {
    const card: AdviceScorecardT = { ...(await api.getAdviceScorecard()), calls_logged: 0, reason: "No calls are saved yet." };
    vi.spyOn(api, "getAdviceScorecard").mockResolvedValue(card);
    render(<AdviceScorecard />);
    expect(await screen.findByText("No calls saved yet")).toBeInTheDocument();
  });
});
