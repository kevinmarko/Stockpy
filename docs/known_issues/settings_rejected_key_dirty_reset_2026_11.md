# Settings editors: a rejected key stopped being dirty after the post-save reload (2026-11-24)

**Status: fixed (2026-11-24).** Found through an intermittent `make local-ci` failure of
`webapp/src/screens/SettingsManager.test.tsx` > "surfaces per-key rejected reasons and keeps the key dirty"
(`expect(Save).toBeEnabled()` failed once; passed on every rerun).

## Root cause
`webapp/src/components/GenericSettingsEditor.tsx` (the editor behind Tunables, Feature Flags, Sentiment,
Sector Selection, FMP ...) called `onReload()` after **every** save result, rejected-only ones included.
`useApi.reload()` sets `loading`, the parent renders `SettingsForm` only when `!loading`, so the form unmounted
and remounted with `edited = baseline`. The rejected key's edit was gone, nothing was dirty and Save stayed
disabled, which contradicts the screen's own contract ("rejected keys stay dirty so the operator can fix and
re-submit"). The rejection reason survived (it lives in the parent's `lastResult`), the value being fixed did not.

Why the test passed most of the time: the mock refetch resolves in the same React batch as the reload, so the
`loading` render never committed. Under CPU load it did commit. A real refetch is a network call, so in the
browser the edit was always lost. Proof: delaying the second `getTunables` by 150 ms reproduced it on every run.

## Fix
- Reload only when the save wrote at least one key (`Object.keys(res.written).length > 0`); there is nothing to
  refresh after a rejected-only save, so the form is never remounted.
- A mixed result (some written, some rejected) still reloads, so the remount would have dropped the rejected
  keys' edits: they are carried over it (`carriedEdits` held in the parent next to `lastResult`, re-applied when
  `SettingsForm` initialises `edited`). The `a`-only variant fails the mixed regression test.

## Tests
`webapp/src/screens/SettingsManager.test.tsx`: a rejected-only and a mixed regression test, both with a
deliberately slow refetch (150 ms) so the remount happens on every run; both fail on the old component.

## Not verified
Only the Tunables screen has a test of the mixed case; the other editors share the component and their own
suites pass. In mock mode a server rejection cannot be produced from the UI (the form's own validation blocks
out-of-range numbers), so the browser check patched `api.updateTunables` in the page.
