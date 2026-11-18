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

    expect(await screen.findByTestId("var-es-portfolio-var")).toHaveTextContent("2.14% · $214.00");
    expect(screen.getByTestId("var-es-portfolio-es")).toHaveTextContent("3.18% · $318.00");
    expect(screen.getByTestId("var-es-coverage")).toHaveTextContent(
      "Measured $10,000.00 of $11,500.00 held (87%) — 2 of 3 positions."
    );
    const table = screen.getByTestId("var-es-positions");
    expect(within(table).getByText("AAPL")).toBeInTheDocument();
    expect(within(table).getByText("MSFT")).toBeInTheDocument();
    // Short-history position: listed with its reason, never as $0 VaR.
    const notMeasured = screen.getByTestId("var-es-not-measured");
    expect(within(notMeasured).getByText("RDDT")).toBeInTheDocument();
    expect(within(notMeasured).getByText(/insufficient history: 141 stored daily returns/)).toBeInTheDocument();
    expect(within(table).queryByText("RDDT")).toBeNull();
    // Partial last bar disclosed for MSFT.
    expect(screen.getByTestId("var-es-bar-disclosure")).toHaveTextContent(/MSFT.*2026-11-17.*partial/);
    expect(screen.getByTestId("var-es-provenance")).toHaveTextContent(/5\.2 h old/);
    // Plain-words explanation is on the card itself, not only in a tooltip.
    expect(screen.getByText(/VaR is the loss a bad day should stay under/)).toBeInTheDocument();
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
    expect(await screen.findByTestId("var-es-portfolio-var")).toHaveTextContent("3.47% · $347.00");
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
});
