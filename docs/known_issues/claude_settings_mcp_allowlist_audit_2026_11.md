# `.claude/settings.json` MCP allowlist entries that look stale (2026-11 audit)

**Status:** Audited 2026-11-25. Nothing was removed. Six read-only Robinhood entries were added.

JSON has no comments, so this note records why each entry that matches no MCP config in the repo
(there is no `.mcp.json`) is kept. Removing an allow entry only brings back a permission prompt.
Adding one widens access, so only read-only `get_*`/`list_*` tools are ever added here.
`tests/test_claude_hook_guards.py::test_allowlist_has_no_order_power_tools` checks that no
`place_`/`cancel_`/`exercise_`/`decline_`/`review_` tool and no wildcard is ever allowlisted.

| Entries | What they are | Decision |
|---|---|---|
| `mcp__6923c6a7-e67c-40a1-ab2f-53bf08c55489__*` (7 tools) | The claude.ai **custom connector** for the same InvestYo MCP server (`investyo_mcp_server.py`, reached over `mcp_remote_adapter.py` + the `mcp_oauth_*.py` OAuth 2.1 server; see `docs/architecture/observability-and-apis.md`). Claude names a custom connector's tools by its connector UUID. The entries list exactly the same 7 tools as `mcp__investyo-platform__*`, and each tool exists in `investyo_mcp_server.py`. The UUID itself appears nowhere else in the repo, because it is per-account. | **Keep.** `test_investyo_connector_uuid_entries_mirror_investyo_platform` checks that it never lists more than `investyo-platform`. Remove it only once that connector is confirmed gone from the operator's account. |
| `mcp__Claude_Browser__*` (9 tools: `navigate`, `read_page`, `get_page_text`, `find`, `tabs_context`, `tabs_select`, `read_console_messages`, `read_network_requests`, `preview_list`) | The Claude desktop app's built-in browser. `/verify-webapp` (`.claude/commands/verify-webapp.md` step 3, "use the browser tool to open the affected screen ... read the console") and CLAUDE.md's "`npm run dev` + browser check" rule depend on it. These are navigation and read tools. Nothing that types, clicks or runs JavaScript is allowlisted. | **Keep.** |
| `mcp__robinhood-trading__{get_equity_positions,get_portfolio,get_scans}` | A documented way to connect the Robinhood MCP (`claude mcp add robinhood-trading ...`). It is one of the three spellings the `rh-*` agents and the order guard support (`tests/test_rh_agent_tool_allowlists.py::RH_SERVERS`, `tests/test_agentic_order_guard.py`). `agentic_agents_blocked_claude_ai_robinhood_tool_names_2026_11.md` says that server is registered only for an old Desktop project on the operator's Mac. That makes it unused on that machine today, not unsupported. | **Keep.** |
| **added:** `mcp__Robinhood__…` and `mcp__claude_ai_Robinhood__…` for the same 3 read tools | The other two spellings: a server registered as `Robinhood`, and the claude.ai connector as the headless CLI names it (the one this Mac actually uses). Before this change, the same read call prompted or not depending on how Robinhood was connected. | **Added.** Read-only only. `test_robinhood_read_entries_identical_under_every_server_spelling` pins the same set under all three spellings, the rule the agents follow. |

Not changed: the InvestYo tools are not added under `mcp__claude_ai_investyo__` (the agents' third
investyo spelling). That would widen the allowlist (for example `query_investyo_db`) beyond what
this audit was asked to check. Add it only if prompts under that spelling show up in practice.
