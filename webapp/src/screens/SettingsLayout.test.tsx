/**
 * SettingsLayout.test.tsx — the Settings shell must stay responsive.
 *
 * It used to be an inline-styled flex row with a hard-coded 250px sidebar and no
 * breakpoint, so on a 390px phone the content pane was squeezed to ~60px (one word per
 * line, clipped) and every Settings page scrolled sideways. Inline styles cannot carry a
 * media query, so the layout lives in index.css (.split-*); this pins that the component
 * uses those classes and does not hard-code a width again. jsdom has no layout engine, so
 * the stylesheet half is pinned in src/responsiveLayout.test.ts.
 */
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { render } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router";
import { describe, expect, it } from "vitest";
import { SETTINGS_RAIL, SettingsLayout } from "./SettingsLayout";

const RAIL_PATHS = SETTINGS_RAIL.flatMap((g) => g.links.map((l) => l.path));

/**
 * Every child route of `<Route path="/settings" ...>` in App.tsx, read from the
 * source (process.cwd() is the webapp directory, as in responsiveLayout.test.ts).
 * The index route maps to "/settings" itself.
 */
function settingsChildRoutes(): string[] {
  const app = readFileSync(resolve(process.cwd(), "src/App.tsx"), "utf-8");
  const block = /<Route path="\/settings" element=\{<SettingsLayout \/>\}>([\s\S]*?)<\/Route>/.exec(app);
  if (!block) throw new Error("no /settings parent route in App.tsx");
  const paths: string[] = [];
  if (/<Route index /.test(block[1])) paths.push("/settings");
  for (const m of block[1].matchAll(/<Route path="([^"]+)"/g)) paths.push(`/settings/${m[1]}`);
  return paths;
}

function renderLayout() {
  return render(
    <MemoryRouter initialEntries={["/settings"]}>
      <Routes>
        <Route path="/settings" element={<SettingsLayout />}>
          <Route index element={<div data-testid="pane-content">pane</div>} />
        </Route>
      </Routes>
    </MemoryRouter>,
  );
}

describe("SettingsLayout responsiveness", () => {
  it("lays out through the .split-* classes, not inline flex geometry", () => {
    const { container } = renderLayout();
    const pane = container.querySelector(".split-pane") as HTMLElement | null;
    expect(pane).not.toBeNull();
    expect(pane!.querySelector("nav.split-rail")).not.toBeNull();
    expect(pane!.querySelector(".split-content")).not.toBeNull();
    // The two things that caused the bug: a fixed sidebar width and a non-shrinking sidebar.
    const nav = pane!.querySelector("nav") as HTMLElement;
    expect(nav.style.width).toBe("");
    expect(nav.style.flexShrink).toBe("");
    expect(pane!.style.display).toBe("");
  });

  it("still renders every settings section link and the routed content", () => {
    const { container, getByTestId } = renderLayout();
    const links = Array.from(container.querySelectorAll("nav a")).map((a) => a.getAttribute("href"));
    expect(links).toEqual(RAIL_PATHS);
    expect(getByTestId("pane-content")).toBeInTheDocument();
  });

  it("lists EVERY /settings/* child route in App.tsx, so no settings screen is card-only", () => {
    const routes = settingsChildRoutes();
    // Sanity: the parse found the real table, not an empty match.
    expect(routes.length).toBeGreaterThanOrEqual(15);
    expect([...RAIL_PATHS].sort()).toEqual([...routes].sort());
  });

  it("groups the rail into General / Data / Trading / Models & AI, each with a visible label", () => {
    const { container } = renderLayout();
    expect(SETTINGS_RAIL.map((g) => g.label)).toEqual(["General", "Data", "Trading", "Models & AI"]);
    const labels = Array.from(container.querySelectorAll(".split-rail-links > .split-rail-group")).map((el) => el.textContent);
    expect(labels).toEqual(["General", "Data", "Trading", "Models & AI"]);
    // No destination listed twice.
    expect(new Set(RAIL_PATHS).size).toBe(RAIL_PATHS.length);
  });

  it("puts the links in one .split-rail-links strip under the heading, so mobile can scroll them", () => {
    const { container } = renderLayout();
    const nav = container.querySelector("nav.split-rail") as HTMLElement;
    const strip = nav.querySelector(":scope > .split-rail-links") as HTMLElement | null;
    expect(strip).not.toBeNull();
    // Heading stays a direct child of the rail (its own row ABOVE the strip); every link is in the strip.
    expect(Array.from(nav.children).map((c) => c.tagName)).toEqual(["H1", "DIV"]);
    expect(strip!.querySelectorAll(":scope > a")).toHaveLength(RAIL_PATHS.length);
    expect(nav.querySelectorAll(":scope > a")).toHaveLength(0);
  });

  it("scrolls the active link into the strip on mount without needing scrollIntoView", () => {
    // Renders under jsdom (no scrollIntoView, offsets are 0) without throwing, with the active link marked.
    const { container } = renderLayout();
    expect(container.querySelector(".split-rail-links a.active")?.getAttribute("href")).toBe("/settings");
    expect((container.querySelector(".split-rail-links") as HTMLElement).scrollLeft).toBe(0);
  });
});
