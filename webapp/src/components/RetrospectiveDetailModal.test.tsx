import { render, screen, waitFor, act, cleanup } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import { MOCK_RETROSPECTIVE_TRADES } from "../api/mock";
import type { RetrospectiveTradeRecord } from "../api/types";
import { RetrospectiveDetailModal } from "./RetrospectiveDetailModal";

vi.mock("../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../api/client")>();
  return { ApiError: actual.ApiError, api: { getRetrospectiveTrade: vi.fn() } };
});

function rec(id: number, symbol: string): RetrospectiveTradeRecord {
  return { ...MOCK_RETROSPECTIVE_TRADES[0], trade_id: id, symbol };
}

describe("RetrospectiveDetailModal", () => {
  beforeEach(() => { vi.mocked(api.getRetrospectiveTrade).mockReset(); });
  afterEach(() => cleanup());

  it("a stale response for an earlier trade id never overwrites the current trade", async () => {
    let resolveFirst: (r: RetrospectiveTradeRecord) => void = () => {};
    vi.mocked(api.getRetrospectiveTrade).mockImplementation((id: number) =>
      id === 1
        ? new Promise<RetrospectiveTradeRecord>((res) => { resolveFirst = res; })
        : Promise.resolve(rec(2, "MSFT"))
    );
    const { rerender } = render(<RetrospectiveDetailModal isOpen tradeId={1} onClose={() => {}} />);
    rerender(<RetrospectiveDetailModal isOpen tradeId={2} onClose={() => {}} />);
    expect(await screen.findByText("MSFT")).toBeInTheDocument();
    await act(async () => { resolveFirst(rec(1, "AAPL")); await Promise.resolve(); });
    expect(screen.queryByText("AAPL")).toBeNull();
    expect(screen.getByText("MSFT")).toBeInTheDocument();
  });

  it("clears the previous trade while the next one loads", async () => {
    let resolveSecond: (r: RetrospectiveTradeRecord) => void = () => {};
    vi.mocked(api.getRetrospectiveTrade).mockImplementation((id: number) =>
      id === 1 ? Promise.resolve(rec(1, "AAPL")) : new Promise<RetrospectiveTradeRecord>((res) => { resolveSecond = res; })
    );
    const { rerender } = render(<RetrospectiveDetailModal isOpen tradeId={1} onClose={() => {}} />);
    expect(await screen.findByText("AAPL")).toBeInTheDocument();
    rerender(<RetrospectiveDetailModal isOpen tradeId={2} onClose={() => {}} />);
    await waitFor(() => expect(screen.queryByText("AAPL")).toBeNull());
    await act(async () => { resolveSecond(rec(2, "MSFT")); await Promise.resolve(); });
    expect(await screen.findByText("MSFT")).toBeInTheDocument();
  });
});

describe("RetrospectiveDetailModal — M1-withheld trip", () => {
  beforeEach(() => { vi.mocked(api.getRetrospectiveTrade).mockReset(); });
  afterEach(() => cleanup());

  it("renders a withheld record (null outcome) without crashing and never shows a P&L", async () => {
    const withheld = MOCK_RETROSPECTIVE_TRADES.find((t) => t.outcome_withheld) as RetrospectiveTradeRecord;
    expect(withheld).toBeDefined();
    expect(withheld.realized_pnl).toBeNull();
    vi.mocked(api.getRetrospectiveTrade).mockResolvedValue(withheld);
    render(<RetrospectiveDetailModal isOpen tradeId={withheld.trade_id} onClose={() => {}} />);
    const pnl = await screen.findByTestId("retro-realized-pnl");
    expect(pnl).toHaveTextContent("withheld");
    expect(pnl.textContent).not.toMatch(/\$|NaN/);
    expect(screen.getByTestId("retro-outcome-withheld")).toHaveTextContent(withheld.outcome_withheld as string);
    expect(screen.getAllByText("Withheld").length).toBe(2); // MAE and MFE tiles
    expect(screen.queryByText("Evaluation data unavailable")).toBeNull();
  });
});
