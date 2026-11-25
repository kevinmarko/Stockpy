# Gemini & Antigravity Conversation Scan: Extracted Skills, Memories & Cleanup Log (2026-10-28)

> **Historical record, committed 2026-11-21.** Written by a Gemini/Antigravity agent (file dated
> 2026-11-13). It describes the repo as it was in October 2026: the options desk it mentions
> (`technical_options_engine.py`, `pilots/options_*`, `validation/options_harness.py`) has since been
> archived to `legacy/`. For current rules use `CLAUDE.md`, not this file.

This document records the skills, architectural memories, operator workflow preferences, and audit lessons extracted from scanning **all conversations older than 30 days** (prior to `2026-09-28T15:47:18-04:00`) across all projects before purging old conversations, scratch clones, and stale worktree metadata.

---

## 1. Scope of Scan Across All Projects

| Source / Project | Total Scanned | Older Than 30 Days (`< 2026-09-28`) | Kept (`<= 30 Days`) | Notes |
|---|---:|---:|---:|---|
| **Antigravity IDE: `Stockpy` (`Stockpy-live` / `Stockpy-main` / subagents)** | 641 | **635** (74 top-level, 561 subagents) | 6 | Aug 13 – Sept 27, 2026 |
| **Antigravity IDE: `outside-of-project` & general** | 58 | **58** (5 top-level, 53 subagents) | 0 | Jul 13 – Jul 20, 2026 |
| **Antigravity IDE: Orphan `brain/` sentiment artifacts** | 58 | **58** | 0 | Jul 31 – Aug 15, 2026 |
| **Antigravity IDE: `vessel-planning-tool` / `vessel-planning-tool copy`** | 130 | **0** | 130 | Oct 23 – Oct 28, 2026 (all `< 30d`) |
| **Antigravity IDE: `vibrant-lavoisier`** | 28 | **0** | 28 | Oct 5 – Oct 7, 2026 (all `< 30d`) |
| **Antigravity IDE: `Max-Laden-genn-main`** | 25 | **0** | 25 | Oct 16 – Oct 19, 2026 (all `< 30d`) |
| **Gemini CLI (`~/.gemini/tmp/*/chats/`): `stockpy*` & governance** | 7,682 | **7,682** (`492.8 MB`) | 0 | Jan 30 – Sept 20, 2026 (4 interactive + 7,678 A2A) |
| **Gemini CLI (`~/.gemini/tmp/*/chats/`): `google-cloud-sdk`** | 5,428 | **5,428** (`1,196.0 MB`) | 0 | Jun 18 – Aug 22, 2026 (A2A context sessions) |
| **Gemini CLI (`~/.gemini/tmp/*/chats/`): `project` (`/`) & `app`** | 844 | **397** (`4.0 MB`) | 447 | Jun 17 – Sept 27, 2026 |
| **Gemini CLI (`~/.gemini/tmp/*/chats/`): `vibrant-lavoisier` & `retrospective-loop-audit`** | 108 | **0** | 108 | Oct 5 – Oct 8, 2026 |
| **Antigravity Scratch Clones (`~/.gemini/antigravity/scratch/`)** | 2 | **2** (`2.7 GB`) | 0 | `Stockpy-Antigravity` (Aug 19) & `Stockpy-Antigravity-Agent` (Aug 7) |

---

## 2. Skills & Workspace Rules Inventory (Verified Intact)

All skills authored or refined during the July–September 2026 conversations were cross-checked against the live repository and global configuration to confirm zero loss prior to deleting the old conversations and `scratch/` clones:

