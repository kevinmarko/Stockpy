import React, { useMemo } from "react";
import {
  FlaskConical,
  Zap,
  Bell,
  ArrowLeftRight,
  Bot,
  ShieldCheck,
  FileText,
  BarChart2,
  Briefcase,
  History,
  Calculator,
  Terminal,
  Target,
  HeartPulse,
  ClipboardCheck,
  LineChart,
  Grid3X3,
  Sliders,
  Microscope,
  Compass,
  Scale,
  BrainCircuit,
  TrendingUp,
  Dna,
  Activity,
  Puzzle,
  Search,
  FolderOpen,
  Filter,
  Server,
  Satellite,
  Rocket,
  Monitor,
  Globe,
  Library,
  LayoutTemplate,
  AppWindow,
  CircleHelp,
  Settings,
  Trophy,
  Stethoscope,
} from "lucide-react";
import { useCustomViews } from "./customViews";

/**
 * navigation.tsx — the ONE source of truth for the PWA's navigation.
 *
 * Everything that lists screens reads from here: the desktop Sidebar and the
 * mobile BottomNav/More sheet (components/BottomNavigation.tsx), the section
 * hubs (screens/SectionHub.tsx renders its cards from NAV_ITEMS filtered by
 * section, so a hub can never disagree with the nav again), the command
 * palette's navigation search, and App.tsx's legacy-path redirects
 * (LEGACY_REDIRECTS).
 *
 * Sections (operator-cockpit overhaul, Phase C1):
 *   today      — the cockpit (`/`) and the Activity feed. Activity is the
 *                cockpit's own "what happened" stream, read several times a
 *                day alongside Today, so it sits in the same top group
 *                rather than behind a hub.
 *   trade      — acting on money: agent, approvals, paper broker, holdings,
 *                trade records, commands.        Hub: /trade
 *   strategies — is a strategy sound and calibrated? Landing page: the
 *                tabbed /strategies screen (Phase C2), one tab per item.
 *   research   — Pilots (Browse | Manage tabs), models, forecasts
 *                (Forecasts | Backfill tabs), signals, symbol research.
 *                                                Hub: /research
 *   system     — the platform itself: Mission Control, pipeline, console,
 *                reports, Data Apps, help.       Hub: /system
 *   settings   — the Settings shell (its own rail lists every destination).
 */

export type NavSection = "today" | "trade" | "strategies" | "research" | "system" | "settings";

/** Sections with a landing route of their own (the mobile bar and section headings open it). */
export const HUB_SECTIONS = ["trade", "strategies", "research", "system"] as const;
export type HubSection = (typeof HUB_SECTIONS)[number];

/**
 * Hub sections whose landing page is the card grid (screens/SectionHub.tsx).
 * Strategies is the exception (Phase C2): its landing route is a tabbed
 * screen whose tabs ARE the section's nav items (STRATEGIES_TABS), so the
 * operator lands on content, not on a menu of five cards.
 */
export const CARD_HUB_SECTIONS = ["trade", "research", "system"] as const;
export type CardHubSection = (typeof CARD_HUB_SECTIONS)[number];

export const SECTION_LABEL: Record<NavSection, string> = {
  today: "Today",
  trade: "Trade",
  strategies: "Strategies",
  research: "Research",
  system: "System",
  settings: "Settings",
};

/** Display order of the sections in the desktop Sidebar. */
export const SECTION_ORDER: NavSection[] = ["today", "trade", "strategies", "research", "system", "settings"];

/** Hub route per hub section. */
export const SECTION_ROUTE: Record<HubSection, string> = {
  trade: "/trade",
  strategies: "/strategies",
  research: "/research",
  system: "/system",
};

/**
 * Where a section's heading links to: the hub for hub sections, the cockpit
 * for Today, the Settings shell for Settings.
 */
export const SECTION_HOME: Record<NavSection, string> = {
  today: "/",
  ...SECTION_ROUTE,
  settings: "/settings",
};

/** Section icons (mobile bottom bar + hub headers). Distinct from every item icon. */
export const SECTION_ICON: Record<HubSection, React.ElementType> = {
  trade: ArrowLeftRight,
  strategies: Target,
  research: Microscope,
  system: Server,
};

