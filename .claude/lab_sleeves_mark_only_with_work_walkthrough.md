# Lab step mark-only-with-work: walkthrough

- `execution/lab_sleeves.py`: the lab broker's position/account reads (which mark every open lab position at a live quote) moved after the per-sleeve loop. An empty work list returns early with reason "no lab sleeve has a plan or order this cycle (positions not marked)", still sending the targets-missing push and writing the status file (the shared `_finish` helper). A non-empty list marks once through `get_account_and_positions`. Stats and income reads moved with it.
- `execution/fmp_paper_broker.py`: new `get_account_and_positions` delegating to the store's single read and mark.
- `tests/test_lab_sleeves.py`: `FakeLabBroker` gained mark/quote call counters and a combined read (like the real broker); 5 new tests. Existing fakes needed no change because they still work through the same two reads. The 4 tests asserting zero marks and exactly one mark fail on origin/main's `lab_sleeves.py`.
- Behavior for a sleeve with work is unchanged: same quotes, plans, orders, deadline handling, cash, stats, income.
