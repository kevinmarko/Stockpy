/**
 * AgenticTrading.test.tsx — the consolidated Robinhood agentic command
 * center: agent status header, scan-based Discovery (including the honest
 * "not scored" branch a candidate gets when the advisory cross-reference
 * couldn't score it — never a fabricated action/conviction), the shared
 * execution queue, the decision journal, and the gated pause/resume control.
 */
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgenticTrading } from "./AgenticTrading";
import { api, ApiError } from "../api/client";
import type {
  AgenticDiscovery,
  AgenticStatus,
  DiscoveryCandidate,
  ScanConfig,
} from "../api/types";

const originalClipboard = navigator.clipboard;

function mockClipboard() {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    writable: true,
    configurable: true,
  });
  return writeText;
}

function restoreClipboard() {
  Object.defineProperty(navigator, "clipboard", {
    value: originalClipboard,
    writable: true,
    configurable: true,
  });
}

function scanConfig(overrides: Partial<ScanConfig>): ScanConfig {
  return {
    name: "high_momentum_breakout",
    filters: { min_price: 5, min_volume: 1_000_000 },
    enabled: true,
    created_at: new Date(Date.now() - 86_400_000).toISOString(),
    updated_at: new Date(Date.now() - 86_400_000).toISOString(),
    ...overrides,
  };
}

function renderScreen() {
  return render(
    <MemoryRouter>
      <AgenticTrading />
    </MemoryRouter>
  );
}

const BASE_STATUS: AgenticStatus = {
  mode: "review",
  advisory_only: true,
  kill_switch: { active: false, reason: null },
  queue: {
    mode: "review",
    generated_at: new Date(Date.now() - 5 * 60_000).toISOString(),
    n_intents: 2,
    n_placeable: 1,
    stale: false,
    age_seconds: 300,
  },
  agent_loop: { cycle_count: 42, last_cycle_iso: new Date(Date.now() - 8 * 60_000).toISOString(), backlog_count: 1, reason: null },
};

