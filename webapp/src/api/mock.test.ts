/**
 * mock.test.ts — offline, deterministic contract tests for the mock API layer.
 *
 * These pin two things:
 *  1. Shape parity — every object the mock returns carries the fields its
 *     `types.ts` interface requires, so `VITE_USE_MOCK=false` (the live client,
 *     which is shape-identical) can't silently diverge from what screens read.
 *  2. Honesty (CONSTRAINT #4 / webapp/README.md) — the two deliberately-honest
 *     fixtures stay honest: `momentum-burst` reports `deployable=false`, and
 *     `value-quality` reports `curve: null` with a `reason`. We assert the
 *     honest states; we never loosen them.
 *
 * Mock layer only — no network, no live API.
 */

import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { mockApi, MOCK_PORTFOLIO_UNPRICED } from "./mock";
import { ApiError, ForecastBackfillConflictError, JobConflictError } from "./types";
import type {
  CurvePoint,
  Headline,
  Holding,
  PerfRange,
  PilotSummary,
  PortfolioPositionView,
  TunablesResponse,
} from "./types";

const CATEGORIES = [
  "Momentum",
  "Mean Reversion",
  "Factor",
  "Blend",
  "Macro",
  "Risk",
  "Sentiment",
  "Forecast",
  "Options",
];

const RANGES: PerfRange[] = ["1W", "1M", "3M", "6M", "1Y", "2Y"];

function expectHeadline(hd: Headline) {
  // Numeric-or-null metrics — honesty means null, never a fabricated 0.
  for (const k of ["sharpe", "dsr", "pbo", "max_drawdown"] as const) {
    expect(hd, `headline.${k}`).toHaveProperty(k);
    expect(hd[k] === null || typeof hd[k] === "number").toBe(true);
  }
  expect(typeof hd.deployable).toBe("boolean");
}

function expectCurvePoint(pt: CurvePoint) {
  expect(typeof pt.date).toBe("string");
  expect(typeof pt.value).toBe("number");
  expect(Number.isFinite(pt.value)).toBe(true);
}

function expectHolding(h: Holding) {
  expect(typeof h.symbol).toBe("string");
  expect(typeof h.name).toBe("string");
  expect(typeof h.sector).toBe("string");
  expect(typeof h.weight).toBe("number");
  expect(typeof h.score).toBe("number");
  expect(h.price === null || typeof h.price === "number").toBe(true);
  expect(h.meta_label_composite === null || typeof h.meta_label_composite === "number").toBe(true);
}

describe("mock API — /pilots list contract", () => {
  it("every PilotSummary carries all PilotSummary fields", async () => {
    const pilots = await mockApi.listPilots();
    expect(pilots.length).toBeGreaterThan(0);
    for (const p of pilots as PilotSummary[]) {
      expect(typeof p.id).toBe("string");
      expect(typeof p.name).toBe("string");
      expect(CATEGORIES).toContain(p.category);
      expect(typeof p.description).toBe("string");
      expect(typeof p.holdings_count).toBe("number");
      expect(typeof p.long_only).toBe("boolean");
      // Follow-a-Pilot was removed: the popularity/followability proxies are
      // gone from the contract, never re-derived.
      expect(p).not.toHaveProperty("aum_proxy");
      expect(p).not.toHaveProperty("followers_proxy");
      expect(p).not.toHaveProperty("followable");
      expectHeadline(p.headline);
    }
  });
});

describe("mock API — /pilots/{id} detail contract", () => {
  it("detail extends the summary and adds holdings/sector/trades/as_of", async () => {
    const detail = await mockApi.getPilot("trend-following");
    // Inherited PilotSummary fields (PilotDetail extends PilotSummary).
    expect(detail.id).toBe("trend-following");
    expect(typeof detail.holdings_count).toBe("number");
    expect(typeof detail.long_only).toBe("boolean");
    expectHeadline(detail.headline);
    // Detail-only fields.
    expect(Array.isArray(detail.holdings)).toBe(true);
    expect(detail.holdings.length).toBeGreaterThan(0);
    detail.holdings.forEach(expectHolding);
    expect(Array.isArray(detail.sector_allocation)).toBe(true);
    for (const s of detail.sector_allocation) {
      expect(typeof s.sector).toBe("string");
      expect(typeof s.weight).toBe("number");
    }
    expect(Array.isArray(detail.recent_trades)).toBe(true);
    for (const t of detail.recent_trades) {
      expect(["ENTER", "EXIT", "REWEIGHT"]).toContain(t.side);
      expect(typeof t.weight_delta).toBe("number");
    }
    expect(detail.as_of === null || typeof detail.as_of === "string").toBe(true);
  });

  it("holdings_count matches the actual holdings array length", async () => {
    const detail = await mockApi.getPilot("multifactor");
    expect(detail.holdings_count).toBe(detail.holdings.length);
  });

  it("throws an ApiError(404) for an unknown pilot id", async () => {
    await expect(mockApi.getPilot("does-not-exist")).rejects.toBeInstanceOf(
      ApiError
    );
    await expect(mockApi.getPilot("does-not-exist")).rejects.toMatchObject({
      status: 404,
    });
  });
});

