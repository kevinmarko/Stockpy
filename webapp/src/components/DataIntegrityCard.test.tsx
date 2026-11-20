/**
 * DataIntegrityCard.test.tsx — Mission Control's PIT coverage summary and the
 * one-row audit form: healthy, unreadable table (reason, no counts), loading,
 * PASS / FAIL / UNVERIFIABLE ("Can't verify", never a pass) and a 422.
 */
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DataIntegrityCard, PitAuditResult, verdictPresentation } from "./DataIntegrityCard";
import { api } from "../api/client";
import { MOCK_PIT_COVERAGE, MOCK_PIT_COVERAGE_UNAVAILABLE, mockPitAudit } from "../api/mock";
import type { PitAuditResponse, PitCoverageResponse } from "../api/types";

async function audit(symbol: string, date: string) {
  await userEvent.type(screen.getByLabelText("Symbol"), symbol);
  await userEvent.type(screen.getByLabelText("Decision date"), date);
  await userEvent.click(screen.getByRole("button", { name: "Check" }));
}

describe("DataIntegrityCard", () => {
  afterEach(() => vi.restoreAllMocks());

  it("summarises coverage: symbols, dated and undated rows, per-symbol table", async () => {
    vi.spyOn(api, "getPitCoverage").mockResolvedValue(MOCK_PIT_COVERAGE);
    render(<DataIntegrityCard />);
    const cov = await screen.findByTestId("pit-coverage");
    expect(within(cov).getByText("Symbols").nextSibling).toHaveTextContent("3");
    expect(within(cov).getByText("Dated rows", { selector: ".tile-label" }).nextSibling).toHaveTextContent("34");
    expect(within(cov).getByText("Undated rows").nextSibling).toHaveTextContent("9");
    expect(screen.getAllByTestId("pit-coverage-row")).toHaveLength(3);
  });

  it("an unreadable table shows its reason and no counts", async () => {
    vi.spyOn(api, "getPitCoverage").mockResolvedValue(MOCK_PIT_COVERAGE_UNAVAILABLE);
    render(<DataIntegrityCard />);
    expect(await screen.findByTestId("pit-coverage-unavailable")).toHaveTextContent(
      /fundamentals_history unreadable \(OperationalError\)/
    );
    expect(screen.queryByTestId("pit-coverage")).toBeNull();
    expect(screen.queryByText("Dated rows")).toBeNull();
  });

  it("null counts on an available response read 'unknown', never 0", async () => {
    const partial: PitCoverageResponse = { ...MOCK_PIT_COVERAGE, rows_without_report_date: null };
    vi.spyOn(api, "getPitCoverage").mockResolvedValue(partial);
    render(<DataIntegrityCard />);
    const cov = await screen.findByTestId("pit-coverage");
    expect(within(cov).getByText("Undated rows").nextSibling).toHaveTextContent("unknown");
  });

  it("shows loading before the coverage response", () => {
    vi.spyOn(api, "getPitCoverage").mockReturnValue(new Promise<PitCoverageResponse>(() => {}));
    const { container } = render(<DataIntegrityCard />);
    expect(container.querySelector(".skeleton")).not.toBeNull();
  });

  it("audits a symbol: PASS with its reason (real mock audit)", async () => {
    render(<DataIntegrityCard />);
    await screen.findByTestId("pit-coverage");
    await audit("aapl", "2026-11-18");
    expect(await screen.findByTestId("pit-audit-verdict")).toHaveTextContent("PASS");
    expect(screen.getByTestId("pit-audit-result")).toHaveTextContent(/Report date 2026-10-30 \(from report_date\) is on\/before decision date 2026-11-18/);
  });

  it("FAIL reads as lookahead", async () => {
    render(<DataIntegrityCard />);
    await screen.findByTestId("pit-coverage");
    await audit("AAPL", "2026-01-02");
    expect(await screen.findByTestId("pit-audit-verdict")).toHaveTextContent("FAIL — lookahead");
  });

  it("UNVERIFIABLE reads 'Can't verify' and is never styled as a pass", async () => {
    render(<DataIntegrityCard />);
    await screen.findByTestId("pit-coverage");
    await audit("ZZZZ", "2026-11-18");
    const verdict = await screen.findByTestId("pit-audit-verdict");
    expect(verdict).toHaveTextContent("Can't verify");
    expect(verdict).not.toHaveTextContent("PASS");
    expect(verdict.className).toContain("badge-warn");
    expect(screen.getByTestId("pit-audit-result")).toHaveTextContent(/No cached fundamentals_history row found for ZZZZ/);
  });

  it("a malformed date shows the server's 422 message and no verdict", async () => {
    render(<DataIntegrityCard />);
    await screen.findByTestId("pit-coverage");
    await audit("AAPL", "18/11/2026");
    expect(await screen.findByTestId("pit-audit-error")).toHaveTextContent("date must be YYYY-MM-DD");
    expect(screen.queryByTestId("pit-audit-verdict")).toBeNull();
  });

  it("verdictPresentation renders an unknown verdict as-is", () => {
    expect(verdictPresentation("NEW_STATE")).toEqual({ label: "NEW_STATE", cls: "badge-neutral" });
  });

  describe("audit honesty", () => {
    const base: PitAuditResponse = {
      symbol: "AAPL",
      decision_date: "2026-01-02",
      mode: "latest",
      verdict: "FAIL",
      passed: false,
      report_date: null,
      report_date_source_key: null,
      row_as_of: null,
      fields_checked: [],
      reason: "audit could not run",
      error: "OperationalError: database is locked",
      generated_at: "2026-11-18T00:00:00Z",
      source: "fundamentals_history",
    };

    it("FAIL with an error is a crashed audit: 'Can't verify' (amber) with the error, never 'FAIL — lookahead'", () => {
      render(<PitAuditResult r={base} />);
      const v = screen.getByTestId("pit-audit-verdict");
      expect(v).toHaveTextContent("Can't verify");
      expect(v).not.toHaveTextContent("lookahead");
      expect(v.className).toContain("badge-warn");
      expect(screen.getByTestId("pit-audit-result")).toHaveTextContent("database is locked");
    });

    it("FAIL without an error is still a detected lookahead", () => {
      render(<PitAuditResult r={{ ...base, error: null, report_date: "2026-02-01" }} />);
      expect(screen.getByTestId("pit-audit-verdict")).toHaveTextContent("FAIL — lookahead");
    });

    it("the card copy explains both modes, including why a past date can FAIL on the newest row", async () => {
      vi.spyOn(api, "getPitCoverage").mockResolvedValue(MOCK_PIT_COVERAGE);
      render(<DataIntegrityCard />);
      const card = screen.getByTestId("data-integrity-card");
      expect(card).toHaveTextContent(/"Newest row" checks the latest cached row, so a past date can FAIL/);
      expect(card).toHaveTextContent(/"Row on that date" checks the row that was current on the decision date/);
    });

    it("a result with no checked row says so instead of inventing a date", () => {
      render(<PitAuditResult r={{ ...base, mode: "as_of", error: null, verdict: "UNVERIFIABLE" }} />);
      expect(screen.getByTestId("pit-audit-row")).toHaveTextContent("Row current on that date: no cached row was checked");
    });
  });

  describe("audit mode", () => {
    it("defaults to the newest row and sends mode=latest", async () => {
      const spy = vi.spyOn(api, "getPitAudit");
      render(<DataIntegrityCard />);
      await screen.findByTestId("pit-coverage");
      expect(screen.getByRole("tab", { name: "Newest row" })).toHaveAttribute("aria-selected", "true");
      await audit("AAPL", "2025-09-01");
      expect(spy).toHaveBeenCalledWith("AAPL", "2025-09-01", "latest");
    });

    it("the motivating case: a past date FAILs on the newest row but PASSes on the row held that day", async () => {
      render(<DataIntegrityCard />);
      await screen.findByTestId("pit-coverage");
      await audit("AAPL", "2025-09-01");
      expect(await screen.findByTestId("pit-audit-verdict")).toHaveTextContent("FAIL — lookahead");
      expect(screen.getByTestId("pit-audit-row")).toHaveTextContent("Newest cached row: checked the row cached on 2026-11-03");

      const spy = vi.spyOn(api, "getPitAudit");
      await userEvent.click(screen.getByRole("tab", { name: "Row on that date" }));
      await userEvent.click(screen.getByRole("button", { name: "Check" }));
      expect(spy).toHaveBeenCalledWith("AAPL", "2025-09-01", "as_of");
      expect(await screen.findByTestId("pit-audit-verdict")).toHaveTextContent("PASS");
      expect(screen.getByTestId("pit-audit-row")).toHaveTextContent("Row current on that date: checked the row cached on 2025-08-15");
      expect(screen.getByTestId("pit-audit-result")).toHaveTextContent(/Report date 2025-06-30/);
    });
  });

  describe("mockPitAudit as_of fixture (the honest shapes)", () => {
    it("latest mode keeps today's answer", () => {
      const r = mockPitAudit("AAPL", "2026-11-18");
      expect([r.mode, r.verdict, r.report_date]).toEqual(["latest", "PASS", "2026-10-30"]);
    });
    it("before the first cached row is UNVERIFIABLE with no row", () => {
      const r = mockPitAudit("AAPL", "2022-01-03", "as_of");
      expect([r.verdict, r.row_as_of]).toEqual(["UNVERIFIABLE", null]);
      expect(r.reason).toMatch(/cached on or before 2022-01-03/);
    });
    it("a row with no report date is UNVERIFIABLE, not a pass", () => {
      const r = mockPitAudit("NVDA", "2025-12-01", "as_of");
      expect([r.verdict, r.passed, r.row_as_of]).toEqual(["UNVERIFIABLE", false, "2025-11-20"]);
    });
    it("a row that already carried a later report is a genuine FAIL", () => {
      const r = mockPitAudit("MSFT", "2026-10-25", "as_of");
      expect([r.verdict, r.row_as_of, r.report_date]).toEqual(["FAIL", "2026-10-20", "2026-10-28"]);
    });
    it("an unknown symbol is UNVERIFIABLE in both modes", () => {
      expect(mockPitAudit("ZZZZ", "2026-01-02", "as_of").verdict).toBe("UNVERIFIABLE");
      expect(mockPitAudit("ZZZZ", "2026-01-02").verdict).toBe("UNVERIFIABLE");
    });
  });
});
