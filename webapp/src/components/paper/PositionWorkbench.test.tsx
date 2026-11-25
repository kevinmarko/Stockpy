/**
 * PositionWorkbench.test.tsx — the paper position master–detail: list
 * filtering/search/merge/sort honesty (unpriced, SHORT) and the detail pane's
 * stop, sector and "unavailable" branches against the mock fixtures.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../../api/client";
import { MOCK_PAPER_PORTFOLIO, MOCK_PAPER_POSITION_DETAIL, mockPaperPositionNotHeld } from "../../api/mock";
import type { PaperOwnerKind, PaperPortfolioResponse } from "../../api/types";
import { PositionWorkbench } from "./PositionWorkbench";

afterEach(() => {
  vi.restoreAllMocks();
});

function renderWb(
  over: Partial<{
    portfolio: PaperPortfolioResponse;
    ownerFilter: PaperOwnerKind | null;
    selectedSymbol: string | null;
    onTrade: (s: string, side: "buy" | "sell") => void;
  }> = {}
) {
  const onOwnerFilter = vi.fn();
  const onSelect = vi.fn();
  render(
    <PositionWorkbench
      portfolio={over.portfolio ?? MOCK_PAPER_PORTFOLIO}
      ownerFilter={over.ownerFilter ?? null}
      onOwnerFilter={onOwnerFilter}
      selectedSymbol={over.selectedSymbol ?? null}
      onSelect={onSelect}
      onTrade={over.onTrade}
    />
  );
  return { onOwnerFilter, onSelect };
}

function rows() {
  return screen.queryAllByTestId("position-row");
}
function rowFor(symbol: string) {
  return rows().filter((r) => within(r).queryByText(symbol, { exact: true }));
}

describe("PositionWorkbench list", () => {
  it("renders every fixture position and the select placeholder", () => {
    renderWb();
    expect(rows()).toHaveLength(MOCK_PAPER_PORTFOLIO.positions.length);
    expect(screen.getByText(/Select a position/)).toBeInTheDocument();
  });

  it("owner chip click calls onOwnerFilter; All is pressed by default", async () => {
    const { onOwnerFilter } = renderWb();
    const group = screen.getByRole("group", { name: /filter by owner/i });
    expect(within(group).getByRole("button", { name: /^All/ })).toHaveAttribute("aria-pressed", "true");
    const moduleOwner = MOCK_PAPER_PORTFOLIO.owners.find((o) => o.owner_kind === "module")!;
    await userEvent.click(within(group).getByRole("button", { name: new RegExp(`^${moduleOwner.label}`) }));
    expect(onOwnerFilter).toHaveBeenCalledWith("module");
  });

  it("with ownerFilter set only that owner's rows render", () => {
    renderWb({ ownerFilter: "manual" });
    const manual = MOCK_PAPER_PORTFOLIO.positions.filter((p) => p.owner_kind === "manual");
    expect(rows()).toHaveLength(manual.length);
    for (const p of manual) expect(rowFor(p.symbol)).toHaveLength(1);
    expect(rowFor("MFIN")).toHaveLength(0);
  });

  it("search filters by symbol, case-insensitively", async () => {
    renderWb();
    await userEvent.type(screen.getByRole("searchbox", { name: /search positions/i }), "goo");
    expect(rows()).toHaveLength(1);
    expect(rowFor("GOOG")).toHaveLength(1);
    await userEvent.clear(screen.getByRole("searchbox", { name: /search positions/i }));
    await userEvent.type(screen.getByRole("searchbox", { name: /search positions/i }), "zzzz");
    expect(screen.getByText(/No positions match these filters/)).toBeInTheDocument();
  });

  it("merge toggle collapses the two SPY legs into one row with '2 owners'", async () => {
    const spyLegs = MOCK_PAPER_PORTFOLIO.positions.filter((p) => p.symbol === "SPY");
    expect(new Set(spyLegs.map((l) => l.strategy_id)).size).toBe(2);
    renderWb();
    expect(rowFor("SPY")).toHaveLength(2);
    await userEvent.click(screen.getByRole("checkbox", { name: /merge same symbol/i }));
    const spy = rowFor("SPY");
    expect(spy).toHaveLength(1);
    expect(within(spy[0]).getByText("2 owners")).toBeInTheDocument();
  });

  it("a short leg shows SHORT", () => {
    renderWb();
    const shortRow = rowFor("SPY").find((r) => within(r).queryByText("SHORT"));
    expect(shortRow).toBeDefined();
  });

  it("an unpriced row shows 'unpriced' and sorts last", () => {
    renderWb();
    const unpriced = MOCK_PAPER_PORTFOLIO.positions.find((p) => p.market_value == null)!;
    const r = rowFor(unpriced.symbol);
    expect(within(r[0]).getByText("unpriced")).toBeInTheDocument();
    expect(rows()[rows().length - 1]).toBe(r[0]);
  });

  it("row click calls onSelect and the selected row is aria-current", async () => {
    vi.spyOn(api, "getPaperPositionDetail").mockResolvedValue(mockPaperPositionNotHeld("GOOG"));
    const { onSelect } = renderWb({ selectedSymbol: "GOOG" });
    expect(rowFor("GOOG")[0]).toHaveAttribute("aria-current", "true");
    await userEvent.click(rowFor("MFIN")[0]);
    expect(onSelect).toHaveBeenCalledWith("MFIN");
  });

  it("empty portfolio says so", () => {
    renderWb({ portfolio: { ...MOCK_PAPER_PORTFOLIO, positions: [], owners: [] } });
    expect(screen.getByText("No open paper positions.")).toBeInTheDocument();
  });
});

describe("PositionWorkbench detail", () => {
  it("shows the sector and the main_pipeline stop level", async () => {
    vi.spyOn(api, "getPaperPositionDetail").mockResolvedValue(MOCK_PAPER_POSITION_DETAIL);
    renderWb({ selectedSymbol: MOCK_PAPER_POSITION_DETAIL.symbol });
    expect(await screen.findByText(MOCK_PAPER_POSITION_DETAIL.sector!)).toBeInTheDocument();
    expect(screen.getByTestId("stop-level")).toHaveTextContent("$8.98");
    expect(screen.getByText(/signal_risk_reduce/)).toBeInTheDocument();
    expect(api.getPaperPositionDetail).toHaveBeenCalledWith(MOCK_PAPER_POSITION_DETAIL.symbol);
  });

  it("a not-held symbol shows the honest unavailable messages", async () => {
    const nh = mockPaperPositionNotHeld("ZZZ");
    vi.spyOn(api, "getPaperPositionDetail").mockResolvedValue(nh);
    renderWb({ selectedSymbol: "ZZZ" });
    expect(await screen.findByText(`sector unavailable: ${nh.sector_reason}`)).toBeInTheDocument();
    expect(screen.getByText(new RegExp(`price history unavailable: ${nh.price_history_reason}`))).toBeInTheDocument();
    expect(screen.getByText("Not held now")).toBeInTheDocument();
    expect(screen.queryByText(/\$0\.00/)).not.toBeInTheDocument();
  });

  it("Buy / Sell call onTrade", async () => {
    vi.spyOn(api, "getPaperPositionDetail").mockResolvedValue(MOCK_PAPER_POSITION_DETAIL);
    const onTrade = vi.fn();
    renderWb({ selectedSymbol: "MFIN", onTrade });
    await userEvent.click(await screen.findByRole("button", { name: "Buy" }));
    await userEvent.click(screen.getByRole("button", { name: "Sell" }));
    expect(onTrade).toHaveBeenNthCalledWith(1, "MFIN", "buy");
    expect(onTrade).toHaveBeenNthCalledWith(2, "MFIN", "sell");
  });

  it("no Buy/Sell without onTrade", async () => {
    vi.spyOn(api, "getPaperPositionDetail").mockResolvedValue(MOCK_PAPER_POSITION_DETAIL);
    renderWb({ selectedSymbol: "MFIN" });
    await screen.findByText(MOCK_PAPER_POSITION_DETAIL.sector!);
    expect(screen.queryByRole("button", { name: "Buy" })).not.toBeInTheDocument();
  });

  it("detail.error renders a warn notice", async () => {
    vi.spyOn(api, "getPaperPositionDetail").mockResolvedValue({
      ...mockPaperPositionNotHeld("MFIN"),
      error: "paper account unreadable: database is locked",
    });
    renderWb({ selectedSymbol: "MFIN" });
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("database is locked");
  });

  it("a fetch failure renders the error state", async () => {
    vi.spyOn(api, "getPaperPositionDetail").mockRejectedValue(new Error("boom"));
    renderWb({ selectedSymbol: "MFIN" });
    await waitFor(() => expect(screen.getByText("Couldn't load")).toBeInTheDocument());
  });
});

describe("PositionWorkbench session error", () => {
  it("the summary-row session tag carries the backend session_error", () => {
    const first = MOCK_PAPER_PORTFOLIO.positions[0];
    const portfolio: PaperPortfolioResponse = {
      ...MOCK_PAPER_PORTFOLIO,
      positions: [{ ...first, session_error: "orders db unreadable" }],
    };
    renderWb({ portfolio });
    const row = screen.getAllByTestId("position-row")[0];
    const tag = within(row).getByTestId("session-tag");
    expect(tag.getAttribute("title")).toContain("Session error: orders db unreadable");
  });

  it("the expanded leg quote row spans every column of the legs table", async () => {
    renderWb({ selectedSymbol: "MFIN" });
    const toggle = await screen.findAllByRole("button", { name: /Show entry quote for/ });
    await userEvent.click(toggle[0]);
    const cell = (await screen.findByTestId("leg-quote-row")).querySelector("td")!;
    const headers = cell.closest("table")!.querySelectorAll("thead th").length;
    expect(Number(cell.getAttribute("colspan"))).toBe(headers);
  });
});

describe("PositionWorkbench layout", () => {
  const original = window.matchMedia;
  afterEach(() => {
    window.matchMedia = original;
  });
  function stubWide(wide: boolean) {
    window.matchMedia = ((q: string) => ({
      matches: wide, media: q, onchange: null,
      addEventListener: () => {}, removeEventListener: () => {},
      addListener: () => {}, removeListener: () => {}, dispatchEvent: () => false,
    })) as unknown as typeof window.matchMedia;
  }

  it("wide: two columns with a sticky detail pane beside the list", () => {
    stubWide(true);
    renderWb();
    const wb = screen.getByTestId("position-workbench");
    expect(wb.style.gridTemplateColumns).toContain("340px");
    expect(screen.getByTestId("position-detail-pane").style.position).toBe("sticky");
  });

  it("narrow: stacked, detail not sticky", () => {
    stubWide(false);
    renderWb();
    expect(screen.getByTestId("position-workbench").style.gridTemplateColumns).not.toContain("340px");
    expect(screen.getByTestId("position-detail-pane").style.position).not.toBe("sticky");
  });
});

