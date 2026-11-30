/**
 * sweep-fixes-webapp sw049: the journal fetched one retrospective record per
 * closed trade all at once (up to 50) and never recorded failed ids. It now
 * caps concurrency and attempts each id once.
 */
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { RetrospectiveJournal } from "./RetrospectiveJournal";
import { api } from "../api/client";
import type { PaperBrokerClosedTrade, RetrospectiveTradeRecord } from "../api/types";
import { MOCK_RETROSPECTIVE_TRADES } from "../api/mock";

const N = 12;
function trade(id: number): PaperBrokerClosedTrade {
  return {
    trade_id: id,
    strategy_id: "main_pipeline",
    pilot_id: null,
    experiment_arm: null,
    symbol: `S${id}`,
    side: "BUY",
    qty: 1,
    entry_ts: "2026-11-01T15:00:00Z",
    entry_price: 10,
    exit_ts: "2026-11-02T15:00:00Z",
    exit_price: 11,
    commission: 1,
    realized_pnl: 1,
    realized_pnl_pct: 0.1,
  } as PaperBrokerClosedTrade;
}

describe("RetrospectiveJournal retrospective fetch cap", () => {
  let active = 0;
  let maxActive = 0;
  const calls: number[] = [];
  const resolvers: Array<() => void> = [];

  beforeEach(() => {
    active = 0;
    maxActive = 0;
    calls.length = 0;
    resolvers.length = 0;
    vi.spyOn(api, "getPaperBrokerClosedTrades").mockResolvedValue(
      Array.from({ length: N }, (_, i) => trade(i + 1))
    );
    vi.spyOn(api, "getRetrospectiveTrade").mockImplementation((id: number) => {
      calls.push(id);
      active += 1;
      maxActive = Math.max(maxActive, active);
      return new Promise<RetrospectiveTradeRecord>((resolve, reject) => {
        resolvers.push(() => {
          active -= 1;
          if (id === 3) reject(new Error("boom"));
          else resolve({ ...MOCK_RETROSPECTIVE_TRADES[0], trade_id: id });
        });
      });
    });
  });
  afterEach(() => vi.restoreAllMocks());

  it("never runs more than 4 requests at once, fetches each id once, and tolerates a failed id", async () => {
    render(
      <MemoryRouter>
        <RetrospectiveJournal />
      </MemoryRouter>
    );
    await waitFor(() => expect(calls.length).toBeGreaterThan(0));
    // Drain: resolve whatever is in flight until every id has been requested.
    for (let i = 0; i < 200 && (calls.length < N || resolvers.length > 0); i++) {
      const r = resolvers.shift();
      if (r) r();
      await new Promise((res) => setTimeout(res, 5));
    }
    expect(maxActive).toBeLessThanOrEqual(4);
    expect([...calls].sort((a, b) => a - b)).toEqual(Array.from({ length: N }, (_, i) => i + 1));
    expect(calls.filter((id) => id === 3)).toHaveLength(1);
    expect(screen.queryByText(/Something went wrong/i)).not.toBeInTheDocument();
  });
});
