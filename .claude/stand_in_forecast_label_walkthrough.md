# Stand-in forecast label: walkthrough

- `engine/advisory.py::_stand_in_forecast_text` holds the new sentence; `_build_rationale` uses it only for
  `forecast_is_fallback is True`.
- `investyo_mcp_server.py::_forecast_display` is the one formatter for both MCP tools. It reads
  `key_indicators["forecast_is_fallback"]`, so no new key was added.
- Verification so far ran in a cloud container without the project's libraries (scipy, statsmodels, arch,
  mcp 1.x and others were replaced by stand-ins, and `conftest.py` was not loaded). The new tests pass
  there. The other tests in the same files fail identically with and without this change. That is not the
  repo's gate: the Mac run is still open.
