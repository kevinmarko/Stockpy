# Operator to-do — docs and housekeeping (checked 2026-11-20)

What is still waiting on you after the 2026-11-20 known-issues audit. Everything here was checked
against GitHub, the live daemon and `~/.stockpy_local` on 2026-11-20 (read-only). The daemon
(pid 83033) started 2026-11-19 13:21 ET from checkout `dcd75015b`, so every PR merged up to that
commit is live.

## A. Open items that need you

| # | Item | Doc | Exact action |
|---|------|-----|--------------|
| 1 | `.env` line 824 `WATCHLIST= # Plain text comma-separated fallback ticker list` still has its inline comment. python-dotenv keeps the comment as the value. The code now rejects it (no more cycle hang), but it is still wrong, and **4 more keys** are in the same style: `REDDIT_CLIENT_SECRET` (line 720), `MARKET_DATA_WS_SYMBOLS` (811), `MCP_DATABASE_URL_RO` (821), `ALERT_EMAIL_SMTP_PASSWORD` (836). Agents may not write `.env`. | [watchlist_env_inline_comment_hang](../docs/known_issues/watchlist_env_inline_comment_hang.md) | Edit `.env` yourself: move each trailing `# comment` onto its own line above the key (or delete it) so each reads `KEY=`. The daemon re-reads `.env` only on restart: `launchctl kickstart -k gui/$(id -u)/com.investyo.stack` (check the label with `launchctl list \| grep investyo`). Found by a `KEY=<spaces># comment` grep on 2026-11-20 (the original write-up listed 9 other keys; only these 4 still match). |
| 2 | **PR #1178** (opt-in `HMM_GATE_BEAR_STATE_ONLY`, default off) has been open since 2026-11-17. The `main_pipeline` paper book is losing (26 closed, 38% win rate, realized −$2,683.57; 5 open, −$2,392 unrealized, 64% Energy). Any fix is feature-freeze territory. | [paper_pipeline_losses_regime_flip_entries_2026_11](../docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md) | Decide: approve/merge #1178 (and whether to flip the flag), pick one of the options in that doc's "Options" section, or leave it. `python scripts/feature_freeze_status.py` says the freeze is still on (26 of 30). |
| 3 | Stray repo-relative `output/scan_candidates.json` (dated 2026-09-01, 25 candidates) in the main checkout. Separately, the live `~/.stockpy_local/output/scan_candidates.json` is from 2026-11-02, so every universe build logs the >7-day-stale WARNING. | [agentic_discovery_wrote_repo_relative_output](../docs/known_issues/agentic_discovery_wrote_repo_relative_output.md) | (a) Decide whether to move the stray file into `~/.stockpy_local/output/` (adds its symbols to the tracked universe) or delete it. (b) Re-run the discovery scan (the 08:10 weekday scheduled task, or ask for `/agentic-discovery`) to refresh the live file. |
| 4 | Burn-in: the 2026-11-19 `review.json` says `ready: false`, 0 of 10 review days complete. | `docs/RUNBOOK.md`, `/rh-agentic-review` | Nothing to do except keep tapping approvals. Going live stays your settings change. |
| 5 | Delete the old DB backups (section C). | — | Reply with the OK (all eight, or a subset). |

## B. Checked and already closed (nothing to do — do not act on older notes saying otherwise)

