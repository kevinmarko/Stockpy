# Batch review 25 fixes: walkthrough

## br001: a cancelled cycle's sizing scope
`sizing_cycle_cache()` keeps one closed-trades frame and Kelly memo per cycle. A
step thread that outlives its cycle stays inside its scope. Review 24 made a
closing owner hand the cache to the newest remaining scope on any thread (so a
live step keeps caching) and relied on the runner announcing leaks
(`abandon_open_scopes`). Only a step timeout announced; a cancelled cycle ends in
`close_cycle`, which did not. Now it does. At a normal end nothing is open and the
call is a no-op.

Reachability: all three scopes (`StrategyEvalStep`, `AdvisoryOverlayStep`, the
rule-study observe pass inside `RunPipelineStep`) are opened by sync steps the
runner bounds with `wait_for`, so the unannounced path needs a whole-cycle
cancellation. Minor, but the fix only ever moves toward reading the store.

## br002: the ratios-ttm price stamp
The stamp is the price later cache hits rescale from. With #1671's shared provider
the start-of-cycle fundamentals refresh usually holds last cycle's quote (~60 min
old). A fresh ratios fetch now stamps with a quote at most 30 s old, taking one
`/quote` when needed (a fresh ratios fetch is rare per symbol); with no usable
quote it stays unstamped and is not cached.

## br003: test strength (mutation results on d58b267)
| Mutation | Result |
|---|---|
| fresh FMP quote `fetched_at=None` (review 24 br003) | 4 failed: pinned |
| stamp without `quote_at` (review 24 br006) | 1,624 passed: unpinned |
| after this PR, stamp time "now" | new br25_003 test fails: pinned |
