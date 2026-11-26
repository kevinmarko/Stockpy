/**
 * SleeveDetailDrawer.test.tsx — regressions for the drawer review fixes: Escape closes once and
 * focus returns to the trigger, the IC check never says "met" when nothing was compared, and the
 * curve keeps same-timestamp closes, drops null timestamps, draws steps and reports downsampling.
 *
 * jsdom has no showModal/close, so they are stubbed here; the stubbed close() fires the `close`
 * event the way a browser does (after the dialog is closed).
 */
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SleeveDetailDrawer, buildEdgeChecks, mergeCurves } from "./SleeveDetailDrawer";
import { api } from "../api/client";
import { MOCK_DIAGNOSTICS, MOCK_EXPERIMENTS, MOCK_EXPERIMENT_DETAILS } from "../api/mock";
import type { ExperimentRow } from "../api/types";

function installDialogStubs() {
  HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent(new Event("close"));
  };
}

const row = (id: string): ExperimentRow => MOCK_EXPERIMENTS.rows.find((r) => r.sleeve_id === id)!;

function Harness({ onClose, sleeve }: { onClose: () => void; sleeve: string }) {
  const [open, setOpen] = useState(false);
  return (
    <MemoryRouter>
      <button type="button" data-testid="trigger" onClick={() => setOpen(true)}>
        open
      </button>
      {open && (
        <SleeveDetailDrawer
          row={row(sleeve)}
          onClose={() => {
            onClose();
            setOpen(false);
            document.querySelector<HTMLElement>("[data-testid=trigger]")?.focus();
          }}
        />
      )}
    </MemoryRouter>
  );
}

beforeEach(() => {
  installDialogStubs();
  vi.spyOn(api, "getExperimentDetail").mockImplementation(async (id: string) => MOCK_EXPERIMENT_DETAILS[id]);
  vi.spyOn(api, "getDiagnostic").mockImplementation(async (id: string) => MOCK_DIAGNOSTICS[id]);
});
afterEach(() => vi.restoreAllMocks());

describe("SleeveDetailDrawer close and focus", () => {
  it("Escape (cancel then close) calls onClose exactly once and focus returns to the trigger", async () => {
    const onClose = vi.fn();
    render(<Harness onClose={onClose} sleeve="module/momentum" />);
    const trigger = screen.getByTestId("trigger");
    trigger.focus();
    fireEvent.click(trigger);
    const dlg = (await screen.findByTestId("sleeve-drawer")) as HTMLDialogElement;
    expect(dlg.open).toBe(true);

    // What a browser does on Escape: a cancelable `cancel`, then the dialog closes and fires `close`.
    act(() => {
      dlg.dispatchEvent(new Event("cancel", { cancelable: true }));
    });
    expect(onClose).not.toHaveBeenCalled(); // `cancel` alone must not unmount the open dialog
    expect(screen.getByTestId("sleeve-drawer")).toBeInTheDocument();
    act(() => {
      dlg.close();
    });
    expect(onClose).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByTestId("sleeve-drawer")).toBeNull());
    expect(document.activeElement).toBe(trigger);
  });

  it("the Close button reports once even though the dialog's close event follows", async () => {
    const onClose = vi.fn();
    render(<Harness onClose={onClose} sleeve="module/momentum" />);
    const trigger = screen.getByTestId("trigger");
    trigger.focus();
    fireEvent.click(trigger);
    fireEvent.click(await screen.findByTestId("sleeve-drawer-close"));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(document.activeElement).toBe(trigger);
  });
});

describe("buildEdgeChecks: panel IC agreement", () => {
  const momentum = row("module/momentum");
  const card = MOCK_DIAGNOSTICS.sleeve_ic;
  const ic = { card, error: null, loading: false };
  const icCheck = (id: string) => buildEdgeChecks({ ...momentum, sleeve_id: id }, null, ic).find((c) => c.key === "ic")!;

  it("a comparable module with no flags is met", () => {
    const c = icCheck("module/momentum");
    expect(c.glyph).toBe("●");
    expect(c.text).toContain("no disagreement flags");
  });

  it("a module with a numeric IC but comparable:false is 'not measurable' with the sleeve reason, never met", () => {
    const c = icCheck("module/lowvol");
    expect(c.glyph).toBe("—");
    expect(c.text).toContain("at least 10 are needed");
    expect(c.text).not.toContain("no disagreement flags");
  });

  it("the fixture really holds a numeric ic_mean beside a null sleeve expectancy", () => {
    const m = ((card.detail as { modules: Array<Record<string, unknown>> }).modules).find((x) => x.module === "lowvol")!;
    expect(typeof m.ic_mean).toBe("number");
    expect(m.sleeve_expectancy_pct).toBeNull();
    expect(m.comparable).toBe(false);
  });
});

describe("mergeCurves", () => {
  it("keeps two closes that share a timestamp as two points", () => {
    const rows = mergeCurves(
      [
        { ts: "2026-11-04T20:00:00+00:00", cum_realized_pnl: 10 },
        { ts: "2026-11-04T20:00:00+00:00", cum_realized_pnl: 25 },
      ],
      []
    );
    expect(rows.map((r) => r.equity)).toEqual([10, 25]);
  });

  it("drops null-ts points instead of throwing", () => {
    const rows = mergeCurves(
      [
        { ts: null, cum_realized_pnl: 1 },
        { ts: "2026-11-05T20:00:00+00:00", cum_realized_pnl: 2 },
      ],
      [{ ts: null, cum_realized_pnl: 3 }]
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].equity).toBe(2);
  });

  it("orders the equity and control points by time", () => {
    const rows = mergeCurves(
      [{ ts: "2026-11-06T00:00:00+00:00", cum_realized_pnl: 2 }],
      [{ ts: "2026-11-05T00:00:00+00:00", cum_realized_pnl: 9 }]
    );
    expect(rows.map((r) => r.ts)).toEqual(["2026-11-05T00:00:00+00:00", "2026-11-06T00:00:00+00:00"]);
  });
});

describe("drawer curve rendering", () => {
  it("renders a curve with a null-ts point and a null symbol without crashing, and shows 'showing N of M points'", async () => {
    render(<Harness onClose={() => {}} sleeve="module/lowvol" />);
    fireEvent.click(screen.getByTestId("trigger"));
    expect(await screen.findByTestId("sleeve-equity-chart")).toBeInTheDocument();
    expect(screen.getByTestId("sleeve-curve-downsampled")).toHaveTextContent("Showing 4 of 480 points");
    expect(screen.getByTestId("sleeve-curve-skipped")).toHaveTextContent("1 closed trade left out");
    expect(await screen.findByTestId("sleeve-trades-table")).toHaveTextContent("—");
  });

  it("says nothing about downsampling when the backend did not downsample", async () => {
    render(<Harness onClose={() => {}} sleeve="module/momentum" />);
    fireEvent.click(screen.getByTestId("trigger"));
    await screen.findByTestId("sleeve-equity-chart");
    expect(screen.queryByTestId("sleeve-curve-downsampled")).toBeNull();
  });
});
