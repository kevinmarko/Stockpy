import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router";
import { PaperBroker } from "./PaperBroker";
import { api } from "../api/client";
import { MOCK_CORPORATE_ACTIONS, MOCK_PAPER_PORTFOLIO, MOCK_PAPER_PORTFOLIO_ERROR, mockApi, mockPaperPositionNotHeld } from "../api/mock";
import type { PaperBrokerOrder, PaperPortfolioResponse, PaperSessionStatus } from "../api/types";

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

const SESSION_UNKNOWN: PaperSessionStatus = {
  generated_at: "2026-11-25T15:00:00Z", state: "unknown", session: null, clock_source: "offline_calendar", window_start: null, window_end: null,
  reason: "ext_clock_failed", settings: { max_spread_bps: null, limit_buffer_bps: null, exit_limit_buffer_bps: null, max_quote_age_seconds: null },
  ext_skips_today: null, ext_skips_error: "orders db unreadable",
  ext_skips_scope: "main_pipeline entry decisions only",
};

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
      getPaperBookRisk: vi.fn(() => new Promise(() => {})),
      getPaperPositionDetail: vi.fn(),
      getPaperBrokerOrders: vi.fn(),
      getPaperBrokerClosedTrades: vi.fn(),
      resetPaperBroker: vi.fn(),
      getThresholds: vi.fn(() => Promise.resolve({ VRP: 0, MAX_KELLY: 0, VIX_HIGH: 0, OPTION_MIN_IVR: 0, REGIME_LOOKAHEAD_DAYS: 0, fmp_paper_starting_cash: 1000000 })),
      getPaperBrokerSession: vi.fn(),
      getCorporateActions: vi.fn(),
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
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue(SESSION_UNKNOWN);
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
        unpriced: false,
        strategy_id: "strategy_A",
        pilot_id: null,
        experiment_arm: null,
        entry_session: null,
        entry_session_source: null,
        entry_ext_quote: null,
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
        session: null,
        session_source: null,
        ext_quote: null,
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
        entry_session: null,
        entry_session_source: null,
        entry_ext_quote: null,
        exit_session: null,
        exit_session_source: null,
        exit_ext_quote: null,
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

  it("a closed trade with an unmeasured P&L % renders '—' in a neutral colour, never green", async () => {
    // realized_pnl_pct is null when the entry price was degenerate. The cell
    // used to colour `(null ?? 0) >= 0` -- green, as if the trade had gained.
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue([
      {
        trade_id: 7, strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null,
        symbol: "NVDA", side: "BUY", qty: 1,
        entry_ts: "2026-08-10T00:00:00Z", entry_price: 100, exit_ts: "2026-08-11T00:00:00Z", exit_price: 90,
        commission: 0, realized_pnl: -10, realized_pnl_pct: null, holding_period_days: 1, close_reason: "flatten",
        leg_group_id: null, entry_session: null, entry_session_source: null, entry_ext_quote: null,
        exit_session: null, exit_session_source: null, exit_ext_quote: null,
      },
    ]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    fireEvent.click(await screen.findByTestId("paper-view-closed"));
    const row = (await screen.findByText("NVDA")).closest("tr") as HTMLElement;
    const cells = within(row).getAllByRole("cell");
    const pctCell = cells.find((c) => c.textContent === "—") as HTMLElement;
    expect(pctCell).toBeDefined();
    expect(pctCell.style.color).toBe("var(--text-muted)");
  });

  it("an M1-withheld closed trade renders 'withheld' with the reason and no Autopsy button, never a crash or $0.00", async () => {
    // redact_trade_rows sends exit_price / realized_pnl / realized_pnl_pct as null with
    // outcome_withheld; the row used to call exit_price.toFixed() and blank the whole screen.
    const rows = await mockApi.getPaperBrokerClosedTrades(100);
    const withheld = rows.find((t) => t.outcome_withheld);
    expect(withheld).toBeDefined();
    expect(withheld!.exit_price).toBeNull();
    expect(withheld!.realized_pnl).toBeNull();
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue(rows);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    fireEvent.click(await screen.findByTestId("paper-view-closed"));
    const id = withheld!.trade_id;
    const exitCell = await screen.findByTestId(`paper-trade-exit-${id}`);
    expect(exitCell).toHaveTextContent("withheld");
    expect(within(exitCell).getByText("withheld")).toHaveAttribute("title", withheld!.outcome_withheld!);
    const pnlCell = screen.getByTestId(`paper-trade-pnl-${id}`);
    expect(pnlCell).toHaveTextContent("withheld");
    const row = exitCell.closest("tr") as HTMLElement;
    expect(row.textContent).not.toMatch(/\$0\.00|NaN/);
    expect(within(row).queryByRole("button", { name: /Autopsy/ })).not.toBeInTheDocument();
    expect(screen.getByTestId(`paper-trade-autopsy-withheld-${id}`)).toBeInTheDocument();
    // the other rows still render their outcomes and their Autopsy buttons
    expect(screen.getAllByRole("button", { name: /Autopsy/ }).length).toBe(rows.length - 1);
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
        session: null,
        session_source: null,
        ext_quote: null,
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
        session: null,
        session_source: null,
        ext_quote: null,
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

  it("a partially filled order shows filled of ordered qty and a 'partially filled' status", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([
      {
        order_id: "part_1",
        symbol: "THIN",
        side: "SELL",
        qty: 8000,
        price: 10.02,
        status: "partially_filled",
        filled_qty: 5000,
        filled_avg_price: 10.02,
        created_at: "2026-11-24T15:05:00Z",
        strategy_id: "main_pipeline",
        pilot_id: null,
        experiment_arm: null,
        session: "regular",
        session_source: "order_time",
        ext_quote: null,
      },
    ]);

    render(
      <MemoryRouter initialEntries={["/paper-broker?view=orders"]}>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByTestId("paper-order-filled-part_1")).toHaveTextContent("5000 of 8000 @ $10.02");
    expect(screen.getByTestId("paper-order-status-part_1")).toHaveTextContent("partially filled");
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

  it("the Corporate actions tab is deep-linkable (?view=corporate-actions) and renders attention first", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getCorporateActions).mockResolvedValue(MOCK_CORPORATE_ACTIONS);
    render(
      <MemoryRouter initialEntries={["/paper-broker?view=corporate-actions"]}>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByTestId("paper-view-corporate-actions")).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByTestId("ca-panel")).toBeInTheDocument();
    expect(screen.getByTestId("ca-attention")).toHaveTextContent("split_type_blank");
    expect(api.getCorporateActions).toHaveBeenCalledTimes(1);
  });

  // batch review 15 br015: the paper-sleeves ledger is a separate, read-only account.
  it("auto-selects a MAIN-ledger symbol, never a sleeves-only one (whose Buy/Sell would trade main)", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    const main = { ...AAPL_PORTFOLIO.positions[0], symbol: "GOOG", strategy_id: "Manual Trade", owner_kind: "manual" as const,
                   owner_label: "Manual Trade", counts_toward_track_record: false, market_value: 100, ledger: "main" as const };
    // Bigger and priced: the old default (largest priced leg) picked it.
    const sleeves = { ...main, symbol: "AVGO", strategy_id: "module/multifactor", owner_kind: "module" as const,
                      owner_label: "multifactor", market_value: 99999, ledger: "sleeves" as const };
    vi.mocked(api.getPaperPortfolio).mockResolvedValue({ ...AAPL_PORTFOLIO, positions: [main, sleeves] });
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    await waitFor(() => expect(api.getPaperPositionDetail).toHaveBeenCalledWith("GOOG"));
    expect(api.getPaperPositionDetail).not.toHaveBeenCalledWith("AVGO");
    // The workbench names the sleeves leg it leaves out, and its link opens the Sleeves ledger tab.
    const note = await screen.findByTestId("sleeves-ledger-notice");
    vi.mocked(api.getPaperBrokerPositions).mockResolvedValue([]);
    vi.mocked(api.getPaperBrokerClosedTrades).mockResolvedValue([]);
    fireEvent.click(within(note).getByRole("button", { name: "Sleeves ledger" }));
    expect(await screen.findByTestId("paper-view-sleeves")).toHaveAttribute("aria-selected", "true");
  });

  it("the Sleeves ledger tab reads ?ledger=sleeves only and hides the MAIN account's strip and Reset", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockImplementation((l) => mockApi.getPaperBrokerAccount(l));
    vi.mocked(api.getPaperBrokerPositions).mockImplementation((l) => mockApi.getPaperBrokerPositions(l));
    vi.mocked(api.getPaperBrokerOrders).mockImplementation((n, l) => mockApi.getPaperBrokerOrders(n, l));
    vi.mocked(api.getPaperBrokerClosedTrades).mockImplementation((n, sym, l) => mockApi.getPaperBrokerClosedTrades(n, sym, l));
    render(
      <MemoryRouter initialEntries={["/paper-broker?view=sleeves"]}>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByTestId("paper-sleeves-panel")).toBeInTheDocument();
    expect(await screen.findByTestId("paper-sleeves-positions")).toBeInTheDocument();
    expect(api.getPaperBrokerPositions).toHaveBeenCalledWith("sleeves");
    expect(screen.queryByTestId("paper-account-strip")).toBeNull();
    expect(screen.queryByRole("button", { name: /Reset Paper Account/i })).toBeNull();
  });

  it("the Corporate actions tab does not fetch until it is opened", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.getCorporateActions).mockResolvedValue(MOCK_CORPORATE_ACTIONS);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    fireEvent.click(await screen.findByTestId("paper-view-corporate-actions"));
    expect(await screen.findByTestId("ca-panel")).toBeInTheDocument();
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
    vi.mocked(api.resetPaperBroker).mockResolvedValue({ status: "reset", cash: 1000000 });

    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );

    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();

    const resetBtn = screen.getByText("Reset Paper Account");
    fireEvent.click(resetBtn);

    expect(screen.getByText("Reset Paper Broker", { selector: "h2" })).toBeInTheDocument();

    // The seed comes from the live setting (fmp_paper_starting_cash), not a literal.
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(1000000));
    const confirmBtn = screen.getByRole("button", { name: "Reset" });
    fireEvent.click(confirmBtn);

    await waitFor(() => {
      expect(api.resetPaperBroker).toHaveBeenCalledWith(1000000);
    });
  });

  it("a failed reset keeps the modal open and shows the error", async () => {
    vi.mocked(api.getThresholds).mockResolvedValue({ fmp_paper_starting_cash: 1000000 } as never);
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.resetPaperBroker).mockRejectedValue(new Error("reset blew up"));
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Reset Paper Account"));
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(1000000));
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(await screen.findByText("reset blew up")).toBeInTheDocument();
    expect(screen.getByText("Reset Paper Broker", { selector: "h2" })).toBeInTheDocument();
  });

  it("the reset prefill is fetched when the modal opens, not at mount", async () => {
    vi.mocked(api.getThresholds).mockReset();
    vi.mocked(api.getThresholds).mockResolvedValueOnce({ fmp_paper_starting_cash: 2000000 } as never);
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    const before = vi.mocked(api.getThresholds).mock.calls.length;
    fireEvent.click(screen.getByText("Reset Paper Account"));
    expect(screen.getByLabelText("Starting cash")).toBeDisabled();
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(2000000));
    expect(vi.mocked(api.getThresholds).mock.calls.length).toBe(before + 1);
  });

  it("reset cash is empty (not a guessed number) when the live setting is unavailable", async () => {
    vi.mocked(api.getThresholds).mockResolvedValue({ fmp_paper_starting_cash: null } as never);
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Reset Paper Account"));
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).not.toBeDisabled());
    expect(screen.getByLabelText("Starting cash")).toHaveValue(null);
    expect(screen.getByRole("button", { name: "Reset" })).toBeDisabled();
  });

  it("reset cash input returns to the live setting each time the modal is reopened", async () => {
    vi.mocked(api.getThresholds).mockResolvedValue({ fmp_paper_starting_cash: 1000000 } as never);
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Reset Paper Account"));
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(1000000));
    fireEvent.change(screen.getByLabelText("Starting cash"), { target: { value: "123" } });
    expect(screen.getByLabelText("Starting cash")).toHaveValue(123);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByText("Reset Paper Account"));
    // Reopening refetches the live setting; the typed value is gone.
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(1000000));
  });

  it("an order's session_error reaches its quote detail only, not its session tag; the fill is not blamed on a missing quote", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([
      { order_id: "err_1", symbol: "AAPL", side: "BUY", qty: 1, price: 100, status: "filled", filled_qty: 1, filled_avg_price: 100,
        strategy_id: null, pilot_id: null, experiment_arm: null, created_at: "2026-11-24T21:00:00Z",
        session: "post", session_source: "order_kind", ext_quote: null, session_error: "snapshot db locked" },
    ]);
    render(
      <MemoryRouter initialEntries={["/paper-broker?view=orders"]}>
        <PaperBroker />
      </MemoryRouter>
    );
    const tag = await screen.findByTestId("paper-order-session-err_1");
    expect(within(tag).getByTestId("session-tag").getAttribute("title") ?? "").not.toContain("snapshot db locked");
    expect(within(tag).getByTestId("session-tag")).toHaveTextContent(/after/i);
    fireEvent.click(screen.getByRole("button", { name: /Show quote and fill details for order err_1/ }));
    const detail = await screen.findByTestId("paper-order-quote-err_1");
    expect(detail).toHaveTextContent("snapshot db locked");
    expect(detail).not.toHaveTextContent("No extended-hours quote recorded");
  });

  it("orders show a Session column: ext_post tagged After-hours, unrecorded is 'unknown' (never Regular), quote expands", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    const base = {
      side: "BUY", qty: 10, price: 100, status: "filled", filled_qty: 10, filled_avg_price: 100,
      strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null,
    } as const;
    const rows: PaperBrokerOrder[] = [
      { ...base, order_id: "post_1", symbol: "AAPL", created_at: "2026-11-24T21:00:00Z", order_kind: "ext_post",
        session: "post", session_source: "order_kind",
        ext_quote: { bid: 99.9, ask: 100.1, bid_size: 200, ask_size: null, quote_ts: null, quote_age_s: 3, spread_bps: 20, limit_price: 100.2, fill_side: "ask", qty_over_touch_size: null } },
      { ...base, order_id: "unk_1", symbol: "MSFT", created_at: "2026-11-24T20:00:00Z", session: null, session_source: null, ext_quote: null },
    ];
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue(rows);
    render(
      <MemoryRouter initialEntries={["/paper-broker?view=orders"]}>
        <PaperBroker />
      </MemoryRouter>
    );
    const post = await screen.findByTestId("paper-order-session-post_1");
    expect(post).toHaveTextContent("After-hours");
    const unk = screen.getByTestId("paper-order-session-unk_1");
    expect(unk).toHaveTextContent("unknown");
    expect(unk).not.toHaveTextContent("Regular");
    fireEvent.click(screen.getByRole("button", { name: /Show quote and fill details for order post_1/ }));
    const detail = within(await screen.findByTestId("paper-order-quote-post_1"));
    expect(detail.getByTestId("ext-quote-ask-size")).toHaveTextContent("—");
    expect(detail.getByTestId("ext-quote-quote-time")).toHaveTextContent("—");
    fireEvent.click(screen.getByRole("button", { name: /Show quote and fill details for order unk_1/ }));
    expect(await screen.findByText(/No extended-hours quote recorded/)).toBeInTheDocument();
  });

  it("a tiny share of ADV reads <0.01%, never 0.00%", async () => {
    const { fmtAdvShare } = await import("../components/paper/FillDetail");
    expect(fmtAdvShare(0.00000027)).toBe("<0.01%");
    expect(fmtAdvShare(0.05)).toBe("5.00%");
    expect(fmtAdvShare(0)).toBe("0.00%");
    expect(fmtAdvShare(null)).toBe("—");
  });

  it("orders show the stored fill impact: measured bps with % of ADV, else a dash with the reason, never 0", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    const base = {
      side: "BUY", qty: 10, price: 100, status: "filled", filled_qty: 10, filled_avg_price: 100,
      strategy_id: "main_pipeline", pilot_id: null, experiment_arm: null, created_at: "2026-11-24T15:00:00Z",
      session: "regular", session_source: "order_time", ext_quote: null,
    } as const;
    const rows: PaperBrokerOrder[] = [
      { ...base, order_id: "imp_1", symbol: "THIN",
        fill: { impact_bps: 89.44, impact_reason: null, adv_participation: 0.05, adv_shares: 100000, cap_qty: 5000,
                cap_basis: "adv_participation", cap_budget: "exit", capped: true, liquidity_tier: "small_cap",
                notes: ["touch size unknown"] } },
      { ...base, order_id: "touch_1", symbol: "AAPL",
        fill: { impact_bps: null, impact_reason: "not charged: fill at the displayed touch (spread_paid)",
                adv_participation: null, adv_shares: null, cap_qty: null, cap_basis: null, cap_budget: null,
                capped: null, liquidity_tier: null, notes: [] } },
      { ...base, order_id: "old_1", symbol: "MSFT", fill: null },
    ];
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue(rows);
    render(
      <MemoryRouter initialEntries={["/paper-broker?view=orders"]}>
        <PaperBroker />
      </MemoryRouter>
    );
    const measured = await screen.findByTestId("paper-order-impact-imp_1");
    expect(measured).toHaveTextContent("89.4 bps");
    expect(measured).toHaveTextContent("5.00% ADV");
    const touch = screen.getByTestId("paper-order-impact-touch_1");
    expect(touch).toHaveTextContent("—");
    expect(touch).not.toHaveTextContent(/\b0(\.0)? bps/);
    expect(touch.getAttribute("title")).toContain("displayed touch");
    expect(screen.getByTestId("paper-order-impact-old_1").getAttribute("title")).toContain("No fill context recorded");

    fireEvent.click(screen.getByRole("button", { name: /Show quote and fill details for order imp_1/ }));
    const detail = within(await screen.findByTestId("paper-order-quote-imp_1"));
    expect(detail.getByTestId("fill-detail")).toHaveTextContent("89.44 bps");
    expect(detail.getByTestId("fill-detail")).toHaveTextContent("Share of ADV5.00%");
    expect(detail.getByTestId("fill-detail")).toHaveTextContent("cut this order short");
    expect(detail.getByTestId("fill-detail-notes")).toHaveTextContent("touch size unknown");
    fireEvent.click(screen.getByRole("button", { name: /Show quote and fill details for order old_1/ }));
    expect(within(await screen.findByTestId("paper-order-quote-old_1")).getByTestId("fill-detail-empty")).toBeInTheDocument();
  });

  it("shows the paper session indicator, handling an unknown clock", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 100000, cash: 100000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    fireEvent.click(await screen.findByTestId("paper-session-toggle"));
    expect(await screen.findByTestId("paper-session-state")).toHaveTextContent("Unknown");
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

  it("null account values render '—', never $0.00; the error and unpriced symbols are shown", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({
      equity: null, cash: 50000, buying_power: null, unpriced_symbols: ["AAPL", "MSFT"], error: "quote feed down",
    } as never);
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$50,000.00")).toBeInTheDocument();
    expect(screen.getByTestId("paper-account-equity")).toHaveTextContent("—");
    expect(screen.getByTestId("paper-account-buying-power")).toHaveTextContent("—");
    expect(screen.getByTestId("paper-account-strip")).not.toHaveTextContent("$0.00");
    expect(screen.getByTestId("paper-account-unpriced")).toHaveTextContent("partly at cost: AAPL, MSFT");
    expect(screen.getByTestId("paper-account-error")).toHaveTextContent("quote feed down");
  });

  it("orders and closed trades are not fetched until their tab is first opened, then refetch once per reopen", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    expect(api.getPaperBrokerOrders).not.toHaveBeenCalled();
    expect(api.getPaperBrokerClosedTrades).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    expect(await screen.findByText("No recent orders")).toBeInTheDocument();
    expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(1);
    expect(api.getPaperBrokerClosedTrades).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("paper-view-closed"));
    expect(await screen.findByText("No closed trades")).toBeInTheDocument();
    expect(api.getPaperBrokerClosedTrades).toHaveBeenCalledTimes(1);
    // Reopening Orders refetches once in the background; Closed (hidden now) does not.
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    await waitFor(() => expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(2));
    expect(api.getPaperBrokerClosedTrades).toHaveBeenCalledTimes(1);
  });

  it("reopening the Orders tab keeps the old rows visible while it refetches and shows freshness", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    const row = (id: string, symbol: string) => ({
      symbol, side: "BUY", qty: 1, status: "filled", filled_qty: 1, filled_avg_price: 10, order_id: id, price: 10,
      created_at: "2026-08-12T00:00:00Z", strategy_id: "s", pilot_id: null, experiment_arm: null,
      session: null, session_source: null, ext_quote: null,
    }) as unknown as PaperBrokerOrder;
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValueOnce([row("1", "OLDX")]);
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    expect(await screen.findByText("OLDX")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("paper-orders-fresh")).toHaveTextContent(/^updated /));
    fireEvent.click(screen.getByTestId("paper-view-closed"));
    await screen.findByText("No closed trades");
    expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(1);

    let resolveNext: (v: PaperBrokerOrder[]) => void = () => {};
    vi.mocked(api.getPaperBrokerOrders).mockImplementationOnce(() => new Promise((r) => { resolveNext = r; }));
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    await waitFor(() => expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(2));
    // Mid-refetch: old row still on screen, no skeleton, caption says refreshing.
    expect(screen.getByText("OLDX")).toBeInTheDocument();
    expect(screen.queryByText("Loading orders...")).toBeNull();
    expect(screen.getByTestId("paper-orders-fresh")).toHaveTextContent("refreshing");
    await act(async () => { resolveNext([row("2", "NEWX")]); });
    expect(await screen.findByText("NEWX")).toBeInTheDocument();
    expect(screen.queryByText("OLDX")).toBeNull();
    await waitFor(() => expect(screen.getByTestId("paper-orders-fresh")).toHaveTextContent(/^updated /));
  });

  it("a reset while the Orders tab is hidden does not fetch until the tab is shown", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.resetPaperBroker).mockResolvedValue({ status: "reset", cash: 1000000 });
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    await screen.findByText("No recent orders");
    fireEvent.click(screen.getByTestId("paper-view-closed"));
    await screen.findByText("No closed trades");
    fireEvent.click(screen.getByText("Reset Paper Account"));
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(1000000));
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    await waitFor(() => expect(api.resetPaperBroker).toHaveBeenCalled());
    await waitFor(() => expect(api.getPaperBrokerClosedTrades).toHaveBeenCalledTimes(2));
    expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    await waitFor(() => expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(2));
  });

  it("a reset reloads the visible closed trades now and the hidden orders when shown", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.resetPaperBroker).mockResolvedValue({ status: "reset", cash: 1000000 });
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    await screen.findByText("No recent orders");
    fireEvent.click(screen.getByTestId("paper-view-closed"));
    await screen.findByText("No closed trades");
    fireEvent.click(screen.getByText("Reset Paper Account"));
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(1000000));
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    await waitFor(() => expect(api.getPaperBrokerClosedTrades).toHaveBeenCalledTimes(2));
    // Orders is hidden: it refetches when shown, not now.
    expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId("paper-view-orders"));
    await waitFor(() => expect(api.getPaperBrokerOrders).toHaveBeenCalledTimes(2));
  });

  it("the previous reset error is cleared when the modal is reopened", async () => {
    vi.mocked(api.getPaperBrokerAccount).mockResolvedValue({ equity: 105000, cash: 50000, buying_power: 100000 });
    vi.mocked(api.getPaperBrokerOrders).mockResolvedValue([]);
    vi.mocked(api.resetPaperBroker).mockRejectedValue(new Error("reset blew up"));
    render(
      <MemoryRouter>
        <PaperBroker />
      </MemoryRouter>
    );
    expect(await screen.findByText("$105,000.00")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Reset Paper Account"));
    await waitFor(() => expect(screen.getByLabelText("Starting cash")).toHaveValue(1000000));
    fireEvent.click(screen.getByRole("button", { name: "Reset" }));
    expect(await screen.findByText("reset blew up")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Cancel"));
    fireEvent.click(screen.getByText("Reset Paper Account"));
    expect(screen.queryByText("reset blew up")).toBeNull();
  });
});

