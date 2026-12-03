/**
 * sweep-fixes-webapp sw212: a background poll reload (useApi sets loading=true)
 * must not swap the loaded page for the skeleton, which would unmount child
 * cards and drop their on-demand results.
 */
import { act, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SymbolDetail } from "./SymbolDetail";
import { api } from "../api/client";

let pollTick: (() => void) | null = null;
vi.mock("../hooks/useAutoPoll", () => ({
  useAutoPoll: (fn: () => void) => {
    pollTick = fn;
  },
}));

describe("SymbolDetail background poll", () => {
  beforeEach(() => {
    pollTick = null;
  });
  afterEach(() => vi.restoreAllMocks());

  it("keeps the loaded page mounted while a poll reload is in flight", async () => {
    const real = api.getSymbol.bind(api);
    let calls = 0;
    vi.spyOn(api, "getSymbol").mockImplementation((...args: Parameters<typeof real>) => {
      calls += 1;
      // First call resolves normally; the poll's reload never settles.
      return calls === 1 ? real(...args) : new Promise(() => {});
    });
    render(
      <MemoryRouter initialEntries={["/symbol/NVDA"]}>
        <Routes>
          <Route path="/symbol/:ticker" element={<SymbolDetail />} />
        </Routes>
      </MemoryRouter>
    );
    expect(await screen.findByRole("heading", { name: "NVDA" })).toBeInTheDocument();
    expect(pollTick).not.toBeNull();
    await act(async () => {
      pollTick!();
    });
    expect(calls).toBeGreaterThanOrEqual(2);
    expect(screen.getByRole("heading", { name: "NVDA" })).toBeInTheDocument();
  });
});