### A. Stockpy Project Skills (`.agents/skills/` & `.claude/skills/`)
1. **`stockpy-master-prompt`** — Created in conversation `3c8bd219-5ef8-4788-8c72-ade3fbfe4bd9` (`2026-09-01`, *"Create a skill so I can just put that down instead of having to copy and paste this master prompt all the time"*). Encodes the 5 non-negotiable constraints, startup ritual, and completion checklist.
2. **`stockpy-quant-integrity`** — Distilled reference for `CONSTRAINT #4` (never fabricate a metric), `CONSTRAINT #6` (fail closed), the deployability gate, and single-source-of-truth (SSOT) rules.
3. **`agentic-discovery`** (+ `skills/discovery_skill.py`) — Runs configured Robinhood broker scans, cross-references hits against the advisory engine, and writes `output/scan_candidates.json` (read-only with respect to orders).
4. **`robinhood-execution`** — Paper-first execution of the gated order queue (`execution_queue.json`) with mandatory preview via `review_equity_order`.
5. **`strategy-validation`** & **`backtest-optimization`** — Runs `validation/harness.py` against the deployability gate (**corrected 2026-11-21:** the real gate is `PBO < 0.5`, `DSR > 0.95`, net-of-cost `Sharpe > 0.5`, `MaxDD < 30%` — see `validation/thresholds.py`; the values first written here were wrong — plus the options-selling tail-stress gate) and enforces the two-place documentation rule (`docs/signals/<name>.md` + `docs/VALIDATION_STRATEGY_FIX_LOG.md`).
6. **`regime-model-tuning`** — Tunings and diagnostics for `regime/hmm_regime.py`, `macro_engine.py`, `execution/risk_gate.py`, and `technical_options_engine.py` VRP gating.
7. **`new-signal-module`** — End-to-end checklist for adding a `SignalModule` ABC implementation, `SIGNAL_WEIGHTS` registration, `docs/signals/<name>.md`, no-lookahead perturbation test, and `pilots/catalog.py` entry.
8. **`new-pwa-screen`** & **`pilots-endpoint`** — Enforces the fixed edit order (`types.ts` -> `client.ts` + `mock.ts` -> screen -> route -> test), mock/live API parity (`npm run --prefix webapp typecheck`), and write-endpoint honesty (`applies: next_daemon_restart`).
9. **`mcp-widget-builder`** — Placeholder-substitution pipeline (`mcp_widgets/build/build_bundle.mjs` + `mcp_widget_resources.py`) for `ui://widgets/<name>.html` MCP Apps SDK widgets.
10. **`alert-rule-authoring`**, **`bug-hunting`**, **`incident-triage`**, **`jules-delegation`**, **`supabase`**, **`supabase-postgres-best-practices`**.

### B. Subagents (`.agents/agents/` & `.claude/agents/`)
- **`honesty-auditor`** — Audits diffs against `CONSTRAINT #4` and `CONSTRAINT #6`.
- **`api-parity-reviewer`** — Audits `webapp/src/api/` for mock/live drift and missing `http<T>` generics.
- **`test-writer`** — Isolated pytest author enforcing DTO and no-lookahead-bias conventions.

- **Other Projects' Rules & Skills (Verified on Disk)**
- **`vessel-planning-tool` / `vessel-planning-tool copy`**: `.agents/rules/ui-design-system.md` (persisted via `/learn` in conversation `03129afe-b14c-4a84-bf1d-1040b503f281` on `2026-10-24`: Material Design 3 × ONE Glass and Steel UI standard, top-bar 6-view navigation `#nav`, right-hand Control Center `#ctrlPopover`).
- **`vibrant-lavoisier` (FlowReply AI Chrome & Safari Extension)**: `.agents/rules/flowreply-extension-guardrails.md` + `docs/archive_2026_10_07/` (extracted on `2026-11-13` from conversation `05752107-f517-48a3-b68c-c08c6869d486` [`2026-10-07`] before >30d deletion: encodes the 10 extension guardrails `R1..R10` — every claim needs evidence, read `chrome.*`/Web AI docs before coding, inspect real DOM before writing selectors and never use generated Angular `ng-tns-*`/`_ngcontent-*` classes, write Puppeteer browser tests first, small edits <= 60 lines with `npm test` after each, automated manifest permission check, test every setting toggle, follow the `chrome-extensions` skill checklist, use `[placeholders]` instead of invented user defaults, and whole-word macro matching).
- **Global Skills (`~/.gemini/skills/`)**: 21 GCP Data Agent Kit, BigQuery, Spark, Dataflow, Composer, Python dependency management, ML best practices, and accidental data loss prevention skills.

---

## 3. Durable Memories & Lessons Extracted from Old Conversations

