# Gate semantics and tool behaviour (reference)

Read this when you need the exact meaning of a gate field, are about to run a
fresh validation, or the numbers you are seeing look odd. Everything here was
read from the live platform docs and tool outputs on 2026-12-10 (instance
commit `fbcbff0aa`). **It will drift.** Where this file and a live
`get_doc` read disagree, the live read wins; say so in the report.

Contents: 1 The gate · 2 PBO and DSR labels · 3 Registry and what is stale ·
4 Tool behaviour · 5 Known measurement caveats · 6 Where to look things up

## 1. The gate

A strategy is `deployable` only when all of these hold (`validation/thresholds.py`,
`ValidationReport.deployable` in `validation/harness.py`):

| Criterion | Rule | Notes |
|---|---|---|
| Sharpe | `> 0.50` | Net of the harness cost model. |
| DSR | `> 0.95` | Deflated Sharpe Ratio. |
| PBO | `< 0.50` | Probability of Backtest Overfitting; see section 2. |
| MaxDD | `< 0.30` | Full-sample max drawdown. |
| Stress gate | all four windows survived | **Options-selling strategies only.** Fails closed if stress results are missing. Windows: `OCT_2008`, `FEB_2018`, `MAR_2020`, `AUG_2024` (`validation/stress_scenarios.py`). |
| Universe coverage | `coverage_pct >= 0.90` | Passes trivially when the caller does not track coverage. Stops a verdict resting on a random ticker subset. |

Comparisons are strict: exactly 0.50 Sharpe or exactly 0.95 DSR fails.

`list_pilots` / `get_pilot_detail` expose only the first four criteria plus the
platform's own `deployable`. So **a pilot can pass the four headline metrics and
still be `deployable: false`** because of the stress or coverage gate. The
classifier flags that as `PLATFORM_BLOCKED_BY_EXTRA_GATE`; report the platform's
verdict as authoritative and say the extra gate is not visible from the headline.

## 2. PBO and DSR labels

- `pbo_basis = "single_trial"`: the strategy was evaluated with `n_trials <= 1`.
  Its PBO is the documented 0.0 single-specification convention and **passes**
  `PBO < 0.50` by construction. The platform prints it as "unmeasured (single
  trial)". It certifies "not overfit to a search", not "a good strategy". Never
  describe it as "PBO 0.00, very low overfitting risk". The gate is unchanged;
  this is a labelling fix, so do not call it a platform bug.
- `pbo_basis = "cpcv"`: `n_trials >= 2`, a real combinatorial-purged-CV estimate.
- `pbo_basis = null` with a null/NaN PBO: unmeasured, and the gate fails closed.
- DSR for a single-trial strategy: historically the code short-circuited to a
  hard-coded `1.0` instead of computing it. `VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED`
  switches in the real computation. A DSR of **exactly** 1.0 next to
  `single_trial` is therefore a red flag for the shortcut (`DSR_EXACTLY_1_SINGLE_TRIAL`).
  Values like 0.99999 are computed, not shortcut. The flag lives in
  `output/runtime_flags.json`, which the MCP tools cannot read, so you cannot
  confirm its state; say "not verifiable from here".
- Single-trial DSRs are excluded from the family-wise Benjamini-Hochberg test
  (reporting only, never the hard gate).

## 3. Registry, and what is stale

- `STRATEGY_REGISTRY` lives in `scripts/refresh_validations.py`; its results
  are written to `ml/registry.yaml`. A Pilot links to it through
  `validation_strategy_id`; `null` means the Pilot was never validated
  (`news-catalyst` at time of writing).
- **2026-09: the options desk was unwired**, according to the dated header note
  of `docs/architecture/validation-and-signals.md` (and `CLAUDE.md`, per a test
  run): 13 options, copula, earnings-crush, dispersion, 0DTE and gamma entries
  were removed from `STRATEGY_REGISTRY` (20 remain) and the modules moved to
  `legacy/`. The harness's generic options-selling stress gate stays.
- **The docs do not agree with each other on this.** The per-strategy signal
  pages (`docs/signals/*.md`) and an older body paragraph of the architecture doc
  still describe those strategies as registered or as wired to execute
  endpoints. Whether any of them still place paper trades is ultimately a
  question about live code, which these tools cannot read. The dated header
  notes of `docs/architecture/execution.md` do record which execute and order
  routes exist (a 2026-12-11 read showed a 2026-09 note saying the options-desk
  HTTP routes were removed and the modules moved to `legacy/`); answer from
  those notes, name the note and the commit, and say "not confirmed in code".
  Do not go to the execution queue or order history for corroboration: those
  read live order data and an empty or non-empty snapshot settles nothing about
  the code. Offer them as a question instead.
