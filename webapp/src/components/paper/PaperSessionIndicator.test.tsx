import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "../../api/client";
import type { PaperSessionStatus } from "../../api/types";
import { PaperSessionIndicator, SESSION_POLL_MS } from "./PaperSessionIndicator";

vi.mock("../../api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api/client")>();
  return { ApiError: actual.ApiError, api: { getPaperBrokerSession: vi.fn() } };
});

const BASE: PaperSessionStatus = {
  generated_at: new Date().toISOString(), state: "post", session: "post", clock_source: "offline_calendar",
  ext_skips_scope: "main_pipeline entries only", window_start: "2026-11-25T21:00:00Z",
  window_end: "2026-11-26T01:00:00Z", reason: null,
  settings: { max_spread_bps: 50, limit_buffer_bps: 10, max_quote_age_seconds: 30, exit_limit_buffer_bps: 50 },
  ext_skips_today: [{ reason: "ext_spread_too_wide", count: 120, symbols: 4 }, { reason: "ext_stale_quote", count: 1, symbols: 1 }],
  ext_skips_error: null,
};

// Details are collapsed by default; open them once the first payload has rendered.
async function expand() {
  const btn = await screen.findByTestId("paper-session-toggle");
  if (btn.getAttribute("aria-expanded") !== "true") fireEvent.click(btn);
}
function expandNow() {
  const btn = screen.getByTestId("paper-session-toggle");
  if (btn.getAttribute("aria-expanded") !== "true") fireEvent.click(btn);
}

