/**
 * StrategyMatrix.test.tsx — the signal-module editor is honest about the fact
 * that an .env write does not reach the running engine: a read-only (writable
 * false) matrix hides Save and shows the disabled note; the pinned
 * regime_multiplier weight cannot be edited; a Save sends the FULL weight set
 * (guarding the server's incomplete_weights rule), and after success the screen
 * shows the "restart to apply" notice without reverting the form; env_drift
 * surfaces a pending-write notice.
 *
 * Module names appear twice on this screen: once on each module card and once
 * in the embedded read-only DynamicWeightsPanel, which fetches its own data.
 * Every module-name lookup is therefore scoped to the card's testid. The panel's
 * fetch is stubbed to resolve immediately with the same module names, so an
 * unscoped query fails every run instead of only when the machine is slow
 * enough for the mock client's 260ms delay to elapse mid-test.
 */
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { StrategyMatrix } from "./StrategyMatrix";
import { api } from "../api/client";
import { mockDynamicWeights } from "../api/mock";
import type { MetaLabelDistribution, StrategyMatrix as StrategyMatrixT } from "../api/types";

function allUnityMetaLabel(): MetaLabelDistribution {
  const bins = Array.from({ length: 20 }, (_, i) => ({
    lo: +(i * 0.05).toFixed(2),
    hi: +((i + 1) * 0.05).toFixed(2),
    count: i === 19 ? 20 : 0,
  }));
  return {
    bins,
    count: 20,
    missing: 0,
    n_gated: 0,
    all_unity: true,
    min: 1.0,
    max: 1.0,
    min_confidence: 0.4,
    reason: null,
  };
}

function baseMatrix(overrides: Partial<StrategyMatrixT> = {}): StrategyMatrixT {
  return {
    as_of: new Date().toISOString(),
    market_regime: "RISK ON",
    regime_overrides_active: false,
    weights_source: "running_process_settings",
    modules: [
      { name: "macro_regime", weight: 45, effective_weight: 45, effective_weight_regime: null, enabled: true, source: "both", contributed_last_run: true, symbols_scored: 20, pinned_zero: false, version_hash: "a1b2c3d4e5f6", last_modified: new Date(Date.now() - 5 * 86_400_000).toISOString() },
      { name: "macd_momentum", weight: 20, effective_weight: 20, effective_weight_regime: null, enabled: true, source: "both", contributed_last_run: true, symbols_scored: 20, pinned_zero: false, version_hash: "1a2b3c4d5e6f", last_modified: new Date(Date.now() - 40 * 86_400_000).toISOString() },
      { name: "regime_multiplier", weight: 0, effective_weight: 0, effective_weight_regime: null, enabled: true, source: "both", contributed_last_run: true, symbols_scored: 20, pinned_zero: true, version_hash: "f1e2d3c4b5a6", last_modified: new Date(Date.now() - 200 * 86_400_000).toISOString() },
    ],
    disabled: [],
    max_weight: 100,
    writable: true,
    note: "Writes persist to .env and apply on the next daemon/pipeline launch.",
    env_drift: { detected: false, keys: [], note: "" },
    reason: null,
    meta_label: allUnityMetaLabel(),
    ...overrides,
  };
}

/** The module's card on the matrix (not its row in the Dynamic weights panel). */
function moduleCard(name: string): HTMLElement {
  return screen.getByTestId(`strategy-module-${name}`);
}

function findModuleCard(name: string): Promise<HTMLElement> {
  return screen.findByTestId(`strategy-module-${name}`);
}

function renderScreen() {
  return render(
    <MemoryRouter>
      <StrategyMatrix />
    </MemoryRouter>,
  );
}

