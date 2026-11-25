import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, within, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { RuleTests } from "./RuleTests";
import { api } from "../api/client";
import { MOCK_RULE_STUDIES, MOCK_RULE_STUDY_DETAIL, MOCK_RULE_STUDY_PROMOTIONS } from "../api/mock";
import type { RuleStudyDetailResponse } from "../api/types";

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

  it("entries tab before the read: counts per entry and the withheld notice, never per-arm status", async () => {
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=entries");
    const table = await screen.findByTestId("rule-tests-entries");
    expect(screen.getByTestId("rule-tests-entries-withheld")).toHaveTextContent("no peeking");
    const head = within(table).getAllByRole("columnheader").map((h) => h.textContent);
    expect(head).toEqual(["Symbol", "Entered", "Arms with a leg", "Open", "Closed", "Lost"]);
    // A null entry time is "unavailable", not a made-up date.
    expect(within(table).getByText("WMT").closest("tr")).toHaveTextContent("unavailable");
  });

  it("entries tab after the read: per-arm status columns", async () => {
    const frozen: RuleStudyDetailResponse = {
      ...MOCK_RULE_STUDY_DETAIL.s2_atr_stop,
      read_state: "frozen",
      per_arm_outcomes_visible: true,
      withheld_reason: null,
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
  });

  it("results tab shows the frozen verdicts once frozen", async () => {
    vi.spyOn(api, "getRuleStudies").mockResolvedValue(MOCK_RULE_STUDIES.frozen);
    renderAt("/strategies/rule-tests?study=s2_atr_stop&tab=results");
    expect(await screen.findByTestId("rule-study-verdicts-s2_atr_stop")).toBeInTheDocument();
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
      expect(el).toHaveTextContent("excluded count unavailable");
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
