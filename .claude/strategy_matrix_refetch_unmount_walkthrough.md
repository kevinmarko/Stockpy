# Strategy Matrix: refetch unmount + save-flow fixes — walkthrough

Covers PR kevinmarko/Stockpy#1269 (merged as `9a0d7d9`) and its review follow-up.
Files: `webapp/src/screens/StrategyMatrix.tsx`, `webapp/src/screens/StrategyMatrix.test.tsx`.

## 1. The flaky test (PR #1269)

**Symptom (2026-11-21, `make local-ci --profile pr`):** the test "Save sends the FULL weight
set … without reverting" failed intermittently with
`Found a label with the text of: Weight, however the element associated with this label (<input />) is non-labellable`.
It passed when the file was run alone and when the whole suite was run.

**Root cause: a real component behavior, not only a test race.** The screen rendered its
cards under `!loading && !error && data`. `useApi.reload()` (the refresh `doSave` fires after a
write, and every `useAutoPoll` tick) sets `loading=true` while `data` still holds the last good
matrix. So every module card, and the context card with the "Saved to .env" notice, unmounted
for the whole refetch. Nothing replaced them: `<Loading>` only renders when `!data`. Then they
remounted as new DOM nodes. The test captured `row` before Save, so after a refetch it held a
detached node, and `<label htmlFor>` could no longer resolve the input through the document.

**Why it was intermittent:** with an immediately-resolving mock, `act()` batches
`loading=true → data → loading=false` into one commit, so the unmount never shows. Only when
the refetch settled across an `act()` boundary (more likely under a loaded parallel run) did
the test observe the remounted tree.

**Repro:** hold the post-save `getStrategyMatrix` call as a deferred promise. The old code then
fails every time: `row.isConnected === false`, the saved notice is gone while loading, and the
exact CI error appears after release.

**Fix:** gate the cards on `!error && data` (stale-while-revalidate). `useApi` clears `data` on
a hard error, so the error branch is unchanged. The test re-queries the row after the notice,
and a deterministic regression test holds the refetch pending.

## 2. Review follow-up (`/code-review high` on `9a0d7d9`)

| Finding | Outcome |
|---|---|
| Save stays enabled during the post-save refetch (double write) | Fixed: the baseline moves to the written values as soon as the write succeeds. |
| Form never clean after save on a live backend: `data.modules` holds the RUNNING weights (`weights_source: running_process_settings`), unchanged until restart | Fixed: `savedBaseline` (the values just written) replaces the running weights as the dirty/diff baseline. Later edits are diffed against what is in `.env`. |
| Failed write closed the modal, hiding the error (`useMutation.run` resolves `undefined` on error) | Fixed: `doSave` returns early on `undefined`. The modal stays open with its error Notice, there is no reload, and the baseline is unchanged. |
| Regression test spy fell through to the real client after its `Once` mocks | Fixed: default `mockResolvedValue` behind the `Once`s, plus an `invocationCallOrder` check that the refetch came after the write. |
| ~15 other screens share the `!loading && !error && data` gate | Skipped here, queued as a separate task. Several refetch on a dependency change (`[symbol]`, `[horizon]`, `[id]`). A blanket `data`-only gate would show the previous symbol's data under the new one while loading (a CONSTRAINT #4 hazard), so each screen needs a per-screen decision. |
| No `.claude/` walkthrough for #1269 (CLAUDE.md rule 6) | This file. |

The mock backend hid the two save-flow bugs because it echoes the saved weights. The live
backend reports the running process's weights until a restart.

## Verification (follow-up)

- `npm run --prefix webapp -s test -- --run src/screens/StrategyMatrix.test.tsx`: 14/14.
  The two new tests (clean-after-save, failed-write-keeps-modal) fail against the previous
  component and pass with the fix.
- `npm run --prefix webapp typecheck`: clean. The full webapp suite and build are recorded in
  the PR.
