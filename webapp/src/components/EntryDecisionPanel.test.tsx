import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { EntryDecisionPanel } from "./EntryDecisionPanel";
import { api } from "../api/client";
import { MOCK_ENTRY_DECISIONS } from "../api/mock";
import type { EntryDecisionsResponse } from "../api/types";

function renderPanel(payload?: EntryDecisionsResponse) {
  if (payload) vi.spyOn(api, "getEntryDecisions").mockResolvedValue(payload);
  return render(<EntryDecisionPanel />);
}

afterEach(() => vi.restoreAllMocks());

describe("EntryDecisionPanel", () => {
  it("withheld (the mock default): never-filled line, reason counts, gate failures, no pooled result", async () => {
    renderPanel();
    expect(await screen.findByTestId("entry-decision-freshness")).toHaveTextContent(
      /Outcomes never filled \(\d+ pending\) — is the daily rule-evidence timer installed\?/
    );
    const reasons = screen.getByTestId("entry-decision-reasons");
    expect(within(reasons.querySelector("[data-testid='entry-decision-reason-runup_20d_above_max']") as HTMLElement).getByText("26")).toBeInTheDocument();
    expect(within(reasons).getByText("taken")).toBeInTheDocument();

    const gate = screen.getByTestId("entry-decision-gate");
    expect(within(gate).getByTestId("entry-decision-gate-state")).toHaveTextContent("Retired: no result will be read");
    expect(within(gate).getByTestId("entry-decision-gate-retired")).toHaveTextContent("Retired on 2026-11-27: the run-up cap has been off since 2026-11-25");
    // floor vs observed, from the payload
    expect(within(gate).getByText("Thinned dates (floor 40)")).toBeInTheDocument();
    expect(within(gate).getByText("Thinned rows (floor 100)")).toBeInTheDocument();
    const skipped = within(gate).getByTestId("entry-decision-gate-skipped");
    expect(within(skipped).getByText("14")).toBeInTheDocument();
    expect(within(skipped).getByText("6")).toBeInTheDocument();
    // unmeasured no_bars share: unavailable, never 0%
    expect(within(skipped).getByText("unavailable")).toBeInTheDocument();
    expect(within(skipped).queryByText("0.00%")).not.toBeInTheDocument();
    const failures = within(gate).getByTestId("entry-decision-gate-failures");
    expect(failures).toHaveTextContent("skipped: thinned n below the planned floor");
    expect(failures).toHaveTextContent("no_bars share unmeasured");
    expect(within(gate).queryByTestId("entry-decision-gate-pooled")).not.toBeInTheDocument();
    expect(within(gate).queryByText("No difference or SE is shown until the gate is met.")).not.toBeInTheDocument();
  });

  it("an active study below its floor says the result is withheld", async () => {
    renderPanel({ ...MOCK_ENTRY_DECISIONS.withheld, registered_studies: MOCK_ENTRY_DECISIONS.gate_met.registered_studies });
    const gate = await screen.findByTestId("entry-decision-gate");
    expect(within(gate).getByTestId("entry-decision-gate-state")).toHaveTextContent("Gate not met: result withheld");
    expect(within(gate).queryByTestId("entry-decision-gate-retired")).not.toBeInTheDocument();
    expect(within(gate).getByText("No difference or SE is shown until the gate is met.")).toBeInTheDocument();
  });

  it("gate met: shows the pooled result with its SE", async () => {
    renderPanel(MOCK_ENTRY_DECISIONS.gate_met);
    const gate = await screen.findByTestId("entry-decision-gate");
    expect(within(gate).getByTestId("entry-decision-gate-state")).toHaveTextContent("Gate met");
    expect(within(gate).getByTestId("entry-decision-gate-pooled")).toHaveTextContent("-0.70% ± 0.61%");
    expect(within(gate).getByTestId("entry-decision-gate-pooled")).toHaveTextContent("thinned n 104 skipped / 233 taken");
    expect(within(gate).queryByTestId("entry-decision-gate-failures")).not.toBeInTheDocument();
    expect(screen.getByTestId("entry-decision-freshness")).toHaveTextContent("Outcomes last filled 2027-02-20 21:45 UTC");
  });

  it("exploratory is collapsed, carries the header, and withheld groups show their text", async () => {
    renderPanel();
    const ex = await screen.findByTestId("entry-decision-exploratory");
    expect(ex.tagName).toBe("DETAILS");
    expect(ex).not.toHaveAttribute("open");
    expect(within(ex).getByText("Exploratory")).toBeInTheDocument();
    expect(within(ex).getByText(/^EXPLORATORY: every reason and rule verdict, no multiplicity correction\./)).toBeInTheDocument();

    const s1 = within(ex).getByTestId("entry-decision-group-reason=runup_20d_above_max");
    expect(within(s1).getByTestId("entry-decision-withheld")).toHaveTextContent("S1 hypothesis: difference, SE and p withheld");
    expect(within(s1).queryByRole("table")).not.toBeInTheDocument();

    const earn = within(ex).getByTestId("entry-decision-group-reason=earnings_blackout");
    const h10 = within(earn).getByTestId("entry-decision-h-reason=earnings_blackout-10");
    expect(within(h10).getByText("-0.70% ± 0.61%")).toBeInTheDocument();
    expect(within(h10).getByText("41 / 118")).toBeInTheDocument(); // raw n
    expect(within(h10).getByText("22 / 61")).toBeInTheDocument(); // thinned n
    expect(within(earn).getByTestId("entry-decision-h-reason=earnings_blackout-5")).toBeInTheDocument();
    expect(within(earn).getByTestId("entry-decision-h-reason=earnings_blackout-20")).toBeInTheDocument();
  });

  it("a null difference renders unavailable with its reason, never 0", async () => {
    renderPanel();
    const grp = await screen.findByTestId("entry-decision-group-reason=cooldown");
    const h10 = within(grp).getByTestId("entry-decision-h-reason=cooldown-10");
    expect(within(h10).getByText("unavailable: no resolved returns in one of the two groups")).toBeInTheDocument();
    expect(within(h10).queryByText(/0\.00%/)).not.toBeInTheDocument();
    expect(within(h10).getByText("3 / 118")).toBeInTheDocument(); // raw n still shown
    expect(within(h10).getByText("0 / 40")).toBeInTheDocument(); // thinned n: a real measured 0
  });

  it("a null difference with no reason in the payload still says why", async () => {
    const base = MOCK_ENTRY_DECISIONS.withheld;
    const g = base.groups.find((x) => x.name === "reason=cooldown")!;
    const noReason = JSON.parse(JSON.stringify(g));
    for (const h of Object.keys(noReason.by_horizon)) delete noReason.by_horizon[h].pooled.reason;
    renderPanel({ ...base, groups: [noReason] });
    const h10 = await screen.findByTestId("entry-decision-h-reason=cooldown-10");
    expect(within(h10).getByText("unavailable: no resolved returns in one of the two groups")).toBeInTheDocument();
  });

  it("empty log: nothing to fill, no tables, the backend's empty reason", async () => {
    renderPanel(MOCK_ENTRY_DECISIONS.empty);
    expect(await screen.findByTestId("entry-decision-empty")).toHaveTextContent(
      "No main_pipeline entry decisions logged yet."
    );
    expect(screen.getByTestId("entry-decision-freshness")).toHaveTextContent("No outcomes to fill yet.");
    expect(screen.queryByTestId("entry-decision-reasons")).not.toBeInTheDocument();
    expect(screen.queryByTestId("entry-decision-gate")).not.toBeInTheDocument();
    expect(screen.queryByTestId("entry-decision-exploratory")).not.toBeInTheDocument();
  });

  it("a top-level backend error is shown in the panel", async () => {
    renderPanel(MOCK_ENTRY_DECISIONS.error);
    expect(await screen.findByTestId("entry-decision-error")).toHaveTextContent("entry decisions unavailable");
    expect(screen.queryByTestId("entry-decision-empty")).not.toBeInTheDocument();
    // unreadable is not "never filled" and not zero
    expect(screen.getByTestId("entry-decision-freshness")).toHaveTextContent("Outcome fill status unavailable.");
    expect(screen.getByTestId("entry-decision-panel")).not.toHaveTextContent(/\b0 pending\b/);
  });

  it("the mock's since=error path returns the fail-open payload", async () => {
    const r = await api.getEntryDecisions("error");
    expect(r.error).toMatch(/entry decisions unavailable/);
  });

  it("an HTTP failure shows the error state inside the panel", async () => {
    vi.spyOn(api, "getEntryDecisions").mockRejectedValue(new Error("boom"));
    renderPanel();
    const panel = await screen.findByTestId("entry-decision-panel");
    expect(await within(panel).findByText(/boom/)).toBeInTheDocument();
  });

  it("a since view says registered studies stay on the full log", async () => {
    renderPanel({ ...MOCK_ENTRY_DECISIONS.withheld, since: "2026-12-01", study_scope: "full_log" });
    expect(await screen.findByTestId("entry-decision-since-scope")).toHaveTextContent(
      "Registered studies are still read on the full log"
    );
  });

  it("shows ext_* skip reasons as readable labels with the raw code in the tooltip", async () => {
    renderPanel({
      ...MOCK_ENTRY_DECISIONS.withheld,
      reason_counts: { ...MOCK_ENTRY_DECISIONS.withheld.reason_counts, ext_spread_too_wide: 4, some_unknown_code: 1 },
    });
    const row = await screen.findByTestId("entry-decision-reason-ext_spread_too_wide");
    expect(row).toHaveTextContent("Bid/ask spread too wide");
    expect(within(row).getByText("Bid/ask spread too wide")).toHaveAttribute("title", "ext_spread_too_wide");
    // An unknown code is shown as-is, never guessed.
    expect(screen.getByTestId("entry-decision-reason-some_unknown_code")).toHaveTextContent("some_unknown_code");
  });
});
