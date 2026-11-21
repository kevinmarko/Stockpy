/**
 * DynamicWeightsPanel.test.tsx — the read-only Dynamic weights panel on the
 * Strategy Matrix screen: mode badge + meaning, status, per-module weights /
 * gate / IC / reasons, scope notes; unmeasured values render "—" (never 0);
 * an unavailable block shows its reason; a failed fetch shows the error state.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DynamicWeightsBody, DynamicWeightsPanel, MODE_MEANING } from "./DynamicWeightsPanel";
import { api } from "../api/client";
import { mockDynamicWeights } from "../api/mock";

afterEach(() => vi.restoreAllMocks());

function renderPanel() {
  return render(
    <MemoryRouter>
      <DynamicWeightsPanel />
    </MemoryRouter>,
  );
}

describe("DynamicWeightsBody", () => {
  it("shadow + partial: mode badge, meaning, status, scope notes", () => {
    render(<DynamicWeightsBody data={mockDynamicWeights("partial")} />);
    expect(screen.getByTestId("dw-mode")).toHaveTextContent(/shadow/i);
    expect(screen.getByTestId("dw-status")).toHaveTextContent("partial");
    expect(screen.getByTestId("dw-mode-meaning")).toHaveTextContent(MODE_MEANING.shadow);
    const notes = screen.getByTestId("dw-scope-notes");
    expect(within(notes).getAllByRole("listitem").length).toBe(2);
    expect(notes).toHaveTextContent("IC-only");
  });

  it("renders base / proposed / applied, gate and IC for a measured module", () => {
    render(<DynamicWeightsBody data={mockDynamicWeights("partial")} />);
    const row = screen.getByTestId("dw-module-cross_sectional_momentum");
    expect(within(row).getByTestId("dw-multiplier")).toHaveTextContent("x0.61");
    const weights = within(row).getByTestId("dw-weights");
    expect(weights).toHaveTextContent("base15.0");
    expect(weights).toHaveTextContent("proposed9.1");
    expect(weights).toHaveTextContent("applied15.0");
    const gate = within(row).getByTestId("dw-gate");
    expect(gate).toHaveTextContent("failed");
    expect(gate).toHaveTextContent("PBO0.87");
    expect(gate).toHaveTextContent("MaxDD16%");
    expect(gate).toHaveTextContent("2026-11-15");
    const ic = within(row).getByTestId("dw-ic");
    expect(ic).toHaveTextContent("mean IC-0.180");
    expect(ic).toHaveTextContent("t_NW-2.40");
    expect(ic).toHaveTextContent("n_eff6.1");
    expect(within(row).getByTestId("dw-reasons")).toHaveTextContent("gate failed (PBO 0.867 >= 0.50)");
  });

  it("unmeasured values render an em dash, never 0 or NaN", () => {
    render(<DynamicWeightsBody data={mockDynamicWeights("partial")} />);
    // never-validated gate with null PBO/DSR/Sharpe/MaxDD/run date; immature IC with null t_NW
    const trend = screen.getByTestId("dw-module-aroon_trend");
    const gate = within(trend).getByTestId("dw-gate");
    expect(gate).toHaveTextContent("never validated");
    expect(gate).toHaveTextContent("PBO—");
    expect(gate).toHaveTextContent("Sharpe—");
    expect(gate).toHaveTextContent("run—");
    expect(within(trend).getByTestId("dw-ic")).toHaveTextContent("t_NW—");
    // undefined IC on a pinned module: every IC number is a dash
    const macro = screen.getByTestId("dw-module-macro_regime");
    expect(within(macro).getByText("pinned")).toBeInTheDocument();
    expect(within(macro).getByTestId("dw-gate")).toHaveTextContent("—");
    const ic = within(macro).getByTestId("dw-ic");
    expect(ic).toHaveTextContent("undefined");
    expect(ic).toHaveTextContent("mean IC—");
    expect(ic).toHaveTextContent("n_eff—");
    // a module with a null multiplier and no gate/IC
    const rm = screen.getByTestId("dw-module-regime_multiplier");
    expect(within(rm).getByTestId("dw-multiplier")).toHaveTextContent("x—");
    expect(within(rm).getByTestId("dw-ic")).toHaveTextContent("—");
    const all = screen.getByTestId("dw-modules").textContent ?? "";
    expect(all).not.toMatch(/NaN|undefined%|null/);
  });

  it("mode on: badge and meaning change", () => {
    render(<DynamicWeightsBody data={mockDynamicWeights("ok")} />);
    expect(screen.getByTestId("dw-mode")).toHaveTextContent(/on/i);
    expect(screen.getByTestId("dw-status")).toHaveTextContent("ok");
    expect(screen.getByTestId("dw-mode-meaning")).toHaveTextContent(MODE_MEANING.on);
    expect(screen.queryByTestId("dw-reason")).toBeNull();
    const row = screen.getByTestId("dw-module-cross_sectional_momentum");
    expect(within(row).getByTestId("dw-weights")).toHaveTextContent("applied9.1");
  });

  it("unavailable: shows the reason and no module list", () => {
    render(<DynamicWeightsBody data={mockDynamicWeights("unavailable")} />);
    expect(screen.getByTestId("dw-mode")).toHaveTextContent("mode unknown");
    expect(screen.getByTestId("dw-status")).toHaveTextContent("unavailable");
    expect(screen.getByTestId("dw-reason")).toHaveTextContent(/no dynamic_signal_weights block/);
    expect(screen.queryByTestId("dw-modules")).toBeNull();
    expect(screen.queryByTestId("dw-scope-notes")).toBeNull();
  });
});

describe("DynamicWeightsPanel", () => {
  it("loads from the API and renders the body", async () => {
    vi.spyOn(api, "getDynamicWeights").mockResolvedValue(mockDynamicWeights("partial"));
    renderPanel();
    expect(await screen.findByTestId("dw-mode")).toHaveTextContent(/shadow/i);
    expect(screen.getByRole("heading", { name: "Dynamic weights" })).toBeInTheDocument();
  });

  it("a 404 / failed fetch shows the error state, not an empty table", async () => {
    vi.spyOn(api, "getDynamicWeights").mockRejectedValue(new Error("boom"));
    renderPanel();
    await waitFor(() => expect(screen.queryByTestId("dw-modules")).toBeNull());
    expect(await screen.findByText("boom")).toBeInTheDocument();
    expect(screen.getByText("Couldn't load")).toBeInTheDocument();
  });
});
