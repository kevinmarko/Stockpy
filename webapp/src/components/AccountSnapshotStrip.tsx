import { api } from "../api/client";
import type { DataAccountSnapshot } from "../api/types";
import { useApi, type AsyncState } from "../hooks/useApi";
import { useAutoPoll } from "../hooks/useAutoPoll";
import { fmtDateTime, fmtNum } from "../format";
import { theme } from "../theme";
import { Notice } from "./ui";

/**
 * Freshness window for a stored account snapshot. Fixed, not a setting: it is
 * the `max_age_hours=20.0` default of `AccountSnapshot.is_stale()` and
 * `fetch_account_snapshot()` in data/robinhood_portfolio.py (the same value
 * GET /portfolio's `is_stale` uses). GET /data/account sends no staleness
 * field, so the age is computed here from `fetched_at`.
 */
export const ACCOUNT_SNAPSHOT_FRESH_HOURS = 20;

export function snapshotAgeHours(fetchedAt: string, now: number = Date.now()): number | null {
  const t = new Date(fetchedAt).getTime();
  if (Number.isNaN(t)) return null;
  return (now - t) / 3_600_000;
}

/** Plain-words reason for a failed GET /data/account. 404 = every cache tier
 * was read and none holds a snapshot (cold state); 503 = a tier could not be
 * read (`NoCachedAccountSnapshot` vs a plain read error in
 * data/robinhood_portfolio.py), so the two are reported differently. */
export function accountErrorText(state: Pick<AsyncState<unknown>, "error" | "status">): string {
  if (state.status === 404) return "No account snapshot has been stored yet.";
  if (state.status === 503)
    return `Couldn't read the account snapshot (${state.error ?? "no detail"}).`;
  if (state.status === 0) return `The Data API is not reachable, so the snapshot's age is unknown. ${state.error ?? ""}`.trim();
  return state.error ?? "The account snapshot could not be read.";
}

/**
 * AccountSnapshotStrip — "how old is the account data on this screen?" from
 * GET /data/account (the cached Robinhood snapshot; the read never logs in).
 * Shows the as-of time, its age and a warning past the freshness window. Any
 * failure shows its reason instead of an age (CONSTRAINT #4).
 */
export function AccountSnapshotStrip() {
  const acct = useApi<DataAccountSnapshot>(() => api.getDataAccount(), []);
  useAutoPoll(acct.reload, "portfolio", { hasError: acct.error != null });

  const age = acct.data ? snapshotAgeHours(acct.data.fetched_at) : null;
  // A fetched_at in the future (clock skew) gives a negative age: show the
  // time as-is with a note, never an age.
  const skewed = age != null && age < 0;
  const stale = age != null && !skewed && age > ACCOUNT_SNAPSHOT_FRESH_HOURS;
  const nPositions = acct.data ? Object.keys(acct.data.positions).length : null;

  return (
    <div
      className="card card-pad"
      data-testid="account-snapshot-strip"
      style={{ display: "flex", flexDirection: "column", gap: "var(--s-2)" }}
    >
      <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "var(--s-2)", fontSize: "var(--t-body)" }}>
        <span style={{ fontWeight: 700 }}>Account snapshot</span>
        {acct.loading && !acct.data ? (
          <span style={{ color: theme.textMuted }}>loading…</span>
        ) : acct.data ? (
          <>
            <span style={{ color: theme.textSecondary }} data-testid="account-snapshot-asof">
              as of {fmtDateTime(acct.data.fetched_at)}
            </span>
            <span className={`badge ${stale ? "badge-warn" : "badge-neutral"}`} data-testid="account-snapshot-age">
              {age == null ? "age unknown" : skewed ? "clock skew" : `${fmtNum(age, 1)} h old`}
            </span>
            {skewed && (
              <span style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }} data-testid="account-snapshot-skew">
                clock skew: snapshot time is in the future
              </span>
            )}
            {nPositions != null && (
              <span style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
                {nPositions} position{nPositions === 1 ? "" : "s"}
              </span>
            )}
            {acct.stale && (
              <span style={{ color: theme.textMuted, fontSize: "var(--t-caption)" }}>
                (offline copy cached in this browser)
              </span>
            )}
          </>
        ) : (
          <span style={{ color: theme.textSecondary }} data-testid="account-snapshot-error">
            {accountErrorText(acct)}
          </span>
        )}
      </div>
      {stale && age != null && (
        <Notice variant="warn" data-testid="account-snapshot-stale">
          <span>
            This snapshot is {fmtNum(age, 1)} h old, past the {ACCOUNT_SNAPSHOT_FRESH_HOURS} h the platform treats as
            fresh. Holdings, P&amp;L and the risk figures below describe the account at that time. Refresh it from
            Settings → Brokers (a device-approval tap on your phone).
          </span>
        </Notice>
      )}
    </div>
  );
}