describe("StrategyMatrix screen", () => {
  beforeEach(() => {
    vi.spyOn(api, "getDynamicWeights").mockResolvedValue(mockDynamicWeights());
  });
  afterEach(() => vi.restoreAllMocks());

  it("renders module rows from the matrix", async () => {
    vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
    renderScreen();
    expect(await screen.findByRole("heading", { name: "Signal modules" })).toBeInTheDocument();
    expect(within(await findModuleCard("macro_regime")).getByText("macro_regime")).toBeInTheDocument();
    expect(within(await findModuleCard("regime_multiplier")).getByText("regime_multiplier")).toBeInTheDocument();
    // Pin the premise of the beforeEach stub: the Dynamic weights panel shows
    // the same module names, so an unscoped name query can't pass by accident.
    expect(await screen.findAllByText("macro_regime")).toHaveLength(2);
    expect(await screen.findAllByText("regime_multiplier")).toHaveLength(2);
  });

  it("read-only (writable false) hides Save and shows the disabled note", async () => {
    vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(
      baseMatrix({ writable: false, note: "Writes are disabled (STRATEGY_WRITES_ENABLED=false)." }),
    );
    renderScreen();
    expect(await screen.findByText(/Writes are disabled/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Save changes/ })).not.toBeInTheDocument();
  });

  it("pins regime_multiplier's weight input as disabled with an explanatory hint", async () => {
    vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
    renderScreen();
    await findModuleCard("regime_multiplier");
    // The row's weight input is disabled.
    const row = moduleCard("regime_multiplier");
    const input = within(row).getByLabelText("Weight") as HTMLInputElement;
    expect(input).toBeDisabled();
    expect(within(row).getByText(/Pinned to 0/)).toBeInTheDocument();
  });

  it("env_drift.detected renders a pending-write notice", async () => {
    vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(
      baseMatrix({
        env_drift: { detected: true, keys: ["SIGNAL_WEIGHTS"], note: "An .env write is pending — restart to apply." },
      }),
    );
    renderScreen();
    expect(await screen.findByTestId("env-drift-notice")).toBeInTheDocument();
  });

  it("Save sends the FULL weight set (not just the edited module), then shows the restart notice without reverting", async () => {
    vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
    const setSpy = vi.spyOn(api, "setStrategyModules").mockResolvedValue({
      written: ["SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"],
      configured_weights: { macro_regime: 50, macd_momentum: 20, regime_multiplier: 0 },
      disabled: [],
      applies: "next_daemon_restart",
      note: "Written to .env.",
    });
    renderScreen();
    await findModuleCard("macro_regime");
    // Edit macro_regime weight 45 -> 50. userEvent.clear() + userEvent.type()
    // on this type="number" input was confirmed (via direct instrumentation)
    // to be genuinely non-deterministic: clear() does not always empty the
    // field before type() runs, sometimes leaving the typed digits appended
    // to the original value instead of replacing it (e.g. "45" + "50" ->
    // "4550", which fails the max-weight check and permanently disables
    // Save) -- a known jsdom/testing-library flakiness class for number
    // inputs, not a component bug. fireEvent.change sets the value directly
    // and deterministically, matching how the component's own onChange
    // handler consumes it (e.target.value).
    const row = moduleCard("macro_regime");
    const input = within(row).getByLabelText("Weight") as HTMLInputElement;
    fireEvent.change(input, { target: { value: "50" } });
    expect(input.value).toBe("50");
    // Save -> confirm modal -> Write.
    const saveButton = screen.getByRole("button", { name: /Save changes/ });
    await waitFor(() => expect(saveButton).not.toBeDisabled());
    await userEvent.click(saveButton);
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: /Write to \.env/ }));
    await waitFor(() => expect(setSpy).toHaveBeenCalledTimes(1));
    // The body carries ALL three modules, not just macro_regime.
    const body = setSpy.mock.calls[0][0];
    expect(Object.keys(body.weights).sort()).toEqual(
      ["macd_momentum", "macro_regime", "regime_multiplier"],
    );
    expect(body.weights.macro_regime).toBe(50);
    // Restart notice; the edited value is NOT reverted. Re-query the row
    // rather than reusing `row`: what this test asserts is the value the
    // operator sees, not the identity of a DOM node captured before the
    // post-save refetch (the next test pins that the card stays mounted).
    expect(await screen.findByTestId("saved-notice")).toBeInTheDocument();
    const rowAfter = moduleCard("macro_regime");
    expect((within(rowAfter).getByLabelText("Weight") as HTMLInputElement).value).toBe("50");
  });

  it("the post-save refetch keeps the cards and the restart notice on screen (no unmount while loading)", async () => {
    // Regression for an intermittent CI failure: the screen gated its cards
    // on `!loading`, so the reload() fired after Save unmounted every card
    // (and the saved notice) until the refetch resolved, then remounted new
    // nodes. An immediately-resolving mock usually hides that, because act()
    // batches loading=true -> data -> loading=false into one commit; holding
    // the refetch pending makes the in-flight state deterministic.
    let releaseRefetch!: () => void;
    // Default behind the two Once mocks: any further call (e.g. an auto-poll
    // tick) gets the same fixture instead of falling through to the real client.
    const getSpy = vi
      .spyOn(api, "getStrategyMatrix")
      .mockResolvedValue(baseMatrix())
      .mockResolvedValueOnce(baseMatrix())
      .mockImplementationOnce(
        () => new Promise<StrategyMatrixT>((resolve) => { releaseRefetch = () => resolve(baseMatrix()); }),
      );
    const setSpy = vi.spyOn(api, "setStrategyModules").mockResolvedValue({
      written: ["SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"],
      configured_weights: { macro_regime: 50, macd_momentum: 20, regime_multiplier: 0 },
      disabled: [],
      applies: "next_daemon_restart",
      note: "Written to .env.",
    });
    renderScreen();
    await findModuleCard("macro_regime");
    const row = moduleCard("macro_regime");
    fireEvent.change(within(row).getByLabelText("Weight"), { target: { value: "50" } });
    const saveButton = screen.getByRole("button", { name: /Save changes/ });
    await waitFor(() => expect(saveButton).not.toBeDisabled());
    await userEvent.click(saveButton);
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: /Write to \.env/ }));
    // The post-save refetch is now in flight and held pending. It must be the
    // reload doSave fires AFTER the write, not an unrelated poll tick.
    await waitFor(() => expect(getSpy).toHaveBeenCalledTimes(2));
    expect(getSpy.mock.invocationCallOrder[1]).toBeGreaterThan(setSpy.mock.invocationCallOrder[0]);
    expect(row.isConnected).toBe(true);
    expect(screen.getByTestId("saved-notice")).toBeInTheDocument();
    expect((within(row).getByLabelText("Weight") as HTMLInputElement).value).toBe("50");
    // Once it resolves, the same card is still mounted and the edit is kept.
    await act(async () => { releaseRefetch(); });
    expect(row.isConnected).toBe(true);
    expect(screen.getByTestId("saved-notice")).toBeInTheDocument();
    expect((within(row).getByLabelText("Weight") as HTMLInputElement).value).toBe("50");
  });

  it("after a successful Save the form is clean even though the running weights have not changed (no re-save of the same diff)", async () => {
    // Live behavior: the matrix reports the RUNNING process's weights, so the
    // post-save refetch still says macro_regime=45 until the daemon restarts.
    vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
    const setSpy = vi.spyOn(api, "setStrategyModules").mockResolvedValue({
      written: ["SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"],
      configured_weights: { macro_regime: 50, macd_momentum: 20, regime_multiplier: 0 },
      disabled: [],
      applies: "next_daemon_restart",
      note: "Written to .env.",
    });
    renderScreen();
    await findModuleCard("macro_regime");
    const row = moduleCard("macro_regime");
    fireEvent.change(within(row).getByLabelText("Weight"), { target: { value: "50" } });
    const saveButton = screen.getByRole("button", { name: /Save changes/ });
    await waitFor(() => expect(saveButton).not.toBeDisabled());
    await userEvent.click(saveButton);
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: /Write to \.env/ }));
    expect(await screen.findByTestId("saved-notice")).toBeInTheDocument();
    // Saved values are the baseline: Save is disabled, the edit is kept.
    expect(screen.getByRole("button", { name: /Save changes/ })).toBeDisabled();
    const rowAfter = moduleCard("macro_regime");
    expect((within(rowAfter).getByLabelText("Weight") as HTMLInputElement).value).toBe("50");
    // A further edit is diffed against the SAVED value (50), not the running 45.
    fireEvent.change(within(rowAfter).getByLabelText("Weight"), { target: { value: "55" } });
    await waitFor(() => expect(screen.getByRole("button", { name: /Save changes/ })).not.toBeDisabled());
    await userEvent.click(screen.getByRole("button", { name: /Save changes/ }));
    const dialog2 = await screen.findByRole("dialog");
    expect(within(dialog2).getByText(/50 → 55/)).toBeInTheDocument();
    expect(setSpy).toHaveBeenCalledTimes(1);
  });

  it("a failed write keeps the confirm modal open with the error and does not reload", async () => {
    const getSpy = vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
    vi.spyOn(api, "setStrategyModules").mockRejectedValue(new Error("incomplete_weights: every module needs a weight"));
    renderScreen();
    await findModuleCard("macro_regime");
    const row = moduleCard("macro_regime");
    fireEvent.change(within(row).getByLabelText("Weight"), { target: { value: "50" } });
    const saveButton = screen.getByRole("button", { name: /Save changes/ });
    await waitFor(() => expect(saveButton).not.toBeDisabled());
    await userEvent.click(saveButton);
    const dialog = await screen.findByRole("dialog");
    await userEvent.click(within(dialog).getByRole("button", { name: /Write to \.env/ }));
    expect(await within(dialog).findByText(/incomplete_weights/)).toBeInTheDocument();
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.queryByTestId("saved-notice")).not.toBeInTheDocument();
    expect(getSpy).toHaveBeenCalledTimes(1);
    // Nothing was written, so the edit is still dirty and can be retried.
    await userEvent.click(within(dialog).getByRole("button", { name: /Cancel/ }));
    expect(screen.getByRole("button", { name: /Save changes/ })).not.toBeDisabled();
  });

  it("an out-of-bounds weight marks the input invalid and disables Save", async () => {
    vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
    renderScreen();
    await findModuleCard("macro_regime");
    const row = moduleCard("macro_regime");
    const input = within(row).getByLabelText("Weight") as HTMLInputElement;
    await userEvent.clear(input);
    await userEvent.type(input, "150");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(screen.getByRole("button", { name: /Save changes/ })).toBeDisabled();
  });

  describe("Strategy Version Registry (backlog item #13a)", () => {
    it("renders each module's version-hash fingerprint and a relative last-modified time", async () => {
      vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
      renderScreen();
      await findModuleCard("macro_regime");
      const row = moduleCard("macro_regime");
      expect(within(row).getByText(/va1b2c3d4e5f6/)).toBeInTheDocument();
      expect(within(row).getByText(/modified/)).toBeInTheDocument();
    });

    it("a module with no file on disk shows an honest 'no file' label instead of a fabricated hash", async () => {
      vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(
        baseMatrix({
          modules: [
            {
              name: "orphan_module",
              weight: 5,
              effective_weight: 5,
              effective_weight_regime: null,
              enabled: true,
              source: "weights",
              contributed_last_run: false,
              symbols_scored: null,
              pinned_zero: false,
              version_hash: null,
              last_modified: null,
            },
          ],
        }),
      );
      renderScreen();
      await findModuleCard("orphan_module");
      const row = moduleCard("orphan_module");
      expect(within(row).getByText("no file on disk")).toBeInTheDocument();
    });
  });

  describe("Meta-label confidence distribution", () => {
    it("an all-1.0 distribution renders the chart plus the honest 'not a bug' info box", async () => {
      vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(baseMatrix());
      renderScreen();
      const section = await screen.findByTestId("meta-label-section");
      expect(within(section).getByTestId("meta-label-chart")).toBeInTheDocument();
      const notice = within(section).getByTestId("meta-label-all-unity-notice");
      expect(notice).toHaveTextContent("Every symbol shows exactly 1.0");
      expect(notice).toHaveTextContent("NOT fabricated");
      // The n_gated caption is NOT shown when all_unity — it's the alternate branch.
      expect(within(section).queryByTestId("meta-label-gated-caption")).not.toBeInTheDocument();
    });

    it("a mixed distribution with a genuine hard-gate shows the n_gated count, not the all-unity box", async () => {
      vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(
        baseMatrix({
          meta_label: {
            bins: Array.from({ length: 20 }, (_, i) => ({
              lo: +(i * 0.05).toFixed(2),
              hi: +((i + 1) * 0.05).toFixed(2),
              // one symbol hard-gated to 0.0 (bin 0), the rest at 1.0 (bin 19)
              count: i === 0 ? 1 : i === 19 ? 19 : 0,
            })),
            count: 20,
            missing: 0,
            n_gated: 1,
            all_unity: false,
            min: 0.0,
            max: 1.0,
            min_confidence: 0.4,
            reason: null,
          },
        }),
      );
      renderScreen();
      const section = await screen.findByTestId("meta-label-section");
      expect(within(section).queryByTestId("meta-label-all-unity-notice")).not.toBeInTheDocument();
      const caption = within(section).getByTestId("meta-label-gated-caption");
      expect(caption).toHaveTextContent("20 symbols");
      expect(caption).toHaveTextContent("1 currently hard-gated to 0.0");
      expect(caption).toHaveTextContent("0.40");
    });

    it("an empty distribution (no snapshot data) renders the honest reason, not a fabricated chart", async () => {
      vi.spyOn(api, "getStrategyMatrix").mockResolvedValue(
        baseMatrix({
          meta_label: {
            bins: [],
            count: 0,
            missing: 0,
            n_gated: 0,
            all_unity: false,
            min: null,
            max: null,
            min_confidence: 0.4,
            reason: "No meta_label_composite values in this snapshot.",
          },
        }),
      );
      renderScreen();
      const section = await screen.findByTestId("meta-label-section");
      expect(within(section).getByTestId("meta-label-empty")).toHaveTextContent(
        "No meta_label_composite values in this snapshot.",
      );
      expect(within(section).queryByTestId("meta-label-chart")).not.toBeInTheDocument();
    });
  });
});
