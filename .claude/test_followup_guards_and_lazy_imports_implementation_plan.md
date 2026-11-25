# Test-infrastructure follow-up: root network guard, lazy imports, HMM guards (implementation plan, 2026-11-25)

Approved plan: scope, deferrals and verification as in the session plan; summary here so it ships with the PR.
Four work packages on one branch, one commit each (revertable independently):
1. Root offline network guard (conftest.py hooks + tests/_offline_network_guard.py + pin test; 28 per-module opt-ins removed).
2. Lazy S&P 500 roster in scripts/refresh_validations.py (named universe callables, cached per scrape callable, honest fallback note).
3. Lazy `vectorbt` / `yfinance` / `MinMaxScaler` imports (+ tests/test_lazy_heavy_imports.py).
4. HMM lookahead guards (input-side recorder test, positive control, all-column comparisons).
Deliberately NOT done: Prophet / statsmodels / pandas_ta lazy imports (tests patch PROPHET_AVAILABLE at ~20 sites, arch pulls
statsmodels in anyway, lazy ImportError inside `except Exception` would become a silent NaN forecast); assertion-rewrite cache
pre-warm (a serial pre-step is a net loss, the parallel form needs pytest private APIs; ~3% on a fresh worktree); raw socket
blocking (changes ProxyError to ConnectionRefusedError under HTTPS_PROXY).
Documentation step: CLAUDE.md + AGENTS.md (Test isolation: root network guard), docs/architecture/testing.md,
docs/architecture/webapp-and-gui.md (lazy universe), docs/known_issues/offline_suite_hidden_network_2026_11.md (+ README row).
Verification: per-package targeted tests + isolation guards, mutation proofs in scratch copies, full offline suite, make local-ci subset.
