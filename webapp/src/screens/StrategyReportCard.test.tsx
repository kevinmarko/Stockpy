import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { StrategyReportCard } from "./StrategyReportCard";
import { api } from "../api/client";
import { sortModules } from "./PaperOutcomesPanel";
import { MOCK_KELLY_PACE } from "../api/mock";

function renderScreen() {
  return render(
    <MemoryRouter>
      <StrategyReportCard />
    </MemoryRouter>
  );
}

describe("StrategyReportCard", () => {
  it("renders all rows with their predicted and actual data", async () => {
    renderScreen();

    // 1. Deployable Pilot with both sides populated: "trend-following"
    const tf = await screen.findByTestId("report-card-row-trend-following");
    expect(within(tf).getByText("Trend Follower")).toBeInTheDocument();
    expect(within(tf).getByText("1.12")).toBeInTheDocument(); // predicted sharpe
    expect(within(tf).getByText("19.0%")).toBeInTheDocument(); // predicted max DD
    expect(within(tf).getByText("31.0%")).toBeInTheDocument(); // predicted PBO
    expect(within(tf).getByText("PASS")).toBeInTheDocument();
    expect(within(tf).getByText("0.95")).toBeInTheDocument(); // actual realized sharpe proxy
    expect(within(tf).getByText("$12,500.00")).toBeInTheDocument(); // actual max DD usd
    expect(within(tf).getByText("42")).toBeInTheDocument(); // trade count

    // 2. iron-condor: a retired options Pilot (removed from the catalog with
    // the options desk, 2026-09 step 4a). Its historical paper trades still
    // attribute, as a non-Pilot row whose predicted side is fully nulled with
    // the backend's retired reason -- never a fabricated backtest.
    const ic = screen.getByTestId("report-card-row-iron-condor");
    expect(within(ic).getByText("Iron Condor")).toBeInTheDocument();
    expect(within(ic).getByText("Retired")).toBeInTheDocument();
    expect(within(ic).getByText("non-pilot bucket")).toBeInTheDocument();
    expect(
      within(ic).getByText("retired options pilot (options desk removed 2026-09)")
    ).toBeInTheDocument();
    // Every nulled predicted field (sharpe/max DD/PBO/DSR/Gate) renders an
    // honest "—", never a fabricated "N/A" or "0".
    expect(within(ic).getAllByText("—").length).toBeGreaterThanOrEqual(5);
    expect(within(ic).queryByText("N/A")).not.toBeInTheDocument();
    expect(within(ic).queryByText("0")).not.toBeInTheDocument();
    // Actual side is still populated (this retired pilot HAS paper trades).
    expect(within(ic).getByText("1.35")).toBeInTheDocument();
    expect(within(ic).getByText("$8,400.00")).toBeInTheDocument();
    expect(within(ic).getByText("56")).toBeInTheDocument();
    expect(screen.queryByTestId("report-card-row-copula-stat-arb")).not.toBeInTheDocument();

    // 4. zero-trade Pilot: real predicted metrics, but zero paper trades ->
    // every actual evaluative field nulls out with an honest reason, while
    // trade_count (a real, meaningful 0) still renders.
    const zt = screen.getByTestId("report-card-row-zero-trade");
    expect(within(zt).getByText("Zero Trade Strategy")).toBeInTheDocument();
    expect(within(zt).getByText("PASS")).toBeInTheDocument();
    expect(within(zt).getByText("0")).toBeInTheDocument(); // trade_count, a real 0
    expect(within(zt).getByText("insufficient sample (n=0)")).toBeInTheDocument();

    // 5. non-Pilot bucket row: predicted side is fully null with the
    // backend's fixed "non-pilot bucket" reason string; a chip marks it as
    // not a catalog Pilot.
    const npb = screen.getByTestId("report-card-row-non-pilot-bucket");
    expect(within(npb).getByText("Legacy Discretionary")).toBeInTheDocument();
    expect(within(npb).getAllByText("non-pilot bucket").length).toBeGreaterThanOrEqual(1);
    expect(within(npb).getByText("0.88")).toBeInTheDocument();
    expect(within(npb).getByText("$22,000.00")).toBeInTheDocument();
    // The mock's honesty fixture: 3 closed trades with no realized P&L are
    // reported as unmeasured, not folded into the win rate as $0 non-wins.
    expect(within(npb).getByText("315 (3 unmeasured)")).toBeInTheDocument();

    // 6. actual side below the honesty floor (n=7)
    const ns = screen.getByTestId("report-card-row-new-strategy");
    expect(within(ns).getByText("New Strategy")).toBeInTheDocument();
    expect(within(ns).getByText("2.10")).toBeInTheDocument();
    expect(within(ns).getByText("7")).toBeInTheDocument();
    expect(within(ns).getByText("insufficient sample (n=7)")).toBeInTheDocument();
  });

  it("marks non-catalog rows with a 'non-pilot bucket' chip, never silently", async () => {
    renderScreen();

    // The row renders "non-pilot bucket" TWICE: once as the header chip
    // marking it as not a catalog Pilot, and once as the backend's real
    // `predicted.reason` string -- both honest, neither fabricated.
    const npb = await screen.findByTestId("report-card-row-non-pilot-bucket");
    expect(within(npb).getAllByText("non-pilot bucket").length).toBeGreaterThanOrEqual(2);

    // A real catalog Pilot row must NOT carry that chip.
    const tf = screen.getByTestId("report-card-row-trend-following");
    expect(within(tf).queryByText(/non-pilot bucket/)).not.toBeInTheDocument();
  });

  it("says a module-sleeve row covers already-seen trips only while M1 collects, and on no other row", async () => {
    renderScreen();
    const mod = await screen.findByTestId("report-card-row-module/macd_momentum");
    const note = within(mod).getByTestId("report-card-m1-blinding-module/macd_momentum");
    expect(note).toHaveTextContent("trips entered on or before 2026-11-27 only");
    expect(note).toHaveTextContent("14 later trip(s) withheld");
    expect(note).toHaveAttribute("title", expect.stringContaining("withheld until M1's read is frozen"));
    expect(screen.getAllByTestId(/^report-card-m1-blinding-/)).toHaveLength(1);
  });

  it("never renders the string 'N/A' anywhere on the page (CONSTRAINT #4)", async () => {
    renderScreen();
    await screen.findByTestId("report-card-row-trend-following");
    expect(screen.queryByText("N/A")).not.toBeInTheDocument();
  });

  it("lists the paper sleeves, honestly, beside the report card", async () => {
    renderScreen();
    const panel = await screen.findByTestId("forward-test-panel");
    expect(await within(panel).findByText("Each sleeve starts with $20,000.00.", { exact: false })).toBeInTheDocument();
    // The regime vetoes the sleeves skip are stated, not hidden.
    expect(within(panel).getByText("Regime gates skipped for sleeves: HMM regime, macro kill switch.", { exact: false })).toBeInTheDocument();

    const tf = await within(panel).findByTestId("forward-test-row-trend-following/TSMOM_ROC_12M_vol10pct");
    expect(within(tf).getByText("+0.63")).toBeInTheDocument();
    expect(within(tf).getByText("2.08 SPY")).toBeInTheDocument();
    expect(within(tf).getByText("3 (2 won)")).toBeInTheDocument();
    expect(within(tf).getByText("within rebalance band")).toBeInTheDocument();

    // A short: negative target and held qty, the fill shown as its status.
    const macd = within(panel).getByTestId("forward-test-row-macd-trend/MACD_LongShort");
    expect(within(macd).getByText("-1.00")).toBeInTheDocument();
    expect(within(macd).getByText("-3.31 SPY")).toBeInTheDocument();
    expect(within(macd).getByText("sell 3.31 filled")).toBeInTheDocument();

    // Unmeasured: "—" with the reason, never a fabricated 0.
    const sortino = within(panel).getByTestId("forward-test-row-risk-adjusted/SortinoDD_Combined");
    expect(within(sortino).getAllByText("—").length).toBeGreaterThanOrEqual(2);
    expect(within(sortino).getByText("too little SPY history for this strategy")).toBeInTheDocument();
    expect(within(sortino).queryByText("+0.00")).not.toBeInTheDocument();

    // No Pilot: labelled by its registry strategy.
    const aroon = within(panel).getByTestId("forward-test-row-aroon_trend/Aroon_Trend_Gated");
    expect(within(aroon).getByText("aroon_trend")).toBeInTheDocument();
  });
  it("a sleeve whose win count is unmeasured shows '— won', never a fabricated '0 won'", async () => {
    const { mockApi } = await import("../api/mock");
    const real = await mockApi.getStrategyForwardTests();
    const target = real.sleeves.find((s) => (s.closed_trades ?? 0) > 0)!;
    vi.spyOn(api, "getStrategyForwardTests").mockResolvedValueOnce({
      ...real,
      sleeves: real.sleeves.map((s) => (s.strategy_id === target.strategy_id ? { ...s, wins: null } : s)),
    });
    renderScreen();
    const panel = await screen.findByTestId("forward-test-panel");
    const row = await within(panel).findByTestId(`forward-test-row-${target.strategy_id}`);
    expect(within(row).getByText(`${target.closed_trades} (— won)`)).toBeInTheDocument();
    expect(within(row).queryByText(/\(0 won\)/)).not.toBeInTheDocument();
    vi.restoreAllMocks();
  });

  describe("Paper outcomes panel", () => {
    afterEach(() => vi.restoreAllMocks());

    it("renders strategies with real values and honest nulls", async () => {
      renderScreen();
      const panel = await screen.findByTestId("paper-outcomes-panel");
      const mp = await within(panel).findByTestId("paper-outcome-strategy-main_pipeline");
      expect(within(mp).getByText("31")).toBeInTheDocument();
      expect(within(mp).getByText("54.80%")).toBeInTheDocument(); // win rate fraction -> pct
      expect(within(mp).getByText("+0.61%")).toBeInTheDocument();
      // operator-excluded trades are shown next to the count, never added to it
      expect(within(mp).getByTestId("paper-outcome-excluded-main_pipeline")).toHaveTextContent("+2 excl.");
      expect(within(panel).queryByTestId("paper-outcome-excluded-module/momentum")).not.toBeInTheDocument();
      // below-min-n row: dashes, reason in title, no fabricated zeros
      const sent = within(panel).getByTestId("paper-outcome-strategy-module/sentiment");
      expect(within(sent).getAllByText("—").length).toBeGreaterThanOrEqual(5);
      expect(sent.querySelector('td[title*="insufficient sample"]')).not.toBeNull();
      expect(within(sent).queryByText("0.00%")).not.toBeInTheDocument();
      // min-n comes from the payload
      expect(within(panel).getByText(/Minimum closed trades: 5 for win rate/)).toBeInTheDocument();
    });

    it("pins the control and sorts modules by excess vs control, nulls last", async () => {
      renderScreen();
      const board = await screen.findByTestId("paper-outcomes-leaderboard");
      const rows = within(board).getAllByRole("row").slice(1);
      expect(rows[0]).toHaveAttribute("data-testid", "paper-outcome-control");
      expect(rows[1]).toHaveAttribute("data-testid", "paper-outcome-module-momentum");
      expect(rows[2]).toHaveAttribute("data-testid", "paper-outcome-module-value");
      const quality = within(board).getByTestId("paper-outcome-module-quality");
      expect(within(quality).getAllByText("—").length).toBeGreaterThanOrEqual(3);
      expect(sortModules([]).length).toBe(0);
    });

    it("shows main_pipeline attribution with null IC reasons", async () => {
      renderScreen();
      const attr = await screen.findByTestId("paper-outcomes-attribution");
      const mom = within(attr).getByTestId("paper-outcome-attr-momentum");
      expect(within(mom).getByText("0.18")).toBeInTheDocument();
      const sent = within(attr).getByTestId("paper-outcome-attr-sentiment");
      expect(within(sent).getAllByText("—").length).toBe(3);
    });

    it("extends the sleeves table with expectancy and backtest Sharpe from the same fetch", async () => {
      const spy = vi.spyOn(api, "getPaperOutcomes");
      renderScreen();
      const panel = await screen.findByTestId("forward-test-panel");
      const macd = await within(panel).findByTestId("forward-test-row-macd-trend/MACD_LongShort");
      expect(within(macd).getByText("+0.42%")).toBeInTheDocument();
      expect(within(macd).getByText("0.61 / —")).toBeInTheDocument(); // backtest null stays a dash
      const tf = within(panel).getByTestId("forward-test-row-trend-following/TSMOM_ROC_12M_vol10pct");
      expect(within(tf).getByText("— / 0.94")).toBeInTheDocument();
      expect(spy).toHaveBeenCalledTimes(1);
    });

    it("shows the Kelly sample pace as unavailable with the backend's reason (default mock)", async () => {
      renderScreen();
      const pace = await screen.findByTestId("kelly-pace");
      expect(pace).toHaveAttribute("data-status", "unavailable");
      expect(within(pace).getByTestId("kelly-pace-sample")).toHaveTextContent("4 of 30 since 2026-11-17");
      expect(within(pace).getByTestId("kelly-pace-needed")).toHaveTextContent("26");
      expect(within(pace).getByTestId("kelly-pace-eta")).toHaveTextContent("unavailable");
      expect(within(pace).getByTestId("kelly-pace-reason")).toHaveTextContent("Why no date: only 1.1 weeks");
    });

    it("shows a projected Kelly date only when the backend projected one", async () => {
      vi.spyOn(api, "getPaperOutcomes").mockResolvedValue({
        generated_at: "2026-12-19T00:00:00Z", since: null, min_n: { stats: 5, sharpe: 10, ic: 10 },
        strategies: [], modules: [], forward_tests: [], kelly_pace: MOCK_KELLY_PACE.projected,
      });
      renderScreen();
      const pace = await screen.findByTestId("kelly-pace");
      expect(pace).toHaveAttribute("data-status", "projected");
      expect(within(pace).getByTestId("kelly-pace-eta")).toHaveTextContent("around 2027-01-30");
      expect(within(pace).getByTestId("kelly-pace-rate")).toHaveTextContent("3.00 / week (last 4.0 weeks)");
      expect(within(pace).getByTestId("kelly-pace-sample")).toHaveTextContent("12 of 30");
    });

    it("says the Kelly pace is unavailable when the payload has none", async () => {
      vi.spyOn(api, "getPaperOutcomes").mockResolvedValue({
        generated_at: "2026-12-19T00:00:00Z", since: null, min_n: { stats: 5, sharpe: 10, ic: 10 },
        strategies: [], modules: [], forward_tests: [], kelly_pace: null,
      });
      renderScreen();
      expect(await screen.findByTestId("kelly-pace-missing")).toHaveTextContent("Kelly sample pace unavailable.");
    });

    it("says the module figures cover already-seen trips only while M1 collects (default mock)", async () => {
      renderScreen();
      expect(await screen.findByTestId("paper-outcomes-m1-blinding")).toHaveTextContent(
        "trips entered on or before 2026-11-27"
      );
    });

    it("drops the M1 note once the backend says the read is frozen", async () => {
      vi.spyOn(api, "getPaperOutcomes").mockResolvedValue({
        generated_at: "2027-03-09T00:00:00Z", since: null, min_n: { stats: 5, sharpe: 10, ic: 10 },
        strategies: [], modules: [], forward_tests: [], kelly_pace: null,
        m1_blinding: { blinded: false, basis: "all_trips", as_of_cutoff: null, m1_read_state: "frozen" },
      });
      renderScreen();
      await screen.findByTestId("kelly-pace-missing");
      expect(screen.queryByTestId("paper-outcomes-m1-blinding")).not.toBeInTheDocument();
    });

    it("shows the backend's fail-open error instead of tables", async () => {
      vi.spyOn(api, "getPaperOutcomes").mockResolvedValue({
        generated_at: "2026-11-23T00:00:00Z", since: null, min_n: null,
        strategies: [], modules: [], forward_tests: [],
        error: "paper outcomes unavailable: ImportError: x",
      });
      renderScreen();
      expect(await screen.findByTestId("paper-outcomes-error")).toHaveTextContent("paper outcomes unavailable");
      expect(screen.queryByTestId("paper-outcomes-strategies")).not.toBeInTheDocument();
      expect(screen.getByText("Minimum sample sizes unavailable.")).toBeInTheDocument();
    });
  });
  describe("Rule testing section", () => {
    afterEach(() => vi.restoreAllMocks());

    it("sits below the paper sleeves and holds both panels", async () => {
      renderScreen();
      const section = await screen.findByTestId("rule-testing-section");
      expect(within(section).getByText("Rule testing")).toBeInTheDocument();
      expect(await within(section).findByTestId("rule-studies-panel")).toBeInTheDocument();
      expect(await within(section).findByTestId("entry-decision-panel")).toBeInTheDocument();
      expect(await within(section).findByTestId("rule-study-s2_atr_stop")).toBeInTheDocument();
      expect(await within(section).findByTestId("entry-decision-gate")).toBeInTheDocument();
      const sleeves = screen.getByTestId("forward-test-panel");
      expect(sleeves.compareDocumentPosition(section) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    });

    it("a failing rule-studies endpoint is isolated to its own panel", async () => {
      vi.spyOn(api, "getRuleStudies").mockRejectedValue(new Error("rule studies down"));
      renderScreen();
      const studies = await screen.findByTestId("rule-studies-panel");
      expect(await within(studies).findByText(/rule studies down/)).toBeInTheDocument();
      // the other panel, the sleeves and the report card rows are untouched
      expect(await screen.findByTestId("entry-decision-gate")).toBeInTheDocument();
      expect(within(screen.getByTestId("entry-decision-panel")).queryByText(/rule studies down/)).not.toBeInTheDocument();
      expect(screen.getByTestId("forward-test-panel")).toBeInTheDocument();
      expect(await screen.findByTestId("report-card-row-trend-following")).toBeInTheDocument();
    });

    it("a failing entry-decisions endpoint is isolated to its own panel", async () => {
      vi.spyOn(api, "getEntryDecisions").mockRejectedValue(new Error("entry decisions down"));
      renderScreen();
      const entry = await screen.findByTestId("entry-decision-panel");
      expect(await within(entry).findByText(/entry decisions down/)).toBeInTheDocument();
      expect(await screen.findByTestId("rule-study-s2_atr_stop")).toBeInTheDocument();
      expect(within(screen.getByTestId("rule-studies-panel")).queryByText(/entry decisions down/)).not.toBeInTheDocument();
      expect(await screen.findByTestId("report-card-row-trend-following")).toBeInTheDocument();
    });
  });
});
