/**
 * offlineCache.ts — localStorage-backed response cache for the live API client.
 *
 * Every successful GET made through client.ts's `http()` is persisted here
 * (at most once per CACHE_WRITE_MIN_INTERVAL_MS per path; see
 * writeCacheEntryThrottled).
 * When a later request fails because the network is unreachable (fetch itself
 * throwing — client.ts's ApiError(status=0) case), `http()` looks up the last
 * cached response for that path and attaches it to the thrown error so the
 * `useApi` hook can serve it as real data instead of blanking the screen.
 *
 * Deliberately NOT consulted for a reachable server's own error response
 * (4xx/5xx) — that's a genuine failure, not an offline signal, and should
 * never be silently papered over with stale data.
 */

const PREFIX = "stockpy.cache.v1:";

export interface CacheEntry<T> {
  data: T;
  cachedAt: string; // ISO timestamp
}

export function readCacheEntry<T>(key: string): CacheEntry<T> | null {
  try {
    const raw = localStorage.getItem(PREFIX + key);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as CacheEntry<T>;
    if (!parsed || typeof parsed.cachedAt !== "string") return null;
    return parsed;
  } catch {
    return null;
  }
}

/**
 * Writes one entry. Returns whether it was stored. Best-effort, never throws.
 *
 * When storage is full (one key per URL, query string included, and nothing
 * else removes them), the oldest half of this module's entries is evicted and
 * the write retried once, instead of the cache silently freezing at its last
 * successful state.
 */
export function writeCacheEntry<T>(key: string, data: T): boolean {
  let serialized: string;
  try {
    const entry: CacheEntry<T> = { data, cachedAt: new Date().toISOString() };
    serialized = JSON.stringify(entry);
  } catch {
    return false;
  }
  try {
    localStorage.setItem(PREFIX + key, serialized);
    return true;
  } catch {
    /* quota exceeded / storage disabled — evict and retry once below */
  }
  try {
    if (evictOldestEntries(0.5) === 0) return false;
    localStorage.setItem(PREFIX + key, serialized);
    return true;
  } catch {
    return false; // caching is best-effort, never fatal
  }
}

/** Minimum gap between two writes of the same key from the live client. */
export const CACHE_WRITE_MIN_INTERVAL_MS = 15_000;
const lastWriteAt = new Map<string, number>();

/**
 * What client.ts's `http()` calls after each successful GET. Polled endpoints
 * (Console's status every 1.5 s, the 30 s auto-refresh) used to re-serialize
 * and rewrite their payload on the main thread every tick; the offline copy
 * only has to be recent, so a key is rewritten at most once per
 * CACHE_WRITE_MIN_INTERVAL_MS. The stored `cachedAt` stays the real write
 * time, so the "cached data from …" notice is still honest.
 */
export function writeCacheEntryThrottled<T>(key: string, data: T, now: number = Date.now()): void {
  const last = lastWriteAt.get(key);
  if (last !== undefined && now - last < CACHE_WRITE_MIN_INTERVAL_MS) return;
  if (writeCacheEntry(key, data)) lastWriteAt.set(key, now);
}

/**
 * Removes the oldest `fraction` of this module's entries (by `cachedAt`;
 * unreadable entries go first). Returns how many were removed. Never throws.
 */
export function evictOldestEntries(fraction: number): number {
  try {
    const entries: { key: string; at: number }[] = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (!k || !k.startsWith(PREFIX)) continue;
      let at = -Infinity;
      try {
        const parsed = JSON.parse(localStorage.getItem(k) ?? "") as { cachedAt?: string };
        const t = Date.parse(parsed?.cachedAt ?? "");
        if (Number.isFinite(t)) at = t;
      } catch {
        /* unreadable: evict first */
      }
      entries.push({ key: k, at });
    }
    if (entries.length === 0) return 0;
    entries.sort((a, b) => a.at - b.at);
    const n = Math.max(1, Math.floor(entries.length * fraction));
    for (const e of entries.slice(0, n)) {
      localStorage.removeItem(e.key);
      lastWriteAt.delete(e.key.slice(PREFIX.length));
    }
    return n;
  } catch {
    return 0;
  }
}

/**
 * Removes every entry this module has ever written to localStorage and
 * returns the count actually removed. Backs the Settings screen's "Clear
 * Data Cache" action.
 *
 * Unlike read/writeCacheEntry (best-effort and silent on failure, since
 * caching is only ever an optimization), this deliberately does NOT swallow
 * a storage failure — the whole point of a "clear cache" button is an
 * honest report of what happened, so a thrown error here must propagate to
 * the caller rather than be reported as a silent success (CONSTRAINT #4:
 * never tell the operator an action succeeded when it didn't).
 */
export function clearAllCacheEntries(): number {
  const keys: string[] = [];
  for (let i = 0; i < localStorage.length; i++) {
    const k = localStorage.key(i);
    if (k && k.startsWith(PREFIX)) keys.push(k);
  }
  for (const k of keys) localStorage.removeItem(k);
  lastWriteAt.clear();
  return keys.length;
}
