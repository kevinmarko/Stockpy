import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { CycleStepsWidget } from "./CycleStepsWidget";
import { api } from "../../api/client";
import {
  MOCK_LAST_CYCLE_CA_ZERO,
  MOCK_LAST_CYCLE_CANCELLED,
  MOCK_LAST_CYCLE_FAILED,
  MOCK_LAST_CYCLE_NULLS,
  MOCK_LAST_CYCLE_OK,
  MOCK_LAST_CYCLE_STALE,
  MOCK_LAST_CYCLE_TIMED_OUT,
  MOCK_LAST_CYCLE_UNAVAILABLE,
} from "../../api/mock";
import type { LastCycle } from "../../api/types";

function renderWidget(c: LastCycle) {
  vi.spyOn(api, "getLastCycle").mockResolvedValue(c);
  return render(
    <MemoryRouter>
      <CycleStepsWidget />
    </MemoryRouter>
  );
}

describe("CycleStepsWidget", () => {
  beforeEach(() => vi.useRealTimers());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("timed-out cycle: glyph + words per status, 'may still be running', not_reached and skipped have no duration", async () => {
    renderWidget(MOCK_LAST_CYCLE_TIMED_OUT);
    expect(await screen.findByTestId("cycle-steps-widget")).toBeInTheDocument();
    expect(screen.getByTestId("cycle-step-0-status")).toHaveTextContent("● ran");
    expect(screen.getByTestId("cycle-step-4-status")).toHaveTextContent("– skipped");
    expect(screen.getByTestId("cycle-step-5-status")).toHaveTextContent("▲ timed out (may still be running)");
    expect(screen.getByTestId("cycle-step-6-status")).toHaveTextContent("○ not reached");
    // Durations: measured -> seconds; skipped / not reached -> "—", never 0.
    expect(within(screen.getByTestId("cycle-step-0")).getByText("108.2 s")).toBeInTheDocument();
    expect(within(screen.getByTestId("cycle-step-4")).getByText("—")).toBeInTheDocument();
    expect(within(screen.getByTestId("cycle-step-6")).getByText("—")).toBeInTheDocument();
    expect(screen.getByTestId("cycle-summary")).toHaveTextContent("stopped by a step timeout");
    expect(screen.queryByText(/healthy/i)).not.toBeInTheDocument();
  });

  it("shows the cycle age prominently; a record older than 6 h inside the run window adds the caution", async () => {
    // Monday 15:00 ET: inside the daemon's weekday 04:00-20:00 ET window.
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-11-26T20:00:00Z").getTime() - 3 * 86400_000 });
    const { unmount } = renderWidget(MOCK_LAST_CYCLE_OK);
    expect(await screen.findByTestId("cycle-age")).toHaveTextContent("Cycle finished");
    expect(screen.getByTestId("cycle-file-age")).toHaveTextContent("Record age:");
    expect(screen.queryByTestId("cycle-stale")).not.toBeInTheDocument();
    unmount();
    renderWidget(MOCK_LAST_CYCLE_STALE);
    expect(await screen.findByTestId("cycle-stale")).toHaveTextContent("This may not be the latest cycle");
    expect(screen.getByTestId("cycle-file-age")).toHaveTextContent("Record age:");
  });

  it("does not warn about a stale record outside the daemon's window (weekend, night) but still shows the age", async () => {
    // Saturday 10:00 ET.
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2026-11-28T15:00:00Z").getTime() });
    const { unmount } = renderWidget(MOCK_LAST_CYCLE_STALE);
    expect(await screen.findByTestId("cycle-age")).toBeInTheDocument();
    expect(screen.queryByTestId("cycle-stale")).not.toBeInTheDocument();
    expect(screen.getByTestId("cycle-file-age")).toHaveTextContent("Record age:");
    unmount();
    // Thursday 23:00 ET (04:00 UTC Friday).
    vi.setSystemTime(new Date("2026-11-27T04:00:00Z"));
    renderWidget(MOCK_LAST_CYCLE_STALE);
    expect(await screen.findByTestId("cycle-age")).toBeInTheDocument();
    expect(screen.queryByTestId("cycle-stale")).not.toBeInTheDocument();
  });

  it("failed step shows its error text", async () => {
    renderWidget(MOCK_LAST_CYCLE_FAILED);
    expect(await screen.findByTestId("cycle-step-2-status")).toHaveTextContent("▲ failed");
    // Raised before its own record: no duration, shown as "—", never 0 s.
    expect(within(screen.getByTestId("cycle-step-2")).getByText("—")).toBeInTheDocument();
    expect(screen.getByTestId("cycle-step-2-error")).toHaveTextContent("RuntimeError: forecasting engine returned no frame");
    expect(screen.getByTestId("cycle-step-3-status")).toHaveTextContent("○ not reached");
  });

  it("rows are keyed by index: two steps with the same name both render", async () => {
    const dup: LastCycle = {
      ...MOCK_LAST_CYCLE_OK,
      steps: MOCK_LAST_CYCLE_OK.steps.map((s) => (s.index === 8 ? { ...s, name: "execution" } : s)),
    };
    renderWidget(dup);
    await screen.findByTestId("cycle-steps-widget");
    expect(screen.getByTestId("cycle-step-5")).toHaveTextContent("execution");
    expect(screen.getByTestId("cycle-step-8")).toHaveTextContent("execution");
  });

  it("extras are labelled 'as of the last snapshot'; a missing dead-letter file is '—' with its reason, not 0", async () => {
    renderWidget(MOCK_LAST_CYCLE_TIMED_OUT);
    const extras = await screen.findByTestId("cycle-extras");
    expect(extras).toHaveTextContent("As of the last snapshot");
    expect(screen.getByTestId("cycle-extra-stuck")).toHaveTextContent("Stuck exits: 1");
    expect(screen.getByTestId("cycle-extra-partial")).toHaveTextContent("Partial exits: 0");
    expect(screen.getByTestId("cycle-extra-deadletter")).toHaveTextContent("— (dead_letter.json not found)");
    expect(screen.getByTestId("cycle-extra-deadletter")).not.toHaveTextContent("Dead-lettered symbols: 0");
  });

  it("snapshot_reason is shown as the extras' reason", async () => {
    renderWidget({
      ...MOCK_LAST_CYCLE_OK,
      extras: { ...MOCK_LAST_CYCLE_OK.extras, snapshot_reason: "state_snapshot.json not found" },
    });
    expect(await screen.findByTestId("cycle-extras-reason")).toHaveTextContent("state_snapshot.json not found");
  });

  it("null extras render '—'", async () => {
    renderWidget({
      ...MOCK_LAST_CYCLE_OK,
      extras: {
        paper_corporate_actions: null,
        paper_stuck_exits: null,
        paper_partial_exits: null,
        dead_letter_count: null,
        dead_letter_reason: null,
        snapshot_timestamp: null,
      },
    });
    expect(await screen.findByTestId("cycle-extra-stuck")).toHaveTextContent("Stuck exits: —");
    expect(screen.getByTestId("cycle-extra-ca")).toHaveTextContent("Corporate actions: —");
    expect(screen.getByTestId("cycle-extras")).toHaveTextContent("no snapshot time");
  });

  it("available:false shows the backend's reason", async () => {
    renderWidget(MOCK_LAST_CYCLE_UNAVAILABLE);
    expect(await screen.findByTestId("cycle-unavailable")).toHaveTextContent(
      "No per-step record yet: it is written from the next full cycle on."
    );
    expect(screen.queryByTestId("cycle-steps-widget")).not.toBeInTheDocument();
  });

  it("a failed read is an error state, not an empty strip", async () => {
    vi.spyOn(api, "getLastCycle").mockRejectedValue(new Error("HTTP 502"));
    render(
      <MemoryRouter>
        <CycleStepsWidget />
      </MemoryRouter>
    );
    expect(await screen.findByText(/HTTP 502/)).toBeInTheDocument();
    expect(screen.queryByTestId("cycle-steps-widget")).not.toBeInTheDocument();
  });
});

