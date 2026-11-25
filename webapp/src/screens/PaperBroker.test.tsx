import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router";
import { PaperBroker } from "./PaperBroker";
import { api } from "../api/client";
import { MOCK_PAPER_PORTFOLIO, MOCK_PAPER_PORTFOLIO_ERROR, mockPaperPositionNotHeld } from "../api/mock";
import type { PaperPortfolioResponse } from "../api/types";

/** An empty, healthy portfolio (no positions) for tests that are about something else. */
const EMPTY_PORTFOLIO: PaperPortfolioResponse = { ...MOCK_PAPER_PORTFOLIO_ERROR, error: null, track_record: { closed: 0, target: 50, reason: null } };

/** One AAPL main_pipeline position, shaped like the live portfolio payload. */
const AAPL_PORTFOLIO: PaperPortfolioResponse = {
  ...MOCK_PAPER_PORTFOLIO,
  positions: [
    {
      symbol: "AAPL", strategy_id: "main_pipeline", owner_kind: "main_pipeline", owner_label: "main_pipeline",
      counts_toward_track_record: true, side: "long", qty: 100, avg_cost: 150, current_price: 155,
      market_value: 15500, unrealized_pl: 500, unrealized_pl_pct: 0.0333, pct_of_equity: 0.1476,
      entry_ts: "2026-08-10T15:00:00+00:00", holding_days: 2,
    },
  ],
  owners: [
    { owner_kind: "main_pipeline", label: "Main pipeline", counts_toward_track_record: true, positions: 1, strategies: 1,
      long_value: 15500, short_value: 0, net_value: 15500, pct_of_equity: 0.1476, unrealized_pl: 500, unpriced_positions: 0 },
  ],
  unpriced_positions: 0,
} as PaperPortfolioResponse;

vi.mock("../api/client", async (importOriginal) => {
  // Real `ApiError` re-export preserved (rather than a fully synthetic mock)
  // so `useApi`'s `e instanceof ApiError` check keeps working for the
  // core-hook loading/error UI tests below, which reject with plain Errors.
  const actual = await importOriginal<typeof import("../api/client")>();
  return {
    ApiError: actual.ApiError,
    api: {
      getPaperBrokerAccount: vi.fn(),
      getPaperBrokerPositions: vi.fn(),
      // Portfolio tab (analytics band + position workbench).
      getPaperPortfolio: vi.fn(),
      getPaperPositionDetail: vi.fn(),
      getPaperBrokerOrders: vi.fn(),
      getPaperBrokerClosedTrades: vi.fn(),
      resetPaperBroker: vi.fn(),
      getThresholds: vi.fn(() => Promise.resolve({ VRP: 0, MAX_KELLY: 0, VIX_HIGH: 0, OPTION_MIN_IVR: 0, REGIME_LOOKAHEAD_DAYS: 0 })),
      // Quick Trade (any FMP-quotable symbol) + the SymbolInput it uses.
      getDataQuotes: vi.fn(),
      postPaperEquityOrder: vi.fn(),
      watchCandidate: vi.fn(),
      getUniverse: vi.fn(),
      // SymbolInput's "not yet tracked" FMP section.
      getSymbolSearch: vi.fn(),
      triggerSymbolBackfill: vi.fn(),
      // TradeQualityControlsPanel (its own tests are in
      // components/TradeQualityControlsPanel.test.tsx).
      getFeatureFlags: vi.fn(() => Promise.resolve({ applies: "mixed", groups: [] })),
      updateFeatureFlags: vi.fn(),
    },
  };
});

