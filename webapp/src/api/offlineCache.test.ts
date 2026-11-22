import { afterEach, describe, expect, it, vi } from "vitest";
import {
  CACHE_WRITE_MIN_INTERVAL_MS,
  clearAllCacheEntries,
  evictOldestEntries,
  readCacheEntry,
  writeCacheEntry,
  writeCacheEntryThrottled,
} from "./offlineCache";

describe("offlineCache", () => {
  afterEach(() => {
    clearAllCacheEntries(); // also resets the write throttle
    localStorage.clear();
    vi.restoreAllMocks();
  });

  it("round-trips a written value with an ISO cachedAt timestamp", () => {
    writeCacheEntry("/pilots", [{ id: "trend-following" }]);
    const entry = readCacheEntry<{ id: string }[]>("/pilots");
    expect(entry).not.toBeNull();
    expect(entry!.data).toEqual([{ id: "trend-following" }]);
    expect(Number.isNaN(Date.parse(entry!.cachedAt))).toBe(false);
  });

  it("namespaces keys so two different paths never collide", () => {
    writeCacheEntry("/pilots", "a");
    writeCacheEntry("/portfolio", "b");
    expect(readCacheEntry<string>("/pilots")?.data).toBe("a");
    expect(readCacheEntry<string>("/portfolio")?.data).toBe("b");
  });

  it("returns null for a key that was never written", () => {
    expect(readCacheEntry("/never-written")).toBeNull();
  });

  it("returns null (never throws) for malformed JSON already in storage", () => {
    localStorage.setItem("stockpy.cache.v1:/pilots", "{not json");
    expect(readCacheEntry("/pilots")).toBeNull();
  });

  it("returns null for a stored value missing the cachedAt field", () => {
    localStorage.setItem("stockpy.cache.v1:/pilots", JSON.stringify({ data: [] }));
    expect(readCacheEntry("/pilots")).toBeNull();
  });

  it("a write failure (quota exceeded) is swallowed, not thrown", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("quota exceeded", "QuotaExceededError");
    });
    expect(() => writeCacheEntry("/pilots", [1, 2, 3])).not.toThrow();
  });

  it("a corrupt localStorage.getItem throw degrades to null, not an exception", () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage disabled");
    });
    expect(readCacheEntry("/pilots")).toBeNull();
  });

  it("overwriting a key replaces the previous cachedAt/data pair", () => {
    writeCacheEntry("/pilots", "first");
    const first = readCacheEntry<string>("/pilots");
    writeCacheEntry("/pilots", "second");
    const second = readCacheEntry<string>("/pilots");
    expect(first!.data).toBe("first");
    expect(second!.data).toBe("second");
  });

  it("throttled writes rewrite a key at most once per interval", () => {
    const t0 = 1_000_000;
    writeCacheEntryThrottled("/status", "v1", t0);
    writeCacheEntryThrottled("/status", "v2", t0 + 1_500); // a 1.5 s poll: skipped
    expect(readCacheEntry("/status")!.data).toBe("v1");
    writeCacheEntryThrottled("/other", "x", t0 + 1_500); // other keys are independent
    expect(readCacheEntry("/other")!.data).toBe("x");
    writeCacheEntryThrottled("/status", "v3", t0 + CACHE_WRITE_MIN_INTERVAL_MS);
    expect(readCacheEntry("/status")!.data).toBe("v3");
  });

  it("a failed throttled write does not start the throttle window", () => {
    const spy = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("quota exceeded", "QuotaExceededError");
    });
    writeCacheEntryThrottled("/status", "lost", 5_000);
    spy.mockRestore();
    writeCacheEntryThrottled("/status", "kept", 5_001);
    expect(readCacheEntry("/status")!.data).toBe("kept");
  });

  it("on quota exceeded, evicts the oldest entries and retries the write", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(new Date("2026-11-01T00:00:00Z"));
      writeCacheEntry("/old-1", "a");
      vi.setSystemTime(new Date("2026-11-02T00:00:00Z"));
      writeCacheEntry("/old-2", "b");
      vi.setSystemTime(new Date("2026-11-03T00:00:00Z"));
      writeCacheEntry("/new", "c");
      localStorage.setItem("unrelated-key", "kept"); // not ours: never evicted
      const real = Storage.prototype.setItem;
      let failures = 1;
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, k: string, v: string) {
        if (failures-- > 0) throw new DOMException("quota exceeded", "QuotaExceededError");
        return real.call(this, k, v);
      });
      expect(writeCacheEntry("/fresh", "d")).toBe(true);
      expect(readCacheEntry("/old-1")).toBeNull(); // oldest half of 3 -> 1 removed
      expect(readCacheEntry("/old-2")!.data).toBe("b");
      expect(readCacheEntry("/new")!.data).toBe("c");
      expect(readCacheEntry("/fresh")!.data).toBe("d");
      expect(localStorage.getItem("unrelated-key")).toBe("kept");
    } finally {
      vi.useRealTimers();
    }
  });

  it("evictOldestEntries on an empty cache removes nothing", () => {
    expect(evictOldestEntries(0.5)).toBe(0);
  });
});
