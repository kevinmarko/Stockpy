/**
 * App.test.tsx — the app shell's navigation wiring (operator-cockpit overhaul,
 * Phase C1): the Settings entry in the nav carries the "update available" and
 * "AI capability needs attention" dots that used to ride on a floating gear
 * button (removed: it covered screen content); the /settings route resolves
 * to the real Settings screen; the mobile BottomNav shows Today, Trade,
 * Strategies, Research plus a "More" button whose sheet groups every screen
 * by section (System / Settings / Today / Trade / Strategies / Research), each
 * heading linking to its hub; the desktop Sidebar's section headings link to
 * the same hubs; and every old path still resolves (LEGACY_REDIRECTS).
 * Phase C2: Strategies lands on its tabbed screen (not a card hub), the five
 * folded paths redirect onto their tabs keeping the query string and hash,
 * and a tab switch keeps the tab strip mounted (route-family ErrorBoundary).
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, useLocation } from "react-router";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "./App";
import { api } from "./api/client";
import type { LlmProviderName, LlmStatus } from "./api/types";
import { writeOnboarding } from "./onboarding";
import { ChatProvider } from "./chat/ChatContext";
import { LEGACY_REDIRECTS, NAV_ITEMS, SECTION_ROUTE } from "./navigation";

const _noCall = (provider: LlmProviderName) => ({
  provider,
  ok: null,
  error_kind: null,
  exception_type: null,
  http_status: null,
  checked_at: null,
  age_seconds: null,
  source: "none" as const,
});

/** A minimal LlmStatus with one auth-rejected capability (attention: true). */
const LLM_ATTENTION: LlmStatus = {
  capabilities: [
    {
      key: "claude_commentary",
      label: "Analyst rationale commentary",
      trigger: "on_demand",
      toggle_key: "LLM_COMMENTARY_ENABLED",
      provider_selector_setting: "LLM_COMMENTARY_RATIONALE_PROVIDER",
      provider_keys: ["ANTHROPIC_API_KEY"],
      active_provider: "claude",
      invalid_provider: "claude",
      enabled: true,
      key_present: true,
      built: true,
      status: "invalid_key",
    },
  ],
  capabilities_source: "test",
  providers: {
    claude: {
      provider: "claude",
      ok: false,
      error_kind: "auth",
      exception_type: "AuthenticationError",
      http_status: 401,
      checked_at: new Date().toISOString(),
      age_seconds: 10,
      source: "last_call",
    },
    gemini: _noCall("gemini"),
    openai: _noCall("openai"),
  },
  providers_source: "test",
  telemetry_note: "note",
  attention: true,
  attention_reason: "invalid_key",
  writable: false,
  writable_note: "AI-capability writes are disabled (LLM_WRITES_ENABLED=false).",
};

let needRefresh = false;

