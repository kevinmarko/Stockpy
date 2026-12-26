import { describe, it, expect, vi, afterEach } from "vitest";
import { act, render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { ArmsTab, RuleTests, estimatePace, newestFirst } from "./RuleTests";
import { api } from "../api/client";
import { MOCK_ENTRY_DECISIONS } from "../api/mock";
import {
  MOCK_RULE_STUDIES,
  MOCK_RULE_STUDY_DETAIL,
  MOCK_RULE_STUDY_DETAIL_NO_DEFINITION,
  MOCK_RULE_STUDY_DETAIL_S4_QUEUED,
  MOCK_RULE_STUDY_DETAIL_S5_ACTIVE,
  MOCK_RULE_STUDY_DETAIL_S6_ACTIVE,
  MOCK_RULE_STUDY_PROMOTIONS,
  MOCK_RULE_STUDY_QUEUES,
  s5Study,
} from "../api/mock";
import { holderWhyLabel, queueReasonLabel } from "../components/RuleStudyQueuePanel";
import { RULE_STUDY_VERDICTS, type RuleStudy, type RuleStudyDetailResponse } from "../api/types";
import type { ReadableStudy } from "../components/RuleStudiesPanel";

// Records the reload callbacks screens hand to useAutoPoll (still delegating to the real hook), so a
// test can fire one poll tick by hand.
const polls = vi.hoisted(() => ({ fns: [] as Array<() => void> }));
vi.mock("../hooks/useAutoPoll", async (orig) => {
  const actual = await orig<typeof import("../hooks/useAutoPoll")>();
  return {
    ...actual,
    useAutoPoll: (reload: () => void, cat?: Parameters<typeof actual.useAutoPoll>[1], opts?: Parameters<typeof actual.useAutoPoll>[2]) => {
      polls.fns.push(reload);
      return actual.useAutoPoll(reload, cat, opts);
    },
  };
});

function renderAt(path = "/strategies/rule-tests") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <RuleTests />
    </MemoryRouter>
  );
}

afterEach(() => vi.restoreAllMocks());

