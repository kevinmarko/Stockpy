# Batch review 31 fixes: walkthrough

**Result:** 28 findings. 2 are important, and both are fixed:
- **The nightly notifier never called `bootstrap()`.** The offline suite was red on main; this landed first as
  #1736.
- **The forecast-gate report printed "LOCKED"** with an admission date computed from zero history whenever every
  stats read failed.

**Other fixes (13 minor findings):**
- The read-only metrics forecast endpoint no longer writes Prophet models into the daemon's cache.
- An invalid Monte Carlo start price gives NaN.
- GDELT's reconnect and retry stop at the cycle deadline.
- A cover date after the filing date can no longer pull split data from after the filing (L2, L8, L11).
- L2 reads its share count once per name-day.
- Two dated study notes.
- The shadow guard and a label.

**Open:** 4 minor items. **No change needed:** 9, each with its reason in the doc.
