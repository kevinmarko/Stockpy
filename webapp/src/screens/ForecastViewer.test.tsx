/**
 * ForecastViewer.test.tsx — the Forecasts screen (forecasting rebuild F6b).
 *
 * Runs against the real mock API (`mockForecastsView` / `mockForecastSummary`),
 * whose fixtures carry one symbol per honesty branch: AAPL populated, MSFT
 * gate-published-naive, JNJ fallback + no band + pre-F3 ledger + no advisory
 * recommendation, AGNC unrecorded horizons + Case A + ledger read error, any
 * other symbol a ledger cold start, ZZZZ an unavailable ledger. Every null
 * must render as "—" / "unavailable" / "not recorded" with its reason, never 0.
 */
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ForecastViewer, summarizeGateOutcomes } from "./ForecastViewer";
import { api } from "../api/client";
import { ApiError } from "../api/types";
import { mockForecastsView } from "../api/mock";
import type { ForecastRow, ForecastsView } from "../api/types";

function renderScreen(path = "/forecast") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <ForecastViewer />
    </MemoryRouter>
  );
}

async function panel() {
  // `?symbol=` mounts the panel at once; wait for /forecasts to resolve too.
  await screen.findByRole("table", { name: "Published forecasts" });
  return within(await screen.findByTestId("forecast-symbol-panel"));
}