describe("RuleTests", () => {
  it("lists S2, S3 and S1 in the rail and opens S2 by default", async () => {
    renderAt();
    const rail = await screen.findByTestId("rule-tests-rail");
    expect(within(rail).getByTestId("rule-tests-rail-s2_atr_stop")).toHaveTextContent("Collecting");
    expect(within(rail).getByTestId("rule-tests-rail-s3_entry_rules")).toBeInTheDocument();
    expect(within(rail).getByTestId("rule-tests-rail-s1")).toBeInTheDocument();
    expect(await screen.findByTestId("rule-tests-pane-s2_atr_stop")).toBeInTheDocument();
  });

  it("overview: the read-point checklist from the payload, and every treatment arm's result locked before the read", async () => {
    renderAt();
    const checklist = await screen.findByTestId("rule-tests-checklist-s2_atr_stop");
    expect(within(checklist).getByText("7 of 100 planned")).toBeInTheDocument();
    expect(within(checklist).getByText("1 of 25 needed")).toBeInTheDocument();
    expect(screen.getByTestId("rule-tests-agreement-s2_atr_stop")).toHaveTextContent(
      "unavailable: 2 comparable closes < 10 needed"
    );
    expect(screen.getByTestId("rule-tests-locked-s2_atr_stop-B")).toHaveTextContent("at read point");
    expect(screen.getByTestId("rule-tests-locked-s2_atr_stop-C")).toHaveTextContent("at read point");
    // No peeking: no verdict word anywhere in the arm table.
    const arms = screen.getByTestId("rule-tests-arms-s2_atr_stop");
    expect(arms).not.toHaveTextContent(/ADOPT|KEEP|UNDERPOWERED/);
  });

  it("S3 (entry study) plans in sessions and divergent weeks; an arm with no legs shows its lost share as unavailable, not 0", async () => {
    renderAt("/strategies/rule-tests?study=s3_entry_rules");
    const checklist = await screen.findByTestId("rule-tests-checklist-s3_entry_rules");
    expect(within(checklist).getByText("1 of 60 planned")).toBeInTheDocument();
    expect(within(checklist).getByText("1 of 8 needed")).toBeInTheDocument(); // arm B
    const armC = screen.getByTestId("rule-tests-arm-s3_entry_rules-C");
    expect(armC).toHaveTextContent("unavailable");
    expect(armC).not.toHaveTextContent("0.0%");
  });

  it("S3 arms tab: arm H shows its earnings blackout and its one difference; other arms read off", async () => {
    renderAt("/strategies/rule-tests?study=s3_entry_rules&tab=arms");
    const table = await screen.findByTestId("rule-tests-armdefs-s3_entry_rules");
    const head = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(head).toContain("Earnings blackout");
    const rowH = within(table).getByText("H").closest("tr")!;
    expect(rowH).toHaveTextContent("5 days");
    expect(rowH).toHaveTextContent("earnings blackout days 5 (control off)");
    const rowG = within(table).getByText("G").closest("tr")!;
    expect(rowG).not.toHaveTextContent("5 days");
  });

  it("S2 entries tab before the read: counts and per-arm status withheld (nested stops), with the notice", async () => {
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=entries");
    const table = await screen.findByTestId("rule-tests-entries");
    expect(screen.getByTestId("rule-tests-entries-withheld")).toHaveTextContent("no peeking");
    expect(screen.getByTestId("rule-tests-entries-withheld")).toHaveTextContent("nested ATR stops");
    const head = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    // {closed: 1, open: 2} would say B (the tightest stop) closed: no Open/Closed/Lost columns.
    expect(head).toEqual(["Symbol", "Entered", "Arms with a leg"]);
    expect(table).not.toHaveTextContent(/closed|open \d/);
    // A null entry time is "unavailable", not a made-up date.
    expect(within(table).getByText("WMT").closest("tr")).toHaveTextContent("unavailable");
  });

  it("entries tab after the read: per-arm status columns", async () => {
    const frozen: RuleStudyDetailResponse = {
      ...MOCK_RULE_STUDY_DETAIL.s2_atr_stop,
      read_state: "frozen",
      per_arm_outcomes_visible: true,
      withheld_reason: null,
      withheld_fields: [],
      entries: [
        {
          symbol: "CRAI",
          entry_ts: "2026-11-24T15:07:00+00:00",
          arms_with_leg: ["A", "B", "C"],
          counts: { open: 2, closed: 1, row_lost: 0 },
          per_arm: { A: { status: "open", close_reason: null }, B: { status: "closed", close_reason: "stop_atr" }, C: { status: "open", close_reason: null } },
        },
      ],
    };
    vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue(frozen);
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=entries");
    const table = await screen.findByTestId("rule-tests-entries");
    expect(within(table).getByText("CRAI").closest("tr")).toHaveTextContent("closed (stop_atr)");
    // After the read every arm's own status is drawn.
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Symbol", "Entered", "Arms with a leg", "A", "B", "C"]);
    expect(screen.queryByTestId("rule-tests-entries-withheld")).not.toBeInTheDocument();
  });

  it("entries tab with an unreadable ledger shows the reason, never an empty table", async () => {
    renderAt("/strategies/rule-tests?study=s3_entry_rules&tab=entries");
    expect(await screen.findByTestId("rule-tests-entries-error")).toHaveTextContent("database is locked");
    expect(screen.queryByTestId("rule-tests-entries")).not.toBeInTheDocument();
  });

  it("results tab is locked until the read is frozen", async () => {
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=results");
    expect(await screen.findByTestId("rule-tests-results-locked-s2_atr_stop")).toHaveTextContent(
      "Results unlock when the read is frozen."
    );
    // every verdict the type lists is named, NOT_COMPARABLE included
    for (const v of RULE_STUDY_VERDICTS) {
      expect(screen.getByTestId("rule-tests-results-locked-s2_atr_stop")).toHaveTextContent(v);
    }
  });

  it("results tab shows the frozen verdicts once frozen", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.frozen);
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=results");
    expect(await screen.findByTestId("rule-study-verdicts-s2_atr_stop")).toBeInTheDocument();
  });

  it("S4 (deferral) shows only its registered progress: entries, pending B, weeks; no divergence, agreement or results", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.lab_s4_active);
    renderAt("/strategies/rule-tests?study=s4_extended_hours_entries");
    const checklist = await screen.findByTestId("rule-tests-checklist-s4_extended_hours_entries");
    expect(checklist).toHaveTextContent("Extended-hours entries");
    expect(checklist).toHaveTextContent("6 of 80 planned");
    expect(screen.getByTestId("rule-tests-pending-b-s4_extended_hours_entries")).toHaveTextContent("1");
    expect(screen.getByTestId("rule-tests-agreement-s4_extended_hours_entries")).toHaveTextContent("measured at the read point");
    expect(checklist).not.toHaveTextContent("Divergent pairs");
    expect(checklist).not.toHaveTextContent("progress unreadable");
    const armB = screen.getByTestId("rule-tests-arm-s4_extended_hours_entries-B");
    expect(armB).toHaveTextContent("deferred to the first regular-session cycle");
    expect(armB).toHaveTextContent("n/a (paired per entry)");
    expect(screen.getByTestId("rule-tests-locked-s4_extended_hours_entries-B")).toHaveTextContent("at read point");
    expect(screen.getByTestId("rule-tests-arms-s4_extended_hours_entries")).not.toHaveTextContent(/ADOPT|KEEP|UNDERPOWERED|undefined/);
    expect(screen.getByTestId("rule-tests-pane-s4_extended_hours_entries")).toHaveTextContent("report-only");
  });

  it("S6 (sizing) shows only its registered progress: entries, divergent entries, weeks; no agreement, lost share or results", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.lab_s6_active);
    renderAt("/strategies/rule-tests?study=s6_sizing");
    const checklist = await screen.findByTestId("rule-tests-checklist-s6_sizing");
    expect(checklist).toHaveTextContent("14 of 100 planned");
    expect(checklist).toHaveTextContent("Divergent entries, arm B (the two weights differ)");
    expect(checklist).toHaveTextContent("5 of 25 needed");
    expect(checklist).not.toHaveTextContent("2.5×");
    expect(checklist).not.toHaveTextContent("progress unreadable");
    expect(screen.getByTestId("rule-tests-agreement-s6_sizing")).toHaveTextContent("measured at the read point");
    const armA = screen.getByTestId("rule-tests-arm-s6_sizing-A");
    expect(armA).toHaveTextContent("the live weight (Kelly where positive, else the probe)");
    const armB = screen.getByTestId("rule-tests-arm-s6_sizing-B");
    expect(armB).toHaveTextContent("the flat probe weight, as live applies it");
    expect(armB).toHaveTextContent("at read point");
    expect(armB).not.toHaveTextContent("ATR stop");
    expect(screen.getByTestId("rule-tests-locked-s6_sizing-B")).toHaveTextContent("at read point");
    expect(screen.getByTestId("rule-tests-arms-s6_sizing")).not.toHaveTextContent(/ADOPT|KEEP|UNDERPOWERED|NOT_COMPARABLE|undefined/);
    expect(screen.getByTestId("rule-tests-pane-s6_sizing")).toHaveTextContent("Position sizing");
  });

  it("S5 (exit rules) shows its registered progress with each arm's rule at k_act, never a result", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.lab_s5_active);
    vi.spyOn(api, "getRuleStudyDetail").mockImplementation(async (id: string) =>
      id === "s5_exit_rules" ? MOCK_RULE_STUDY_DETAIL_S5_ACTIVE : MOCK_RULE_STUDY_DETAIL_S6_ACTIVE
    );
    renderAt("/strategies/rule-tests?study=s5_exit_rules");
    const checklist = await screen.findByTestId("rule-tests-checklist-s5_exit_rules");
    expect(checklist).toHaveTextContent("34 of 120 planned");
    expect(checklist).toHaveTextContent("Divergent pairs, arm B (fixed ATR stop + trailing stop)");
    expect(checklist).toHaveTextContent("Divergent pairs, arm C (fixed ATR stop + 20-session time stop)");
    expect(checklist).toHaveTextContent("0 of 25 needed");
    expect(checklist).not.toHaveTextContent(/2\.5|2×/);
    expect(screen.getByTestId("rule-tests-agreement-s5_exit_rules")).toHaveTextContent("4 comparable closes < 10 needed");
    expect(screen.getByTestId("rule-tests-arm-s5_exit_rules-A")).toHaveTextContent("signal exit, fixed ATR stop at 2× ATR");
    const armC = screen.getByTestId("rule-tests-arm-s5_exit_rules-C");
    expect(armC).toHaveTextContent("signal exit, fixed ATR stop + 20-session time stop at 2× ATR");
    expect(armC).toHaveTextContent("at read point");
    expect(screen.getByTestId("rule-tests-guard-s5_exit_rules-B")).toHaveTextContent("0 (0)");
    expect(screen.getByTestId("rule-tests-arms-s5_exit_rules")).not.toHaveTextContent(/ADOPT|KEEP|UNDERPOWERED|SHADOW_INVALID|undefined|time_stop|stop_trailing/);
    expect(screen.getByTestId("rule-tests-pane-s5_exit_rules")).toHaveTextContent("Exit rules");
    // S5's ADOPT writes a paper-only key (D2 S5 PR 3): not report-only (batch review #12, F5).
    expect(screen.getByTestId("rule-tests-pane-s5_exit_rules")).not.toHaveTextContent("report-only");
    // The live setting: k_act is the value at activation, paused on a change from it.
    expect(screen.getByTestId("rule-tests-live-s5_exit_rules")).toHaveTextContent(
      "every arm stops at the value in force at activation; paused when the live value differs from it"
    );
  });

  it("S5 arms and entries tabs: the rule in words with k_act; leg counts withheld before the read", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.lab_s5_active);
    vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue(MOCK_RULE_STUDY_DETAIL_S5_ACTIVE);
    renderAt("/strategies/rule-tests?study=s5_exit_rules&tab=arms");
    expect(await screen.findByTestId("rule-tests-armvalue-s5_exit_rules-B")).toHaveTextContent("fixed ATR stop + trailing stop");
    expect(screen.getByTestId("rule-tests-armmultiple-s5_exit_rules-C")).toHaveTextContent("2×");
    await userEvent.click(screen.getByTestId("rule-tests-tab-entries"));
    const table = await screen.findByTestId("rule-tests-entries");
    const head = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(head).toEqual(["Symbol", "Entered", "Arms with a leg"]);
    expect(table).toHaveTextContent("A B C");
    expect(screen.getByTestId("rule-tests-entries-withheld")).toHaveTextContent("diverged");
  });

  it("a frozen S5 read names each arm by its rule, never as a bare multiple", async () => {
    const result = (verdict: "ADOPT" | "KEEP", lb: number) => ({
      multiple: 2, pairs: 120, dropped: { row_lost: 0, unpriced: 0, missing_leg: 0 }, divergent: 40,
      marked_to_market: 3, mean_d: 0.004, lower_bound: lb, lower_bound_level: 0.975, clusters: 12,
      inference_note: null, p5_arm: -0.03, p5_control: -0.031, tail_no_worse: true,
      exploratory: { mean_holding_days_arm: 6, mean_holding_days_control: 7, net_per_capital_day_arm: 0.001 },
      row_lost_warning: false, verdict, verdict_reason: "x",
    });
    const frozen = s5Study({
      read_state: "frozen",
      frozen_read: { study_id: "s5_exit_rules", results: { B: result("ADOPT", 0.001), C: result("KEEP", -0.002) }, recommended_arm: "B" },
    });
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...MOCK_RULE_STUDIES.lab_s5_active, studies: [frozen] });
    vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue(MOCK_RULE_STUDY_DETAIL_S5_ACTIVE);
    renderAt("/strategies/rule-tests?study=s5_exit_rules&tab=results");
    const table = await screen.findByTestId("rule-study-verdicts-s5_exit_rules");
    expect(within(table).getByTestId("rule-study-arm-C")).toHaveTextContent("C (fixed ATR stop + 20-session time stop, 2×)");
    expect(screen.getByTestId("rule-study-recommended-s5_exit_rules")).toHaveTextContent(
      "Recommended arm: B (fixed ATR stop + trailing stop, 2×)"
    );
  });

  it("pre-registration tab lists the amendments, including one with no date", async () => {
    renderAt("/strategies/rule-tests?study=s3_entry_rules&tab=prereg");
    const am = await screen.findByTestId("rule-tests-amendments-s3_entry_rules");
    await waitFor(() => expect(within(am).getAllByRole("listitem")).toHaveLength(3));
    expect(screen.getByTestId("rule-tests-prereg-s3_entry_rules")).toHaveTextContent("Planned sessions");
  });

  it("control room: auto-adopt state, adoption count and bound; empty history says so", async () => {
    renderAt();
    expect(await screen.findByTestId("rule-tests-bound")).toHaveTextContent("Adoptions so far: 0");
    expect(screen.getByTestId("rule-tests-bound")).toHaveTextContent("0.0%");
    expect(await screen.findByTestId("rule-tests-adoptions-empty")).toHaveTextContent("No adoptions yet");
    // An entry study has no single control setting: no "undefined" printed.
    expect(screen.getByTestId("rule-tests-live-s3_entry_rules")).not.toHaveTextContent("undefined");
  });

  it("S3 arms: the control is the no-caps control and each arm is described by the rule it changes", async () => {
    renderAt("/strategies/rule-tests?study=s3_entry_rules");
    const armA = await screen.findByTestId("rule-tests-arm-s3_entry_rules-A");
    await waitFor(() => expect(armA).toHaveTextContent("no-caps control"));
    expect(screen.getByTestId("rule-tests-arm-s3_entry_rules-B")).toHaveTextContent("sector cap 2 (control off)");
    expect(screen.getByTestId("rule-tests-arm-s3_entry_rules-G")).toHaveTextContent("daily cap 3 (control off)");
    // No peeking: every treatment arm's result is still locked.
    for (const arm of "BCDEFG") {
      expect(screen.getByTestId(`rule-tests-locked-s3_entry_rules-${arm}`)).toHaveTextContent("at read point");
    }
    expect(screen.getByTestId("rule-tests-arms-s3_entry_rules")).not.toHaveTextContent(/ADOPT|KEEP|UNDERPOWERED|%\s*return/i);
  });

  it("control room: S3's live entry rules next to arm A, with the sector cap off on both", async () => {
    renderAt();
    const sector = await screen.findByTestId("rule-tests-entry-rule-s3_entry_rules-max_positions_per_sector");
    expect(within(sector).getByTestId("live")).toHaveTextContent("off");
    expect(within(sector).getByTestId("control")).toHaveTextContent("off");
    expect(within(sector).getByTestId("match")).toHaveTextContent("matches");
    expect(sector).toHaveAttribute("title", "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR");
    expect(screen.getByTestId("rule-tests-entry-rule-s3_entry_rules-regime_size_floor")).toHaveTextContent("0.25");
  });

  it("control room: a live sector cap that differs from arm A shows the study paused; an unreadable rule is unavailable", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.lab_sector_cap_differs);
    renderAt();
    const sector = await screen.findByTestId("rule-tests-entry-rule-s3_entry_rules-max_positions_per_sector");
    expect(within(sector).getByTestId("live")).toHaveTextContent("2");
    expect(within(sector).getByTestId("control")).toHaveTextContent("off");
    expect(within(sector).getByTestId("match")).toHaveTextContent("differs: study paused");
    const runup = screen.getByTestId("rule-tests-entry-rule-s3_entry_rules-max_runup_20d");
    expect(within(runup).getByTestId("live")).toHaveTextContent("unavailable");
    expect(within(runup).getByTestId("match")).toHaveTextContent("(unavailable)");
    expect(screen.getByTestId("rule-tests-live-s3_entry_rules")).toHaveTextContent("paused");
  });

  it("control room: an unreadable audit shows its error and unavailable counts, never 0", async () => {
    vi.spyOn(api, "getRuleStudyPromotions").mockResolvedValue(MOCK_RULE_STUDY_PROMOTIONS.error);
    renderAt();
    const bound = await screen.findByTestId("rule-tests-bound");
    expect(bound).toHaveTextContent("Adoptions so far: unavailable");
    expect(screen.getByTestId("rule-tests-adoptions-empty")).toHaveTextContent("promotion audit unreadable");
  });

  it("auto-adopt toggle asks for the typed setting name before saving, and sends it as the confirmation", async () => {
    const user = userEvent.setup();
    const update = vi.spyOn(api, "updateFeatureFlags").mockResolvedValue({
      written: { RULE_STUDY_AUTO_ADOPT_ENABLED: false },
      rejected: {},
      applies: "immediately",
      note: "Saved.",
    } as never);
    renderAt();
    await user.click(await screen.findByTestId("rule-tests-auto-adopt-toggle"));
    const save = await screen.findByTestId("rule-tests-auto-adopt-save");
    expect(save).toBeDisabled();
    await user.type(screen.getByLabelText("Setting name"), "RULE_STUDY_AUTO_ADOPT_ENABLED");
    expect(save).toBeEnabled();
    await user.click(save);
    expect(update).toHaveBeenCalledWith(
      { RULE_STUDY_AUTO_ADOPT_ENABLED: false },
      { RULE_STUDY_AUTO_ADOPT_ENABLED: "RULE_STUDY_AUTO_ADOPT_ENABLED" }
    );
    expect(await screen.findByTestId("rule-tests-auto-adopt-result")).toHaveTextContent("Saved.");
  });

  it("rollback previews first and reports a refusal honestly", async () => {
    const user = userEvent.setup();
    vi.spyOn(api, "getRuleStudyPromotions").mockResolvedValue(MOCK_RULE_STUDY_PROMOTIONS.history);
    const rollback = vi.spyOn(api, "rollbackRuleStudyPromotion");
    renderAt();
    // Only the applied row offers a rollback.
    expect(await screen.findByTestId("rule-tests-rollback-1")).toBeInTheDocument();
    expect(screen.queryByTestId("rule-tests-rollback-2")).not.toBeInTheDocument();
    await user.click(screen.getByTestId("rule-tests-rollback-1"));
    expect(await screen.findByTestId("rule-tests-rollback-preview")).toHaveTextContent("would_rollback");
    expect(rollback).toHaveBeenCalledWith(1, true);
    await user.click(screen.getByTestId("rule-tests-rollback-confirm"));
    expect(await screen.findByTestId("rule-tests-rollback-result")).toHaveTextContent("refused");
    expect(rollback).toHaveBeenCalledWith(1, false);
  });

  it("rollback is disabled when settings writes are off", async () => {
    vi.spyOn(api, "getRuleStudyPromotions").mockResolvedValue({
      ...MOCK_RULE_STUDY_PROMOTIONS.history,
      rollback_writes_enabled: false,
    });
    renderAt();
    expect(await screen.findByTestId("rule-tests-rollback-1")).toBeDisabled();
  });

  it("a failed studies request renders the error state", async () => {
    vi.spyOn(api, "getRuleStudies").mockRejectedValue(new Error("boom"));
    renderAt();
    expect(await screen.findByText(/boom/)).toBeInTheDocument();
  });

  describe("S3 re-base", () => {
    const base = MOCK_RULE_STUDY_DETAIL.s3_entry_rules;
    const REBASED = "2026-11-25T15:30:00+00:00";

    it("shows the banner with the excluded count when the payload carries rebased_at", async () => {
      vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue({
        ...base,
        rebased_at: REBASED,
        starts_at: REBASED,
        excluded_before_start: 7,
      });
      renderAt("/strategies/rule-tests?study=s3_entry_rules");
      const banner = await screen.findByTestId("rule-tests-rebase-s3_entry_rules");
      // The banner first renders from the list's preregistered copy ("loading…",
      // generic control text) until the detail resolves: wait for detail-derived
      // text before the synchronous assertions, or they race the re-render.
      await waitFor(() => expect(banner).toHaveTextContent("Arm A is now the no-caps control"));
      expect(banner).toHaveTextContent("Re-based");
      expect(banner).toHaveTextContent("Arm A is now the no-caps control");
      expect(banner).toHaveTextContent("excluded from the read");
      expect(screen.getByTestId("rule-tests-rebase-excluded-s3_entry_rules")).toHaveTextContent("7 legs excluded (pre-re-base)");
    });

    it("says the excluded count is unavailable when it is null, never 0", async () => {
      vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue({
        ...base,
        rebased_at: REBASED,
        starts_at: REBASED,
        excluded_before_start: null,
      });
      renderAt("/strategies/rule-tests?study=s3_entry_rules");
      const el = await screen.findByTestId("rule-tests-rebase-excluded-s3_entry_rules");
      // The element first renders "loading…" (the list already carries
      // rebased_at) until the detail resolves: wait for the text, not just
      // the element, or the assertion races the re-render under load.
      await waitFor(() => expect(el).toHaveTextContent("excluded count unavailable"));
      expect(el).not.toHaveTextContent(/\b0 excluded/);
    });

    it("has no banner without rebased_at", async () => {
      vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue({ ...base, rebased_at: null, starts_at: null });
      renderAt("/strategies/rule-tests?study=s3_entry_rules");
      await screen.findByTestId("rule-tests-pane-s3_entry_rules");
      await waitFor(() => expect(screen.queryByTestId("rule-tests-rebase-s3_entry_rules")).not.toBeInTheDocument());
    });

    it("reads loading, not unavailable, while the detail is in flight (list already carries rebased_at)", async () => {
      vi.spyOn(api, "getRuleStudyDetail").mockReturnValue(new Promise<RuleStudyDetailResponse>(() => {}));
      renderAt("/strategies/rule-tests?study=s3_entry_rules");
      const el = await screen.findByTestId("rule-tests-rebase-excluded-s3_entry_rules");
      expect(el).toHaveTextContent("loading…");
      expect(el).not.toHaveTextContent("unavailable");
      // Fallback banner from the list copy, with generic wording (the control is not known yet).
      expect(screen.getByTestId("rule-tests-rebase-s3_entry_rules")).toHaveTextContent("The study was re-based");
    });

    it("a non-entry study gets the generic re-base copy, not the S3 control wording", async () => {
      const s2 = MOCK_RULE_STUDY_DETAIL.s2_atr_stop;
      vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue({ ...s2, rebased_at: REBASED, starts_at: REBASED, excluded_before_start: 3 });
      renderAt("/strategies/rule-tests?study=s2_atr_stop");
      const banner = await screen.findByTestId("rule-tests-rebase-s2_atr_stop");
      expect(banner).toHaveTextContent("The study was re-based");
      expect(banner).toHaveTextContent("excluded from the read");
      expect(banner).not.toHaveTextContent("no-caps control");
    });

    it("the control row label comes from the control arm's entry rules, not from rebased_at", async () => {
      const mk = (rules: { max_new_entries_per_day: number | null; max_positions_per_sector: number | null; max_runup_20d: number | null }) => ({
        ...base,
        arms: base.arms.map((a) => ({ ...a, differs_by: null, entry_rules: a.is_control ? { ...(a.entry_rules ?? {}), ...rules } : a.entry_rules })),
      }) as RuleStudyDetailResponse;
      const spy = vi.spyOn(api, "getRuleStudyDetail");
      spy.mockResolvedValue(mk({ max_new_entries_per_day: null, max_positions_per_sector: null, max_runup_20d: null }));
      const { unmount } = renderAt("/strategies/rule-tests?study=s3_entry_rules");
      const row = await screen.findByTestId("rule-tests-arm-s3_entry_rules-A");
      await waitFor(() => expect(row).toHaveTextContent("no-caps control"));
      unmount();
      spy.mockResolvedValue(mk({ max_new_entries_per_day: 3, max_positions_per_sector: null, max_runup_20d: null }));
      renderAt("/strategies/rule-tests?study=s3_entry_rules");
      const row2 = await screen.findByTestId("rule-tests-arm-s3_entry_rules-A");
      await waitFor(() => expect(row2).toHaveTextContent("live entry rules"));
    });

    it("labels voided_rebase and voided_pre_fix_seed close reasons, raw code on hover", async () => {
      vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue({
        ...base,
        read_state: "frozen",
        per_arm_outcomes_visible: true,
        withheld_reason: null,
        arms: base.arms.length ? base.arms : [],
        entries: [
          {
            symbol: "ZZZ",
            entry_ts: "2026-11-24T15:07:00+00:00",
            arms_with_leg: ["A", "B"],
            counts: { open: 0, closed: 2, row_lost: 0 },
            per_arm: {
              A: { status: "closed", close_reason: "voided_rebase" },
              B: { status: "closed", close_reason: "voided_pre_fix_seed" },
            },
          },
        ],
      });
      renderAt("/strategies/rule-tests?study=s3_entry_rules&tab=entries");
      expect(await screen.findByText("(Voided (pre-re-base arm))")).toHaveAttribute("title", "voided_rebase");
      expect(screen.getByText("(Voided (pre-fix seed))")).toBeInTheDocument();
    });
  });
});