- Consequence: the August 2026 entries in `docs/VALIDATION_STRATEGY_FIX_LOG.md`
  (e.g. `vol_mispricing` measured fail, `earnings_crush` "not gateable",
  `copula_stat_arb` measured fail) are **historical**. The "open gaps" list in
  `stockpy-quant-integrity` (six options pilots with no registry entry,
  15:45 ET hard-exit unwired) is built from the older text and should not be
  repeated as current. Look up the present state each time, and report the
  doc conflict as a finding.
- Precedence when sources disagree: live tool output, then `CLAUDE.md` and the
  most recent dated note, then older prose. The fix log is dated per-strategy
  history; the architecture doc's header notes are the current contract.

## 4. Tool behaviour

| Tool | Behaviour that matters |
|---|---|
| `list_pilots` | Cheap, read-only, ~8 KB. Returns a markdown table plus a ```json block with full-precision headline numbers. Use the JSON block, not the rounded table. |
| `get_pilot_detail` | Read-only. One pilot's headline, holdings, sector split, last 10 trades. |
| `run_validation_harness` | **Not a pure read.** It runs `scripts/refresh_validations.py`, which regenerates the registry's PBO/DSR/Sharpe/MaxDD. Treat it as a state-changing, slow, multi-year walk-forward run. Its **default window is 2020-01-01 to 2024-12-31**, whereas the documented registry numbers use **2005-01-01** onward, so a default run is not comparable with the cached headline. An empty name or `"all"`/`"default"` validates *every* registered strategy. Pass explicit names. |
| `compare_strategies` | Runs two strategies through the same harness; same cautions. |
| `run_backtest` | Per-symbol Backtrader run of `InstitutionalStrategy`. It is **not** the gate and says nothing about any registered strategy. |
| `run_stress_scenario_simulation` | Replays a shock window against the operator's **real cached Robinhood positions** (`portfolio_id: "live"` only). It is portfolio-level exposure evidence, not a per-strategy stress gate. Do not substitute it for the harness's stress gate. |
| `get_var_es_metrics` | Per-ticker 95% VaR/ES from real returns. Supplementary; not a gate input. |
| `run_pit_audit` | Per symbol and date. Verdict `PASS` / `FAIL` / `UNVERIFIABLE`. Fundamentals only. `mode="as_of"` judges the row that was current on the date. |
| `run_lookahead_check` | Per symbol and date. Injects a lookahead payload; `✅ ISOLATED` is the pass. Fundamentals only. |
| `get_pit_coverage_report` | ~70 KB table of every symbol. Do not call it just to check one symbol; use `run_pit_audit`. |
| `get_doc` | Scoped to `docs/`, `CLAUDE.md`, `AGENTS.md`. Response starts with `> Served from commit <sha> (<date>)`. The fix log is ~330 K characters, the architecture doc ~95 K: they spill to a file instead of returning inline. Search the spilled file; never try to read it all into context. |

The tool result for a spilled document is a single-line JSON file
(`{"result": "..."}`), so slice it with `python3 -I` or `jq`, for example split on `^## `
headings and print the section for a strategy id.

## 5. Known measurement caveats (do not "fix" in an audit; mention when relevant)

- The harness cost model charges a flat turnover-derived cost against every
  calendar day, even days with no position. That penalises sparse,
  trend-filtered strategies' net Sharpe (documented in the fix log).
- Sharpe for non-daily return series needs the right annualisation
  (`infer_annualization_freq`); an implausibly high Sharpe on a forward-spread
  series is a unit error to suspect before it is a discovery.
- PIT and lookahead checks cover fundamentals. They are irrelevant to a
  price-only strategy, so report "not applicable", not "pass".
- A passing PIT audit on one symbol is a sample, not proof for the strategy.

## 6. Where to look things up

| Question | Source |
|---|---|
| Current gate contract, harness fields, registry shape | `get_doc("docs/architecture/validation-and-signals.md")` |
| Per-strategy history and measured numbers | `get_doc("docs/VALIDATION_STRATEGY_FIX_LOG.md")` (search by strategy id) |
| One strategy's validation write-up | `get_doc("docs/signals/<name>.md")` |
| Branch workflow, constraint numbering, whether a module is still active or archived under `legacy/` | `get_doc("CLAUDE.md")` (large; it spills, so search it) |
| Which execute/order routes exist (e.g. "does X still place paper trades?") | Dated header notes of `get_doc("docs/architecture/execution.md")` (~330 K, spills: search it by section). Not the execution queue: that is live order data (SKILL.md ground rule 1) |
| Which doc covers a strategy | The `investyo://docs/index` resource; signal-doc file names do not always match registry ids |
| Whether `registry.yaml` itself has the entry | Only available with repo access (Desktop Commander or a checkout); otherwise say "registry membership inferred from `validation_strategy_id`, not read from the file". |
