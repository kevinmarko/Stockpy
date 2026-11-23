# Paper outcomes panel: walkthrough

Added `GET /strategy/paper-outcomes` (fail-open; lazy import, honest empty payload with `error` on any failure) and a Paper outcomes panel on Strategies > Report Card.

Honesty: every null metric renders "—" with the row's reason as the tooltip; min-n text comes from the payload; fractions are formatted as percentages; the control sleeve is pinned as the baseline and modules sort by excess vs control with nulls last.

Verified: typecheck clean, full vitest (2261 passed), targeted pytest (4 new + test_pilots_api 385 passed), mock dev server rendered the panel with all fixture rows. Not verified: live backend (WS3's module absent on this branch). Browser console showed only a service-worker script fetch error unrelated to this change.