/** One-line hub subtitles (card hubs only). */
export const SECTION_BLURB: Record<CardHubSection, string> = {
  trade: "Acting on your money: the agent, approvals, paper fills, holdings and the trade record.",
  research: "Pilots, models, forecasts, signals and symbols worth a closer look before you act.",
  system: "The platform and pipeline itself, not a symbol or your money.",
};

/** TAB_HELP key rendered by each card hub's TabGuide (each Strategies tab renders its own screen's guide). */
export const SECTION_HELP_KEY: Record<CardHubSection, string> = {
  trade: "hub-trade",
  research: "hub-research",
  system: "hub-system",
};

/**
 * One tab of a tabbed screen (Phase C2 folds). Each tab has its own URL, so
 * a tab is deep-linkable and survives a reload; `to` is the path the tab
 * button navigates to, `id` the stable key the screen renders it by.
 */
export interface ScreenTab {
  id: string;
  label: string;
  to: string;
}

export interface NavItem {
  to: string;
  label: string;
  ico: React.ElementType;
  match: (p: string) => boolean;
  section: NavSection;
  /** One-line card copy for the section hub (no tunable numbers). */
  description?: string;
  /** Short label when the item is rendered as a tab (the Strategies items). */
  tabLabel?: string;
  /** The item's own screen is tabbed: its tabs (the first is the item's own `to`). */
  tabs?: readonly ScreenTab[];
}

/** Pilots (`/marketplace`): the catalog, and the folded-in Pilots Manager. */
export const PILOTS_TABS: readonly ScreenTab[] = [
  { id: "browse", label: "Browse", to: "/marketplace" },
  { id: "manage", label: "Manage", to: "/marketplace/manage" },
];

/** Forecasts (`/forecast`): the published forecasts, and the folded-in Forecast Backfill. */
export const FORECAST_TABS: readonly ScreenTab[] = [
  { id: "forecasts", label: "Forecasts", to: "/forecast" },
  { id: "backfill", label: "Backfill", to: "/forecast/backfill" },
];

/** Base of the tabbed Strategies screen; one tab per Strategies nav item lives under it. */
export const STRATEGIES_BASE = "/strategies";
const strategiesTab = (id: string) => `${STRATEGIES_BASE}/${id}`;

