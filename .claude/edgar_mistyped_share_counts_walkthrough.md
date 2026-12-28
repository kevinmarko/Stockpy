# Mistyped share counts: walkthrough

The 200x limit was measured on 481 filers: at 20x and 60x real events are caught too (CMG's 50-for-1 split,
BKNG's 25-for-1, reverse splits); at 200x only errors remain. "At least half of eight" keeps one bad
filing from rejecting the next good one, and lets a real change of that size through after a few filings.

Two independent reviews found that one bad cover page, carried forward over dates with no new one, could
outvote the good counts, and that a filer's first count had no upper bound. Fixed: equal counts in a row
count once, and more than a trillion shares is never accepted.
