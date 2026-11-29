/**
 * RetrospectiveJournalM1Blinding.test.tsx — M1 blinding on the Retrospective Journal
 * (batch review 11). A module-sleeve trip entered after M1's cutoff arrives with its
 * outcome null and `outcome_withheld` set: its row says "withheld" (never $0.00, NaN or
 * a crash), and the insights tab says how many such trips were left out of the cohorts.
 * Uses the real mock fixtures (trade 501 / MOCK_RETROSPECTIVE_INSIGHTS.m1_*).
 */
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, describe, expect, it, vi } from "vitest";
import { RetrospectiveJournal } from "./RetrospectiveJournal";
import { MOCK_M1_WITHHELD_REASON, MOCK_RETROSPECTIVE_INSIGHTS } from "../api/mock";

function renderScreen() {
  return render(
    <MemoryRouter>
      <RetrospectiveJournal />
    </MemoryRouter>
  );
}

describe("RetrospectiveJournal — M1 blinding", () => {
  afterEach(() => vi.restoreAllMocks());

  it("renders a withheld trip's P&L as 'withheld' with the reason", async () => {
    renderScreen();
    const cell = await screen.findByTestId("journal-pnl-501");
    expect(cell).toHaveTextContent("withheld");
    expect(within(cell).getByText("withheld")).toHaveAttribute("title", MOCK_M1_WITHHELD_REASON);
    const row = cell.closest("tr") as HTMLElement;
    expect(row.textContent).not.toMatch(/\$|NaN/);
  });

  it("says how many module-sleeve trips the insights leave out", async () => {
    expect(MOCK_RETROSPECTIVE_INSIGHTS.m1_withheld_trips).toBe(1);
    renderScreen();
    fireEvent.click(await screen.findByText("Pattern Insights"));
    const notice = await screen.findByTestId("retro-insights-m1-withheld");
    expect(notice).toHaveTextContent("1 module-sleeve trip is left out of every cohort below");
    expect(notice).toHaveTextContent(MOCK_M1_WITHHELD_REASON);
  });
});