describe("RuleTests polling, S1 prefetch, unknown id, entries paging", () => {
  it("one poll tick reloads the studies, the promotions and the open study's detail, but not the S1 log", async () => {
    const studies = vi.spyOn(api, "getRuleStudies");
    const detail = vi.spyOn(api, "getRuleStudyDetail");
    const log = vi.spyOn(api, "getEntryDecisions");
    const promos = vi.spyOn(api, "getRuleStudyPromotions");
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=entries");
    await screen.findByTestId("rule-tests-entries");
    await waitFor(() => expect(promos).toHaveBeenCalledTimes(1));
    expect(detail).toHaveBeenCalledTimes(1);
    expect(log).toHaveBeenCalledTimes(1);
    act(() => polls.fns[polls.fns.length - 1]!());
    await waitFor(() => {
      expect(studies).toHaveBeenCalledTimes(2);
      expect(detail).toHaveBeenCalledTimes(2);
      expect(promos).toHaveBeenCalledTimes(2);
    });
    expect(log).toHaveBeenCalledTimes(1);
    // Content stayed mounted through the refetch.
    expect(screen.getByTestId("rule-tests-entries")).toBeInTheDocument();
  });

  it("a poll tick re-polls the S1 log while S1 is the open study", async () => {
    const log = vi.spyOn(api, "getEntryDecisions");
    renderAt("/strategies/rule-tests?study=s1");
    await screen.findByTestId("entry-decision-panel");
    expect(log).toHaveBeenCalledTimes(1);
    act(() => polls.fns[polls.fns.length - 1]!());
    await waitFor(() => expect(log).toHaveBeenCalledTimes(2));
  });

  it("S1 renders from the screen's one entry-decisions fetch (no second request)", async () => {
    const log = vi.spyOn(api, "getEntryDecisions");
    renderAt("/strategies/rule-tests?study=s1");
    expect(await screen.findByTestId("entry-decision-panel")).toBeInTheDocument();
    expect(await screen.findByTestId("entry-decision-gate")).toBeInTheDocument();
    expect(log).toHaveBeenCalledTimes(1);
  });

  it("an unknown ?study= id shows a notice and falls back to the first study", async () => {
    renderAt("/strategies/rule-tests?study=nope");
    expect(await screen.findByTestId("rule-tests-unknown-study")).toHaveTextContent("Study nope not found");
    expect(await screen.findByTestId("rule-tests-pane-s2_atr_stop")).toBeInTheDocument();
    expect(screen.getByTestId("rule-tests-rail-s2_atr_stop")).toHaveAttribute("aria-current", "true");
    expect(screen.queryByText("No rule studies are registered.")).not.toBeInTheDocument();
  });

  it("an empty study list says none are registered, with no not-found notice", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...MOCK_RULE_STUDIES.lab, studies: [] });
    renderAt("/strategies/rule-tests?study=nope");
    expect(await screen.findByText("No rule studies are registered.")).toBeInTheDocument();
    expect(screen.queryByTestId("rule-tests-unknown-study")).not.toBeInTheDocument();
  });

  it("entries tab: newest first, 50 at a time, with a Showing N of M caption", async () => {
    const user = userEvent.setup();
    const base = MOCK_RULE_STUDY_DETAIL.s2_atr_stop;
    const entries = Array.from({ length: 120 }, (_, i) => ({
      symbol: `T${String(i).padStart(3, "0")}`,
      entry_ts: new Date(Date.UTC(2026, 10, 1) + i * 3_600_000).toISOString(),
      arms_with_leg: ["A"],
      counts: { open: 1, closed: 0, row_lost: 0 },
    }));
    vi.spyOn(api, "getRuleStudyDetail").mockResolvedValue({ ...base, entries } as RuleStudyDetailResponse);
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=entries");
    const table = await screen.findByTestId("rule-tests-entries");
    const rows = () => within(table).getAllByRole("row").slice(1);
    expect(rows()).toHaveLength(50);
    expect(rows()[0]).toHaveTextContent("T119");
    expect(screen.getByTestId("rule-tests-entries-count")).toHaveTextContent("Showing 50 of 120");
    await user.click(screen.getByTestId("rule-tests-entries-more"));
    expect(rows()).toHaveLength(100);
    await user.click(screen.getByTestId("rule-tests-entries-more"));
    expect(rows()).toHaveLength(120);
    expect(screen.getByTestId("rule-tests-entries-count")).toHaveTextContent("Showing 120 of 120");
    expect(screen.queryByTestId("rule-tests-entries-more")).not.toBeInTheDocument();
  });

  it("newestFirst sorts an entry with no time last and does not mutate its input", () => {
    const rows = [
      { entry_ts: null as string | null, k: "none" },
      { entry_ts: "2026-11-01T00:00:00Z", k: "old" },
      { entry_ts: "2026-11-03T00:00:00Z", k: "new" },
    ];
    expect(newestFirst(rows).map((r) => r.k)).toEqual(["new", "old", "none"]);
    expect(rows[0]!.k).toBe("none");
  });

  it("overview falls back to the client pace estimate on a backend without sample_eta", async () => {
    const lab = MOCK_RULE_STUDIES.lab;
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...lab, studies: lab.studies.map((st) => ({ ...st, sample_eta: undefined })) });
    renderAt();
    expect(await screen.findByTestId("rule-tests-pace-s2_atr_stop")).toHaveTextContent(
      /About \d+ weeks? to the read point at the current pace .*hard stop at 26 weeks/
    );
    expect(screen.queryByTestId("rule-tests-eta-s2_atr_stop")).not.toBeInTheDocument();
  });

  it("sample ETA: S2 shows n, the registered planned n and a projected date per arm", async () => {
    renderAt();
    const table = await screen.findByTestId("rule-tests-eta-s2_atr_stop");
    // The old client pace line is replaced, not shown twice.
    expect(screen.queryByTestId("rule-tests-pace-s2_atr_stop")).not.toBeInTheDocument();
    const studyRow = within(table).getByTestId("rule-tests-eta-s2_atr_stop-study");
    expect(studyRow).toHaveTextContent("7");
    expect(studyRow).toHaveTextContent("100");
    expect(within(table).getByTestId("rule-tests-eta-s2_atr_stop-study-eta")).toHaveTextContent(/2027/);
    for (const arm of ["A", "B", "C"]) {
      expect(within(table).getByTestId(`rule-tests-eta-s2_atr_stop-${arm}`)).toBeInTheDocument();
    }
    expect(within(table).getByTestId("rule-tests-eta-s2_atr_stop-A")).toHaveTextContent("A (control)");
    expect(table).toHaveTextContent("planned_entries");
  });

  it("sample ETA: S3 with too few sessions shows unavailable with the reason, never a date", async () => {
    renderAt("/strategies/rule-tests?study=s3_entry_rules");
    const table = await screen.findByTestId("rule-tests-eta-s3_entry_rules");
    const eta = within(table).getByTestId("rule-tests-eta-s3_entry_rules-study-eta");
    expect(eta).toHaveTextContent(/^unavailable: too few sessions to project a date: 1 in the last 1 day, fewer than 5/);
    expect(eta).not.toHaveTextContent(/20\d\d/);
    expect(within(table).getByTestId("rule-tests-eta-s3_entry_rules-B-eta")).toHaveTextContent(
      "unavailable: no per-arm planned n"
    );
    // Arm H has no legs row: its n is unavailable, not 0.
    expect(within(table).getByTestId("rule-tests-eta-s3_entry_rules-H")).toHaveTextContent("unavailable");
  });

  it("S1 reads Retired in the rail and its pane, with no projected date", async () => {
    renderAt("/strategies/rule-tests?study=s1");
    expect(await screen.findByTestId("entry-decision-gate-retired")).toBeInTheDocument();
    expect(screen.getByTestId("rule-tests-rail-s1")).toHaveTextContent("Retired");
    expect(screen.getByTestId("rule-tests-s1")).toHaveTextContent("It is retired: no comparison will be read.");
    expect(screen.queryByTestId("rule-tests-eta-s1")).not.toBeInTheDocument();
  });

  it("sample ETA: S1 shows the skipped group unavailable (too few rows) and the taken group's date", async () => {
    vi.spyOn(api, "getEntryDecisions").mockResolvedValue({
      ...MOCK_ENTRY_DECISIONS.withheld,
      registered_studies: MOCK_ENTRY_DECISIONS.gate_met.registered_studies,
    });
    renderAt("/strategies/rule-tests?study=s1");
    const table = await screen.findByTestId("rule-tests-eta-s1");
    expect(within(table).getByTestId("rule-tests-eta-s1-skipped-eta")).toHaveTextContent(/^unavailable: too few thinned rows/);
    expect(within(table).getByTestId("rule-tests-eta-s1-taken-eta")).toHaveTextContent(/2026/);
    expect(within(table).getByTestId("rule-tests-eta-s1-skipped")).toHaveTextContent("6 of 40");
  });

  it("sample ETA never renders an effect estimate before the planned n", async () => {
    renderAt();
    const table = await screen.findByTestId("rule-tests-eta-s2_atr_stop");
    const text = table.textContent ?? "";
    // Only the disclaimer may name these; no number is labelled as one.
    const stripped = text.replace(/No effect estimate, p-value or arm comparison is shown before the planned n/, "");
    expect(stripped).not.toMatch(/effect|p-value|verdict|lower bound|mean|difference|ADOPT|KEEP/i);
  });
});

