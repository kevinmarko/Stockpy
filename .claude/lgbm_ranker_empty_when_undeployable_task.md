# lgbm_ranker empty when undeployable (sweep P7) — task tracker
- [x] Branch from origin/main @ 618d41db; read lgbm_ranker + every lgbm_scores consumer
- [x] Baseline fixture sha256 on main
- [x] Tests written, shown failing on main (6/7)
- [x] Fix: no-measurement branches leave {}; predict keeps finite ranks only
- [x] Update the two tests pinning the 0.5 placeholder; forecast_backfill comment
- [x] Fixture sha256 == main
- [x] Docs: signals/lgbm_ranker.md, known issue + README row, findings P7
- [x] Targeted tests (880 passed) + local_ci quick (all 7 steps PASS on d043a1f4)
- [x] Draft PR
