# Batch review 16 fixes: walkthrough (2026-12-02)

## br001: a bar-close decision never reaches Robinhood placement
`decision_price` in each queue intent's context is the anchor the agentic preflight's 3% drift veto
measures the live ask against. br15-001 re-evaluates a first-time actionable name on a live quote,
but nothing checked the retry: if that quote failed too, `engine/advisory.py` fell back to the stored
bar close and the intent went into the queue on a stale anchor.

The gate sits in `queue_builder._intent_dict`, the one place every Robinhood intent is decided, and
reads `decision_context["price_source"]`. That is the only spelling both paths share: a direct
`Recommendation` has the attribute, but the live queue is written through `execution/compose.py`, whose
`ComposedIntent` has no `price_source` and passes the advisory's context through instead. Anything other
than `"live_quote"` (null included: every production rec records a source, so null means an old or
malformed input) adds `decision_price_not_live: price_source=<x>` and forces `allow_place` false.
The reason shows in review mode too. `DECISION_PRICE_NOT_LIVE` joins `NON_RISK_GATE_REASONS`, so
`agentic_cycle.count_gate_blocked_checks` never reports it as a risk block and
`count_not_placeable_reasons` does. Paper orders go through `OrderManager`, not the queue builder, so
paper behavior is unchanged.

Fixture impact: test recs that are fakes now carry `price_source="live_quote"` (the production
default); `test_missing_fields_are_null_never_defaults` passes `price_source=None` explicitly; the
reversed-contract test in `test_advisory_quotes_candidates_only.py` now asserts the new reason; the
compose golden's only change is the fail-closed reason on its three context-less intents (checked with
a JSON diff).

Proof: with the three source files reverted to main, the new tests' non-live, missing-source, composed
and second-pass cases fail; the live-quote controls pass.

## br017: L4 never plans a degraded book
`plan_targets` drops an unquoted name and grosses the rest up (simulate_book's rule for stock groups).
For L4 that is a different, levered strategy (decision 5), and the plan is write-once for the month.
`lab_registry.COMPLETE_BOOK_GROUPS` names L4; such a group writes no plan while any name is unfillable.

## br015: L1's bounded VIX wait (operator)
The managed book is already computed with the as-of VIX (`lab_books._asof`); the hold only decides when
that target may be written. After 2 sessions without a signal-day print it is written and the print
used is recorded (`vix_asof_fallback`). No earlier usable print: still held.

## Readers (br004 br005 br008 br009 br010)
See the known-issues rows. `main_pipeline` rows and the track-record count are untouched.
