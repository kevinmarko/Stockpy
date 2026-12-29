/**
 * useApiRefetchMount.screens.test.tsx — screen-level regression tests for the
 * "unmount on every refetch" bug and its entity-safety counterpart.
 *
 * 1. Polled screen (StrategyHealth, `deps = []`): an auto-poll tick calls
 *    `reload()`, which flips `useApi`'s `loading` back to true while `data`
 *    still holds the last response. The content must stay mounted as the SAME
 *    DOM nodes for the whole refetch (it used to be gated on `!loading` and
 *    blank out, losing focus/scroll and flaking node-holding tests).
 * 2. Dependency-driven screen (SignalBreakdown, `deps = [symbol]`): switching
 *    the symbol must NOT keep the previous symbol's breakdown on screen under
 *    the new one while the new fetch is in flight (CONSTRAINT #4) — the screen
 *    gates on `useApi`'s `currentData`, which is null until the new symbol's
 *    response lands.
 *
 * Each refetch is held as a deferred promise, so both assertions run while
 * the request is genuinely in flight (no timing guesses).
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { SignalBreakdown as SignalBreakdownData, StrategyHealthRow } from "../api/types";
import { __resetThresholdsCache } from "../help/thresholds";

// Capture every auto-poll callback so a test can fire a "tick" by hand
// instead of waiting on real intervals/visibility.
const pollCallbacks: Array<() => void> = [];
vi.mock("../hooks/useAutoPoll", () => ({
  useAutoPoll: (cb: () => void) => {
    pollCallbacks.push(cb);
  },
}));

// Imported after vi.mock (hoisted anyway) so both screens get the stub.
import { StrategyHealth } from "./StrategyHealth";
import { SignalBreakdown } from "./SignalBreakdown";

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

describe("refetch keeps content mounted / never shows the previous entity", () => {
  beforeEach(() => {
    pollCallbacks.length = 0;
    __resetThresholdsCache();
  });
  afterEach(() => vi.restoreAllMocks());

  it("StrategyHealth: an auto-poll reload keeps the same DOM nodes mounted while the refetch is in flight", async () => {
    const realRows = await api.getStrategyHealth();
    render(
      <MemoryRouter>
        <StrategyHealth />
      </MemoryRouter>
    );
    const node = await screen.findByText("Trend Follower");

    const pending = deferred<StrategyHealthRow[]>();
    const spy = vi.spyOn(api, "getStrategyHealth").mockImplementation(() => pending.promise);

    // Fire one poll tick for every polled section on the screen.
    act(() => {
      for (const cb of [...pollCallbacks]) cb();
    });
    expect(spy).toHaveBeenCalledTimes(1); // the refetch really is in flight

    // Mid-refetch: still the very same element, still attached.
    expect(node.isConnected).toBe(true);
    expect(screen.getByText("Trend Follower")).toBe(node);

    await act(async () => {
      pending.resolve(realRows);
      await pending.promise;
    });
    expect(screen.getByText("Trend Follower")).toBe(node);
  });

  it("SignalBreakdown: a symbol switch hides the previous symbol's breakdown until the new one resolves", async () => {
    render(
      <MemoryRouter initialEntries={["/signals"]}>
        <SignalBreakdown />
      </MemoryRouter>
    );
    // Default symbol (AAPL) renders from the mock API.
    await screen.findByText("timeseries_momentum");
    expect(screen.getByText("Watch only: not proven")).toBeInTheDocument();

    const pending = deferred<SignalBreakdownData>();
    const spy = vi.spyOn(api, "getSignalBreakdown").mockImplementation(() => pending.promise);

    const input = screen.getByTestId("symbol-input") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "NVDA" } });
    fireEvent.click(screen.getByRole("button", { name: "Load" }));

    await waitFor(() => expect(spy).toHaveBeenCalledWith("NVDA"));

    // In flight for NVDA: AAPL's numbers must be gone, not shown under NVDA.
    expect(screen.queryByText("Watch only: not proven")).not.toBeInTheDocument();
    expect(screen.queryByText("timeseries_momentum")).not.toBeInTheDocument();

    await act(async () => {
      pending.resolve({
        symbol: "NVDA",
        action: "SELL",
        conviction: 0.4,
        final_score: -12,
        modules: [{ name: "nvda_only_module", score: -0.5, weight: 10, contribution: -5 }],
      } as SignalBreakdownData);
      await pending.promise;
    });
    expect(await screen.findByText("SELL")).toBeInTheDocument();
    expect(screen.getByText("nvda_only_module")).toBeInTheDocument();
    expect(screen.queryByText("Watch only: not proven")).not.toBeInTheDocument();
  });
});
