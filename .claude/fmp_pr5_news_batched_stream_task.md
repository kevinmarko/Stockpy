# FMP PR 5 task tracker: one merged news stream per batch of symbols

Plan: `.claude/fmp_pr5_news_batched_stream_implementation_plan.md`

- [x] Plan copied into `.claude/`
- [ ] A. `data/fmp_news_store.py`: shared rules/usable helper, shared multi-symbol write, `_parse_page` keeps `symbol`, `BatchRefresh`, `refresh_batch`
- [ ] B. `signals/news_catalyst.py`: `_prefetch_company_headlines` called once per cycle before `_fetch_symbol_inputs_all`
- [ ] C. Settings: `FMP_NEWS_BATCH_SYMBOLS`, `FMP_NEWS_BATCH_PAGE_LIMIT` in `settings.py`, `shared/env_io.py::ALLOWED_KEYS`, `pilots/settings_domains.py` (plus the four PR 3 keys)
- [ ] D. Ledger: comma-joined `symbols` recorded as `FIRST+N` (bounded)
- [ ] Tests: `tests/test_fmp_pr5_news_batched_stream.py` (12 groups)
- [ ] Existing news store / catalyst / settings tests pass unchanged
- [ ] Docs: `docs/FMP_INTEGRATION.md` section 17, module docstring step 0, `docs/architecture/data-layer.md`, `docs/architecture/testing.md`, walkthrough
- [ ] Targeted tests green; `python scripts/local_ci.py --profile quick` green
- [ ] Commits (plan, code, tests, docs) and push
