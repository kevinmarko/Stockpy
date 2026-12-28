// Phase D2 mock fixtures must be internally consistent, the way the real
// helpers compute them (pilots/var_es.py, pilots/pit_validation.py,
// pilots/agentic_holdings.py) — a mock that can't happen trains the UI on
// shapes the backend never sends.
import { describe, expect, it } from "vitest";
import {
  MOCK_AGENTIC_HOLDINGS,
  MOCK_PIT_COVERAGE,
  MOCK_VAR_ES,
  MOCK_VAR_ES_UNAVAILABLE,
  mockApi,
  mockPitAudit,
} from "./mock";

const close = (a: number, b: number) => expect(Math.abs(a - b)).toBeLessThan(1e-6);

describe("MOCK_VAR_ES", () => {
  it("dollars are return x market value; weights renormalize over measured positions only", () => {
    const covered = MOCK_VAR_ES.positions.reduce((s, p) => s + p.market_value, 0);
    for (const p of MOCK_VAR_ES.positions) {
      close(p.var_dollars, p.var_return * p.market_value);
      close(p.es_dollars, p.es_return * p.market_value);
      close(p.weight ?? NaN, p.market_value / covered);
      // Signed like validation/var_es.py: a loss is negative, ES is the tail
      // mean so it sits at or below VaR.
      expect(p.var_return).toBeLessThan(0);
      expect(p.es_return).toBeLessThanOrEqual(p.var_return);
    }
    const port = MOCK_VAR_ES.portfolio!;
    close(port.covered_market_value, covered);
    const total = covered + MOCK_VAR_ES.unavailable.reduce((s, u) => s + (u.market_value ?? 0), 0);
    close(port.total_market_value, total);
    close(port.coverage_fraction ?? NaN, covered / total);
    close(port.var_dollars, port.var_return * covered);
    close(port.es_dollars, port.es_return * covered);
    expect(port.n_included).toBe(MOCK_VAR_ES.positions.length);
    expect(port.n_positions).toBe(MOCK_VAR_ES.positions.length + MOCK_VAR_ES.unavailable.length);
  });

  it("a stale position bounds the portfolio window (the backend inner-joins the measured series)", () => {
    const port = MOCK_VAR_ES.portfolio!;
    const stale = MOCK_VAR_ES.positions.filter((p) => p.stale_last_bar_date);
    expect(stale.length).toBeGreaterThan(0);
    for (const p of stale) {
      expect(p.window_end).toBe(p.stale_last_bar_date);
      expect(port.window_end! <= p.stale_last_bar_date!).toBe(true);
    }
    for (const p of MOCK_VAR_ES.positions) expect(port.window_end! <= p.window_end!).toBe(true);
  });

  it("the unavailable fixture has no numbers at all, only a reason", () => {
    expect(MOCK_VAR_ES_UNAVAILABLE.available).toBe(false);
    expect(MOCK_VAR_ES_UNAVAILABLE.reason).toBeTruthy();
    expect(MOCK_VAR_ES_UNAVAILABLE.portfolio).toBeNull();
    expect(MOCK_VAR_ES_UNAVAILABLE.positions).toEqual([]);
  });

  it("mockApi echoes the requested confidence and lookback", async () => {
    const r = await mockApi.getRiskVarEs(0.99, 504);
    expect(r.confidence).toBe(0.99);
    expect(r.lookback).toBe(504);
  });
});

describe("MOCK_PIT_COVERAGE / mockPitAudit", () => {
  it("dated-row total equals the per-symbol sum", () => {
    const sum = MOCK_PIT_COVERAGE.rows.reduce((s, r) => s + (r.pit_rows ?? 0), 0);
    expect(MOCK_PIT_COVERAGE.rows_with_report_date).toBe(sum);
    expect(MOCK_PIT_COVERAGE.n_symbols).toBe(MOCK_PIT_COVERAGE.rows.length);
  });

  it("PASS when the report predates the decision, FAIL after it, UNVERIFIABLE for an unknown symbol", () => {
    // Live shapes: fields_checked is [] (audit_from_historical_store passes
    // None) and the stored report_date column is the source key.
    const pass = mockPitAudit("AAPL", "2026-11-18");
    expect(pass.fields_checked).toEqual([]);
    expect(pass.report_date_source_key).toBe("report_date");
    expect(pass.reason).toMatch(/no look-ahead detected/);
    expect(mockPitAudit("aapl", "2026-11-18").verdict).toBe("PASS");
    const fail = mockPitAudit("AAPL", "2026-01-02");
    expect(fail.verdict).toBe("FAIL");
    expect(fail.passed).toBe(false);
    // The quarter had ended but the row was cached two days later: not proven public.
    const early = mockPitAudit("AAPL", "2026-11-01");
    expect(early.verdict).toBe("UNVERIFIABLE");
    expect(early.passed).toBe(false);
    expect(early.report_date).toBe("2026-10-30");
    const unk = mockPitAudit("ZZZZ", "2026-11-18");
    expect(unk.verdict).toBe("UNVERIFIABLE");
    expect(unk.passed).toBe(false);
    expect(unk.report_date).toBeNull();
  });
});

describe("MOCK_AGENTIC_HOLDINGS", () => {
  it("counts match the rows and a skipped row says why", () => {
    expect(MOCK_AGENTIC_HOLDINGS.n_positions).toBe(MOCK_AGENTIC_HOLDINGS.positions.length);
    expect(MOCK_AGENTIC_HOLDINGS.n_evaluable).toBe(
      MOCK_AGENTIC_HOLDINGS.positions.filter((p) => p.evaluable).length
    );
    for (const p of MOCK_AGENTIC_HOLDINGS.positions) {
      expect(p.evaluable).toBe(p.skip_reason === null);
      if (p.quantity !== null && p.current_price !== null) {
        close(p.market_value ?? NaN, p.quantity * p.current_price);
      }
    }
    // Stale but still read by the daemon: at (not over) the limit.
    expect(MOCK_AGENTIC_HOLDINGS.stale).toBe(true);
    expect(MOCK_AGENTIC_HOLDINGS.used_by_daemon).toBe(true);
    expect(MOCK_AGENTIC_HOLDINGS.age_hours).toBeLessThanOrEqual(MOCK_AGENTIC_HOLDINGS.max_age_hours!);
  });
});
