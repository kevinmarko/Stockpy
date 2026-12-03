import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../../api/client";
import { mockApi, mockPaperLab, mockPaperSleeves } from "../../api/mock";
import { LabLedgerPanel, SleevesLedgerPanel } from "./LabLedgerPanel";

// The panel's four reads go through the mock API itself, so these tests also pin
// the mock's honest lab states (seeded / running / not created / unavailable).
vi.mock("../../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/client")>();
  return {
    ApiError: actual.ApiError,
    api: {
      getPaperBrokerAccount: vi.fn(),
      getPaperBrokerPositions: vi.fn(),
      getPaperBrokerOrders: vi.fn(),
      getPaperBrokerClosedTrades: vi.fn(),
    },
  };
});

function wireMock() {
  vi.mocked(api.getPaperBrokerAccount).mockImplementation((l) => mockApi.getPaperBrokerAccount(l));
  vi.mocked(api.getPaperBrokerPositions).mockImplementation((l) => mockApi.getPaperBrokerPositions(l));
  vi.mocked(api.getPaperBrokerOrders).mockImplementation((n, l) => mockApi.getPaperBrokerOrders(n, l));
  vi.mocked(api.getPaperBrokerClosedTrades).mockImplementation((n, s, l) => mockApi.getPaperBrokerClosedTrades(n, s, l));
}

describe("LabLedgerPanel", () => {
  afterEach(() => {
    mockPaperLab.current = "seeded";
    vi.mocked(api.getPaperBrokerAccount).mockReset();
  });

  it("reads only the lab ledger", async () => {
    wireMock();
    render(<LabLedgerPanel />);
    await screen.findByTestId("paper-lab-account");
    expect(api.getPaperBrokerAccount).toHaveBeenCalledWith("lab");
    expect(api.getPaperBrokerPositions).toHaveBeenCalledWith("lab");
    expect(api.getPaperBrokerOrders).toHaveBeenCalledWith(50, "lab");
    expect(api.getPaperBrokerClosedTrades).toHaveBeenCalledWith(50, undefined, "lab");
  });

  it("seeded: shows the starting cash, the start date from the API and empty tables", async () => {
    mockPaperLab.current = "seeded";
    wireMock();
    render(<LabLedgerPanel />);
    expect((await screen.findByTestId("paper-lab-cash")).textContent).toContain("$100,000.00");
    expect(screen.getByTestId("paper-lab-config").textContent).toContain("starts 2026-12-01");
    expect(screen.getByTestId("paper-lab-config").textContent).toContain("$5,000.00 per arm");
    expect(await screen.findByTestId("paper-lab-positions-empty")).toBeTruthy();
  });

  it("running: lists lab rows and flags an unpriced position", async () => {
    mockPaperLab.current = "running";
    wireMock();
    render(<LabLedgerPanel />);
    const table = await screen.findByTestId("paper-lab-positions");
    expect(table.textContent).toContain("lab/l1_momentum/managed");
    expect(screen.getByTestId("paper-lab-unpriced").textContent).toContain("KO");
    // sw217: an unpriced position's value and P&L render as dashes, never a cost-basis mark.
    const koRow = Array.from(table.querySelectorAll("tr")).find((r) => r.textContent?.includes("KO"));
    const cells = Array.from(koRow?.querySelectorAll("td") ?? []).map((c) => c.textContent);
    expect(cells.slice(-2)).toEqual(["—", "—"]);
    expect(screen.getByTestId("paper-lab-config").textContent).toContain("started 2026-12-01");
    expect((await screen.findByTestId("paper-lab-closed")).textContent).toContain("INTC");
  });

  it.each(["not_created", "unavailable"] as const)("%s: dashes, the reason, and errors instead of empty tables", async (state) => {
    mockPaperLab.current = state;
    wireMock();
    render(<LabLedgerPanel />);
    expect((await screen.findByTestId("paper-lab-cash")).textContent).toBe("Lab cash—"); // never $0.00
    expect(screen.getByTestId("paper-lab-account-error").textContent).toMatch(/lab ledger/);
    // An unreadable ledger never claims "no positions".
    expect(await screen.findAllByRole("alert")).not.toHaveLength(0);
    expect(screen.queryByTestId("paper-lab-positions-empty")).toBeNull();
  });
});

// The paper-sleeves ledger (execution/paper_sleeves_ledger.py), the same panel with ledger="sleeves".
describe("SleevesLedgerPanel", () => {
  afterEach(() => {
    mockPaperSleeves.current = "running";
    vi.mocked(api.getPaperBrokerAccount).mockReset();
  });

  it("reads only the sleeves ledger (never the main account)", async () => {
    wireMock();
    render(<SleevesLedgerPanel />);
    await screen.findByTestId("paper-sleeves-account");
    expect(api.getPaperBrokerAccount).toHaveBeenCalledWith("sleeves");
    expect(api.getPaperBrokerPositions).toHaveBeenCalledWith("sleeves");
    expect(api.getPaperBrokerOrders).toHaveBeenCalledWith(50, "sleeves");
    expect(api.getPaperBrokerClosedTrades).toHaveBeenCalledWith(50, undefined, "sleeves");
    expect(api.getPaperBrokerAccount).not.toHaveBeenCalledWith(undefined);
    expect(screen.queryByText(/Reset/)).toBeNull(); // read-only: no main-account controls
  });

  it("running: its own cash, the recorded switch, sleeve rows, unpriced and M1-withheld cells", async () => {
    mockPaperSleeves.current = "running";
    wireMock();
    render(<SleevesLedgerPanel />);
    // $1,000,000 starting cash minus the four fixture positions' cost ($3,905.60).
    expect((await screen.findByTestId("paper-sleeves-cash")).textContent).toContain("$996,094.40");
    const config = screen.getByTestId("paper-sleeves-config").textContent ?? "";
    expect(config).toContain("moved here at");
    expect(config).toContain("$1,000,000.00");
    expect(screen.getByTestId("paper-sleeves-unpriced").textContent).toContain("XLE");
    const table = await screen.findByTestId("paper-sleeves-positions");
    expect(table.textContent).toContain("module/multifactor");
    expect(table.textContent).toContain("rulearm/s3_entry_rules/A");
    const closed = await screen.findByTestId("paper-sleeves-closed");
    expect(closed.textContent).toContain("withheld");
    expect(closed.textContent).not.toContain("$0.00");
  });

  it("not created yet: says so, and the tables are errors, never 'no rows'", async () => {
    mockPaperSleeves.current = "not_created";
    wireMock();
    render(<SleevesLedgerPanel />);
    expect((await screen.findByTestId("paper-sleeves-account-error")).textContent).toContain("not created yet");
    expect(screen.getByTestId("paper-sleeves-cash").textContent).not.toContain("$0.00");
    expect(screen.getByTestId("paper-sleeves-config").textContent).toContain("still go to the main account until 2026-12-07");
    expect((await screen.findAllByRole("alert")).length).toBeGreaterThanOrEqual(3);
    expect(screen.queryByTestId("paper-sleeves-positions-empty")).toBeNull();
  });

  it("unavailable: names the reason, and the switch state is unknown rather than 'not yet'", async () => {
    mockPaperSleeves.current = "unavailable";
    wireMock();
    render(<SleevesLedgerPanel />);
    expect((await screen.findByTestId("paper-sleeves-account-error")).textContent).toContain("PAPER_SLEEVES_DATABASE_URL");
    expect(screen.getByTestId("paper-sleeves-config").textContent).toContain("unknown");
    expect(screen.queryByTestId("paper-sleeves-orders-empty")).toBeNull();
  });
});
