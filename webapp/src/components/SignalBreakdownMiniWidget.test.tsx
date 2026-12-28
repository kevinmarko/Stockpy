/**
 * SignalBreakdownMiniWidget.test.tsx
 *
 * Covers the happy-path render, loading state, error state, and the real
 * empty/cold-start state (never a fabricated 0/placeholder in place of
 * missing signal data -- CONSTRAINT #4). `api` is already the mock
 * (VITE_USE_MOCK default-true) -- we never vi.mock the module; we spy on
 * individual api methods only for the fixtures each test needs, mirroring
 * SentimentMiniChart.test.tsx / StrategyInsights.test.tsx's convention.
 */
import { act, render, screen, waitFor } from "@testing-library/react";
import { Profiler } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SignalBreakdownMiniWidget } from "./SignalBreakdownMiniWidget";
import { api } from "../api/client";
import { ApiError } from "../api/types";
import type { Portfolio, PortfolioPositionView, SignalBreakdown } from "../api/types";

const EMPTY_PORTFOLIO: Portfolio = {
  total_equity: 0,
  buying_power: 0,
  total_unrealized_pl: 0,
  total_dividends: 0,
  position_count: 0,
  positions: [],
  fetched_at: null,
  source: "db",
};

function makePosition(symbol: string): PortfolioPositionView {
  return {
    symbol,
    qty: 1,
    avg_cost: 100,
    current_price: 100,
    market_value: 100,
    unrealized_pl: 0,
    unrealized_pl_pct: 0,
  };
}

