/**
 * VarEsCard.test.tsx — the Portfolio risk card (GET /risk/var-es).
 * Healthy render, the 95 / 99 % selector, the unavailable shape (reason, no
 * number), the "aggregate failed but positions measured" shape, and loading.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { VarEsCard } from "./VarEsCard";
import { api } from "../api/client";
import { MOCK_VAR_ES, MOCK_VAR_ES_UNAVAILABLE } from "../api/mock";
import type { VarEsResponse } from "../api/types";

describe("VarEsCard", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders portfolio VaR/ES in % and $, coverage, the per-position table and the not-measured list", async () => {
    vi.spyOn(api, "getRiskVarEs").mockResolvedValue(MOCK_VAR_ES);
    render(<VarEsCard />);

    expect(await screen.findByTestId("var-es-portfolio-var")).toHaveTextContent("-1.98% · -$653.50");
    expect(screen.getByTestId("var-es-portfolio-es")).toHaveTextContent("-2.91% · -$960.45");
    expect(screen.getByTestId("var-es-coverage")).toHaveTextContent(
      "Measured $33,005.20 of $38,021.20 held (87%) — 5 of 6 positions."
    );
    const table = screen.getByTestId("var-es-positions");
    expect(within(table).getByText("AAPL")).toBeInTheDocument();
    expect(within(table).getByText("MSFT")).toBeInTheDocument();
    // Short-history position: listed with its reason, never as $0 VaR.
    const notMeasured = screen.getByTestId("var-es-not-measured");
    expect(within(notMeasured).getByText("DUK")).toBeInTheDocument();
    expect(within(notMeasured).getByText(/insufficient history: 141 stored daily returns/)).toBeInTheDocument();
    expect(within(table).queryByText("DUK")).toBeNull();
    // Partial last bar disclosed for NVDA.
    expect(screen.getByTestId("var-es-bar-disclosure")).toHaveTextContent(/NVDA.*2026-11-17.*partial/);
    expect(screen.getByTestId("var-es-provenance")).toHaveTextContent(/1\.0 h old/);
    // Plain-words explanation is on the card itself, not only in a tooltip.
    expect(screen.getByText(/VaR is the loss a bad day should stay under/)).toBeInTheDocument();
  });

  it("every number cell names its column (data-label), so the phone card layout stays readable", async () => {
    vi.spyOn(api, "getRiskVarEs").mockResolvedValue(MOCK_VAR_ES);
    render(<VarEsCard />);
    const rows = await screen.findAllByTestId("var-es-position-row");
    expect(rows).toHaveLength(MOCK_VAR_ES.positions.length);
    for (const row of rows) {
      const labels = Array.from(row.querySelectorAll("td[data-label]")).map((td) => td.getAttribute("data-label"));
      expect(labels).toEqual(["Value", "Weight", "VaR", "ES", "Days"]);
      expect(row.querySelector("td.var-es-sym")).not.toBeNull();
    }
    expect(screen.getByTestId("var-es-positions").querySelector("table")?.className).toContain("var-es-table");
  });

  it("the 99 % selector re-requests at 0.99 and labels the tiles 99 %", async () => {
    const spy = vi.spyOn(api, "getRiskVarEs");
    render(<VarEsCard />);
    await screen.findByTestId("var-es-portfolio-var");
    expect(spy).toHaveBeenLastCalledWith(0.95, 252);

    await userEvent.click(screen.getByRole("tab", { name: "99%" }));
    await waitFor(() => expect(spy).toHaveBeenLastCalledWith(0.99, 252));
    expect(await screen.findByText("1-day VaR (99%)")).toBeInTheDocument();
    // The mock's 99 % book is deeper than its 95 % one (not the same figures relabelled).
    expect(await screen.findByTestId("var-es-portfolio-var")).toHaveTextContent("-3.22% · -$1,062.77");
  });

  it("available:false shows the reason and no number at all", async () => {
    vi.spyOn(api, "getRiskVarEs").mockResolvedValue(MOCK_VAR_ES_UNAVAILABLE);
    render(<VarEsCard />);

    const notice = await screen.findByTestId("var-es-unavailable");
    expect(notice).toHaveTextContent(/no stored Robinhood account snapshot/);
    expect(screen.queryByTestId("var-es-portfolio-var")).toBeNull();
    expect(screen.queryByTestId("var-es-positions")).toBeNull();
    expect(screen.getByTestId("var-es-card").textContent).not.toMatch(/\$\d/);
  });

  it("an aggregate failure still lists the positions that were measured, but no portfolio figure", async () => {
    const partial: VarEsResponse = {
      ...MOCK_VAR_ES,
      available: false,
      reason: "only 180 dates common to every measured position, need 252",
      portfolio: null,
    };
    vi.spyOn(api, "getRiskVarEs").mockResolvedValue(partial);
    render(<VarEsCard />);

    expect(await screen.findByTestId("var-es-unavailable")).toHaveTextContent(/only 180 dates common/);
    expect(screen.queryByTestId("var-es-portfolio-var")).toBeNull();
    expect(within(screen.getByTestId("var-es-positions")).getByText("AAPL")).toBeInTheDocument();
  });

  it("shows a loading skeleton before the response and the cached marker after", async () => {
    let resolve: (v: VarEsResponse) => void = () => {};
    vi.spyOn(api, "getRiskVarEs").mockReturnValue(new Promise((r) => (resolve = r)));
    const { container } = render(<VarEsCard />);
    expect(container.querySelector(".skeleton")).not.toBeNull();
    resolve({ ...MOCK_VAR_ES, cached: true });
    expect(await screen.findByTestId("var-es-provenance")).toHaveTextContent(/cached/);
  });

  describe("honesty disclosures", () => {
    const pos = MOCK_VAR_ES.positions[0]!;
    const withPositions = (positions: VarEsResponse["positions"], over: Partial<VarEsResponse> = {}): VarEsResponse => ({
      ...MOCK_VAR_ES,
      positions,
      ...over,
    });

    it("warns on the headline tiles, naming the symbol and the portfolio window_end, when a position has stale bars", async () => {
      const d = withPositions([{ ...pos, symbol: "OLDX", stale_last_bar_date: "2026-11-02", partial_last_bar_date: null }]);
      vi.spyOn(api, "getRiskVarEs").mockResolvedValue(d);
      render(<VarEsCard />);
      const warn = await screen.findByTestId("var-es-stale-window");
      expect(warn).toHaveTextContent("OLDX");
      expect(warn).toHaveTextContent(d.portfolio!.window_end!);
    });

    it("shows the 'measured part only' caveat when n_included < n_positions even at 100% coverage", async () => {
      const d = withPositions(MOCK_VAR_ES.positions, {
        portfolio: { ...MOCK_VAR_ES.portfolio!, coverage_fraction: 1, n_positions: 6, n_included: 5 },
      });
      vi.spyOn(api, "getRiskVarEs").mockResolvedValue(d);
      render(<VarEsCard />);
      const cov = await screen.findByTestId("var-es-coverage");
      expect(cov).toHaveTextContent("(100%)");
      expect(cov).toHaveTextContent("The dollar figures describe the measured part only.");
    });

    it("shows the caveat when a zero-value position is listed as unavailable even though counts match", async () => {
      const d = withPositions(MOCK_VAR_ES.positions, {
        portfolio: { ...MOCK_VAR_ES.portfolio!, coverage_fraction: 1, n_positions: 5, n_included: 5 },
        unavailable: [{ symbol: "ZERO", market_value: 0, reason: "zero market value" }],
      });
      vi.spyOn(api, "getRiskVarEs").mockResolvedValue(d);
      render(<VarEsCard />);
      expect(await screen.findByTestId("var-es-coverage")).toHaveTextContent("measured part only");
    });

    it("discloses BOTH a partial and a stale bar for one position", async () => {
      const d = withPositions([{ ...pos, symbol: "BOTH", partial_last_bar_date: "2026-11-17", stale_last_bar_date: "2026-11-03" }]);
      vi.spyOn(api, "getRiskVarEs").mockResolvedValue(d);
      render(<VarEsCard />);
      const note = await screen.findByTestId("var-es-bar-disclosure");
      expect(note).toHaveTextContent(/partial, still-forming/);
      expect(note).toHaveTextContent(/2026-11-03.*not current/);
      const table = screen.getByTestId("var-es-positions");
      expect(table).toHaveTextContent("partial bar + old bars");
    });

    it("warns that the positions are as of as_of, not now, when the snapshot is older than 20 h", async () => {
      vi.spyOn(api, "getRiskVarEs").mockResolvedValue({ ...MOCK_VAR_ES, snapshot_age_hours: 26.5 });
      render(<VarEsCard />);
      const warn = await screen.findByTestId("var-es-snapshot-stale");
      expect(warn).toHaveTextContent(/26\.5 h old/);
      expect(warn).toHaveTextContent(/not\s+what you hold now/);
    });

    it("shows no stale-snapshot warning for a fresh snapshot", async () => {
      vi.spyOn(api, "getRiskVarEs").mockResolvedValue({ ...MOCK_VAR_ES, snapshot_age_hours: 1 });
      render(<VarEsCard />);
      await screen.findByTestId("var-es-portfolio-var");
      expect(screen.queryByTestId("var-es-snapshot-stale")).toBeNull();
    });
  });
});