describe("mock API — /pilots/{id}/performance contract", () => {
  it("a deployable pilot returns range/metrics/curve/benchmark", async () => {
    const perf = await mockApi.getPerformance("trend-following", "1M");
    expect(perf.range).toBe("1M");
    // trend-following is a deployable mock pilot with a real curve, so
    // metrics is genuinely non-null here (see the honesty-fixtures block
    // below for the null-metrics case).
    expectHeadline(perf.metrics!);
    expect(Array.isArray(perf.curve)).toBe(true);
    perf.curve!.forEach(expectCurvePoint);
    // benchmark is present (either a curve or null) — the field must exist.
    expect(
      perf.benchmark === null || Array.isArray(perf.benchmark)
    ).toBe(true);
    // macro_benchmark (the SEPARATE SPY overlay) field must exist too; for a
    // multi-name pilot it's a real distinct curve.
    expect(
      perf.macro_benchmark === null || Array.isArray(perf.macro_benchmark)
    ).toBe(true);
    expect(Array.isArray(perf.macro_benchmark)).toBe(true);
    perf.macro_benchmark!.forEach(expectCurvePoint);
  });

  it("macro_benchmark is a SEPARATE series from benchmark (not an alias)", async () => {
    const perf = await mockApi.getPerformance("trend-following", "1Y");
    expect(Array.isArray(perf.benchmark)).toBe(true);
    expect(Array.isArray(perf.macro_benchmark)).toBe(true);
    // Distinct object identity and at least one differing value.
    expect(perf.macro_benchmark).not.toBe(perf.benchmark);
    const b = perf.benchmark!;
    const m = perf.macro_benchmark!;
    const anyDifferent = m.some(
      (pt, i) => b[i] === undefined || pt.value !== b[i].value
    );
    expect(anyDifferent).toBe(true);
  });

  it("macro_benchmark is null when the underlying already IS SPY (redundant)", async () => {
    // macd-trend models the honest redundancy case — no fabricated SPY overlay.
    const perf = await mockApi.getPerformance("macd-trend", "1Y");
    expect(Array.isArray(perf.curve)).toBe(true);
    expect(perf.macro_benchmark).toBeNull();
  });

  it("macro_benchmark_note is present (null or a string) alongside macro_benchmark", async () => {
    const perf = await mockApi.getPerformance("trend-following", "1Y");
    expect(
      perf.macro_benchmark_note === null ||
        typeof perf.macro_benchmark_note === "string"
    ).toBe(true);
  });

  it("returns the requested range for every PerfRange", async () => {
    for (const r of RANGES) {
      const perf = await mockApi.getPerformance("balanced-blend", r);
      expect(perf.range).toBe(r);
    }
  });
});

describe("mock API — honesty fixtures (must not be loosened)", () => {
  it("momentum-burst is NOT deployable and surfaces it honestly", async () => {
    const detail = await mockApi.getPilot("momentum-burst");
    expect(detail.headline.deployable).toBe(false);
    const perf = await mockApi.getPerformance("momentum-burst", "1Y");
    // momentum-burst has a real (failing) backtest, so metrics is non-null —
    // distinct from value-quality below, which has no backtest at all.
    expect(perf.metrics!.deployable).toBe(false);
  });

  it("value-quality has curve:null with a reason — never a fabricated line", async () => {
    const perf = await mockApi.getPerformance("value-quality", "1Y");
    expect(perf.curve).toBeNull();
    expect(perf.benchmark).toBeNull();
    expect(perf.macro_benchmark).toBeNull();
    expect(typeof perf.reason).toBe("string");
    expect(perf.reason!.length).toBeGreaterThan(0);
  });

  it("value-quality's headline reports null metrics, not fabricated zeros", async () => {
    const detail = await mockApi.getPilot("value-quality");
    expect(detail.headline.deployable).toBe(false);
    expect(detail.headline.sharpe).toBeNull();
    expect(detail.headline.dsr).toBeNull();
    expect(detail.headline.pbo).toBeNull();
    expect(detail.headline.max_drawdown).toBeNull();
  });
});

describe("mock API — settings sub-routes serve their OWN field set (not the general tunables one)", () => {
  // Regression guard: an earlier draft of getSentimentSettings/
  // getSectorSelectionSettings just returned the general mockTunables()
  // fixture verbatim, so the sentiment/sector-selection screens would render
  // the wrong ~30-field set in mock mode, and saving a real sentiment/
  // sector-selection key would be rejected as unknown_key (mockTunables()'s
  // TUNABLE_DEFS carries none of those keys).
  function fieldKeys(resp: { groups: { fields: { key: string }[] }[] }): Set<string> {
    return new Set(resp.groups.flatMap((g) => g.fields.map((f) => f.key)));
  }

  it("getSentimentSettings serves sentiment keys, not the general tunables set", async () => {
    const keys = fieldKeys(await mockApi.getSentimentSettings());
    expect(keys.has("SENTIMENT_INGESTION_ENABLED")).toBe(true);
    expect(keys.has("SECTOR_SELECTION_TOP_N")).toBe(false);
    expect(keys.has("KELLY_FRACTION")).toBe(false); // general-tunables-only key
  });

  it("getSectorSelectionSettings serves sector-selection keys, not the general tunables set", async () => {
    const keys = fieldKeys(await mockApi.getSectorSelectionSettings());
    expect(keys.has("SECTOR_SELECTION_TOP_N")).toBe(true);
    expect(keys.has("SENTIMENT_INGESTION_ENABLED")).toBe(false);
    expect(keys.has("KELLY_FRACTION")).toBe(false); // general-tunables-only key
  });

  it("updateSentimentSettings accepts a real sentiment key (not rejected as unknown_key)", async () => {
    const result = await mockApi.updateSentimentSettings({ SENTIMENT_INGESTION_ENABLED: true });
    expect(result.rejected).toEqual({});
    expect(result.written).toEqual({ SENTIMENT_INGESTION_ENABLED: true });
  });

  it("updateSectorSelectionSettings accepts a real sector-selection key (not rejected as unknown_key)", async () => {
    const result = await mockApi.updateSectorSelectionSettings({ SECTOR_SELECTION_TOP_N: 5 });
    expect(result.rejected).toEqual({});
    expect(result.written).toEqual({ SECTOR_SELECTION_TOP_N: 5 });
  });
});