describe("RuleTests guard-blocked disclosure (backlog F3)", () => {
  it("S2 shows guard-blocked legs per arm: control as legs, treatment as legs (cohort pairs)", async () => {
    renderAt();
    expect(await screen.findByTestId("rule-tests-guard-s2_atr_stop-A")).toHaveTextContent(/^0$/);
    expect(screen.getByTestId("rule-tests-guard-s2_atr_stop-B")).toHaveTextContent(/^0 \(0\)$/);
    expect(screen.getByTestId("rule-tests-guard-s2_atr_stop-C")).toHaveTextContent(/^1 \(1\)$/);
    expect(screen.getByTestId("rule-tests-arms-s2_atr_stop")).toHaveTextContent("Guard-blocked");
  });

  it("an entry study (S3) has no guard-blocked column", async () => {
    renderAt("/strategies/rule-tests?study=s3_entry_rules");
    const table = await screen.findByTestId("rule-tests-arms-s3_entry_rules");
    expect(table).not.toHaveTextContent("Guard-blocked");
    expect(screen.queryByTestId("rule-tests-guard-s3_entry_rules-A")).not.toBeInTheDocument();
  });

  it("unreadable legs show unavailable, never 0", async () => {
    const lab = MOCK_RULE_STUDIES.lab;
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({
      ...lab,
      studies: lab.studies.map((st) =>
        st.study_id === "s2_atr_stop" && st.progress ? { ...st, progress: { ...st.progress, guard_blocked_per_arm: null } } : st
      ),
    });
    renderAt();
    const cell = await screen.findByTestId("rule-tests-guard-s2_atr_stop-C");
    expect(cell).toHaveTextContent(/unavailable/);
    expect(cell).not.toHaveTextContent(/^0/);
  });

  it("an older backend without the field shows no column", async () => {
    const lab = MOCK_RULE_STUDIES.lab;
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({
      ...lab,
      studies: lab.studies.map((st) => {
        if (!st.progress) return st;
        const { guard_blocked_per_arm: _drop, ...rest } = st.progress;
        return { ...st, progress: rest };
      }),
    });
    renderAt();
    const table = await screen.findByTestId("rule-tests-arms-s2_atr_stop");
    expect(table).not.toHaveTextContent("Guard-blocked");
  });
});

