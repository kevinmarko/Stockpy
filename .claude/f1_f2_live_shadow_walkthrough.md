# F1/F2 live shadows and replay repairs: walkthrough

## What the audits found
- F2's centred bootstrap p collapsed to its minimum when both bands covered
  just over 90%: D is a difference of absolute gaps, so centred draws cannot
  reach the observed value. In simulation it recommended ACI in up to about a
  quarter of histories where ACI was no better. Now p = P(D* <= 0).
- F1's month-old GJR baseline loses to a fresh GJR fit at p < 0.002 on
  synthetic data, so a candidate could win on staleness alone. Now refitted at
  every origin. The January run takes about six hours on one core.
- F1 and F2 could have been read on different stock lists, and a run whose
  every fit failed would have been frozen.
- No lookahead: 210 comparisons on truncated data were identical.

## Things that are easy to get wrong
- A bar-store refetch by a job pinned to a past date used to delete newer bars;
  it now refetches through what the store already answers.
- Nothing else keeps the whole lab universe's bars fresh nightly, so F1 tops
  them up itself on its origin nights.
- F1's blend needs about 50 earlier fits a name; `fit_cache` shares them with
  the previous origin's recheck.
- The recomputed forecast is a data-revision check, not a result.

## Checking it
`python scripts/lab_report.py --study f1` (or `f2`) after the first January
passes. "nothing recorded yet" is right until then.