describe("ForecastViewer — Forecasts screen (real mock API)", () => {
  beforeEach(() => localStorage.clear());
  afterEach(() => vi.restoreAllMocks());

  it("reads the persisted routes only, never the old refit endpoint", async () => {
    const spy = vi.spyOn(api, "getForecasts");
    renderScreen();
    await screen.findByRole("table", { name: "Published forecasts" });
    expect(spy).toHaveBeenCalled();
    expect("getForecastResult" in api).toBe(false);
  });

  it("renders the universe table, one row per snapshot symbol", async () => {
    renderScreen();
    const table = await screen.findByRole("table", { name: "Published forecasts" });
    for (const sym of ["AAPL", "AGNC", "JNJ", "MSFT"]) {
      expect(within(table).getByRole("button", { name: sym })).toBeInTheDocument();
    }
  });

  it("gate line and z line come from the response, not literals", async () => {
    const base = mockForecastsView();
    vi.spyOn(api, "getForecasts").mockResolvedValue({
      ...base,
      gate: { enabled: true, min_improvement: 0.01, min_obs: 40, window_days: 365 },
    });
    renderScreen();
    const line = await screen.findByTestId("forecast-gate-line");
    expect(line.textContent).toContain("Naive gate: on");
    expect(line.textContent).toContain("1.0%");
    expect(line.textContent).toContain("40 non-overlapping outcomes (forecasts one horizon apart)");
    expect(line.textContent).toContain("365 days");
    expect(screen.getByText(/forecasting rebuild F5 is not built/, { selector: "div" })).toBeInTheDocument();
  });

  it("defaults the symbol panel to the first row and shows what the forecast changed", async () => {
    renderScreen();
    const p = await panel();
    expect(p.getByRole("heading", { name: "AAPL" })).toBeInTheDocument();
    const impact = within(await screen.findByTestId("forecast-impact"));
    expect(impact.getByText(/\+6\.0/)).toBeInTheDocument();
    expect(impact.getByText(/without the forecast: HOLD/)).toBeInTheDocument();
    expect(impact.getByText(/bullish forecast raised the BUY's conviction/)).toBeInTheDocument();
    expect(impact.getByText(/came from the 30-day forecast/)).toBeInTheDocument();
    // z is unavailable with the backend's reason, never a number.
    expect(screen.getByTestId("forecast-z-reason").textContent).toContain("F5 is not built");
  });

  it("AAPL ledger: admitted models and rejected models with their reasons", async () => {
    renderScreen("/forecast?symbol=AAPL");
    const gate = within(await screen.findByTestId("forecast-gate-block"));
    expect(gate.getByText(/admitted arima, holt_winters/)).toBeInTheDocument();
    const rejected = within(gate.getByRole("list", { name: "Rejected models" }));
    expect(rejected.getByText("cnn_lstm").parentElement?.textContent).toContain("retired (archived 2026-12)");
    // The blend-eligible Monte Carlo model is the median since 2026-12.
    expect(rejected.getByText("monte_carlo_median").parentElement?.textContent).toContain("does not beat naive");
    expect(rejected.queryByText("monte_carlo")).not.toBeInTheDocument();
    expect(await screen.findByRole("table", { name: "Skill vs naive" })).toBeInTheDocument();
    expect(screen.getByTestId("forecast-mc-coverage").textContent).toContain("nominal 90%");
  });

  it("AAPL 90d ledger horizon: empty skill and coverage carry their reasons", async () => {
    renderScreen("/forecast?symbol=AAPL");
    const ledger = within(await screen.findByTestId("forecast-ledger"));
    await ledger.findByTestId("forecast-gate-block");
    fireEvent.click(ledger.getByRole("tab", { name: "90d" }));
    const total = within(await ledger.findByTestId("forecast-skill-total-return"));
    expect(await total.findByText(/No skill rows: no completed forecasts in window/)).toBeInTheDocument();
    expect(ledger.getByTestId("forecast-mc-coverage").textContent).toContain("unavailable (insufficient_history");
  });

  // ── both scoring conventions side by side (operator, 2026-11-25) ──────────

  it("AAPL ledger: price-return and total-return scores side by side, clearly labelled", async () => {
    renderScreen("/forecast?symbol=AAPL");
    const ledger = within(await screen.findByTestId("forecast-ledger"));
    const total = within(await ledger.findByTestId("forecast-skill-total-return"));
    const price = within(ledger.getByTestId("forecast-skill-price-return"));
    expect(total.getByText("Total return (incl. dividends)")).toBeInTheDocument();
    expect(price.getByText("Price return")).toBeInTheDocument();
    // The existing table keeps its name; the price-return one sits next to it.
    expect(total.getByRole("table", { name: "Skill vs naive" })).toBeInTheDocument();
    const priceTable = price.getByRole("table", { name: "Skill vs naive, price return" });
    expect(within(priceTable).getByText("monte_carlo")).toBeInTheDocument();
    // The one-line note says what the difference is and that MC forecasts the raw price.
    const note = ledger.getByTestId("forecast-convention-note").textContent ?? "";
    expect(note).toMatch(/Price return/);
    expect(note).toMatch(/total return \(incl\. dividends\)/);
    expect(note).toMatch(/Monte Carlo forecasts the raw price/);
    // MC band coverage: the existing line stays, plus one line per convention.
    expect(ledger.getByTestId("forecast-mc-coverage").textContent).toContain("83% of outcomes inside the band");
    expect(ledger.getByTestId("forecast-mc-coverage-price-return").textContent).toBe(
      "Price return: 86% inside the band (nominal 90%, n = 80)"
    );
    expect(ledger.getByTestId("forecast-mc-coverage-total-return").textContent).toBe(
      "Total return (incl. dividends): 79% inside the band (nominal 90%, n = 84)"
    );
  });

  it("JNJ ledger (degraded): price return has no outcomes yet and shows 'unavailable', never 0", async () => {
    renderScreen("/forecast?symbol=JNJ");
    const ledger = within(await screen.findByTestId("forecast-ledger"));
    const price = within(await ledger.findByTestId("forecast-skill-price-return"));
    expect(price.getByText(/No skill rows: no completed forecasts in window/)).toBeInTheDocument();
    expect(price.queryByRole("table")).toBeNull();
    // Total return still has its rows: one convention missing never blanks the other.
    const total = within(ledger.getByTestId("forecast-skill-total-return"));
    expect(total.getByRole("table", { name: "Skill vs naive" })).toBeInTheDocument();
    const cov = ledger.getByTestId("forecast-mc-coverage-price-return").textContent ?? "";
    expect(cov).toBe("Price return: unavailable (insufficient_history (n=0 < min_obs=5))");
    expect(cov).not.toMatch(/0%/);
    expect(ledger.getByTestId("forecast-mc-coverage-total-return").textContent).toContain("79% inside the band");
  });

  it("AGNC ledger read error: both conventions say unavailable with the reason", async () => {
    renderScreen("/forecast?symbol=AGNC");
    const ledger = within(await screen.findByTestId("forecast-ledger"));
    const price = within(await ledger.findByTestId("forecast-skill-price-return"));
    expect(price.getByText("No skill rows: error.")).toBeInTheDocument();
    expect(ledger.getByTestId("forecast-mc-coverage-price-return").textContent).toBe("Price return: unavailable (error)");
    expect(ledger.getByTestId("forecast-mc-coverage-total-return").textContent).toBe(
      "Total return (incl. dividends): unavailable (error)"
    );
  });

  it("MSFT: the gate published naive — naive badges and a naive gate evaluation", async () => {
    renderScreen("/forecast?symbol=MSFT");
    const p = await panel();
    expect(within(p.getByTestId("forecast-horizon-30")).getByText("naive")).toBeInTheDocument();
    expect(within(p.getByTestId("forecast-horizon-60")).getByText("naive")).toBeInTheDocument();
    // A gated-naive horizon is also flagged Is_Fallback by the engine; only the
    // accurate "naive" badge shows, not "models did not converge".
    expect(within(p.getByTestId("forecast-horizon-30")).queryByText("fallback")).toBeNull();
    expect(within(p.getByTestId("forecast-horizon-10")).queryByText("naive")).toBeNull();
    expect(await screen.findByText(/admits no model \(would fall back to naive\)/)).toBeInTheDocument();
    expect(screen.getByText("None fired.")).toBeInTheDocument();
    expect(screen.getByText(/came from the ATR leg/)).toBeInTheDocument();
  });

  it("JNJ: fallback with no band, unrecorded points, no advisory recommendation, pre-F3 ledger", async () => {
    renderScreen("/forecast?symbol=JNJ");
    const p = await panel();
    const h90 = within(p.getByTestId("forecast-horizon-90"));
    expect(h90.getByText("fallback")).toBeInTheDocument();
    expect(h90.getByText(/no band/)).toBeInTheDocument();
    const impact = within(screen.getByTestId("forecast-impact"));
    expect(impact.getByText(/not recorded/)).toBeInTheDocument();
    expect(impact.queryByText(/^\+?0\.0$/)).toBeNull();
    expect(impact.getByText(/No advisory recommendation recorded/)).toBeInTheDocument();
    expect(impact.getByText(/Not derivable: no active sell zone/)).toBeInTheDocument();
    expect(await screen.findByText(/none recorded \(ledger predates F3/)).toBeInTheDocument();
  });

  it("AGNC: unrecorded horizons render '—' / 'not recorded', Case A label, ledger read error", async () => {
    renderScreen("/forecast?symbol=AGNC");
    const p = await panel();
    const h60 = within(p.getByTestId("forecast-horizon-60"));
    expect(h60.getByText("—")).toBeInTheDocument();
    expect(h60.getByText("not recorded")).toBeInTheDocument();
    expect(screen.getByText(/Case A: a loss plus a bearish 30-day forecast/)).toBeInTheDocument();
    const totalSkill = within(await screen.findByTestId("forecast-skill-total-return"));
    expect(totalSkill.getByText("No skill rows: error.")).toBeInTheDocument();
    expect(screen.getByText(/Evaluation now:/).parentElement?.textContent).toContain("unavailable (error)");
  });

  it("a symbol not in the snapshot: honest notice, no refit, ledger cold start", async () => {
    renderScreen("/forecast?symbol=tsla");
    const p = await panel();
    expect(p.getByRole("heading", { name: "TSLA" })).toBeInTheDocument();
    expect(p.getByText(/not in the latest pipeline snapshot/)).toBeInTheDocument();
    expect(p.queryByTestId("forecast-horizon-30")).toBeNull();
    expect(await screen.findByText("No matured forecast history for this symbol yet.")).toBeInTheDocument();
  });

  it("ZZZZ: the ledger reader is unavailable — reason shown, no table", async () => {
    renderScreen("/forecast?symbol=ZZZZ");
    expect((await screen.findAllByText("forecast ledger unavailable")).length).toBeGreaterThan(0);
    expect(screen.queryByRole("table", { name: "Skill vs naive" })).toBeNull();
  });

  it("empty snapshot: 'No published forecasts' with the backend reason, and no symbol panel", async () => {
    const base = mockForecastsView();
    vi.spyOn(api, "getForecasts").mockResolvedValue({
      ...base,
      as_of: null,
      rows: [],
      reason: "No state snapshot yet — run the pipeline first.",
    });
    renderScreen();
    expect(await screen.findByText("No published forecasts")).toBeInTheDocument();
    expect(screen.getByText("No state snapshot yet — run the pipeline first.")).toBeInTheDocument();
    expect(screen.getByText("Pick a symbol")).toBeInTheDocument();
    expect(screen.queryByTestId("forecast-symbol-panel")).toBeNull();
    // With no rows there is no z_reason to quote; say so instead of inventing one.
    expect(screen.getByText(/not reported by the backend/)).toBeInTheDocument();
  });

  it("a hard error on /forecasts renders the error state with retry", async () => {
    vi.spyOn(api, "getForecasts").mockRejectedValueOnce(new ApiError("boom", 500));
    renderScreen();
    expect(await screen.findByText("Couldn't load")).toBeInTheDocument();
  });

  it("clicking a universe row switches the symbol panel", async () => {
    renderScreen();
    const table = await screen.findByRole("table", { name: "Published forecasts" });
    fireEvent.click(within(table).getByRole("button", { name: "MSFT" }));
    expect((await panel()).getByRole("heading", { name: "MSFT" })).toBeInTheDocument();
  });

  it("changing the range toggle re-fetches bars with the new lookback", async () => {
    const spy = vi.spyOn(api, "getDataBars");
    renderScreen("/forecast?symbol=AAPL");
    await panel();
    await waitFor(() => expect(spy).toHaveBeenCalledWith("AAPL", 63));
    fireEvent.click(screen.getByRole("tab", { name: "1M" }));
    await waitFor(() => expect(spy).toHaveBeenCalledWith("AAPL", 21));
  });

  it("bars-empty fallback: the forecast projection still renders with an honest note", async () => {
    vi.spyOn(api, "getDataBars").mockResolvedValue([]);
    renderScreen("/forecast?symbol=AAPL");
    expect(await screen.findByText(/No price history in the store for this symbol/)).toBeInTheDocument();
  });

  it("a remembered symbol starts the bars and ledger fetches before /forecasts resolves", async () => {
    localStorage.setItem("forecasts:last-symbol", JSON.stringify("MSFT"));
    let release: (v: ForecastsView) => void = () => {};
    vi.spyOn(api, "getForecasts").mockImplementation(() => new Promise<ForecastsView>((res) => (release = res)));
    const summary = vi.spyOn(api, "getForecastSummary");
    const bars = vi.spyOn(api, "getDataBars");
    renderScreen();
    await waitFor(() => expect(summary).toHaveBeenCalledWith("MSFT"));
    await waitFor(() => expect(bars).toHaveBeenCalledWith("MSFT", 63));
    release(mockForecastsView());
    await screen.findByRole("table", { name: "Published forecasts" });
    expect((await panel()).getByRole("heading", { name: "MSFT" })).toBeInTheDocument();
  });

  it("a remembered symbol missing from the snapshot is kept, with the not-in-snapshot notice", async () => {
    localStorage.setItem("forecasts:last-symbol", JSON.stringify("TSLA"));
    renderScreen();
    const p = await panel();
    expect(p.getByRole("heading", { name: "TSLA" })).toBeInTheDocument();
    expect(p.getByText(/not in the latest pipeline snapshot/)).toBeInTheDocument();
  });

  it("with nothing remembered the first row is shown; selecting remembers the symbol", async () => {
    renderScreen();
    expect((await panel()).getByRole("heading", { name: "AAPL" })).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "Published forecasts" });
    fireEvent.click(within(table).getByRole("button", { name: "JNJ" }));
    await waitFor(() => expect(JSON.parse(localStorage.getItem("forecasts:last-symbol") ?? "null")).toBe("JNJ"));
  });

  const gateRows = (gatedFor: (i: number) => boolean | null | undefined, n = 5) => {
    const base = mockForecastsView();
    const rows: ForecastRow[] = Array.from({ length: n }, (_, i) => {
      const g = gatedFor(i);
      return {
        ...base.rows[0],
        symbol: `S${i}`,
        horizons: (g === undefined ? {} : { "30": { ...base.rows[0].horizons["30"], gated_naive: g, is_fallback: g === true } }) as ForecastRow["horizons"],
      };
    });
    return { base, rows };
  };

  it("with the gate enabled, counts models over recorded outcomes and names the unknown", async () => {
    const { base, rows } = gateRows((i) => [false, false, true, null, undefined][i]);
    vi.spyOn(api, "getForecasts").mockResolvedValue({ ...base, rows, gate: { ...base.gate, enabled: true } });
    renderScreen();
    const main = await screen.findByTestId("forecast-gate-summary-main");
    expect(main.textContent).toContain("30d:");
    expect(main.textContent).toContain("a model beat naive for 2 of 3 recorded");
    expect(main.textContent).toContain("naive published for 1");
    expect(main.textContent).toContain("2 unknown");
    expect(main.textContent).toContain("1 fallback");
    expect(main.textContent).not.toContain("would admit");
    expect(screen.queryByTestId("forecast-gate-summary-shadow")).not.toBeInTheDocument();
  });

  it("in shadow the backend records no outcomes: no counts, a pointer to the report instead", async () => {
    const { base, rows } = gateRows(() => null);
    vi.spyOn(api, "getForecasts").mockResolvedValue({ ...base, rows, gate: { ...base.gate, enabled: false } });
    renderScreen();
    const main = await screen.findByTestId("forecast-gate-summary-main");
    expect(main.textContent).toContain("Gate in shadow");
    expect(main.textContent).toContain("forecast_skill_report --gate");
    expect(main.textContent).not.toMatch(/\d+ of \d+/);
    expect(main.textContent).not.toContain("would admit");
  });

  it("with the gate enabled and a horizon with no outcomes, says unavailable instead of 0 of N", async () => {
    const { base, rows } = gateRows(() => undefined);
    vi.spyOn(api, "getForecasts").mockResolvedValue({ ...base, rows, gate: { ...base.gate, enabled: true } });
    renderScreen();
    const main = await screen.findByTestId("forecast-gate-summary-main");
    expect(main.textContent).toContain("gate outcomes unavailable for 30d");
    expect(main.textContent).not.toMatch(/\d+ of \d+/);
  });

  it("summarizeGateOutcomes never counts a missing gate decision as either outcome", () => {
    const base = mockForecastsView();
    const c = base.rows[0].horizons["30"];
    const rows: ForecastRow[] = [
      { ...base.rows[0], horizons: { "30": { ...c, gated_naive: true, is_fallback: true } } },
      { ...base.rows[0], horizons: { "30": { ...c, gated_naive: null } } },
      { ...base.rows[0], horizons: {} },
    ];
    const got = summarizeGateOutcomes(rows, [30]);
    expect(got).toEqual([{ horizon: 30, model: 0, naive: 1, unknown: 2, fallback: 1 }]);
  });
});