describe("mock API — per-field liveness metadata parity", () => {
  const EDITORS = [
    "getTunables",
    "getSentimentSettings",
    "getSectorSelectionSettings",
    "getFmpSettings",
  ] as const;

  async function allFields(method: string) {
    const resp = await (mockApi as unknown as Record<string, () => Promise<TunablesResponse>>)[
      method
    ]();
    return { resp, fields: resp.groups.flatMap((g) => g.fields) };
  }

  it("every field on every editor carries a complete liveness object", async () => {
    for (const method of EDITORS) {
      const { fields } = await allFields(method);
      expect(fields.length).toBeGreaterThan(0);
      for (const f of fields) {
        expect(f.liveness, `${method}:${f.key}`).toBeDefined();
        expect(Object.keys(f.liveness!).sort()).toEqual([
          "applies",
          "capture_sites",
          "dangerous",
          "env_pinned",
          "restart_reason",
          "source",
        ]);
        expect(Array.isArray(f.liveness!.capture_sites)).toBe(true);
      }
    }
  });

  it("covers all four applies states across the fixtures, not just one", async () => {
    const seen = new Set<string>();
    for (const method of EDITORS) {
      const { fields } = await allFields(method);
      for (const f of fields) seen.add(f.liveness!.applies);
    }
    expect(seen).toEqual(
      new Set(["immediately", "next_daemon_restart", "no_effect", "env_pinned"]),
    );
  });

  it("flags exactly the five dangerous keys these editors expose", async () => {
    const dangerous = new Set<string>();
    for (const method of EDITORS) {
      const { fields } = await allFields(method);
      for (const f of fields) if (f.liveness!.dangerous) dangerous.add(f.key);
    }
    expect(dangerous).toEqual(
      new Set([
        "ADVISORY_ONLY",
        "DRY_RUN",
        "CORS_ALLOWED_ORIGINS",
        "FMP_BARS_ENABLED",
        "FMP_BARS_ADJUSTMENT",
      ]),
    );
  });

  it("a live-safe field reports [] capture sites — the measured answer, never null", async () => {
    const { fields } = await allFields("getTunables");
    const live = fields.filter((f) => f.liveness!.applies === "immediately");
    expect(live.length).toBeGreaterThan(0);
    for (const f of live) expect(f.liveness!.capture_sites).toEqual([]);
  });

  it("a restart-required field names the capture sites that justify the claim", async () => {
    const { fields } = await allFields("getTunables");
    const needsRestart = fields.filter((f) => f.liveness!.applies === "next_daemon_restart");
    expect(needsRestart.length).toBeGreaterThan(0);
    for (const f of needsRestart) {
      expect(f.liveness!.capture_sites.length).toBeGreaterThan(0);
      expect(f.liveness!.restart_reason).toBeTruthy();
    }
  });

  it("rolls the per-field states up into a summary plus honest counts", async () => {
    const { resp, fields } = await allFields("getTunables");
    expect(resp.applies).toBe("mixed");
    const total = Object.values(resp.applies_counts!).reduce((a, b) => a + b, 0);
    expect(total).toBe(fields.length);
  });
});

describe("mock API — dangerous-key confirmation gate parity", () => {
  // The mock must gate exactly as the real backend does. A mock that let
  // ADVISORY_ONLY through unconfirmed would make demo mode disagree with
  // production about the single most safety-relevant write in this app.

  it("refuses ADVISORY_ONLY with no confirmation", async () => {
    const result = await mockApi.updateTunables({ ADVISORY_ONLY: false });
    expect(result.written).toEqual({});
    expect(result.rejected).toEqual({ ADVISORY_ONLY: "confirmation_required" });
  });

  it("refuses ADVISORY_ONLY with a wrong confirmation", async () => {
    const result = await mockApi.updateTunables(
      { ADVISORY_ONLY: false },
      { ADVISORY_ONLY: "yes" },
    );
    expect(result.written).toEqual({});
    expect(result.rejected).toEqual({ ADVISORY_ONLY: "confirmation_mismatch" });
  });

  it("accepts ADVISORY_ONLY with the correct echo-the-name confirmation", async () => {
    const result = await mockApi.updateTunables(
      { ADVISORY_ONLY: false },
      { ADVISORY_ONLY: "ADVISORY_ONLY" },
    );
    expect(result.rejected).toEqual({});
    expect(result.written).toEqual({ ADVISORY_ONLY: false });
  });

  it("writes ordinary keys even when a dangerous key in the same batch is refused", async () => {
    const result = await mockApi.updateTunables({
      ADVISORY_ONLY: false,
      KELLY_FRACTION: 0.6,
    });
    expect(result.written).toEqual({ KELLY_FRACTION: 0.6 });
    expect(result.rejected).toEqual({ ADVISORY_ONLY: "confirmation_required" });
  });

  it("reports a value error on a key rather than masking it", async () => {
    const result = await mockApi.updateTunables({ KELLY_FRACTION: 99 });
    expect(result.rejected.KELLY_FRACTION).toMatch(/out_of_range/);
  });

  it("reports per-key applies covering exactly the written keys", async () => {
    const result = await mockApi.updateTunables({ KELLY_FRACTION: 0.6 });
    expect(Object.keys(result.per_key_applies!)).toEqual(Object.keys(result.written));
  });
});

describe("mock API — /portfolio degraded (unpriced position) contract", () => {
  it("total_unrealized_pl is null (never a partial sum) when a position has no P&L", () => {
    const pf = MOCK_PORTFOLIO_UNPRICED;
    const missing = pf.positions.filter((p) => p.unrealized_pl == null).length;
    expect(missing).toBeGreaterThan(0);
    expect(pf.total_unrealized_pl).toBeNull();
    expect(pf.unrealized_pl_missing_count).toBe(missing);
  });
});

describe("mock API — /portfolio contract", () => {
  it("returns a Portfolio with source and PortfolioPositionView positions", async () => {
    const pf = await mockApi.getPortfolio();
    expect(typeof pf.total_equity).toBe("number");
    expect(typeof pf.buying_power).toBe("number");
    expect(typeof pf.total_unrealized_pl).toBe("number");
    expect(typeof pf.total_dividends).toBe("number");
    expect(typeof pf.position_count).toBe("number");
    expect(typeof pf.source).toBe("string");
    expect(
      pf.fetched_at === null || typeof pf.fetched_at === "string"
    ).toBe(true);
    expect(Array.isArray(pf.positions)).toBe(true);
    for (const p of pf.positions as PortfolioPositionView[]) {
      expect(typeof p.symbol).toBe("string");
      expect(typeof p.qty).toBe("number");
      expect(typeof p.avg_cost).toBe("number");
      expect(
        p.current_price === null || typeof p.current_price === "number"
      ).toBe(true);
      expect(
        p.market_value === null || typeof p.market_value === "number"
      ).toBe(true);
      expect(
        p.unrealized_pl === null || typeof p.unrealized_pl === "number"
      ).toBe(true);
    }
  });
});

describe("mock API — /portfolio/equity-curve contract", () => {
  it("returns { range, curve:[{date,value}] } — the client.ts envelope", async () => {
    const res = await mockApi.getEquityCurve("3M");
    expect(res.range).toBe("3M");
    expect(Array.isArray(res.curve)).toBe(true);
    expect(res.curve!.length).toBeGreaterThan(0);
    res.curve!.forEach(expectCurvePoint);
  });
});

