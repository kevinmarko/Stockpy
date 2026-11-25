/**
 * Portfolio.test.tsx — renders against the real mock API. Covers the
 * account-truth tiles, the absence of the removed "Active follows" section, and that
 * an unavailable account snapshot renders the honest error state rather than
 * a fabricated $0 portfolio.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Portfolio } from "./Portfolio";
import { api } from "../api/client";
import { ApiError } from "../api/types";

function renderPortfolio() {
  return render(
    <MemoryRouter>
      <Portfolio />
    </MemoryRouter>
  );
}

describe("Portfolio screen (real mock API)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders total equity, buying power, dividends, and positions from the real mock account", async () => {
    renderPortfolio();

    expect(await screen.findByText("Total equity")).toBeInTheDocument();
    expect(screen.getByText("Buying power")).toBeInTheDocument();
    expect(screen.getByText("Dividends")).toBeInTheDocument();
    // "Positions" appears both as a summary tile label and the section heading.
    expect(screen.getAllByText("Positions").length).toBeGreaterThan(0);
  });

  it("renders a stale badge when the account snapshot's is_stale is true, and omits it otherwise", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValueOnce({
      total_equity: 1000,
      buying_power: 100,
      total_unrealized_pl: 0,
      total_dividends: 0,
      position_count: 0,
      positions: [],
      source: "cache",
      fetched_at: new Date().toISOString(),
      is_stale: true,
      age_hours: 30,
    });

    renderPortfolio();

    const badge = await screen.findByText("stale");
    expect(badge).toBeInTheDocument();
    // Native title= never fires on tap; the age explanation is now a
    // tap-to-open InfoTip (see components/ui.tsx) -- closed by default,
    // opened by clicking the badge, and readable via role="tooltip".
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
    await userEvent.click(badge);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("30.0h old");
  });

  it("an unpriced Robinhood position renders '—' for market value and P&L, never $0 / -100%", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValueOnce({
      total_equity: 1000,
      buying_power: 100,
      total_unrealized_pl: 0,
      total_dividends: 0,
      position_count: 1,
      positions: [
        {
          symbol: "ZZZQ",
          qty: 10,
          avg_cost: 50,
          current_price: null,
          market_value: null,
          unrealized_pl: null,
          unrealized_pl_pct: null,
        },
      ],
      source: "db",
      fetched_at: new Date().toISOString(),
      is_stale: false,
      age_hours: 1,
    });

    renderPortfolio();

    const pl = await screen.findByTestId("portfolio-position-pl-ZZZQ");
    expect(pl).toHaveTextContent(/^—$/);
    expect(screen.queryByText(/-100/)).not.toBeInTheDocument();
    expect(screen.getByText(/10 sh @ \$50\.00/)).toBeInTheDocument();
    expect(screen.queryByText(/\(now/)).not.toBeInTheDocument();
    // The card itself must not wear the green "gain" tint for an unknown P&L.
    const card = screen.getByTestId("portfolio-position-card-ZZZQ");
    expect(card.style.backgroundColor).toBe("");
    expect(card.style.borderColor).toBe("");
  });

  it("a realized trade with an unknown P&L and an unknown average return are neutral, not green", async () => {
    vi.spyOn(api, "getRealized").mockResolvedValueOnce({
      summary: {
        n_trades: 1, total_realized_pnl: 0, win_rate: null, avg_win: null, avg_loss: null,
        profit_factor: null, avg_return_pct: null, avg_holding_days: null,
        best_trade_pnl: null, worst_trade_pnl: null, gross_profit: 0, gross_loss: 0,
      },
      trades: [
        {
          symbol: "QQQX", quantity: 2, entry_ts: null, exit_ts: null, entry_price: null, exit_price: null,
          realized_pnl: null, return_pct: null, holding_days: 3,
        },
      ],
      n_fills: 2,
      available: true,
    });
    renderPortfolio();
    const link = (await screen.findByText("QQQX")).closest("a") as HTMLElement;
    const pnl = within(link).getAllByText("—")[0];
    expect(pnl.style.color).toBe("var(--text-muted)");
    const avgValue = screen.getByText("Avg return").closest(".tile")?.querySelector(".tile-value");
    expect(avgValue).not.toBeNull();
    expect(avgValue!.className).not.toMatch(/\bpos\b|\bneg\b/);
  });

  it("an unknown account total (null equity/buying power/dividends, null avg cost) renders '—', never $0", async () => {
    vi.spyOn(api, "getPortfolio").mockResolvedValueOnce({
      total_equity: null,
      buying_power: null,
      total_unrealized_pl: 0,
      total_dividends: null,
      position_count: 1,
      positions: [
        {
          symbol: "NULLCOST",
          qty: 3,
          avg_cost: null,
          current_price: 10,
          market_value: 30,
          unrealized_pl: null,
          unrealized_pl_pct: null,
        },
      ],
      source: "cache",
      fetched_at: new Date().toISOString(),
      is_stale: false,
      age_hours: 1,
    });

    renderPortfolio();

    const label = await screen.findByText("Total equity");
    expect(label).toBeInTheDocument();
    expect(screen.getAllByText("—").length).toBeGreaterThanOrEqual(3);
    expect(screen.queryByText("$0")).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(screen.getByText(/3 sh @ —/)).toBeInTheDocument();
  });

  it("an unavailable account snapshot renders the honest error state, never a fabricated $0 portfolio", async () => {
    vi.spyOn(api, "getPortfolio").mockRejectedValueOnce(
      new ApiError("no account snapshot cached yet", 404)
    );

    renderPortfolio();

    expect(await screen.findByText("Nothing here yet")).toBeInTheDocument();
    // Never falls through to render tiles with fabricated zero values.
    expect(screen.queryByText("Total equity")).not.toBeInTheDocument();
  });

  it("renders the realized-performance section from broker order history", async () => {
    renderPortfolio();
    expect(await screen.findByText("Realized performance")).toBeInTheDocument();
    // "Realized performance" is a static heading, always present -- but the
    // Win rate/Profit factor tiles only render once the async getRealized()
    // fetch resolves (realized.loading -> false), a strictly later point in
    // time. A synchronous getByText() right after the awaited heading races
    // that still-pending promise -- reliable on a fast local machine, flaky
    // under CI's slower/contended runners. findByText waits for it properly.
    expect(await screen.findByText("Win rate")).toBeInTheDocument();
    expect(screen.getByText("Profit factor")).toBeInTheDocument();
  });

  it("no cached realized trades renders the honest empty state, not a fabricated win rate", async () => {
    vi.spyOn(api, "getRealized").mockResolvedValueOnce({
      summary: {
        n_trades: 0,
        total_realized_pnl: 0,
        win_rate: null,
        avg_win: null,
        avg_loss: null,
        profit_factor: null,
        avg_return_pct: null,
        avg_holding_days: null,
        best_trade_pnl: null,
        worst_trade_pnl: null,
        gross_profit: 0,
        gross_loss: 0,
      },
      trades: [],
      n_fills: 0,
      available: false,
    });
    renderPortfolio();
    expect(await screen.findByText("No realized trades cached yet.")).toBeInTheDocument();
  });

  it("renders no 'Active follows' section (Follow-a-Pilot was removed)", async () => {
    renderPortfolio();

    expect(await screen.findByText("Reconciliation")).toBeInTheDocument();
    expect(screen.queryByText("Active follows")).not.toBeInTheDocument();
    expect(screen.queryByText("You aren't following any Pilots yet.")).not.toBeInTheDocument();
  });

  // ---- G12: held-vs-signal reconciliation (client-side, no backend change) ----

  it("both reconciliation buckets render '—', never a fabricated symbol, when every held position has a signal and no BUY signal is unheld", async () => {
    // The real mock's default fixtures happen to have every held position
    // (AAPL/MSFT/NVDA/V/COST/DUK) already in GET /universe, and the only two
    // BUY-tagged universe symbols (AAPL, NVDA) are both already held -- so
    // this is the honest, un-forced empty-both-buckets case.
    renderPortfolio();
    expect(await screen.findByText("Reconciliation")).toBeInTheDocument();
    // "Held, no signal" / "Signalled, not held" each appear twice (KPI tile
    // label + list sub-heading) -- assert presence via getAllByText.
    expect((await screen.findAllByText("Held, no signal")).length).toBe(2);
    expect(screen.getAllByText("Signalled, not held").length).toBe(2);
    const heldList = screen.getByTestId("held-no-signal-list");
    const signalledList = screen.getByTestId("signalled-not-held-list");
    expect(heldList).toHaveTextContent("—");
    expect(signalledList).toHaveTextContent("—");
  });

  it("a held position absent from the tracked universe surfaces under 'Held, no signal'", async () => {
    vi.spyOn(api, "getUniverse").mockResolvedValueOnce({
      symbols: [{ symbol: "AAPL", action: "BUY" }], // MSFT/NVDA/V/COST/DUK (all held) are absent
    });
    renderPortfolio();
    const heldList = await screen.findByTestId("held-no-signal-list");
    expect(heldList).toHaveTextContent("MSFT");
    expect(heldList).toHaveTextContent("DUK");
    // AAPL IS in the universe -- must not appear in "held, no signal".
    expect(heldList).not.toHaveTextContent("AAPL");
  });

  it("an unheld BUY-signalled symbol surfaces under 'Signalled, not held'; a non-BUY unheld symbol does not", async () => {
    vi.spyOn(api, "getUniverse").mockResolvedValueOnce({
      symbols: [
        { symbol: "AAPL", action: "BUY" }, // held -- must not appear
        { symbol: "TSLA", action: "STRONG BUY" }, // unheld BUY -- must appear
        { symbol: "XOM", action: "HOLD" }, // unheld but not BUY -- must not appear
        { symbol: "T", action: null }, // unheld, no action at all -- must not appear
      ],
    });
    renderPortfolio();
    const signalledList = await screen.findByTestId("signalled-not-held-list");
    expect(signalledList).toHaveTextContent("TSLA");
    expect(signalledList).not.toHaveTextContent("AAPL");
    expect(signalledList).not.toHaveTextContent("XOM");
    expect(signalledList).not.toHaveTextContent(/\bT\b/);
  });

  // ---- G14: buying-power overlay on the equity curve ----

  it("renders a buying-power overlay checkbox, enabled when the curve has data", async () => {
    renderPortfolio();
    const checkbox = await screen.findByTestId("buying-power-overlay-checkbox");
    expect(checkbox).not.toBeChecked();
    // The checkbox mounts immediately, disabled by default, while the
    // equity-curve query is still in flight (its disabled= is derived from
    // equity.data, a separate async fetch from the one findByTestId above
    // waited on) -- wait for that fetch to resolve and the checkbox to
    // reflect the real (non-empty) mock curve data, rather than asserting
    // against a still-loading first render.
    await waitFor(() => expect(checkbox).not.toBeDisabled());
    await userEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    // Data exists, so the "no history" caption must not show once toggled on.
    expect(screen.queryByText("No buying-power history in the selected range.")).not.toBeInTheDocument();
  });

  it("disables the buying-power overlay checkbox and never fabricates an overlay when the curve is empty", async () => {
    vi.spyOn(api, "getEquityCurve").mockResolvedValue({
      range: "3M",
      curve: [
        { date: "2026-07-01", value: 1000 },
        { date: "2026-07-02", value: 1010 },
      ],
      buying_power_curve: [],
    });
    renderPortfolio();
    const checkbox = await screen.findByTestId("buying-power-overlay-checkbox");
    expect(checkbox).toBeDisabled();
  });
});

// Moved here from Dashboard.test.tsx with the buttons themselves (operator
// cockpit plan, item A4): behavior unchanged -- an advisory-only explanation,
// never a live order action.
describe("Portfolio screen — Liquidate/Rebalance advisory modal", () => {
  afterEach(() => vi.restoreAllMocks());

  it("opens a safe advisory-only modal on Liquidate — never a live order action", async () => {
    const user = userEvent.setup();
    renderPortfolio();
    const liquidateBtn = await screen.findByRole("button", { name: "Liquidate" });

    await user.click(liquidateBtn);

    const dialog = await screen.findByRole("dialog", { name: "Liquidate Portfolio" });
    expect(within(dialog).getByText(/advisory-only platform/i)).toBeInTheDocument();
    expect(within(dialog).getByText(/manually open your Robinhood app/i)).toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "Understood" }));
    expect(screen.queryByRole("dialog", { name: "Liquidate Portfolio" })).not.toBeInTheDocument();
  });

  it("opens the same advisory modal, correctly labeled, on Rebalance", async () => {
    const user = userEvent.setup();
    renderPortfolio();
    const rebalanceBtn = await screen.findByRole("button", { name: "Rebalance" });

    await user.click(rebalanceBtn);

    const dialog = await screen.findByRole("dialog", { name: "Rebalance Portfolio" });
    expect(within(dialog).getByText(/advisory-only platform/i)).toBeInTheDocument();
  });
});
