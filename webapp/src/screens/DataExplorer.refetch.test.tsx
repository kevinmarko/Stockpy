/**
 * DataExplorer.refetch.test.tsx — the refetch-blanking fix (useApi
 * `refreshing`). DataExplorer covers both refetch kinds on one screen:
 *
 * - an auto-poll tick (a reload of the SAME symbol) must keep the fundamentals
 *   table mounted with the last good values, not swap it for a skeleton;
 * - switching to a DIFFERENT symbol must NOT show the previous symbol's
 *   fundamentals under the new symbol's heading while the new fetch is in
 *   flight (CONSTRAINT #4: never present a value for the wrong entity).
 *
 * useAutoPoll is mocked to capture the screen's poll callback so a tick can be
 * fired deterministically; each refetch under test is held as a deferred
 * promise so the in-flight state is observable (an immediately-resolving mock
 * lets act() batch the whole refetch into one commit and hides it).
 */
import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DataExplorer } from "./DataExplorer";
import { api } from "../api/client";
import type { Fundamentals } from "../api/types";

const pollCallbacks: Array<() => void> = [];
vi.mock("../hooks/useAutoPoll", () => ({
  useAutoPoll: (reload: () => void) => {
    pollCallbacks.push(reload);
  },
}));

function fireLatestPoll() {
  pollCallbacks[pollCallbacks.length - 1]();
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((r) => { resolve = r; });
  return { promise, resolve };
}

function renderScreen() {
  return render(
    <MemoryRouter>
      <DataExplorer />
    </MemoryRouter>,
  );
}

describe("DataExplorer refetch (no blanking, no wrong-symbol data)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    pollCallbacks.length = 0;
  });

  it("a poll tick keeps the fundamentals table mounted while the same symbol refetches", async () => {
    const real = api.getDataFundamentals.bind(api);
    const first = await real("AAPL");
    const pending = deferred<Fundamentals>();
    vi.spyOn(api, "getDataFundamentals")
      .mockResolvedValueOnce(first)
      .mockImplementationOnce(() => pending.promise)
      .mockResolvedValue(first);
    renderScreen();
    const cell = await screen.findByText("Trailing PE");

    await act(async () => { fireLatestPoll(); });

    // Refetch in flight: the same table node is still on screen.
    expect(api.getDataFundamentals).toHaveBeenCalledTimes(2);
    expect(cell.isConnected).toBe(true);
    expect(screen.getByText("Trailing PE")).toBe(cell);

    await act(async () => { pending.resolve(first); });
    expect(cell.isConnected).toBe(true);
  });

  it("switching symbol hides the previous symbol's fundamentals until the new symbol's arrive", async () => {
    const real = api.getDataFundamentals.bind(api);
    const aapl = await real("AAPL");
    const pending = deferred<Fundamentals>();
    vi.spyOn(api, "getDataFundamentals")
      .mockResolvedValueOnce(aapl)
      .mockImplementationOnce(() => pending.promise)
      .mockResolvedValue(aapl);
    renderScreen();
    await screen.findByText("Trailing PE");

    await userEvent.click(await screen.findByTestId("rec-btn-NVDA"));

    // The heading now says NVDA; AAPL's values must not be shown under it.
    expect(await screen.findByText("Fundamentals · NVDA")).toBeInTheDocument();
    expect(api.getDataFundamentals).toHaveBeenLastCalledWith("NVDA");
    expect(screen.queryByText("Trailing PE")).not.toBeInTheDocument();

    await act(async () => { pending.resolve(aapl); });
    expect(await screen.findByText("Trailing PE")).toBeInTheDocument();
  });
});
