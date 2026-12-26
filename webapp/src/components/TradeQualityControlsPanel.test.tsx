import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { MemoryRouter } from "react-router";
import { TradeQualityControlsPanel } from "./TradeQualityControlsPanel";
import { api } from "../api/client";
import type { TunableField, TunablesResponse } from "../api/types";
import { MOCK_RULE_STUDIES } from "../api/mock";

vi.mock("../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/client")>();
  return {
    ApiError: actual.ApiError,
    api: { getFeatureFlags: vi.fn(), updateFeatureFlags: vi.fn(), getRuleStudies: vi.fn() },
  };
});

const dangerous = {
  applies: "immediately" as const,
  restart_reason: null,
  capture_sites: [],
  env_pinned: false,
  dangerous: true,
  source: "runtime_store" as const,
};

function field(key: string, value: TunableField["value"], type: TunableField["type"] = "number"): TunableField {
  return { key, value, type, default: type === "boolean" ? false : 0, description: null, liveness: dangerous };
}

function flags(overrides: Record<string, TunableField["value"]> = {}): TunablesResponse {
  const base: Record<string, TunableField["value"]> = {
    PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY: 3,
    PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR: 0,
    PAPER_PIPELINE_ATR_STOP_MULTIPLE: 0,
    PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS: 5,
    PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS: 0,
    PAPER_PIPELINE_MAX_RUNUP_20D: 0.1,
    HMM_REGIME_CALIBRATION_ENABLED: false,
    ...overrides,
  };
  return {
    applies: "immediately",
    groups: [
      {
        name: "Write & Execution Gates",
        fields: Object.entries(base).map(([k, v]) =>
          field(k, v, k === "HMM_REGIME_CALIBRATION_ENABLED" ? "boolean" : "number"),
        ),
      },
    ],
  } as TunablesResponse;
}

function renderPanel() {
  return render(
    <MemoryRouter>
      <TradeQualityControlsPanel />
    </MemoryRouter>,
  );
}

