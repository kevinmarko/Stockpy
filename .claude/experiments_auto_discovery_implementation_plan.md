# Experiments: new strategies and test groups appear automatically

## Context

The operator asked that new strategies, A/B arms and test groups show up in the Experiments UI
without anyone editing a list. An audit of `pilots/experiments.py` and
`webapp/src/screens/Experiments.tsx` found three ways a new item fails to appear today:

1. **Silently dropped.** The backend keeps a strategy id only if it belongs to one of six families
   (`main_pipeline`, `module/`, a forward test, `rulearm/`, `shadow/`, `lab/`).
   - `pilots/paper_outcomes.family_of` already returns `"other"` for anything else, and
     `_sleeve_rows_from_outcomes` filters it out.
   - The detail endpoint refuses it ("not an experiment sleeve").
   - In the webapp, groups come from a fixed `FAMILY_ORDER`. A row with an unknown family is
     missing from the table but still counted in the tiles.
2. **Invisible until the first fill.**
   - Module sleeves and rule-arm sleeves are listed only from ledger rows, so a new signal module
     (it trades automatically from the module registry) or a new S-study arm doesn't appear until
     it has traded.
   - Forward tests (registry ∪ ledger) and shadow arms (from `RULE_STUDIES`) already appear right
     away. That is the pattern to copy.
3. **Hard-coded webapp lists.** `FAMILY_ORDER`, `FAMILY_LABEL`, `FAMILY_SHORT` and the ledger
   filter chips are fixed, and the `ExperimentFamily` union is closed.

**Outcome:**

- Anything trading in a paper ledger always appears.
- Anything registered (signal modules, rule-study arms, forward tests, shadow arms) appears before
  its first fill, with "0 closed".
- The UI renders any family or ledger the API returns, with no list to maintain.

Guard tests keep it that way.

## Changes

### 1. Backend: `pilots/experiments.py` (read helper; stays dependency-light)

**a. An `other` family, so nothing traded is dropped.**
- New builder `_other_rows(po, po_err)`. It takes every `po["strategies"]` entry whose family is
  `"other"`, except ids in `_NOT_EXPERIMENTS = {"manual", "manual trade", "untagged", ""}`.
- Each row is `family="other"`, `ledger="main"`, `group` = the prefix before `/` (or `"other"`).
  It carries counts and metrics, `_trade_progress` with `min_n.sharpe`, and the control reason
  "no control sleeve registered for this strategy family".
- `FAMILIES` gains `"other"`, last in the order, so the detail endpoint accepts it and reads the
  main ledger like a module sleeve, with no control.

**b. Registered module sleeves appear before their first fill** (registry ∪ ledger, as `_forward_rows` does).
- `_module_rows` also reads the module-sleeve step's own per-session report,
  `OUTPUT_DIR/module_sleeves/module_sleeve_targets.json`.
  - Its path comes from `execution.module_sleeves.TARGETS_DIRNAME/TARGETS_FILENAME`, read as
    constants with plain `json` so the heavy module is not imported. The constants are copied, and
    a test pins them equal.
  - The file's `sleeves[].strategy_id` lists every sleeve the step planned, including skipped ones
    and their skip reason.
- A listed sleeve with no ledger row gets `n_closed = 0`; this is a real zero, because the ledger
  was read. `n_open` stays None unless known. Its `metrics_reason` is "no closed trades yet",
  followed by the step's skip reason if there is one.
- A missing or unreadable file means only ledger rows are shown. The `sources` entry
  `module_sleeve_targets` gets `ok: false` and the reason, so nothing is invented.

**c. Registered rule-arm sleeves appear before their first fill.**
- `_rule_arm_rows` also enumerates `execution.rule_studies.active_studies()` with
  `kind == KIND_ENTRY`, and each study's `arm_ids`.
- It skips arms that get no sleeve: `sizing_only_arms(study)`, the same rule
  `RuleArmSleeveStep` uses.
- Each arm gets a row `rule_arm_id(study, arm)`. Without a ledger row it has `n_closed = 0` and the
  study card's ETA and status logic, unchanged. No-peek gating is unchanged: metrics stay withheld
  until the frozen read.

**d. Family metadata in the payload.**
- New top-level `families: [{id, label, short}]` in display order. It comes from one backend
  table, `FAMILY_META`, and every family any row uses is guaranteed to be listed; an unknown one
  gets label = id.
- This is the single place a new family is named. The UI no longer keeps its own copy.

### 2. Execution: move one pure function (behavior-neutral)
- Move `sizing_only_arms(study)` from `execution/rule_arm_sleeves.py` to `execution/rule_studies.py`,
  next to the `RuleStudy` dataclass it inspects.
  - `rule_arm_sleeves.py` re-imports it under the same name, so callers and tests are unchanged.
  - This is needed because `rule_arm_sleeves` imports `forward_test_sleeves`, which pulls in pandas,
    and the pilots read helpers must stay light (`tests/test_pilots_strategy_matrix.py`).
