# L2 and L8 data fixes: walkthrough (2026-12-22)

## Why both studies were stuck (no returns were computed to find this)
- **L8** refused to freeze: its point-in-time check compared the SEC filing's share count with FMP's
  historical market value. FMP's history looks rewritten by later spin-offs (inferred from the ratios for
  HPQ and EBAY, not proven), so the check measured FMP, not the filings.
- **L2** could not clear its 80% coverage floor in 2017 and 2018: large filers that tag only
  `StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest`, and names with no sector label.

## What changed
- `validation/lab_value.py`: the share count is checked against an average share count **in the same
  filing** (factor 1.25). A filing with no average fails closed. An average mis-scaled by 10^3 or 10^6 is
  excused only when the count matches the filer's own earlier directly checked counts. The excuse reads
  only earlier filings.
- `validation/lab_ml_ranker.py`: book equity takes the second label (less the minority share for the same
  period) when the first is missing or older; the same share check applies.
- `scripts/`: no L8 market-value fetch; new facts cache names (`l8_facts_v2`, `l2_facts_v2`) so an old
  trimmed cache without averages can never be read; L2 reads a sector supplement the shared map overrides.

## Why the check works without FMP
Both numbers come from one document, so nothing that happened later (a split, a spin-off, a vendor
restatement) can move one without the other. A count that covers one of two share classes is about half
the company-wide average; a count in thousands is 1000 times off. Both show up as a ratio far from 1.

## What it costs
Some real names are dropped: filings that report no average (more common in 2010 and 2011), and young
filers whose average is mis-scaled and who have no earlier filing to vouch for the count.

## Coverage on real data (operator's Mac, 2026-12-22, no returns computed)
Both coverage-only passes exited 0.
- **L2:** both 80% floors met in every year from 2017 (lowest: 2017 book-to-market, 80.1%), so the walk-forward
  returns to the registered 2017 start. 747 of 748 names have a sector (246 from the new supplement).
- **L8:** share-check mismatch rate is under 5% in every year from 2010. The one flag is 2010's no-check rate,
  17.4% against a limit of 10% (2011: 8.2%, later about 1.5%), so the verdict is `bring_to_operator`: the freeze
  is held until the operator runs `lab_scheduler.py --release-pit-coverage l8`.
