# Batch review 31 fixes: implementation plan

**Scope:** the review covered 13 runtime PRs: #1721 (re-read), #1723, #1725, #1726, #1728, #1729, #1727, #1735,
#1730, #1731, #1732, #1734 and #1733. It ran in session with seven Sonnet reviewers. Every finding was verified on
main. The table is in `docs/known_issues/batch_review_31_fixes_2026_12.md`.

**Already merged:** br001-br003 in #1736, because br001 would have turned the 2026-12-20 nightly red.

**This PR fixes:**
- **br006 and br007:** honest gate-lock and activity lines.
- **br010:** the metrics endpoint calls with `persist=False`.
- **br012:** Monte Carlo returns NaN for a non-positive start price.
- **br015, br016 and br017:** the GDELT replay and the retry wait respect the deadline, a deadline raise does not
  count toward the breaker, and the comment is corrected.
- **br020:** the cover date is capped at the filed date, a lookahead guard. Dated notes for L8 and L11.
- **br021:** L2 reads its share count once.
- **br024:** an L8 dated note supersedes a stale line.
- **br025:** the shadow guard uses the same estimate as the refetch.
- **br026:** PARTIAL label wording.

**Open (minor):** br004, br005, br008 and br018.

**No change needed:** the other 9.

**Behaviour:**
- **Paper trading:** no change.
- **Forecasts:** only invalid inputs become NaN.
- **Lab:** a lookahead guard for a source-data error.

**Gate:** targeted tests, plus `make local-ci ARGS="--profile quick"`.

**Deploy:** a pull.
- `api/metrics_api.py`, `data/sentiment_sources.py` and `forecasting_engine.py` are loaded by the daemon or the
  APIs, so they are live only after a restart, with the operator's OK.
- The lab and report modules are not.
