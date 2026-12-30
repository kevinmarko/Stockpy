# Paper fills, the Robinhood order guard and two evidence checks (December 30, 2026 code review)

Found by reading and by small scripts on the real functions. The review sandbox had no SQLAlchemy,
so the store fix was run against a small stand-in session on real SQLite, not the real one: run the
listed tests on the project's own environment before merging.

## 1. Two paper fills at the same moment could lose one trade's cash (`data/paper_account_store.py`)

**Cause.** The fill paths read the account row with `.with_for_update()` and called that "the account
lock". SQLite has no row locks, so SQLAlchemy drops it, and the driver opens a transaction only at the
first write. A Quick Trade (the Pilots API runs inside the daemon) and a pipeline fill could both read
cash 100,000; each then wrote its own fixed new balance and the second replaced the first. Both orders
were booked, and cash stayed wrong for good. Usually the window is milliseconds; it grows to seconds
while another job holds the database's write lock. A position bought twice at once lost shares the same way.

**Fix.** `PaperAccountStore._lock_account` runs a no-op `UPDATE paper_account SET id = id WHERE id = 1`
before it reads the row. That first write takes SQLite's write lock (a row lock on Postgres), so the next
writer waits and then reads the new balance. Every method that moves cash or a position starts with it.
Reads are unchanged: an engine-wide `BEGIN IMMEDIATE` was rejected because every read through a writable
store would then wait for the write lock.

**Not repaired.** A balance already wrong stays wrong: the ledger holds no record that proves which write
was lost.

Tests: `tests/test_paper_account_store_concurrent_fills.py`.