describe("PaperBroker", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    // Default: no closed trades. Individual tests override this to assert
    // populated/loading/error states for the Closed Trades section.
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue([]);
    vi.mocked(api.getPaperPortfolio).mockResolvedValue(EMPTY_PORTFOLIO);
    vi.mocked(api.getPaperPositionDetail).mockImplementation(async (sym: string) => mockPaperPositionNotHeld(sym));
    // SymbolInput's shared universe fetch -- give it a default resolved value
    // so its lazy `loadUniverse()` effect never hits an unmocked call.
    vi.mocked(api.getUniverse).mockResolvedValue({ symbols: [] });
    vi.mocked(api.getSymbolSearch).mockResolvedValue({ query: "", results: [], reason: null });
  });


  it("renders account, positions, and orders", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([
      {
        symbol: "AAPL",
        qty: 100,
        avg_cost: 150,
        current_price: 155,
        market_value: 15500,
        unrealized_pl: 500,
        unrealized_pl_pct: 0.0333,
        strategy_id: "strategy_A",
        pilot_id: null,
        experiment_arm: null,
      },
    ]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([
      {
        symbol: "AAPL",
        side: "BUY",
        qty: 100,
        status: "filled",
        filled_qty: 100,
        filled_avg_price: 150,
        order_id: "123",
        price: 150,
        created_at: "2026-08-12T00:00:00Z",
        strategy_id: "strategy_A",
        pilot_id: null,
        experiment_arm: null,
        session: "closed",
      },
    ]);
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue([
      {
        trade_id: 1,
        strategy_id: "untagged",
        pilot_id: null,
        experiment_arm: null,
        symbol: "TSLA",
        side: "BUY",
        qty: 5,
        entry_ts: "2026-08-10T00:00:00Z",
        entry_price: 200,
        exit_ts: "2026-08-11T00:00:00Z",
        exit_price: 220,
        commission: 0,
        realized_pnl: 100,
        realized_pnl_pct: 0.1,
        holding_period_days: 1,
        close_reason: "flatten",
        leg_group_id: null,
        entry_session: "closed",
        exit_session: "closed",
      },
    ]);

    vi.mocked(api.getPaperPortfolio).mockResolvedValue(AAPL_PORTFOLIO);

    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );

    // Account strip
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    expect(screen.getByText("$50,000.00")).toBeInTheDocument();

    // Portfolio tab (default): the position is in the workbench list, under its owner.
    const rows = await screen.findAllByTestId("position-row");
    expect(rows).toHaveLength(1);
    expect(rows[0]).toHaveTextContent("AAPL");
    expect(api.getPaperPositionDetail).toHaveBeenCalledWith("AAPL"); // auto-selected

    // Orders tab
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    expect(await screen.findByText("strategy_A")).toBeInTheDocument();
    expect(screen.getByText("BUY")).toBeInTheDocument();

    // Closed trades tab
    fireEvent.click(screen.getByTestId("paper-view-closed"));
    expect(await screen.findByText("TSLA")).toBeInTheDocument();
    expect(screen.getByText("untagged")).toBeInTheDocument();
    expect(screen.getByText("$100.00")).toBeInTheDocument(); // realized P&L
    expect(screen.getByText("10.00%")).toBeInTheDocument(); // realized P&L %
  });

  it("labels each order's session and each closed trade's entry → exit sessions; unknown is 'unavailable'", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperPortfolio).mockResolvedValue(AAPL_PORTFOLIO);
    const base = {
      side: "BUY" as const, qty: 1, price: 10, status: "filled" as const, filled_qty: 1, filled_avg_price: 10,
      strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null,
    };
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([
      { ...base, order_id: "o_pre", symbol: "AAPL", created_at: "2026-11-24T13:12:00Z", session: "pre" },
      { ...base, order_id: "o_post", symbol: "MSFT", created_at: "2026-11-23T21:40:00Z", session: "post" },
      { ...base, order_id: "o_unknown", symbol: "NVDA", created_at: "2026-11-20T15:30:00Z", session: null },
    ]);
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue([
      {
        trade_id: 9, strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null, symbol: "AMD", side: "BUY", qty: 1,
        entry_ts: "2026-11-24T13:12:00Z", entry_price: 10, exit_ts: "2026-11-24T15:00:00Z", exit_price: 11, commission: 0,
        realized_pnl: 1, realized_pnl_pct: 0.1, holding_period_days: 0.1, close_reason: "signal_sell", leg_group_id: null,
        entry_session: "pre", exit_session: "regular",
      },
    ]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    fireEvent.click(await screen.findByTestId("paper-view-orders"));
    expect(await screen.findByTestId("paper-order-session-o_pre")).toHaveTextContent("Pre-market");
    expect(screen.getByTestId("paper-order-session-o_post")).toHaveTextContent("After-hours");
    expect(screen.getByTestId("paper-order-session-o_unknown")).toHaveTextContent("unavailable");
    expect(screen.getByTestId("paper-session-note")).toHaveTextContent("own time");
    fireEvent.click(screen.getByTestId("paper-view-closed"));
    expect(await screen.findByTestId("paper-trade-sessions-9")).toHaveTextContent("Pre-market → Regular");
  });

  it("a rejected order with a null price renders '—', never '$0.00'", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([
      {
        order_id: "rej_1",
        symbol: "TSLA",
        side: "BUY",
        qty: 10000,
        price: null,
        status: "rejected",
        filled_qty: 0,
        filled_avg_price: null,
        created_at: "2026-11-17T15:02:00Z",
        strategy_id: "main_pipeline",
        pilot_id: null,
        experiment_arm: null,
        session: "regular",
      },
      {
        order_id: "fill_1",
        symbol: "AAPL",
        side: "BUY",
        qty: 10,
        price: 227.5,
        status: "filled",
        filled_qty: 10,
        filled_avg_price: 227.5,
        created_at: "2026-11-17T15:01:00Z",
        strategy_id: "main_pipeline",
        pilot_id: null,
        experiment_arm: null,
        session: "regular",
      },
    ]);

    render(
      <MemoryRouter initialEntries={["/paper-broker?view=orders"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByTestId("paper-order-price-rej_1")).toHaveTextContent("—");
    expect(screen.getByTestId("paper-order-price-fill_1")).toHaveTextContent("$227.50");
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  });

  it("the old #trade-quality-controls link opens the Controls tab", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    render(
      <MemoryRouter initialEntries={["/paper-broker#trade-quality-controls"]}>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByTestId("paper-view-controls")).toHaveAttribute("aria-selected", "true");
    expect(document.getElementById("trade-quality-controls")).not.toBeNull();
  });

  it("Buy in the position workbench hands the symbol to Quick Trade", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getPaperPortfolio).mockResolvedValue(AAPL_PORTFOLIO);
    vi.mocked(api.getPaperPositionDetail).mockResolvedValue({
      ...mockPaperPositionNotHeld("AAPL"),
      legs: AAPL_PORTFOLIO.positions.map((p) => ({ ...p, stop: null, stop_reason: "entry ATR unavailable" })),
      net_qty: 100,
      net_value: 15500,
    });
    vi.mocked(api.getDataQuotes).mockResolvedValue({ AAPL: { symbol: "AAPL", price: 155, is_stale: false } } as never);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    fireEvent.click(await screen.findByRole("button", { name: /^Buy$/ }));
    await waitFor(() => expect(api.getDataQuotes).toHaveBeenCalledWith(["AAPL"]));
    expect(await screen.findByText("Buy AAPL Stock")).toBeInTheDocument();
  });

  it("opens reset modal and calls reset", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.resetPaperBroker).mockResolvedValue({ status: "reset", cash: 100000 });

    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();

    const resetBtn = screen.getByText("Reset Paper Account");
    fireEvent.click(resetBtn);

    expect(screen.getByText("Reset Paper Broker", { selector: "h2" })).toBeInTheDocument();

    const confirmBtn = screen.getByRole("button", { name: "Reset" });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(api.resetPaperBroker).toHaveBeenCalledWith(100000);
    });
  });

  it("renders no options-desk surface (the options desk is archived)", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);

    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    for (const gone of [
      /Portfolio Risk & Aggregate Greeks/i,
      /Automated Strategy Options Execution/i,
      /Settle Expired Options/i,
      /Options Meta-Labeler/i,
      /Options Strategy Backtest/i,
      /View Options Chain/i,
      /Delta \(Δ\)/,
    ]) {
      expect(screen.queryByText(gone)).not.toBeInTheDocument();
    }
    expect(screen.queryByRole("button", { name: /Roll/ })).not.toBeInTheDocument();
  });

  it("quick trade: shows an honest note that this is manual/paper-only and doesn't drive Autopilot", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);

    render(
      <MemoryRouter initialEntries={["/paper-broker?view=trade"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    expect(screen.getByText("🔍 Quick Trade — Any Symbol")).toBeInTheDocument();
    expect(
      screen.getByText(/Autopilot's automated signals only act on symbols in your tracked universe/i)
    ).toBeInTheDocument();
  });

  it("quick trade: fetches a quote for an arbitrary symbol and opens the order ticket", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getDataQuotes).mockResolvedValue({
      ZZZZ: { symbol: "ZZZZ", price: 42.5, bid: 42.4, ask: 42.6, timestamp: "2026-08-20T14:00:00Z", is_stale: false, source: "fmp" },
    });
    // Quick Trade's SymbolInput requires an exact recognized-symbol match
    // before "Get Quote" is enabled -- "ZZZZ" isn't tracked, so it must come
    // back from the (debounced) FMP symbol-search lookup to be accepted.
    vi.mocked(api.getSymbolSearch).mockImplementation((q) =>
      Promise.resolve(
        q.toUpperCase() === "ZZZZ"
          ? { query: q, results: [{ symbol: "ZZZZ", name: "Arbitrary Corp", currency: "USD", exchange: "NASDAQ", exchange_full_name: null }], reason: null }
          : { query: q, results: [], reason: null }
      )
    );

    render(
      <MemoryRouter initialEntries={["/paper-broker?view=trade"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();

    const input = screen.getByTestId("quick-trade-symbol-input");
    fireEvent.change(input, { target: { value: "zzzz" } });

    // "Get Quote" only becomes enabled once the debounced FMP lookup confirms
    // "ZZZZ" is a real, quotable symbol.
    const getQuoteBtn = await screen.findByText("Get Quote");
    await waitFor(() => {
      expect(getQuoteBtn).not.toBeDisabled();
    });
    fireEvent.click(getQuoteBtn);

    await waitFor(() => {
      expect(api.getDataQuotes).toHaveBeenCalledWith(["ZZZZ"]);
    });

    // Order ticket opens for the arbitrary (untracked) symbol, seeded with
    // the real fetched quote -- not a fabricated price.
    expect(await screen.findByText("Buy ZZZZ Stock")).toBeInTheDocument();
  });

  it("quick trade: auto-fetches a quote as soon as a recognized ticker is typed, with no manual \"Get Quote\" click", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getDataQuotes).mockResolvedValue({
      ZZZZ: { symbol: "ZZZZ", price: 42.5, bid: 42.4, ask: 42.6, timestamp: "2026-08-20T14:00:00Z", is_stale: false, source: "fmp" },
    });
    vi.mocked(api.getSymbolSearch).mockImplementation((q) =>
      Promise.resolve(
        q.toUpperCase() === "ZZZZ"
          ? { query: q, results: [{ symbol: "ZZZZ", name: "Arbitrary Corp", currency: "USD", exchange: "NASDAQ", exchange_full_name: null }], reason: null }
          : { query: q, results: [], reason: null }
      )
    );

    render(
      <MemoryRouter initialEntries={["/paper-broker?view=trade"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();

    const input = screen.getByTestId("quick-trade-symbol-input");
    fireEvent.change(input, { target: { value: "zzzz" } });

    // No click on "Get Quote" anywhere in this test -- finishing a
    // recognized ticker alone must be enough once the debounced FMP lookup
    // confirms it's real.
    await waitFor(() => {
      expect(api.getDataQuotes).toHaveBeenCalledWith(["ZZZZ"]);
    });
    expect(await screen.findByText("Buy ZZZZ Stock")).toBeInTheDocument();
  });

  it("quick trade: greys out \"Get Quote\" for an unrecognized ticker instead of letting a typo submit", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    // No mock override for getSymbolSearch -- the beforeEach default (empty
    // results) applies, matching a genuinely unrecognized/garbled ticker.

    render(
      <MemoryRouter initialEntries={["/paper-broker?view=trade"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();

    const input = screen.getByTestId("quick-trade-symbol-input");
    fireEvent.change(input, { target: { value: "gbpdzd" } });

    const getQuoteBtn = await screen.findByText("Get Quote");
    await waitFor(() => {
      expect(getQuoteBtn).toBeDisabled();
    });
    expect(screen.getByText(/Not a recognized ticker yet/i)).toBeInTheDocument();

    // Clicking a disabled button is a no-op -- no quote lookup is ever fired.
    fireEvent.click(getQuoteBtn);
    expect(api.getDataQuotes).not.toHaveBeenCalled();
  });

  it("quick trade: a ?quickTradeSymbol= URL param (handoff from SymbolScreener) prefills and fetches on mount", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getDataQuotes).mockResolvedValue({
      ZZZZ: { symbol: "ZZZZ", price: 42.5, bid: 42.4, ask: 42.6, timestamp: "2026-08-20T14:00:00Z", is_stale: false, source: "fmp" },
    });

    render(
      <MemoryRouter initialEntries={["/paper-broker?quickTradeSymbol=zzzz"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(api.getDataQuotes).toHaveBeenCalledWith(["ZZZZ"]);
    });
    expect(await screen.findByText("Buy ZZZZ Stock")).toBeInTheDocument();
    expect(screen.getByTestId("quick-trade-symbol-input")).toHaveValue("ZZZZ");
  });

  it("quick trade: a slow quote for an earlier ticker never overwrites a newer one (last request wins)", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    let releaseZzzz!: () => void;
    const zzzz = { symbol: "ZZZZ", price: 42.5, bid: 42.4, ask: 42.6, timestamp: "2026-08-20T14:00:00Z", is_stale: false, source: "fmp" };
    const yyyy = { symbol: "YYYY", price: 10.0, bid: 9.9, ask: 10.1, timestamp: "2026-08-20T14:00:00Z", is_stale: false, source: "fmp" };
    vi.mocked(api.getDataQuotes).mockImplementation((syms: string[]) =>
      syms[0] === "ZZZZ"
        ? new Promise((resolve) => { releaseZzzz = () => resolve({ ZZZZ: zzzz }); })
        : Promise.resolve({ YYYY: yyyy }),
    );
    vi.mocked(api.getSymbolSearch).mockImplementation((q) =>
      Promise.resolve(
        q.toUpperCase() === "YYYY"
          ? { query: q, results: [{ symbol: "YYYY", name: "Newer Corp", currency: "USD", exchange: "NASDAQ", exchange_full_name: null }], reason: null }
          : { query: q, results: [], reason: null }
      )
    );

    // 1st request: the ?quickTradeSymbol= handoff asks for ZZZZ, held slow.
    render(
      <MemoryRouter initialEntries={["/paper-broker?quickTradeSymbol=zzzz"]}>
        <PaperBroker />
      </MemoryRouter>
    );
    await waitFor(() => expect(api.getDataQuotes).toHaveBeenCalledWith(["ZZZZ"]));

    // 2nd request while ZZZZ is still in flight: the operator asks for YYYY.
    const input = screen.getByTestId("quick-trade-symbol-input");
    fireEvent.change(input, { target: { value: "yyyy" } });
    await waitFor(() => expect(api.getDataQuotes).toHaveBeenCalledWith(["YYYY"]));
    expect(await screen.findByText("Buy YYYY Stock")).toBeInTheDocument();

    // The stale ZZZZ response lands last; it must not replace YYYY's ticket.
    await act(async () => { releaseZzzz(); });
    expect(screen.getByText("Buy YYYY Stock")).toBeInTheDocument();
    expect(screen.queryByText("Buy ZZZZ Stock")).not.toBeInTheDocument();
  });

  it("quick trade: shows an honest error when no live quote is available, never a fabricated $0 ticket", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: 105000,
      cash: 50000,
      buying_power: 100000,
    });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    // No entry for the requested symbol -- simulates a real, recognized
    // ticker whose live quote fetch itself comes back empty (e.g. a
    // since-delisted symbol). Recognized via getSymbolSearch so the
    // requireExactMatch gate lets the lookup through in the first place --
    // this test is specifically about the quote-fetch failure path, not the
    // unrecognized-ticker gate (see the "greys out" test above for that).
    vi.mocked(api.getSymbolSearch).mockImplementation((q) =>
      Promise.resolve(
        q.toUpperCase() === "NOSUCH"
          ? { query: q, results: [{ symbol: "NOSUCH", name: "No Such Corp", currency: "USD", exchange: "NASDAQ", exchange_full_name: null }], reason: null }
          : { query: q, results: [], reason: null }
      )
    );
    vi.mocked(api.getDataQuotes).mockResolvedValue({});

    render(
      <MemoryRouter initialEntries={["/paper-broker?view=trade"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();

    const input = screen.getByTestId("quick-trade-symbol-input");
    fireEvent.change(input, { target: { value: "nosuch" } });

    const getQuoteBtn = await screen.findByText("Get Quote");
    await waitFor(() => {
      expect(getQuoteBtn).not.toBeDisabled();
    });
    fireEvent.click(getQuoteBtn);

    expect(await screen.findByText(/No live quote available for "NOSUCH"/i)).toBeInTheDocument();
    expect(screen.queryByText("Buy NOSUCH Stock")).not.toBeInTheDocument();
  });

  describe("core hook loading/error UI", () => {
    // Deliberately never resolved/rejected within the test -- keeps the
    // corresponding useApi hook pinned in its initial `loading: true` state
    // so the loading skeleton assertion is stable.
    function pending<T>(): Promise<T> {
      return new Promise<T>(() => {});
    }

    it("shows a loading placeholder for the portfolio while the fetch is pending", async () => {
      vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
        equity: 100000,
        cash: 100000,
        buying_power: 100000,
      });
      vi.mocked(api.getPaperPortfolio).mockReturnValue(pending());
      vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);

      render(
        <MemoryRouter>
          <PaperBroker />
        </MemoryRouter>
      );

      expect(await screen.findByText("Loading portfolio...")).toBeInTheDocument();
    });

    it("shows an inline error message for the portfolio when the fetch rejects", async () => {
      vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
        equity: 100000,
        cash: 100000,
        buying_power: 100000,
      });
      vi.mocked(api.getPaperPortfolio).mockRejectedValue(new Error("portfolio boom"));
      vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);

      render(
        <MemoryRouter>
          <PaperBroker />
        </MemoryRouter>
      );

      expect(await screen.findByText(/Failed to load portfolio: portfolio boom/i)).toBeInTheDocument();
    });

    it("shows a loading placeholder for closed trades while the fetch is pending", async () => {
      vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
        equity: 100000,
        cash: 100000,
        buying_power: 100000,
      });
      vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
      vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
      vi.mocked(api.getPaperBrokerClosedTrades).mockReturnValue(pending());

      render(
        <MemoryRouter initialEntries={["/paper-broker?view=closed"]}>
          <PaperBroker />
        </MemoryRouter>
      );

      expect(await screen.findByText("Loading closed trades...")).toBeInTheDocument();
    });

    it("shows an inline error message for closed trades when the fetch rejects", async () => {
      vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
        equity: 100000,
        cash: 100000,
        buying_power: 100000,
      });
      vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
      vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
      vi.mocked(api.getPaperBrokerClosedTrades).mockRejectedValue(new Error("closed trades boom"));

      render(
        <MemoryRouter initialEntries={["/paper-broker?view=closed"]}>
          <PaperBroker />
        </MemoryRouter>
      );

      expect(await screen.findByText(/Failed to load closed trades: closed trades boom/i)).toBeInTheDocument();
    });

    it("shows a loading placeholder for the account summary while the fetch is pending", async () => {
      vi.mocked(api.getPaperBrokerAccount).mockReturnValue(pending());
      vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
      vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);

      render(
        <MemoryRouter>
          <PaperBroker />
        </MemoryRouter>
      );

      expect(await screen.findByText("Loading account summary...")).toBeInTheDocument();
    });
  });
});
