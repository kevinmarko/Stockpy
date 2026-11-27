# Experiments auto-discovery — walkthrough (2026-11-27)

Operator ask: "if we add more strategy and different test groups into our experiments and A/B groups,
they're automatically displayed in our UI, so we don't have to keep manually adding them."

Plan: `.claude/experiments_auto_discovery_implementation_plan.md`, approved 2026-11-27.

## What was wrong

A read-only audit of `pilots/experiments.py` and `webapp/src/screens/Experiments.tsx` found three
ways a new item failed to appear:

1. **Silently dropped.** Only six families were kept. Any other strategy id (`paper_outcomes.family_of`
   returns `"other"`) was filtered out by the backend and refused by the detail endpoint. In the webapp
   it was also missing from the table, which was built from a fixed `FAMILY_ORDER`, while still being
   counted in the tiles.
2. **Invisible until the first fill.** Module sleeves and rule-arm sleeves were listed from ledger rows
   only. Forward tests (registry ∪ ledger) and shadow arms (from `RULE_STUDIES`) already appeared at once.
3. **Hard-coded UI lists.** `FAMILY_ORDER`, `FAMILY_LABEL`, `FAMILY_SHORT`, the ledger chips and the
   `["main","shadow"]` notices were fixed lists, and `ExperimentFamily` was a closed union.

## What changed

| Where | Change |
|---|---|
| `pilots/experiments.py` | `FAMILY_META` names the families, including the new `other`, in display order, and is sent as `families`. `_families()` appends any family a row carries that the table doesn't name. `_other_rows` adds every paper strategy no family claims, except `manual` and `untagged`, with group = its id prefix. `_load_module_targets` reads the module-sleeve step's per-session plan with plain `json` (no heavy import). `_load_rule_arm_registry` lists each active entry study's arms minus `sizing_only_arms`, exactly what `RuleArmSleeveStep` runs. `_module_rows` and `_rule_arm_rows` are now registry ∪ ledger: a planned sleeve with no ledger row gets 0 closed and 0 open, a real zero because `paper_outcomes` lists every strategy with a closed or open position. The new sources show up in `sources`; a missing targets file counts as ok with a note, an unreadable one is reported. |
| `execution/rule_studies.py` | `sizing_only_arms` moved here, unchanged, from `rule_arm_sleeves.py`, which re-exports it. This is needed because `rule_arm_sleeves` imports pandas through `forward_test_sleeves`; the read helper must not. Verified: loading the registry does not import pandas. |
| `webapp/src/api/types.ts` | `ExperimentFamily` and `ExperimentLedger` are open (`\| (string & {})`), with `KnownExperimentFamily` including `"other"`. Adds `ExperimentFamilyMeta` and `families?`; `ledgers` accepts any key. |
| `webapp/src/screens/Experiments.tsx` | `familyList(data)` takes the API's `families`, falls back to a built-in list for an older backend, and appends any unnamed row family (label = id). `ledgerFilters(ledgers)` builds the chips from the payload. The ledger notices loop over every ledger except lab. `subGroups` splits a family into one block per `group` when it has more than one, so each study, forward-test strategy or lab group gets its own sub-header. The tiles use the same family list. |
| `webapp/src/api/mock.ts` | Adds `families`, an `other` row (`hedge/spy_put`), a planned module sleeve (`module/new_signal`, 0 closed, with a skip reason), a planned rule arm (`rulearm/s3_entry_rules/F`, 0 closed, results withheld), and a second lab group. |

## What now happens when you add something

| You add… | It appears… |
|---|---|
| A rule study in `RULE_STUDIES` | Shadow arms at once. For an entry study, its rule-arm sleeves too, with 0 closed (no-peek gating unchanged), each study as its own block. |
| A signal module (it trades automatically) | Once the module-sleeve step has planned it, before its first fill. |
| A forward-test variant or strategy | Once registered for trading (`execution/forward_test_ids.py`, guarded by `tests/test_strategy_forward_test.py`). Unchanged; already automatic. |
| Any other paper strategy id | As soon as it has a position, under "Other strategies", grouped by its id prefix. |
| A lab group or arm | As soon as it trades on the lab ledger, as its own block. Listing it before then needs a machine-readable lab registry, which is a separate proposal. |
| A new family or ledger in the API | Its own group or filter chip, with no UI edit. |

## Verification

- **Backend:** `tests/test_pilots_experiments.py` has 9 new tests, and the contract pin gains
  `families`. The experiments, API and allowlist suites pass (144). The rule-study, rule-arm,
  shadow and entry-rule suites pass after the move (1,062).
- **Real registry:** `_load_rule_arm_registry()` lists S3 arms A, B, C, F, G and H. D and E are
  sizing-only, the same set the sleeve step runs. pandas is not imported.
- **Live shape:** a temp ledger with one fill for an unregistered `newfam/x`, plus a targets file
  listing `module/brand_new_signal`, run through `compute_experiments`:
  - `newfam/x` shows as `other` (1 open);
  - `module/brand_new_signal` shows as a module sleeve (0 / 0);
  - `rulearm/s3_entry_rules/F` shows with its results withheld;
  - `compute_experiment_detail("newfam/x")` is available.
- **Webapp:** `Experiments.test.tsx` has 4 new tests:
  - an unknown family, named and unnamed;
  - an unknown ledger with its own chip;
  - the lab and study sub-groups;
  - the fallback for an older backend without `families`.
  
  `SleeveDetailDrawer` tests pass.
- **Browser (headless Chromium, mock data):**
  - All 7 families render in API order.
  - Sub-groups: s2_exit, s3_entry_cap, s3_entry_rules, s1_exit_timing, g1, l5_reversal.
  - Rows per family: 1, 6, 2, 5, 3, 2, 1.
  - No console errors.
- **Gate:** `local_ci --profile quick`, results in the PR.
