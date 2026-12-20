# Lab minor speed items: walkthrough

**br018: L11 re-parsed every share point twice per name per quarter.**
- A per-pass memo now keys each result on the latest share filing known at `as_of`.
- The memo can't change an answer: two dates with the same latest-known filing see exactly the same points.
- In the test pass, 172 reads became 32 parses.

**br023: the L7 target build re-read and rewrote the tens-of-MB rows store right after the estimates snapshot.**
- The snapshot had already resolved those rows, a superset of the target build's members.
- Rows now stay in memory for the pass, so there is one read per pass and no second write.

**br024: a failed store write was only a log WARNING.**
- It is now an event, so it shows up in the pass output.
- Without the fix, the next night's savings would vanish silently.