- There is no logic change. The function body moves as-is, including its never-raise fallback.

### 3. Webapp
- **`api/types.ts`:**
  - `ExperimentFamily` keeps the known literals plus `"other"`, and accepts any string
    (`| (string & {})`), so a future family still typechecks.
  - Add `families: ExperimentFamilyMeta[]` (optional, for older backends).
  - `ExperimentLedger` and `ledgers` accept any key.
- **`screens/Experiments.tsx`:**
  - Groups are built from `data.families`, with a fallback to the current built-in order and labels
    when the field is absent.
  - Any row family missing from that list is appended with label = id, so a row is never dropped.
  - Ledger filter chips come from `Object.keys(data.ledgers)`: "All" first, then known ledgers in
    order, then any new one, labelled by its key.
  - Lab rows are sub-grouped by `group` (L1, L2, …) with a sub-header, so a new lab group shows up
    as its own block.
  - The tiles' per-family breakdown uses the same list.
- **`components/SleeveDetailDrawer.tsx`:** check that an `other` or unknown family renders the
  generic view (no control or backtest section, "—" with reasons). The study doc link already keys
  off `doc_path`.
- **`api/mock.ts`:**
  - Add `families`.
  - Add an `other` row (e.g. `hedge/spy_put`).
  - Add a module sleeve with 0 closed and a skip reason.
  - Add a rule arm with 0 closed.
  - Give the lab rows two groups.

### 4. Guards: future additions stay automatic
- **`tests/test_pilots_experiments.py`:**
  - A ledger row with a brand-new prefix (`newfam/x`) appears as `other`, and its detail is
    available.
  - A sleeve listed only in the module targets file appears with `n_closed == 0`.
  - An active entry study's non-sizing-only arm with no fills appears, and a sizing-only arm does
    not.
  - Every row's family is in `families`, and every `families` id has a label.
  - A missing targets file shows the source reason and still lists the ledger rows.
  - Update the existing `r["family"] in ex.FAMILIES` pin.
- **`tests/test_rule_arm_sleeves.py`** (or the existing file covering it):
  `rule_arm_sleeves.sizing_only_arms is rule_studies.sizing_only_arms`, and the existing behavior
  tests still pass.
- **Webapp `Experiments.test.tsx`:**
  - A payload with an unknown family `brand_new`, and an unknown ledger `sandbox`, renders that row
    under its own group and a `sandbox` filter chip.
  - Lab rows split by group.
  - Without `families` it falls back to the built-in order.
- **`tests/test_pilots_strategy_matrix.py`:** experiments stays within its allowlist, which already
  has `execution`, `data`, `pilots`, `sqlalchemy` and `datetime`. No new imports beyond lazy,
  light ones.

### 5. Docs
- `docs/architecture/observability-and-apis.md`: the Experiments discovery rule (registry ∪
  ledger per family, the `other` family, `families` metadata).
- `docs/architecture/testing.md`: the guards.
- `docs/experiments/README.md`: one line saying a new study or sleeve appears in Experiments
  automatically.
- `.claude/experiments_auto_discovery_{implementation_plan,task,walkthrough}.md`.

## Not in scope (stated, not built)
- **Lab groups before their first trade.** No machine-readable lab registry exists; groups, arms and
  read dates live in `docs/experiments/lab_README.md` and `l*.md`, and lab trading starts
  2027-01-04.
  - Lab arms will appear automatically from the lab ledger once they trade, grouped by L-number.
  - Listing them before that needs a new registry (`LAB_GROUPS`), which is a new artifact, so I'll
    propose it separately.
- **Forward-test strategies** must still be registered for *trading*
  (`execution/forward_test_ids.py` labels and variants, `FORWARD_TEST_STRATEGIES`). That is the
  trading side, guarded by `tests/test_strategy_forward_test.py`. Once a strategy is registered,
  the UI picks it up with no further edit.
- **S1 (log study) and the F1/F2 forecast shadows** are not paper sleeves and are not part of this
  page today.

## Verification
- Targeted pytest:
  - `tests/test_pilots_experiments.py`
  - `tests/test_pilots_api_experiments.py`
  - rule-arm sleeve tests
  - `tests/test_rule_studies*.py`
  - `tests/test_pilots_strategy_matrix.py`
  - `tests/test_process_global_cache_isolation.py`
- `make local-ci ARGS="--profile quick"`.
- Webapp typecheck and vitest for `Experiments`, `SleeveDetailDrawer` and `TabbedScreens`.
- Live-shape check: on a temp ledger, write one fill for `newfam/x`, write a module targets file
  listing an untraded sleeve, and call `compute_experiments()`. Confirm all three appear, and the
  JSON keys match `types.ts`.
- Headless Chromium on mock data: the `other` group, the 0-closed module and rule-arm rows, the lab
  sub-groups and a dynamic filter chip render, with no console errors.
- Draft PR with the table, self-review, merge per CLAUDE.md rule 5, then sync main.
