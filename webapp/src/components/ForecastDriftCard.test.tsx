/**
 * ForecastDriftCard.test.tsx — Models tab drift card from
 * /observability/summary.forecast_skill_by_symbol: measured rows ranked most
 * degraded first, unmeasured rows counted with their reason (never ranked as
 * "no drift"), the empty shape, loading and error.
 */
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { ForecastDriftCard } from "./ForecastDriftCard";
import { mockForecastSkillBySymbolEmpty } from "../api/mock";
import type { ForecastSkillBySymbol, ForecastSkillSymbolRow } from "../api/types";

function row(symbol: string, decay: number | null, reason: string | null = null): ForecastSkillSymbolRow {
  return {
    symbol,
    pending: 1,
    completed: decay == null ? 3 : 60,
    skill_weights: {},
    n_by_model: {},
    decay_pct: decay,
    decay_reason: reason,
    mc_coverage_n: 0,
    mc_coverage_pct: null,
    mc_nominal_coverage_pct: 90,
    mc_interval_score: null,
    mc_coverage_reason: null,
  };
}

const BY_SYMBOL: ForecastSkillBySymbol = {
  horizon_days: 30,
  window_days: 180,
  min_obs: 30,
  reason: null,
  rows: [row("AAA", -4.2), row("BBB", 7.5), row("CCC", null, "only 3 completed forecasts in the baseline window")],
};

function renderCard(props: Partial<Parameters<typeof ForecastDriftCard>[0]> = {}) {
  return render(
    <MemoryRouter>
      <ForecastDriftCard bySymbol={BY_SYMBOL} loading={false} error={null} status={null} {...props} />
    </MemoryRouter>
  );
}

describe("ForecastDriftCard", () => {
  it("ranks measured symbols most degraded first and lists unmeasured ones with their reason", () => {
    renderCard();
    const rows = screen.getAllByTestId("forecast-drift-row");
    expect(rows.map((r) => r.firstChild?.textContent)).toEqual(["BBB", "AAA"]);
    expect(rows[0]).toHaveTextContent("+7.5%");
    expect(screen.getByTestId("forecast-drift-summary")).toHaveTextContent("2 of 3 symbols measured · 1 getting worse");
    expect(screen.getByTestId("forecast-drift-unmeasured")).toHaveTextContent(
      "CCC: only 3 completed forecasts in the baseline window"
    );
    expect(screen.getByRole("link", { name: /Full table on Mission Control/ })).toHaveAttribute("href", "/observability");
  });

  it("the empty shape shows the backend's reason", () => {
    renderCard({ bySymbol: mockForecastSkillBySymbolEmpty() });
    expect(screen.getByTestId("forecast-drift-empty")).toHaveTextContent(/No forecast history yet/);
    expect(screen.queryByTestId("forecast-drift-row")).toBeNull();
  });

  it("loading and error states", () => {
    const { container, unmount } = renderCard({ bySymbol: null, loading: true });
    expect(container.querySelector(".skeleton")).not.toBeNull();
    unmount();
    renderCard({ bySymbol: null, error: "500 Internal Server Error", status: 500 });
    expect(screen.getByText("500 Internal Server Error")).toBeInTheDocument();
  });

  it("observability read OK but forecast_skill_by_symbol absent: 'not reported by this backend', not 'No response'", () => {
    renderCard({ bySymbol: null, observabilityLoaded: true });
    expect(screen.getByTestId("forecast-drift-not-reported")).toHaveTextContent(
      "Forecast skill not reported by this backend"
    );
    expect(screen.queryByText("No response")).toBeNull();
  });
});
