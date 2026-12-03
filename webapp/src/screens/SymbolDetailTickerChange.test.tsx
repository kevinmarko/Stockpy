/**
 * sweep-fixes-webapp sw212 follow-up: useApi's `data` keeps the PREVIOUS
 * ticker's result until the new one settles. Navigating NVDA -> AAPL must show
 * the skeleton, never NVDA's page under the AAPL route.
 */
import { act, render, screen } from "@testing-library/react";
import { createMemoryRouter, RouterProvider } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SymbolDetail } from "./SymbolDetail";
import { api } from "../api/client";

vi.mock("../hooks/useAutoPoll", () => ({ useAutoPoll: () => {} }));

describe("SymbolDetail ticker change", () => {
  afterEach(() => vi.restoreAllMocks());

  it("does not render the previous ticker's data while the new one loads", async () => {
    const real = api.getSymbol.bind(api);
    vi.spyOn(api, "getSymbol").mockImplementation((...args: Parameters<typeof real>) =>
      // NVDA resolves; AAPL never settles, so only stale data could be shown.
      args[0] === "NVDA" ? real(...args) : new Promise(() => {})
    );
    const router = createMemoryRouter(
      [{ path: "/symbol/:ticker", element: <SymbolDetail /> }],
      { initialEntries: ["/symbol/NVDA"] }
    );
    render(<RouterProvider router={router} />);
    expect(await screen.findByRole("heading", { name: "NVDA" })).toBeInTheDocument();
    await act(async () => {
      await router.navigate("/symbol/AAPL");
    });
    expect(screen.queryByRole("heading", { name: "NVDA" })).not.toBeInTheDocument();
  });
});
