# Batch review 27 fixes: walkthrough

Review: Message Batches API, two lenses (defects, speed), one bundle per PR, batch
`msgbatch_01FajK3rNMERFfLr8EA6Xt6u`; worst case $6.90, actual $2.02. Findings in
`docs/known_issues/batch_review_27_fixes_2026_12.md`.

- **br001.** `fetch_companyfacts` folds a 404 and a timeout into `{}`; `get_cik` returns `None` both for an
  unknown ticker and for every ticker when the map can't load. The backfill now reads
  `fetch_companyfacts_status` (404 = `no_facts`) and `cik_map_loaded()` (a miss against a loaded map =
  `no_cik`). Proof: on main with only the helper added, the two new summary tests fail and the other 22 pass.
- **br002.** The transport branch of `_fmp_get` timed from the first send. `_request_started` now serves
  both branches. Test: a replay that also raises `ConnectionError` records 123.5 ms, not 423.5 ms.
- **br003/br005.** `estimate` now shares one probe connection. Test: three filled symbols with a Saturday
  start open as many connections as one symbol (main opens two more); a second test pins that no probe
  connection is opened without `need_ohlc`.
- **br004.** L11-L13 are added to both controls' `secondary_for`. A broad "doc mentions the control" test was
  tried and dropped: L1, L3 and L4 mention the equal-weight book only for guard B, and L4 rules the random
  control out. The kept test pins L11-L13 against both controls.