describe("mock API — /symbols/{ticker} contract", () => {
  it("returns the grouped SymbolDetail shape for a known symbol", async () => {
    const d = await mockApi.getSymbol("NVDA");
    // Top-level keys mirror the backend §2 canonical contract.
    expect(Object.keys(d).sort()).toEqual(
      [
        "advisory",
        "as_of",
        "factors",
        "held_by_pilots",
        "identity",
        "ranges",
        "reason",
        "risk",
        "sizing",
        "symbol",
      ].sort()
    );
    expect(d.identity).toHaveProperty("sector");
    expect(d.identity).toHaveProperty("price");
    expect(d.advisory).toHaveProperty("score");
    expect(d.factors).toHaveProperty("score_components");
    expect(d.ranges).toHaveProperty("buy_range");
    expect(d.risk).toHaveProperty("hmm_risk_on");
    expect(d.sizing).toHaveProperty("kelly_target_pre_regime");
    expect(d.sizing).toHaveProperty("kelly_target_post_regime");
    expect(d.sizing).toHaveProperty("regime_multiplier");
    expect(d.sizing).toHaveProperty("meta_label_composite");
  });

  it("normalizes the ticker to uppercase", async () => {
    const d = await mockApi.getSymbol("nvda");
    expect(d.symbol).toBe("NVDA");
  });

  it("ranges are pre-formatted strings, not tuples", async () => {
    const d = await mockApi.getSymbol("NVDA");
    expect(typeof d.ranges.buy_range).toBe("string");
    expect(typeof d.ranges.sell_range).toBe("string");
    expect(d.ranges.buy_range).toContain("$");
  });

  it("held_by_pilots is a weight-desc array of {pilot_id, name, weight}", async () => {
    const d = await mockApi.getSymbol("NVDA");
    expect(Array.isArray(d.held_by_pilots)).toBe(true);
    expect(d.held_by_pilots.length).toBeGreaterThan(0);
    for (const hp of d.held_by_pilots) {
      expect(Object.keys(hp).sort()).toEqual(["name", "pilot_id", "weight"]);
      expect(typeof hp.pilot_id).toBe("string");
      expect(typeof hp.name).toBe("string");
      expect(typeof hp.weight).toBe("number");
    }
    const w = d.held_by_pilots.map((x) => x.weight);
    expect(w).toEqual([...w].sort((a, b) => b - a));
  });

  it("honesty (CONSTRAINT #4): unavailable factor/risk leaves are null, never 0", async () => {
    const d = await mockApi.getSymbol("NVDA");
    // The advisory snapshot writer genuinely lacks these — must be null.
    for (const k of ["value_z", "quality_z", "xsec_12_1m", "xsec_momentum_rank"] as const) {
      expect(d.factors[k]).toBeNull();
    }
    for (const k of ["news_sentiment", "realized_slippage", "mfe", "mae", "edge_ratio", "macro_status"] as const) {
      expect(d.risk[k]).toBeNull();
    }
  });

  it("throws an ApiError(404) for an unknown ticker", async () => {
    await expect(mockApi.getSymbol("ZZZZ")).rejects.toBeInstanceOf(ApiError);
    await expect(mockApi.getSymbol("ZZZZ")).rejects.toMatchObject({ status: 404 });
  });
});

