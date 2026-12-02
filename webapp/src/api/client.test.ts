/**
 * client.test.ts — offline tests for the LIVE client (liveApi inside client.ts),
 * the code path that actually talks to `api/pilots_api.py` in production.
 *
 * `USE_MOCK`/`BASE_URL`/`TOKEN` are read from `import.meta.env` at module
 * top-level, so each test stubs the env with `vi.stubEnv` and re-imports the
 * module fresh (`vi.resetModules`) to force those consts to re-evaluate against
 * the live branch. `global.fetch` is mocked — no network, no running backend.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

async function importLiveClient(env: Record<string, string> = {}) {
  vi.stubEnv("VITE_USE_MOCK", "false");
  for (const [k, v] of Object.entries(env)) vi.stubEnv(k, v);
  vi.resetModules();
  return import("./client");
}

function jsonResponse(body: unknown, init: { status?: number; ok?: boolean } = {}) {
  const status = init.status ?? 200;
  return {
    ok: init.ok ?? (status >= 200 && status < 300),
    status,
    statusText: "",
    json: async () => body,
  } as Response;
}

describe("client.ts — live client (mocked fetch)", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn());
    // Every test starts with an empty offline cache — otherwise a write from
    // one test (e.g. a successful listPilots()) could leak into an unrelated
    // test's network-failure fallback lookup for the same path.
    localStorage.clear();
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
    vi.resetModules();
    localStorage.clear();
  });

  it("USE_MOCK is false and apiMeta reflects it once VITE_USE_MOCK=false", async () => {
    const mod = await importLiveClient();
    expect(mod.USE_MOCK).toBe(false);
    expect(mod.apiMeta.useMock).toBe(false);
  });

  it("defaults to http://localhost:8602 with no VITE_API_BASE_URL set", async () => {
    const mod = await importLiveClient();
    expect(mod.apiMeta.baseUrl).toBe("http://localhost:8602");
  });

  it("strips a trailing slash from a configured VITE_API_BASE_URL", async () => {
    const mod = await importLiveClient({ VITE_API_BASE_URL: "http://example.test:9000/" });
    expect(mod.apiMeta.baseUrl).toBe("http://example.test:9000");
  });

  it("listPilots() calls GET /pilots against the configured base URL, no auth header when no token", async () => {
    const mod = await importLiveClient({ VITE_API_BASE_URL: "http://example.test:9000" });
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(jsonResponse([{ id: "trend-following" }]));

    const result = await mod.api.listPilots();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://example.test:9000/pilots");
    expect((init.headers as Record<string, string>)["Authorization"]).toBeUndefined();
    expect(result).toEqual([{ id: "trend-following" }]);
  });

  it("routes control-API paths (/status, /run, /pipeline/*) to the control base (:8601 default)", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

    fetchMock.mockResolvedValueOnce(jsonResponse({ state: "started" }));
    await mod.api.getControlStatus();
    expect(fetchMock.mock.calls[0][0]).toBe("http://localhost:8601/status");

    fetchMock.mockResolvedValueOnce(jsonResponse({ run_id: "r1", state: "queued" }));
    await mod.api.postControlPipelineData();
    expect(fetchMock.mock.calls[1][0]).toBe("http://localhost:8601/pipeline/data");
  });

  it("honors VITE_CONTROL_API_BASE_URL for control paths but leaves Pilots /automation/run on the Pilots base", async () => {
    const mod = await importLiveClient({
      VITE_CONTROL_API_BASE_URL: "http://ctrl.test:9601",
    });
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

    fetchMock.mockResolvedValueOnce(jsonResponse({ state: "started" }));
    await mod.api.getControlStatus();
    expect(fetchMock.mock.calls[0][0]).toBe("http://ctrl.test:9601/status");

    // triggerRun() hits the PILOTS endpoint /automation/run — must NOT be
    // rerouted to the control base by the "/run" prefix check. 202 = queued.
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ run_id: "r1", state: "queued" }, { status: 202 })
    );
    await mod.api.triggerRun();
    expect(fetchMock.mock.calls[1][0]).toBe("http://localhost:8602/automation/run");
  });

  it("attaches Authorization: Bearer <token> when VITE_API_TOKEN is set", async () => {
    const mod = await importLiveClient({ VITE_API_TOKEN: "secret-token" });
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(jsonResponse({ status: "ok" }));

    await mod.api.health();

    const [, init] = fetchMock.mock.calls[0];
    expect((init.headers as Record<string, string>)["Authorization"]).toBe(
      "Bearer secret-token"
    );
  });

  it("apiMeta.hasToken is false when VITE_API_TOKEN is unset", async () => {
    const mod = await importLiveClient();
    expect(mod.apiMeta.hasToken).toBe(false);
  });

  it("POST simulatePilotAllocation() sends a JSON body with Content-Type set", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(jsonResponse({}));

    await mod.api.simulatePilotAllocation("trend-following", { allocation_amount: 500 });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/pilots/trend-following/simulate");
    expect(init.method).toBe("POST");
    expect((init.headers as Record<string, string>)["Content-Type"]).toBe(
      "application/json"
    );
    expect(JSON.parse(init.body as string)).toEqual({ allocation_amount: 500 });
  });

  it("the removed Follow-a-Pilot endpoints have no client methods", async () => {
    const mod = await importLiveClient();
    expect("follow" in mod.api).toBe(false);
    expect("getFollows" in mod.api).toBe(false);
  });

  it("a non-OK response with a JSON {detail} body raises ApiError with that message + status", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ detail: "Pilot 'nope' not found" }, { status: 404, ok: false })
    );

    await expect(mod.api.getPilot("nope")).rejects.toMatchObject({
      status: 404,
      message: "Pilot 'nope' not found",
    });
  });

  it("a non-OK response with a non-JSON body falls back to '<status> <statusText>'", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 500,
      statusText: "Internal Server Error",
      json: async () => {
        throw new Error("not json");
      },
    } as unknown as Response);

    await expect(mod.api.getRealized()).rejects.toMatchObject({
      status: 500,
      message: "500 Internal Server Error",
    });
  });

  it("a network failure (fetch throws) raises ApiError(status=0) naming the base URL", async () => {
    const mod = await importLiveClient({ VITE_API_BASE_URL: "http://example.test:9000" });
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockRejectedValue(new TypeError("network down"));

    await expect(mod.api.listPilots()).rejects.toMatchObject({ status: 0 });
    await expect(mod.api.listPilots()).rejects.toThrow(/example\.test:9000/);
  });

  it("a 204 response resolves to undefined instead of parsing an empty body", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce({
      ok: true,
      status: 204,
      statusText: "",
      json: async () => {
        throw new Error("should not be called on 204");
      },
    } as unknown as Response);

    const result = await mod.api.getEquityCurve("1M");
    expect(result).toBeUndefined();
  });

  it("the new analytics endpoints build the expected GET URLs", async () => {
    const mod = await importLiveClient({ VITE_API_BASE_URL: "http://example.test:9000" });
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    const cases: [() => Promise<unknown>, string][] = [
      [() => mod.api.getRealized(), "http://example.test:9000/portfolio/realized"],
      [() => mod.api.getAlerts(25), "http://example.test:9000/alerts?limit=25"],
      [() => mod.api.getForecast("aapl", 30), "http://example.test:9000/symbols/aapl/forecast?horizon=30"],
      [() => mod.api.getModels(), "http://example.test:9000/models"],
      [() => mod.api.getStrategyMatrix(), "http://example.test:9000/strategy/matrix"],
      [() => mod.api.getDynamicWeights(), "http://example.test:9000/strategy/dynamic-weights"],
    ];
    for (const [call, expectedUrl] of cases) {
      fetchMock.mockResolvedValueOnce(jsonResponse({}));
      await call();
      const [url] = fetchMock.mock.calls[fetchMock.mock.calls.length - 1];
      expect(url).toBe(expectedUrl);
    }
  });

  it("useMock=true (default) never touches fetch — mock and live are mutually exclusive", async () => {
    vi.resetModules();
    vi.unstubAllEnvs();
    const mod = await import("./client");
    expect(mod.USE_MOCK).toBe(true);
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    await mod.api.listPilots();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("getBrokerageStatus() calls GET /brokerage/status", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse({ connected: false, has_account_snapshot: false })
    );

    const result = await mod.api.getBrokerageStatus();

    const [url] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/brokerage/status");
    expect(result).toEqual({ connected: false, has_account_snapshot: false });
  });

  it("connectBrokerage() POSTs credentials (no mfa_code) as JSON to /brokerage/connect", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        job_id: "job-1",
        mode: "connect",
        state: "running",
        phase: "starting",
        error_code: null,
        seconds_remaining: 180,
        connected: false,
        has_account_snapshot: false,
      })
    );

    await mod.api.connectBrokerage({
      username: "user@example.com",
      password: "hunter2",
    });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/brokerage/connect");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      username: "user@example.com",
      password: "hunter2",
    });
  });

  it("connectBrokerage() surfaces a request-level failure as an ApiError", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse(
        { detail: "Could not start the login process." },
        { status: 500, ok: false }
      )
    );

    await expect(
      mod.api.connectBrokerage({ username: "u", password: "wrong" })
    ).rejects.toMatchObject({
      status: 500,
      message: "Could not start the login process.",
    });
  });

  it("getBrokerageLoginStatus() calls GET /brokerage/login/status/{job_id}", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        job_id: "job-1",
        mode: "connect",
        state: "running",
        phase: "awaiting_approval",
        error_code: null,
        seconds_remaining: 178,
        connected: false,
        has_account_snapshot: false,
      })
    );

    const result = await mod.api.getBrokerageLoginStatus("job-1");

    const [url] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/brokerage/login/status/job-1");
    expect(result.phase).toBe("awaiting_approval");
  });

  it("cancelBrokerageLogin() POSTs to /brokerage/login/cancel/{job_id}", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        job_id: "job-1",
        mode: "connect",
        state: "cancelled",
        phase: "awaiting_approval",
        error_code: "cancelled",
        seconds_remaining: 150,
        connected: false,
        has_account_snapshot: false,
        cancelled: true,
      })
    );

    const result = await mod.api.cancelBrokerageLogin("job-1");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/brokerage/login/cancel/job-1");
    expect(init.method).toBe("POST");
    expect(result.cancelled).toBe(true);
  });

  it("refreshBrokerage() POSTs with no body to /brokerage/refresh", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        job_id: "job-2",
        mode: "refresh",
        state: "running",
        phase: "starting",
        error_code: null,
        seconds_remaining: 180,
        connected: true,
        has_account_snapshot: true,
      })
    );

    const result = await mod.api.refreshBrokerage();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/brokerage/refresh");
    expect(init.method).toBe("POST");
    expect(init.body).toBeUndefined();
    expect(result.mode).toBe("refresh");
  });

  it("disconnectBrokerage() POSTs to /brokerage/disconnect", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(jsonResponse({ connected: false }));

    const result = await mod.api.disconnectBrokerage();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/brokerage/disconnect");
    expect(init.method).toBe("POST");
    expect(result).toEqual({ connected: false });
  });

  it("setStrategyModules() PUTs the weights+disabled body as JSON", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(
      jsonResponse({
        written: ["SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"],
        configured_weights: { macd_momentum: 20 },
        disabled: [],
        applies: "next_daemon_restart",
        note: "Written to .env.",
      })
    );

    await mod.api.setStrategyModules({ weights: { macd_momentum: 20 }, disabled: [] });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8602/strategy/modules");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({
      weights: { macd_momentum: 20 },
      disabled: [],
    });
  });

  describe("retryDeadLetter() — POST /dead-letter/retry (daemon-cycle contract)", () => {
    it("POSTs {symbol} and resolves the {symbol, run_id, applies, note} body (no pid / log_path)", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      const body = {
        symbol: "ZZZZ",
        run_id: "orch-1",
        applies: "immediately",
        note: "Triggered a full daemon pipeline cycle.",
      };
      fetchMock.mockResolvedValueOnce(jsonResponse(body, { status: 202 }));

      const result = await mod.api.retryDeadLetter("ZZZZ");

      const [url, init] = fetchMock.mock.calls[0];
      expect(url).toBe("http://localhost:8602/dead-letter/retry");
      expect(init.method).toBe("POST");
      expect(JSON.parse(init.body as string)).toEqual({ symbol: "ZZZZ" });
      expect(result).toEqual(body);
      expect(result).not.toHaveProperty("pid");
      expect(result).not.toHaveProperty("log_path");
    });

    it("a 409 already-running STRUCTURED detail is rendered with the in-flight run id, never '[object Object]'", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { detail: { detail: "A run is already in flight.", run_id: "orch-7" } },
          { status: 409, ok: false }
        )
      );

      const err = await mod.api.retryDeadLetter("ZZZZ").catch((e: unknown) => e);
      expect(err).toMatchObject({ status: 409 });
      const message = (err as Error).message;
      expect(message).toContain("A run is already in flight.");
      expect(message).toContain("orch-7");
      expect(message).not.toContain("[object Object]");
    });

    it("a 423 kill-switch STRUCTURED detail is rendered with the reason", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          {
            detail: {
              detail: "Kill switch active — pipeline triggering is paused.",
              kill_switch_reason: "manual halt",
            },
          },
          { status: 423, ok: false }
        )
      );

      const err = await mod.api.retryDeadLetter("ZZZZ").catch((e: unknown) => e);
      expect(err).toMatchObject({ status: 423 });
      expect((err as Error).message).toContain("Kill switch active");
      expect((err as Error).message).toContain("manual halt");
      expect((err as Error).message).not.toContain("[object Object]");
    });

    it("plain-string details (403 flag off, 503 daemon unreachable) pass through unchanged", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

      fetchMock.mockResolvedValueOnce(
        jsonResponse({ detail: "DEAD_LETTER_RETRY_ENABLED is False." }, { status: 403, ok: false })
      );
      await expect(mod.api.retryDeadLetter("ZZZZ")).rejects.toMatchObject({
        status: 403,
        message: "DEAD_LETTER_RETRY_ENABLED is False.",
      });

      fetchMock.mockResolvedValueOnce(
        jsonResponse({ detail: "Orchestrator daemon is not reachable." }, { status: 503, ok: false })
      );
      await expect(mod.api.retryDeadLetter("ZZZZ")).rejects.toMatchObject({
        status: 503,
        message: "Orchestrator daemon is not reachable.",
      });
    });

    it("an error body with no usable detail falls back to the HTTP status line", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce({
        ok: false,
        status: 500,
        statusText: "Internal Server Error",
        json: async () => {
          throw new Error("not json");
        },
      } as unknown as Response);

      await expect(mod.api.retryDeadLetter("ZZZZ")).rejects.toMatchObject({
        status: 500,
        message: "500 Internal Server Error",
      });
    });

    it("sends the bearer token when VITE_API_TOKEN is set", async () => {
      const mod = await importLiveClient({ VITE_API_TOKEN: "secret-token" });
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ symbol: "ZZZZ", run_id: null, applies: "immediately", note: "ok" }, { status: 202 })
      );

      await mod.api.retryDeadLetter("ZZZZ");

      const [, init] = fetchMock.mock.calls[0];
      expect((init.headers as Record<string, string>)["Authorization"]).toBe("Bearer secret-token");
    });
  });

  describe("createJob() — the two meanings of HTTP 409", () => {
    it("a launcher refusal (STRING detail) is a plain ApiError carrying the real reason, not 'already running'", async () => {
      // JobType.ADVISORY now raises RuntimeError from launch_daemon_cycle when the
      // kill switch is on / the daemon is down / its token is wrong; control_api
      // maps that to 409 with a string detail.
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { detail: "The global kill switch is active, so the daemon will not start a pipeline cycle. Reason: manual halt." },
          { status: 409, ok: false }
        )
      );

      const err = (await mod.api.createJob("advisory").catch((e: unknown) => e)) as Error;
      expect(err.name).not.toBe("JobConflictError");
      expect(err).toMatchObject({ status: 409 });
      expect(err.message).toContain("kill switch is active");
      expect(err.message).toContain("manual halt");
    });

    it("a single-flight conflict (OBJECT detail) is still a JobConflictError with the existing job id", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { detail: { detail: "Job of type advisory is already running.", job_id: "job-9", job_type: "advisory" } },
          { status: 409, ok: false }
        )
      );

      const err = (await mod.api.createJob("advisory").catch((e: unknown) => e)) as Error & {
        existingJobId: string | null;
      };
      expect(err.name).toBe("JobConflictError");
      expect(err.existingJobId).toBe("job-9");
      expect(err.message).toBe("Job of type advisory is already running.");
    });
  });

  it("the Agentic Trading endpoints hit the pilots base with the right methods/body", async () => {
    const mod = await importLiveClient({ VITE_API_BASE_URL: "http://example.test:9000" });
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

    // GET /agentic/status — routes to the PILOTS base (must NOT be captured by
    // baseFor's "/status" control-API check, which matches only the bare path).
    fetchMock.mockResolvedValueOnce(jsonResponse({ mode: "off" }));
    await mod.api.getAgenticStatus();
    expect(fetchMock.mock.calls[0][0]).toBe("http://example.test:9000/agentic/status");

    // GET /agentic/discovery
    fetchMock.mockResolvedValueOnce(jsonResponse({ candidates: [], scan_configs: [] }));
    await mod.api.getAgenticDiscovery();
    expect(fetchMock.mock.calls[1][0]).toBe("http://example.test:9000/agentic/discovery");

    // PUT /agentic/scan-config — sends the request body verbatim as JSON.
    fetchMock.mockResolvedValueOnce(jsonResponse({ applies: "next_discovery_run" }));
    await mod.api.putScanConfig({
      name: "high_momentum_breakout",
      filters: { min_price: 5, rsi_max: 70 },
      enabled: true,
    });
    const [url, init] = fetchMock.mock.calls[2];
    expect(url).toBe("http://example.test:9000/agentic/scan-config");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({
      name: "high_momentum_breakout",
      filters: { min_price: 5, rsi_max: 70 },
      enabled: true,
    });
  });

  it("operator-cockpit Phase D routes hit the origin that serves them", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

    // GET /risk/var-es is a PILOTS API route (api/pilots_api.py) — it must not
    // be captured by a "/risk/" rule for the Data API, which has no such route.
    fetchMock.mockResolvedValueOnce(jsonResponse({ available: false }));
    await mod.api.getRiskVarEs(0.99, 252);
    expect(fetchMock.mock.calls[0][0]).toBe("http://localhost:8602/risk/var-es?confidence=0.99&lookback=252");

    fetchMock.mockResolvedValueOnce(jsonResponse({ positions: {}, fetched_at: "2026-11-18T13:05:00+00:00" }));
    await mod.api.getDataAccount();
    expect(fetchMock.mock.calls[1][0]).toBe("http://localhost:8603/data/account");

    fetchMock.mockResolvedValueOnce(jsonResponse([]));
    await mod.api.getPilotTrades("trend following", 500);
    expect(fetchMock.mock.calls[2][0]).toBe("http://localhost:8602/pilots/trend%20following/trades?limit=500");

    fetchMock.mockResolvedValueOnce(jsonResponse({ available: true }));
    await mod.api.getAgenticHoldings();
    expect(fetchMock.mock.calls[3][0]).toBe("http://localhost:8602/agentic/holdings");
  });

  it("getPitAudit sends the audit mode (default latest)", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
    fetchMock.mockResolvedValueOnce(jsonResponse({ verdict: "PASS" }));
    await mod.api.getPitAudit("AAPL", "2025-09-01");
    expect(fetchMock.mock.calls[0][0]).toBe(
      "http://localhost:8602/validation/pit-audit?symbol=AAPL&date=2025-09-01&mode=latest"
    );
    fetchMock.mockResolvedValueOnce(jsonResponse({ verdict: "PASS" }));
    await mod.api.getPitAudit("BRK.B", "2025-09-01", "as_of");
    expect(fetchMock.mock.calls[1][0]).toBe(
      "http://localhost:8602/validation/pit-audit?symbol=BRK.B&date=2025-09-01&mode=as_of"
    );
  });

  it("a structured or FastAPI-validation 422 detail surfaces as readable text, not [object Object]", async () => {
    const mod = await importLiveClient();
    const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

    fetchMock.mockResolvedValueOnce(
      jsonResponse({ detail: { error: "invalid_date", message: "date must be YYYY-MM-DD" } }, { status: 422 })
    );
    await expect(mod.api.getPitAudit("AAPL", "x")).rejects.toMatchObject({
      status: 422,
      message: "date must be YYYY-MM-DD",
    });

    fetchMock.mockResolvedValueOnce(
      jsonResponse(
        { detail: [{ loc: ["query", "symbol"], msg: "String should have at least 1 character", type: "string_too_short" }] },
        { status: 422 }
      )
    );
    await expect(mod.api.getPitAudit("", "2026-11-18")).rejects.toMatchObject({
      status: 422,
      message: "String should have at least 1 character",
    });

    // An unrecognisable structured detail keeps the HTTP status line.
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: { code: 7 } }, { status: 503 }));
    await expect(mod.api.getDataAccount()).rejects.toMatchObject({ status: 503, message: "503 " });

    // A plain-string detail is unchanged (the 404 vs 503 distinction on /data/account).
    fetchMock.mockResolvedValueOnce(jsonResponse({ detail: "No account snapshot available" }, { status: 404 }));
    await expect(mod.api.getDataAccount()).rejects.toMatchObject({
      status: 404,
      message: "No account snapshot available",
    });
  });

  describe("offline localStorage cache fallback (Web App Resilience gap)", () => {
    it("a successful GET is persisted to localStorage under a namespaced key", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(jsonResponse([{ id: "trend-following" }]));

      await mod.api.listPilots();

      const raw = localStorage.getItem("stockpy.cache.v1:/pilots");
      expect(raw).not.toBeNull();
      expect(JSON.parse(raw!).data).toEqual([{ id: "trend-following" }]);
    });

    it("a network failure with a prior cached response attaches cachedData/cachedAt to the rejection, but still rejects", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

      fetchMock.mockResolvedValueOnce(jsonResponse([{ id: "trend-following" }]));
      await mod.api.listPilots();

      fetchMock.mockRejectedValueOnce(new TypeError("network down"));
      await expect(mod.api.listPilots()).rejects.toMatchObject({
        status: 0,
        cachedData: [{ id: "trend-following" }],
      });
    });

    it("a network failure with no prior cache leaves cachedData undefined", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockRejectedValueOnce(new TypeError("network down"));

      await expect(mod.api.listPilots()).rejects.toMatchObject({ status: 0 });
      let caught: unknown;
      fetchMock.mockRejectedValueOnce(new TypeError("network down"));
      try {
        await mod.api.listPilots();
      } catch (e) {
        caught = e;
      }
      expect((caught as { cachedData?: unknown }).cachedData).toBeUndefined();
    });

    it("a reachable server's own error response is never masked by stale cache data", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;

      fetchMock.mockResolvedValueOnce(jsonResponse([{ id: "trend-following" }]));
      await mod.api.listPilots();

      fetchMock.mockResolvedValueOnce(
        jsonResponse({ detail: "backend error" }, { status: 500, ok: false })
      );
      await expect(mod.api.listPilots()).rejects.toMatchObject({
        status: 500,
        cachedData: undefined,
      });
    });

    it("a POST (simulate) is never written to the offline cache", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(jsonResponse({ current: {}, projected: {} }));

      await mod.api.simulatePilotAllocation("trend-following", { allocation_amount: 500 });

      expect(
        localStorage.getItem("stockpy.cache.v1:/pilots/trend-following/simulate")
      ).toBeNull();
    });
  });

  describe("in-flight GET dedupe", () => {
    it("identical concurrent GETs share one request and both get the data", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      let resolve!: (r: Response) => void;
      fetchMock.mockImplementationOnce(() => new Promise<Response>((r) => (resolve = r)));
      const a = mod.api.listPilots();
      const b = mod.api.listPilots();
      resolve(jsonResponse([{ id: "trend-following" }]));
      await expect(a).resolves.toEqual([{ id: "trend-following" }]);
      await expect(b).resolves.toEqual([{ id: "trend-following" }]);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    });

    it("a GET after the first one settled is a new request (not a cache)", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockResolvedValueOnce(jsonResponse([{ id: "a" }]));
      fetchMock.mockResolvedValueOnce(jsonResponse([{ id: "b" }]));
      await expect(mod.api.listPilots()).resolves.toEqual([{ id: "a" }]);
      await expect(mod.api.listPilots()).resolves.toEqual([{ id: "b" }]);
      expect(fetchMock).toHaveBeenCalledTimes(2);
    });

    it("a shared request that fails rejects every caller, and the next call retries", async () => {
      const mod = await importLiveClient();
      const fetchMock = fetch as unknown as ReturnType<typeof vi.fn>;
      fetchMock.mockRejectedValueOnce(new TypeError("network down"));
      fetchMock.mockResolvedValueOnce(jsonResponse([{ id: "ok" }]));
      const a = mod.api.listPilots();
      const b = mod.api.listPilots();
      await expect(a).rejects.toMatchObject({ status: 0 });
      await expect(b).rejects.toMatchObject({ status: 0 });
      await expect(mod.api.listPilots()).resolves.toEqual([{ id: "ok" }]);
      expect(fetchMock).toHaveBeenCalledTimes(2);
    });
  });
});

describe("ledgerQs (Paper Broker ?ledger=)", () => {
  it("keeps the main account's URL unchanged and sends every separate ledger", async () => {
    const { ledgerQs } = await import("./client");
    expect(ledgerQs(undefined, "?")).toBe("");
    expect(ledgerQs("main", "&")).toBe("");
    expect(ledgerQs("lab", "?")).toBe("?ledger=lab");
    // A dropped "sleeves" would silently serve the MAIN account under the sleeves ledger's name.
    expect(ledgerQs("sleeves", "&")).toBe("&ledger=sleeves");
  });
});
