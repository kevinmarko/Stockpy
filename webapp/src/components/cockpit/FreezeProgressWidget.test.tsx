import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { FreezeProgressWidget } from "./FreezeProgressWidget";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { FreezeStatusAvailable, ReadinessResponse } from "../../api/types";
import { MOCK_READINESS, MOCK_READINESS_UNAVAILABLE } from "../../api/mock";
import { failed, makeCockpitData, ok, quietApprovals } from "./cockpitTestFixtures";

function renderWith(data: CockpitData) {
  return render(
    <MemoryRouter>
      <FreezeProgressWidget data={data} />
    </MemoryRouter>
  );
}

describe("FreezeProgressWidget", () => {
  it("in progress (MOCK_READINESS): N / target, low-sample labels, excluded trade with its reason, unmarked note, burn-in days", () => {
    renderWith(makeCockpitData());
    expect(screen.getByTestId("freeze-count")).toHaveTextContent("7 / 50");
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuemax", "50");
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "7");
    expect(screen.getByTestId("freeze-verdict")).toHaveTextContent("43 more to the target of 50");
    expect(screen.queryByText(/frozen|feature freeze/i)).not.toBeInTheDocument();
    expect(screen.getByText("Win rate · low sample (n=7)")).toBeInTheDocument();
    expect(screen.getByText("Realized P&L · low sample (n=7)")).toBeInTheDocument();
    expect(screen.getByText("57.1%")).toBeInTheDocument();
    expect(screen.getByTestId("freeze-excluded")).toHaveTextContent("SPY");
    expect(screen.getByTestId("freeze-excluded")).toHaveTextContent("leaked into the daemon universe");
    expect(screen.getByTestId("freeze-unmarked")).toHaveTextContent("1 unmarked");
    expect(screen.getByTestId("freeze-open")).toHaveTextContent("3 open pipeline positions: AAPL, MSFT, NVDA");
    expect(screen.getByTestId("freeze-burnin")).toHaveTextContent("3 / 10 days");
    // MOCK_READINESS's track-record block is unavailable -> its reason, not a day count.
    expect(screen.getByTestId("freeze-track-record")).toHaveTextContent(
      "unavailable — PAPER_TRADING_START_DATE is not set"
    );
    expect(screen.getByText(/feature_freeze_status\.py/)).toBeInTheDocument();
  });

  it("unavailable (MOCK_READINESS_UNAVAILABLE): 'Track record unavailable — <reason>', never 0/50", () => {
    renderWith(makeCockpitData({ readiness: ok(MOCK_READINESS_UNAVAILABLE) }));
    expect(screen.getByTestId("freeze-unavailable")).toHaveTextContent(
      "Track record unavailable — the paper_closed_trades table does not exist"
    );
    expect(screen.queryByTestId("freeze-count")).not.toBeInTheDocument();
    expect(screen.queryByText(/0 \/ 50/)).not.toBeInTheDocument();
    expect(screen.queryByRole("progressbar")).not.toBeInTheDocument();
    expect(screen.getByTestId("freeze-track-record")).toHaveTextContent("unavailable —");
  });

  it("a failed /readiness read is unavailable with the error; burn-in still renders from its own source", () => {
    renderWith(makeCockpitData({ readiness: failed("HTTP 502") }));
    expect(screen.getByTestId("freeze-unavailable")).toHaveTextContent("Track record unavailable — HTTP 502");
    expect(screen.getByTestId("freeze-track-record")).toHaveTextContent("unknown — HTTP 502");
    expect(screen.getByTestId("freeze-burnin")).toHaveTextContent("3 / 10 days");
  });

  it("target reached with a full sample: no low-sample label, target-reached wording, track-record days", () => {
    const freeze = MOCK_READINESS.freeze as FreezeStatusAvailable;
    const r: ReadinessResponse = {
      ...MOCK_READINESS,
      freeze: {
        ...freeze,
        closed_pipeline_trades: 51,
        freeze_can_end: true,
        excluded_pipeline_trades: [],
        quality: { error: "sector lookup failed" },
      },
      track_record: {
        available: true, reason: null, start_date: "2026-10-01", gate_days: 90, days_elapsed: 48,
        days_remaining: 42, gate_met: false, go_live_date: null, note: "",
      },
    };
    renderWith(makeCockpitData({ readiness: ok(r) }));
    expect(screen.getByTestId("freeze-count")).toHaveTextContent("51 / 50");
    expect(screen.getByTestId("freeze-verdict")).toHaveTextContent("Target of 50 reached");
    expect(screen.getByText("Win rate")).toBeInTheDocument();
    expect(screen.queryByText(/low sample/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("freeze-excluded")).not.toBeInTheDocument();
    expect(screen.getByText("Quality report unavailable — sector lookup failed")).toBeInTheDocument();
    expect(screen.getByTestId("freeze-track-record")).toHaveTextContent("48 / 90 days");
  });

  it("null win rate / P&L render 'unavailable', never 0", () => {
    const freeze = MOCK_READINESS.freeze as FreezeStatusAvailable;
    const r: ReadinessResponse = {
      ...MOCK_READINESS,
      freeze: { ...freeze, closed_pipeline_trades: 0, win_rate: null, total_realized_pnl: null },
    };
    renderWith(makeCockpitData({ readiness: ok(r) }));
    expect(screen.getAllByText("unavailable")).toHaveLength(2);
    expect(screen.queryByText("0.0%")).not.toBeInTheDocument();
  });

  it("burn-in: Reviewer never ran -> 'not started'; approvals failed -> unknown with the reason", () => {
    const { unmount } = renderWith(makeCockpitData({ approvals: ok({ ...quietApprovals(), burnin: null }) }));
    expect(screen.getByTestId("freeze-burnin")).toHaveTextContent("not started — the Reviewer has not run yet");
    unmount();
    renderWith(makeCockpitData({ approvals: failed("HTTP 500") }));
    expect(screen.getByTestId("freeze-burnin")).toHaveTextContent("unknown — HTTP 500");
  });

  it("a failed open-positions read renders 'unavailable — <reason>', never '0 open pipeline positions'", () => {
    const freeze = MOCK_READINESS.freeze as FreezeStatusAvailable;
    const r: ReadinessResponse = {
      ...MOCK_READINESS,
      freeze: { ...freeze, open_pipeline_positions: null, open_positions_error: "RuntimeError: db locked" },
    };
    renderWith(makeCockpitData({ readiness: ok(r) }));
    expect(screen.getByTestId("freeze-open-unavailable")).toHaveTextContent(
      "Open pipeline positions unavailable — RuntimeError: db locked"
    );
    expect(screen.getByTestId("freeze-open")).not.toHaveTextContent(/^0 open/);
  });

  it("low-sample label uses the trades WITH measured P&L, not all closed trades", () => {
    const freeze = MOCK_READINESS.freeze as FreezeStatusAvailable;
    const r: ReadinessResponse = {
      ...MOCK_READINESS,
      // 12 closed, but only 3 have a measured P&L: win rate rests on n=3.
      freeze: { ...freeze, closed_pipeline_trades: 12, unmeasured_pnl_trades: 9, win_rate: 0.6667 },
    };
    renderWith(makeCockpitData({ readiness: ok(r) }));
    expect(screen.getByText("Win rate · low sample (n=3)")).toBeInTheDocument();
    expect(screen.getByText("Realized P&L · low sample (n=3)")).toBeInTheDocument();
  });
});