vi.mock("virtual:pwa-register/react", () => ({
  useRegisterSW: (opts?: { onRegisteredSW?: () => void }) => {
    useEffect(() => {
      opts?.onRegisteredSW?.();
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);
    return {
      needRefresh: [needRefresh, vi.fn()],
      offlineReady: [false, vi.fn()],
      updateServiceWorker: vi.fn(),
    };
  },
}));

function renderApp(initialPath = "/") {
  return render(
    <MemoryRouter initialEntries={[initialPath]}>
      <ChatProvider>
        <App />
      </ChatProvider>
    </MemoryRouter>
  );
}

/**
 * `findBy*` options for a wait that crosses a `lazyNamed` route boundary
 * (Settings, SectionHub, Strategies, Pilots…). Those screens are code-split, so
 * the first visit fetches a chunk; with ~200 test files running in parallel that
 * can outlast the 1000 ms `findBy*` default and flake the test. Same 5000 ms the
 * repo uses elsewhere (MarketDataHealth.test.tsx); a pass still returns the
 * moment the element appears, so the bound only matters when the machine is
 * loaded. (Positional form: `findByText(text, {}, LAZY_SCREEN_WAIT)`.)
 */
const LAZY_SCREEN_WAIT = { timeout: 5000 };

describe("App — Settings gear + nav", () => {
  beforeEach(() => {
    // Bypass the onboarding gate so App renders the real shell, not the
    // Onboarding wizard (App.tsx reads this once into useState on mount).
    writeOnboarding({ completed: true });
    Object.defineProperty(navigator, "serviceWorker", {
      value: {},
      configurable: true,
    });
  });

  afterEach(() => {
    needRefresh = false;
    localStorage.clear();
    delete (navigator as { serviceWorker?: unknown }).serviceWorker;
    // restore, not clear: `vi.clearAllMocks()` only wipes call history, so a
    // `vi.spyOn(api, "getLlmStatus").mockResolvedValue(LLM_ATTENTION)` from one
    // test stayed installed for every later one and turned the Settings nav
    // entry's accessible name into "Settings (AI capability needs attention)".
    // Whether a test saw that depended on shuffle order.
    vi.restoreAllMocks();
  });

  it("the sidebar's Settings item navigates to /settings (the floating gear is gone)", async () => {
    const user = userEvent.setup();
    renderApp("/");

    expect(screen.queryByTestId("settings-button")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("sidebar-settings"));

    expect(await screen.findByText("⚙️ General & Execution", {}, LAZY_SCREEN_WAIT)).toBeInTheDocument();
    // No sheet/backdrop scaffold left behind by the old drawer pattern.
    expect(screen.queryByTestId("pwa-status-sheet")).not.toBeInTheDocument();
  });

  it("shows the needRefresh update dot on the Settings nav entry and the mobile More button from any screen", () => {
    needRefresh = true;
    renderApp("/marketplace");
    expect(screen.getByTestId("pwa-update-dot")).toBeInTheDocument();
    expect(screen.getByTestId("pwa-update-dot-more")).toBeInTheDocument();
    expect(screen.getByTestId("sidebar-settings")).toHaveAccessibleName("Settings (update available)");
  });

  it("only one floating button remains (mobile chat), and the desktop chat toggle lives in the sidebar", () => {
    renderApp("/");
    expect(screen.getByTestId("chat-button")).toHaveClass("chat-fab");
    expect(screen.getByTestId("sidebar-chat-button")).toBeInTheDocument();
  });

  it("no update dot when the app is up to date", () => {
    renderApp("/");
    expect(screen.queryByTestId("pwa-update-dot")).not.toBeInTheDocument();
  });

  it("shows the LLM-config dot when an enabled capability needs attention", async () => {
    vi.spyOn(api, "getLlmStatus").mockResolvedValue(LLM_ATTENTION);
    renderApp("/marketplace");
    expect(await screen.findByTestId("llm-config-dot")).toBeInTheDocument();
    expect(screen.getByTestId("llm-config-dot-more")).toBeInTheDocument();
  });

  it("no LLM-config dot in the honest default (attention: false)", async () => {
    const spy = vi.spyOn(api, "getLlmStatus").mockResolvedValue({
      ...LLM_ATTENTION,
      attention: false,
      attention_reason: null,
    });
    renderApp("/marketplace");
    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(screen.queryByTestId("llm-config-dot")).not.toBeInTheDocument();
  });

  it("no LLM-config dot when the fetch fails (absence is not a false alarm)", async () => {
    const spy = vi.spyOn(api, "getLlmStatus").mockRejectedValue(new Error("network down"));
    renderApp("/marketplace");
    await waitFor(() => expect(spy).toHaveBeenCalled());
    expect(screen.queryByTestId("llm-config-dot")).not.toBeInTheDocument();
    // PWA dot mechanism stays independent and unaffected.
    expect(screen.queryByTestId("pwa-update-dot")).not.toBeInTheDocument();
  });

  it("the /settings route resolves directly (deep link)", async () => {
    renderApp("/settings");
    expect(await screen.findByText("⚙️ General & Execution", {}, LAZY_SCREEN_WAIT)).toBeInTheDocument();
  });

  it("the Settings screen's App-status section renders (PwaStatusSection fold-in)", async () => {
    renderApp("/settings");
    expect(await screen.findByText("App status", {}, LAZY_SCREEN_WAIT)).toBeInTheDocument();
  });

  it("BottomNav shows Today, Trade, Strategies, Research plus a More button", () => {
    const { container } = renderApp("/");
    const bottomNav = container.querySelector(".bottom-nav");
    expect(bottomNav).not.toBeNull();
    const items = bottomNav!.querySelectorAll(".nav-item");
    expect(Array.from(items).map((b) => b.textContent)).toEqual(["Today", "Trade", "Strategies", "Research", "More"]);
    // On "/", Today is the active tab.
    expect(within(bottomNav as HTMLElement).getByText("Today").closest("button")).toHaveClass("active");
  });

  it.each([
    ["Trade", "Trade"],
    ["Research", "Research"],
  ])("the %s tab opens its hub and is marked active there", async (tab, heading) => {
    const user = userEvent.setup();
    const { container } = renderApp("/");
    const bottomNav = container.querySelector(".bottom-nav") as HTMLElement;
    await user.click(within(bottomNav).getByText(tab));
    expect(await screen.findByRole("heading", { name: heading, level: 1 }, LAZY_SCREEN_WAIT)).toBeInTheDocument();
    expect(within(bottomNav).getByText(tab).closest("button")).toHaveClass("active");
  });

  it("the Strategies tab opens the tabbed Strategies screen on Health and is marked active there", async () => {
    const user = userEvent.setup();
    const { container } = renderApp("/");
    const bottomNav = container.querySelector(".bottom-nav") as HTMLElement;
    await user.click(within(bottomNav).getByText("Strategies"));
    const tabs = await screen.findByRole("tablist", { name: "Strategies views" }, LAZY_SCREEN_WAIT);
    expect(within(tabs).getByRole("tab", { selected: true })).toHaveTextContent("Health");
    expect(await screen.findByRole("heading", { name: "Strategy health", level: 1 }, LAZY_SCREEN_WAIT)).toBeInTheDocument();
    expect(within(bottomNav).getByText("Strategies").closest("button")).toHaveClass("active");
  });

  it("a screen inside a section lights up that section's tab (Strategy Matrix tab -> Strategies)", () => {
    const { container } = renderApp("/strategies/matrix");
    const bottomNav = container.querySelector(".bottom-nav") as HTMLElement;
    expect(within(bottomNav).getByText("Strategies").closest("button")).toHaveClass("active");
    expect(within(bottomNav).getByText("More").closest("button")).not.toHaveClass("active");
  });

  it("the Strategy Matrix inside the Settings shell (/settings/strategy) is a Settings page: More is active", () => {
    const { container } = renderApp("/settings/strategy");
    const bottomNav = container.querySelector(".bottom-nav") as HTMLElement;
    expect(within(bottomNav).getByText("More").closest("button")).toHaveClass("active");
    expect(within(bottomNav).getByText("Strategies").closest("button")).not.toHaveClass("active");
  });

  it("switching tabs keeps the tab strip mounted, so keyboard focus survives an arrow-key switch", async () => {
    const user = userEvent.setup();
    renderApp("/strategies");
    const tabs = await screen.findByRole("tablist", { name: "Strategies views" }, LAZY_SCREEN_WAIT);
    const health = within(tabs).getByRole("tab", { name: "Health" });
    health.focus();
    await user.keyboard("{ArrowRight}");
    const card = await screen.findByRole("heading", { name: "Strategy Report Card", level: 1 }, LAZY_SCREEN_WAIT);
    expect(card).toBeInTheDocument();
    // Same tablist node (not remounted) and focus on the new tab.
    expect(screen.getByRole("tablist", { name: "Strategies views" })).toBe(tabs);
    expect(within(tabs).getByRole("tab", { name: "Report Card" })).toHaveFocus();
  });

  it("the More sheet groups every screen by section, System and Settings first", async () => {
    const user = userEvent.setup();
    renderApp("/");

    await user.click(screen.getByTestId("more-nav-button"));

    const dialog = await screen.findByRole("dialog", { name: "More sections" });
    const headings = within(dialog)
      .getAllByRole("heading", { level: 3 })
      .map((h) => h.textContent);
    expect(headings).toEqual(["System", "Settings", "Today", "Trade", "Strategies", "Research"]);
    // Every nav item except Today itself (it's on the bar) is in the sheet.
    for (const item of NAV_ITEMS.filter((it) => it.to !== "/")) {
      expect(within(dialog).getByRole("button", { name: item.label })).toBeInTheDocument();
    }
    expect(within(dialog).queryByRole("button", { name: "Today" })).not.toBeInTheDocument();
  });

  it("Pilots is reachable on mobile via More -> Research", async () => {
    const user = userEvent.setup();
    renderApp("/");

    await user.click(screen.getByTestId("more-nav-button"));
    const dialog = await screen.findByRole("dialog", { name: "More sections" });
    await user.click(within(dialog).getByRole("button", { name: "Pilots" }));

    // Landed on the Marketplace/Pilots screen and the sheet is gone.
    expect(
      await screen.findByRole("heading", { name: "Pilots" }, LAZY_SCREEN_WAIT)
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("dialog", { name: "More sections" })
    ).not.toBeInTheDocument();
  });

  it("Settings is reachable from the More sheet", async () => {
    const user = userEvent.setup();
    renderApp("/");

    await user.click(screen.getByTestId("more-nav-button"));
    const dialog = await screen.findByRole("dialog", { name: "More sections" });
    await user.click(within(dialog).getByRole("button", { name: "Settings" }));

    expect(await screen.findByText("⚙️ General & Execution", {}, LAZY_SCREEN_WAIT)).toBeInTheDocument();
    expect(
      screen.queryByRole("dialog", { name: "More sections" })
    ).not.toBeInTheDocument();
  });

  it.each([
    ["trade", "Trade"],
    ["research", "Research"],
    ["system", "System"],
  ])(
    "clicking the %s section heading in the More sheet opens its hub and closes the sheet",
    async (section, hubHeading) => {
      const user = userEvent.setup();
      renderApp("/");

      await user.click(screen.getByTestId("more-nav-button"));
      await screen.findByRole("dialog", { name: "More sections" });
      await user.click(screen.getByTestId(`more-section-${section}`));

      expect(
        await screen.findByRole("heading", { name: hubHeading, level: 1 }, LAZY_SCREEN_WAIT)
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("dialog", { name: "More sections" })
      ).not.toBeInTheDocument();
    }
  );

  it("the More sheet's Strategies heading opens the tabbed Strategies screen", async () => {
    const user = userEvent.setup();
    renderApp("/");
    await user.click(screen.getByTestId("more-nav-button"));
    await screen.findByRole("dialog", { name: "More sections" });
    await user.click(screen.getByTestId("more-section-strategies"));
    expect(await screen.findByRole("tablist", { name: "Strategies views" }, LAZY_SCREEN_WAIT)).toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "More sections" })).not.toBeInTheDocument();
  });

  it("the More sheet's Settings heading opens the Settings shell", async () => {
    const user = userEvent.setup();
    renderApp("/");

    await user.click(screen.getByTestId("more-nav-button"));
    await screen.findByRole("dialog", { name: "More sections" });
    await user.click(screen.getByTestId("more-section-settings"));

    expect(await screen.findByText("⚙️ General & Execution", {}, LAZY_SCREEN_WAIT)).toBeInTheDocument();
  });

  it("desktop Sidebar's Strategies section heading opens the tabbed Strategies screen", async () => {
    const user = userEvent.setup();
    const { container } = renderApp("/");
    const sidebar = container.querySelector(".sidebar") as HTMLElement;
    await user.click(within(sidebar).getByRole("button", { name: "Strategies" }));
    expect(await screen.findByRole("tablist", { name: "Strategies views" }, LAZY_SCREEN_WAIT)).toBeInTheDocument();
  });

  it.each([
    ["Trade", "Trade"],
    ["Research", "Research"],
    ["System", "System"],
  ])(
    "desktop Sidebar's %s section heading is a button that opens its hub",
    async (sectionLabel, hubHeading) => {
      const user = userEvent.setup();
      const { container } = renderApp("/");

      const sidebar = container.querySelector(".sidebar");
      expect(sidebar).not.toBeNull();
      await user.click(within(sidebar as HTMLElement).getByRole("button", { name: sectionLabel }));

      expect(
        await screen.findByRole("heading", { name: hubHeading, level: 1 }, LAZY_SCREEN_WAIT)
      ).toBeInTheDocument();
    }
  );

  it("desktop Sidebar's Settings section heading is plain text (the Settings item below it is the link)", async () => {
    const user = userEvent.setup();
    const { container } = renderApp("/");

    const sidebar = container.querySelector(".sidebar") as HTMLElement;
    // Exactly one "Settings" button: the item, not the heading.
    expect(within(sidebar).getAllByRole("button", { name: "Settings" })).toHaveLength(1);
    const header = within(sidebar).getAllByText("Settings")[0];
    await user.click(header);

    expect(screen.queryByText("⚙️ General & Execution")).not.toBeInTheDocument();
  });
});