### Memory 1: Multi-Agent Build & Independent Audit Workflow
- **Pattern (`6–8 Build Agents` -> `4–6 Independent Auditors`)**: Across conversations `cefa5f6e`, `33beb680`, `8dd7a689`, `fb7bb1cc`, `9a09bb7e`, and `4ecc4e76`, complex features and codebase-wide audits work best when partitioned into **6 to 8 non-overlapping work packages** (or the 8 canonical domain slices: *Data Layer*, *Signal Engines*, *ML & Forecasting*, *Strategy & Sizing*, *Simulation & Validation*, *Execution & Risk*, *Webapp & Frontend*, *APIs & Observability*), followed by **4 to 6 independent auditor subagents** checking:
  1. `CONSTRAINT #1` (Advisory-Only / no live execution path)
  2. `CONSTRAINT #4` (No fabricated metrics or `0.0` exception fallbacks)
  3. `CONSTRAINT #6` (Fail closed on missing data)
  4. Single Source of Truth (no duplicate math)
  5. Mock/Live API parity & UI rendering verification
  6. Test & Settings Census (`docs/settings_field_census.json`) freshness.
- **Spawn Locally Unless Explicitly Delegating to Jules**: When asked to spawn auditors or build with N agents in Antigravity, launch subagents directly in the session rather than delegating to Jules or Claude unless explicitly instructed (`cefa5f6e`, `33beb680`).

### Memory 2: Cross-Agent Handover & Task-Scoped Artifact Naming
- **Never Use Bare Artifact Names**: Bare filenames (`implementation_plan.md`, `task.md`, `walkthrough.md`) caused cross-agent collisions (`8f6c4f3c`, `02268a9c`, `25a201cf`, `748eb801`). Every plan, task list, and walkthrough committed to `.claude/` must carry a unique branch/feature prefix (`<slug>_implementation_plan.md`, `<slug>_task.md`, `<slug>_walkthrough.md`).
- **Handover Notes for Claude / Antigravity**: When preparing a branch or PR for cross-agent review (`3c8bd219`, `24254ed0`, `63798f98`), include an explicit `## AGENT HANDOFF NOTES` section in the `.claude/<slug>_implementation_plan.md` (and on the PR description/comment) listing what was built, verified commands run, and specific areas for the next agent to audit.

