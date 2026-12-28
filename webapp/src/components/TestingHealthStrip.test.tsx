import { render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api/client";
import {
  MOCK_TESTING_HEALTH,
  MOCK_TESTING_HEALTH_DEFERRED,
  MOCK_TESTING_HEALTH_DEGRADED,
  MOCK_TESTING_HEALTH_EMPTY,
} from "../api/mock";
import type { TestingHealth } from "../api/types";
import { TestingHealthStrip, TestingHealthView, dash } from "./TestingHealthStrip";

afterEach(() => vi.restoreAllMocks());

function tile(id: string) {
  return screen.getByTestId(id);
}

/** The dot's accessible label: "healthy" (green), "needs attention" (red), "unknown" (grey ?), "warning". */
function dotLabel(id: string): string | null {
  return within(tile(id)).getAllByLabelText(/healthy|needs attention|unknown|warning/)[0].getAttribute("aria-label");
}

describe("TestingHealthView", () => {
  it("healthy: green CI, track record, scheduler counts; batch open is a dash with its reason, never 0", () => {
    render(<TestingHealthView data={MOCK_TESTING_HEALTH} />);
    expect(dotLabel("th-tile-nightly")).toBe("healthy");
    expect(tile("th-tile-nightly")).toHaveTextContent("Passed");
    expect(tile("th-tile-nightly")).toHaveTextContent("9h ago");
    expect(screen.queryByTestId("th-nightly-failed")).toBeNull();
    expect(screen.getByTestId("th-nightly-ran-on")).toHaveTextContent(/^Tested version 0aa2ab2b3$/);
    expect(screen.queryByTestId("th-nightly-other")).toBeNull();
    expect(tile("th-tile-track")).toHaveTextContent("38 / 50 closed");
    expect(tile("th-tile-track")).toHaveTextContent("4 open · Kelly sample ~2027-01-19");
    expect(dotLabel("th-tile-lab")).toBe("healthy");
    expect(screen.getByTestId("th-lab-counts")).toHaveTextContent("6 waiting");
    expect(screen.queryByTestId("th-lab-attention")).toBeNull();
    expect(tile("th-tile-batch")).toHaveTextContent("#13 (2026-11-30)");
    expect(tile("th-tile-batch")).toHaveTextContent("19 raised · 18 listed");
    expect(screen.getByTestId("th-batch-open")).toHaveTextContent("—");
    expect(screen.getByTestId("th-batch-open-reason")).toHaveTextContent("no machine-readable open count");
    // open unknown -> grey, never green
    expect(dotLabel("th-tile-batch")).toBe("unknown");
    expect(screen.getByTestId("th-experiment-steps")).toHaveTextContent("forward test ran");
    expect(screen.queryByTestId("th-error")).toBeNull();
  });

  it("degraded: failed CI is red with its failed steps; held + error rows; unavailable track record; missing doc", () => {
    render(<TestingHealthView data={MOCK_TESTING_HEALTH_DEGRADED} />);
    expect(dotLabel("th-tile-nightly")).toBe("needs attention");
    expect(screen.getByTestId("th-nightly-failed")).toHaveTextContent("Failed: nightly");
    expect(screen.getByTestId("th-nightly-ran-on")).toHaveTextContent("Ran on Kevins-Mac-Studio, tested version 0aa2ab2b3");
    expect(screen.getByTestId("th-nightly-other")).toHaveTextContent("Also on the Mac running this app: deferred (nothing ran), 10h ago");
    expect(dotLabel("th-tile-lab")).toBe("needs attention");
    const att = screen.getByTestId("th-lab-attention");
    expect(att).toHaveTextContent("L5 held: coverage frozen");
    expect(att).toHaveTextContent("L7 error: coverage pass failed");
    expect(tile("th-tile-track")).toHaveTextContent("— / — closed");
    expect(tile("th-tile-track")).toHaveTextContent("— open");
    expect(dotLabel("th-tile-track")).toBe("unknown");
    expect(screen.getByTestId("th-track-reason")).toHaveTextContent("database is locked");
    expect(tile("th-tile-batch")).toHaveTextContent("No review doc");
    expect(dotLabel("th-tile-batch")).toBe("unknown");
    expect(screen.getByTestId("th-batch-reason")).toHaveTextContent("no batch review doc found");
    expect(screen.getByTestId("th-experiment-steps")).toHaveTextContent("forward test failed");
  });

  it("deferred: a warning, never green; a paused sleeve shows no detail text", () => {
    render(<TestingHealthView data={MOCK_TESTING_HEALTH_DEFERRED} />);
    expect(dotLabel("th-tile-nightly")).toBe("warning");
    expect(tile("th-tile-nightly")).toHaveTextContent("Deferred (nothing ran)");
    expect(screen.queryByTestId("th-nightly-failed")).toBeNull();
    expect(dotLabel("th-tile-lab")).toBe("warning");
    const att = screen.getByTestId("th-lab-attention");
    expect(att.textContent).toBe("A lab sleeve is paused");
  });

  it("empty (route fallback): every tile unknown/grey with its reason, the error notice, nulls as dashes", () => {
    render(<TestingHealthView data={MOCK_TESTING_HEALTH_EMPTY} />);
    expect(screen.getByTestId("th-error")).toHaveTextContent("testing health unavailable");
    for (const id of ["th-tile-nightly", "th-tile-track", "th-tile-lab", "th-tile-batch"]) {
      expect(dotLabel(id)).toBe("unknown");
      expect(tile(id)).toHaveAttribute("data-state", "unknown");
    }
    expect(tile("th-tile-nightly")).toHaveTextContent("Unknown");
    expect(tile("th-tile-nightly")).toHaveTextContent("no finished run on record");
    expect(tile("th-tile-lab")).toHaveTextContent("No pass on record");
    expect(tile("th-tile-track")).toHaveTextContent("— / — closed");
    expect(screen.getByTestId("th-experiment-steps")).toHaveTextContent("testing health unavailable");
    expect(screen.queryByText(/\b0 open\b/)).toBeNull();
  });

  it("an in-progress run and the guard-log fallback are shown; open 0 is green, open > 0 red", () => {
    const data: TestingHealth = {
      ...MOCK_TESTING_HEALTH,
      nightly_ci: { ...MOCK_TESTING_HEALTH.nightly_ci, in_progress: true },
      lab_scheduler: { ...MOCK_TESTING_HEALTH_EMPTY.lab_scheduler, reason: "no last-pass record yet",
        guards_log_last_at: "2026-11-28T07:31:00+00:00" },
      batch_review: { ...MOCK_TESTING_HEALTH.batch_review, open: 0, open_reason: null },
    };
    const { rerender } = render(<TestingHealthView data={data} />);
    expect(screen.getByTestId("th-nightly-running")).toBeInTheDocument();
    expect(screen.getByTestId("th-lab-guards-at")).toHaveTextContent("2026-11-28");
    expect(dotLabel("th-tile-batch")).toBe("healthy");
    expect(screen.getByTestId("th-batch-open")).toHaveTextContent("0");
    rerender(<TestingHealthView data={{ ...data, batch_review: { ...data.batch_review, open: 2 } }} />);
    expect(dotLabel("th-tile-batch")).toBe("needs attention");
  });

  it("compact drops the track-record tile and the experiment-steps line", () => {
    render(<TestingHealthView data={MOCK_TESTING_HEALTH} variant="compact" />);
    expect(screen.queryByTestId("th-tile-track")).toBeNull();
    expect(screen.queryByTestId("th-experiment-steps")).toBeNull();
    expect(screen.getByTestId("th-tile-nightly")).toBeInTheDocument();
  });

  it("dash renders null and NaN as an em dash, numbers as themselves", () => {
    expect(dash(null)).toBe("—");
    expect(dash(undefined)).toBe("—");
    expect(dash(Number.NaN)).toBe("—");
    expect(dash(0)).toBe("0");
  });
});

describe("TestingHealthStrip (fetching)", () => {
  it("fetches once and renders the view", async () => {
    const spy = vi.spyOn(api, "getTestingHealth").mockResolvedValue(MOCK_TESTING_HEALTH);
    render(<TestingHealthStrip />);
    expect(await screen.findByTestId("testing-health-strip")).toBeInTheDocument();
    expect(spy).toHaveBeenCalledTimes(1);
  });

  it("a failed fetch is a warn notice with the error, never a green strip", async () => {
    vi.spyOn(api, "getTestingHealth").mockRejectedValue(new Error("network down"));
    render(<TestingHealthStrip />);
    expect(await screen.findByTestId("th-fetch-error")).toHaveTextContent("network down");
    expect(screen.queryByTestId("testing-health-strip")).toBeNull();
  });
});

it("with another Mac's run shown, a line about this one says which Mac it means", () => {
  const ci = {
    ...MOCK_TESTING_HEALTH_DEGRADED.nightly_ci, in_progress: true,
    other: { host: null, result: "unknown" as const, age_hours: 1, head: null, reason: "last_status is malformed" },
  };
  render(<TestingHealthView data={{ ...MOCK_TESTING_HEALTH, nightly_ci: ci }} />);
  expect(screen.getByTestId("th-nightly-running")).toHaveTextContent("A run is in progress on the Mac running this app");
  expect(screen.getByTestId("th-nightly-other")).toHaveTextContent("On the Mac running this app: last_status is malformed");
});

it("a nightly report that cannot be used is named, and an older payload without the new fields still renders", () => {
  const { unmount } = render(<TestingHealthView data={MOCK_TESTING_HEALTH_DEFERRED} />);
  expect(screen.getByTestId("th-nightly-other")).toHaveTextContent("another Mac sent a nightly report this app can't read");
  unmount();
  const { host: _h, head: _c, other: _o, ...old } = MOCK_TESTING_HEALTH.nightly_ci;
  render(<TestingHealthView data={{ ...MOCK_TESTING_HEALTH, nightly_ci: old as TestingHealth["nightly_ci"] }} />);
  expect(screen.getByTestId("th-tile-nightly")).toHaveTextContent("Passed");
  expect(screen.queryByTestId("th-nightly-ran-on")).toBeNull();
});
