# Cycle-audit fixes (2026-11-21) — task tracker

- [x] Diagnose #1 HMM saturation on the operator's machine (sidecar + macro_history) — correct reading
- [x] Independent review of #1 — no defect; no T/k/threshold change recommended
- [x] Diagnose #2 meta-labeler load failure — lexical glob picks per-horizon pickle
- [x] Diagnose #3 FMP ET — vendor gap in every variant; no code change
- [x] Diagnose #4 timer reset — first wait not anchored to last run
- [x] Fix #2 + tests (8) + mutation check + docs
- [x] Fix #4 + tests (28) + mutation check + docs
- [x] Merge both onto `callingallships/kind-ptolemy-amk4tp` (known_issues README conflict: kept both rows)
- [ ] `scripts/local_ci.py --profile pr`
- [ ] Draft PR, merge, fast-forward the operator's checkout, restart the daemon
- [ ] Operator items (not code): approve the Robinhood login prompt; drop `reddit` from `SENTIMENT_SOURCES` in `.env`; run a discovery scan; decide `SNEQR_LIVE_QUALITY_FACTS_ENABLED`; optionally delete the stale `meta_<id>_<N>d.pkl` files