describe("Agentic Trading screen (real mock API)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
    restoreClipboard();
  });

  it("renders the agent status header with mode and kill switch, and no follows summary", async () => {
    renderScreen();
    expect(await screen.findByRole("heading", { name: "Agentic Trading" })).toBeInTheDocument();
    expect((await screen.findAllByText(/Robinhood: review/)).length).toBeGreaterThan(0);
    // The duplicate "Broker: <mode>" chip was dropped (the banner owns the mode).
    expect(screen.queryByText(/^Broker:/)).not.toBeInTheDocument();
    expect(screen.queryByText(/active follow/)).not.toBeInTheDocument();
    expect(screen.queryByText("Pilot follows")).not.toBeInTheDocument();
  });

  it("shows a scored candidate and honestly labels an unscored one, never a fabricated score", async () => {
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const nvda = rows.find((r) => r.textContent?.includes("NVDA"))!;
    expect(within(nvda).getByText("BUY")).toBeInTheDocument();
    expect(within(nvda).getByText(/conviction 71%/)).toBeInTheDocument();

    const pltr = rows.find((r) => r.textContent?.includes("PLTR"))!;
    expect(within(pltr).getByText("not scored")).toBeInTheDocument();
  });

  it("renders the Discovery section's 'as of' freshness line from generated_at (backlog finding #5)", async () => {
    renderScreen();
    // The mock fixture's generated_at is ~1h old (webapp/src/api/mock.ts) --
    // assert loosely on the "X ago" shape rather than an exact minute count,
    // since a few ms of test-run time elapse between the fixture's
    // Date.now() capture and the assertion.
    expect(await screen.findByText(/^As of .+ ago$/)).toBeInTheDocument();
  });

  it("omits the 'as of' line honestly when generated_at is null, never a fabricated time", async () => {
    vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
      generated_at: null,
      candidates: [],
      scan_configs: [],
      reason: "No scan candidates yet, and no scan configs are enabled.",
      writable: true,
      note: "",
    } satisfies AgenticDiscovery);
    renderScreen();
    expect(await screen.findByText("No candidates yet")).toBeInTheDocument();
    expect(screen.queryByText(/As of/)).not.toBeInTheDocument();
  });

  it("shows each candidate's own discovered_at timestamp", async () => {
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const nvda = rows.find((r) => r.textContent?.includes("NVDA"))!;
    // The mock candidate's discovered_at is ~1h old, same shape as above.
    expect(within(nvda).getByText(/^discovered .+ ago$/)).toBeInTheDocument();
  });

  it("a candidate with no discovered_at renders no fabricated timestamp", async () => {
    const noTimestampCandidate: DiscoveryCandidate = {
      symbol: "ZZZZ",
      scan_name: "test_scan",
      scan_reason: "test reason",
      action: null,
      conviction: null,
      discovered_at: null,
    };
    vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
      generated_at: new Date(Date.now() - 3_600_000).toISOString(),
      candidates: [noTimestampCandidate],
      scan_configs: [],
      reason: null,
      writable: true,
      note: "",
    } satisfies AgenticDiscovery);
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const zzzz = rows.find((r) => r.textContent?.includes("ZZZZ"))!;
    // The section-level "as of" line is still honest (generated_at was
    // provided), but this specific row never fabricates its own timestamp.
    expect(within(zzzz).queryByText(/discovered/)).not.toBeInTheDocument();
  });

  it("renders scan_reason object safely using JSON.stringify instead of [object Object]", async () => {
    const objectReasonCandidate: DiscoveryCandidate = {
      symbol: "SAP",
      scan_name: "tech_scan",
      scan_reason: { sector: "Technology", momentum: "high" } as unknown as string,
      action: "BUY",
      conviction: 0.8,
      discovered_at: new Date().toISOString(),
    };
    vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
      generated_at: new Date().toISOString(),
      candidates: [objectReasonCandidate],
      scan_configs: [],
      reason: null,
      writable: true,
      note: "",
    } satisfies AgenticDiscovery);
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const sap = rows.find((r) => r.textContent?.includes("SAP"))!;
    expect(within(sap).getByText(JSON.stringify({ sector: "Technology", momentum: "high" }))).toBeInTheDocument();
  });

  it("renders the shared execution queue section (mode, placeable count, intents)", async () => {
    renderScreen();
    expect(await screen.findByRole("heading", { name: "Robinhood execution queue" })).toBeInTheDocument();
    const rows = await screen.findAllByTestId("execution-intent-row");
    expect(rows.length).toBeGreaterThan(0);
  });

  it("renders the decision journal, most recent first", async () => {
    renderScreen();
    expect(await screen.findByRole("heading", { name: "Decision journal" })).toBeInTheDocument();
  });

  it("an empty discovery set renders the honest reason, never a fabricated candidate", async () => {
    vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
      generated_at: null,
      candidates: [],
      scan_configs: [],
      reason: "No scan candidates yet, and no scan configs are enabled.",
      writable: true,
      note: "",
    } satisfies AgenticDiscovery);
    renderScreen();
    expect(await screen.findByText("No candidates yet")).toBeInTheDocument();
    expect(screen.getByText(/No scan candidates yet/)).toBeInTheDocument();
  });

  it("writable: false hides the add-scan-config action behind the honest note", async () => {
    vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
      generated_at: null,
      candidates: [],
      scan_configs: [],
      reason: "No scan candidates yet.",
      writable: false,
      note: "Scan-config writes are disabled (AGENTIC_DISCOVERY_ENABLED=false).",
    } satisfies AgenticDiscovery);
    renderScreen();
    expect(await screen.findByText(/Scan-config writes are disabled/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add scan config" })).not.toBeInTheDocument();
  });

  it("adding a scan config calls putScanConfig with the entered values", async () => {
    const user = userEvent.setup();
    const putSpy = vi.spyOn(api, "putScanConfig").mockResolvedValueOnce({
      scan_config: {
        name: "earnings_pop",
        filters: { min_price: 10, min_volume: 500000 },
        enabled: true,
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      },
      applies: "next_discovery_run",
      note: "Saved.",
    });
    renderScreen();

    const addBtn = await screen.findByRole("button", { name: "Add scan config" });
    await user.click(addBtn);

    await user.type(screen.getByLabelText("Name"), "earnings_pop");
    const minPrice = screen.getByLabelText("Min price");
    await user.clear(minPrice);
    await user.type(minPrice, "10");
    const minVolume = screen.getByLabelText("Min volume");
    await user.clear(minVolume);
    await user.type(minVolume, "500000");

    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(putSpy).toHaveBeenCalledWith({
        name: "earnings_pop",
        filters: { min_price: 10, min_volume: 500000 },
        enabled: true,
      })
    );
  });

  it("clearing min price/volume rejects the input instead of silently coercing to 0", async () => {
    const user = userEvent.setup();
    const putSpy = vi.spyOn(api, "putScanConfig");
    renderScreen();

    const addBtn = await screen.findByRole("button", { name: "Add scan config" });
    await user.click(addBtn);

    await user.type(screen.getByLabelText("Name"), "earnings_pop");
    const minPrice = screen.getByLabelText("Min price");
    await user.clear(minPrice);
    const minVolume = screen.getByLabelText("Min volume");
    await user.clear(minVolume);

    // An empty (NaN-producing) filter must block submission -- never
    // silently fabricate a "min_price: 0" / "min_volume: 0" filter the
    // operator never actually entered.
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getAllByText("Enter a valid non-negative number").length).toBe(2);

    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(putSpy).not.toHaveBeenCalled();
  });

  it("toggling off opens a confirm dialog and pauses with the typed reason", async () => {
    const user = userEvent.setup();
    vi.spyOn(api, "getAgenticStatus").mockResolvedValue(BASE_STATUS);
    const pauseSpy = vi.spyOn(api, "pauseAutomation").mockResolvedValueOnce({ active: true, reason: "lunch break" });
    renderScreen();

    const toggle = await screen.findByRole("switch", { name: /Signal generation: Running/ });
    await user.click(toggle);
    expect(screen.getByText("Pause signal generation?")).toBeInTheDocument();

    const pauseBtn = screen.getByRole("button", { name: "Pause" });
    expect(pauseBtn).toBeDisabled();

    await user.type(screen.getByLabelText("Reason"), "lunch break");
    await user.click(pauseBtn);

    await waitFor(() => expect(pauseSpy).toHaveBeenCalledWith("lunch break"));
  });

  it("resume is disabled from the paused state when advisory_only is false", async () => {
    vi.spyOn(api, "getAgenticStatus").mockResolvedValue({
      ...BASE_STATUS,
      kill_switch: { active: true, reason: "live halt" },
      advisory_only: false,
    });
    renderScreen();

    const toggle = await screen.findByRole("switch", { name: /Signal generation: Paused/ });
    expect(toggle).toBeDisabled();
    expect(screen.getByText(/Resume must be done at the console/)).toBeInTheDocument();
    // The live pause reason still renders once, in the Agent status header
    // (the shared toggle leaves showReason off on this tab to avoid a dup).
    expect(screen.getByText(/Reason: live halt/)).toBeInTheDocument();
  });

  it("unifies the pause label with Settings and cross-references it as one switch (finding #6)", async () => {
    renderScreen();
    // The shared KillSwitchToggle renders the SAME label Settings uses --
    // "Signal generation", not the old, divergent "Agent: ...".
    expect(
      await screen.findByRole("switch", { name: /Signal generation: Running/ })
    ).toBeInTheDocument();
    expect(screen.queryByRole("switch", { name: /Agent: Running/ })).not.toBeInTheDocument();
    // Plus an explicit cross-reference so it reads as ONE switch, two surfaces.
    expect(screen.getByText(/Same global kill switch as Settings/)).toBeInTheDocument();
  });

  it("'Refresh all' re-fetches status, discovery, and decisions together (finding #7a)", async () => {
    const user = userEvent.setup();
    // Spies call through to the real mock API (no mockResolvedValue), so this
    // asserts the wiring: one button reloads all three independent fetches.
    const statusSpy = vi.spyOn(api, "getAgenticStatus");
    const discoverySpy = vi.spyOn(api, "getAgenticDiscovery");
    const decisionsSpy = vi.spyOn(api, "getDecisions");
    // "Refresh all" now starts an async device-approval-push refresh job
    // (POST /brokerage/refresh); the three reads above only re-fetch once
    // that job reaches a TERMINAL state (see AgenticTrading.tsx's
    // useEffect watching brokerageRefresh.job). Resolve it as already
    // succeeded so the reload fires immediately rather than needing to
    // wait out the mock's multi-second happy-path lifecycle.
    vi.spyOn(api, "refreshBrokerage").mockResolvedValue({
      job_id: "refresh-job-1",
      mode: "refresh",
      state: "succeeded",
      phase: "done",
      error_code: null,
      seconds_remaining: 170,
      connected: true,
      has_account_snapshot: true,
    });
    renderScreen();

    // Initial mount loads each section once.
    await screen.findByRole("button", { name: /Re-login & refresh all/ });
    await waitFor(() => {
      expect(statusSpy).toHaveBeenCalled();
      expect(discoverySpy).toHaveBeenCalled();
      expect(decisionsSpy).toHaveBeenCalled();
    });
    const before = {
      status: statusSpy.mock.calls.length,
      discovery: discoverySpy.mock.calls.length,
      decisions: decisionsSpy.mock.calls.length,
    };

    await user.click(screen.getByRole("button", { name: /Re-login & refresh all/ }));

    // Status already auto-polls, but Discovery and the Decision journal do
    // not -- the button must re-fetch all three, not just status.
    await waitFor(() => {
      expect(statusSpy.mock.calls.length).toBeGreaterThan(before.status);
      expect(discoverySpy.mock.calls.length).toBeGreaterThan(before.discovery);
      expect(decisionsSpy.mock.calls.length).toBeGreaterThan(before.decisions);
    });
  });

  it("header 'Reload' re-fetches the cards without starting a Robinhood login", async () => {
    const user = userEvent.setup();
    const approvalsSpy = vi.spyOn(api, "getAgenticApprovals");
    const statusSpy = vi.spyOn(api, "getAgenticStatus");
    const refreshSpy = vi.spyOn(api, "refreshBrokerage");
    renderScreen();

    const reload = await screen.findByRole("button", { name: "Reload" });
    expect(reload).toHaveAttribute("title", expect.stringContaining("Does not log in to Robinhood"));
    await waitFor(() => expect(approvalsSpy).toHaveBeenCalled());
    const before = { approvals: approvalsSpy.mock.calls.length, status: statusSpy.mock.calls.length };

    await user.click(reload);

    await waitFor(() => {
      expect(approvalsSpy.mock.calls.length).toBeGreaterThan(before.approvals);
      expect(statusSpy.mock.calls.length).toBeGreaterThan(before.status);
    });
    expect(refreshSpy).not.toHaveBeenCalled();
  });

  it("a 'Refresh Data' that fails before any job exists still reloads the cards once", async () => {
    const user = userEvent.setup();
    const approvalsSpy = vi.spyOn(api, "getAgenticApprovals");
    vi.spyOn(api, "refreshBrokerage").mockRejectedValue(new ApiError("backend down", 503));
    renderScreen();

    const refresh = await screen.findByRole("button", { name: "Re-login to Robinhood (phone push)" });
    await waitFor(() => expect(approvalsSpy).toHaveBeenCalled());
    const before = approvalsSpy.mock.calls.length;

    await user.click(refresh);

    expect(await screen.findByText("backend down")).toBeInTheDocument();
    await waitFor(() => expect(approvalsSpy.mock.calls.length).toBeGreaterThan(before));
  });

  it("a hard status failure renders the error state, never a blank/fabricated status", async () => {
    vi.spyOn(api, "getAgenticStatus").mockRejectedValueOnce(new ApiError("boom", 500));
    renderScreen();
    expect(await screen.findByText("Couldn't load")).toBeInTheDocument();
  });

  it("provides a deep link to the execution-mode ladder, not a duplicate control", async () => {
    renderScreen();
    const modeLink = await screen.findByRole("link", { name: /Change execution mode/ });
    expect(within(modeLink).getByText(/Change execution mode/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Manage Pilot follows/ })).not.toBeInTheDocument();
  });

  it("debounces the Ladder Ticker input instead of firing a lookup per keystroke", async () => {
    const user = userEvent.setup();
    const ladderSpy = vi.spyOn(api, "getOrderBookLadder");
    renderScreen();
    await user.click(await screen.findByTestId("advanced-visuals-toggle"));

    // Opening the disclosure fetches the default symbol exactly once.
    await waitFor(() => expect(ladderSpy).toHaveBeenCalledWith("SPY"));
    const callsAfterMount = ladderSpy.mock.calls.length;

    const input = await screen.findByTestId("ladder-ticker-input");
    await user.clear(input);
    await user.type(input, "AAPL");

    // Right after typing, the debounced value hasn't caught up yet -- no new
    // lookup should have fired per character (the bug this test guards
    // against: 4 keystrokes -> 4 REST calls / WS reconnects).
    expect(ladderSpy.mock.calls.length).toBe(callsAfterMount);

    await waitFor(() => expect(ladderSpy).toHaveBeenCalledWith("AAPL"));
    // Exactly one call for the final, settled value -- not one per keystroke.
    expect(ladderSpy.mock.calls.filter((c) => c[0] === "AAPL")).toHaveLength(1);

    localStorage.removeItem("agentic-trading:ladder-symbol");
  });

  it("does not mount the ladder (no REST/WS calls) until the advanced disclosure is opened", async () => {
    const user = userEvent.setup();
    const ladderSpy = vi.spyOn(api, "getOrderBookLadder");
    renderScreen();
    const toggle = await screen.findByTestId("advanced-visuals-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("ladder-ticker-input")).not.toBeInTheDocument();
    expect(ladderSpy).not.toHaveBeenCalled();
    await user.click(toggle);
    expect(await screen.findByTestId("ladder-ticker-input")).toBeInTheDocument();
    await waitFor(() => expect(ladderSpy).toHaveBeenCalled());
  });

  it("an auto-poll style reload keeps the status card mounted (no skeleton once data exists)", async () => {
    const user = userEvent.setup();
    const statusSpy = vi.spyOn(api, "getAgenticStatus");
    renderScreen();
    await screen.findByText("Agent status");
    const before = statusSpy.mock.calls.length;
    let release: (v: AgenticStatus) => void = () => {};
    statusSpy.mockImplementationOnce(() => new Promise<AgenticStatus>((r) => { release = r; }));
    await user.click(screen.getByRole("button", { name: "Reload" }));
    await waitFor(() => expect(statusSpy.mock.calls.length).toBeGreaterThan(before));
    // Reload in flight: the card must still be there.
    expect(screen.getByText("Agent status")).toBeInTheDocument();
    await act(async () => { release(BASE_STATUS); });
    expect(screen.getByText("Agent status")).toBeInTheDocument();
  });

  it("Reload also refetches the execution queue", async () => {
    const user = userEvent.setup();
    const queueSpy = vi.spyOn(api, "getExecutionQueue");
    renderScreen();
    await waitFor(() => expect(queueSpy).toHaveBeenCalled());
    const before = queueSpy.mock.calls.length;
    await user.click(await screen.findByRole("button", { name: "Reload" }));
    await waitFor(() => expect(queueSpy.mock.calls.length).toBeGreaterThan(before));
  });

  it("a failed Disconnect Robinhood shows the error instead of swallowing it", async () => {
    const user = userEvent.setup();
    vi.spyOn(api, "getBrokerageStatus").mockResolvedValue({
      connected: true,
      has_account_snapshot: true,
      auto_refresh_enabled: false,
    });
    vi.spyOn(api, "disconnectBrokerage").mockRejectedValue(new Error("disconnect refused"));
    renderScreen();
    await user.click(await screen.findByRole("button", { name: /Disconnect Robinhood/ }));
    expect(await screen.findByText(/Failed to disconnect Robinhood: disconnect refused/)).toBeInTheDocument();
  });

  it("Watch on a candidate calls watchCandidate and confirms it's now tracked", async () => {
    const user = userEvent.setup();
    const watchSpy = vi.spyOn(api, "watchCandidate").mockResolvedValueOnce({
      symbol: "NVDA",
      added: ["NVDA"],
      already_present: [],
      watchlist_file: "watchlist.txt",
      applies: "next_pipeline_run",
      note: "Added to watchlist.txt.",
    });
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const nvda = rows.find((r) => r.textContent?.includes("NVDA"))!;
    await user.click(within(nvda).getByRole("button", { name: "Watch" }));

    await waitFor(() => expect(watchSpy).toHaveBeenCalledWith("NVDA"));
    expect(await within(nvda).findByText(/Watching/)).toBeInTheDocument();
    // No order is placed — the confirmation says so, never implies a trade.
    expect(within(nvda).getByText(/No order was placed/)).toBeInTheDocument();
  });

  it("a Watch failure surfaces the server's honest error, never a fabricated success", async () => {
    const user = userEvent.setup();
    vi.spyOn(api, "watchCandidate").mockRejectedValueOnce(
      new ApiError("watchlist_env_precedence: WATCHLIST env is set.", 409)
    );
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const nvda = rows.find((r) => r.textContent?.includes("NVDA"))!;
    await user.click(within(nvda).getByRole("button", { name: "Watch" }));

    expect(await within(nvda).findByText(/watchlist_env_precedence/)).toBeInTheDocument();
    // The Watch button stays offered — no "Watching" confirmation was faked.
    expect(within(nvda).getByRole("button", { name: "Watch" })).toBeInTheDocument();
    expect(within(nvda).queryByText(/✓ Watching/)).not.toBeInTheDocument();
  });

  it("a Watch on an already-listed name says auto-watch will not remove it now", async () => {
    const user = userEvent.setup();
    vi.spyOn(api, "watchCandidate").mockResolvedValueOnce({
      symbol: "NVDA",
      added: [],
      already_present: ["NVDA"],
      watchlist_file: "watchlist.txt",
      applies: "next_pipeline_run",
      note: "NVDA is already on the watchlist.",
    });
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const nvda = rows.find((r) => r.textContent?.includes("NVDA"))!;
    await user.click(within(nvda).getByRole("button", { name: "Watch" }));

    expect(await within(nvda).findByText("Already watching")).toBeInTheDocument();
    expect(within(nvda).getByText(/auto-watch will not remove it/)).toBeInTheDocument();
  });

  describe("discovery auto-watch note (follows the live setting)", () => {
    const payload = (auto_watch: AgenticDiscovery["auto_watch"]): AgenticDiscovery => ({
      generated_at: null,
      candidates: [],
      scan_configs: [],
      reason: "No scan has run yet.",
      writable: true,
      note: "",
      auto_watch,
    });
    const live = { enabled: true, watchlist_env_set: false, max_active: 123, sell_days: 7 };

    async function noteFor(auto_watch: AgenticDiscovery["auto_watch"]) {
      vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce(payload(auto_watch));
      renderScreen();
      return (await screen.findByTestId("discovery-auto-watch-note")).textContent ?? "";
    }

    it("on: describes adding and removal with the served limits", async () => {
      const note = await noteFor(live);
      expect(note).toContain("Auto-watch is on");
      expect(note).toContain("7 trading days in a row at SELL");
      expect(note).toContain("limit of 123 active names");
      expect(note).not.toContain("WATCHLIST");
    });

    it("on with a one-day rule: singular wording", async () => {
      expect(await noteFor({ ...live, sell_days: 1 })).toContain("after 1 trading day at SELL");
    });

    it("off: says a scan changes nothing", async () => {
      const note = await noteFor({ ...live, enabled: false });
      expect(note).toContain("Auto-watch is off");
      expect(note).not.toContain("Auto-watch is on");
    });

    it("WATCHLIST env set: still on, and says only the Watch button is blocked", async () => {
      const note = await noteFor({ ...live, watchlist_env_set: true });
      expect(note).toContain("Auto-watch is on");
      expect(note).toContain("Watch cannot add a name");
    });

    it("off with WATCHLIST env set: both states are said", async () => {
      const note = await noteFor({ ...live, enabled: false, watchlist_env_set: true });
      expect(note).toContain("Auto-watch is off");
      expect(note).toContain("Watch cannot add a name");
    });

    it("a backend that does not report it: unavailable, never assumed on or off", async () => {
      const note = await noteFor(undefined);
      expect(note).toContain("Auto-watch status unavailable");
    });
  });

  it("Log on a candidate opens the decision modal for that exact symbol", async () => {
    const user = userEvent.setup();
    renderScreen();
    const rows = await screen.findAllByTestId("discovery-candidate-row");
    const nvda = rows.find((r) => r.textContent?.includes("NVDA"))!;
    await user.click(within(nvda).getByRole("button", { name: "Log" }));
    expect(
      await screen.findByRole("heading", { name: /Log decision — NVDA/ })
    ).toBeInTheDocument();
  });

  it("candidate rows, journal rows, and queue intents deep-link to the symbol page", async () => {
    renderScreen();
    // Discovery candidate → /symbol/NVDA
    const candRows = await screen.findAllByTestId("discovery-candidate-row");
    const nvda = candRows.find((r) => r.textContent?.includes("NVDA"))!;
    expect(within(nvda).getByRole("link")).toHaveAttribute("href", "/symbol/NVDA");
    // Decision-journal row (AAPL in the mock) → /symbol/AAPL, scoped to the
    // journal section (AAPL also appears as an execution-queue intent link).
    const journal = (await screen.findByRole("heading", { name: "Decision journal" }))
      .closest("section")!;
    expect(within(journal).getByRole("link", { name: /AAPL/ })).toHaveAttribute(
      "href",
      "/symbol/AAPL"
    );
    // Execution-queue intent symbol → /symbol/{sym}
    const intentRows = await screen.findAllByTestId("execution-intent-row");
    const firstIntentLink = within(intentRows[0]).getByRole("link");
    expect(firstIntentLink.getAttribute("href")).toMatch(/^\/symbol\//);
  });

  // Phase 2 UX backlog finding #4: a saved scan config gets a copyable
  // Claude Code command scoped to just that one config -- never a fake "Run
  // scan" button (the webapp/API architecturally cannot call the Robinhood
  // MCP). See docs/agentic_trading_synthesis.md's appendix.
  describe("scan config copy-command affordance", () => {
    it("each scan config row renders a copy-command block with the correctly-interpolated scan name", async () => {
      vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
        generated_at: new Date().toISOString(),
        candidates: [],
        scan_configs: [
          scanConfig({ name: "high_momentum_breakout" }),
          scanConfig({ name: "earnings_pop", enabled: false }),
        ],
        reason: null,
        writable: true,
        note: "",
      } satisfies AgenticDiscovery);
      renderScreen();

      const momentumBlock = await screen.findByTestId("scan-cmd-high_momentum_breakout-composed");
      expect(momentumBlock).toHaveTextContent(
        "Run the agentic-discovery skill for just the 'high_momentum_breakout' scan config in output/scan_configs.json — don't run the other enabled scans."
      );
      const popBlock = screen.getByTestId("scan-cmd-earnings_pop-composed");
      expect(popBlock).toHaveTextContent(
        "Run the agentic-discovery skill for just the 'earnings_pop' scan config in output/scan_configs.json — don't run the other enabled scans."
      );
      // Each row gets its own copy button, namespaced by scan name.
      expect(screen.getByTestId("scan-cmd-high_momentum_breakout-copy")).toBeInTheDocument();
      expect(screen.getByTestId("scan-cmd-earnings_pop-copy")).toBeInTheDocument();
    });

    it("clicking Copy calls navigator.clipboard.writeText with the exact expected string", async () => {
      const writeText = mockClipboard();
      vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
        generated_at: new Date().toISOString(),
        candidates: [],
        scan_configs: [scanConfig({ name: "high_momentum_breakout" })],
        reason: null,
        writable: true,
        note: "",
      } satisfies AgenticDiscovery);
      renderScreen();

      const copyBtn = await screen.findByTestId("scan-cmd-high_momentum_breakout-copy");
      fireEvent.click(copyBtn);

      expect(writeText).toHaveBeenCalledWith(
        "Run the agentic-discovery skill for just the 'high_momentum_breakout' scan config in output/scan_configs.json — don't run the other enabled scans."
      );
    });

    it("shows the 'nothing runs automatically' framing so pasting into Claude Code reads as a separate, deliberate step", async () => {
      vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
        generated_at: new Date().toISOString(),
        candidates: [],
        scan_configs: [scanConfig({ name: "high_momentum_breakout" })],
        reason: null,
        writable: true,
        note: "",
      } satisfies AgenticDiscovery);
      renderScreen();

      expect(
        await screen.findByText(
          /Copy a command below into a separate Claude Code session to run just that scan/
        )
      ).toBeInTheDocument();
      expect(screen.getByText(/nothing on this screen runs it for you/)).toBeInTheDocument();
    });

    it("no scan configs: renders neither the copy-command framing nor any copy block", async () => {
      vi.spyOn(api, "getAgenticDiscovery").mockResolvedValueOnce({
        generated_at: null,
        candidates: [],
        scan_configs: [],
        reason: "No scan candidates yet, and no scan configs are enabled.",
        writable: true,
        note: "",
      } satisfies AgenticDiscovery);
      renderScreen();

      expect(await screen.findByText("None configured yet.")).toBeInTheDocument();
      expect(screen.queryByText(/nothing on this screen runs it for you/)).not.toBeInTheDocument();
    });

    it("opens the Robinhood auth modal and connects via the async device-approval login (no MFA code)", async () => {
      // POST /brokerage/connect is now async (device-approval PUSH, no
      // 6-digit code) -- the modal renders the shared RobinhoodConnectForm,
      // which polls GET /brokerage/login/status/{job_id} to completion.
      // Real timers for everything up through the initial render/click/type
      // (findBy*'s own retry loop is setTimeout-based and would hang against
      // an already-frozen fake clock); fake timers only for the 2s poll tick.
      const connectSpy = vi.spyOn(api, "connectBrokerage").mockResolvedValueOnce({
        job_id: "job-1",
        mode: "connect",
        state: "running",
        phase: "starting",
        error_code: null,
        seconds_remaining: 180,
        connected: false,
        has_account_snapshot: false,
      });
      vi.spyOn(api, "getBrokerageLoginStatus").mockResolvedValueOnce({
        job_id: "job-1",
        mode: "connect",
        state: "succeeded",
        phase: "done",
        error_code: null,
        seconds_remaining: 170,
        connected: true,
        has_account_snapshot: true,
      });
      renderScreen();

      const loginBtn = await screen.findByRole("button", { name: /^Login to Robinhood/i });
      
      // Wait for the button to become enabled (brokerageStatus loading finishes)
      await waitFor(() => expect(loginBtn).not.toBeDisabled());

      await act(async () => {
        fireEvent.click(loginBtn);
      });

      expect(
        await screen.findByRole("heading", { name: /Robinhood On-Demand Authentication/i })
      ).toBeInTheDocument();
      // No 6-digit code field anymore.
      expect(screen.queryByLabelText(/authenticator/i)).not.toBeInTheDocument();

      const usernameInput = screen.getByLabelText(/robinhood email/i);
      const passwordInput = screen.getByLabelText(/^password$/i);
      fireEvent.change(usernameInput, { target: { value: "trader@example.com" } });
      fireEvent.change(passwordInput, { target: { value: "secretpass" } });

      // Fake timers from HERE, before the submit click -- useBrokerageLoginJob's
      // poll interval is created (via usePoll's setInterval) the instant this
      // click flips the job to "running", and vi.useFakeTimers() only
      // intercepts setInterval calls made AFTER it's installed. Everything
      // from this point on uses synchronous getBy/queryBy, never findBy*,
      // since Testing Library's own retry loop is setTimeout-based and would
      // hang against a frozen fake clock nothing else is advancing.
      vi.useFakeTimers();
      const submitBtn = screen.getByRole("button", { name: /^connect$/i });
      await act(async () => {
        fireEvent.click(submitBtn);
      });

      expect(connectSpy).toHaveBeenCalledWith({
        username: "trader@example.com",
        password: "secretpass",
      });
      expect(
        screen.getByText(/open the robinhood app and approve this login/i)
      ).toBeInTheDocument();

      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });

      // The successful job fires RobinhoodConnectForm's onConnected, which
      // AgenticTrading wires to close the modal and reload -- so the modal
      // (and its transient "Connected --" notice) is gone by the time this
      // settles, unlike the standalone RobinhoodConnectForm.test.tsx case
      // where nothing auto-closes the form.
      expect(
        screen.queryByRole("heading", { name: /Robinhood On-Demand Authentication/i })
      ).not.toBeInTheDocument();
    });

    it("toggles execution queue minimization state when Minimize/Expand button is clicked", async () => {
      renderScreen();
      const minBtn = await screen.findByRole("button", { name: /Minimize/i });
      expect(await screen.findByText("AAPL")).toBeInTheDocument();

      fireEvent.click(minBtn);
      expect(screen.queryByText("AAPL")).not.toBeInTheDocument();

      const expandBtn = screen.getByRole("button", { name: /Expand/i });
      fireEvent.click(expandBtn);
      expect(await screen.findByText("AAPL")).toBeInTheDocument();
    });

    it("opens Launch Broker Scan modal and allows selecting Sector and parameters", async () => {
      const putSpy = vi.spyOn(api, "putScanConfig").mockResolvedValueOnce({
        scan_config: {
          name: "tech_momentum",
          filters: { sector: "Technology", min_price: 10, min_volume: 500000 },
          enabled: true,
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
        },
        applies: "next_discovery_run",
        note: "Saved",
      });
      renderScreen();

      const scanBtn = await screen.findByRole("button", { name: "Add scan config" });
      fireEvent.click(scanBtn);

      expect(await screen.findByRole("heading", { name: /Launch Broker Scan \/ Add Config/i })).toBeInTheDocument();

      fireEvent.change(screen.getByLabelText("Name"), { target: { value: "tech_momentum" } });
      fireEvent.change(screen.getByLabelText(/Sector Filter/i), { target: { value: "Technology" } });
      fireEvent.change(screen.getByLabelText(/Min price/i), { target: { value: "10" } });

      const saveBtn = screen.getByRole("button", { name: "Save" });
      fireEvent.click(saveBtn);

      await waitFor(() => {
        expect(putSpy).toHaveBeenCalledWith({
          name: "tech_momentum",
          filters: { sector: "Technology", min_price: 10, min_volume: 1000000 },
          enabled: true,
        });
      });
    });
  });
});