describe("mock API — async device-approval-push brokerage login contract", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.useFakeTimers();
  });
  afterEach(() => {
    localStorage.clear();
    vi.useRealTimers();
  });

  it("getBrokerageStatus() starts disconnected", async () => {
    const statusPromise = mockApi.getBrokerageStatus();
    await vi.advanceTimersByTimeAsync(100);
    expect(await statusPromise).toEqual({
      connected: false,
      has_account_snapshot: false,
      auto_refresh_enabled: true,
    });
  });

  it("connectBrokerage() immediately returns a running job (202-equivalent), never a synchronous verify result", async () => {
    const jobPromise = mockApi.connectBrokerage({
      username: "user@example.com",
      password: "hunter2",
    });
    await vi.advanceTimersByTimeAsync(150);
    const job = await jobPromise;

    expect(job.mode).toBe("connect");
    expect(job.state).toBe("running");
    expect(typeof job.job_id).toBe("string");
    expect(job.connected).toBe(false);
  });

  it("connectBrokerage() never echoes the submitted credential values", async () => {
    const jobPromise = mockApi.connectBrokerage({
      username: "user@example.com",
      password: "sUp3rS3cr3t!!",
    });
    await vi.advanceTimersByTimeAsync(150);
    const job = await jobPromise;
    expect(JSON.stringify(job)).not.toContain("sUp3rS3cr3t");
  });

  it("never persists the raw credential strings to localStorage", async () => {
    const jobPromise = mockApi.connectBrokerage({
      username: "user@example.com",
      password: "sUp3rS3cr3t!!",
    });
    await vi.advanceTimersByTimeAsync(150);
    await jobPromise;

    const dump: string[] = [];
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i)!;
      dump.push(`${key}=${localStorage.getItem(key)}`);
    }
    expect(dump.join("\n")).not.toContain("sUp3rS3cr3t");
  });

  it("getBrokerageLoginStatus() eventually reports success, flipping getBrokerageStatus().connected", async () => {
    const jobPromise = mockApi.connectBrokerage({
      username: "user@example.com",
      password: "hunter2",
    });
    await vi.advanceTimersByTimeAsync(150);
    const job = await jobPromise;

    // Past the happy-path lifecycle's "done" threshold (see mock.ts's
    // _mockLoginJobStatus phase timeline).
    await vi.advanceTimersByTimeAsync(8000);
    const statusPromise = mockApi.getBrokerageLoginStatus(job.job_id);
    await vi.advanceTimersByTimeAsync(100);
    const finalStatus = await statusPromise;

    expect(finalStatus.state).toBe("succeeded");
    expect(finalStatus.connected).toBe(true);
    expect(finalStatus.has_account_snapshot).toBe(true);

    const brokerageStatusPromise = mockApi.getBrokerageStatus();
    await vi.advanceTimersByTimeAsync(100);
    expect((await brokerageStatusPromise).connected).toBe(true);
  });

  it("getBrokerageLoginStatus() for an unknown job_id throws ApiError(404)", async () => {
    // The guard throws synchronously (before the delay()/timer), so no
    // timer advance is needed for the rejection itself to be observed.
    await expect(mockApi.getBrokerageLoginStatus("no-such-job")).rejects.toMatchObject({
      status: 404,
    });
  });

  it("cancelBrokerageLogin() reports state: cancelled and cancelled: true", async () => {
    const jobPromise = mockApi.connectBrokerage({ username: "u@example.com", password: "pw" });
    await vi.advanceTimersByTimeAsync(150);
    const job = await jobPromise;

    const cancelPromise = mockApi.cancelBrokerageLogin(job.job_id);
    await vi.advanceTimersByTimeAsync(100);
    const cancelled = await cancelPromise;

    expect(cancelled.state).toBe("cancelled");
    expect(cancelled.cancelled).toBe(true);
  });

  it("cancelBrokerageLogin() for an unknown job_id throws ApiError(404)", async () => {
    // Guarded synchronously (before any job mutation), so no timer advance needed.
    await expect(mockApi.cancelBrokerageLogin("no-such-job")).rejects.toMatchObject({
      status: 404,
    });
  });

  it("refreshBrokerage() with nothing ever connected eventually fails with error_code: no_credentials", async () => {
    const jobPromise = mockApi.refreshBrokerage();
    await vi.advanceTimersByTimeAsync(150);
    const job = await jobPromise;
    expect(job.mode).toBe("refresh");

    await vi.advanceTimersByTimeAsync(2000);
    const statusPromise = mockApi.getBrokerageLoginStatus(job.job_id);
    await vi.advanceTimersByTimeAsync(100);
    const finalStatus = await statusPromise;

    expect(finalStatus.state).toBe("failed");
    expect(finalStatus.error_code).toBe("no_credentials");
  });

  it("the stockpy.mock.brokerage_login_timeout marker makes a job time out instead of succeeding", async () => {
    localStorage.setItem("stockpy.mock.brokerage_login_timeout", "1");
    const jobPromise = mockApi.connectBrokerage({ username: "u@example.com", password: "pw" });
    await vi.advanceTimersByTimeAsync(150);
    const job = await jobPromise;

    await vi.advanceTimersByTimeAsync(180_000);
    const statusPromise = mockApi.getBrokerageLoginStatus(job.job_id);
    await vi.advanceTimersByTimeAsync(100);
    const finalStatus = await statusPromise;

    expect(finalStatus.state).toBe("timeout");
    expect(finalStatus.error_code).toBe("timeout");
    expect(finalStatus.seconds_remaining).toBe(0);
  });

  it("disconnectBrokerage() clears the connected state", async () => {
    const jobPromise = mockApi.connectBrokerage({
      username: "user@example.com",
      password: "hunter2",
    });
    await vi.advanceTimersByTimeAsync(150);
    const job = await jobPromise;
    await vi.advanceTimersByTimeAsync(8000);
    const successStatusPromise = mockApi.getBrokerageLoginStatus(job.job_id);
    await vi.advanceTimersByTimeAsync(100);
    await successStatusPromise;

    const statusPromise = mockApi.getBrokerageStatus();
    await vi.advanceTimersByTimeAsync(100);
    expect((await statusPromise).connected).toBe(true);

    const disconnectPromise = mockApi.disconnectBrokerage();
    await vi.advanceTimersByTimeAsync(150);
    expect(await disconnectPromise).toEqual({ connected: false });

    const afterPromise = mockApi.getBrokerageStatus();
    await vi.advanceTimersByTimeAsync(100);
    expect((await afterPromise).connected).toBe(false);
  });
});