### Memory 3: Critical Quantitative & Architectural Audit Findings (Preserved from Standalone Brain Reports)
From the standalone audit reports in `brain/{49c4ca73,232cbe24,49bb617c,003b85be,121ff7bf,cefa5f6e,9cc2656f}`:
1. **Regime Multiplier Fail-Closed Posture (`232cbe24` — Constraint #6 Audit)**:
   - When the Gaussian HMM regime detector returns `None` (e.g., insufficient history), `signals/regime_multiplier.py` must **never** return a sizing multiplier of `1.0` (which silently acts as full Risk-On allocation); it must degrade to `confidence=0.5` (50% Kelly sizing reduction).
2. **Options Chain Missing -> `Cash/Wait` (`232cbe24` — Constraint #6 Audit)**:
   - When options chains are unavailable in `technical_options_engine.py::generate_strategy_recommendations`, recommendations must stay pre-initialized to `Cash/Wait` so downstream `execution/options_queue_builder.py` drops unactionable intents rather than letting `vrp is None` bypass gating with an active trade directive.
3. **The 100x Options Contract Multiplier Trap (`cefa5f6e` — PR #872 Audit)**:
   - Equity options are quoted per-share (e.g., `\$5.00`), while `PaperAccountStore._record_closed_trade` multiplies `realized_pnl` by `100` once at close. Callers (`dispersion_trading.py`, `options_paper_executor.py`, and cleanup scripts) must **never** pass pre-multiplied contract premiums (`fill_price * 100`) into `fill_price`, which causes a `10,000x` (`100 * 100`) PnL distortion.
4. **Live vs. Mock Demo Boundary (`748eb801`, `5ed9d43e` — SVI Stitching Audit)**:
   - When building UI visualizations backed by external data sources that aren't wired live yet (such as Google Trends overlapping-window SVI stitching), the live FastAPI endpoint (`api/data_api.py`) must fail closed (`501 Not Implemented`), and deterministic demo curves must live exclusively in `webapp/src/api/mock.ts` (without backward raw-from-continuous scaling that pushes normalized intervals over `100`).
5. **Single Source of Truth (SSOT) Domains (`49bb617c`)**:
   - **Kelly Sizing**: `sizing/kelly.py`, `sizing/vol_target.py`, `sizing/position_sizer.py::size_position()`
   - **Options Greeks (Black-Scholes)**: `pilots/options_risk.py` (do not re-implement Black-Scholes inside `validation/options_harness.py` or `technical_options_engine.py`)
   - **IV Surface / VRP**: `pilots/volatility_surface.py`, `technical_options_engine.py::build_premium_directive`
   - **Pairs Cointegration**: `pairs/cointegration.py`, `pairs/kalman_hedge.py`
   - **News / Source Credibility**: `signals/credibility.py`, `signals/news_catalyst.py` (never prompt an LLM to invent raw `credibility_score` values in `engine/agent_sentiment.py`).
6. **Verify Premise Before Building (`9cc2656f` — Gap 3 Audit)**:
   - Always verify external audit briefs against the actual code before writing remediation code. For example, the claimed "fixed 26-symbol forecast universe disconnect" turned out to be an external LLM hallucination (`main.py` and `main_orchestrator.py` already passed the full dynamic universe into `ForecastingStep`).
7. **Never Shadow Python Stdlib Modules (`session-2026-02-01T20-55-254c1ee7.json` — Gemini CLI)**:
   - Creating a file named `secrets.py` or `random.py` in a Python project root shadows Python's standard library `secrets`/`random` modules and causes `numpy` and `pandas` imports to crash with `ImportError: cannot import name randbits`.
8. **Settings Field Census Synchronization (`25a201cf`)**:
   - Any PR adding, removing, or touching references to `settings.<KEY>` must regenerate `docs/settings_field_census.json` (`docs/settings_field_census.md` and `docs/settings_liveness.json`) or the offline CI suite will fail.
9. **macOS Apple Silicon PyTorch + LightGBM OpenMP Coexistence (`5b1bb131` — PR #1129)**:
   - On macOS arm64, importing `torch` before `lightgbm` (or vice versa without OpenMP guards) can trigger duplicate `libomp.dylib` initialization crashes in FinBERT (`signals/news_catalyst.py`) and SBERT entry points; `TestFinbertOpenMPCoexistence` guards this import order.

### Memory 4: Antigravity Worktree & Conversation Cleanup Procedure
- **Worktree Cleanup Rule (`8eb2f7c9`, `cc1cb00f`, `9689e1d4`)**:
  - Never touch `.claude/worktrees/*` when asked to clean up Gemini/Antigravity worktrees unless explicitly requested.
  - Deleting directories under `~/.gemini/antigravity/worktrees/<project>/` is **not sufficient** on its own:
    1. Run `git worktree prune` in the parent repository.
    2. Remove stale entries from `~/.gemini/config/projects/<project-id>.json` under `environments.environments` whose `folderUri` no longer exists on disk (otherwise Antigravity UI continues listing deleted worktrees).
    3. Remove embedded subagent worktrees inside `~/.gemini/antigravity/brain/<cid>/.system_generated/worktrees/`.
  - For conversation cleanup older than $N$ days:
    1. Delete matching `~/.gemini/antigravity/conversations/<cid>.db` files.
    2. Delete matching `~/.gemini/antigravity/brain/<cid>/` directories (and orphan `brain/` directories older than cutoff).
    3. Delete matching `~/.gemini/antigravity/annotations/<cid>.pbtxt` files.
    4. Delete matching rows from `conversation_summaries` and `conversations_fts` in `~/.gemini/antigravity/conversation_summaries.db` and run `VACUUM;`.
    5. **Crucial**: Also filter `~/.gemini/antigravity/agyhub_summaries_proto.pb` (protobuf `map<string, TrajectorySummary>` where field 1 is `conversation_id` and field 2 is `raw_summary`), AND clean legacy `~/.gemini/antigravity-ide/{brain,conversations,browser_recordings,implicit}` so `.ide_migration` does not re-import June–August 2026 conversations on restart.
    6. Delete old `session-*.json*` files in `~/.gemini/tmp/*/chats/` (especially the `a2a-serv.jsonl` heartbeat files that can grow to multiple GBs).