export const NAV_ITEMS: NavItem[] = [
  // Today
  {
    to: "/",
    label: "Today",
    ico: Zap,
    match: (p) => p === "/" || p === "/today",
    section: "today",
    description: "The operator cockpit: what needs you, system health, today's decisions and the paper track record.",
  },
  {
    to: "/activity",
    label: "Activity",
    ico: Bell,
    match: (p) => p.startsWith("/activity"),
    section: "today",
    description: "The pipeline's own alert feed, Info to Critical, newest first.",
  },
  // Trade
  {
    to: "/agentic",
    label: "Agent",
    ico: Bot,
    match: (p) => p.startsWith("/agentic"),
    section: "trade",
    description: "The Robinhood-backed agent loop: gated order queue, candidate discovery and the decision journal.",
  },
  {
    to: "/live-trade-approvals",
    label: "Live Trade Approvals",
    ico: ShieldCheck,
    match: (p) => p.startsWith("/live-trade-approvals"),
    section: "trade",
    description: "Approve or reject real live-trade proposals; nothing fills without you.",
  },
  {
    to: "/paper-broker",
    label: "Paper Broker",
    ico: FileText,
    match: (p) => p.startsWith("/paper-broker"),
    section: "trade",
    description: "The simulated brokerage: paper cash, positions and fills against real quotes.",
  },
  {
    to: "/portfolio",
    label: "Portfolio",
    ico: BarChart2,
    match: (p) => p.startsWith("/portfolio"),
    section: "trade",
    description: "Your real holdings with unrealized and realized P&L.",
  },
  {
    to: "/trade-history",
    label: "Trade History",
    ico: Briefcase,
    match: (p) => p.startsWith("/trade-history"),
    section: "trade",
    description: "Every closed Robinhood round-trip, rebuilt from your filled orders.",
  },
  {
    to: "/retrospective",
    label: "Retrospective Journal",
    ico: History,
    match: (p) => p.startsWith("/retrospective"),
    section: "trade",
    description: "Post-trade autopsies of closed paper trades: excursions (MAE/MFE) and the entry-time why.",
  },
  {
    to: "/attribution",
    label: "Attribution",
    ico: Calculator,
    match: (p) => p.startsWith("/attribution"),
    section: "trade",
    description: "Where the book's return came from: allocation, selection, factor exposure and hidden concentration.",
  },
  {
    to: "/commands",
    label: "Commands",
    ico: Terminal,
    match: (p) => p.startsWith("/commands"),
    section: "trade",
    description: "Compose any platform CLI command with autocomplete, then copy or run it.",
  },
  // Strategies -- each item is one tab of the tabbed /strategies screen
  // (Phase C2); STRATEGIES_TABS is derived from these entries. Health is the
  // default tab, so it is also the active item on the bare /strategies route.
  {
    to: strategiesTab("health"),
    label: "Strategy Health",
    tabLabel: "Health",
    ico: HeartPulse,
    match: (p) => p === STRATEGIES_BASE || p.startsWith(strategiesTab("health")),
    section: "strategies",
    description: "Each strategy's Deployable verdict against the validation gates.",
  },
  {
    to: strategiesTab("report-card"),
    label: "Strategy Report Card",
    tabLabel: "Report Card",
    ico: ClipboardCheck,
    match: (p) => p.startsWith(strategiesTab("report-card")),
    section: "strategies",
    description: "Each Pilot's validated backtest beside its live paper track record.",
  },
  {
    to: strategiesTab("insights"),
    label: "Strategy Insights",
    tabLabel: "Insights",
    ico: LineChart,
    match: (p) => p.startsWith(strategiesTab("insights")),
    section: "strategies",
    description: "Per-Pilot deep dive: holdings coverage, news coverage and an allocation simulator.",
  },
  {
    // The same screen is also a Settings page at /settings/strategy (in the
    // Settings rail); that path highlights Settings, this one Strategies.
    to: strategiesTab("matrix"),
    label: "Strategy Matrix",
    tabLabel: "Matrix",
    ico: Grid3X3,
    match: (p) => p.startsWith(strategiesTab("matrix")),
    section: "strategies",
    description: "Per-module signal weights and enabled state for the aggregator, plus the meta-label distribution.",
  },
  {
    to: strategiesTab("calibration"),
    label: "Calibration",
    tabLabel: "Calibration",
    ico: Sliders,
    match: (p) => p.startsWith(strategiesTab("calibration")),
    section: "strategies",
    description: "Did the calls work? Stated conviction against the realized win rate.",
  },
  {
    to: strategiesTab("rule-tests"),
    label: "Rule Tests",
    tabLabel: "Rule Tests",
    ico: FlaskConical,
    match: (p) => p.startsWith(strategiesTab("rule-tests")),
    section: "strategies",
    description: "The pre-registered paper rule studies: progress toward each read, arms, entries and adoption controls.",
  },
  {
    to: strategiesTab("experiments"),
    label: "Experiments",
    tabLabel: "Experiments",
    ico: Trophy,
    match: (p) => p.startsWith(strategiesTab("experiments")),
    section: "strategies",
    description: "Every paper sleeve and rule-study arm against its control, with a detail drawer per sleeve.",
  },
  // Research
  {
    to: "/marketplace",
    label: "Pilots",
    ico: Compass,
    // "/pilots/" with the slash: a Pilot's detail page. /marketplace/manage
    // is the Manage tab (the folded-in Pilots Manager).
    match: (p) => p.startsWith("/marketplace") || p.startsWith("/pilots/"),
    section: "research",
    description: "Browse the quant strategy Pilots, Radar and Digest; the Manage tab holds scanners and the queue.",
    tabs: PILOTS_TABS,
  },
  {
    to: "/compare",
    label: "Compare",
    ico: Scale,
    match: (p) => p.startsWith("/compare"),
    section: "research",
    description: "Overlay up to five Pilots and compare their honesty metrics side by side.",
  },
  {
    to: "/models",
    label: "Models",
    ico: BrainCircuit,
    match: (p) => p.startsWith("/models"),
    section: "research",
    description: "The ML model registry: CPCV-validated DSR and PBO, training date and sample size.",
  },
  {
    to: "/forecast",
    label: "Forecasts",
    ico: TrendingUp,
    // /forecast/backfill is the Backfill tab (the folded-in Forecast Backfill).
    match: (p) => p === "/forecast" || p.startsWith("/forecast/"),
    section: "research",
    description: "Multi-horizon forecasts per symbol with Monte Carlo bands; the Backfill tab runs a backfill job.",
    tabs: FORECAST_TABS,
  },
  {
    to: "/signals",
    label: "Signal Breakdown",
    ico: Dna,
    match: (p) => p.startsWith("/signals"),
    section: "research",
    description: "How each signal module scored one symbol and how the scores combined.",
  },
  {
    to: "/sentiment",
    label: "Sentiment Dynamics",
    ico: Activity,
    match: (p) => p.startsWith("/sentiment"),
    section: "research",
    description: "News and social sentiment for one symbol, with volatility persistence and scored headlines.",
  },
  {
    to: "/sector-selection",
    label: "Sector Selection",
    ico: Puzzle,
    match: (p) => p.startsWith("/sector-selection"),
    section: "research",
    description: "Rank upstream and downstream sectors by relevance to a target stock.",
  },
  {
    to: "/research/trends",
    label: "Search Attention",
    ico: Search,
    match: (p) => p.startsWith("/research/trends"),
    section: "research",
    description: "Google search interest for a ticker, shown step by step so you can check the work.",
  },
  {
    to: "/research/diagnostics",
    label: "Diagnostics Bench",
    ico: Stethoscope,
    match: (p) => p.startsWith("/research/diagnostics"),
    section: "research",
    description: "Read-only checks on whether the track record, signals and cost model can be trusted.",
  },
  {
    to: "/data-explorer",
    label: "Data Explorer",
    ico: FolderOpen,
    match: (p) => p.startsWith("/data-explorer"),
    section: "research",
    description: "Recommended picks plus the raw bars, fundamentals and macro snapshot for any symbol.",
  },
  {
    to: "/symbol-screener",
    label: "Symbol Screener",
    ico: Filter,
    match: (p) => p.startsWith("/symbol-screener"),
    section: "research",
    description: "Search or filter FMP's full symbol universe, independent of your watchlist.",
  },
  // System
  {
    to: "/observability",
    label: "Mission Control",
    ico: Satellite,
    match: (p) => p.startsWith("/observability"),
    section: "system",
    description: "Attention summary, risk, equity curve, regime and forecast skill in one place.",
  },
  {
    to: "/pipeline",
    label: "Pipeline",
    ico: Rocket,
    match: (p) => p.startsWith("/pipeline"),
    section: "system",
    description: "The orchestrator daemon's live status, manual run triggers and run history.",
  },
  {
    to: "/console",
    label: "Console",
    ico: Monitor,
    match: (p) => p.startsWith("/console"),
    section: "system",
    description: "One-click launchers for the platform's background jobs, with live logs.",
  },
  {
    to: "/universe",
    label: "Universe Transparency",
    ico: Globe,
    match: (p) => p.startsWith("/universe"),
    section: "system",
    description: "Why each tracked ticker is in the universe, and its operational status.",
  },
  {
    to: "/operations/reports",
    label: "Report Library",
    ico: Library,
    match: (p) => p.startsWith("/operations/reports"),
    section: "system",
    description: "Every generated report: daily HTML, dashboards, briefings and validation reports.",
  },
  {
    to: "/create-data-app",
    label: "Create Data App",
    ico: LayoutTemplate,
    match: (p) => p.startsWith("/create-data-app"),
    section: "system",
    description: "Build a custom view from live widgets and save it as a sidebar shortcut.",
  },
  {
    to: "/help",
    label: "Help & Glossary",
    ico: CircleHelp,
    match: (p) => p.startsWith("/help"),
    section: "system",
    description: "Search the full glossary of terms, metrics and gates every screen's help draws from.",
  },
  // Settings
  {
    to: "/settings",
    label: "Settings",
    ico: Settings,
    // Includes /settings/strategy: there the Strategy Matrix is a Settings
    // page (its Strategies home is the /strategies/matrix tab).
    match: (p) => p.startsWith("/settings"),
    section: "settings",
    description: "Execution mode, data, universe, brokers, flags, tunables and AI.",
  },
];