describe("mock API — async forecast backfill job contract", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.useFakeTimers();
  });
  afterEach(() => {
    localStorage.clear();
    vi.useRealTimers();
  });

  // Every test below explicitly CANCELS whatever job it creates before
  // finishing, rather than advancing past its natural ~14s completion --
  // `cancelled` is a sticky flag on the job record itself, while "elapsed
  // >= 14s -> succeeded" is re-derived from `Date.now() - startedAt` on
  // every read. `vi.useRealTimers()` (afterEach) followed by the NEXT
  // test's fresh `vi.useFakeTimers()` (beforeEach) re-seeds the fake clock
  // at the real current wall-clock time, not where the previous test's
  // virtual clock left off -- so a job "advanced" to success in one test
  // reverts to looking freshly `"running"` (elapsed ~0) once a later test's
  // clock resets, and would otherwise falsely trip
  // `_findRunningForecastBackfillJobId()` for every subsequent test in this
  // file. Cancelling sidesteps this entirely: the `cancelled` branch is
  // checked before any elapsed-time math, so it can never revert.
  //
  // `cancelForecastBackfillJob` (like every other mock call here) resolves
  // via a fake `setTimeout` internally (`delay()`) -- it must be paired
  // with an explicit timer advance or the awaiting call hangs forever under
  // `vi.useFakeTimers()`.
  async function cancelJob(jobId: string) {
    const p = mockApi.cancelForecastBackfillJob(jobId);
    await vi.advanceTimersByTimeAsync(300);
    return p;
  }

  it("runForecastBackfill() immediately returns a running job with phase: null, mirroring the real backend's initial 202 (nothing drained off the events pipe yet)", async () => {
    const jobPromise = mockApi.runForecastBackfill();
    await vi.advanceTimersByTimeAsync(300);
    const initial = await jobPromise;

    expect(initial.state).toBe("running");
    expect(initial.phase).toBeNull();
    expect(initial.step).toBe(0);
    expect(typeof initial.job_id).toBe("string");

    await cancelJob(initial.job_id);
  });

  it("runForecastBackfill() rejects with ForecastBackfillConflictError carrying the existing job_id when one is already running", async () => {
    const firstPromise = mockApi.runForecastBackfill();
    await vi.advanceTimersByTimeAsync(300);
    const first = await firstPromise;
    expect(first.state).toBe("running");

    await expect(mockApi.runForecastBackfill()).rejects.toBeInstanceOf(ForecastBackfillConflictError);
    await expect(mockApi.runForecastBackfill()).rejects.toMatchObject({
      status: 409,
      existingJobId: first.job_id,
    });

    await cancelJob(first.job_id);
  });

  it("cancelForecastBackfillJob() preserves whatever phase/step the job had already reached, not the first phase", async () => {
    const jobPromise = mockApi.runForecastBackfill();
    await vi.advanceTimersByTimeAsync(300);
    const initial = await jobPromise;

    // Advance into the "primary_signals" / step 3 window (see
    // _mockForecastBackfillJobStatus's timeline: 4s <= elapsed < 6s).
    await vi.advanceTimersByTimeAsync(5000);

    const cancelPromise = mockApi.cancelForecastBackfillJob(initial.job_id);
    await vi.advanceTimersByTimeAsync(300);
    const cancelled = await cancelPromise;

    expect(cancelled.state).toBe("cancelled");
    expect(cancelled.error_type).toBe("cancelled");
    expect(cancelled.phase).toBe("primary_signals");
    expect(cancelled.step).toBe(3);
  });

  it("the stockpy.mock.forecast_backfill_failure marker makes a job fail partway through with error_type: value_error", async () => {
    localStorage.setItem("stockpy.mock.forecast_backfill_failure", "1");

    const jobPromise = mockApi.runForecastBackfill();
    await vi.advanceTimersByTimeAsync(300);
    const initial = await jobPromise;
    expect(initial.state).toBe("running");

    await vi.advanceTimersByTimeAsync(3500);
    const statusPromise = mockApi.getForecastBackfillJobStatus(initial.job_id);
    await vi.advanceTimersByTimeAsync(300);
    const finalStatus = await statusPromise;

    expect(finalStatus.state).toBe("failed");
    expect(finalStatus.error_type).toBe("value_error");
    expect(finalStatus.error).toBeTruthy();

    // A "failed" job is elapsed-time-derived too (simulateFailure persists,
    // but the <3s/>=3s branch does not) -- cancel it for the same reason as
    // every other test in this block.
    await cancelJob(initial.job_id);
  });

  it("the stockpy.mock.forecast_backfill_timeout marker makes a job time out with a non-empty partial_summary once step-5 combos have checkpointed", async () => {
    localStorage.setItem("stockpy.mock.forecast_backfill_timeout", "1");

    const jobPromise = mockApi.runForecastBackfill();
    await vi.advanceTimersByTimeAsync(300);
    const initial = await jobPromise;
    expect(initial.state).toBe("running");
    // Before any step-5 combo has checkpointed, partial_summary stays null --
    // mirrors ml/forecast_backfill_job.py's BackfillJobState default.
    expect(initial.partial_summary).toBeNull();

    // Advance into the simulated "backtraining" window (>= 8s elapsed, see
    // _mockForecastBackfillJobStatus) -- a running poll should now report a
    // non-empty checkpoint.
    await vi.advanceTimersByTimeAsync(8500);
    const midStatusPromise = mockApi.getForecastBackfillJobStatus(initial.job_id);
    await vi.advanceTimersByTimeAsync(300);
    const midStatus = await midStatusPromise;
    expect(midStatus.state).toBe("running");
    expect(midStatus.partial_summary?.trained.length).toBeGreaterThan(0);
    // Shape parity: metrics_so_far entries carry the same fields as a
    // completed run's ForecastBackfillModelMetrics.
    const firstKey = midStatus.partial_summary!.trained[0];
    const firstMetrics = midStatus.partial_summary!.metrics_so_far[firstKey];
    // accuracy/auc are a number, or null when unmeasured.
    expect(firstMetrics.accuracy === null || typeof firstMetrics.accuracy === "number").toBe(true);
    expect(firstMetrics.auc === null || typeof firstMetrics.auc === "number").toBe(true);
    expect(typeof firstMetrics.n_train).toBe("number");
    expect(typeof firstMetrics.n_test).toBe("number");
    expect(typeof firstMetrics.split_date).toBe("string");
    // trained and the keys of metrics_so_far are always the same set.
    expect([...midStatus.partial_summary!.trained].sort()).toEqual(
      Object.keys(midStatus.partial_summary!.metrics_so_far).sort()
    );

    // Advance past the simulated deadline (>= 10s elapsed) -- terminal
    // state: "timeout" with the checkpoint preserved (mirrors
    // _enforce_deadline never touching partial_summary).
    await vi.advanceTimersByTimeAsync(2000);
    const finalStatusPromise = mockApi.getForecastBackfillJobStatus(initial.job_id);
    await vi.advanceTimersByTimeAsync(300);
    const finalStatus = await finalStatusPromise;
    expect(finalStatus.state).toBe("timeout");
    expect(finalStatus.error_type).toBe("timeout");
    expect(finalStatus.partial_summary?.trained.length).toBeGreaterThan(0);

    // `state: "timeout"` is itself terminal (not `"running"`), so this
    // wouldn't trip `_findRunningForecastBackfillJobId()` for a later test
    // even without this -- but cancel anyway, matching every other test in
    // this block's convention, since this job's elapsed-time-derived state
    // would otherwise revert to looking freshly `"running"` once a LATER
    // test's `vi.useFakeTimers()` reseeds the clock (see this block's own
    // comment above).
    await cancelJob(initial.job_id);
  });

  it("getForecastBackfillJobStatus() for an unknown job_id throws ApiError(404)", async () => {
    await expect(mockApi.getForecastBackfillJobStatus("no-such-job")).rejects.toMatchObject({
      status: 404,
    });
  });
});

describe("mock API — /llm/status contract", () => {
  it("returns the honest default posture (all off, no calls, no attention)", async () => {
    const s = await mockApi.getLlmStatus();
    expect(s.attention).toBe(false);
    expect(s.attention_reason).toBeNull();
    expect(typeof s.capabilities_source).toBe("string");
    expect(typeof s.providers_source).toBe("string");
    expect(typeof s.telemetry_note).toBe("string");
    // three providers, each a full-shape "none" record — null, never 0/false.
    expect(Object.keys(s.providers).sort()).toEqual(["claude", "gemini", "openai"]);
    for (const p of Object.values(s.providers)) {
      expect(p.source).toBe("none");
      expect(p.ok).toBeNull();
      expect(p.error_kind).toBeNull();
      expect(p.checked_at).toBeNull();
      expect(p.age_seconds).toBeNull();
    }
  });

  it("every capability row carries the full types.ts shape", async () => {
    const s = await mockApi.getLlmStatus();
    expect(s.capabilities.length).toBe(5);
    for (const c of s.capabilities) {
      expect(typeof c.key).toBe("string");
      expect(typeof c.label).toBe("string");
      expect(["on_demand", "scheduled"]).toContain(c.trigger);
      expect(Array.isArray(c.provider_keys)).toBe(true);
      // active_provider / invalid_provider are provider-name-or-null.
      expect(c.active_provider === null || typeof c.active_provider === "string").toBe(true);
      expect(c.invalid_provider === null || typeof c.invalid_provider === "string").toBe(true);
      expect(typeof c.enabled).toBe("boolean");
      expect(typeof c.built).toBe("boolean");
      expect(["ready", "disabled", "missing_key", "invalid_key", "not_built"]).toContain(c.status);
    }
  });
});

