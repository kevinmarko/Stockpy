/**
 * PendingApprovalsSection.test.tsx — the Agentic Trading "Pending approvals"
 * card: unconfirmed (earlier-day) pending rows are shown honestly and not
 * counted as waiting, the cycle line never invents a launcher, a stalled
 * "running" cycle says it was likely interrupted, and a background reload
 * never blanks a card that already has data.
 */
import { render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PendingApprovalsSection } from "./PendingApprovalsSection";
import { api } from "../api/client";
import type { AgenticApprovals, AgenticCycleStatus } from "../api/types";

function cycle(overrides: Partial<AgenticCycleStatus>): AgenticCycleStatus {
  return {
    run_id: "20261110T150000Z",
    status: "completed",
    mode: "review",
    launched_by: "timer",
    started_at: new Date(Date.now() - 10 * 60_000).toISOString(),
    finished_at: new Date(Date.now() - 5 * 60_000).toISOString(),
    failed_stage: null,
    reason: null,
    summary_title: null,
    stalled: false,
    ...overrides,
  };
}

function view(overrides: Partial<AgenticApprovals>): AgenticApprovals {
  return {
    pending: [],
    recent: [],
    n_pending: 0,
    n_unconfirmed: 0,
    last_cycle: null,
    burnin: null,
    note: "States are the last ones the Trader agent recorded.",
    ...overrides,
  };
}

describe("PendingApprovalsSection", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders the mock fixture: the unconfirmed row is muted and not counted as waiting", async () => {
    render(<PendingApprovalsSection refreshToken={0} />);
    const card = await screen.findByTestId("pending-approvals");
    // Fixture: 2 fresh pending + 1 unconfirmed -> "2 waiting", "1 unconfirmed".
    expect(await within(card).findByText("2 waiting")).toBeInTheDocument();
    expect(within(card).getByText("1 unconfirmed")).toBeInTheDocument();

    const stale = within(card).getByTestId("approval-mock-appr-stale");
    expect(within(stale).getByText("Unconfirmed since Nov 7")).toBeInTheDocument();
    expect(within(stale).queryByText("Waiting for you")).not.toBeInTheDocument();
    expect(within(stale).getByText("Unconfirmed since Nov 7")).toHaveAttribute(
      "title",
      expect.stringContaining("probably expired")
    );

    // Only the two fresh rows say "Waiting for you".
    expect(within(card).getAllByText("Waiting for you")).toHaveLength(2);
  });

  it("an unconfirmed row with an unreadable time says the date is unknown", async () => {
    vi.spyOn(api, "getAgenticApprovals").mockResolvedValue(
      view({
        pending: [
          {
            approval_id: "x",
            symbol: "T",
            side: "buy",
            qty: null,
            state: "pending",
            submitted_at: null,
            recorded_at: null,
            run_id: null,
            thesis: null,
            invalidation: null,
            unconfirmed: true,
          },
        ],
        n_pending: 0,
        n_unconfirmed: 1,
      })
    );
    render(<PendingApprovalsSection refreshToken={0} />);
    expect(await screen.findByText("Unconfirmed (date unknown)")).toBeInTheDocument();
    expect(screen.getByText("0 waiting")).toBeInTheDocument();
  });

  it.each([
    [null, "launcher unknown"],
    ["something-else", "launcher unknown"],
    ["manual", "manual run"],
    ["timer", "timer"],
  ])("launched_by=%s is labelled %s", async (launchedBy, label) => {
    vi.spyOn(api, "getAgenticApprovals").mockResolvedValue(
      view({ last_cycle: cycle({ launched_by: launchedBy }) })
    );
    render(<PendingApprovalsSection refreshToken={0} />);
    expect(await screen.findByText(new RegExp(`Last agent cycle: review mode, ${label},`))).toBeInTheDocument();
  });

  it("a stalled 'running' cycle says it never finished instead of 'running'", async () => {
    vi.spyOn(api, "getAgenticApprovals").mockResolvedValue(
      view({
        last_cycle: cycle({
          status: "running",
          launched_by: null,
          started_at: new Date(Date.now() - 3 * 3_600_000).toISOString(),
          finished_at: null,
          stalled: true,
        }),
      })
    );
    render(<PendingApprovalsSection refreshToken={0} />);
    const notice = await screen.findByTestId("cycle-stalled");
    expect(notice).toHaveTextContent(
      "Last agent cycle (launcher unknown, started 3h ago) never finished — it was likely interrupted."
    );
    expect(screen.queryByText(/Agent cycle running/)).not.toBeInTheDocument();
  });

  it("a fresh 'running' cycle still says running", async () => {
    vi.spyOn(api, "getAgenticApprovals").mockResolvedValue(
      view({ last_cycle: cycle({ status: "running", finished_at: null, stalled: false }) })
    );
    render(<PendingApprovalsSection refreshToken={0} />);
    expect(await screen.findByText(/Agent cycle running \(timer, started/)).toBeInTheDocument();
    expect(screen.queryByTestId("cycle-stalled")).not.toBeInTheDocument();
  });

  it("a background reload keeps the existing data on screen (no flicker)", async () => {
    const spy = vi.spyOn(api, "getAgenticApprovals");
    const { rerender } = render(<PendingApprovalsSection refreshToken={0} />);
    expect(await screen.findByText("2 waiting")).toBeInTheDocument();

    // Next fetch never resolves: the card must keep showing the old data.
    spy.mockImplementation(() => new Promise<AgenticApprovals>(() => {}));
    const callsBefore = spy.mock.calls.length;
    rerender(<PendingApprovalsSection refreshToken={1} />);
    await waitFor(() => expect(spy.mock.calls.length).toBeGreaterThan(callsBefore));
    expect(screen.getByText("2 waiting")).toBeInTheDocument();
    expect(screen.getByTestId("approval-mock-appr-1")).toBeInTheDocument();
    expect(document.querySelector(".skeleton")).toBeNull();
  });
});
