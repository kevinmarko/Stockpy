# es-toolkit and hono dependency alerts (2026-12-23)

Two open Dependabot alerts that have patched versions:

| Alert | Package | Severity | Where | Fix |
|---|---|---|---|---|
| 167 | es-toolkit | high | `webapp/`, runtime, via recharts | 1.50.0 to 1.54.0, inside recharts' `^1.39.3` |
| 168 | hono | low | `mcp_widgets/build/`, development, a peer dependency | 4.13.19 to 4.13.26 (the first patched version) |

Lockfile-only: no `package.json` changes. The third open alert (pillow) has no patched version and is left.

Checks: rebuild `mcp_widgets`, browser pass over the chart screens, full `local_ci.py` (dependency change).

Documentation: none needs a change (no rule, command or behaviour changes).