describe("estimatePace", () => {
  const exit = (MOCK_RULE_STUDIES.lab.studies as RuleStudy[]).find((s) => s.study_id === "s2_atr_stop") as ReadableStudy;
  const entry = (MOCK_RULE_STUDIES.lab.studies as RuleStudy[]).find((s) => s.study_id === "s3_entry_rules") as ReadableStudy;
  const withProgress = (s: ReadableStudy, progress: Partial<ReadableStudy["progress"]>, pre: Partial<ReadableStudy["preregistered"]> = {}): ReadableStudy => ({
    ...s,
    progress: { ...s.progress, ...progress },
    preregistered: { ...s.preregistered, ...pre },
  });

  it("exit study: planned entries over the entries-per-week pace, minus time already elapsed", () => {
    // 10 entries in 2 weeks -> 5/week -> 100 planned takes 20 weeks, 18 more.
    const e = estimatePace(withProgress(exit, { entries: 10, weeks_elapsed: 2 }, { planned_entries: 100, hard_stop_weeks: 26 }));
    expect(e).toMatchObject({ kind: "weeks", weeks: 18, capped: false, hardStopWeeks: 26, unit: "entries" });
  });

  it("a re-based study measures pace from rebased_at and the hard stop from the study start", () => {
    // 10 post-re-base entries in 1 week since the re-base -> 10/week -> 100 takes 10 weeks, 9 more.
    // The hard stop counts from start_date (weeks_elapsed 5): 21 weeks left, so it does not bind.
    const now = Date.parse("2026-11-27T00:00:00Z");
    const e = estimatePace(
      withProgress(exit, { entries: 10, weeks_elapsed: 5 }, { planned_entries: 100, hard_stop_weeks: 26, rebased_at: "2026-11-20T00:00:00Z" }),
      now
    );
    expect(e).toMatchObject({ kind: "weeks", weeks: 9, capped: false, hardStopWeeks: 26 });
  });

  it("is unavailable when rebased_at is unreadable", () => {
    const e = estimatePace(
      withProgress(exit, { entries: 10, weeks_elapsed: 5 }, { planned_entries: 100, hard_stop_weeks: 26, rebased_at: "not a time" })
    );
    expect(e).toEqual({ kind: "unavailable", reason: "re-base time unreadable" });
  });

  it("is capped by the hard stop when the pace would run past it", () => {
    // 1 entry in 5 weeks -> 500 weeks to 100; only 21 weeks remain before a 26-week hard stop.
    const e = estimatePace(withProgress(exit, { entries: 1, weeks_elapsed: 5 }, { planned_entries: 100, hard_stop_weeks: 26 }));
    expect(e).toMatchObject({ kind: "weeks", weeks: 21, capped: true });
  });

  it("entry study uses sessions against planned sessions", () => {
    // 5 sessions in 1 week, 60 planned -> 12 weeks, 11 more.
    const e = estimatePace(withProgress(entry, { sessions: 5, weeks_elapsed: 1 }, { planned_days: 60, hard_stop_weeks: 26, rebased_at: null }));
    expect(e).toMatchObject({ kind: "weeks", weeks: 11, capped: false, unit: "sessions" });
  });

  it("says the planned count is reached instead of an estimate", () => {
    expect(estimatePace(withProgress(exit, { entries: 100, weeks_elapsed: 4 }, { planned_entries: 100 }))).toEqual({ kind: "reached", unit: "entries" });
  });

  it.each([
    ["zero elapsed time", { entries: 3, weeks_elapsed: 0 }, {}, /no elapsed time/],
    ["null elapsed time", { entries: 3, weeks_elapsed: null }, {}, /no elapsed time/],
    ["no entries yet", { entries: 0, weeks_elapsed: 2 }, {}, /no entries yet/],
    ["entries not reported", { entries: null, weeks_elapsed: 2 }, {}, /entries observed not reported/],
    ["planned count missing", { entries: 3, weeks_elapsed: 2 }, { planned_entries: undefined }, /planned entries not registered/],
    ["NaN elapsed time", { entries: 3, weeks_elapsed: Number.NaN }, {}, /no elapsed time/],
  ])("unavailable with a reason: %s", (_n, progress, pre, reason) => {
    const e = estimatePace(withProgress(exit, progress as never, pre as never));
    expect(e.kind).toBe("unavailable");
    expect((e as { reason: string }).reason).toMatch(reason);
  });
});

