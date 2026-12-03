/**
 * sweep-fixes-webapp sw102: the provider's kill-switch / advisory status poll
 * must follow safetyTelemetryEnabled (default on), not the 'portfolio'
 * auto-refresh category (default off). Rendered WITHOUT TopStatusBar so the
 * provider's own poll is what is under test.
 */
import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import type { AutomationStatus } from "../api/types";
import { AutoRefreshProvider } from "./AutoRefreshContext";
import { ExecutionModeProvider } from "./ExecutionModeContext";

const STATUS = { advisory_only: true, paper_trading: true, dry_run: true, kill_switch: { active: false, reason: null } } as unknown as AutomationStatus;

function renderProvider() {
  return render(
    <AutoRefreshProvider>
      <ExecutionModeProvider>
        <div data-testid="child" />
      </ExecutionModeProvider>
    </AutoRefreshProvider>
  );
}

describe("ExecutionModeProvider status poll", () => {
  beforeEach(() => {
    localStorage.clear();
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
    localStorage.clear();
  });

  it("polls on its own interval with the default settings (master and portfolio auto-refresh off)", async () => {
    const spy = vi.spyOn(api, "getAutomationStatus").mockResolvedValue(STATUS);
    renderProvider();
    await act(async () => {});
    expect(spy).toHaveBeenCalledTimes(1);
    await act(async () => {
      vi.advanceTimersByTime(30_000);
    });
    expect(spy).toHaveBeenCalledTimes(2);
  });

  it("does not poll when safety telemetry is switched off", async () => {
    localStorage.setItem("stockpy.auto_refresh.safety_telemetry_enabled", "0");
    const spy = vi.spyOn(api, "getAutomationStatus").mockResolvedValue(STATUS);
    renderProvider();
    await act(async () => {});
    await act(async () => {
      vi.advanceTimersByTime(90_000);
    });
    expect(spy).toHaveBeenCalledTimes(1);
  });
});
