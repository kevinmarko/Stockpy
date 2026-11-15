# Bump vulnerable dependencies: implementation plan

On 2026-11-15, `make local-ci`'s pip-audit step reported 82 known vulnerabilities in 8 packages installed
in the live `.venv`: anyio 4.14.1, filelock 3.29.7, gitpython 3.1.50, langgraph-sdk 0.4.5, mcp 1.28.1,
msgpack 1.2.1, pip 25.3 and pyjwt 2.13.0. Security and dependency fixes are allowed during the feature
freeze.

## Repo change (`requirements.txt`)
- `mcp<2.0.0` becomes `mcp>=1.30.0,<2.0.0`. The 2.x ceiling stays, because FastMCP is not migrated.
- Add a "security floors" block for transitive dependencies the requirements pull in: `anyio>=4.14.2`,
  `filelock>=4.2.1`, `msgpack>=1.2.3`, `pyjwt>=2.15.0`, `pip>=26.2`. Each is the lowest release that
  clears every reported advisory.
- No floor for gitpython or langgraph-sdk. Nothing in requirements depends on them: in the live venv
  they are leftovers of removed packages (streamlit; langgraph, alpaca-py also orphaned). The live-venv
  remedy is to uninstall them, not to pin them.

## Verification
A fresh worktree `.venv` built from the bumped `requirements.txt` (`uv venv --seed` +
`uv pip install -r`), then pip-audit on it and `make local-ci`.

## Not in this PR (operator's call)
Applying the bump to the live `/Users/kevinlee/Stockpy-live/.venv`, which the daemon runs from: run
`uv pip install -r requirements.txt`, uninstall the orphans, then restart the stack service
(`launchctl kickstart -k`).

## Documentation
None needed beyond the requirements comments; no rule or command changes.
