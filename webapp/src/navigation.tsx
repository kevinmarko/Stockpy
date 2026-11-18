import React, { useMemo } from "react";
import {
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
  Joystick,
  Scale,
  BrainCircuit,
  TrendingUp,
  CalendarClock,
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
 *   strategies — is a strategy sound and calibrated? Hub: /strategies
 *   research   — Pilots, models, forecasts, signals, symbol research.
 *                                                Hub: /research
 *   system     — the platform itself: Mission Control, pipeline, console,
 *                reports, Data Apps, help.       Hub: /system
 *   settings   — the Settings shell (its own rail lists every destination).
 */

export type NavSection = "today" | "trade" | "strategies" | "research" | "system" | "settings";

/** Sections that have a generic, NAV_ITEMS-driven hub page. */
export const HUB_SECTIONS = ["trade", "strategies", "research", "system"] as const;
export type HubSection = (typeof HUB_SECTIONS)[number];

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

/** One-line hub subtitles. */
export const SECTION_BLURB: Record<HubSection, string> = {
  trade: "Acting on your money: the agent, approvals, paper fills, holdings and the trade record.",
  strategies: "Is each strategy sound, calibrated and earning its weight?",
  research: "Pilots, models, forecasts, signals and symbols worth a closer look before you act.",
  system: "The platform and pipeline itself, not a symbol or your money.",
};

/** TAB_HELP key rendered by each hub's TabGuide. */
export const SECTION_HELP_KEY: Record<HubSection, string> = {
  trade: "hub-trade",
  strategies: "hub-strategies",
  research: "hub-research",
  system: "hub-system",
};

export interface NavItem {
  to: string;
  label: string;
  ico: React.ElementType;
  match: (p: string) => boolean;
  section: NavSection;
  /** One-line card copy for the section hub (no tunable numbers). */
  description?: string;
}

export const NAV_ITEMS: NavItem[] = [
  // Today
  {
    to: "/",
    label: "Today",
    ico: Zap,
    match: (p) => p === "/" || p === "/today",
    section: "today",
    description: "The operator cockpit: what needs you, system health, today's decisions and freeze progress.",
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
  // Strategies
  {
    to: "/strategy-health",
    label: "Strategy Health",
    ico: HeartPulse,
    match: (p) => p.startsWith("/strategy-health"),
    section: "strategies",
    description: "Each strategy's Deployable verdict against the validation gates.",
  },
  {
    to: "/strategy-report-card",
    label: "Strategy Report Card",
    ico: ClipboardCheck,
    match: (p) => p.startsWith("/strategy-report-card"),
    section: "strategies",
    description: "Each Pilot's validated backtest beside its live paper track record.",
  },
  {
    to: "/strategy-insights",
    label: "Strategy Insights",
    ico: LineChart,
    match: (p) => p.startsWith("/strategy-insights"),
    section: "strategies",
    description: "Per-Pilot deep dive: holdings coverage, news coverage and an allocation simulator.",
  },
  {
    to: "/settings/strategy",
    label: "Strategy Matrix",
    ico: Grid3X3,
    match: (p) => p.startsWith("/settings/strategy"),
    section: "strategies",
    description: "Per-module signal weights and enabled state for the aggregator, plus the meta-label distribution.",
  },
  {
    to: "/calibration",
    label: "Calibration",
    ico: Sliders,
    match: (p) => p.startsWith("/calibration"),
    section: "strategies",
    description: "Did the calls work? Stated conviction against the realized win rate.",
  },
  // Research
  {
    to: "/marketplace",
    label: "Pilots",
    ico: Compass,
    // "/pilots/" with the slash: "/pilots-manager" is its own item.
    match: (p) => p.startsWith("/marketplace") || p.startsWith("/pilots/"),
    section: "research",
    description: "Browse the platform's quant strategy Pilots, Today's Radar and the Weekly Digest.",
  },
  {
    to: "/pilots-manager",
    label: "Pilots Manager",
    ico: Joystick,
    match: (p) => p.startsWith("/pilots-manager"),
    section: "research",
    description: "Scanner profiles, realized performance and the execution queue behind the Pilots.",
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
    match: (p) => p === "/forecast",
    section: "research",
    description: "The last run's multi-horizon forecasts per symbol, with Monte Carlo bands and fallback badges.",
  },
  {
    to: "/forecast/backfill",
    label: "Forecast Backfill",
    ico: CalendarClock,
    match: (p) => p.startsWith("/forecast/backfill"),
    section: "research",
    description: "Run a forecast backfill and its meta-labeling step, with live job status.",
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
    // Strategy Matrix lives at /settings/strategy but is a Strategies item.
    match: (p) => p.startsWith("/settings") && !p.startsWith("/settings/strategy"),
    section: "settings",
    description: "Execution mode, data, universe, brokers, flags, tunables and AI.",
  },
];

/** Icon shared by every operator-saved custom view (one icon for the whole family). */
export const CUSTOM_VIEW_ICON: React.ElementType = AppWindow;

/**
 * Old paths that moved, as `from -> to`. App.tsx renders one
 * `<Navigate replace>` route per entry, so bookmarks and deep links keep
 * working. Only hub paths moved in C1; every screen route is unchanged.
 */
export const LEGACY_REDIRECTS: Readonly<Record<string, string>> = {
  "/trading": "/trade",
  "/operations": "/system",
};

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
