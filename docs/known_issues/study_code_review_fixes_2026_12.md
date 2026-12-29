# Study-code review fixes (2026-12-29)

A targeted review of the experiment and paper-sleeve PRs merged since batch review 32 (four
reviewers), ahead of studies A1 and O1 starting 2027-01-04. It is not a numbered batch review.
None of the three problems below is known to have changed stored data.

## 1. Missing macro data did not block paper sleeve buys with the regime gate off

`PreTradeRiskGate.macro_kill_switch_check` returned "pass" as soon as it saw
`MACRO_REGIME_GATE_ENABLED=false`, before looking at `data_unavailable`. The forward-test,
module, rule-arm, lab and agent sleeves refuse buys on missing macro data by keeping exactly
this check on. The live Mac runs with the flag off, so there the refusal did nothing. Module
sleeves pick by raw score, so no strategy signal stood behind it either.

**Fix:** with the flag off the regime veto is still skipped, but a risk-increasing order is
refused when macro data is unavailable. Exits are unaffected. The Robinhood queue
(`execution/queue_builder.py`) always had its own check.

**Lesson:** "turn the veto off" and "buy without data" are different switches. A guard that
relies on another check must be tested with that check's own off switch.

## 2. A long lab pass could mark a post-open book as yesterday's

The scheduler's repeat sleeve run judged "has the next session opened?" with the time the pass
started. A pass that began at 02:30 ET and ran past 09:30 would have accepted a mark of
positions already changed by the day's trading; marks are insert-if-absent, so it would have
stayed, and could have tripped a safety pause.

**Fix:** `Scheduler.clock` / `SleeveBuilder.current_time()`: the mark window uses the later of
the pass start and the wall clock.

## 3. Study A1's candidates still carried the regime veto

Its spec says "No regime veto", but candidates came from `Action Signal`, where a recession or
credit-event kill switch turns BUY into HOLD. Both arms would have stopped buying while the
main paper account carried on.

**Fix:** `agent_paper_rules.with_pre_macro_actions`, used only when the arms skip the macro
check and the macro data is measured. The account heat limit still applies. Recorded in the
study's dated notes, before any data.

## Found and not changed

- A1 raises no alert if its launcher never runs.
- `scripts/paper_study_reads.py`: a corrupt sibling read counts as p=1 and can save
  "inconclusive"; a failed marks read can be saved as empty numbers.
- F2 live coverage never scores names that have left the universe.
