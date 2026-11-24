import { describe, it, expect, vi, afterEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { RuleStudiesPanel } from "./RuleStudiesPanel";
import { api } from "../api/client";
import { MOCK_RULE_STUDIES } from "../api/mock";
import type { RuleStudiesResponse } from "../api/types";

function renderPanel(payload?: RuleStudiesResponse) {
  if (payload) vi.spyOn(api, "getRuleStudies").mockResolvedValue(payload);
  return render(
    <MemoryRouter>
      <RuleStudiesPanel />
    </MemoryRouter>
  );
}

const ID = "s2_atr_stop";

afterEach(() => vi.restoreAllMocks());

describe("RuleStudiesPanel", () => {
  it("collecting (the mock default): progress from the payload, agreement unavailable with its reason, no results", async () => {
    renderPanel();
    const card = await screen.findByTestId(`rule-study-${ID}`);
    expect(within(card).getByTestId(`rule-study-state-${ID}`)).toHaveTextContent("Collecting");
    expect(within(card).getByText("7 of 100 planned")).toBeInTheDocument();
    expect(within(card).getByText("1 of 25 needed")).toBeInTheDocument(); // arm B
    expect(within(card).getByText("0 of 25 needed")).toBeInTheDocument(); // arm C: a real measured 0
    expect(within(card).getByText("0.4 of 26 weeks (hard stop)")).toBeInTheDocument();
    expect(within(card).getByTestId(`rule-study-agreement-${ID}`)).toHaveTextContent(
      "unavailable: 2 comparable closes < 10 needed"
    );
    expect(within(card).getByTestId(`rule-study-rowlost-${ID}`)).toHaveTextContent("A 0.0%, B 0.0%, C 0.0%");
    expect(within(card).getByTestId(`rule-study-noresults-${ID}`)).toHaveTextContent("No results until the read is frozen.");
    expect(within(card).queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
    expect(within(card).queryByTestId(`rule-study-pause-${ID}`)).not.toBeInTheDocument();
  });

  it("paused: banner shows live 3 vs arm A 2.5, the no-new-legs wording and the controls link", async () => {
    renderPanel(MOCK_RULE_STUDIES.paused);
    const banner = await screen.findByTestId(`rule-study-pause-${ID}`);
    expect(banner).toHaveTextContent("Live PAPER_PIPELINE_ATR_STOP_MULTIPLE is 3 but arm A is 2.5.");
    expect(banner).toHaveTextContent("No new legs open; existing legs run to exit.");
    const link = within(banner).getByRole("link");
    expect(link).toHaveAttribute("href", "/paper-broker#trade-quality-controls");
  });

  it("paused with an unreadable live setting fails closed with its own wording, never a 0", async () => {
    renderPanel(MOCK_RULE_STUDIES.paused_unreadable);
    const banner = await screen.findByTestId(`rule-study-pause-${ID}`);
    expect(banner).toHaveTextContent("live setting unreadable — paused (fails closed)");
    expect(banner).toHaveTextContent("No new legs open; existing legs run to exit.");
    expect(banner).not.toHaveTextContent("is 0");
    expect(within(banner).getByRole("link")).toHaveAttribute("href", "/paper-broker#trade-quality-controls");
    // The pre-registered table shows the live value as unavailable too.
    const prereg = screen.getByTestId(`rule-study-prereg-${ID}`);
    expect(within(prereg).getByText("Live control value").nextSibling).toHaveTextContent("unavailable");
  });

  it("read point reached but unfrozen: shows the detail and NO results", async () => {
    renderPanel(MOCK_RULE_STUDIES.read_point_reached_unfrozen);
    const card = await screen.findByTestId(`rule-study-${ID}`);
    expect(within(card).getByTestId(`rule-study-state-${ID}`)).toHaveTextContent("Read point reached, not frozen");
    const none = within(card).getByTestId(`rule-study-noresults-${ID}`);
    expect(none).toHaveTextContent("the daily report freezes it");
    expect(none).toHaveTextContent("No results until the read is frozen.");
    expect(within(card).getByText("94.0% of 50 comparable closes, needs 90%")).toBeInTheDocument();
    expect(within(card).queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
    expect(within(card).queryByTestId(`rule-study-recommended-${ID}`)).not.toBeInTheDocument();
  });

  it("frozen: verdict table with ADOPT and KEEP, the null bound as unavailable with its note, and the recommendation", async () => {
    renderPanel(MOCK_RULE_STUDIES.frozen);
    const table = await screen.findByTestId(`rule-study-verdicts-${ID}`);
    const b = within(table).getByTestId("rule-study-arm-B");
    expect(within(b).getByText("ADOPT")).toBeInTheDocument();
    expect(within(b).getByText("+0.42%")).toBeInTheDocument(); // mean d (fraction -> pct)
    expect(within(b).getByText("+0.11% (97.5%)")).toBeInTheDocument(); // lower bound at its level
    expect(within(b).getByText("31 / 98")).toBeInTheDocument();
    const c = within(table).getByTestId("rule-study-arm-C");
    expect(within(c).getByText("KEEP")).toBeInTheDocument();
    expect(within(c).getByText("unavailable")).toBeInTheDocument(); // lower_bound null
    expect(within(c).getByText("degenerate spread across week clusters: lower bound unavailable")).toBeInTheDocument();
    expect(within(c).queryByText("0.00%")).not.toBeInTheDocument();
    expect(screen.getByTestId(`rule-study-recommended-${ID}`)).toHaveTextContent(
      "Recommended arm: B (2). The operator decides."
    );
    expect(screen.queryByTestId(`rule-study-noresults-${ID}`)).not.toBeInTheDocument();
  });

  it("frozen with no recommendation: 'keep the control value' only when every arm was measured", async () => {
    const base = MOCK_RULE_STUDIES.frozen.studies[0];
    const fr = base.frozen_read!;
    const withVerdicts = (b: "KEEP" | "UNDERPOWERED", c: "KEEP" | "SHADOW_INVALID") => ({
      ...MOCK_RULE_STUDIES.frozen,
      studies: [{
        ...base,
        frozen_read: {
          ...fr,
          recommended_arm: null,
          results: { B: { ...fr.results!.B, verdict: b }, C: { ...fr.results!.C, verdict: c } },
        },
      }],
    });
    const { unmount } = renderPanel(withVerdicts("KEEP", "KEEP"));
    expect(await screen.findByTestId(`rule-study-recommended-${ID}`)).toHaveTextContent(
      "No arm is recommended: keep the control value (arm A = 2.5)."
    );
    unmount();
    vi.restoreAllMocks();
    renderPanel(withVerdicts("UNDERPOWERED", "SHADOW_INVALID"));
    const rec = await screen.findByTestId(`rule-study-recommended-${ID}`);
    expect(rec).toHaveTextContent("the read did not measure every arm");
    expect(rec).not.toHaveTextContent("keep the control value");
  });

  it("frozen with an unreadable legs store: the meters' reason is not the frozen-read detail", async () => {
    const base = MOCK_RULE_STUDIES.frozen.studies[0];
    renderPanel({
      ...MOCK_RULE_STUDIES.frozen,
      studies: [{ ...base, progress: { ...MOCK_RULE_STUDIES.data_unavailable.studies[0].progress! } }],
    });
    const progress = await screen.findByTestId(`rule-study-progress-${ID}`);
    expect(progress).not.toHaveTextContent("frozen read of");
    expect(within(progress).getAllByText(/unavailable: progress unreadable/).length).toBeGreaterThanOrEqual(1);
  });

  it("data_unavailable: progress is unavailable with the reason, never 0, and no results", async () => {
    renderPanel(MOCK_RULE_STUDIES.data_unavailable);
    const card = await screen.findByTestId(`rule-study-${ID}`);
    expect(within(card).getByTestId(`rule-study-state-${ID}`)).toHaveTextContent("Data unavailable");
    const progress = within(card).getByTestId(`rule-study-progress-${ID}`);
    expect(within(progress).getAllByText(/unavailable: shadow legs unreadable/).length).toBeGreaterThanOrEqual(3);
    expect(within(progress).queryByText(/\b0 of\b/)).not.toBeInTheDocument();
    // only the date-derived weeks bar survives unreadable legs (the backend still knows the date)
    const bars = within(progress).queryAllByRole("progressbar");
    expect(bars).toHaveLength(1);
    expect(bars[0]).toHaveAttribute("aria-label", "Weeks elapsed");
    expect(within(card).getByTestId(`rule-study-rowlost-${ID}`)).toHaveTextContent("unavailable");
    expect(within(card).queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
    expect(within(card).getByTestId(`rule-study-noresults-${ID}`)).toHaveTextContent("No results until the read is frozen.");
  });

  it("paused with the backend's real reason string: the banner is built from the values, not the raw string", async () => {
    renderPanel(MOCK_RULE_STUDIES.paused);
    const banner = await screen.findByTestId(`rule-study-pause-${ID}`);
    expect(banner).not.toHaveTextContent("control_setting_changed:");
    expect(banner).toHaveTextContent("Live PAPER_PIPELINE_ATR_STOP_MULTIPLE is 3 but arm A is 2.5.");
  });

  it("read_pending: shows why the read can't be frozen yet, and NO results", async () => {
    renderPanel(MOCK_RULE_STUDIES.read_pending);
    const card = await screen.findByTestId(`rule-study-${ID}`);
    expect(within(card).getByTestId(`rule-study-state-${ID}`)).toHaveTextContent("Read pending");
    expect(within(card).getByTestId(`rule-study-noresults-${ID}`)).toHaveTextContent("cannot be frozen yet");
    expect(within(card).getByText("86.0% of 50 comparable closes, needs 90%")).toBeInTheDocument();
    expect(within(card).queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
  });

  it("frozen_unreadable: says the file is unreadable and shows no verdicts", async () => {
    renderPanel(MOCK_RULE_STUDIES.frozen_unreadable);
    const card = await screen.findByTestId(`rule-study-${ID}`);
    expect(within(card).getByTestId(`rule-study-noresults-${ID}`)).toHaveTextContent("frozen read unreadable");
    expect(within(card).queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
    expect(within(card).queryByTestId(`rule-study-recommended-${ID}`)).not.toBeInTheDocument();
  });

  it("only the real closes unreadable: leg progress stays real, agreement is unavailable (never 0 of 0)", async () => {
    renderPanel(MOCK_RULE_STUDIES.closes_unavailable);
    const card = await screen.findByTestId(`rule-study-${ID}`);
    expect(within(card).getByTestId(`rule-study-state-${ID}`)).toHaveTextContent("Data unavailable");
    expect(within(card).getByText("7 of 100 planned")).toBeInTheDocument();
    const ag = within(card).getByTestId(`rule-study-agreement-${ID}`);
    expect(ag).toHaveTextContent("unavailable: real main_pipeline closes unreadable");
    expect(ag).not.toHaveTextContent("0 comparable");
    expect(within(card).queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
  });

  it("the verdict table appears only when read_state is frozen", async () => {
    const states = ["collecting", "paused", "paused_unreadable", "read_point_reached_unfrozen", "data_unavailable"] as const;
    for (const k of states) {
      vi.restoreAllMocks();
      const { unmount } = renderPanel(MOCK_RULE_STUDIES[k]);
      await screen.findByTestId(`rule-study-${ID}`);
      expect(screen.queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
      unmount();
    }
    vi.restoreAllMocks();
    renderPanel(MOCK_RULE_STUDIES.frozen);
    expect(await screen.findByTestId(`rule-study-verdicts-${ID}`)).toBeInTheDocument();
  });

  it("a frozen read whose results are missing says so instead of rendering an empty table", async () => {
    const base = MOCK_RULE_STUDIES.frozen.studies[0];
    renderPanel({
      ...MOCK_RULE_STUDIES.frozen,
      studies: [{ ...base, frozen_read: { ...base.frozen_read!, results: null, recommended_arm: null } }],
    });
    expect(await screen.findByText("The frozen read carries no per-arm results.")).toBeInTheDocument();
    expect(screen.queryByTestId(`rule-study-verdicts-${ID}`)).not.toBeInTheDocument();
    expect(screen.getByTestId(`rule-study-recommended-${ID}`)).toHaveTextContent("The operator decides.");
  });

  it("pre-registered parameters are a collapsed, labelled, read-only table fed by the payload", async () => {
    renderPanel(MOCK_RULE_STUDIES.collecting);
    const prereg = await screen.findByTestId(`rule-study-prereg-${ID}`);
    expect(prereg.tagName).toBe("DETAILS");
    expect(prereg).not.toHaveAttribute("open");
    expect(within(prereg).getByText("Pre-registered parameters (read-only)")).toBeInTheDocument();
    expect(
      within(prereg).getByText("Pre-registered — changing these is a docs + code change (docs/experiments/s2_atr_stop.md)")
    ).toBeInTheDocument();
    expect(within(prereg).getByText("A=2.5, B=2, C=3.5")).toBeInTheDocument();
    expect(within(prereg).getByText("Bootstrap draws").nextSibling).toHaveTextContent("10000");
    // read-only: no inputs or buttons
    expect(within(prereg).queryAllByRole("textbox")).toHaveLength(0);
    expect(within(prereg).queryAllByRole("button")).toHaveLength(0);
  });

  it("values come from the payload, not literals", async () => {
    const base = MOCK_RULE_STUDIES.collecting.studies[0];
    renderPanel({
      ...MOCK_RULE_STUDIES.collecting,
      studies: [{ ...base, preregistered: { ...base.preregistered!, planned_entries: 321, hard_stop_weeks: 9 } }],
    });
    expect(await screen.findByText("7 of 321 planned")).toBeInTheDocument();
    expect(screen.getByText("0.4 of 9 weeks (hard stop)")).toBeInTheDocument();
  });

  it("a top-level backend error is shown, with no study cards", async () => {
    renderPanel(MOCK_RULE_STUDIES.error);
    expect(await screen.findByTestId("rule-studies-error")).toHaveTextContent("rule studies unavailable");
    expect(screen.queryByTestId(`rule-study-${ID}`)).not.toBeInTheDocument();
  });

  it("an HTTP failure shows the error state inside the panel", async () => {
    vi.spyOn(api, "getRuleStudies").mockRejectedValue(new Error("boom"));
    renderPanel();
    const panel = await screen.findByTestId("rule-studies-panel");
    expect(await within(panel).findByText(/boom/)).toBeInTheDocument();
  });

  it("a study kind with no dedicated view gets a generic card: no ATR labels, no verdict table", async () => {
    renderPanel(MOCK_RULE_STUDIES.entry_kind);
    const card = await screen.findByTestId("rule-study-s3_entry_rules");
    expect(within(card).getByTestId("rule-study-unsupported-s3_entry_rules")).toHaveTextContent(
      "The results view for “entry” studies is not supported in this panel yet"
    );
    expect(within(card).getByText("7 of 100 planned")).toBeInTheDocument();
    expect(card).not.toHaveTextContent(/stop multiple|Divergent pairs|ATR/i);
    expect(within(card).queryByTestId("rule-study-verdicts-s3_entry_rules")).toBeNull();
  });

  it("a study whose read failed outright renders an unavailable card, not a crash", async () => {
    renderPanel(MOCK_RULE_STUDIES.study_read_failed);
    const note = await screen.findByTestId("rule-study-unreadable-s2_atr_stop");
    expect(note).toHaveTextContent("unavailable: study read failed: KeyError: 'A'");
    expect(screen.queryByTestId("rule-study-progress-s2_atr_stop")).toBeNull();
  });
});

