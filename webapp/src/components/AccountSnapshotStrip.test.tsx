/**
 * AccountSnapshotStrip.test.tsx — GET /data/account as-of strip on Portfolio:
 * fresh, stale (past the 20 h window), 404 vs 503 told apart, and loading.
 */
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ACCOUNT_SNAPSHOT_FRESH_HOURS, AccountSnapshotStrip, snapshotAgeHours } from "./AccountSnapshotStrip";
import { api } from "../api/client";
import { MOCK_DATA_ACCOUNT_STALE, mockDataAccount } from "../api/mock";
import { ApiError, type DataAccountSnapshot } from "../api/types";

describe("AccountSnapshotStrip", () => {
  afterEach(() => vi.restoreAllMocks());

  it("a fresh snapshot shows its as-of time and age, with no stale warning", async () => {
    vi.spyOn(api, "getDataAccount").mockResolvedValue(
      mockDataAccount(new Date(Date.now() - 2 * 3600_000).toISOString())
    );
    render(<AccountSnapshotStrip />);
    expect(await screen.findByTestId("account-snapshot-age")).toHaveTextContent("2.0 h old");
    expect(screen.getByTestId("account-snapshot-asof")).toHaveTextContent(/^as of /);
    expect(screen.getByText("6 positions")).toBeInTheDocument();
    expect(screen.queryByTestId("account-snapshot-stale")).toBeNull();
  });

  it("a snapshot past the freshness window shows the stale warning with its age", async () => {
    vi.spyOn(api, "getDataAccount").mockResolvedValue(MOCK_DATA_ACCOUNT_STALE);
    render(<AccountSnapshotStrip />);
    const warn = await screen.findByTestId("account-snapshot-stale");
    expect(warn).toHaveTextContent(/31\.0 h old, past the 20 h/);
    expect(ACCOUNT_SNAPSHOT_FRESH_HOURS).toBe(20);
  });

  it("404 reads as 'none stored yet'; 503 shows the read-failure detail; neither shows an age", async () => {
    vi.spyOn(api, "getDataAccount").mockRejectedValueOnce(new ApiError("No account snapshot available", 404));
    const { unmount } = render(<AccountSnapshotStrip />);
    expect(await screen.findByTestId("account-snapshot-error")).toHaveTextContent(
      "No account snapshot has been stored yet."
    );
    expect(screen.queryByTestId("account-snapshot-age")).toBeNull();
    unmount();

    vi.spyOn(api, "getDataAccount").mockRejectedValueOnce(
      new ApiError("Account snapshot read failed (RuntimeError)", 503)
    );
    render(<AccountSnapshotStrip />);
    const err = await screen.findByTestId("account-snapshot-error");
    expect(err).toHaveTextContent(/Couldn't read the account snapshot \(Account snapshot read failed \(RuntimeError\)\)/);
    expect(screen.queryByTestId("account-snapshot-age")).toBeNull();
  });

  it("an unreachable Data API says the age is unknown", async () => {
    vi.spyOn(api, "getDataAccount").mockRejectedValue(new ApiError("Network error reaching the API", 0));
    render(<AccountSnapshotStrip />);
    expect(await screen.findByTestId("account-snapshot-error")).toHaveTextContent(/not reachable.*age is unknown/);
  });

  it("shows loading before the response", () => {
    vi.spyOn(api, "getDataAccount").mockReturnValue(new Promise<DataAccountSnapshot>(() => {}));
    render(<AccountSnapshotStrip />);
    expect(screen.getByText("loading…")).toBeInTheDocument();
  });

  it("snapshotAgeHours returns null for an unparseable timestamp, never 0", () => {
    expect(snapshotAgeHours("not a date")).toBeNull();
    expect(snapshotAgeHours("2026-11-18T10:00:00+00:00", Date.parse("2026-11-18T13:00:00Z"))).toBe(3);
  });

  it("a fetched_at in the future shows clock skew and no negative age", async () => {
    vi.spyOn(api, "getDataAccount").mockResolvedValue(
      mockDataAccount(new Date(Date.now() + 0.3 * 3600_000).toISOString())
    );
    render(<AccountSnapshotStrip />);
    expect(await screen.findByTestId("account-snapshot-skew")).toHaveTextContent(
      "clock skew: snapshot time is in the future"
    );
    expect(screen.getByTestId("account-snapshot-asof")).toHaveTextContent(/^as of /);
    expect(screen.getByTestId("account-snapshot-age").textContent).not.toMatch(/h old|-\d/);
    expect(screen.queryByTestId("account-snapshot-stale")).toBeNull();
  });
});