describe("PaperSessionIndicator", () => {
  beforeEach(() => {
    vi.mocked(api.getPaperBrokerSession).mockReset();
  });
  afterEach(() => vi.useRealTimers());

  it("shows state, settings and readable skip reasons with counts", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue(BASE);
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("After-hours");
    expect(screen.getByTestId("paper-session-settings")).toHaveTextContent("50 bps");
    expect(screen.getByTestId("paper-session-settings")).toHaveTextContent("10 bps");
    expect(screen.getByTestId("paper-session-settings")).toHaveTextContent("30 s");
    const skips = screen.getByTestId("paper-session-skips");
    expect(skips).toHaveTextContent("Bid/ask spread too wide");
    expect(skips).toHaveTextContent("Bid/ask spread too wide: 4 names (120 decisions)");
    expect(skips).toHaveTextContent("1 name (1 decision)");
    expect(screen.getByTestId("paper-session-settings")).toHaveTextContent("Exit limit buffer: 50 bps");
    expect(skips).toHaveTextContent("Extended-hours quote too old");
    expect(skips).not.toHaveTextContent("ext_spread_too_wide");
  });

  it("null settings render an em dash and no skips renders 'none'", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({
      ...BASE, settings: { max_spread_bps: null, limit_buffer_bps: null, max_quote_age_seconds: null, exit_limit_buffer_bps: null }, ext_skips_today: [],
    });
    render(<PaperSessionIndicator />);
    await expand();
    const settings = screen.getByTestId("paper-session-settings");
    expect(settings.textContent?.match(/—/g)?.length).toBe(4);
    expect(screen.getByTestId("paper-session-skips")).toHaveTextContent("none");
  });

  it("unknown state: says Unknown, window unknown, skips unavailable with the error", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({
      ...BASE, state: "unknown", session: null, window_start: null, window_end: null, reason: "ext_clock_failed",
      ext_skips_today: null, ext_skips_error: "orders db unreadable",
    });
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("Unknown");
    expect(screen.getByTestId("paper-session-state")).not.toHaveTextContent("Regular");
    expect(screen.getByTestId("paper-session-window-end")).toHaveTextContent("Window unknown");
    expect(screen.getByTestId("paper-session-reason")).toHaveTextContent("Session clock unavailable");
    expect(screen.getByTestId("paper-session-skips")).toHaveTextContent("unavailable (orders db unreadable)");
  });

  it("closed state is shown as Closed with an em-dash window", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({
      ...BASE, state: "closed", session: null, window_start: null, window_end: null,
    });
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("Closed");
    expect(screen.queryByTestId("paper-session-window-end")).toBeNull();
  });

  it("regular state shows no window text", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({ ...BASE, state: "regular", session: "regular", window_start: null, window_end: null });
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("Regular");
    expect(screen.queryByTestId("paper-session-window-end")).toBeNull();
    expect(screen.getByTestId("paper-session-indicator")).not.toHaveTextContent("Window ends");
  });

  it("renders clock_source and an as-of time", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue(BASE);
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-clock-source")).toHaveTextContent("clock: offline calendar");
    expect(screen.getByTestId("paper-session-as-of")).toHaveTextContent("as of");
  });

  // The second poll's rejection is settled by hand inside act() so the failure lands deterministically.
  function failNextPoll(msg: string): () => void {
    let rejectFn: (e: Error) => void = () => {};
    vi.mocked(api.getPaperBrokerSession).mockImplementation(() => new Promise<PaperSessionStatus>((_, rej) => { rejectFn = rej; }));
    return () => rejectFn(new Error(msg));
  }

  it("a poll failure after a success keeps the last state and shows a note", async () => {
    vi.useFakeTimers();
    vi.mocked(api.getPaperBrokerSession).mockResolvedValueOnce(BASE);
    const { unmount } = render(<PaperSessionIndicator />);
    await act(async () => { await Promise.resolve(); });
    expandNow();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("After-hours");
    const fail = failNextPoll("boom");
    await act(async () => { vi.advanceTimersByTime(SESSION_POLL_MS); await Promise.resolve(); });
    await act(async () => { fail(); await Promise.resolve(); });
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("After-hours");
    expect(screen.getByTestId("paper-session-stale-note")).toHaveTextContent("Last update failed");
    expect(screen.getByTestId("paper-session-stale-note")).toHaveTextContent("boom");
    unmount();
    vi.useRealTimers();
  });

  it("after a long outage the state is Unknown, not the old state", async () => {
    vi.useFakeTimers();
    vi.mocked(api.getPaperBrokerSession).mockResolvedValueOnce({ ...BASE, state: "regular", session: "regular", window_end: null });
    const { unmount } = render(<PaperSessionIndicator />);
    await act(async () => { await Promise.resolve(); });
    expandNow();
    const fail = failNextPoll("down");
    await act(async () => { vi.advanceTimersByTime(6 * 60_000); await Promise.resolve(); });
    await act(async () => { fail(); await Promise.resolve(); });
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("Unknown");
    expect(screen.getByTestId("paper-session-state")).not.toHaveTextContent("Regular");
    expect(screen.getByTestId("paper-session-stale-note")).toHaveTextContent("too old");
    unmount();
    vi.useRealTimers();
  });

  it("does not poll while the tab is hidden", async () => {
    vi.useFakeTimers();
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue(BASE);
    const vis = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    render(<PaperSessionIndicator />);
    await act(async () => { await Promise.resolve(); });
    await act(async () => { vi.advanceTimersByTime(SESSION_POLL_MS * 2); await Promise.resolve(); });
    expect(api.getPaperBrokerSession).toHaveBeenCalledTimes(1);
    vis.mockReturnValue("visible");
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    // Refetches immediately on becoming visible, without waiting for the next poll.
    expect(api.getPaperBrokerSession).toHaveBeenCalledTimes(2);
    await act(async () => { vi.advanceTimersByTime(SESSION_POLL_MS); await Promise.resolve(); });
    expect(api.getPaperBrokerSession).toHaveBeenCalledTimes(3);
    vis.mockRestore();
  });

  it("a payload older than 5 minutes is shown as Unknown with a note even with no error", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({ ...BASE, generated_at: new Date(Date.now() - 10 * 60_000).toISOString() });
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("Unknown");
    expect(screen.getByTestId("paper-session-age-note")).toHaveTextContent("Status is older than 5 minutes");
  });

  it("an unparseable generated_at is shown as Unknown with the age note", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({ ...BASE, generated_at: "not-a-date" });
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("Unknown");
    expect(screen.getByTestId("paper-session-age-note")).toBeInTheDocument();
  });

  it("a fresh payload has no age note, and a held payload ages out on a re-render without new data", async () => {
    vi.useFakeTimers();
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue(BASE);
    const vis = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    render(<PaperSessionIndicator />);
    await act(async () => { await Promise.resolve(); });
    expect(screen.queryByTestId("paper-session-age-note")).toBeNull();
    expandNow();
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("After-hours");
    // Hidden for hours: no poll ran. On return the stale state must not show as live.
    vi.setSystemTime(Date.now() + 3 * 3600_000);
    vi.mocked(api.getPaperBrokerSession).mockImplementation(() => new Promise<PaperSessionStatus>(() => {}));
    vis.mockReturnValue("visible");
    await act(async () => { document.dispatchEvent(new Event("visibilitychange")); });
    expect(api.getPaperBrokerSession).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("paper-session-state")).toHaveTextContent("Unknown");
    expect(screen.getByTestId("paper-session-age-note")).toBeInTheDocument();
    vis.mockRestore();
  });

  it("renders the scope note when present", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({ ...BASE, ext_skips_scope: "main_pipeline entries only" });
    render(<PaperSessionIndicator />);
    await expand();
    expect(screen.getByTestId("paper-session-skips-scope")).toHaveTextContent("main_pipeline entries only");
  });

  it("shows an error when the request fails", async () => {
    vi.mocked(api.getPaperBrokerSession).mockRejectedValueOnce(new Error("boom"));
    render(<PaperSessionIndicator />);
    expect(await screen.findByTestId("paper-session-error")).toHaveTextContent("boom");
  });

  it("polls on the interval without refetching on re-render", async () => {
    vi.useFakeTimers();
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue(BASE);
    const { rerender } = render(<PaperSessionIndicator />);
    await act(async () => { await Promise.resolve(); });
    rerender(<PaperSessionIndicator />);
    expect(api.getPaperBrokerSession).toHaveBeenCalledTimes(1);
    await act(async () => { vi.advanceTimersByTime(SESSION_POLL_MS); await Promise.resolve(); });
    expect(api.getPaperBrokerSession).toHaveBeenCalledTimes(2);
  });

  it("collapsed by default: one-line chip with state, tag and skip count, details hidden", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue(BASE);
    render(<PaperSessionIndicator />);
    const toggle = await screen.findByTestId("paper-session-toggle");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("paper-session-chip-state")).toHaveTextContent("After-hours");
    expect(screen.getByTestId("paper-session-chip-skips")).toHaveTextContent("121 ext skips today");
    expect(screen.queryByTestId("paper-session-settings")).toBeNull();
    expect(screen.queryByTestId("paper-session-skips")).toBeNull();
    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByTestId("paper-session-settings")).toBeInTheDocument();
    fireEvent.click(toggle);
    expect(screen.queryByTestId("paper-session-settings")).toBeNull();
  });

  it("chip shows unavailable skips and a stale warning for an old payload", async () => {
    vi.mocked(api.getPaperBrokerSession).mockResolvedValue({
      ...BASE, generated_at: new Date(Date.now() - 10 * 60_000).toISOString(), ext_skips_today: null, ext_skips_error: "x",
    });
    render(<PaperSessionIndicator />);
    expect(await screen.findByTestId("paper-session-chip-skips")).toHaveTextContent("ext skips unavailable");
    expect(screen.getByTestId("paper-session-chip-warning")).toBeInTheDocument();
  });
});
