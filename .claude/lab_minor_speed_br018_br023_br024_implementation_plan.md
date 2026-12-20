# Lab minor speed items (batch review 30 br018, br023, br024): plan

**Operator request:** "fix the minor speed items br018 br023 br024" (2026-12-20).

## br018 (L11)

- **Change:** add `validation/lab_issuance.py::ShareCountMemo`, one per `l11_coverage` pass, and pass it through
  `issuance_inputs_asof` into `issuance_asof` (a `share_count` callable).
- **Why the cache is exact:** it is keyed on (symbol, latest share filing filed by `as_of`), and the answer depends
  only on the share points known at `as_of`. So no result changes, and no lookahead is possible.

## br023 (L7)

- **Change:** `SleeveBuilder._l7_rows` keeps the rows resolved this pass, for the same pinned session, in memory.
  Only unresolved symbols go to `_l7_rows_resolve`, the old body.
- **Effect:** the target build after the estimates snapshot reads nothing more and writes nothing more.
- **Failed fetches are never memoised**, so they are still retried.
- **`l7_fetch_stats`** keeps describing the pass's real fetching.

## br024 (L7)

- **Change:** a failed `write_l7_store` also emits an `estimates_store_not_written` event (not pushed).

## Tests, docs, gate and deploy

- **Tests:** two for br018 (identical outputs, read count; memo equals direct over many dates), one for br023 (one
  store read per pass), one for br024 (the event). All fail on pre-fix main.
- **Docs:** the review 30 rows, footer and README row. No study method changes, so no study note.
- **Gate:** targeted lab families, plus `make local-ci ARGS="--profile quick"`.
- **Deploy:** a pull only. Both modules run only in the nightly lab-scheduler process and in hand-run passes.
