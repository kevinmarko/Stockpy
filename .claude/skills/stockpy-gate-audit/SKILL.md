---
name: stockpy-gate-audit
description: >-
  Audit Stockpy/InvestYo strategies and Pilots against the deployability gate
  (PBO below 0.50, DSR above 0.95, Sharpe above 0.50, MaxDD below 30%, plus the
  stress and universe-coverage gates) using the investyo MCP tools, and report a
  per-strategy PASS / FAIL / INCOMPLETE / NEVER_GATED table in which every
  number says where it came from. Use this whenever the user asks "is this
  strategy / pilot deployable", "which pilots pass the gate", "audit, validate
  or re-validate a pilot", "is X safe to expose to the Autopilot", "check PBO /
  DSR / Sharpe / MaxDD", or is reviewing a change under validation/, pilots/,
  sizing/ or signals/ and needs the gate status stated, even if they never say
  "gate audit". Also use before quoting any Pilot's Sharpe, DSR, PBO or MaxDD in
  a report or PR description. Not for writing strategy code or for anything that
  places orders.
---

# Stockpy gate audit

## Why this skill exists

The deployability gate is the one thing standing between "a backtest ran" and
"these numbers can be trusted". The failure this skill prevents is quiet: gate
status gets stated from memory, from a stale doc, or from a number that was
never re-checked. `stockpy-quant-integrity` explains what the gate is and why a
fabricated metric is worse than a missing one. This skill is the procedure for
running the check: which tools, in what order, what counts as a pass, and how
to report it without overclaiming.

Load `stockpy-quant-integrity` alongside this when the audit is part of a code
review. If either skill's text disagrees with what the live tools return, the
live tools win, and the disagreement belongs in the report.

## Ground rules (each one has a reason)

