# Batch review 26 fixes: walkthrough

- br001/br005: `_fetch_ratios` returned `_stamp_quote_price(payload, ...)` after always calling
  `_ratios_stamp_quote`. The stamp is read only by `_refresh_cached_ratios` / `_ratios_basis_check`,
  i.e. on cache hits. `_static_payload_is_cacheable` rejects an empty ratios payload, and
  `_static_payload` with TTL <= 0 never caches, so in both cases the stamp request was pure cost.
- br002: `list(cur)[: max(top_callers, 8)]` -> `list(cur)`.
- br003: the replay branch of `_http_get` sets `_http_local.replay_sent`; `_fmp_get` clears it before
  each request and, when set, starts the stopwatch there. Thread-local, so concurrent workers never mix.
- br004: `_sweep_stale_temps` globs `.<escaped name>.*.tmp` in the target's folder and unlinks files
  whose mtime is more than 600 s old. Other targets' temps and fresh temps are kept.
- br006: `rec["sent"] = False` in the KillSwitchActiveError and generic-exception handlers;
  `summary_line` buckets those apart (`M not sent (kill_switch k, error e)`).
- br007: `mark_s` recorded right after the account/positions read; the two `to_thread` lab-DB reads
  are timed as `ledger_reads_s`.
