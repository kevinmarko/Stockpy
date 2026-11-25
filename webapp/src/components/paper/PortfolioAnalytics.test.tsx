/**
 * PortfolioAnalytics.test.tsx — KPI row + analysis band of the paper portfolio
 * workbench, rendered from the MOCK_PAPER_PORTFOLIO fixture.
 */
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PortfolioAnalytics } from "./PortfolioAnalytics";
import { MOCK_PAPER_PORTFOLIO, MOCK_PAPER_PORTFOLIO_ERROR } from "../../api/mock";
import type { PaperPortfolioResponse } from "../../api/types";
import { fmtPct, fmtSignedUsd, fmtUsd } from "../../format";

const D = MOCK_PAPER_PORTFOLIO;

describe("PortfolioAnalytics", () => {
  it("shows KPI values from the fixture", () => {
    render(<PortfolioAnalytics data={D} />);
    const kpis = within(screen.getByTestId("portfolio-kpis"));
    // Equity and cash live in the screen's account strip, not here.
    expect(kpis.queryByText("Equity")).not.toBeInTheDocument();
    expect(kpis.getByText(fmtUsd(D.account!.net_exposure))).toBeInTheDocument();
    expect(kpis.getByText(fmtUsd(D.account!.gross_exposure))).toBeInTheDocument();
    expect(kpis.getByText(fmtSignedUsd(D.unrealized_pl))).toBeInTheDocument();
    expect(kpis.getByText(fmtSignedUsd(D.realized.realized_pnl))).toBeInTheDocument();
    expect(kpis.getByText(new RegExp(`win rate ${fmtPct(D.realized.win_rate, 1, { fromFraction: true })}`))).toBeInTheDocument();
    expect(kpis.getByText(`${D.track_record.closed} of ${D.track_record.target}`)).toBeInTheDocument();
    expect(kpis.getByText(`${fmtPct(D.account!.net_pct, 1, { fromFraction: true })} of equity`)).toBeInTheDocument();
  });

  it("notes unpriced positions as excluded from unrealized P&L", () => {
    render(<PortfolioAnalytics data={D} />);
    expect(D.unpriced_positions).toBe(1);
    expect(screen.getByText("1 position unpriced, excluded")).toBeInTheDocument();
  });

  it("lists main_pipeline first and marks it as counting", () => {
    render(<PortfolioAnalytics data={D} />);
    const rows = screen.getAllByTestId(/^owner-row-/);
    expect(rows[0]).toHaveAttribute("data-testid", "owner-row-main_pipeline");
    expect(within(rows[0]).getByText("counts")).toBeInTheDocument();
    expect(within(rows[1]).queryByText("counts")).toBeNull();
  });

  it("toggles the owner filter: select, then null when already active", () => {
    const onOwnerSelect = vi.fn();
    const { rerender } = render(<PortfolioAnalytics data={D} onOwnerSelect={onOwnerSelect} />);
    fireEvent.click(screen.getByTestId("owner-row-module"));
    expect(onOwnerSelect).toHaveBeenLastCalledWith("module");
    rerender(<PortfolioAnalytics data={D} activeOwner="module" onOwnerSelect={onOwnerSelect} />);
    const row = screen.getByTestId("owner-row-module");
    expect(row).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("owner-row-pilot")).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(row);
    expect(onOwnerSelect).toHaveBeenLastCalledWith(null);
  });

  it("selects a symbol from contributors, detractors and multi-owner rows", () => {
    const onSymbolSelect = vi.fn();
    render(<PortfolioAnalytics data={D} onSymbolSelect={onSymbolSelect} />);
    fireEvent.click(within(screen.getByTestId("contributors")).getByRole("button", { name: /^AM / }));
    expect(onSymbolSelect).toHaveBeenLastCalledWith("AM");
    fireEvent.click(within(screen.getByTestId("detractors")).getByRole("button", { name: /^ABR / }));
    expect(onSymbolSelect).toHaveBeenLastCalledWith("ABR");
    fireEvent.click(within(screen.getByTestId("concentration")).getByRole("button", { name: /^STX, 2 owners/ }));
    expect(onSymbolSelect).toHaveBeenLastCalledWith("STX");
  });

  it("shows only the warning notice for an error response", () => {
    render(<PortfolioAnalytics data={MOCK_PAPER_PORTFOLIO_ERROR} />);
    expect(screen.getByRole("alert")).toHaveTextContent(MOCK_PAPER_PORTFOLIO_ERROR.error!);
    expect(screen.queryByTestId("portfolio-kpis")).toBeNull();
    expect(screen.queryByTestId("owner-allocation")).toBeNull();
  });

  it("renders unavailable, not 0, for null win rate and null closed count", () => {
    const data: PaperPortfolioResponse = {
      ...D,
      realized: { ...D.realized, win_rate: null, main_pipeline: { ...D.realized.main_pipeline, win_rate: null } },
      track_record: { closed: null, target: D.track_record.target, reason: "paper account unreadable" },
    };
    render(<PortfolioAnalytics data={data} />);
    expect(screen.getAllByText(/win rate unavailable/).length).toBeGreaterThan(0);
    expect(screen.getByText(`unavailable of ${D.track_record.target}`)).toBeInTheDocument();
    expect(screen.queryByText(/win rate 0/)).toBeNull();
    expect(screen.queryByText(/^0 of /)).toBeNull();
  });

  it("renders the empty message for empty contributors", () => {
    render(<PortfolioAnalytics data={{ ...D, contributors: [] }} />);
    expect(within(screen.getByTestId("contributors")).getByText("No positions in profit.")).toBeInTheDocument();
    expect(within(screen.getByTestId("detractors")).queryByText("No positions at a loss.")).toBeNull();
  });
  it("lists at most 6 multi-owner symbols, largest first, and counts the rest", () => {
    const many = Array.from({ length: 8 }, (_, k) => ({ symbol: `S${k}`, strategy_ids: ["a", "b"], net_value: (k + 1) * 100 }));
    render(<PortfolioAnalytics data={{ ...D, concentration: { ...D.concentration, multi_owner_symbols: many } }} />);
    expect(screen.getByRole("button", { name: "S7, 2 owners" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "S0, 2 owners" })).not.toBeInTheDocument();
    expect(screen.getByTestId("multi-owner-more")).toHaveTextContent("+2 more");
  });
});
