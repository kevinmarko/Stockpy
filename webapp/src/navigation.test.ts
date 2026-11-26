/**
 * navigation.test.ts — invariants of the one nav source of truth
 * (navigation.tsx): section taxonomy, unique lucide icons, one-line hub
 * descriptions, unambiguous active-matching, the legacy redirect table, and
 * (Phase C2) the tab definitions of the folded screens.
 */
import * as lucide from "lucide-react";
import { describe, expect, it } from "vitest";
import {
  ALL_SCREEN_TABS,
  CARD_HUB_SECTIONS,
  CUSTOM_VIEW_ICON,
  FORECAST_TABS,
  HUB_SECTIONS,
  LEGACY_REDIRECTS,
  NAV_ITEMS,
  PILOTS_TABS,
  SECTION_HOME,
  SECTION_ICON,
  SECTION_LABEL,
  SECTION_ORDER,
  SECTION_ROUTE,
  STRATEGIES_TABS,
  routeFamilyKey,
} from "./navigation";

const LUCIDE_COMPONENTS = new Set<unknown>(Object.values(lucide));

describe("navigation taxonomy", () => {
  it("uses the Today / Trade / Strategies / Research / System (+ Settings) sections, in that order", () => {
    expect(SECTION_ORDER).toEqual(["today", "trade", "strategies", "research", "system", "settings"]);
    expect(SECTION_ORDER.map((s) => SECTION_LABEL[s])).toEqual([
      "Today",
      "Trade",
      "Strategies",
      "Research",
      "System",
      "Settings",
    ]);
    expect(HUB_SECTIONS).toEqual(["trade", "strategies", "research", "system"]);
    // Strategies' landing page is its tabbed screen (C2), not a card hub.
    expect(CARD_HUB_SECTIONS).toEqual(["trade", "research", "system"]);
  });

  it("every item belongs to a known section, and every section has at least one item", () => {
    for (const item of NAV_ITEMS) expect(SECTION_ORDER).toContain(item.section);
    for (const section of SECTION_ORDER) {
      expect(NAV_ITEMS.some((it) => it.section === section), section).toBe(true);
    }
  });

  it.each([
    ["trade", ["Agent", "Live Trade Approvals", "Paper Broker", "Portfolio", "Trade History", "Retrospective Journal", "Attribution", "Commands"]],
    ["strategies", ["Strategy Health", "Strategy Report Card", "Strategy Insights", "Strategy Matrix", "Calibration", "Rule Tests", "Experiments"]],
    [
      "research",
      [
        // C2: Pilots Manager and Forecast Backfill are tabs of Pilots and Forecasts now.
        "Pilots",
        "Compare",
        "Models",
        "Forecasts",
        "Signal Breakdown",
        "Sentiment Dynamics",
        "Sector Selection",
        "Search Attention",
        "Diagnostics Bench",
        "Data Explorer",
        "Symbol Screener",
      ],
    ],
    ["system", ["Mission Control", "Pipeline", "Console", "Universe Transparency", "Report Library", "Create Data App", "Help & Glossary"]],
    ["today", ["Today", "Activity"]],
  ] as const)("the %s section holds exactly the planned screens", (section, labels) => {
    expect(NAV_ITEMS.filter((it) => it.section === section).map((it) => it.label)).toEqual(labels);
  });

  it("nav paths are unique and every hub route is distinct from every item route", () => {
    const paths = NAV_ITEMS.map((it) => it.to);
    expect(new Set(paths).size).toBe(paths.length);
    for (const hub of Object.values(SECTION_ROUTE)) expect(paths).not.toContain(hub);
  });

  it("section headings link somewhere real: a hub, the cockpit or the Settings shell", () => {
    for (const section of SECTION_ORDER) {
      const home = SECTION_HOME[section];
      const isHub = (Object.values(SECTION_ROUTE) as string[]).includes(home);
      expect(isHub || NAV_ITEMS.some((it) => it.to === home), `${section} -> ${home}`).toBe(true);
    }
  });
});

describe("navigation icons", () => {
  it("every item and section icon is a lucide component (no inline SVGs)", () => {
    for (const item of NAV_ITEMS) expect(LUCIDE_COMPONENTS.has(item.ico), item.label).toBe(true);
    for (const ico of Object.values(SECTION_ICON)) expect(LUCIDE_COMPONENTS.has(ico)).toBe(true);
    expect(LUCIDE_COMPONENTS.has(CUSTOM_VIEW_ICON)).toBe(true);
  });

  it("no two nav entries share an icon (items, section icons and the custom-view icon together)", () => {
    const entries: [string, unknown][] = [
      ...NAV_ITEMS.map((it) => [it.label, it.ico] as [string, unknown]),
      ...Object.entries(SECTION_ICON).map(([s, ico]) => [`section:${s}`, ico] as [string, unknown]),
      ["custom views", CUSTOM_VIEW_ICON],
    ];
    const seen = new Map<unknown, string>();
    for (const [label, ico] of entries) {
      expect(seen.has(ico), `${label} reuses the icon of ${seen.get(ico)}`).toBe(false);
      seen.set(ico, label);
    }
  });
});

describe("hub card descriptions", () => {
  it.each(NAV_ITEMS.map((it) => [it.label, it.description] as const))(
    "%s has a one-line description with no numbers",
    (_label, description) => {
      expect(description).toBeTruthy();
      // One line: no newline, short enough for a card.
      expect(description).not.toMatch(/\n/);
      expect(description!.length).toBeLessThanOrEqual(120);
      // No tunable numbers (thresholds belong to live GET /thresholds, not card copy).
      expect(description).not.toMatch(/\d/);
    }
  );
});

