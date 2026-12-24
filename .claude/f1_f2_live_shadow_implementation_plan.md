# F1/F2 live shadows and replay repairs: plan

Asked for 2026-12-23: finish F1 and F2 with four agents, Opus only for the
hardest part, Fable as advisor.

| Part | Files | Tier |
|---|---|---|
| Audit of the replay's statistics and lookahead | read only | Opus |
| Audit of the replay runner | read only | Sonnet |
| F1 shadow, resolver, scheduler stage | `validation/lab_vol_shadow.py`, `db_config.py`, `scripts/lab_scheduler.py` | Sonnet |
| F2 shadow, progress report | `forecasting/forecast_band_shadow.py`, `scripts/lab_report.py` | Sonnet |
| Design, then final review | read only | Fable |

Decisions
- Nightly lab pass, not the daemon: the live forecast has no 5-day sigma, HAR
  or EWMA, and the daemon's cycle must not carry extra fits.
- Own database, insert-only, before the next open, no backfill. The live
  forecast ledger is only read.
- Counts-only reporting: no comparison before a registered read.
- No new setting, no plist change.

Docs: both study files, lab_README, `docs/architecture/{validation-and-signals,data-layer,testing}.md`.