describe("RuleTests queue", () => {
  it("shows who holds the slots and the queued studies in order, in plain English (default mock)", async () => {
    renderAt();
    const q = await screen.findByTestId("rule-study-queue");
    expect(within(q).getByTestId("rule-study-slots")).toHaveTextContent("Slots: 2 of 5 held");
    expect(within(q).getByTestId("slot-holder-s2_atr_stop")).toHaveTextContent("Collecting: its read is not frozen yet");
    const rows = within(q).getAllByTestId(/^queue-row-/);
    expect(rows.map((r) => r.getAttribute("data-testid"))).toEqual([
      "queue-row-s4_extended_hours_entries", "queue-row-s6_sizing", "queue-row-s5_exit_rules",
    ]);
    const s4 = within(q).getByTestId("queue-row-s4_extended_hours_entries");
    // Cap 5 (2026-11-30): three slots are free and S4, S6, S5 are all built, so each is due.
    expect(s4).not.toHaveTextContent("Its collection code is not built yet");
    expect(s4).toHaveTextContent("Due: the next daily run activates it");
    expect(s4).not.toHaveTextContent("Waiting for a free slot");
    expect(s4).toHaveTextContent("Not activated");
    expect(within(q).getByTestId("queue-row-s6_sizing")).toHaveTextContent("Due: the next daily run activates it");
    expect(within(q).getByTestId("queue-row-s5_exit_rules")).toHaveTextContent("Due: the next daily run activates it");
    expect(within(q).getByTestId("queue-row-s5_exit_rules")).not.toHaveTextContent("Waits for");
    // raw codes are not shown as such
    expect(q).not.toHaveTextContent("collection_not_built");
  });

  it("shows an activation record: when, collection start and controls in force", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...MOCK_RULE_STUDIES.lab, ...pickQueue("activated") });
    renderAt();
    const act = await screen.findByTestId("queue-activation-s4_extended_hours_entries");
    expect(act).toHaveTextContent("Collection starts");
    expect(act).toHaveTextContent("PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5");
    expect(screen.getByTestId("queue-state-s4_extended_hours_entries")).toHaveTextContent("Active");
  });

  it("a head waiting for another study to settle says which and why", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...MOCK_RULE_STUDIES.lab, ...pickQueue("waiting_for") });
    renderAt();
    const s5 = await screen.findByTestId("queue-row-s5_exit_rules");
    expect(s5).toHaveTextContent("Waiting for s2_atr_stop to settle");
    expect(s5).toHaveTextContent("its promotion is still pending");
  });

  it("S5 held while the live multiple is unusable says so in plain English", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...MOCK_RULE_STUDIES.lab, ...pickQueue("control_unavailable") });
    renderAt();
    const s5 = await screen.findByTestId("queue-row-s5_exit_rules");
    expect(s5).toHaveTextContent("Held: the live setting it would take at activation is unusable (PAPER_PIPELINE_ATR_STOP_MULTIPLE=0.0)");
    expect(s5).toHaveTextContent("any usable value is taken");
    expect(screen.getByTestId("rule-study-slots")).toHaveTextContent("Slots: 0 of 5 held");
  });

  it("an unreadable activation record is shown as holding a slot", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...MOCK_RULE_STUDIES.lab, ...pickQueue("unreadable") });
    renderAt();
    expect(await screen.findByTestId("queue-state-s4_extended_hours_entries")).toHaveTextContent(
      "Activation record unreadable: it holds a slot"
    );
    expect(screen.getByTestId("slot-holder-s4_extended_hours_entries")).toHaveTextContent("JSONDecodeError");
  });

  it("an unreadable queue is said so, never shown as an empty queue", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue({ ...MOCK_RULE_STUDIES.lab, ...pickQueue("unavailable") });
    renderAt();
    expect(await screen.findByTestId("rule-study-queue-unavailable")).toHaveTextContent("Permission denied");
    expect(screen.queryByTestId("rule-study-queue-table")).not.toBeInTheDocument();
  });

  it("an older backend with no queue keys shows no queue section", async () => {
    const { queue: _q, slots: _s, queue_error: _e, ...old } = MOCK_RULE_STUDIES.lab;
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(old);
    renderAt();
    await screen.findByTestId("rule-tests-rail");
    expect(screen.queryByTestId("rule-study-queue")).not.toBeInTheDocument();
  });

  it("labels reason codes and holders", () => {
    expect(queueReasonLabel("waiting_for:s2_atr_stop")).toBe(
      "Waiting for s2_atr_stop to settle (its read frozen and its adoption decided)"
    );
    expect(queueReasonLabel("something_new")).toBe("something_new");
    expect(holderWhyLabel({ study_id: "x", why: "collecting (read_stale (arms changed))" })).toBe(
      "Collecting: its frozen read is stale"
    );
    expect(holderWhyLabel({ study_id: "x", why: "activation_orphan: no definition" })).toMatch(/^Activation record without/);
  });
});

