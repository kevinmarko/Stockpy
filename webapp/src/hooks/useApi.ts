import { useCallback, useEffect, useState } from "react";
import { ApiError } from "../api/client";

export interface AsyncState<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  status: number | null; // HTTP-ish status (404 => "not run yet")
  // True when `data` was served from client.ts's localStorage offline-cache
  // fallback (the network was unreachable) rather than a live response.
  stale: boolean;
  cachedAt: string | null; // ISO timestamp the stale `data` was cached at
  // True while a fetch is in flight AND `data` was produced by this same
  // request (same `deps`) -- i.e. a reload() or poll tick, not a switch to a
  // different symbol/id/horizon. Screens gate content on
  // `(!loading || refreshing) && data` so a refresh keeps the last good
  // content on screen instead of unmounting it, while a deps change still
  // hides the previous entity's data (it never shows under the new one).
  refreshing: boolean;
  reload: () => void;
}

/** Element-wise Object.is: a deps array rebuilt every render with the same
 *  primitives compares equal; a fresh object/array element does not, which
 *  safely degrades to "not a refresh" (the previous blank-while-loading). */
function sameDeps(a: readonly unknown[] | null, b: readonly unknown[]): boolean {
  if (a == null || a.length !== b.length) return false;
  return a.every((v, i) => Object.is(v, b[i]));
}

/**
 * Generic async loader. `fn` is re-invoked whenever any value in `deps` changes.
 * Distinguishes a 404 (honest "not produced yet") from a hard error via `status`.
 */
export function useApi<T>(
  fn: () => Promise<T>,
  deps: unknown[] = []
): AsyncState<T> {
  const [data, setData] = useState<T | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<number | null>(null);
  const [stale, setStale] = useState(false);
  const [cachedAt, setCachedAt] = useState<string | null>(null);
  const [tick, setTick] = useState(0);
  // The deps the current `data` was fetched for (null when there is no data).
  const [dataDeps, setDataDeps] = useState<readonly unknown[] | null>(null);

  const reload = useCallback(() => setTick((t) => t + 1), []);

  useEffect(() => {
    // A per-invocation flag, NOT a shared ref: this effect re-runs on every
    // `reload()` (tick changes), and a shared `useRef` reset to `true` at
    // the top of EACH invocation would let an OLDER, still-in-flight fetch's
    // `.then` pass its "still alive" check just because a NEWER invocation
    // already flipped the shared ref back to true -- letting a stale
    // response overwrite state a newer, already-resolved reload() correctly
    // set. Capturing `cancelled` fresh in this closure means only THIS
    // invocation's own cleanup can ever flip it, so an old response from a
    // superseded reload() is reliably ignored regardless of resolution
    // order between overlapping calls (e.g. two reload()s fired back to
    // back before the first's response lands).
    let cancelled = false;
    const runDeps = deps;
    setLoading(true);
    setError(null);
    setStatus(null);
    fn()
      .then((d) => {
        if (cancelled) return;
        setData(d);
        setDataDeps(runDeps);
        setStale(false);
        setCachedAt(null);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        if (e instanceof ApiError && e.cachedData !== undefined) {
          // Offline fallback: render the cached response as real data (not an
          // error screen) and flag it `stale` so a screen can note it's cached.
          setData(e.cachedData as T);
          setDataDeps(runDeps);
          setStale(true);
          setCachedAt(e.cachedAt ?? null);
          setError(null);
          setStatus(null);
          return;
        }
        setData(null);
        setDataDeps(null);
        setStale(false);
        setCachedAt(null);
        if (e instanceof ApiError) {
          setError(e.message);
          setStatus(e.status);
        } else {
          setError(e instanceof Error ? e.message : "Unknown error");
          setStatus(null);
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, tick]);

  const refreshing = loading && data !== null && sameDeps(dataDeps, deps);

  return { data, loading, error, status, stale, cachedAt, refreshing, reload };
}
