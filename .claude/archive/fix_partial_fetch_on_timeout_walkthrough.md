# Walkthrough: keep finished symbols when a data fetch times out

**Incident.** On 2026-11-16 at 13:29 ET, both the fundamentals and the technical fetch timed
out at 180 s. The fundamentals log shows 12 of 37 symbols had finished. Both batches were
discarded and the cycle fell back to `MockDataEngine`. The synthetic gate correctly blocked
every write. The 14:29 cycle ran normally in 3.5 minutes.

**Mechanism.** `asyncio.wait_for(asyncio.to_thread(batch))` loses the batch's return value
on a timeout. The fetchers now also write each finished symbol to a `PartialResults` sink,
and `_salvage_partial` reads a snapshot of it when the timeout fires.

**Safety.**
- The flag defaults off, so flag-off behavior is identical and no sink is passed.
- Technical bars need 80% coverage. Below that, the synthetic fallback runs as before.
- A non-timeout exception never salvages.
- Engines without a `sink` parameter, such as `MockDataEngine`, are called exactly as
  before.
- The abandoned worker thread may keep writing to the sink, but only after the snapshot has
  been taken, so those writes are ignored.

**Operator action.** Turn the fix on with `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT=true` in the
runtime flags store or `.env`. Daemon restart behavior follows the flags-store refresh rules.