/**
 * A probe that outlives any single screen's own loading/empty state -- reads
 * `useLocation()` from the SAME router context App's own <Routes> resolve
 * against, so it catches a route silently falling through the `path="*"`
 * catch-all (Navigate to "/") even on a screen that renders fine either way.
 * This is the regression test for the 5-route corruption described in
 * agile-doodling-rabin.md 1a: wrapping the app in <AutoRefreshProvider>
 * silently renamed /forecast, /forecast/backfill, /sector-selection,
 * /operations/reports and deleted the /help route entirely.
 */
function LocationProbe({ onLocation }: { onLocation: (pathname: string) => void }) {
  const location = useLocation();
  useEffect(() => {
    onLocation(location.pathname);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [location.pathname]);
  return null;
}

describe("App — route table integrity (regression: 5 corrupted route paths)", () => {
  beforeEach(() => {
    writeOnboarding({ completed: true });
    Object.defineProperty(navigator, "serviceWorker", {
      value: {},
      configurable: true,
    });
  });

  afterEach(() => {
    localStorage.clear();
    delete (navigator as { serviceWorker?: unknown }).serviceWorker;
    vi.clearAllMocks();
  });

  it.each(NAV_ITEMS.map((item) => [item.label, item.to] as const))(
    "%s (%s) resolves directly -- not silently redirected via the '*' catch-all to '/'",
    async (_label, to) => {
      let observedPathname: string | null = null;
      render(
        <MemoryRouter initialEntries={[to]}>
          <ChatProvider>
            <App />
            <LocationProbe
              onLocation={(p) => {
                observedPathname = p;
              }}
            />
          </ChatProvider>
        </MemoryRouter>
      );

      await waitFor(() => expect(observedPathname).not.toBeNull());
      expect(observedPathname).toBe(to);
    }
  );
});

/** Renders the app at `path` and resolves with the pathname it settles on. */
async function settledPath(path: string): Promise<string> {
  let observed: string | null = null;
  render(
    <MemoryRouter initialEntries={[path]}>
      <ChatProvider>
        <App />
        <LocationProbe
          onLocation={(p) => {
            observed = p;
          }}
        />
      </ChatProvider>
    </MemoryRouter>
  );
  await waitFor(() => expect(observed).not.toBeNull());
  // Let a <Navigate> settle before reading the final location.
  await new Promise((r) => setTimeout(r, 0));
  return observed as unknown as string;
}

/** Like settledPath, but resolves with pathname + search + hash. */
async function settledLocation(path: string): Promise<string> {
  let observed: string | null = null;
  function FullProbe() {
    const loc = useLocation();
    useEffect(() => {
      observed = `${loc.pathname}${loc.search}${loc.hash}`;
    }, [loc]);
    return null;
  }
  render(
    <MemoryRouter initialEntries={[path]}>
      <ChatProvider>
        <App />
        <FullProbe />
      </ChatProvider>
    </MemoryRouter>
  );
  await waitFor(() => expect(observed).not.toBeNull());
  await new Promise((r) => setTimeout(r, 0));
  return observed as unknown as string;
}

/**
 * The three tabbed screens (`StrategiesScreen`, `PilotsScreen`, `ForecastsScreen`)
 * are `lazyNamed` chunks, and a bogus tab segment only redirects to the base
 * route once the lazy screen has rendered. `settledLocation` reads the location
 * one macrotask after the first render, so on a cold chunk it saw the un-redirected
 * URL: those tests passed in file order (an earlier test had already loaded the
 * chunk) and failed when run first or alone. Rendering each bogus route once,
 * until its redirect happens, loads the chunk and resolves the `React.lazy`
 * instance (module-level in App.tsx) whatever order the tests run in. Memoized:
 * the first test to need it pays the cold load, which is why it runs inside the
 * test body (30 s test timeout) and not in a hook (10 s).
 */
let tabScreensWarm: Promise<void> | undefined;
function warmTabScreens(): Promise<void> {
  tabScreensWarm ??= (async () => {
    for (const [from, base] of [
      ["/strategies/bogus", "/strategies"],
      ["/marketplace/bogus", "/marketplace"],
      ["/forecast/bogus", "/forecast"],
    ]) {
      let observed: string | null = null;
      const { unmount } = render(
        <MemoryRouter initialEntries={[from]}>
          <ChatProvider>
            <App />
            <LocationProbe
              onLocation={(p) => {
                observed = p;
              }}
            />
          </ChatProvider>
        </MemoryRouter>
      );
      try {
        await waitFor(() => expect(observed).toBe(base), { timeout: 20000 });
      } finally {
        unmount();
      }
    }
  })();
  return tabScreensWarm;
}

/**
 * Every path App.tsx routed BEFORE the Phase C1 nav rework (2026-11-18),
 * copied by hand from the old route table. Each must still resolve: to itself,
 * or to its LEGACY_REDIRECTS target -- never through the "*" catch-all to "/".
 * Bookmarks and deep links depend on this list never shrinking.
 */
const PRE_C1_PATHS = [
  "/", "/today", "/marketplace", "/compare", "/pilots/momentum", "/symbol/AAPL", "/activity",
  "/models", "/retrospective", "/attribution", "/observability", "/strategy-health",
  "/strategy-report-card", "/calibration", "/pipeline", "/data-explorer", "/symbol-screener",
  "/trade-history", "/signals", "/sentiment", "/forecast", "/forecast/backfill",
  "/sector-selection", "/commands", "/console", "/operations/reports", "/agentic",
  "/pilots-manager", "/research", "/research/trends", "/trading", "/operations", "/universe",
  "/portfolio", "/paper-broker", "/live-trade-approvals", "/strategy-insights",
  "/create-data-app", "/help", "/settings", "/settings/data", "/settings/universe",
  "/settings/brokers", "/settings/modules", "/settings/strategy", "/settings/tunables",
  "/settings/sentiment", "/settings/sector-selection", "/settings/fmp",
  "/settings/paper-broker", "/settings/feature-flags", "/settings/reference", "/settings/ai",
  "/settings/prompts",
];

describe("App — legacy paths and hubs (Phase C1 redirect table)", () => {
  beforeEach(() => {
    writeOnboarding({ completed: true });
    Object.defineProperty(navigator, "serviceWorker", {
      value: {},
      configurable: true,
    });
  });

  afterEach(() => {
    localStorage.clear();
    delete (navigator as { serviceWorker?: unknown }).serviceWorker;
    vi.clearAllMocks();
  });

  it.each(Object.entries(LEGACY_REDIRECTS))("%s redirects to %s", async (from, to) => {
    expect(await settledPath(from)).toBe(to);
  });

  it.each(Object.values(SECTION_ROUTE))("hub %s resolves directly", async (hub) => {
    expect(await settledPath(hub)).toBe(hub);
  });

  it.each(PRE_C1_PATHS)("old path %s still resolves (itself or its redirect, never the catch-all)", async (path) => {
    const expected = LEGACY_REDIRECTS[path] ?? path;
    expect(await settledPath(path)).toBe(expected);
  });

  it("an unknown path still falls through the catch-all to /", async () => {
    expect(await settledPath("/no-such-screen")).toBe("/");
  });

  // Phase C2: every folded path keeps its query string and hash through the
  // redirect, so a deep link with params lands on the tab with the same params.
  it.each(Object.entries(LEGACY_REDIRECTS))(
    "%s?… redirects to %s keeping the query string and hash",
    async (from, to) => {
      expect(await settledLocation(`${from}?pilot=momentum&strategy=trend#gates`)).toBe(
        `${to}?pilot=momentum&strategy=trend#gates`
      );
    }
  );

  it.each([
    ["/strategies", "/strategies"],
    ["/strategies/calibration", "/strategies/calibration"],
    ["/marketplace/manage", "/marketplace/manage"],
    ["/forecast?symbol=AAPL", "/forecast?symbol=AAPL"],
    ["/forecast/backfill", "/forecast/backfill"],
    ["/strategies/bogus", "/strategies"],
    ["/marketplace/bogus", "/marketplace"],
    ["/forecast/bogus", "/forecast"],
  ])("tab URL %s settles on %s", async (path, expected) => {
    await warmTabScreens();
    expect(await settledLocation(path)).toBe(expected);
  });
});
