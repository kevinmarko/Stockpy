import type { ReactNode } from "react";
import { Navigate, useParams } from "react-router";
import { RoutedTabs, type RoutedTab } from "../components/RoutedTabs";
import {
  FORECAST_TABS,
  PILOTS_TABS,
  STRATEGIES_BASE,
  STRATEGIES_TABS,
  type ScreenTab,
} from "../navigation";
import { StrategyHealth } from "./StrategyHealth";
import { StrategyReportCard } from "./StrategyReportCard";
import { StrategyInsights } from "./StrategyInsights";
import { StrategyMatrix } from "./StrategyMatrix";
import { Calibration } from "./Calibration";
import { RuleTests } from "./RuleTests";
import { Experiments } from "./Experiments";
import { Marketplace } from "./Marketplace";
import { PilotsManager } from "./PilotsManager";
import { ForecastViewer } from "./ForecastViewer";
import { ForecastBackfillScreen } from "./ForecastBackfillScreen";

/**
 * TabbedScreens — the Phase C2 tab folds. Each tabbed screen renders the
 * EXISTING screen components as tabs (nothing rewritten), with the tab in the
 * URL:
 *
 *   /strategies[/:tab]   Health (default) | Report Card | Insights | Matrix | Calibration | Rule Tests | Experiments
 *   /marketplace[/:tab]  Browse (default) | Manage   (Manage = the old Pilots Manager)
 *   /forecast[/:tab]     Forecasts (default) | Backfill (= the old Forecast Backfill)
 *
 * The default tab lives at the bare base path, so `/marketplace` and
 * `/forecast` keep their pre-C2 URLs (and `/forecast?symbol=AAPL` keeps its
 * query). An unknown `:tab` redirects (replace) to the base path.
 */

function withRender(tabs: readonly ScreenTab[], render: Record<string, () => ReactNode>): RoutedTab[] {
  return tabs.map((t) => ({ ...t, render: render[t.id] }));
}

const STRATEGY_PANELS: Record<string, () => ReactNode> = {
  health: () => <StrategyHealth embedded />,
  "report-card": () => <StrategyReportCard embedded />,
  insights: () => <StrategyInsights />,
  matrix: () => <StrategyMatrix embedded />,
  calibration: () => <Calibration embedded />,
  "rule-tests": () => <RuleTests />,
  experiments: () => <Experiments />,
};

/** `/strategies` and `/strategies/:tab` — the Strategies section's landing page. */
export function StrategiesScreen() {
  const { tab } = useParams();
  const tabs = withRender(STRATEGIES_TABS, STRATEGY_PANELS);
  const activeId = tab ?? tabs[0].id;
  if (!tabs.some((t) => t.id === activeId) || !STRATEGY_PANELS[activeId]) {
    return <Navigate to={STRATEGIES_BASE} replace />;
  }
  return <RoutedTabs label="Strategies views" tabs={tabs} activeId={activeId} testId="strategies-tabs" />;
}

const PILOT_PANELS: Record<string, () => ReactNode> = {
  browse: () => <Marketplace />,
  manage: () => <PilotsManager />,
};

/** `/marketplace` (Browse) and `/marketplace/manage` (the folded-in Pilots Manager). */
export function PilotsScreen() {
  const { tab } = useParams();
  const tabs = withRender(PILOTS_TABS, PILOT_PANELS);
  const activeId = tab ?? tabs[0].id;
  // The default tab has no path segment of its own: /marketplace/browse is not a URL.
  if (tab === tabs[0].id || !tabs.some((t) => t.id === activeId)) {
    return <Navigate to={tabs[0].to} replace />;
  }
  return <RoutedTabs label="Pilots views" tabs={tabs} activeId={activeId} testId="pilots-tabs" />;
}

const FORECAST_PANELS: Record<string, () => ReactNode> = {
  forecasts: () => <ForecastViewer embedded />,
  backfill: () => <ForecastBackfillScreen embedded />,
};

/** `/forecast` (Forecasts, reads `?symbol=`) and `/forecast/backfill` (the folded-in Forecast Backfill). */
export function ForecastsScreen() {
  const { tab } = useParams();
  const tabs = withRender(FORECAST_TABS, FORECAST_PANELS);
  const activeId = tab ?? tabs[0].id;
  if (tab === tabs[0].id || !tabs.some((t) => t.id === activeId)) {
    return <Navigate to={tabs[0].to} replace />;
  }
  return <RoutedTabs label="Forecasts views" tabs={tabs} activeId={activeId} testId="forecasts-tabs" />;
}