| Item | Evidence |
|------|----------|
| Runtime-flags execution-mode store fix "pending sign-off" | Operator-approved and fixed 2026-10-05; the two test-planted live store entries were deleted the same day (`runtime_flags_audit.jsonl`). Doc: [runtime_flags_store_test_contamination_2026_10](../docs/known_issues/runtime_flags_store_test_contamination_2026_10.md). |
| Live `schema_version` stamp correction | Live DB reads `schema_version = (1, 1, '2026-10-02T15:13:54.593Z')`; code fix PR #1099 merged 2026-10-02. Doc: [historical_store_schema_version_stamp_drift](../docs/known_issues/historical_store_schema_version_stamp_drift.md). |
| Robinhood device-approval login "not verified against a real account" | The scheduled 08:40 login has succeeded 15+ times (first 2026-10-29, latest 2026-11-19); the 180 s deadline fired and the fetch failed cleanly on 2026-11-20 05:37 (push not approved). Doc updated: [robinhood_device_approval_login_hang_risk](../docs/known_issues/robinhood_device_approval_login_hang_risk.md). Still unverified: denied-vs-ignored, cold order-ingest budget. |
| Symbol-rating test rows "awaiting cleanup" | Cleanup already applied (pre-cleanup backup dated 2026-10-05); dry run 2026-11-20 matches 0 rows. Doc: [symbol_rating_burst_rows_test_leakage](../docs/known_issues/symbol_rating_burst_rows_test_leakage.md). |
| Claude Code login for the Reviewer timer | `agentic/review/2026-11-19/review.json` was written 2026-11-19 16:41, so the headless login works. |
| Keyless synthetic-data exposure | `FRED_API_KEY` is set and both 2026-11-19 daemon starts log `data_engine=DataEngine`. |
| `PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED`, `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT` | You turned both on 2026-11-16 in the runtime-flags store ("turn both on", #1173/#1174). |

## C. Old database backups in `~/.stockpy_local` (NOTHING deleted — your OK required)

The live `quant_platform.db` (1.02 GB, `PRAGMA quick_check` = ok on 2026-11-20) and its `-wal`/`-shm`
are **not** in this list and must not be touched. The nine full-DB backups below total **7.2 GB**
(not 3 GB: `backups/` and `db_backups/` hold five of them). Each is a pre-change snapshot of a
change that is now verified live, so only the newest is worth keeping as a rollback point.

| Size | Date | File (under `~/.stockpy_local/`) | Recommendation |
|-----:|------|-----------------------------------|----------------|
| 835 MB | 2026-10-12 | `backups/quant_platform_pre_spy_kelly_removal_20261012T100014Z.db` | **Keep** — newest snapshot, taken before the last manual DB edit. |
| 818 MB | 2026-10-05 | `backups/quant_platform_pre_symbol_rating_cleanup_20261005T175318855353Z.db` | Delete — cleanup verified (0 rows match), superseded by the 10-12 one. |
| 814 MB | 2026-10-03 | `quant_platform.db.backup-before-forecast-errors-index-20261003T194531` (+ `-shm` 32 KB, `-wal` 0 B) | Delete. |
| 812 MB | 2026-10-02 | `db_backups/quant_platform.before-schema-version-fix-20261002T151315Z.db` | Delete — stamp fix verified live. |
| 796 MB | 2026-09-28 | `backups/quant_platform.db.backup-before-naive-backfill-20260928T191250Z` | Delete (its small manifest `.json` files in `backups/` can stay). |
| 796 MB | 2026-09-27 | `db_backups/quant_platform.before-spy-hedge-removal-20260927T194221.db` | Delete (the small `remove_spy_hedge.sql` can stay). |
| 796 MB | 2026-09-27 | `quant_platform.db.backup-before-validation-runs-cleanup-20260927T152718` (+ `-shm`, `-wal`) | Delete. |
| 782 MB | 2026-09-11 | `quant_platform.db.backup-before-symbol_views-purge-20260911T065815.db` (+ `-shm`, `-wal`) | Delete. |
| 751 MB | 2026-09-06 | `quant_platform_backup_20260906_200148.db` (+ `-shm`, `-wal`) | Delete — oldest. |

Deleting the eight "Delete" rows frees about **6.4 GB** (the `-shm` files are 32 KB each and the
`-wal` files are empty). Notes:
- The `-shm`/`-wal` files of the older top-level backups have mtime 2026-11-19 13:30 (the daemon restart
  time); the cause was not investigated. They are empty and harmless; delete a backup together with its `-shm`/`-wal`.
- `env_backups/` (two `.env` copies from 2026-09-26/27, 63 KB each, mode 600) contain old secrets;
  consider deleting them too, they are not needed for anything now.
- The command, once you approve (review the list first; no wildcard):
  `rm` each approved path explicitly — I will not run it without your OK.
