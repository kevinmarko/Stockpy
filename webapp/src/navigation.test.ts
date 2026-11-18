/**
 * navigation.test.ts — invariants of the one nav source of truth
 * (navigation.tsx): section taxonomy, unique lucide icons, one-line hub
 * descriptions, unambiguous active-matching, and the legacy redirect table.
 */
import * as lucide from "lucide-react";
import { describe, expect, it } from "vitest";
import {
  CUSTOM_VIEW_ICON,
  HUB_SECTIONS,
  LEGACY_REDIRECTS,
  NAV_ITEMS,
  SECTION_HOME,
  SECTION_ICON,
  SECTION_LABEL,
  SECTION_ORDER,
  SECTION_ROUTE,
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
  });

  it("every item belongs to a known section, and every section has at least one item", () => {
    for (const item of NAV_ITEMS) expect(SECTION_ORDER).toContain(item.section);
    for (const section of SECTION_ORDER) {
      expect(NAV_ITEMS.some((it) => it.section === section), section).toBe(true);
    }
  });

  it.each([
    ["trade", ["Agent", "Live Trade Approvals", "Paper Broker", "Portfolio", "Trade History", "Retrospective Journal", "Attribution", "Commands"]],
    ["strategies", ["Strategy Health", "Strategy Report Card", "Strategy Insights", "Strategy Matrix", "Calibration"]],
    [
      "research",
      [
        "Pilots",
        "Pilots Manager",
        "Compare",
        "Models",
        "Forecasts",
        "Forecast Backfill",
        "Signal Breakdown",
        "Sentiment Dynamics",
        "Sector Selection",
        "Search Attention",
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

  it("Pilots stays active on a pilot detail page but not on Pilots Manager", () => {
    const pilots = NAV_ITEMS.find((it) => it.label === "Pilots")!;
    expect(pilots.match("/pilots/momentum")).toBe(true);
    expect(pilots.match("/pilots-manager")).toBe(false);
  });

  it("/today highlights Today", () => {
    expect(NAV_ITEMS.filter((it) => it.match("/today")).map((it) => it.label)).toEqual(["Today"]);
  });
});

describe("LEGACY_REDIRECTS", () => {
  it("maps the retired hub paths onto the new hubs", () => {
    expect(LEGACY_REDIRECTS).toEqual({ "/trading": "/trade", "/operations": "/system" });
  });

  it("never redirects a path that is still a live nav destination, and every target is real", () => {
    const live = new Set<string>([...NAV_ITEMS.map((it) => it.to), ...Object.values(SECTION_ROUTE)]);
    for (const [from, to] of Object.entries(LEGACY_REDIRECTS)) {
      expect(live.has(from), from).toBe(false);
      expect(live.has(to), to).toBe(true);
    }
  });
});