describe("Arms tab per study kind", () => {
  const headers = (testId: string) =>
    within(screen.getByTestId(testId)).getAllByRole("columnheader").map((h) => h.textContent);

  it("exit (S2): each arm's ATR multiple", () => {
    render(<ArmsTab kind="exit" studyId="s2_atr_stop" detail={MOCK_RULE_STUDY_DETAIL.s2_atr_stop} />);
    expect(headers("rule-tests-armdefs-s2_atr_stop")).toEqual(["Arm", "ATR stop", "The one difference"]);
    expect(screen.getByTestId("rule-tests-armvalue-s2_atr_stop-B")).toHaveTextContent("2×");
    expect(screen.getByTestId("rule-tests-armdef-s2_atr_stop-C")).toHaveTextContent("ATR stop 3.5× (control 2.5×)");
  });

  it("entry (S3): the entry-rule columns, no ATR column", () => {
    render(<ArmsTab kind="entry" studyId="s3_entry_rules" detail={MOCK_RULE_STUDY_DETAIL.s3_entry_rules} />);
    const head = headers("rule-tests-armdefs-s3_entry_rules");
    expect(head).toContain("Daily cap");
    expect(head).not.toContain("ATR stop");
  });

  it("deferral (S4): what each arm does, never an ATR multiple", () => {
    render(<ArmsTab kind="deferral" studyId="s4" detail={MOCK_RULE_STUDY_DETAIL.s4_extended_hours_entries} />);
    expect(headers("rule-tests-armdefs-s4")).toEqual(["Arm", "Entry", "The one difference"]);
    expect(screen.getByTestId("rule-tests-armvalue-s4-A")).toHaveTextContent("enter at the extended-hours fill");
    expect(screen.getByTestId("rule-tests-armvalue-s4-B")).toHaveTextContent("defer to the regular session");
    const table = screen.getByTestId("rule-tests-armdefs-s4");
    expect(table).not.toHaveTextContent(/ATR stop|×/);
  });

  it("sizing (S6): Kelly weight vs the flat paper probe", () => {
    render(<ArmsTab kind="sizing" studyId="s6" detail={MOCK_RULE_STUDY_DETAIL.s6_sizing} />);
    expect(headers("rule-tests-armdefs-s6")).toEqual(["Arm", "Weight", "The one difference"]);
    expect(screen.getByTestId("rule-tests-armvalue-s6-A")).toHaveTextContent("Kelly weight");
    expect(screen.getByTestId("rule-tests-armvalue-s6-B")).toHaveTextContent("flat paper probe");
    expect(screen.getByTestId("rule-tests-armdef-s6-B")).toHaveTextContent("flat paper probe (control: Kelly weight)");
    expect(screen.getByTestId("rule-tests-armdefs-s6")).not.toHaveTextContent(/ATR stop|×/);
  });

  it("a labelled kind with no label says unavailable, never a guessed rule", () => {
    const bare: RuleStudyDetailResponse = {
      ...MOCK_RULE_STUDY_DETAIL.s4_extended_hours_entries,
      arms: MOCK_RULE_STUDY_DETAIL.s4_extended_hours_entries.arms.map((a) => ({ ...a, label: null, differs_by: null })),
    };
    render(<ArmsTab kind="deferral" studyId="s4" detail={bare} />);
    expect(screen.getByTestId("rule-tests-armvalue-s4-B")).toHaveTextContent("unavailable: no arm label in the registry");
  });

  it("no definition (an older registry): the reason, never invented arms", () => {
    render(<ArmsTab kind="unknown" studyId="s5" detail={MOCK_RULE_STUDY_DETAIL_NO_DEFINITION} />);
    expect(screen.getByTestId("rule-tests-armdefs-empty-s5")).toHaveTextContent("collection_not_built");
  });

  it("exit rules (S5) queued: the rule per arm and what the multiple will be, never a fixed value", () => {
    render(<ArmsTab kind="exit_rules" studyId="s5" detail={MOCK_RULE_STUDY_DETAIL.s5_exit_rules} />);
    expect(headers("rule-tests-armdefs-s5")).toEqual(["Arm", "Exit rule", "ATR stop multiple", "The one difference"]);
    expect(screen.getByTestId("rule-tests-armvalue-s5-C")).toHaveTextContent("fixed ATR stop + 20-session time stop");
    expect(screen.getByTestId("rule-tests-armmultiple-s5-A")).toHaveTextContent(
      "the live PAPER_PIPELINE_ATR_STOP_MULTIPLE at activation (now 2.5)"
    );
    expect(screen.getByTestId("rule-tests-armdef-s5-B")).toHaveTextContent("fixed ATR stop + trailing stop (control: fixed ATR stop)");
    expect(screen.getByTestId("rule-tests-armdefs-s5")).not.toHaveTextContent("2.5×");
  });
});

