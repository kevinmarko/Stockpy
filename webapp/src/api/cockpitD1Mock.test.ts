// Phase D1 mock fixtures (GET /data/account, GET /pilots/{id}/trades) and the
// D2 additions made while wiring the UI (99 % VaR book, PIT-audit 422s) must
// match what the real backend can send — a mock that can't happen trains the
// UI on shapes the backend never produces.
import { describe, expect, it } from "vitest";
import {
  MOCK_DATA_ACCOUNT_STALE,
  MOCK_PILOTS_WITHOUT_TRADES,
  MOCK_VAR_ES,
  MOCK_VAR_ES_99,
  mockApi,
  mockDataAccount,
  mockPilotTrades,
} from "./mock";
import { ApiError } from "./types";

const close = (a: number, b: number) => expect(Math.abs(a - b)).toBeLessThan(1e-6);

describe("GET /data/account mock", () => {
  it("is GET /portfolio's snapshot re-shaped as AccountSnapshot.to_dict() (positions keyed by symbol)", async () => {
    const [acct, port] = await Promise.all([mockApi.getDataAccount(), mockApi.getPortfolio()]);
    expect(acct.fetched_at).toBe(port.fetched_at);
    expect(acct.total_equity).toBe(port.total_equity);
    expect(acct.buying_power).toBe(port.buying_power);
    expect(Object.keys(acct.positions).sort()).toEqual(port.positions.map((p) => p.symbol).sort());
    for (const p of port.positions) {
      const a = acct.positions[p.symbol];
      expect(a.symbol).toBe(p.symbol);
      expect(a.quantity).toBe(p.qty);
      expect(a.average_cost).toBe(p.avg_cost);
      // The mock has no per-position dividend data: unknown, not $0.
      expect(a.dividends_received).toBeNull();
    }
  });

  it("the stale fixture is past the 20 h window and its NaN-cleaned price is null", () => {
    const ageH = (Date.now() - Date.parse(MOCK_DATA_ACCOUNT_STALE.fetched_at)) / 3_600_000;
    expect(ageH).toBeGreaterThan(20);
    expect(MOCK_DATA_ACCOUNT_STALE.positions["DUK"].current_price).toBeNull();
    expect(MOCK_DATA_ACCOUNT_STALE.positions["DUK"].market_value).toBeNull();
  });

  it("mockDataAccount accepts an explicit fetched_at", () => {
    expect(mockDataAccount("2026-01-01T00:00:00+00:00").fetched_at).toBe("2026-01-01T00:00:00+00:00");
  });
});

describe("GET /pilots/{id}/trades mock", () => {
  it("is most-recent-last, ENTER/EXIT/REWEIGHT only, no sector field, 6-dp deltas", () => {
    const trail = mockPilotTrades("trend-following");
    expect(trail.length).toBeGreaterThan(10);
    for (let i = 1; i < trail.length; i++) {
      expect(Date.parse(trail[i].date)).toBeGreaterThanOrEqual(Date.parse(trail[i - 1].date));
    }
    for (const t of trail) {
      expect(["ENTER", "EXIT", "REWEIGHT"]).toContain(t.side);
      expect(t).not.toHaveProperty("sector");
      close(t.weight_delta, +t.weight_delta.toFixed(6));
    }
    // Inside the backend's 30-day window.
    expect(Date.now() - Date.parse(trail[0].date)).toBeLessThan(30 * 86_400_000);
  });

  it("GET /pilots/{id}'s recent_trades is the last 10 of the same trail", async () => {
    const detail = await mockApi.getPilot("trend-following");
    expect(detail.recent_trades).toEqual(mockPilotTrades("trend-following").slice(-10));
  });

  it("a Pilot with no recorded change is [] in both places (the honest empty case)", async () => {
    for (const id of MOCK_PILOTS_WITHOUT_TRADES) {
      expect(await mockApi.getPilotTrades(id)).toEqual([]);
      expect((await mockApi.getPilot(id)).recent_trades).toEqual([]);
    }
  });

  it("honors limit (keeps the newest) and 404s on an unknown Pilot", async () => {
    const last3 = await mockApi.getPilotTrades("trend-following", 3);
    expect(last3).toEqual(mockPilotTrades("trend-following").slice(-3));
    await expect(mockApi.getPilotTrades("does-not-exist")).rejects.toMatchObject({ status: 404 });
  });
});

describe("MOCK_VAR_ES_99", () => {
  it("dollars are return x market value and the 99 % losses are deeper than the 95 % ones", () => {
    const port = MOCK_VAR_ES_99.portfolio!;
    close(port.var_dollars, port.var_return * port.covered_market_value);
    close(port.es_dollars, port.es_return * port.covered_market_value);
    expect(port.var_return).toBeLessThan(MOCK_VAR_ES.portfolio!.var_return); // signed: deeper = more negative
    expect(port.es_return).toBeLessThanOrEqual(port.var_return);
    MOCK_VAR_ES_99.positions.forEach((p, i) => {
      close(p.var_dollars, p.var_return * p.market_value);
      close(p.es_dollars, p.es_return * p.market_value);
      expect(p.es_return).toBeLessThanOrEqual(p.var_return);
      expect(p.var_return).toBeLessThan(MOCK_VAR_ES.positions[i].var_return);
    });
  });

  it("mockApi serves it for confidence 0.99", async () => {
    const r = await mockApi.getRiskVarEs(0.99);
    expect(r.portfolio?.var_return).toBe(MOCK_VAR_ES_99.portfolio!.var_return);
  });
});

describe("GET /validation/pit-audit mock 422s", () => {
  it("rejects a malformed symbol or date with 422, like the backend", async () => {
    await expect(mockApi.getPitAudit("not a ticker!", "2026-11-18")).rejects.toBeInstanceOf(ApiError);
    await expect(mockApi.getPitAudit("not a ticker!", "2026-11-18")).rejects.toMatchObject({ status: 422 });
    await expect(mockApi.getPitAudit("AAPL", "11/18/2026")).rejects.toMatchObject({
      status: 422,
      message: "date must be YYYY-MM-DD",
    });
  });
});
