# Paper-lab registry: lab groups and arms appear in Experiments before they trade

## Context

The operator approved building a machine-readable lab registry. It is the one gap left by
kevinmarko/Stockpy#1522.

Today the lab's studies exist only as docs (`docs/experiments/lab_README.md` and `l1`–`l9_*.md`), so
Experiments can show a lab arm only after it has traded on the lab ledger. Every lab row says "no
machine-readable lab registry yet" for its ETA and control. Paper trading starts 2027-01-04.

**Outcome:**

- Every pre-registered lab arm is listed, grouped by study, before its first trade.
- Each arm shows its study, its control, its next read date and its doc.
- Each arm shows an honest status:
  - waiting on its backtest gate;
  - needs the operator's OK (L2's build, L4);
  - backtest only (L9, which gets no sleeves).
- The registry *copies* the pre-registered facts and decides nothing. Guard tests tie it to the docs
  so the two cannot drift.

A read-only extraction found, and I spot-checked against the docs:

- **15 possible paper arms**, matching the cash table at `lab_README.md:356-367`:

  | Study | Arms |
  |---|---|
  | L1 | raw, managed |
  | L2 | blend, gbm |
  | L3 | multifactor, quality |
  | L4 | sixty_forty, trend |
  | L5 | losers |
  | L6 | low_vol |
  | L7 | all_reporters, top_surprise |
  | L8 | cheap |
  | shared controls | `lab/control/equal_weight`, `lab/control/random` |

- Every sleeve id is stated verbatim in its study doc.
- Fidelity and edge read dates:
  - 2027-04-01 and 2028-01-03 for every study except L2;
  - 2027-05-03 and 2028-02-01 for L2, whose planned start is 2027-02-01.
- Statuses:
  - L4 is "proposed, not registered".
  - L2 is registered, but its build needs the operator's OK.
  - L9 is backtest only: "No L9 strategy paper trades by default".

## Changes

### 1. New `execution/lab_registry.py` (stdlib only, no project imports, like `lab_sleeve_ids.py`)

- **`LabArm(arm, role)`**, where `role` is `"treatment"` or `"control"`.
- **`LabStudy`**, a frozen dataclass with these fields:

  | Field | Meaning |
  |---|---|
  | `study_id` | "L1" … |
  | `group` | sleeve group slug, e.g. `l1_momentum` |
  | `title` | short question, as worded in the index |
  | `doc_path` | the study's doc |
  | `status` | `registered` / `proposed` / `backtest_only` |
  | `needs_operator_ok` | the doc's reason string, or None |
  | `arms` | tuple of `LabArm` |
  | `primary_control` | sleeve id d_t is read against: own control arm, or `lab/control/equal_weight` |
  | `paper_condition` | **verbatim** doc text, e.g. "if both arms pass the gate" or "only if the treatment arm passes the gate" |
  | `planned_start` | e.g. `2027-01-04`; `2027-02-01` for L2 |
  | `fidelity_read`, `edge_read` | the doc's planned dates |
  | `dates_move_note` | the doc's rule that a late backtest read moves start and reads by the same amount |
  | `planned_n` | verbatim doc text, e.g. "the full 2005 to 2026 backtest, and 12 months of paper days" |

- **`LAB_STUDIES`** holds L1–L9 exactly as the docs state them.
- **`SHARED_CONTROLS`** holds `lab/control/equal_weight` (the primary control for L5, L6 and L8) and
  `lab/control/random` (the sanity floor for every stock group). Each has its users, and both are
  possible paper arms.
- **Helpers:**
  - `planned_sleeves()` → every possible paper arm, with its study, role, control, status and dates.
    It excludes L9, which has no sleeves.
  - `study_for_sleeve(sid)`.
  - `next_read(study, today)` → the next planned read date and its kind.
- **The registry copies and never decides.** Doc inconsistencies (below) are stored as each doc words
  them, e.g. the gate wording per study, not resolved in code.

### 2. `pilots/experiments.py`: lab rows become registry ∪ ledger
- `_load_lab_registry()` is a lazy stdlib import, and a new source in `sources`.
- `_lab_rows` lists every `planned_sleeves()` arm, plus any ledger id the registry doesn't know. A
  traded but unregistered arm is still shown, never dropped.
- **Per registered row:**
  - `group` = the study's group slug. Shared controls get group `control`. The UI already gives each
    group its own block (#1522).
  - `control.sleeve_id` = `primary_control`, or "this row is the control".
  - `eta_date` = the next planned read date, with `eta_reason` naming it: "fidelity read (planned;
    moves with a late backtest read)" or "edge read …".
  - `doc_path` = the study doc.
  - Counts: before the lab starts, the closed and open counts are 0 from the ledger, a real zero;
    unreadable ledger → None with the reason, as today.