/** The S2 + S4 (activated) mock, with S4's activated detail. */
function activeS4() {
  vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.lab_s4_active);
  vi.spyOn(api, "getRuleStudyDetail").mockImplementation(async (id: string) => MOCK_RULE_STUDY_DETAIL[id]);
}

describe("activated S4 and queued studies", () => {
  it("activated S4: the arms tab labels come from the detail", async () => {
    activeS4();
    renderAt("/strategies/rule-tests?study=s4_extended_hours_entries&tab=arms");
    expect(await screen.findByTestId("rule-tests-armvalue-s4_extended_hours_entries-B")).toHaveTextContent(
      "defer to the regular session"
    );
    expect(screen.getByTestId("rule-tests-armdefs-s4_extended_hours_entries")).not.toHaveTextContent(/ATR stop|×/);
  });

  it("activated S4 before the read: the entries tab withholds which arms have a leg and the counts", async () => {
    activeS4();
    renderAt("/strategies/rule-tests?study=s4_extended_hours_entries&tab=entries");
    const table = await screen.findByTestId("rule-tests-entries");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["Symbol", "Entered"]);
    expect(screen.getByTestId("rule-tests-entries-withheld")).toHaveTextContent("cancelled at the open");
    expect(table).not.toHaveTextContent(/withheld|closed|open \d/);
  });

  it("a queued study opens read-only: not collecting, its queue reasons and registered arms, no entries", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.lab_s4_active);
    renderAt("/strategies/rule-tests?study=s6_sizing");
    const pane = await screen.findByTestId("rule-tests-queued-s6_sizing");
    expect(screen.queryByTestId("rule-tests-unknown-study")).not.toBeInTheDocument();
    expect(within(pane).getByTestId("rule-tests-queued-state-s6_sizing")).toHaveTextContent("Not collecting · Due: the next daily run activates it");
    expect(await within(pane).findByTestId("rule-tests-not-collecting-s6_sizing")).toHaveTextContent("not collecting");
    expect(within(pane).getByTestId("rule-tests-armvalue-s6_sizing-B")).toHaveTextContent("flat paper probe");
    expect(within(pane).queryByTestId("rule-tests-entries")).not.toBeInTheDocument();
    expect(within(pane).queryByRole("tab")).not.toBeInTheDocument();
  });

  it("the queue panel's button opens a queued study", async () => {
    const user = userEvent.setup();
    vi.spyOn(api, "getRuleStudyDetail").mockImplementation(async (id: string) =>
      id === "s4_extended_hours_entries" ? MOCK_RULE_STUDY_DETAIL_S4_QUEUED : MOCK_RULE_STUDY_DETAIL[id]
    );
    renderAt();
    await user.click(await screen.findByTestId("queue-open-s4_extended_hours_entries"));
    const pane = await screen.findByTestId("rule-tests-queued-s4_extended_hours_entries");
    expect(await within(pane).findByTestId("rule-tests-armvalue-s4_extended_hours_entries-A")).toHaveTextContent(
      "enter at the extended-hours fill"
    );
    expect(screen.queryByTestId("rule-tests-pane-s2_atr_stop")).not.toBeInTheDocument();
  });

  it("an id that is neither a card nor in the queue is still unknown", async () => {
    renderAt("/strategies/rule-tests?study=s9_nope");
    expect(await screen.findByTestId("rule-tests-unknown-study")).toHaveTextContent("s9_nope");
  });
});

function pickQueue(k: keyof typeof MOCK_RULE_STUDY_QUEUES) {
  const { queue, slots, queue_error } = MOCK_RULE_STUDY_QUEUES[k] as {
    queue?: unknown; slots?: unknown; queue_error?: unknown;
  };
  return { queue, slots, queue_error } as Pick<typeof MOCK_RULE_STUDIES.lab, "queue" | "slots" | "queue_error">;
}