function makeBreakdown(overrides: Partial<SignalBreakdown> = {}): SignalBreakdown {
  return {
    symbol: "AAPL",
    action: "BUY",
    conviction: 0.62,
    final_score: 5,
    modules: [
      { name: "cross_sectional_momentum", score: 0.8, weight: 2, contribution: 1.6 },
      { name: "rsi2_mean_reversion", score: -0.3, weight: 1, contribution: -0.3 },
    ],
    ...overrides,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("SignalBreakdownMiniWidget", () => {
  it("renders a real loading state before data arrives", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValue(EMPTY_PORTFOLIO);
    let resolveFn: (v: SignalBreakdown) => void = () => {};
    vi.spyOn(api, "getSignalBreakdown").mockImplementation(
      () => new Promise((res) => { resolveFn = res; })
    );

    const { container } = render(<SignalBreakdownMiniWidget />);

    expect(container.querySelector(".skeleton")).not.toBeNull();
    expect(screen.queryByTestId("signalBreakdown-widget")).not.toBeInTheDocument();

    resolveFn(makeBreakdown());
    expect(await screen.findByTestId("signalBreakdown-widget")).toBeInTheDocument();
  });

  it("renders the header and module bar chart on the happy path, using held positions as the symbol list", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValue({
      ...EMPTY_PORTFOLIO,
      positions: [makePosition("NVDA")],
    });
    const breakdownSpy = vi
      .spyOn(api, "getSignalBreakdown")
      .mockResolvedValue(makeBreakdown({ symbol: "NVDA" }));

    render(<SignalBreakdownMiniWidget />);

    await waitFor(() => {
      const select = screen.getByTestId("signal-breakdown-widget-symbol-select") as HTMLSelectElement;
      expect(select.value).toBe("NVDA");
    });
    expect(await screen.findByTestId("signalBreakdown-widget")).toBeInTheDocument();

    expect(screen.getByText("BUY")).toBeInTheDocument();
    expect(screen.getByText("0.62")).toBeInTheDocument();
    expect(screen.getByText("5")).toBeInTheDocument();
    await waitFor(() => expect(breakdownSpy).toHaveBeenCalledWith("NVDA"));
  });

  it("falls back to the fixed fallback symbols when there are no held positions", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValue(EMPTY_PORTFOLIO);
    vi.spyOn(api, "getSignalBreakdown").mockResolvedValue(makeBreakdown());

    render(<SignalBreakdownMiniWidget />);

    const select = (await screen.findByTestId("signal-breakdown-widget-symbol-select")) as HTMLSelectElement;
    expect(select.value).toBe("AAPL");
    expect(screen.getByText("AAPL")).toBeInTheDocument();
    expect(screen.getByText("MSFT")).toBeInTheDocument();
    expect(screen.getByText("SPY")).toBeInTheDocument();
  });

  it("shows a real error state with Retry on a hard error", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValue(EMPTY_PORTFOLIO);
    const spy = vi
      .spyOn(api, "getSignalBreakdown")
      .mockRejectedValueOnce(new ApiError("boom", 500));

    render(<SignalBreakdownMiniWidget />);

    expect(await screen.findByText("Couldn't load")).toBeInTheDocument();
    expect(screen.getByText("boom")).toBeInTheDocument();
    expect(screen.queryByTestId("signalBreakdown-widget")).not.toBeInTheDocument();

    spy.mockResolvedValueOnce(makeBreakdown());
    screen.getByRole("button", { name: "Retry" }).click();
    expect(await screen.findByTestId("signalBreakdown-widget")).toBeInTheDocument();
  });

  it("shows the real empty/cold-start state (never a fabricated 0) when modules is empty", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValue(EMPTY_PORTFOLIO);
    vi.spyOn(api, "getSignalBreakdown").mockResolvedValue(
      makeBreakdown({ action: null, conviction: null, final_score: null, modules: [] })
    );

    render(<SignalBreakdownMiniWidget />);

    expect(await screen.findByText("No signal data yet")).toBeInTheDocument();
    expect(
      screen.getByText("No scored signal modules for AAPL yet: no usable price, or its newest daily bar is missing. Run the pipeline, then reload.")
    ).toBeInTheDocument();
    expect(screen.queryByTestId("signalBreakdown-widget")).not.toBeInTheDocument();
  });

  it("treats all-null module contributions (no real scored modules) as the empty state, not a blank chart", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValue(EMPTY_PORTFOLIO);
    vi.spyOn(api, "getSignalBreakdown").mockResolvedValue(
      makeBreakdown({
        modules: [
          { name: "cross_sectional_momentum", score: null, weight: 2, contribution: null },
          { name: "rsi2_mean_reversion", score: null, weight: 1, contribution: null },
        ],
      })
    );

    render(<SignalBreakdownMiniWidget />);

    expect(await screen.findByText("No signal data yet")).toBeInTheDocument();
    expect(screen.queryByTestId("signalBreakdown-widget")).not.toBeInTheDocument();
  });
  it("the Symbol select and the shown data never disagree while holdings replace the fallback list", async () => {
    // Regression for an intermittent failure: the selection used to be fixed
    // up in a useEffect one render AFTER `symbols` changed. In that render the
    // <select> already showed the new first option (NVDA) while the panel
    // still showed the fallback symbol's (AAPL) data. act() runs that effect
    // before the test can look, so a <Profiler> checks the DOM at EVERY
    // commit (onRender runs synchronously during the commit, after the DOM
    // has been updated).
    let releasePortfolio!: () => void;
    vi.spyOn(api, "getPortfolio").mockImplementation(
      () => new Promise((res) => {
        releasePortfolio = () => res({ ...EMPTY_PORTFOLIO, positions: [makePosition("NVDA")] });
      }),
    );
    vi.spyOn(api, "getSignalBreakdown").mockImplementation((sym: string) =>
      Promise.resolve(makeBreakdown({ symbol: sym })),
    );

    const mismatches: string[] = [];
    let root: HTMLElement | null = null;
    const check = () => {
      if (!root) return;
      const select = root.querySelector(
        '[data-testid="signal-breakdown-widget-symbol-select"]',
      ) as HTMLSelectElement | null;
      const caption = root.textContent?.match(/for ([A-Z]+)\./)?.[1];
      if (select && caption && select.value !== caption) {
        mismatches.push(`select=${select.value} data=${caption}`);
      }
    };
    const { container } = render(
      <Profiler id="sbmw" onRender={check}>
        <SignalBreakdownMiniWidget />
      </Profiler>,
    );
    root = container;
    // Fallback symbol's breakdown is on screen first.
    expect(await screen.findByText(/for AAPL\./)).toBeInTheDocument();

    await act(async () => { releasePortfolio(); });
    expect(await screen.findByText(/for NVDA\./)).toBeInTheDocument();

    expect(mismatches).toEqual([]);
  });
});
