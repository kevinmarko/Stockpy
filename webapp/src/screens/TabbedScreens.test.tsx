/**
 * TabbedScreens.test.tsx — the Phase C2 tab folds: Strategies (Health |
 * Report Card | Insights | Matrix | Calibration), Pilots (Browse | Manage)
 * and Forecasts (Forecasts | Backfill).
 *
 * Pins: the tab is in the URL (each tab path selects its tab, a click
 * navigates there); only the active tab mounts, so an inactive tab never
 * fetches; the WAI-ARIA tabs pattern (roles, aria-selected, aria-controls,
 * roving tabindex, Left/Right/Home/End); each tab shows its existing
 * screen's own TabGuide; the Strategies tabs ARE the Strategies nav items
 * (the "hub matches the nav" invariant, in tab form); ?symbol= survives on
 * the Forecasts tab; and an unknown tab redirects to the base path.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ForecastsScreen, PilotsScreen, StrategiesScreen } from "./TabbedScreens";
import { api } from "../api/client";
import { FORECAST_TABS, NAV_ITEMS, PILOTS_TABS, STRATEGIES_TABS } from "../navigation";
import { __resetThresholdsCache } from "../help/thresholds";

function Probe() {
  const loc = useLocation();
  return <div data-testid="probe">{`${loc.pathname}${loc.search}${loc.hash}`}</div>;
}

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/strategies" element={<StrategiesScreen />} />
        <Route path="/strategies/:tab" element={<StrategiesScreen />} />
        <Route path="/marketplace" element={<PilotsScreen />} />
        <Route path="/marketplace/:tab" element={<PilotsScreen />} />
        <Route path="/forecast" element={<ForecastsScreen />} />
        <Route path="/forecast/:tab" element={<ForecastsScreen />} />
        <Route path="*" element={<div data-testid="elsewhere" />} />
      </Routes>
      <Probe />
    </MemoryRouter>
  );
}

const probe = () => screen.getByTestId("probe").textContent;

function tablist(name: string) {
  return screen.getByRole("tablist", { name });
}

function tabNames(name: string) {
  return within(tablist(name))
    .getAllByRole("tab")
    .map((t) => t.textContent);
}

function selectedTab(name: string) {
  return within(tablist(name)).getByRole("tab", { selected: true });
}

beforeEach(() => __resetThresholdsCache());
afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("Strategies tabs", () => {
  it("the tabs are the Strategies nav items, in nav order (tab form of the hub invariant)", () => {
    const items = NAV_ITEMS.filter((it) => it.section === "strategies");
    expect(STRATEGIES_TABS.map((t) => t.to)).toEqual(items.map((it) => it.to));
    renderAt("/strategies");
    expect(tabNames("Strategies views")).toEqual(["Health", "Report Card", "Insights", "Matrix", "Calibration", "Rule Tests", "Experiments"]);
  });

  it("/strategies opens Health without changing the URL, and only that tab mounts (no other tab fetches)", async () => {
    const health = vi.spyOn(api, "getStrategyHealth");
    const card = vi.spyOn(api, "getStrategyReportCard");
    const matrix = vi.spyOn(api, "getStrategyMatrix");
    const calib = vi.spyOn(api, "getCalibrationSummary");
    renderAt("/strategies");
    expect(selectedTab("Strategies views")).toHaveTextContent("Health");
    expect(await screen.findByRole("heading", { name: "Strategy health", level: 1 })).toBeInTheDocument();
    expect(screen.getAllByRole("tabpanel")).toHaveLength(1);
    expect(health).toHaveBeenCalled();
    expect(card).not.toHaveBeenCalled();
    expect(matrix).not.toHaveBeenCalled();
    expect(calib).not.toHaveBeenCalled();
    expect(probe()).toBe("/strategies");
  });

  it.each([
    ["/strategies/health", "Health", "Strategy health", "strategy-health"],
    ["/strategies/report-card", "Report Card", "Strategy Report Card", "strategy-report-card"],
    ["/strategies/insights", "Insights", "Strategy Insights", "strategy-insights"],
    ["/strategies/matrix", "Matrix", "Signal modules", "settings-strategy"],
    ["/strategies/calibration", "Calibration", "Calibration", "calibration"],
  ])("%s selects %s, renders that screen and its own TabGuide", async (path, tab, heading, helpKey) => {
    renderAt(path);
    expect(selectedTab("Strategies views")).toHaveTextContent(tab);
    expect(await screen.findByRole("heading", { name: heading, level: 1 })).toBeInTheDocument();
    expect(screen.getByTestId(`tab-guide-${helpKey}`)).toBeInTheDocument();
    // Exactly one guide: the wrapper adds none of its own.
    expect(document.querySelectorAll(".tab-guide")).toHaveLength(1);
  });

  it("embedded tabs drop their own back links (the tab strip replaces them)", async () => {
    renderAt("/strategies/matrix");
    await screen.findByRole("heading", { name: "Signal modules", level: 1 });
    expect(screen.queryByRole("button", { name: "← Settings" })).not.toBeInTheDocument();
  });

  it("clicking a tab navigates to its URL and swaps the panel", async () => {
    const user = userEvent.setup();
    const calib = vi.spyOn(api, "getCalibrationSummary");
    renderAt("/strategies");
    await user.click(within(tablist("Strategies views")).getByRole("tab", { name: "Calibration" }));
    expect(probe()).toBe("/strategies/calibration");
    expect(selectedTab("Strategies views")).toHaveTextContent("Calibration");
    expect(await screen.findByRole("heading", { name: "Calibration", level: 1 })).toBeInTheDocument();
    expect(calib).toHaveBeenCalled();
    expect(screen.queryByRole("heading", { name: "Strategy health", level: 1 })).not.toBeInTheDocument();
  });

  it("follows the WAI-ARIA tabs pattern: roving tabindex, aria-controls / aria-labelledby", () => {
    renderAt("/strategies/insights");
    const tabs = within(tablist("Strategies views")).getAllByRole("tab");
    const panel = screen.getByRole("tabpanel");
    for (const t of tabs) {
      const selected = t.getAttribute("aria-selected") === "true";
      expect(t).toHaveAttribute("tabindex", selected ? "0" : "-1");
      expect(t).toHaveAttribute("aria-controls", panel.id);
    }
    expect(panel).toHaveAttribute("aria-labelledby", selectedTab("Strategies views").id);
  });

  it("keyboard: ArrowRight/ArrowLeft move focus and the URL (wrapping), Home/End jump to the ends", async () => {
    const user = userEvent.setup();
    renderAt("/strategies");
    const tab = (name: string) => within(tablist("Strategies views")).getByRole("tab", { name });

    await user.tab();
    expect(tab("Health")).toHaveFocus();

    await user.keyboard("{ArrowRight}");
    expect(tab("Report Card")).toHaveFocus();
    expect(probe()).toBe("/strategies/report-card");
    expect(tab("Report Card")).toHaveAttribute("aria-selected", "true");

    await user.keyboard("{ArrowLeft}{ArrowLeft}");
    expect(tab("Experiments")).toHaveFocus();
    expect(probe()).toBe("/strategies/experiments");

    await user.keyboard("{Home}");
    expect(tab("Health")).toHaveFocus();
    expect(probe()).toBe("/strategies/health");

    await user.keyboard("{End}");
    expect(tab("Experiments")).toHaveFocus();
    expect(probe()).toBe("/strategies/experiments");
  });

  it("an unknown tab redirects (replace) to /strategies", async () => {
    renderAt("/strategies/no-such-tab");
    await waitFor(() => expect(probe()).toBe("/strategies"));
    expect(selectedTab("Strategies views")).toHaveTextContent("Health");
  });
});

describe("Pilots tabs (Browse | Manage)", () => {
  it("/marketplace is Browse; the Manage tab's endpoints are not called", async () => {
    const queue = vi.spyOn(api, "getExecutionQueue");
    const realized = vi.spyOn(api, "getRealized");
    renderAt("/marketplace");
    expect(tabNames("Pilots views")).toEqual(PILOTS_TABS.map((t) => t.label));
    expect(selectedTab("Pilots views")).toHaveTextContent("Browse");
    expect(await screen.findByRole("heading", { name: "Pilots", level: 1 })).toBeInTheDocument();
    expect(screen.getByTestId("tab-guide-pilots")).toBeInTheDocument();
    expect(queue).not.toHaveBeenCalled();
    expect(realized).not.toHaveBeenCalled();
  });

  it("/marketplace/manage renders the Pilots Manager and its guide, without mounting Browse", async () => {
    const pilots = vi.spyOn(api, "listPilots");
    renderAt("/marketplace/manage");
    expect(selectedTab("Pilots views")).toHaveTextContent("Manage");
    expect(await screen.findByRole("heading", { name: "Pilots Manager", level: 1 })).toBeInTheDocument();
    expect(screen.getByTestId("tab-guide-pilots-manager")).toBeInTheDocument();
    expect(pilots).not.toHaveBeenCalled();
  });

  it("clicking Manage then Browse round-trips through the URL", async () => {
    const user = userEvent.setup();
    renderAt("/marketplace");
    await user.click(screen.getByRole("tab", { name: "Manage" }));
    expect(probe()).toBe("/marketplace/manage");
    await user.click(screen.getByRole("tab", { name: "Browse" }));
    expect(probe()).toBe("/marketplace");
  });

  it.each(["/marketplace/browse", "/marketplace/nope"])("%s redirects to /marketplace", async (path) => {
    renderAt(path);
    await waitFor(() => expect(probe()).toBe("/marketplace"));
  });
});

describe("Forecasts tabs (Forecasts | Backfill)", () => {
  it("/forecast?symbol=MSFT keeps the query and the Forecasts tab reads it; Backfill does not fetch", async () => {
    const backfill = vi.spyOn(api, "getForecastBackfill");
    renderAt("/forecast?symbol=MSFT");
    expect(tabNames("Forecasts views")).toEqual(FORECAST_TABS.map((t) => t.label));
    expect(selectedTab("Forecasts views")).toHaveTextContent("Forecasts");
    const panel = within(await screen.findByTestId("forecast-symbol-panel"));
    expect(panel.getByRole("heading", { name: "MSFT" })).toBeInTheDocument();
    expect(probe()).toBe("/forecast?symbol=MSFT");
    expect(backfill).not.toHaveBeenCalled();
  });

  it("/forecast/backfill (the old Forecast Backfill URL) is the Backfill tab, with its own guide", async () => {
    const forecasts = vi.spyOn(api, "getForecasts");
    renderAt("/forecast/backfill");
    expect(selectedTab("Forecasts views")).toHaveTextContent("Backfill");
    expect(await screen.findByRole("heading", { name: /Agentic Forecast Backfill/, level: 1 })).toBeInTheDocument();
    expect(screen.getByTestId("tab-guide-forecast-backfill")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "← Back" })).not.toBeInTheDocument();
    expect(forecasts).not.toHaveBeenCalled();
    expect(probe()).toBe("/forecast/backfill");
  });

  it("keyboard ArrowRight from Forecasts activates Backfill", async () => {
    const user = userEvent.setup();
    renderAt("/forecast");
    await user.tab();
    expect(screen.getByRole("tab", { name: "Forecasts" })).toHaveFocus();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("tab", { name: "Backfill" })).toHaveFocus();
    expect(probe()).toBe("/forecast/backfill");
  });

  it.each(["/forecast/forecasts", "/forecast/nope"])("%s redirects to /forecast", async (path) => {
    renderAt(path);
    await waitFor(() => expect(probe()).toBe("/forecast"));
  });
});
