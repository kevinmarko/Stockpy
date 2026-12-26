/**
 * Home.test.tsx — `/` renders the "Set as home" custom view while it exists,
 * and falls back to the Today cockpit when none is set or the chosen view was
 * deleted (including deleted while the page is open).
 */
import { act, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { beforeAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Home } from "./Home";
import {
  __resetCustomViewsForTests,
  addOrUpdateView,
  removeView,
  setHomeSlug,
  type CustomViewWidgets,
} from "../customViews";

vi.mock("../chat/ChatContext", () => ({
  useChat: () => ({ openChat: vi.fn(), closeChat: vi.fn(), isOpen: false, contextText: undefined }),
}));

const ONLY_MACRO: CustomViewWidgets = {
  edgeByStrategy: false, symbolOverlay: false, aiChat: false, pilotsTable: false,
  sentimentMini: false, portfolioHeat: false, signalBreakdown: false, macroRegime: true,
  systemHealth: false, needsAttention: false, todayDecisions: false, freezeProgress: false,
};

function renderHome() {
  return render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<Home />} />
      </Routes>
    </MemoryRouter>
  );
}

beforeEach(() => {
  localStorage.clear();
  __resetCustomViewsForTests();
});
afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
  __resetCustomViewsForTests();
});

// CustomView is code-split: load it first, or a busy machine spends findBy*'s 1 s on the import itself.
beforeAll(async () => {
  await import("./CustomView");
}, 30_000);

describe("Home (/)", () => {
  it("no home set -> the Today cockpit", async () => {
    renderHome();
    expect(await screen.findByTestId("dashboard-title")).toHaveTextContent("Today");
  });

  it("home set to an existing view -> renders that view, with a way back to Today", async () => {
    addOrUpdateView({ name: "Macro Desk", widgets: ONLY_MACRO });
    setHomeSlug("macro-desk");
    renderHome();
    // CustomView is lazy-loaded (route-level code splitting), so await its first render.
    expect(await screen.findByRole("heading", { name: "Macro Desk" })).toBeInTheDocument();
    expect(screen.queryByTestId("dashboard-title")).not.toBeInTheDocument();
    expect(screen.getByTestId("custom-view-is-home")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Open the Today cockpit" })).toHaveAttribute("href", "/today");
  });

  it("home set to a view that no longer exists -> falls back to the Today cockpit", async () => {
    setHomeSlug("deleted-view");
    renderHome();
    expect(await screen.findByTestId("dashboard-title")).toHaveTextContent("Today");
  });

  it("deleting the home view while / is open falls back cleanly to the cockpit", async () => {
    const { view } = addOrUpdateView({ name: "Macro Desk", widgets: ONLY_MACRO });
    setHomeSlug(view.slug);
    renderHome();
    expect(await screen.findByRole("heading", { name: "Macro Desk" })).toBeInTheDocument();
    act(() => {
      removeView(view.id);
    });
    expect(await screen.findByTestId("dashboard-title")).toHaveTextContent("Today");
  });

  it("storage that throws on every access never crashes /", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });
    __resetCustomViewsForTests();
    renderHome();
    expect(await screen.findByTestId("dashboard-title")).toBeInTheDocument();
  });
});