describe("CycleStepsWidget: nulls, cancelled and the corporate-actions extras", () => {
  beforeEach(() => vi.useRealTimers());
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("null outcome, started time and file age render as honest unknowns", async () => {
    renderWidget(MOCK_LAST_CYCLE_NULLS);
    expect(await screen.findByTestId("cycle-summary")).toHaveTextContent("outcome not recorded");
    expect(screen.getByTestId("cycle-summary")).toHaveTextContent("Started — (not recorded)");
    expect(screen.getByTestId("cycle-age")).toHaveTextContent("Cycle times not recorded");
    expect(screen.getByTestId("cycle-file-age")).toHaveTextContent("— (unknown)");
    expect(screen.queryByTestId("cycle-stale")).not.toBeInTheDocument();
    expect(screen.getByTestId("cycle-synthetic")).toBeInTheDocument();
    expect(screen.getByTestId("cycle-extras-reason")).toHaveTextContent("state_snapshot.json not found");
  });

  it("a tile title falls back from name to step_class to 'step N'", async () => {
    renderWidget(MOCK_LAST_CYCLE_NULLS);
    await screen.findByTestId("cycle-steps-widget");
    expect(screen.getByTestId("cycle-step-1-name")).toHaveTextContent("RunPipelineStep");
    expect(screen.getByTestId("cycle-step-2-name")).toHaveTextContent("step 2");
  });

  it("shows underscores as spaces in the label but keeps the raw name in the title", async () => {
    renderWidget(MOCK_LAST_CYCLE_NULLS);
    await screen.findByTestId("cycle-steps-widget");
    const name = screen.getByTestId("cycle-step-3-name");
    expect(name).toHaveTextContent("strategy forward test paper sleeves pre post session");
    expect(name).not.toHaveTextContent("_");
    expect(name).toHaveAttribute("title", "strategy_forward_test_paper_sleeves_pre_post_session");
  });

  it("a cancelled step and a cancelled outcome say 'cancelled' in words", async () => {
    renderWidget(MOCK_LAST_CYCLE_NULLS);
    expect(await screen.findByTestId("cycle-step-3-status")).toHaveTextContent("– cancelled");
    expect(screen.getByTestId("cycle-step-3")).toHaveAttribute("data-status", "cancelled");
  });

  it("a cancelled cycle outcome reads 'cancelled'", async () => {
    renderWidget(MOCK_LAST_CYCLE_CANCELLED);
    expect(await screen.findByTestId("cycle-summary")).toHaveTextContent("cancelled");
    expect(screen.getByTestId("cycle-step-1-status")).toHaveTextContent("– cancelled");
  });

  it("corporate-actions extras show the three counts and link only when one is > 0", async () => {
    const { unmount } = renderWidget(MOCK_LAST_CYCLE_OK);
    const li = await screen.findByTestId("cycle-extra-ca");
    expect(li).toHaveTextContent("1 splits applied");
    expect(li).toHaveTextContent("2 dividends booked");
    expect(li).toHaveTextContent("1 split positions skipped");
    expect(within(li).getByRole("link")).toHaveAttribute("href", "/paper-broker?view=corporate-actions");
    unmount();
    renderWidget(MOCK_LAST_CYCLE_CA_ZERO);
    const zero = await screen.findByTestId("cycle-extra-ca");
    expect(zero).toHaveTextContent("0 splits applied");
    expect(zero).not.toHaveTextContent("recorded");
    expect(within(zero).queryByRole("link")).toBeNull();
  });

  it("a missing count in the block is '—', not 0", async () => {
    renderWidget({
      ...MOCK_LAST_CYCLE_OK,
      extras: { ...MOCK_LAST_CYCLE_OK.extras, paper_corporate_actions: { splits_applied: 1 } },
    });
    const li = await screen.findByTestId("cycle-extra-ca");
    expect(li).toHaveTextContent("1 splits applied");
    expect(li).toHaveTextContent("— dividends booked");
    expect(li).toHaveTextContent("— split positions skipped");
  });
});
