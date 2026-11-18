/**
 * Marketplace.test.tsx — renders the Marketplace screen against the REAL mock
 * API (no vi.mock — `api` resolves to `mockApi` by default under
 * VITE_USE_MOCK's default-true behavior, exercising the same data flow the
 * app actually runs offline). Verifies the rails render from real catalog
 * data and that loading/error/retry states surface correctly.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Routes, Route, useLocation } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { EXPLORE_TILES, Marketplace } from "./Marketplace";
import { NAV_ITEMS } from "../navigation";
import { api } from "../api/client";
import { ApiError } from "../api/types";
import { mockDegradedDigestFixture } from "../api/mock";

function renderMarketplace() {
  return render(
    <MemoryRouter>
      <Marketplace />
    </MemoryRouter>
  );
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc">{loc.pathname}</div>;
}

describe("Marketplace screen (real mock API)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders Top Performers and category rails from the real mock catalog (no follows-based Most Popular rail)", async () => {
    renderMarketplace();

    expect(await screen.findByText("Top Performers")).toBeInTheDocument();
    // Popularity was follows-based; Follow-a-Pilot was removed, so the rail is gone.
    expect(screen.queryByText("Most Popular")).not.toBeInTheDocument();
    expect(screen.getByText("Browse by category")).toBeInTheDocument();

    // A known pilot from pilots/catalog.py's mock mirror should render as a card.
    expect(screen.getAllByText(/Trend Follower/i).length).toBeGreaterThan(0);
  });

  it("a non-deployable pilot (momentum-burst) still surfaces its badge honestly, never hidden", async () => {
    renderMarketplace();
    await screen.findByText("Top Performers");

    // momentum-burst is deliberately non-deployable (docs/AUTOPILOT_PLAN.md) —
    // it must still appear somewhere in the marketplace (its own category rail),
    // never silently dropped from the listing.
    expect(screen.getAllByText(/not deployable/i).length).toBeGreaterThan(0);
  });

  it("cards render a top-holding chip and a DSR honesty chip, not just a plain symbol list", async () => {
    renderMarketplace();
    await screen.findByText("Top Performers");

    // trend-following's top holding (NVDA) renders as a chip on its card.
    expect(screen.getAllByText("NVDA").length).toBeGreaterThan(0);
    // Every rail card's footer now also surfaces a DSR honesty badge.
    expect(screen.getAllByText(/DSR/).length).toBeGreaterThan(0);
  });

  it("shows a loading skeleton before data resolves", () => {
    renderMarketplace();
    // Loading renders `.skeleton` placeholder divs; the rails aren't present yet.
    expect(screen.queryByText("Top Performers")).not.toBeInTheDocument();
  });

  it("shows ErrorState with a Retry button on a hard API failure, and retry reloads", async () => {
    const spy = vi
      .spyOn(api, "listPilots")
      .mockRejectedValueOnce(new ApiError("backend unreachable", 500));

    renderMarketplace();

    expect(await screen.findByText("Couldn't load")).toBeInTheDocument();
    expect(screen.getByText("backend unreachable")).toBeInTheDocument();

    spy.mockResolvedValueOnce([]);
    const retryBtn = screen.getByRole("button", { name: "Retry" });
    retryBtn.click();

    await waitFor(() => {
      expect(screen.queryByText("Couldn't load")).not.toBeInTheDocument();
    });
    expect(spy).toHaveBeenCalledTimes(2);
  });

  it("a cold-start 404 renders the honest 'nothing here yet' message, no Retry button", async () => {
    vi.spyOn(api, "listPilots").mockRejectedValueOnce(
      new ApiError("not found", 404)
    );

    renderMarketplace();

    expect(await screen.findByText("Nothing here yet")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
  });

  it("offline with a cached catalog (client.ts's localStorage fallback) renders the rails from cached data behind a stale-data notice, not a blank/error screen", async () => {
    const err = new ApiError("Network error reaching Pilots API", 0);
    err.cachedData = [
      {
        id: "trend-following",
        name: "Trend Follower",
        category: "Momentum",
        description: "cached description",
        headline: { sharpe: 1.1, dsr: 0.97, pbo: 0.3, max_drawdown: 0.2, deployable: true },
        holdings_count: 5,
        long_only: false,
      },
    ];
    err.cachedAt = new Date(Date.now() - 5 * 60_000).toISOString();
    vi.spyOn(api, "listPilots").mockRejectedValueOnce(err);

    renderMarketplace();

    const notice = await screen.findByTestId("stale-data-notice");
    expect(notice).toHaveTextContent(/offline: showing cached data/i);
    // The cached catalog still rendered as real rails, not an error/blank screen.
    expect(screen.getAllByText(/Trend Follower/i).length).toBeGreaterThan(0);
    expect(screen.queryByText("Couldn't load")).not.toBeInTheDocument();
  });

  it("the category pill bar filters to a single-category grid, and 'All' restores the rails", async () => {
    const user = userEvent.setup();
    renderMarketplace();
    await screen.findByText("Top Performers");

    const momentumPill = screen.getByRole("button", { name: "Momentum" });
    await user.click(momentumPill);

    // Rails are gone; only Momentum-category pilots render, as cards in a grid.
    expect(screen.queryByText("Top Performers")).not.toBeInTheDocument();
    expect(screen.queryByText("Browse by category")).not.toBeInTheDocument();
    expect(screen.getAllByText(/Trend Follower/i).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Momentum Burst/i).length).toBeGreaterThan(0);
    // A Mean Reversion-only pilot must not leak into the Momentum filter.
    expect(screen.queryByText(/Dip Buyer/i)).not.toBeInTheDocument();

    const allPill = screen.getByRole("button", { name: "All" });
    await user.click(allPill);

    expect(screen.getByText("Top Performers")).toBeInTheDocument();
    expect(screen.getByText("Browse by category")).toBeInTheDocument();
  });
});

describe("Search any stock hero (real mock API)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders as a prominent entry point above Today's Radar / This Week's Digest, not buried below them", async () => {
    renderMarketplace();

    const heading = await screen.findByRole("heading", { name: "Search any stock" });
    expect(heading).toBeInTheDocument();
    expect(screen.getByTestId("marketplace-search")).toBeInTheDocument();

    // DOM order proves it's the primary action, not an afterthought below
    // the Radar/Digest sections (implementation plan §4/§5, Wave 1D).
    const radarHeading = await screen.findByRole("heading", { name: "Today's Radar" });
    expect(
      heading.compareDocumentPosition(radarHeading) & Node.DOCUMENT_POSITION_FOLLOWING
    ).toBeTruthy();
  });

  it("also links out to the attribute-based Symbol Screener for browse-by-filter discovery", async () => {
    renderMarketplace();
    await screen.findByRole("heading", { name: "Search any stock" });
    const link = screen.getByRole("link", { name: /filter the whole market/i });
    expect(link).toHaveAttribute("href", "/symbol-screener");
  });

  it("submitting a typed ticker navigates straight to its symbol detail page, tracked or not", async () => {
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/marketplace"]}>
        <Routes>
          <Route path="/marketplace" element={<Marketplace />} />
          <Route path="/symbol/:ticker" element={<LocationProbe />} />
        </Routes>
      </MemoryRouter>
    );

    const input = await screen.findByTestId("marketplace-search");
    await user.type(input, "nvda");
    await user.click(screen.getByRole("button", { name: "Go" }));

    await waitFor(() =>
      expect(screen.getByTestId("loc")).toHaveTextContent("/symbol/NVDA")
    );
  });
});

describe("Today's Radar panel (real mock API)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders ranked cards from the real mock feed, each with its server-provided reason string verbatim", async () => {
    renderMarketplace();
    expect((await screen.findAllByText("Today's Radar")).length).toBeGreaterThan(0);
    // NVDA also appears as a top-holding chip on an unrelated PilotCard, so
    // scope the assertion to the Radar card's own reason sentence.
    expect(
      screen.getAllByText(
        "Highest Multifactor Composite in the tracked universe today (Size Z +2.1, Quality Z +1.9)."
      )[0]
    ).toBeInTheDocument();
  });

  it("a symbol with a missing sub-factor never renders a fabricated value for it", async () => {
    renderMarketplace();
    await screen.findAllByText("Today's Radar");
    // JNJ's mock fixture entry carries lowvol_z: null -- the reason string
    // must not mention "Low-Vol Z" at all for this row.
    const jnjReason = screen.getByText(
      "#3 by Multifactor Composite in the tracked universe today (Size Z +1.1, Quality Z +0.7)."
    );
    expect(jnjReason).toBeInTheDocument();
    expect(jnjReason.textContent).not.toMatch(/Low-Vol/);
  });

  it("honest empty state renders the backend's own reason, never a fabricated example row", async () => {
    vi.spyOn(api, "getSignalsRadar").mockResolvedValueOnce({
      as_of: null,
      items: [],
      reason: "No state snapshot yet — run the pipeline first.",
    });
    renderMarketplace();
    await screen.findAllByText("Today's Radar");
    expect(
      await screen.findByText("No state snapshot yet — run the pipeline first.")
    ).toBeInTheDocument();
  });

  it("degrades silently (no crash, no error banner) on a Radar-specific fetch failure, leaving the rest of the screen intact", async () => {
    vi.spyOn(api, "getSignalsRadar").mockRejectedValueOnce(
      new ApiError("radar backend unreachable", 500)
    );
    renderMarketplace();
    // The rest of the screen still renders normally.
    expect(await screen.findByText("Top Performers")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Today's Radar" })).not.toBeInTheDocument();
    expect(screen.queryByText(/radar backend unreachable/)).not.toBeInTheDocument();
  });

  it("clicking a card navigates to the Signal Breakdown screen with the symbol as a query param", async () => {
    renderMarketplace();
    const reasons = await screen.findAllByText(
      "Highest Multifactor Composite in the tracked universe today (Size Z +2.1, Quality Z +1.9)."
    );
    const anchor = reasons[0].closest("a");
    expect(anchor).toHaveAttribute("href", "/signals?symbol=NVDA");
  });
});

describe("This Week's Digest panel (real mock API)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders ranked cards from the real mock feed", async () => {
    renderMarketplace();
    expect(await screen.findByText("This Week's Digest")).toBeInTheDocument();

    expect(screen.getAllByText("Highest Multifactor Composite in the tracked universe today (Size Z +2.1, Quality Z +1.9).").length).toBeGreaterThan(0);
    expect(screen.getByText("Personalized")).toBeInTheDocument();
    expect(screen.getAllByText("AAPL").length).toBeGreaterThan(0);
  });

  it("each card also renders its confidence_tier, not just the selection_type chip", async () => {
    renderMarketplace();
    await screen.findByText("This Week's Digest");
    // The happy-path mock fixture mirrors the real backend's structurally-
    // enforced mapping (pilots/digest_models.py::DigestItem.__post_init__):
    // "Personalized" (AAPL) -> "high", "Sector Gap" (PG) -> "medium",
    // "Today's Radar" (NVDA) -> "low" -- a prior fixture bug paired NVDA's
    // "Today's Radar" with "high", the exact fabrication this field exists
    // to prevent; asserting "low confidence" here locks the fix in.
    expect(screen.getByText("high confidence")).toBeInTheDocument();
    expect(screen.getByText("medium confidence")).toBeInTheDocument();
    expect(screen.getByText("low confidence")).toBeInTheDocument();
  });

  it("honest empty state renders the section header + the backend's own reason, never vanishing", async () => {
    vi.spyOn(api, "getWeeklyDigest").mockResolvedValueOnce({
      items: [],
      generated_at: new Date().toISOString(),
      personalization_active: false,
      reason: "No signals computed yet for this cycle.",
    });
    renderMarketplace();
    expect(await screen.findByText("This Week's Digest")).toBeInTheDocument();
    expect(
      await screen.findByText("No signals computed yet for this cycle.")
    ).toBeInTheDocument();
  });

  it("a personalization_active: false digest is visibly distinguishable from the personalized happy path", async () => {
    vi.spyOn(api, "getWeeklyDigest").mockResolvedValueOnce(mockDegradedDigestFixture);
    renderMarketplace();
    expect(await screen.findByText("This Week's Digest")).toBeInTheDocument();
    // The honest fallback note (sourced from the backend's own `reason`)
    // must be visible -- the operator should be able to tell these are
    // today's top Radar picks, not a genuinely personalized digest.
    expect(
      await screen.findByText(mockDegradedDigestFixture.reason as string)
    ).toBeInTheDocument();
    expect(screen.getAllByText("NVDA").length).toBeGreaterThan(0);
  });
});

describe("Explore tiles (derived from the nav, Phase C2)", () => {
  afterEach(() => vi.restoreAllMocks());

  it("every tile route is a live NAV_ITEMS destination (no stale pre-fold paths)", () => {
    const navPaths = new Set(NAV_ITEMS.map((it) => it.to));
    for (const t of EXPLORE_TILES) expect(navPaths.has(t.to), t.to).toBe(true);
  });

  it("renders one link per tile, labelled from its nav item and pointing at its route", async () => {
    renderMarketplace();
    const grid = within(await screen.findByTestId("explore-tiles"));
    expect(grid.getAllByRole("link").map((a) => a.getAttribute("href"))).toEqual(EXPLORE_TILES.map((t) => t.to));
    expect(grid.getByRole("link", { name: /Strategy Report Card/ })).toHaveAttribute("href", "/strategies/report-card");
    expect(grid.getByRole("link", { name: /Calibration/ })).toHaveAttribute("href", "/strategies/calibration");
  });
});
