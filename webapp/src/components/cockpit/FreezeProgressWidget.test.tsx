import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { describe, expect, it } from "vitest";
import { FreezeProgressWidget } from "./FreezeProgressWidget";
import type { CockpitData } from "../../hooks/useCockpitData";
import type { FreezeStatusAvailable, ReadinessResponse } from "../../api/types";
import {
  MOCK_READINESS,
  MOCK_READINESS_INDEPENDENCE_UNAVAILABLE,
  MOCK_READINESS_QUALITY_ERROR,
  MOCK_READINESS_UNAVAILABLE,
} from "../../api/mock";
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
    // Native <progress> with a <label for>, not a div with ARIA attributes.
    const bar = screen.getByLabelText("Closed pipeline trades toward the target");
    expect(bar.tagName).toBe("PROGRESS");
    expect(bar).toHaveAttribute("max", "50");
    expect(bar).toHaveAttribute("value", "7");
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
    expect(screen.queryByTestId("freeze-details")).not.toBeInTheDocument();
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

  it("expanded detail (MOCK_READINESS): independence, holding buckets, close reasons, top sector, Kelly pace, entry costs", () => {
    renderWith(makeCockpitData());
    expect(screen.getByTestId("freeze-independence")).toHaveTextContent("effective N 6.1 of n=7 (6 entry sessions, 95% CI 4.2–7.0)");
    expect(screen.getByTestId("freeze-holding")).toHaveTextContent("<1d: 1 · 1-3d: 2 · 3-7d: 3 · >=7d: 1");
    expect(screen.getByTestId("freeze-close-reasons")).toHaveTextContent("RISK REDUCE 4 · SELL 3");
    expect(screen.getByTestId("freeze-top-sector")).toHaveTextContent("Technology 100% of open cost basis");
    expect(screen.getByTestId("freeze-kelly-pace")).toHaveTextContent("projected 2027-01-06, 1.75/week");
    expect(screen.getByTestId("freeze-entry-costs")).toHaveTextContent("1 open position: realized P&L will be gross");
    expect(screen.getByLabelText("Kelly sample trades")).toHaveAttribute("value", "30");
  });

  it("independence with a null effective N shows '—' and the reason, never a number", () => {
    renderWith(makeCockpitData({ readiness: ok(MOCK_READINESS_INDEPENDENCE_UNAVAILABLE) }));
    const t = screen.getByTestId("freeze-independence");
    expect(t).toHaveTextContent("— effective N unknown for 3 trades");
    expect(t).toHaveTextContent("only 1 entry session");
    expect(t).not.toHaveTextContent(/effective N \d/);
  });

  it("quality {error}: every quality-derived row is '—' with the error; kelly pace falls back to its reason; null entry costs is '—'", () => {
    renderWith(makeCockpitData({ readiness: ok(MOCK_READINESS_QUALITY_ERROR) }));
    expect(screen.getByTestId("freeze-independence")).toHaveTextContent("— (quality report unavailable)");
    expect(screen.getByTestId("freeze-holding")).toHaveTextContent("— unavailable: RuntimeError: sector lookup failed");
    expect(screen.getByTestId("freeze-close-reasons")).toHaveTextContent("— unavailable:");
    expect(screen.getByTestId("freeze-top-sector")).toHaveTextContent("— unavailable:");
    expect(screen.getByTestId("freeze-kelly-pace")).toHaveTextContent("— pace is 0");
    expect(screen.getByTestId("freeze-kelly-pace")).not.toHaveTextContent("projected");
    expect(screen.getByTestId("freeze-entry-costs")).toHaveTextContent("— (not reported)");
  });

  it("an unknown Kelly sample draws no bar", () => {
    const freeze = MOCK_READINESS.freeze as FreezeStatusAvailable;
    const r: ReadinessResponse = {
      ...MOCK_READINESS,
      freeze: { ...freeze, kelly_pace: { status: "unavailable", reason: "read failed", kelly_min_trades: null, n_sample: null, trades_needed: null, trades_per_week: null, projected_date: null } },
    };
    renderWith(makeCockpitData({ readiness: ok(r) }));
    expect(screen.queryByLabelText("Kelly sample trades")).not.toBeInTheDocument();
    expect(screen.getByTestId("freeze-kelly-progress-text")).toHaveTextContent("—");
  });
});
