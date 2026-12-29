/**
 * SignalBreakdown.test.tsx — per-module contribution breakdown. Covers the
 * happy path, a null-score module rendering "—" (never a fabricated 0), and the
 * cold-start (no bars) all-null / empty-modules honest state.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SignalBreakdown } from "./SignalBreakdown";
import { api } from "../api/client";

function renderScreen(initialEntry = "/signals") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <SignalBreakdown />
    </MemoryRouter>
  );
}

describe("SignalBreakdown screen (real mock API)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders the module rows and the unproven BUY as "Watch only: not proven"", async () => {
    renderScreen();
    expect(await screen.findByText("timeseries_momentum")).toBeInTheDocument();
    expect(screen.getByText("Watch only: not proven")).toBeInTheDocument();
    expect(screen.queryByText("BUY")).toBeNull();
  });

  it("a module with a null score renders '—', never a fabricated 0", async () => {
    renderScreen();
    // rsi2_mean_reversion carries score:null / contribution:null in the fixture.
    await screen.findByText("rsi2_mean_reversion");
    expect(screen.getAllByText("—").length).toBeGreaterThan(0);
  });

  it("cold-start (no bars) renders the honest empty-modules state", async () => {
    vi.spyOn(api, "getSignalBreakdown").mockResolvedValueOnce({
      symbol: "ZZZZ",
      action: null,
      conviction: null,
      final_score: null,
      modules: [],
    });
    renderScreen();
    expect(
      await screen.findByText(/No signal modules ran for ZZZZ/)
    ).toBeInTheDocument();
  });

  describe("?symbol= cross-screen handoff (Today's Radar click-through)", () => {
    it("preselects the symbol from the query param on first mount", async () => {
      const spy = vi.spyOn(api, "getSignalBreakdown");
      renderScreen("/signals?symbol=NVDA");
      // The default "AAPL" call may or may not fire before the handoff effect
      // runs; what matters is the final resolved symbol is NVDA, not AAPL.
      await screen.findByText("timeseries_momentum");
      expect(spy).toHaveBeenCalledWith("NVDA");
    });

    it("uppercases and trims a lowercase/whitespace-padded query param", async () => {
      const spy = vi.spyOn(api, "getSignalBreakdown");
      renderScreen("/signals?symbol=  nvda  ");
      await screen.findByText("timeseries_momentum");
      expect(spy).toHaveBeenCalledWith("NVDA");
    });

    it("the Symbol box shows the handed-off symbol, not the default it mounted with", async () => {
      renderScreen("/signals?symbol=NVDA");
      await screen.findByText("timeseries_momentum");
      expect((screen.getByLabelText("Symbol") as HTMLInputElement).value).toBe("NVDA");
    });

    it("with no query param, falls back to the default symbol unchanged", async () => {
      const spy = vi.spyOn(api, "getSignalBreakdown");
      renderScreen("/signals");
      await screen.findByText("timeseries_momentum");
      expect(spy).toHaveBeenCalledWith("AAPL");
    });
  });

  describe("Signal driver weights (universe-wide) panel", () => {
    it("renders module rows from the tracked universe, and a null row shows '—' not a fabricated 0", async () => {
      renderScreen();
      // Wait for the async getUniverse -> getSignalImportance chain to
      // resolve and a real row to render, not just the panel's static header.
      const row = await screen.findByText("news_catalyst");
      const panel = row.closest('[data-testid="global-importance-panel"]') as HTMLElement;
      expect(panel).not.toBeNull();
      // The mock fixture's honest-empty row (n_symbols_scored: 0) for this module.
      expect(panel.textContent).toMatch(/—/);
    });

    it("titles the panel accurately and only mentions SHAP to disclaim it, never to claim it", async () => {
      renderScreen();
      await screen.findByText("news_catalyst");
      const heading = screen.getByRole("heading", { name: "Signal driver weights (universe-wide)" });
      expect(heading).toBeInTheDocument();
      // The subtitle is allowed (expected) to mention "SHAP" as part of an
      // explicit disclaimer -- it must never appear as a bare, unqualified
      // label (e.g. a heading reading "SHAP" or "Feature importance").
      expect(screen.getByText(/not a feature-importance or SHAP measure/i)).toBeInTheDocument();
      expect(screen.queryByRole("heading", { name: /SHAP/i })).not.toBeInTheDocument();
    });

    it("an empty tracked universe renders the honest empty state, not a fabricated chart", async () => {
      vi.spyOn(api, "getUniverse").mockResolvedValueOnce({ symbols: [] });
      renderScreen();
      expect(await screen.findByText("No tracked symbols yet — run the pipeline, then reload.")).toBeInTheDocument();
    });
  });

  describe("Export CSV (client-side, G11)", () => {
    const originalCreateObjectURL = URL.createObjectURL;
    const originalRevokeObjectURL = URL.revokeObjectURL;

    beforeEach(() => {
      URL.createObjectURL = vi.fn(() => "blob:mock-url");
      URL.revokeObjectURL = vi.fn();
    });

    afterEach(() => {
      URL.createObjectURL = originalCreateObjectURL;
      URL.revokeObjectURL = originalRevokeObjectURL;
    });

    it("clicking Export CSV downloads a file named after the symbol, no network call", async () => {
      let downloadedName: string | null = null;
      const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (
        this: HTMLAnchorElement
      ) {
        downloadedName = this.download;
      });
      renderScreen();
      const button = await screen.findByTestId("export-signal-breakdown-csv");
      fireEvent.click(button);
      expect(URL.createObjectURL).toHaveBeenCalledTimes(1);
      expect(clickSpy).toHaveBeenCalledTimes(1);
      expect(downloadedName).toBe("signal_breakdown_AAPL.csv");
    });

    it("does not render an export button in the cold-start (no modules) state", async () => {
      vi.spyOn(api, "getSignalBreakdown").mockResolvedValueOnce({
        symbol: "ZZZZ",
        action: null,
        conviction: null,
        final_score: null,
        modules: [],
      });
      renderScreen();
      await screen.findByText(/No signal modules ran for ZZZZ/);
      expect(screen.queryByTestId("export-signal-breakdown-csv")).not.toBeInTheDocument();
    });
  });
});