describe("active matching", () => {
  it.each(NAV_ITEMS.map((it) => [it.label, it.to] as const))(
    "%s (%s) is the only item active on its own path",
    (label, to) => {
      const active = NAV_ITEMS.filter((it) => it.match(to)).map((it) => it.label);
      expect(active).toEqual([label]);
    }
  );

  it("Pilots stays active on a pilot detail page and on its Manage tab", () => {
    const active = (p: string) => NAV_ITEMS.filter((it) => it.match(p)).map((it) => it.label);
    expect(active("/pilots/momentum")).toEqual(["Pilots"]);
    expect(active("/marketplace/manage")).toEqual(["Pilots"]);
  });

  it.each(ALL_SCREEN_TABS.map((t) => [t.to] as const))("tab path %s highlights exactly one nav item", (to) => {
    expect(NAV_ITEMS.filter((it) => it.match(to))).toHaveLength(1);
  });

  it("the bare /strategies landing route highlights Strategy Health (its default tab)", () => {
    expect(NAV_ITEMS.filter((it) => it.match("/strategies")).map((it) => it.label)).toEqual(["Strategy Health"]);
  });

  it("/settings/strategy (the Matrix inside the Settings shell) highlights Settings, /strategies/matrix the Matrix item", () => {
    expect(NAV_ITEMS.filter((it) => it.match("/settings/strategy")).map((it) => it.label)).toEqual(["Settings"]);
    expect(NAV_ITEMS.filter((it) => it.match("/strategies/matrix")).map((it) => it.label)).toEqual(["Strategy Matrix"]);
  });

  it("/today highlights Today", () => {
    expect(NAV_ITEMS.filter((it) => it.match("/today")).map((it) => it.label)).toEqual(["Today"]);
  });
});

describe("LEGACY_REDIRECTS", () => {
  it("maps the retired hub paths (C1) and the folded screens (C2) onto their new homes", () => {
    expect(LEGACY_REDIRECTS).toEqual({
      "/trading": "/trade",
      "/operations": "/system",
      "/strategy-health": "/strategies/health",
      "/strategy-report-card": "/strategies/report-card",
      "/strategy-insights": "/strategies/insights",
      "/calibration": "/strategies/calibration",
      "/pilots-manager": "/marketplace/manage",
    });
  });

  it("never redirects a path that is still a live destination, and every target is real (a nav item, hub or tab)", () => {
    const live = new Set<string>([
      ...NAV_ITEMS.map((it) => it.to),
      ...Object.values(SECTION_ROUTE),
      ...ALL_SCREEN_TABS.map((t) => t.to),
    ]);
    for (const [from, to] of Object.entries(LEGACY_REDIRECTS)) {
      expect(live.has(from), from).toBe(false);
      expect(live.has(to), to).toBe(true);
    }
  });
});

describe("tabbed screens (Phase C2 folds)", () => {
  it("Strategies tabs are the Strategies nav items, with short labels", () => {
    expect(STRATEGIES_TABS).toEqual([
      { id: "health", label: "Health", to: "/strategies/health" },
      { id: "report-card", label: "Report Card", to: "/strategies/report-card" },
      { id: "insights", label: "Insights", to: "/strategies/insights" },
      { id: "matrix", label: "Matrix", to: "/strategies/matrix" },
      { id: "calibration", label: "Calibration", to: "/strategies/calibration" },
      { id: "rule-tests", label: "Rule Tests", to: "/strategies/rule-tests" },
      { id: "experiments", label: "Experiments", to: "/strategies/experiments" },
    ]);
  });

  it("Pilots and Forecasts keep their pre-C2 URLs as the default tab, and carry their tabs on the nav item", () => {
    expect(PILOTS_TABS.map((t) => t.to)).toEqual(["/marketplace", "/marketplace/manage"]);
    expect(FORECAST_TABS.map((t) => t.to)).toEqual(["/forecast", "/forecast/backfill"]);
    expect(NAV_ITEMS.find((it) => it.label === "Pilots")!.tabs).toBe(PILOTS_TABS);
    expect(NAV_ITEMS.find((it) => it.label === "Forecasts")!.tabs).toBe(FORECAST_TABS);
    for (const it of NAV_ITEMS.filter((i) => i.tabs)) expect(it.tabs![0].to).toBe(it.to);
  });

  it("tab paths are unique and none of them is a redirect source", () => {
    const paths = ALL_SCREEN_TABS.map((t) => t.to);
    expect(new Set(paths).size).toBe(paths.length);
    for (const p of paths) expect(Object.keys(LEGACY_REDIRECTS)).not.toContain(p);
  });

  it("routeFamilyKey groups each tabbed screen's tabs under one ErrorBoundary key", () => {
    expect(routeFamilyKey("/strategies")).toBe("/strategies");
    expect(routeFamilyKey("/strategies/calibration")).toBe("/strategies");
    expect(routeFamilyKey("/marketplace/manage")).toBe("/marketplace");
    expect(routeFamilyKey("/forecast/backfill")).toBe("/forecast");
    // Everything else stays per-path (and look-alike prefixes don't match).
    expect(routeFamilyKey("/pilots/momentum")).toBe("/pilots/momentum");
    expect(routeFamilyKey("/forecasting")).toBe("/forecasting");
    expect(routeFamilyKey("/settings/strategy")).toBe("/settings/strategy");
  });
});
