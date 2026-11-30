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
import { api } from "../api/client";
import type { StrategyHealthRow } from "../api/types";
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

// Batch review 13 (br012): a PBO that is null/NaN is unmeasured and failed the
// gate closed. It is never labelled single-trial / "passes by convention",
// even if a stale payload still carries pbo_basis "single_trial".
describe("an unmeasured (null) PBO is never the single-trial convention", () => {
  beforeEach(() => __resetThresholdsCache());
  afterEach(() => vi.restoreAllMocks());

  it("Strategy Health mock: the null-PBO card reads 'PBO —', neutral", async () => {
    inRouter(<StrategyHealth />);
    const card = await screen.findByTestId("strategy-health-card-deep-value");
    const chip = within(card).getByText(/^PBO/);
    expect(chip).toHaveTextContent("PBO —");
    expect(chip).not.toHaveTextContent(LABEL);
    expect(chip.closest(".badge")).toHaveClass("badge-neutral");
  });

  it("Strategy Health GateChip: a stale single_trial basis with a null value is not labelled", async () => {
    const row: StrategyHealthRow = {
      pilot_id: "stale-basis",
      pilot_name: "Stale Basis",
      strategy_id: "macd_trend",
      deployable: false,
      gates: [
        { key: "pbo", label: "PBO", value: null, threshold: 0.5, direction: "below", passed: null },
      ],
      pbo_basis: "single_trial",
      is_options_selling: false,
      stress_gate_passed: true,
      report_date: "2026-07-10",
      trend: [],
      reason: null,
    };
    vi.spyOn(api, "getStrategyHealth").mockResolvedValue([row]);
    inRouter(<StrategyHealth />);
    const card = await screen.findByTestId("strategy-health-card-stale-basis");
    const chip = within(card).getByText(/^PBO/);
    expect(chip).toHaveTextContent("PBO —");
    expect(chip).not.toHaveTextContent(LABEL);
  });

  it("Honesty row: null PBO with a single_trial basis renders '—', not the label", () => {
    render(
      <HonestyRow
        h={{ sharpe: 1.01, dsr: 1.0, pbo: null, pbo_basis: "single_trial", max_drawdown: 0.21, deployable: false }}
      />,
    );
    expect(screen.queryByText(`PBO ${LABEL}`)).toBeNull();
    expect(screen.getByText("PBO —")).toHaveClass("badge-neutral");
  });
});