describe("mock API — Agentic Trading contract", () => {
  // putScanConfig / status read from localStorage-backed stores; isolate them.
  beforeEach(() => localStorage.clear());
  afterEach(() => localStorage.clear());

  it("getAgenticStatus() returns the full composite AgenticStatus shape", async () => {
    const s = await mockApi.getAgenticStatus();
    expect(typeof s.mode).toBe("string");
    expect(typeof s.advisory_only).toBe("boolean");
    expect(typeof s.kill_switch.active).toBe("boolean");
    expect(
      s.kill_switch.reason === null || typeof s.kill_switch.reason === "string"
    ).toBe(true);
    // queue = summary sub-shape only (never the full intents list).
    expect(typeof s.queue.mode).toBe("string");
    expect(typeof s.queue.n_intents).toBe("number");
    expect(typeof s.queue.n_placeable).toBe("number");
    expect(typeof s.queue.stale).toBe("boolean");
    // GET /agentic/status no longer carries a follows sub-section.
    expect(s).not.toHaveProperty("follows");
    // agent_loop mirrors engine/advisory_agent.py's persisted AgentState.
    expect(typeof s.agent_loop.cycle_count).toBe("number");
    expect(typeof s.agent_loop.backlog_count).toBe("number");
    expect(
      s.agent_loop.last_cycle_iso === null ||
        typeof s.agent_loop.last_cycle_iso === "string"
    ).toBe(true);
  });

  it("getAgenticDiscovery() surfaces a scored AND an honestly-unscored candidate (CONSTRAINT #4)", async () => {
    const d = await mockApi.getAgenticDiscovery();
    expect(Array.isArray(d.candidates)).toBe(true);
    expect(Array.isArray(d.scan_configs)).toBe(true);
    expect(typeof d.writable).toBe("boolean");
    expect(typeof d.note).toBe("string");
    // action/conviction are provider-null or populated together — never a
    // fabricated score for a symbol the advisory couldn't cross-reference.
    for (const c of d.candidates) {
      expect(typeof c.symbol).toBe("string");
      expect(c.action === null || typeof c.action === "string").toBe(true);
      expect(c.conviction === null || typeof c.conviction === "number").toBe(true);
    }
    const scored = d.candidates.find((c) => c.action !== null);
    const unscored = d.candidates.find((c) => c.action === null);
    expect(scored?.conviction).not.toBeNull();
    expect(unscored).toBeDefined();
    expect(unscored!.conviction).toBeNull();
  });

  it("putScanConfig() persists + echoes the stored row, preserving created_at on update", async () => {
    const first = await mockApi.putScanConfig({
      name: "my_scan",
      filters: { min_price: 5 },
      enabled: true,
    });
    expect(first.scan_config.name).toBe("my_scan");
    expect(first.scan_config.filters).toEqual({ min_price: 5 });
    expect(first.scan_config.enabled).toBe(true);
    expect(first.applies).toBe("next_discovery_run");
    expect(typeof first.note).toBe("string");

    // now readable back through the discovery read.
    const disc = await mockApi.getAgenticDiscovery();
    expect(disc.scan_configs.some((c) => c.name === "my_scan")).toBe(true);

    // an upsert to the same name preserves created_at (not a fresh row).
    const second = await mockApi.putScanConfig({
      name: "my_scan",
      filters: { min_price: 10 },
      enabled: false,
    });
    expect(second.scan_config.created_at).toBe(first.scan_config.created_at);
    expect(second.scan_config.enabled).toBe(false);
    expect(second.scan_config.filters).toEqual({ min_price: 10 });
  });
});

describe("mock API — daemon-hosted jobs (Console Advisory Pipeline) are not cancellable", () => {
  // Parity with api/_jobs.py: JobType.ORCHESTRATOR and (since step 5.4)
  // JobType.ADVISORY are hosted on the orchestrator daemon -- no local PID, so
  // `cancellable: false` and POST /jobs/{id}/cancel answers 400.
  it("createJob('advisory') reports cancellable=false; a subprocess-backed job type stays cancellable", async () => {
    const advisory = await mockApi.createJob("advisory");
    expect(advisory.job_type).toBe("advisory");
    expect(advisory.status).toBe("running");
    expect(advisory.cancellable).toBe(false);

    const preflight = await mockApi.createJob("preflight");
    expect(preflight.cancellable).toBe(true);
  });

  it("getJobStatus / listJobs keep reporting an advisory job as non-cancellable", async () => {
    const advisory = await mockApi.listJobs();
    const row = advisory.jobs.find((j) => j.job_type === "advisory");
    expect(row, "advisory job from the previous test should be listed").toBeDefined();
    expect(row!.cancellable).toBe(false);

    const status = await mockApi.getJobStatus(row!.job_id);
    expect(status.job_type).toBe("advisory");
    expect(status.cancellable).toBe(false);
  });

  it("cancelJob on a daemon-hosted job rejects with a 400 instead of claiming it cancelled", async () => {
    const { jobs } = await mockApi.listJobs();
    const row = jobs.find((j) => j.job_type === "advisory")!;
    await expect(mockApi.cancelJob(row.job_id)).rejects.toMatchObject({
      status: 400,
      message: expect.stringContaining("daemon-hosted"),
    });
    // ...and the job was not silently marked cancelled.
    const after = await mockApi.getJobStatus(row.job_id);
    expect(after.status).not.toBe("cancelled");
  });
});

