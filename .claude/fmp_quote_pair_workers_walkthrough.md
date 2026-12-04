# FMP quote pair workers: walkthrough

**Problem.** The daemon prices every open paper position through `FMPProvider._quotes_one_by_one`, one `/quote` per
symbol because `/batch-quote` is not in the plan. A round trip is ~0.42 s, but the shared FMP throttle only needs
0.25 s between request starts. Asking one at a time wasted ~0.17 s per symbol: about 16 s of the 39 s post phase for
92 positions.

**Fix.** Keep two requests in flight. Each still waits its turn at the one shared throttle, so FMP sees exactly the
same requests at the same maximum rate; the second request simply starts while the first is still on the wire. No
symbol is fetched twice: the existing per-symbol request sharing (`_quote_flights`) and the composite quote cache are
untouched.

**Ledger labels.** Pool threads have only plumbing on their stack, so the byte ledger would have labelled the calls
`concurrent.futures.thread:run` and the "who pulled this?" analysis would lose them. `fmp_usage.attributed_to` carries
the calling thread's label into the worker; it never overrides a real caller found on the stack.

**Proof.** The new tests fail on main (peak in flight 1; attribution falls back to the plumbing frame) and pass here.
Live measurement is the next cycle's post phase with the cycle-profile skill, and the ledger's `caller` column.
