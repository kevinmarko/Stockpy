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
import { MOCK_PIT_COVERAGE, MOCK_PIT_COVERAGE_UNAVAILABLE } from "../api/mock";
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
      verdict: "FAIL",
      passed: false,
      report_date: null,
      report_date_source_key: null,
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

    it("the card copy says the audit checks only the newest cached row", async () => {
      vi.spyOn(api, "getPitCoverage").mockResolvedValue(MOCK_PIT_COVERAGE);
      render(<DataIntegrityCard />);
      expect(screen.getByTestId("data-integrity-card")).toHaveTextContent(
        /checks only the newest cached\s+fundamentals row/
      );
    });
  });
});
