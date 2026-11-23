import { useCallback, useEffect, useState } from "react";
import { ApiError } from "../api/client";

export interface AsyncState<T> {
  // The last settled response, whatever deps it was fetched for. It is kept
  // across a plain `reload()` AND across a deps change until the new fetch
  // settles, so it can belong to a PREVIOUS entity (the last symbol, horizon,
  // id...). Gate entity-specific content on `currentData` instead.
  data: T | null;
  // `data` only when it was fetched for the CURRENT deps, else null. Kept
  // across a plain `reload()` (same deps, so the content can stay mounted
  // while the refetch runs), cleared the moment a dep changes (so the screen
  // never shows the previous symbol's numbers under the newly selected one --
  // CONSTRAINT #4). For a hook with `deps = []` it always equals `data`.
  currentData: T | null;
  // True while a fetch is in flight, including the render where a dep has
  // just changed but the effect that starts the new fetch has not run yet.
  // A screen that keeps content mounted during a refetch shows its skeleton
  // only for `loading && !data` (or `!currentData`).
  loading: boolean;
  error: string | null;
  status: number | null; // HTTP-ish status (404 => "not run yet")
  // True when `data` was served from client.ts's localStorage offline-cache
  // fallback (the network was unreachable) rather than a live response.
  stale: boolean;
  cachedAt: string | null; // ISO timestamp the stale `data` was cached at
  reload: () => void;
}

/** Same length and every element `Object.is`-equal: React's own deps rule. */
function sameDeps(a: readonly unknown[] | null, b: readonly unknown[]): boolean {
  return a !== null && a.length === b.length && a.every((v, i) => Object.is(v, b[i]));
}

interface Settled<T> {
  data: T | null;
  // The deps of the request this result settled for (null before the first).
  deps: unknown[] | null;
}

/**
 * Generic async loader. `fn` is re-invoked whenever any value in `deps` changes.
 * Distinguishes a 404 (honest "not produced yet") from a hard error via `status`.
 *
 * Render content under `!error && data` (or `currentData` when `deps` pick
 * the entity), NOT `!loading && !error && data`: `loading` flips true on every
 * `reload()`/auto-poll tick, so a `!loading` gate unmounts the whole block and
 * remounts it as new DOM nodes (focus, scroll and input lost, screen blanks).
 */
export function useApi<T>(
  fn: () => Promise<T>,
  deps: unknown[] = []
): AsyncState<T> {
  const [settled, setSettled] = useState<Settled<T>>({ data: null, deps: null });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<number | null>(null);
  const [stale, setStale] = useState(false);
  const [cachedAt, setCachedAt] = useState<string | null>(null);
  const [tick, setTick] = useState(0);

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
    const requestDeps = deps;
    setLoading(true);
    setError(null);
    setStatus(null);
    fn()
      .then((d) => {
        if (cancelled) return;
        setSettled({ data: d, deps: requestDeps });
        setStale(false);
        setCachedAt(null);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        if (e instanceof ApiError && e.cachedData !== undefined) {
          // Offline fallback: render the cached response as real data (not an
          // error screen) and flag it `stale` so a screen can note it's cached.
          setSettled({ data: e.cachedData as T, deps: requestDeps });
          setStale(true);
          setCachedAt(e.cachedAt ?? null);
          setError(null);
          setStatus(null);
          return;
        }
        setSettled({ data: null, deps: requestDeps });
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

  const isCurrent = sameDeps(settled.deps, deps);
  return {
    data: settled.data,
    currentData: isCurrent ? settled.data : null,
    loading: loading || !isCurrent,
    error,
    status,
    stale,
    cachedAt,
    reload,
  };
}
