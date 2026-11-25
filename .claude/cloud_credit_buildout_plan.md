# Cloud agent credit build-out plan (2026-11-25)

How the monthly cloud-agent credit is spent on Stockpy. It follows the post-freeze priority in
`CLAUDE.md` ("improve what exists"): bug fixes, tests, measurement, and enhancements to existing
features. No new capabilities without the operator's OK.

## Rule for choosing a cloud task

A task suits the cloud if **a check the container can run proves it is done**: targeted `pytest`,
`make ci`, `make local-ci`, `npm run --prefix webapp typecheck`, or a mock-mode browser check. The
container has no `.env`, no `~/.stockpy_local` (live DB, `OUTPUT_DIR`, models), no daemon, no
Robinhood and no FMP/FRED keys.

**Keep on the Mac:** anything involving the `rh-*` agents or Robinhood, `scripts/feature_freeze_status.py`
on real data, validation-harness runs needing FMP bars, and confirming a fix after a daemon restart.

## Step 0: environment (done 2026-11-25)

A personal cloud environment **`stockpy`** has a setup script. It creates a Python 3.12 `.venv` with `uv`,
installs `requirements.txt` and runs `npm ci` in `webapp/`. That takes about 80 s on a fresh container
and about 10 s when cached. Network is limited to package registries plus `github.com`,
`objects.githubusercontent.com` and `release-assets.githubusercontent.com`, which `uv` uses to download
Python 3.12. The verify hooks find `.venv` on their own (`.claude/hooks/_verify_lib.sh`).

Pick **stockpy** in the environment menu for every Stockpy cloud session. The Default environment
stays as it was, because it is shared with other repositories.

## Work queue

Baselines below were measured in the cloud container on 2026-11-25 unless noted.

| # | Task | Baseline | Done when | Model |
|---|------|----------|-----------|-------|
| T1 | Coverage: `research_engine.py` | 54% (uncovered: 441–524, 558–593, 600–625) | ≥ 75%, new tests green under `make ci` | Sonnet |
| T2 | Coverage: `evaluation_engine.py` | 43% (largest gaps 1393–1491, 1727–1833, 1925–2145) | ≥ 65%, green under `make ci` | Sonnet |
| T3 | Coverage: `main_orchestrator.py` residual broker/reconciliation branches | 51% (from `docs/test_coverage_analysis.md`, re-measure first) | branches covered or documented untestable offline | Opus |
| T4 | Bug sweep, `docs/BUG_HUNTING_PROCESS.md` §4.E, one subsystem per run | rotation: `data/` → `execution/` → `sizing/` → `signals/` → `pipeline/` → `api/` | findings written up; each confirmed bug fixed in its own PR with a regression test | Opus |
| T5 | Webapp improvement on an existing screen | operator picks the screen | typecheck clean + mock-mode Playwright screenshot in the PR | Sonnet |

Every task follows `CLAUDE.md`'s branch, PR and verification rules. Coverage tasks are test-only and may
commit test files directly. Any production-code fix a test exposes goes in a PR. `docs/test_coverage_analysis.md`
gets updated with the new percentages.

### Dropped after checking

- **Daemon bottleneck "Wave 2"** — already merged as #1345. The `docs/known_issues/README.md` index said
  "pending" and is corrected. The one open item (CNN-LSTM process-pool worker count) needs the live
  "Forecasting phases" log line, so it is a Mac task.
- **"Broken memory" warning** at session start — it comes from the `anchor-memory` plugin, not from
  this repository. Nothing in the repo references `memory/`.

### Needs the operator, not an agent

- `docs/known_issues/advisory_invented_macro_defaults_2026_11.md` item 4 (real-money sizing sign-off).
- `docs/known_issues/sneqr_missing_quality_inputs_2026_11.md` (flag ships off, against the
  default-on policy; decide whether to turn it on).

## Spending the credit well

- One task per session with a concrete "done when". Each turn re-reads the whole conversation, so long,
  wandering sessions cost more per turn as they grow.
- Sonnet for mechanical work (T1, T2, T5); Opus for multi-file reasoning (T3, T4).
- Iterate with `make local-ci ARGS="--profile quick"`; run the full gate once, for the PR.
- Start one session first as a canary, check that the environment works and what it cost on the usage
  page, then size the rest of the month from that.
- Rough split: 40% coverage and bug sweeps that fix real defects, 30% the T4 rotation, 20% webapp,
  10% reserve.

## Documentation touched by this plan

- `docs/known_issues/README.md` (stale Wave 2 status, fixed in this change).
- Each task updates `docs/test_coverage_analysis.md` or the relevant `docs/known_issues/*.md` itself.
