# Rule-study detail for queued studies (task #23): walkthrough

Branch `study-detail-queued-studies`, off `origin/main` 7a02915d.

## The bugs

1. `GET /strategy/rule-studies/{study_id}/detail` looked the study up in
   `execution.rule_studies.RULE_STUDIES` only. An S4 or S6 that the queue had
   activated has a card (`pilots/rule_studies.py` iterates
   `rs.registered_studies()`) but its detail was a 404 `unknown_study`. A
   registered queue entry that was not active yet was also a 404.
2. The detail's no-peek rule was written for S2/S3. It never considered the
   deferral (S4) or sizing (S6) kinds.
3. The Arms tab (`ArmsTab`) and `pilots/rule_study_lab.py::_arm_rows` treated
   every non-entry kind as an ATR-stop study. S4/S6 arms showed "ATR stop 2.5×"
   for both arms. Their `arms` values are one shared exit rule kept for the
   identity, and the legs stop at the LIVE multiple.

## The fix

### Resolution (`pilots/rule_study_lab.py::_compute_study_detail`)

- The study comes from `execution.rule_studies.registered_studies()`: the
  `RULE_STUDIES` entries plus every queued study with a valid activation record,
  resolved with its activation `start_date`. This is the source the cards use.
  Activation logic is not duplicated.
- The detail finds an id that is not in that list but is a `STUDY_QUEUE` entry
  through `get_queued()`. It returns 200 with:
  - `status: "queued"`;
  - `queue_entry`: the row from `pilots/rule_studies.py::queue_block()`, which
    reads `rule_study_queue.plan()`. When the queue is unreadable, the row comes
    from the registry's own `resolve_queued()`, and that payload is not cached.
  - `not_collecting_reason`;
  - the registered arms;
  - the doc's amendments;
  - `entries: null`, `read_state: null` and `starts_at: null`.
- A queue entry with no definition (S5) gets `arms: []` and
  `arms_unavailable_reason: "collection_not_built: ..."`. No arm is invented.
- An unusable activation record (`activation_unreadable` / `_stale` /
  `_orphan`) is the same not-collecting 200. Its reason says the entry holds a
  slot and collects nothing.
- Only an id that is neither registered nor queued is 404 `unknown_study`.
- An activated queued study also gets its `queue_entry` row, with
  `activated_at` and `start_date`.
- New keys on every payload: `title`, `kind`, `status`, `queue_entry`,
  `not_collecting_reason`, `arms_unavailable_reason` and `withheld_fields`. The
  route's own fallback payload in `api/pilots_api.py` carries the same keys
  (test: `tests/test_pilots_api_rule_testing.py`).

### Arm descriptions

- `RuleStudy.arm_labels` (`execution/rule_studies.py`) is a new display-only
  mapping. It is not part of `definition_identity` or `freeze_identity`, and it
  is `compare=False`, so activation records and frozen reads do not go stale.
- The validator checks that every label names a real arm and is non-empty text.
- The labels are set on the two queued definitions:
  - S4: "enter at the extended-hours fill" / "defer to the regular session".
  - S6: "Kelly weight" / "flat paper probe".
- `_arm_rows` for the deferral and sizing kinds:
  - `atr_stop_multiple` is null.
  - `label` comes from `arm_labels`.
  - `differs_by` is "<B label> (control: <A label>)".
  - With no labels, both are null and the UI shows "unavailable: no arm label in
    the registry". No description is guessed.
- Exit and entry rows are unchanged. They gain `label: null`.

### UI (`webapp/src/screens/RuleTests.tsx`)

- `ArmsTab` is exported and keyed on `kind`:
  - exit: an "ATR stop" column, unchanged;
  - entry: the entry-rule columns, unchanged;
  - deferral: an "Entry" column showing the label;
  - sizing: a "Weight" column showing the label.
- The Entries tab drops the columns that `withheld_fields` names. Before its
  read, an S4 table is Symbol and Entered only.
- In the queue panel, each row now has an "Open study" link (active rows) or a
  "View arms" link (other rows). It sets `?study=`.
- A queued id with no card renders `QueuedStudyPane`:
  - "Not collecting · <queue state>";
  - the reason, and the queue reasons in words;
  - the registered arms;
  - no tabs, entries, progress or results.
- `ResultsTab` is unchanged. Non-exit kinds still show only the "see the JSON
  file" notice after the freeze. Rendering S4/S6 frozen verdicts needs its own
  design; it is not trivial.
- The Overview `ArmTable` keeps its existing hard-coded S4/S6 wording. I tried
  switching it to the detail labels, but the text flickered from the fallback to
  the label once the detail loaded, so I reverted it.

## No-peek decisions, per field

