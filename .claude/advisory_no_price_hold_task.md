# Advisory no-price HOLD: tasks

- [x] Tests written first; 10 new cases fail on the old code, and 2 are guards that already passed
- [x] `engine/advisory.py`: quote must be finite and positive, no NaN bar-close fallback, NaN-proof guard
- [x] 40-stock simulation, old against new
- [x] Two independent reviews, every finding resolved
- [x] Docs: known issue, index, architecture, testing
- [ ] Full offline suite and quick gate (results in the PR)
- [ ] Merge (operator), then restart the stack on the Mac