1. **Read-only unless the user says otherwise.**
   - `run_validation_harness` is not a pure read: it runs
     `scripts/refresh_validations.py`, which regenerates the registry's recorded
     numbers in a long multi-year walk-forward run. Never call it just to
     "double-check"; see step 6.
   - Tools that read the operator's live account or order state
     (`get_execution_queue`, `get_order_execution_history`, `get_trade_journal`,
     `get_portfolio_*`, `get_follows`, `get_robinhood_account_snapshot`,
     `run_stress_scenario_simulation`, any Robinhood tool) change nothing, but
     they expose real positions and orders, and none is gate evidence: the gate
     is a property of a strategy's backtest, not of today's account. Never call
     one on your own initiative. If one would help, offer it as a question that
     says what it reads ("Want me to look at the execution queue for recent rows
     from these? It shows real orders, so I haven't opened it."). If the user
     asks for one, that is their request and you may. The audit's own tools are
     `list_pilots`, `get_pilot_detail`, `get_doc`, `run_pit_audit`,
     `run_lookahead_check` and `get_pit_coverage_report`.
2. **Every number carries its provenance.** Tag each as `cached` (from
   `list_pilots` / `get_pilot_detail`), `fresh <start>..<end>` (from a harness
   run this session), `doc <path> @ <sha>`, or `historical doc <path> @ <sha>`
   when it was measured on something that no longer exists (a removed registry
   entry, an older window). The reader can then tell a measured number from a
   remembered one. The cached headline carries no run date
   (`get_pilot_detail`'s `as_of` is the holdings snapshot, not the validation
   run), so write "cached, run date not given by the tool" and let step 7 look
   for evidence of staleness.
3. **Missing means unmeasured, and unmeasured does not pass.** Write
   `unmeasured`; never a zero, a rounded-up figure or a number from a similar
   strategy. The gate fails closed, so the report must too.
4. **Look gaps up; never recite them.** Known-gap lists in other skills and
   older docs go stale (the options desk left the registry in 2026-09). Each
   audit establishes the current state from live reads.
5. **Say what you did not check.** An audit that lists its blind spots is more
   useful than a tidy table that implies completeness.

## Workflow

### 1. Scope

Work out what is being audited: one Pilot, a named strategy id, or everything
(`list_pilots` covers every Pilot). Pilots and registry strategies differ: a
Pilot's `validation_strategy_id` points at its registry entry. A module named
in a note or PR that is neither a Pilot nor a registry id (an options pilot,
say) follows step 7b. Ask only if the target is truly ambiguous.

### 2. Pull the cached headline

Call `list_pilots` (read-only, cheap). Take the fenced ```json block: it holds
full-precision values, whereas the markdown table above it is rounded. For one
Pilot's holdings and recent trades add `get_pilot_detail`.

Save the result to the scratchpad. If the tool handed you a file path, use that
file as it is. Otherwise paste the **whole result, table and JSON block
together, unaltered**: the script compares the rounded table with the JSON and
prints `CROSSCHECK WARNINGS` if a record was dropped or a number mistyped. You
may paste only the records you need, but copy each exactly; nothing then checks
your paste.

### 3. Classify with the script, not by eye

```bash
python3 -I <skill-dir>/scripts/classify_gate.py <file-with-list_pilots-output>
# add --json for machine-readable output, --only id1,id2 to narrow
```

Use absolute paths and run it from a neutral directory: `-I` makes Python
ignore the current directory so a stray module there can never be imported.

It applies the strict thresholds, fails closed on missing values and prints
flags. If it prints `CROSSCHECK WARNINGS`, fix the paste before reading
anything else. Otherwise compare its `n=` and `ids:` line with the Pilots you
asked about. `--only` with ids that are not Pilots returns `n=0`: that is not an
error, it means they are not Pilots (go to step 7b).

| State | Meaning |
|---|---|
| `PASS` | All four headline metrics pass. The platform's verdict is still authoritative (it also applies stress and coverage gates). |
| `FAIL` | At least one metric fails; the failing ones are marked ✗. |
| `INCOMPLETE` | Nothing fails but a metric is unmeasured. Not a pass. |
| `NEVER_GATED` | The Pilot has no `validation_strategy_id` or no headline: it has never been through the gate. A different state from `FAIL`, and often a more important one. Used only for Pilots (see 7b). |

Read the flags before you write anything (details in
`references/gate-semantics.md` §2 and §5):

- `PBO_SINGLE_TRIAL`: PBO is 0.0 by convention, so it passes without measuring
  overfitting. Report "PBO n/a (single trial)", never a low PBO. Documented
  platform behaviour, not a bug.
- `DSR_EXACTLY_1_SINGLE_TRIAL`: probably the legacy `n_trials <= 1` shortcut,
  so the DSR was never really computed. Say it is suspect.
- `THIN_MARGIN_*`: passes by a hair; a data refresh could flip it.
- `HOLDINGS_WITHOUT_PASS` / `HOLDINGS_WITHOUT_GATE`: current target holdings
  exist for something that failed or was never gated. Usually the headline
  finding.
- `PLATFORM_DEPLOYABLE_BUT_HEADLINE_FAILS`: the platform says deployable while
  the numbers fail. A real inconsistency; investigate.
- `PLATFORM_BLOCKED_BY_EXTRA_GATE`: headline passes but the platform says no, so
  a stress or coverage gate is biting; not visible from here.

### 4. Preconditions for fundamentals-based strategies

Only strategies that consume point-in-time fundamentals (registry ids ending
`_pit`, or whose `docs/signals/<name>.md` says so) need these. For the rest,
write "not applicable", not "pass".

- `run_pit_audit` (`mode="as_of"`) and `run_lookahead_check` on two or three
  symbols from the strategy's universe, at a decision date inside the backtest
  window. Report the verdict (`PASS` / `FAIL` / `UNVERIFIABLE`) and label it
  **sampled**: a pass on three symbols does not prove the whole universe.
- Do not call `get_pit_coverage_report` to check one symbol; it returns ~70 KB.
- Find the strategy's signal doc through the docs index (the
  `investyo://docs/index` resource): file names do not always match registry ids.

### 5. Stress and coverage

- The stress gate applies to **options-selling strategies only**, and the
  harness computes it per strategy. To learn whether any options-selling
  strategy is currently in scope, read the dated header note of
  `docs/architecture/validation-and-signals.md` and the module-status section of
  `CLAUDE.md` (archived modules live under `legacy/`). For everything else write
  "stress gate: not applicable", and lead with that: "The stress gate doesn't
  apply to X, so it neither passed nor failed it." Do not echo the user's "did
  X pass?" as "X did not pass": it reads as a failure.
- `run_stress_scenario_simulation` replays a shock against the operator's real
  cached positions: portfolio exposure, a different question. Never present its
  output as a strategy's stress gate. When the user asks you to run "whatever
  stress test we have", give the not-applicable answer first, then offer this
  tool in one line as a separate, portfolio-level option, phrased as rule 1
  says ("Want me to run it on your live positions? It shows how your portfolio
  holds up, not whether this strategy passes."). Dropping the request without
  an offer leaves them no way to get it.
- Universe coverage (`>= 90%`) is inside the harness verdict and not shown in
  the headline. Mention it as unverified unless a fresh run's output shows it.

### 6. Fresh re-run (only when it is warranted)

The cached headline can be stale. Re-run only when (a) the user asks in so many
words to re-validate, re-run or refresh, or (b) the audit supports a go/no-go
decision and there is evidence the cached numbers predate a relevant change
(step 7 finds that). In case (b), **ask first**: the run regenerates recorded
registry numbers and is slow.

A plain question ("is X deployable?") or "run the gate on X" is **not** a
re-run request: answer from the cache, say plainly that the run date is unknown,
and offer the fresh run with the exact call you would make. If the id is not in
the registry the harness has nothing to run; say that instead of calling it.

When you do run it:
- Load the tool's schema first (`strategy_name`, `start_date`, `end_date`), then
  pass explicit strategy ids. Never leave `strategy_name` empty or use
  `"all"`/`"default"`: that validates the whole registry.
- Pass `start_date="2005-01-01"` and an end date of today, as the documented
  numbers were produced. The tool's default 2020-2024 window gives numbers that
  are not comparable; if you must use another window, label the result
  "different window, not comparable with cached". Whenever you mention or
  propose the call, give that reason in the answer itself (not only in the
  arguments) and phrase a proposed run as a question to the user.
- Re-classify the fresh numbers with the script (same JSON shape, or compare by
  hand against the thresholds) and show cached vs fresh side by side.
- Do not tune a parameter, threshold or window to make a strategy pass. A
  measured FAIL is a legitimate result and the repo's own log treats it so.

### 7. Cross-check the docs and the live registry

- Record the serving commit: any `get_doc` response starts with
  `> Served from commit <sha> (<date>)`. Remote and local instances drift apart
  on redeploys, so name the commit your numbers came from.
- For each non-PASS Pilot, search `docs/VALIDATION_STRATEGY_FIX_LOG.md` for its
  registry id to find the recorded reason. The file is ~330 K characters, so
  search the spilled copy with `python3 -I` or `jq` (split on `^## `). The
  tool's spill message tells you to read 100% of the file in chunks; for this
  log and the architecture doc, override that: slice by section and state which
  sections you read.
- An id search alone misses registry-wide changes that never name the strategy
  (harness cost model, DSR sample counts, MaxDD handling). Also list the `## `
  headings dated after the Pilot's last recorded validation, read any that
  change the harness, and say whether the cached numbers could predate them.
  That is the evidence step 6 (b) asks for.
- If a doc names a deployability number that the live tool contradicts, report
  both and prefer the tool. If two docs contradict each other (signal pages and
  the architecture doc's body can lag its dated header notes), prefer: live tool
  output, then `CLAUDE.md` and the most recent dated note, then older prose.
  Report the conflict itself; stale docs are a finding.
- Registry membership is only directly checkable with repo access. Without it,
  say "inferred from `validation_strategy_id`".

### 7b. Strategies that are not Pilots

The classifier only knows Pilots, so a module named in a note or PR, or an old
registry id, has no live headline. Do not borrow numbers from a neighbouring
strategy. Establish three things, in this order:

1. **Is it in scope today?** Read `CLAUDE.md` (module status, `legacy/`) and the
   architecture doc's dated header notes. A module archived or removed from
   `STRATEGY_REGISTRY` has no current gate verdict.
2. **State:** write "no current verdict" with the reason from the docs (removed
   from the registry in <month>, excluded, not gateable). Never `NEVER_GATED`:
   that is for a Pilot with no `validation_strategy_id`. A module that once had
   a registry entry or was measured and failed is not "never gated"; write "no
   current verdict; last measured FAIL (historical, below)". If you are unsure
   whether it was ever gated, say so instead of choosing a label.
3. **History:** measured numbers from the fix log or its signal doc go in a
   separate "historical" line, tagged `historical doc <path> @ <sha>`, never in
   the main table as if current. Quote the run you cite and its date: numbers
   move between runs.

Whether such a module still places paper trades is a question about live code,
which these tools cannot read. But the docs record which execute and order
routes exist, so answer from them rather than stopping at "unverified": read
the dated header notes of `docs/architecture/execution.md` (and `CLAUDE.md`)
and say "the docs say <what> (<note date>, commit <sha>); not confirmed in
code". Do not go to the execution queue or order history for corroboration
(rule 1): a snapshot with no matching rows says little about what the code
still writes, and one with rows says nothing about the gate. End with one line
offering the way to settle it, as a question: a repo grep for the strategy's
execute route, or a read of the queue.

### 8. Report

**Scale the answer to the question.** The template below is for audits of
several Pilots, or when the user asks for a report. For a question about one
thing (one Pilot, one gate, one strategy's status, one route: "is X
deployable?", "did X pass the stress gate?", "does X still place paper
trades?"), reply in a short paragraph or two, under about 250 words, with no
table and no headers (bold lead-in labels such as "What the docs say:" are
headers in disguise):

- The verdict in the first sentence, then the figures with provenance.
- Only the caveats that could change the decision: a thin margin, a
  docs-versus-live disagreement, evidence the cache is stale, a gate that does
  not apply. These are the one thing never to trim; a docs-versus-live
  disagreement belongs in the first paragraph.
- Leave out what was not asked. No other gates' figures (a Sharpe/DSR/MaxDD list
  under a stress question is a different report). No fresh-run offer unless the
  question turns on current numbers ("deployable right now?") or you found
  evidence the cache is stale, and then as a question. What you did not verify
  is one sentence naming only what bears on the question. Gate state is a clause
  at most ("no current gate verdict: removed from the registry in 2026-09")
  unless it was asked.
- A paper-trade answer: the docs' answer first ("Probably not: the docs say the
  route was removed in 2026-09 (commit <sha>)"), the two or three doc facts that
  carry it, the one doc conflict that matters if there is one, "not confirmed in
  code", and step 7b's closing offer. Do not list every doc that mentions the
  strategy.
- Write for the reader, not for the session: no remarks about which tools you
  were or were not allowed to use, only what you did and did not look at.

Use this shape for the longer case. Keep the table to the Pilots the user asked
about; a non-Pilot strategy gets a one-line entry under "Needs attention" or its
own short section (step 7b), not a row of invented numbers.

```
## Gate audit: <scope> (<date>, instance commit <sha>)

**Bottom line:** <one or two sentences: how many pass, the most important failure or never-gated item>

| Pilot | Registry id | State | Sharpe | DSR | PBO (basis) | MaxDD | Platform | Flags | Provenance |
|---|---|---|---|---|---|---|---|---|---|

### Needs attention
- <each HOLDINGS_WITHOUT_* / inconsistency / suspect DSR, with the pilot id and the numbers>

### Passing, with caveats
- <PBO single-trial count, thin margins>

### Not verified
- <stress gate, coverage gate, flag state of VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED, PIT sampled only, registry membership inferred, cached numbers not re-run>
```

If the user wants it as a file, write `.claude/<slug>_gate_audit.md` (the
repo's PR-artifact naming: scoped to the task, never a bare `audit.md`).

## Before you send the report

- Every figure appears in a tool result or script output from this session.
- Nothing is called a pass that the script marked `INCOMPLETE` or `NEVER_GATED`,
  and `NEVER_GATED` is used only for Pilots with no `validation_strategy_id`.
- Single-trial PBO is described as n/a, not as "low".
- A long report has an honest "Not verified" list; a short answer has one
  sentence. The length fits the question, and nothing in a short answer is
  there only because the template has it.
- You called neither `run_validation_harness` nor an account/order tool
  without the user's request or go-ahead, and a tool the user asked for that
  you declined was offered as a question.
- You did not repeat a "known gap" from memory without confirming it against
  live reads.

## Reference

`references/gate-semantics.md` has the gate definition, PBO/DSR label
semantics, what is stale, per-tool behaviour (output sizes, defaults, side
effects) and where to look things up. Read it before a fresh re-run or when a
number looks odd.