/** Icon shared by every operator-saved custom view (one icon for the whole family). */
export const CUSTOM_VIEW_ICON: React.ElementType = AppWindow;

/**
 * The Strategies tabs, in nav order: the section's own NAV_ITEMS, so the tab
 * strip and the sidebar can never list different screens.
 */
export const STRATEGIES_TABS: readonly ScreenTab[] = NAV_ITEMS.filter((it) => it.section === "strategies").map(
  (it) => ({ id: it.to.slice(STRATEGIES_BASE.length + 1), label: it.tabLabel ?? it.label, to: it.to })
);

/** Every tab of every tabbed screen (palette targets, redirect-target checks). */
export const ALL_SCREEN_TABS: readonly ScreenTab[] = [...STRATEGIES_TABS, ...PILOTS_TABS, ...FORECAST_TABS];

/**
 * Old paths that moved, as `from -> to`. App.tsx renders one redirect route
 * per entry (`replace`, keeping the query string and hash), so bookmarks and
 * deep links keep working. C1 moved two hubs; C2 folded five screens into
 * tabs. `/forecast/backfill` did not move: it is the Backfill tab's own URL.
 */
export const LEGACY_REDIRECTS: Readonly<Record<string, string>> = {
  "/trading": "/trade",
  "/operations": "/system",
  "/strategy-health": strategiesTab("health"),
  "/strategy-report-card": strategiesTab("report-card"),
  "/strategy-insights": strategiesTab("insights"),
  "/calibration": strategiesTab("calibration"),
  "/pilots-manager": "/marketplace/manage",
};