The rule (docs/experiments/README.md "Rules", and each study's "progress shows
only ..." list) is that nothing before the frozen read may reveal a per-arm
outcome. S4's progress list (reading 14) has: extended entries counted, legs per
arm by status, weeks elapsed, the read point and the pending-B count, with no
agreement rate and no cancelled count. S6's list has: entries, legs per arm, the
divergent count (weights only), weeks elapsed and the read point, with no d and
no weight sums. Those are the read module's `_DEFERRAL_PROGRESS_KEYS` and
`_SIZING_PROGRESS_KEYS`.

Before the read:

| Field | S2 / S3 | S4 (deferral) | S6 (sizing) | Why |
|---|---|---|---|---|
| `symbol`, `entry_ts` | shown | shown | shown | The entry itself: it is what "entries counted" counts. |
| `arms_with_leg` | shown | **withheld (null)** | shown | S4: B opens only when the BUY still stands at the open and A has not exited first. Whether an entry has a B leg therefore says which deferral was cancelled, and B's return for that entry is 0 (cash): that is an arm outcome. The registration also forbids a cancelled count. S6: both legs are the same shadow leg, so this says nothing arm-specific. S2/S3: entry decisions, as before. |
| `counts` (open/closed/lost) | shown | **withheld (null)** | shown | S4: one leg is always A, so {closed: 1} would say that A closed and that B never opened. That is "which arm closed". S6: both legs share entry, exits and status, so the counts are the same for both arms and carry no arm difference. |
| `per_arm` (status, close reason) | withheld | withheld | withheld | Which arm closed, and why. Unchanged rule. |
| B's open price / `source_entry_price` | never served | never served | never served | Part of d (B's entry price against A's fill). The detail never serves a price, even after the read. |
| Deferral status per entry (`opened` / `deferred_cancelled` / `a_exited_first` / `pending`) | n/a | **never served** | n/a | The cancellation outcome. The card shows only the aggregate `pending_b`. The detail never reads `rule_shadow_deferrals` (a test makes that read raise). |
| `w_A`, `w_B`, leg `weight`, `kelly_target` | n/a | n/a | **never served** | Weights are known at entry and are not outcomes. S6's registration still restricts pre-read progress to the divergent count, with "no weight sums", and per-entry weights would give the sums. The detail never reads `rule_shadow_sizing` and never outputs the legs' `weight` column. |
| Per-entry divergence (`|w_B − w_A| > 1e-9`) | n/a | n/a | **never served** | Not an outcome, but the registration shows only the aggregate divergent count, which the card already serves. |
| Arm definitions (`arms[]`: label, differs_by) | shown | shown | shown | Pre-registered, read-only facts. They do not depend on data. |
| `queue_entry` (state, reasons, activated_at, start_date, controls_in_force) | n/a | shown | shown | Queue and settings facts. `controls_in_force` holds settings (such as the probe weight), not outcomes. |

**Correction (2026-11-29, batch review #12, F1).** The "S2 / S3 counts shown"
cell above was a leak for S2. S2's arms (A 2.5×, B 2.0×, C 3.5× ATR) are nested
stops off the same entry price, ATR, guard and row, and a SELL signal closes all
three in one cycle, so `{closed: 1, open: 2}` can only mean B stopped out: an arm
outcome before the read, which S2's registration forbids
(`docs/experiments/s2_atr_stop.md`: only aggregates before the read). Since then
an exit study (S2) withholds `counts` and `per_arm` before the read, like S5
(`pilots/rule_study_lab.py::_EXIT_WITHHELD`, with its own `withheld_reason`).
S3 keeps `counts` (each arm opens its own legs under its own entry rules) and S6
is unchanged. The table above is left as it was written.

After the frozen read, `withheld_fields` is `[]`. Every kind shows
`arms_with_leg`, `counts` and `per_arm` (status and close reason). Prices,
returns, weights and holding days are still never served: the frozen read file
carries the registered metric.

## Tests

- `tests/test_pilots_rule_study_lab.py` (new tests at the end). 15 of them fail
  on the old code; the unknown-id 404 test is a regression guard and passes on
  both.
  - An activated S4 resolves like its card (`kind`, `status`, `starts_at`, the
    queue row).
  - S4 rows before the read have `arms_with_leg`, `counts` and `per_arm` null,
    with no leak key anywhere and no close reason or price in the blob.
  - S4 after the read shows per-arm status.
  - S6 before the read shows counts but no weight, divergence or close reason.
  - Unpatched, the read state equals the card's.
  - A queued S6 is a 200 not-collecting payload with labelled arms and null
    entries.
  - S5 has no arms and gives a `collection_not_built` reason.
  - An unreadable activation record gives a not-collecting payload.
  - When the queue is unreadable, the fallback is not cached.
  - Arm labels per kind; a missing label is null and never guessed.
  - The validator rejects labels for unknown arms.
  - The labels are not part of the identity.
  - The endpoint returns 200 for an activated and for a queued study, and 404
    for an unknown id.
- `tests/test_pilots_api_rule_testing.py`: the route's fallback shape matches
  the lab's keys.
- `webapp/src/screens/RuleTests.test.tsx`:
  - the Arms tab per kind (exit, entry, deferral, sizing, a missing label, and
    S5 with no definition);
  - the activated S4 Arms and Entries tabs;
  - the queued S6 pane;
  - the queue link opening a queued S4;
  - an unknown id is still unknown.

## Mock

`MOCK_RULE_STUDY_DETAIL` gains three fixtures:

- `s4_extended_hours_entries`: activated, pre-read, rows withheld;
- `s6_sizing`: queued;
- `s5_exit_rules`: queued, no definition.

There is also `MOCK_RULE_STUDY_DETAIL_S4_QUEUED`. The default mock (S2 and S3
hold the slots) serves it, so the S4 detail agrees with the queue.
`localStorage.setItem("stockpy.mock.rule_studies_s4_active", "1")` switches the
dev mock to S2 plus an activated S4.

## Docs

- `docs/architecture/observability-and-apis.md`: detail endpoint, queued
  studies, and no-peek per kind.
- `docs/architecture/webapp-and-gui.md`: the queued pane and arms per kind.
- `docs/architecture/testing.md`.
