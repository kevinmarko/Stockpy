# Advisory quotes buy-side: walkthrough

**What a "live-quote set" is.**
- Each hourly cycle the advisory step prices every universe symbol.
- A live FMP `/quote` is one HTTP call per symbol; this plan has no batch quote.
- #1615 made symbols outside a "might trade" set use their stored bar close instead.
- That set was held ∪ pipeline non-HOLD ∪ advisory non-HOLD last cycle ∪ queue.

**What went wrong.** "Non-HOLD" included sell-side labels. On 2026-12-01 the pipeline rated 129 of 235 symbols RISK REDUCE (a weak tape), and 109 of them were unheld. So the set still held 213 symbols.

**Why dropping them is safe.** A SELL needs a position:
- `queue_builder.build_execution_queue` builds SELL intents only for held symbols (main or Agentic);
- `BrokerExecutionStep` closes only open `main_pipeline` paper positions;
- held symbols (Robinhood snapshot, Agentic holdings file, open paper positions) are always in the set.

An unheld sell-side rec still appears on the dashboard, labelled `price_source="bar_close"` with its bar date. That is honest labelling, not a fabricated price.

**The br15-001 interaction.** br15-001 re-prices a first-time actionable rec that was bar-priced. Without a matching change, that path would have re-quoted every unheld SELL and undone the saving. It now skips sell-side recs on symbols neither snapshot holds.

**Fail-wide default.** `is_buy_side` lists the sell-side labels and treats anything else non-HOLD as buy-side. So a label added later keeps its live quote rather than silently losing it.

**Tests** (`tests/test_advisory_quotes_candidates_only.py::TestBuySideOnly`):
- The two step-level tests fail on main eaca7877 and pass here.
- The composition test's pinned set dropped the unheld RISK REDUCE name on purpose.