describe("TradeQualityControlsPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.collecting);
  });

  it("shows on/off status per control and the on count", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    expect(await screen.findByTestId("trade-quality-on-count")).toHaveTextContent("2 of 6 on.");
    expect(screen.getByTestId("trade-quality-status-PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY")).toHaveTextContent("3 per day");
    expect(screen.getByTestId("trade-quality-status-PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR")).toHaveTextContent("Off");
    expect(screen.getByTestId("trade-quality-status-PAPER_PIPELINE_MAX_RUNUP_20D")).toHaveTextContent("≤ +10%");
    expect(screen.getByTestId("trade-quality-status-HMM_REGIME_CALIBRATION_ENABLED")).toHaveTextContent("Off");
  });

  it("marks the cooldown inactive while the ATR stop is off, with no action", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    const status = await screen.findByTestId("trade-quality-status-PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS");
    expect(status).toHaveTextContent("inactive");
    expect(screen.queryByTestId("trade-quality-action-PAPER_PIPELINE_STOP_REENTRY_COOLDOWN_DAYS")).toBeNull();
  });

  it("offers the former 5-day blackout or the S3-measured run-up cap when off", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ PAPER_PIPELINE_MAX_RUNUP_20D: 0 }));
    renderPanel();
    await screen.findByTestId("trade-quality-on-count");
    expect(screen.getByTestId("trade-quality-action-PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS")).toHaveTextContent("Turn on at 5 days");
    expect(screen.getByTestId("trade-quality-action-PAPER_PIPELINE_MAX_RUNUP_20D")).toHaveTextContent("Turn on at ≤ +10%");
  });

  it("still lets an on run-up filter be turned off", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    expect(await screen.findByTestId("trade-quality-action-PAPER_PIPELINE_MAX_RUNUP_20D")).toHaveTextContent("Turn off");
  });

  it("reads a null value as unavailable, never as off, and offers no action", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ PAPER_PIPELINE_ATR_STOP_MULTIPLE: null }));
    renderPanel();
    expect(await screen.findByTestId("trade-quality-status-PAPER_PIPELINE_ATR_STOP_MULTIPLE")).toHaveTextContent("Unavailable");
    expect(screen.queryByTestId("trade-quality-action-PAPER_PIPELINE_ATR_STOP_MULTIPLE")).toBeNull();
  });

  it("turns a control on at its proposed value only after the typed confirmation", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    vi.mocked(api.updateFeatureFlags).mockResolvedValue({
      written: { PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5 },
      rejected: {},
      applies: "immediately",
      per_key_applies: { PAPER_PIPELINE_ATR_STOP_MULTIPLE: "immediately" },
      note: "Applied now.",
    });
    renderPanel();
    const btn = await screen.findByTestId("trade-quality-action-PAPER_PIPELINE_ATR_STOP_MULTIPLE");
    expect(btn).toHaveTextContent("Turn on at 2.5 × ATR");
    fireEvent.click(btn);

    const yes = await screen.findByTestId("dangerous-confirm-yes");
    expect(yes).toBeDisabled();
    expect(api.updateFeatureFlags).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('Type "PAPER_PIPELINE_ATR_STOP_MULTIPLE" to confirm'), {
      target: { value: "PAPER_PIPELINE_ATR_STOP_MULTIPLE" },
    });
    fireEvent.click(yes);

    await waitFor(() =>
      expect(api.updateFeatureFlags).toHaveBeenCalledWith(
        { PAPER_PIPELINE_ATR_STOP_MULTIPLE: 2.5 },
        { PAPER_PIPELINE_ATR_STOP_MULTIPLE: "PAPER_PIPELINE_ATR_STOP_MULTIPLE" },
      ),
    );
    expect(await screen.findByTestId("trade-quality-outcome")).toBeInTheDocument();
    expect(api.getFeatureFlags).toHaveBeenCalledTimes(2);
  });

  it("turns an on control off with 0 (numeric) or false (boolean)", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ HMM_REGIME_CALIBRATION_ENABLED: true }));
    vi.mocked(api.updateFeatureFlags).mockResolvedValue({
      written: { HMM_REGIME_CALIBRATION_ENABLED: false },
      rejected: {},
      applies: "immediately",
    });
    renderPanel();
    const btn = await screen.findByTestId("trade-quality-action-HMM_REGIME_CALIBRATION_ENABLED");
    expect(btn).toHaveTextContent("Turn off");
    fireEvent.click(btn);
    fireEvent.change(await screen.findByLabelText('Type "HMM_REGIME_CALIBRATION_ENABLED" to confirm'), {
      target: { value: "HMM_REGIME_CALIBRATION_ENABLED" },
    });
    fireEvent.click(screen.getByTestId("dangerous-confirm-yes"));
    await waitFor(() =>
      expect(api.updateFeatureFlags).toHaveBeenCalledWith(
        { HMM_REGIME_CALIBRATION_ENABLED: false },
        { HMM_REGIME_CALIBRATION_ENABLED: "HMM_REGIME_CALIBRATION_ENABLED" },
      ),
    );
  });

  it("shows a server rejection instead of a success message", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    vi.mocked(api.updateFeatureFlags).mockResolvedValue({
      written: {},
      rejected: { PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR: "confirmation_required" },
      applies: "immediately",
    });
    renderPanel();
    fireEvent.click(await screen.findByTestId("trade-quality-action-PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR"));
    fireEvent.change(await screen.findByLabelText('Type "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR" to confirm'), {
      target: { value: "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR" },
    });
    fireEvent.click(screen.getByTestId("dangerous-confirm-yes"));
    expect(await screen.findByTestId("trade-quality-outcome")).toHaveTextContent("not saved: confirmation_required");
  });

  it("disables the action for an env-pinned setting", async () => {
    const resp = flags();
    const f = resp.groups[0].fields.find((x) => x.key === "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR")!;
    f.liveness = { ...dangerous, env_pinned: true, applies: "env_pinned" };
    vi.mocked(api.getFeatureFlags).mockResolvedValue(resp);
    renderPanel();
    expect(await screen.findByTestId("trade-quality-action-PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR")).toBeDisabled();
  });

  it("shows an honest error when the flags cannot be read", async () => {
    vi.mocked(api.getFeatureFlags).mockRejectedValue(new Error("boom"));
    renderPanel();
    expect(await screen.findByTestId("trade-quality-error")).toHaveTextContent("boom");
  });

  const ATR = "PAPER_PIPELINE_ATR_STOP_MULTIPLE";

  it("has the anchor id the Rule testing panel links to", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    await screen.findByTestId("trade-quality-on-count");
    expect(document.getElementById("trade-quality-controls")).toBe(screen.getByTestId("trade-quality-controls"));
  });

  it("notes a running study under its control row, with numbers from the payload", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ [ATR]: 2.5 }));
    renderPanel();
    const note = await screen.findByTestId(`trade-quality-study-running-${ATR}`);
    const study = MOCK_RULE_STUDIES.collecting.studies[0];
    const arm = study.preregistered!.control_arm;
    expect(note).toHaveTextContent(
      `Study ${study.study_id} is running with arm ${arm} = ${study.preregistered!.arms[arm]}. Changing this pauses the study`,
    );
    expect(screen.queryByTestId(`trade-quality-study-paused-${ATR}`)).toBeNull();
    // other rows get no study note
    expect(screen.queryByTestId("trade-quality-study-running-PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY")).toBeNull();
  });

  it("warns when the study is paused: live value, arm value, how to resume", async () => {
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.paused);
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ [ATR]: 3 }));
    renderPanel();
    const warn = await screen.findByTestId(`trade-quality-study-paused-${ATR}`);
    const study = MOCK_RULE_STUDIES.paused.studies[0];
    const armValue = study.preregistered!.arms[study.preregistered!.control_arm];
    expect(warn).toHaveTextContent(`The live value is ${study.live_control_value}`);
    expect(warn).toHaveTextContent(`set it back to ${armValue} to resume`);
    expect(screen.queryByTestId(`trade-quality-study-running-${ATR}`)).toBeNull();
  });

  it("notes S3 under the sector cap: arm A has it off and the live cap is off too", async () => {
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.lab);
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR: 0 }));
    renderPanel();
    const note = await screen.findByTestId("trade-quality-study-running-PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR");
    expect(note).toHaveTextContent("Study s3_entry_rules's control, arm A, has this off, matching live.");
    expect(note).toHaveTextContent("Changing it pauses the study");
  });

  it("notes S3 under the earnings blackout too: arm A has it off and it is off live", async () => {
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.lab);
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS: 0 }));
    renderPanel();
    const note = await screen.findByTestId("trade-quality-study-running-PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS");
    expect(note).toHaveTextContent("Study s3_entry_rules's control, arm A, has this off, matching live.");
  });

  it("warns under the sector cap when the live cap differs from S3's no-caps control", async () => {
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.lab_sector_cap_differs);
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR: 2 }));
    renderPanel();
    const warn = await screen.findByTestId("trade-quality-study-paused-PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR");
    expect(warn).toHaveTextContent("needs this at arm A's value (off). The live value is 2, so the study is paused");
    // The run-up row's live value is unreadable in this fixture: said so, not guessed.
    expect(screen.getByTestId("trade-quality-study-paused-PAPER_PIPELINE_MAX_RUNUP_20D")).toHaveTextContent(
      "The live value cannot be read",
    );
  });

  it("says the live value cannot be read when the paused study has a null live value", async () => {
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.paused_unreadable);
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ [ATR]: 2.5 }));
    renderPanel();
    expect(await screen.findByTestId(`trade-quality-study-paused-${ATR}`)).toHaveTextContent("cannot be read");
  });

  it("shows the static S1 note on the run-up row", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    expect(await screen.findByTestId("trade-quality-s1-note")).toHaveTextContent(
      "Study S1 of this rule was retired on 2026-11-27. Study S3, arm C, tests it now; see Strategies → Rule Tests.",
    );
  });

  it("shows a muted unavailable line when study status cannot be read, and editing still works", async () => {
    vi.mocked(api.getRuleStudies).mockRejectedValue(new Error("studies down"));
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    expect(await screen.findByTestId("trade-quality-study-unavailable")).toHaveTextContent("Study status unavailable");
    const btn = screen.getByTestId(`trade-quality-action-${ATR}`);
    expect(btn).toBeEnabled();
    expect(btn).toHaveTextContent("Turn on at 2.5 × ATR");
  });

  it("treats a study payload with a top-level error as unavailable", async () => {
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.error);
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    expect(await screen.findByTestId("trade-quality-study-unavailable")).toBeInTheDocument();
  });

  it("a study whose own card failed (no preregistered block) puts the unavailable line on the ATR row", async () => {
    vi.mocked(api.getRuleStudies).mockResolvedValue(MOCK_RULE_STUDIES.study_read_failed);
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags());
    renderPanel();
    expect(await screen.findByTestId("trade-quality-study-unavailable")).toHaveTextContent("Study status unavailable");
  });

  it("still edits the study's control while a study runs", async () => {
    vi.mocked(api.getFeatureFlags).mockResolvedValue(flags({ [ATR]: 2.5 }));
    renderPanel();
    await screen.findByTestId(`trade-quality-study-running-${ATR}`);
    expect(screen.getByTestId(`trade-quality-action-${ATR}`)).toHaveTextContent("Turn off");
    expect(screen.getByTestId(`trade-quality-action-${ATR}`)).toBeEnabled();
  });
});
