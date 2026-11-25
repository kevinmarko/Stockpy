# FMP quote validity (B7): task tracker

- [x] Branch `fmp-quote-validity` from origin/main
- [x] Re-read the FMP and composite quote code. #1410 already fixed P3; no production change left
- [x] Add `TestFMPQuoteValidityB7` (24 cases)
- [x] Run against the pre-#1410 code: 12 failed, 12 passed. Against main: 24 passed
- [x] Update the known-issues write-up and the README row
- [x] Run `tests/test_market_data.py` in full: 180 passed
- [x] Run the quick local-ci gate: all selected steps passed
- [x] Open a draft PR