- **Status before 2027-01-04 or before the arm trades:**
  - `not_started`, with the reason "paper from 2027-01-04 <paper_condition>";
  - L2 and L4: `not_started`, "<needs_operator_ok>";
  - after it trades: `collecting`.
- The no-peek rule is unchanged: `metrics_reason` stays `LAB_NO_PEEK` and no metrics are shown.
- `NO_LAB_REGISTRY` stays only as the fallback when the registry cannot be loaded.

### 3. Webapp
- `api/mock.ts`: lab rows from the registry shape, with real ids for two or three studies, a shared
  control row, and an L4 "needs operator OK" row.
- No component change is expected: groups, ETA, control and doc link already render generically. I'll
  check this in the browser, and add the drawer's "Study doc" link for `lab` rows, which #1522's audit
  noted is shown only for rule and shadow arms.

### 4. Guards: the registry cannot drift from the docs
New `tests/test_lab_registry.py`:

- **Doc → registry.** Every `lab/<group>/<arm>` id stated in `docs/experiments/l[1-8]_*.md` is a
  registered arm or shared control, and every registered sleeve id appears verbatim in its study's
  doc.
- **Registry → doc.** Each study's `fidelity_read`, `edge_read` and `paper_condition` text appear in
  its doc.
- **Every study doc has an entry.** Every `docs/experiments/l<N>_*.md` file has a `LAB_STUDIES` entry.
  Adding an L10 doc without registering it fails, with a message saying where to add it. This is what
  keeps the lab automatic.
- **Valid ids.** Ids pass `execution.lab_sleeve_ids.lab_sleeve_id`.
- **Shared controls match the code.** They equal `validation.lab_books.CONTROL_SLEEVE_ID` and
  `validation.lab_price_books.EQUAL_WEIGHT_SLEEVE_ID`.
- **Cash table.** The 15-arm count matches `lab_README`'s cash table.
- **L9** gets no planned sleeves.
- **`tests/test_pilots_experiments.py`:**
  - registered arms appear before trading, with their group, control, next read date and doc;
  - L4 and L2 show the operator-OK reason;
  - an unregistered traded `lab/` id is still shown;
  - a failed registry load falls back to today's behaviour, with the source reported.
- **Allowlist:** `tests/test_pilots_strategy_matrix.py` still passes; the import is lazy and stdlib only.

### 5. Docs
- `lab_README.md` gets a dated note, appended and recording only: "the registry
  `execution/lab_registry.py` mirrors this file and the study files; the guard test fails if they
  drift". No pre-registered text is changed.
- `docs/architecture/execution.md`: a lab registry entry.
- `docs/architecture/testing.md`: the new test file.
- `.claude/paper_lab_registry_{implementation_plan,task,walkthrough}.md`.

## Doc inconsistencies found (reported to the operator, not silently resolved)
The registry copies each study's own wording. None of these is edited in this PR, because
pre-registered files change only by dated note.

1. **Gate wording differs:** "both arms" for L1, L3 and L7 against "treatment only" for L5, L6 and L8.
   `lab_README` R:87-89 says a failing control stops the group, and the code also gates the random
   control.
2. **The L5–L8 files still call the Holm + L9 guard "proposed"**, while `lab_README` R:392-397 says it
   is signed off and in force.
3. **Stale cash text:** L9 says "the $50,000 ledger", and rule 2 at R:79-80 still says "$50,000
   recommended". The final ledger is $100,000 with $5,000 per arm (R:465-470).
4. **Out-of-date text:** rule 1 at R:62 says the universe is for L1–L3, but L5–L9 use it too.
5. **"control" means two things in code:** in `lab_books`/`lab_backtest`, `control` is the random
   sleeve, while `labels.control` is the study's own control arm.
6. **Dated notes out of order:** the 2026-11-27 notes sit before the 2026-11-25 ones in `lab_README`.

## Verification
- `pytest`:
  - `tests/test_lab_registry.py`
  - `tests/test_pilots_experiments.py`
  - `tests/test_pilots_api_experiments.py`
  - `tests/test_pilots_strategy_matrix.py`
  - `tests/test_paper_lab*.py`
  - `tests/test_lab_*.py`
  - `tests/test_process_global_cache_isolation.py`
- `make local-ci ARGS="--profile quick"`.
- Webapp typecheck and the Experiments and drawer vitest suites.
- **Live shape:** run `compute_experiments()` against an empty lab ledger.
  - All 15 arms appear, grouped L1…L8 plus control.
  - Each has its next read date and control.
  - L2 and L4 show the operator-OK reason.
  - JSON is strict.
- Headless Chromium on mock data, with no console errors.
- Draft PR, self-review, merge per CLAUDE.md rule 5, then sync main.
