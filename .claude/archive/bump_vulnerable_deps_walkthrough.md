# Bump vulnerable dependencies: walkthrough

`requirements.txt` only:
- `mcp>=1.30.0,<2.0.0` (was `mcp<2.0.0`).
- A commented "security floors" block: `anyio>=4.14.2`, `filelock>=4.2.1`, `msgpack>=1.2.3`,
  `pyjwt>=2.15.0`, `pip>=26.2`.

Fresh resolve (worktree `.venv`, `uv pip install -r requirements.txt`): anyio 4.14.2, filelock 4.2.10,
mcp 1.30.0, msgpack 1.2.4, pip 26.3, PyJWT 2.15.1. `uvx pip-audit` on it: "No known vulnerabilities
found".

gitpython and langgraph-sdk are not in this repo's dependency tree. In the live venv they come from
leftover packages (streamlit, langgraph), so they get no floor; the live-venv cleanup removes them.

The `make local-ci` table is in the PR.
