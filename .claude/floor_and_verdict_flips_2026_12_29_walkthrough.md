# Walkthrough

The measurements ran offline in a scratch folder on the live Mac, from the frozen package of the 2026-12-28 full run.
Each cause was isolated by changing one input or one code change at a time. The code causes were checked in git history:
the "Consumer Defensive" label is in #1816 and gross margin in the quality score is in #1818. The numbers in the fix-log
entry come from those runs and were not re-run in the cloud container, which has no FMP data.

Open: the older `paper_rules_family` PBO of 0.533 was not reproduced, and neither set of SEC rows was checked against
the filings.