/** Base paths of the tabbed screens (each renders its tabs under `<base>/:tab`). */
export const TABBED_BASES = [STRATEGIES_BASE, "/marketplace", "/forecast"] as const;

/**
 * The ErrorBoundary key for a path. All tabs of one tabbed screen share a
 * key, so switching tabs does not remount the tab strip (which would drop
 * keyboard focus mid arrow-key navigation). Each tab panel has its own
 * ErrorBoundary keyed by tab, so a crash in one tab still clears on a switch.
 */
export function routeFamilyKey(path: string): string {
  for (const base of TABBED_BASES) {
    if (path === base || path.startsWith(`${base}/`)) return base;
  }
  return path;
}

/**
 * NAV_ITEMS plus one entry per operator-saved custom view (see
 * customViews.ts), each routing to /app/:slug in the System section (next to
 * Create Data App, which makes them). Real, reactive nav injection --
 * `useCustomViews()` is backed by `useSyncExternalStore`, so the Sidebar,
 * BottomNav and the System hub re-render the instant a view is
 * created/renamed/deleted from any screen or browser tab, with no reload.
 */
export function useNavItems(): NavItem[] {
  const { views } = useCustomViews();
  return useMemo(
    () => [
      ...NAV_ITEMS,
      ...views.map(
        (v): NavItem => ({
          to: `/app/${v.slug}`,
          label: v.name,
          ico: CUSTOM_VIEW_ICON,
          match: (p) => p === `/app/${v.slug}`,
          section: "system",
          description: "Your saved Data App.",
        })
      ),
    ],
    [views]
  );
}

/** True when `path` belongs to `section`: one of its items, or its hub. */
export function sectionMatches(items: NavItem[], section: NavSection, path: string): boolean {
  if ((HUB_SECTIONS as readonly string[]).includes(section) && SECTION_ROUTE[section as HubSection] === path) {
    return true;
  }
  return items.some((it) => it.section === section && it.match(path));
}
