/**
 * SingleTrialPboLabel.test.tsx — a single-trial PBO (n_trials <= 1, the
 * validation gate's documented 0.0 convention) is labeled "— (single trial)"
 * on every screen that shows PBO, never rendered as a measured 0.00; a
 * measured ("cpcv") PBO still renders its number. Uses the real mock API,
 * whose fixtures carry both cases (operator decision 2026-11-30;
 * validation/pbo_basis.py).
 */
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StrategyHealth } from "./StrategyHealth";
import { StrategyReportCard } from "./StrategyReportCard";
import { ValidationTrend } from "../components/ValidationTrend";
import { DynamicWeightsBody } from "../components/DynamicWeightsPanel";
import { HonestyRow } from "../components/ui";
import { mockDynamicWeights } from "../api/mock";
import { __resetThresholdsCache } from "../help/thresholds";

const LABEL = "— (single trial)";

function inRouter(node: React.ReactNode) {
  return render(<MemoryRouter>{node}</MemoryRouter>);
}

describe("single-trial PBO is labeled, not shown as a measurement", () => {
  beforeEach(() => __resetThresholdsCache());
  afterEach(() => vi.restoreAllMocks());

  it("Strategy Health: the single-trial card's PBO gate is labeled and neutral", async () => {
    inRouter(<StrategyHealth />);
    const card = await screen.findByTestId("strategy-health-card-macd-trend");
    const chip = within(card).getByText(/^PBO/);
    expect(chip).toHaveTextContent(`PBO ${LABEL}`);
    expect(chip).not.toHaveTextContent("PBO 0.00");
    expect(chip.closest(".badge")).toHaveClass("badge-neutral");
    // A measured PBO elsewhere still renders its number.
    const tf = screen.getByTestId("strategy-health-card-trend-following");
    expect(within(tf).getByText(/^PBO/)).toHaveTextContent("PBO 0.31");
  });

  it("Validation trend table: single-trial row labeled, measured rows numeric", async () => {
    inRouter(<ValidationTrend />);
    const row = await screen.findByTestId("validation-trend-row-macd_trend");
    expect(row).toHaveTextContent(LABEL);
    expect(screen.getByTestId("validation-trend-row-timeseries_momentum")).toHaveTextContent("0.31");
  });

  it("Report Card: the single-trial predicted PBO is labeled, not 0.0%", async () => {
    inRouter(<StrategyReportCard />);
    const row = await screen.findByTestId("report-card-row-new-strategy");
    expect(row).toHaveTextContent(`PBO:${LABEL}`);
    expect(row).not.toHaveTextContent("PBO:0.0%");
    expect(screen.getByTestId("report-card-row-trend-following")).toHaveTextContent("PBO:31.0%");
  });

  it("Strategy Matrix dynamic weights: the single-trial gate PBO is labeled", () => {
    render(<DynamicWeightsBody data={mockDynamicWeights("partial")} />);
    const gate = within(screen.getByTestId("dw-module-dividend_quality")).getByTestId("dw-gate");
    expect(gate).toHaveTextContent(`PBO${LABEL}`);
    const measured = within(screen.getByTestId("dw-module-cross_sectional_momentum")).getByTestId("dw-gate");
    expect(measured).toHaveTextContent("PBO0.87");
  });

  it("Honesty row (Marketplace / Pilot detail): labeled and neutral", () => {
    render(
      <HonestyRow
        h={{ sharpe: 1.01, dsr: 1.0, pbo: 0, pbo_basis: "single_trial", max_drawdown: 0.21, deployable: true }}
      />,
    );
    const badge = screen.getByText(`PBO ${LABEL}`);
    expect(badge).toHaveClass("badge-neutral");
  });

  it("Honesty row: an unknown basis keeps the recorded number", () => {
    render(<HonestyRow h={{ sharpe: 1, dsr: 0.97, pbo: 0.2, max_drawdown: 0.1, deployable: true }} />);
    expect(screen.getByText("PBO 0.20")).toHaveClass("badge-good");
  });
});
