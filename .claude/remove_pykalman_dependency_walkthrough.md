# Remove the pykalman dependency: walkthrough

`requirements.txt` no longer lists `pykalman==0.11.2`. Since PR 1818, `pairs/kalman_hedge.py` runs its own
recursive filter, so nothing in the repo used the package.

## What was checked

- **No importer.** `git grep -i pykalman` over every tracked file (Python, scripts, setup files,
  `requirements-optional.txt`, `legacy/`) found only the requirements line and one sentence in
  `docs/architecture/validation-and-signals.md` that already says it is no longer used. No archived file
  names it, so `legacy/README.md` needs no note.
- **What leaves with it.** Resolving `requirements.txt` before and after (`uv pip compile`, Python 3.12)
  differs by exactly two packages: `pykalman==0.11.2` and `scikit-base==0.13.2`. scikit-base came in only
  through pykalman and was never listed here, so there is no second line to remove. No other version moved.
- **pykalman's other dependencies** (numpy, scipy, packaging) stay: other packages need them.

## Verification

- Fresh virtual environment from the new file: `uv pip check` clean, neither package importable.
- Pairs tests in that environment: 70 passed.
- The full `make local-ci` table is in the PR.

An existing `.venv` keeps the two unused packages until it is rebuilt (`./setup.sh --clean`); they do no harm.
