/**
 * SectionHub.test.tsx — the generic, NAV_ITEMS-driven section hub.
 *
 * The structural fix for hub/nav drift: the old hand-written hubs listed 10 of
 * Research's 15 nav items and 4 of Trading's 6. Here every NAV_ITEMS entry of
 * a section must be a card on that section's hub, in nav order, with its
 * one-line description, and a click must land on its route. A saved Data App
 * (injected via useNavItems) shows up on the System hub too. Strategies has no
 * card hub since Phase C2 (its landing page is a tabbed screen whose tabs are
 * its nav items -- TabbedScreens.test.tsx pins that instead).
 */
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router";
import { beforeEach, describe, expect, it } from "vitest";
import { SectionHub } from "./SectionHub";
import {
  CARD_HUB_SECTIONS,
  NAV_ITEMS,
  SECTION_BLURB,
  SECTION_HELP_KEY,
  SECTION_LABEL,
  SECTION_ROUTE,
  type CardHubSection,
} from "../navigation";
import { TAB_HELP } from "../help/helpContent";
import { __resetCustomViewsForTests, addOrUpdateView, type CustomViewWidgets } from "../customViews";

function Landed() {
  const loc = useLocation();
  return <div data-testid="landed">{loc.pathname}</div>;
}

function renderHub(section: CardHubSection) {
  return render(
    <MemoryRouter initialEntries={[SECTION_ROUTE[section]]}>
      <Routes>
        <Route path={SECTION_ROUTE[section]} element={<SectionHub section={section} />} />
        <Route path="*" element={<Landed />} />
      </Routes>
    </MemoryRouter>
  );
}

function noWidgets(): CustomViewWidgets {
  return {
    edgeByStrategy: true,
    symbolOverlay: false,
    aiChat: false,
    pilotsTable: false,
    sentimentMini: false,
    portfolioHeat: false,
    signalBreakdown: false,
    macroRegime: false,
    systemHealth: false,
    needsAttention: false,
    todayDecisions: false,
    freezeProgress: false,
  };
}

beforeEach(() => {
  __resetCustomViewsForTests();
});

describe.each(CARD_HUB_SECTIONS.map((s) => [s] as const))("SectionHub(%s)", (section) => {
  const sectionItems = NAV_ITEMS.filter((it) => it.section === section);

  it("has nav items to show (a hub with no cards would be a dead end)", () => {
    expect(sectionItems.length).toBeGreaterThan(0);
  });

  it("renders the section title, blurb and its TabGuide", () => {
    renderHub(section);
    expect(screen.getByRole("heading", { name: SECTION_LABEL[section], level: 1 })).toBeInTheDocument();
    expect(screen.getByText(SECTION_BLURB[section])).toBeInTheDocument();
    expect(TAB_HELP[SECTION_HELP_KEY[section]]).toBeDefined();
    expect(screen.getByTestId(`tab-guide-${SECTION_HELP_KEY[section]}`)).toBeInTheDocument();
  });

  it("REGRESSION (hub drift): every NAV_ITEMS entry of the section is a card, in nav order, and nothing else is", () => {
    renderHub(section);
    const list = screen.getByRole("list", { name: `${SECTION_LABEL[section]} screens` });
    const cards = within(list).getAllByRole("button");
    expect(cards.map((c) => c.getAttribute("aria-label"))).toEqual(sectionItems.map((it) => it.label));
    for (const item of sectionItems) {
      const card = within(list).getByRole("button", { name: item.label });
      expect(card).toHaveAccessibleDescription(item.description!);
    }
  });

  it.each(sectionItems.map((it) => [it.label, it.to] as const))(
    "clicking the %s card navigates to %s",
    async (label, to) => {
      const user = userEvent.setup();
      renderHub(section);
      await user.click(screen.getByRole("button", { name: label }));
      expect(await screen.findByTestId("landed")).toHaveTextContent(to);
    }
  );
});

describe("SectionHub — injected Data Apps", () => {
  it("a saved custom view is a card on the System hub", async () => {
    const user = userEvent.setup();
    const { view } = addOrUpdateView({ name: "Morning Board", widgets: noWidgets() });
    renderHub("system");
    await user.click(screen.getByRole("button", { name: "Morning Board" }));
    expect(await screen.findByTestId("landed")).toHaveTextContent(`/app/${view.slug}`);
  });
});