describe("mock API — POST /dead-letter/retry (full daemon cycle contract)", () => {
  afterEach(async () => {
    await mockApi.resumeAutomation("test cleanup");
  });

  it("returns {symbol, run_id, applies, note} with no pid / log_path, and says the whole universe is re-run", async () => {
    const res = await mockApi.retryDeadLetter(" zzzz ");
    expect(res.symbol).toBe("ZZZZ");
    expect(typeof res.run_id).toBe("string");
    expect(res.applies).toBe("immediately");
    expect(res.note).toMatch(/WHOLE universe/);
    expect(res).not.toHaveProperty("pid");
    expect(res).not.toHaveProperty("log_path");
  });

  it("an active kill switch rejects with 423 (live /automation/run parity), never a fake success", async () => {
    await mockApi.pauseAutomation("manual halt");
    await expect(mockApi.retryDeadLetter("ZZZZ")).rejects.toMatchObject({
      status: 423,
      message: expect.stringContaining("manual halt"),
    });
  });
});

describe("mock API — createJob refusals for the daemon-hosted pipeline jobs (live parity)", () => {
  // The single-flight scan looks at Date.now() - startedAt < 30s, and earlier
  // describes in this file leave a running advisory job in the module-global
  // job table. Fake ONLY Date and jump it past that window so these tests are
  // independent of test order (setTimeout stays real, so delay() still works).
  // Cumulative, so jobs launched by one test here are also outside the next
  // test's single-flight window.
  let clockOffsetMs = 0;
  beforeEach(() => {
    clockOffsetMs += 120_000;
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.now() + clockOffsetMs);
  });

  afterEach(async () => {
    vi.useRealTimers();
    await mockApi.resumeAutomation("test cleanup");
  });

  it("advisory with the kill switch on rejects 409 with a plain STRING message (not a single-flight conflict), and starts no job", async () => {
    await mockApi.pauseAutomation("manual halt");
    const before = (await mockApi.listJobs()).jobs.length;

    const err = await mockApi.createJob("advisory").catch((e: unknown) => e);

    expect(err).toBeInstanceOf(ApiError);
    expect(err).not.toBeInstanceOf(JobConflictError);
    expect(err).toMatchObject({ status: 409 });
    expect((err as Error).message).toBe(
      "The global kill switch is active, so the daemon will not start a pipeline cycle. " +
        "Reason: manual halt. Deactivate the kill switch to run a cycle."
    );
    // Refused at launch: nothing was registered as a running job.
    expect((await mockApi.listJobs()).jobs.length).toBe(before);
  });

  it("advisory with the kill switch on but no recorded reason omits the Reason clause (no 'Reason: null')", async () => {
    await mockApi.pauseAutomation("");
    const err = await mockApi.createJob("advisory").catch((e: unknown) => e);
    expect(err).toMatchObject({ status: 409 });
    expect((err as Error).message).toBe(
      "The global kill switch is active, so the daemon will not start a pipeline cycle. " +
        "Deactivate the kill switch to run a cycle."
    );
    expect((err as Error).message).not.toMatch(/null|undefined/);
  });

  it("the kill switch only blocks the daemon-cycle job: a subprocess job type still launches", async () => {
    await mockApi.pauseAutomation("manual halt");
    const job = await mockApi.createJob("pytest");
    expect(job.job_type).toBe("pytest");
    expect(job.status).toBe("running");
  });

  it("advisory launches normally once the kill switch is cleared", async () => {
    await mockApi.pauseAutomation("manual halt");
    await mockApi.resumeAutomation("cleared");
    const job = await mockApi.createJob("advisory");
    expect(job.job_type).toBe("advisory");
    expect(job.cancellable).toBe(false);
  });

  it.each(["advisory", "orchestrator"] as const)(
    "%s with refresh_account rejects 400 pointing at POST /brokerage/refresh",
    async (jobType) => {
      const err = await mockApi.createJob(jobType, { refresh_account: true }).catch((e: unknown) => e);
      expect(err).toBeInstanceOf(ApiError);
      expect(err).toMatchObject({ status: 400 });
      expect((err as Error).message).toContain(`The ${jobType} job does not accept refresh_account`);
      expect((err as Error).message).toContain("POST /brokerage/refresh");
    }
  );

  it("a falsy refresh_account is not an error for the pipeline jobs", async () => {
    const job = await mockApi.createJob("orchestrator", { refresh_account: false });
    expect(job.job_type).toBe("orchestrator");
    expect(job.cancellable).toBe(false);
  });

  it("refresh_account is only rejected for advisory/orchestrator (other job types ignore it, as the backend does)", async () => {
    const job = await mockApi.createJob("preflight", { refresh_account: true });
    expect(job.job_type).toBe("preflight");
  });
});

describe("mock testing health (GET /system/testing-health)", () => {
  afterEach(() => localStorage.clear());

  const KEYS = ["generated_at", "nightly_ci", "track_record", "lab_scheduler", "experiment_steps", "batch_review",
    "sources", "error"];

  it.each([
    [null, "ok", null],
    ["degraded", "bad", null],
    ["deferred", "warn", null],
    ["empty", "unknown", "testing health unavailable: RuntimeError: boom"],
  ])("variant %s: full shape, nightly state %s", async (variant, state, error) => {
    if (variant) localStorage.setItem("stockpy.mock.testing_health", variant);
    const th = await mockApi.getTestingHealth();
    expect(Object.keys(th).sort()).toEqual([...KEYS].sort());
    expect(th.nightly_ci.state).toBe(state);
    expect(th.error).toBe(error);
  });

  it("is honest: unknown is never ok, nulls carry reasons, and no lab detail carries a figure", async () => {
    for (const v of [null, "degraded", "deferred", "empty"]) {
      localStorage.clear();
      if (v) localStorage.setItem("stockpy.mock.testing_health", v);
      const th = await mockApi.getTestingHealth();
      if (th.nightly_ci.result === "deferred" || th.nightly_ci.result === "unknown") {
        expect(th.nightly_ci.state).not.toBe("ok");
        expect(th.nightly_ci.reason).toBeTruthy();
      }
      if (th.track_record.closed === null) expect(th.track_record.reason).toBeTruthy();
      if (th.batch_review.available && th.batch_review.open === null) expect(th.batch_review.open_reason).toBeTruthy();
      for (const a of th.lab_scheduler.attention) {
        if (a.kind === "sleeves_paused") expect(a.detail).toBeNull();
        expect(a.detail ?? "").not.toMatch(/%|p=|d_t/);
      }
    }
  });
});
