"""
tests/test_investyo_mcp_server.py
====================================
Unit tests for ``investyo_mcp_server.py`` — the InvestYo platform's own
FastMCP server (distinct from the GitHub MCP integration), exposing ~28
tools, 3 resources, and 1 prompt template over the platform's engines,
database, and file-based state for a remote MCP client (see
``mcp_remote_adapter.py``, tested separately, for the stdio-proxy that
connects to this server over SSH). This file had zero test coverage of
any kind before this suite (flagged in the 2026-07-14 test-coverage
re-audit's Phase 5 roadmap).

Every ``@mcp.tool()``/``@mcp.resource()``/``@mcp.prompt()`` decorator in
the installed ``mcp`` SDK version returns the original function
unmodified (verified by direct inspection), so every tool is called here
as a plain Python function — no MCP transport/protocol layer is involved.

Three genuine bugs were found and fixed while reading this file to write
these tests (not speculative — verified by direct execution before the
fix):
  1. ``configure_alerts``/``send_test_alert`` imported from
     ``alerting.notifier``, which does not exist — ``alerting`` is a
     plain module (``alerting.py``), not a package, so it has no
     ``notifier`` submodule. Both tools always raised
     ``ModuleNotFoundError`` (caught by their own try/except, so they
     silently returned a "failed" string on every call rather than ever
     working). Fixed to import from ``alerting_mcp.notifier`` — the
     actual sibling module with the matching
     ``get_alert_config``/``save_alert_config``/``send`` API (see
     ``tests/test_alerting_mcp_notifier.py``).
  2. ``plot_equity_curve``/``plot_portfolio_equity`` wrote PNG artifacts
     to a hardcoded, machine-specific absolute path
     (``/Users/kevinlee/.gemini/antigravity/brain/<uuid>``) left over
     from the retired Antigravity IDE (see CLAUDE.md: "Antigravity IDE is
     retired"). On any other machine this would fail outright or write
     to a nonsensical location. Fixed to use
     ``settings.OUTPUT_DIR / "artifacts"``, matching this codebase's
     established output-directory convention.
     ``TestArtifactDirectoryRegression`` in this file pins the fix.
  3. ``get_execution_queue`` read a schema
     (``orders``/``shares``/``price``/``gate_reason``) the queue builder
     has NEVER emitted — ``execution.queue_builder.build_execution_queue``
     writes ``intents``/``qty``/``target_notional``/``gate_reasons`` (a
     list). ``queue.get("orders", [queue])`` silently fell through to
     iterating the payload DICT itself as one fake order, rendering a row
     of literal ``"?"``s for every real queue this tool was ever asked
     about. It also hardcoded the relative path
     ``"output/execution_queue.json"`` instead of ``settings.OUTPUT_DIR``
     (cwd-dependent). Fixed to read the real schema and the correct path;
     ``gui/robinhood_execution_panel.py::read_execution_queue`` (which
     already read this correctly) is the reference this fix matches, and
     ``TestGetExecutionQueue::test_parity_with_gui_reader_on_the_same_payload``
     pins agreement between the two readers on a real builder payload.
  4. ``get_signal_breakdown``/``generate_daily_signals`` queried
     ``DailySignals`` with a lowercase ``symbol``/``date`` schema (plus,
     for ``generate_daily_signals``, ``composite_score``/``action``/
     ``conviction`` columns) that never existed under any casing --
     ``database_setup.py`` builds the table from ``id``/``timestamp`` plus
     ``config.COLUMN_SCHEMA``'s real keys (``Symbol``, ``Score``,
     ``Action Signal``, ``Advisory_Conviction``). Every call failed
     identically with ``no such column: date`` regardless of ticker. The
     tests below previously hand-built a fixture table matching the
     buggy query instead of the real schema, which is exactly how this
     shipped undetected; fixed to build the table via the real
     ``database_setup.initialize_database`` so a future schema drift
     can't hide the same way. Fixed to ``WHERE "Symbol" = ? ORDER BY
     timestamp DESC`` and ``WHERE DATE(timestamp) = ? ORDER BY "Score"
     DESC`` respectively (``DATE(timestamp)`` groups a cycle's rows by
     calendar day since there is no dedicated trading-day column).

Testing approach
-----------------
Every dependency this module reaches (``TransactionsStore``,
``HistoricalStore``, ``alerting_mcp.notifier``, ``prompt_registry``,
``simulation_engine``, ``data.market_data`` (``get_provider()`` --
``get_ticker_context``, ``run_backtest``, ``plot_equity_curve``,
``plot_portfolio_equity``, ``get_portfolio_summary`` all route through the
platform's own ``CompositeProvider`` instead of a direct yfinance call as
of 2026-08; see that module's own docstring), ``subprocess.run``) is
imported LOCALLY inside each tool's function body (not at module top), so
mocks are applied at the dependency's OWN module path (e.g.
``monkeypatch.setattr(transactions_store, "TransactionsStore", ...)`` or
``monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)``),
not on ``investyo_mcp_server``'s namespace. File-based tools
(``update_watch_rules``, ``update_universe_tickers``,
``get_universe_status``, ``read_platform_logs``) use
``monkeypatch.chdir(tmp_path)`` to isolate from the real repo's
``.env``/``watch_rules.yaml``/log files. Any tool that reaches
``_db_query``/``get_database_schema`` (the sqlite fast path resolves via
``db_config.resolve_database_url()``, anchored at ``settings.LOCAL_DATA_ROOT``
-- NOT the process cwd) additionally needs ``_route_default_db_to_tmp_path``
(defined below) to isolate it from the real, live platform database; see
that helper's docstring for why ``chdir`` alone is no longer sufficient.

Coverage
--------
* Resources: ``get_read_only_entry``, ``get_database_schema`` (missing
  DB / real schema / query error), ``get_ticker_context`` (empty
  history / happy path / exception).
* Prompt + ``list_registry_prompts``: registry wiring.
* ``query_investyo_db``: the SELECT-only guard (case-insensitive,
  leading-whitespace-tolerant, rejects INSERT/DROP/UPDATE), missing DB,
  0-row result, formatted multi-row result, malformed-SQL exception path.
* ``execute_paper_trade``: open long/short, close (found/not-found),
  invalid side, ``TransactionsStore`` exception degradation.
* ``update_watch_rules`` / ``update_universe_tickers``: add/update/remove,
  missing file, invalid action, malformed ``DEFAULT_TICKERS`` JSON
  fallback to comma-split.
* ``get_portfolio_summary``: long/short P&L math for open (unrealized,
  priced via a mocked ``data.market_data.get_provider()``) and closed
  (realized) positions, win-rate calculation, empty-portfolio degradation,
  per-symbol quote-failure degradation to "N/A".
* ``read_platform_logs`` / ``get_universe_status``: DB-present and
  file-present branches, all-absent degradation.
* Subprocess-wrapping tools that REMAIN subprocess-based
  (``run_platform_tests``, ``trigger_edgar_backfill``,
  ``run_validation_harness``, ``compare_strategies``,
  ``trigger_model_retraining``): success /
  ``CalledProcessError`` / ``FileNotFoundError`` / ``TimeoutExpired``
  paths plus the exact constructed ``argv`` via a mocked
  ``subprocess.run`` that records its call args. The FIXED argv
  contracts are asserted here: ``run_validation_harness`` /
  ``compare_strategies`` use ``--strategies`` (plural) + ``--json`` (not
  ``--strategy`` / ``--json-output``); ``run_validation_harness`` OMITS
  ``--strategies`` for "default"/"all"/empty (validate all);
  ``trigger_edgar_backfill(tickers="all")`` RESOLVES the universe and
  ALWAYS passes ``--tickers``.
* ``generate_html_report`` (``TestGenerateHtmlReport``) is NOT
  subprocess-based any more (shrink step 5.4a): it triggers a full orchestrator
  daemon cycle via ``shared.daemon_client`` (attaching on a 409), polls
  ``get_run_status`` and only reports ``daily_report_dashboard.html`` as fresh
  when its mtime is >= the run's ``started_at``. Tested with patched
  ``trigger_run`` / ``get_run_status`` / clock / sleep (nothing really waits,
  no subprocess or network is touched).
* Tools that became IN-PROCESS (no longer shell to a nonexistent CLI):
  ``trigger_data_engine`` (→ ``HistoricalStore().get_bars``),
  ``trigger_forecasting`` (→ ``engine.advisory.evaluate`` reporting
  ``.forecast``), ``trigger_macro_engine`` (→ in-process ``MacroEngine``
  fed by a ``DataEngine``), and ``trigger_full_pipeline`` (Step 1
  in-process bars, Step 3 in-process macro; Step 2 EDGAR still
  subprocess but always with ``--tickers``). Mocked at the engine/store's
  OWN module path (imported locally inside each tool body).
* ``update_universe_tickers`` routes ``.env`` writes through
  ``shared.env_io.write_setting("DEFAULT_TICKERS", ...)`` — a guard test
  pins that an unrelated comment line SURVIVES the edit and the new
  ticker lands in the parsed ``DEFAULT_TICKERS``.
* ``get_universe_status`` counts the real ``trades`` table (not a
  nonexistent ``Transactions`` table) in its DB-metrics section.
* ``query_investyo_db`` accepts a read-only ``WITH ... SELECT`` CTE while
  still rejecting INSERT/UPDATE/DELETE/DROP (incl. a CTE-prefixed mutation).
* New read-only market-intelligence tools ``get_recommendation`` /
  ``get_regime_status`` /
  ``get_portfolio_coverage``: one happy-path each (markdown fields + a
  fenced ```json block) mocking the underlying engine, plus a dead-letter
  degradation path each.
* ``get_pit_coverage_report`` / ``run_pit_audit`` / ``run_lookahead_check``:
  mocked ``validation.pit_fundamentals`` wiring and output formatting.
* ``get_model_registry_status``: list-shaped and dict-shaped registries,
  staleness threshold, missing file.
* ``get_execution_queue``: missing file, empty (real) queue, a real
  builder-produced payload rendering correct columns, gate-reasons list
  joining, ``settings.OUTPUT_DIR`` (not cwd) resolution, and parity with
  ``shared.robinhood_execution_panel.read_execution_queue`` on the same file.
* ``get_trade_journal``: symbol filter, win-rate/P&L summary.
* ``configure_alerts`` / ``send_test_alert``: partial-update preserves
  existing config, event toggles, per-channel result rendering — also
  the regression proof that the ``alerting_mcp.notifier`` import fix
  above actually works (these would have raised ``ModuleNotFoundError``
  before the fix).
* ``TestArtifactDirectoryRegression``: ``plot_equity_curve`` writes its
  PNG under ``settings.OUTPUT_DIR / "artifacts"``, not the old
  hardcoded personal-machine path.
* No order-submission function names anywhere in this file (mirrors, for
  this specific file, the same guard
  ``tests/test_pipeline_smoke.py::TestNoOrderFunctions`` already applies
  repo-wide — this file is NOT in that guard's exclusion list, so it was
  already covered, but pinning it here documents the intent locally).
"""

from __future__ import annotations

import json
import os
import sys
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest
import yaml

import investyo_mcp_server as srv


def _capturing_run(captured, result):
    """subprocess.run replacement that records the argv into *captured*
    under the "cmd" key and returns *result* -- a plain closure, unlike a
    `captured.setdefault(...) or result` one-liner, whose `or` would
    short-circuit and return the (truthy, non-empty) argv list itself
    instead of *result*."""

    def _run(cmd, **kwargs):
        captured["cmd"] = cmd
        return result

    return _run


def _patch_advisory_inputs(monkeypatch, snapshot=None):
    """Defensively neutralize the network-touching input builders that an
    advisory/market read-only tool may construct BEFORE/AROUND the primary
    engine call the test actually mocks (e.g. a market-data provider or a
    Robinhood account snapshot). Patching is best-effort (``raising=False``)
    so it is a no-op if the tool never imports the symbol -- the test only
    depends on the primary engine mock, not on these."""
    try:
        import data.market_data as md_mod

        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: MagicMock(), raising=False)
        monkeypatch.setattr(md_mod, "reset_provider", lambda *a, **k: None, raising=False)
    except Exception:  # pragma: no cover - module always importable in this repo
        pass
    try:
        import data.robinhood_portfolio as rp_mod

        monkeypatch.setattr(
            rp_mod, "fetch_account_snapshot", lambda *a, **k: snapshot, raising=False
        )
    except Exception:  # pragma: no cover
        pass


def _route_default_db_to_tmp_path(monkeypatch, tmp_path, filename="quant_platform.db"):
    """Isolate every tool that ultimately reads through
    ``investyo_mcp_server._db_query``/``get_database_schema`` from the real,
    live platform database.

    Before the fix documented in ``investyo_mcp_server._resolve_sqlite_db_path``,
    the DEFAULT case (``DATABASE_URL`` unset) substituted a hardcoded,
    cwd-relative ``"quant_platform.db"`` literal instead of the file
    ``db_config.resolve_database_url()`` actually resolved to, so a plain
    ``monkeypatch.chdir(tmp_path)`` was sufficient isolation on its own.
    Post-fix, the default sqlite path is parsed from
    ``db_config.resolve_database_url()``'s real return value -- and
    ``db_config.DEFAULT_DB_FILE``/``DEFAULT_DATABASE_URL`` are frozen at
    ``db_config`` MODULE IMPORT time from ``settings.LOCAL_DATA_ROOT``, so
    monkeypatching ``settings.LOCAL_DATA_ROOT`` after import would not
    retroactively change them -- so ``chdir`` alone no longer isolates a
    test from the real, live ``settings.LOCAL_DATA_ROOT``-anchored database.
    This monkeypatches ``db_config.resolve_database_url`` itself instead,
    mirroring ``tests/test_forecast_tracker.py``'s
    ``TestDefaultDbPathResolvesThroughDbConfig`` pattern for the sibling
    incident this mirrors (see
    ``docs/known_issues/forecast_tracker_local_data_root_split.md``).
    """
    monkeypatch.setattr(
        "db_config.resolve_database_url",
        lambda: f"sqlite:///{tmp_path / filename}",
    )
    # The signal tools read OUTPUT_DIR/state_snapshot.json before the database.
    from settings import settings

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")


def _write_snapshot(tmp_path, signals, timestamp=None):
    """A state_snapshot.json with the keys main_orchestrator writes."""
    (tmp_path / "output").mkdir(exist_ok=True)
    (tmp_path / "output" / "state_snapshot.json").write_text(json.dumps({
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(), "signals": signals,
    }), encoding="utf-8")


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------


class TestGetReadOnlyEntry:
    def test_returns_locked_config_json(self):
        result = json.loads(srv.get_read_only_entry())
        assert result["entry_id"] == "historical_seed_001"
        assert result["permissions"] == "locked"


class TestGetDatabaseSchema:
    def test_missing_db_returns_error(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        assert "not found" in srv.get_database_schema()

    def test_real_schema_returned(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE Foo (id INTEGER PRIMARY KEY, name TEXT)")
        conn.commit()
        conn.close()

        result = srv.get_database_schema()

        assert "CREATE TABLE Foo" in result

    def test_empty_db_returns_placeholder(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        sqlite3.connect("quant_platform.db").close()

        assert srv.get_database_schema() == "Database is currently empty."

    def test_query_exception_degrades_to_error_string(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        sqlite3.connect("quant_platform.db").close()

        def _raise(*a, **k):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(sqlite3, "connect", _raise)

        assert "Database connection error" in srv.get_database_schema()


class TestGetTickerContext:
    def test_empty_history_returns_message(self, monkeypatch):
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = pd.DataFrame()
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "No pricing data" in srv.get_ticker_context("ZZZZ")

    def test_happy_path_renders_markdown(self, monkeypatch):
        import data.market_data as md_mod

        idx = pd.bdate_range("2026-01-01", periods=5)
        hist = pd.DataFrame(
            {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100},
            index=idx,
        )
        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = hist
        fake_provider.get_fundamentals.return_value = {
            "longName": "Test Corp", "sector": "Tech", "trailingPE": 10.0, "priceToBook": 2.0,
        }
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_ticker_context("AAPL")

        assert "Test Corp" in result
        assert "Tech" in result
        fake_provider.get_intraday_bars.assert_called_once_with("AAPL", lookback_days=10)
        fake_provider.get_fundamentals.assert_called_once_with("AAPL")

    def test_exception_degrades_to_error_string(self, monkeypatch):
        import data.market_data as md_mod

        def _raise(*a, **k):
            raise RuntimeError("network down")

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.side_effect = _raise
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "Error retrieving context" in srv.get_ticker_context("AAPL")

    def test_market_data_error_degrades_to_error_string(self, monkeypatch):
        # A MarketDataError from get_intraday_bars (the "unrecoverable
        # provider failure" case) is a real exception, not an empty
        # result -- it must land in the same "Error retrieving context"
        # branch as any other exception, not "No pricing data found".
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.side_effect = md_mod.MarketDataError("all providers failed")
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "Error retrieving context" in srv.get_ticker_context("AAPL")


# ---------------------------------------------------------------------------
# Prompt + list_registry_prompts
# ---------------------------------------------------------------------------


class TestPromptRegistryWiring:
    def test_investyo_registry_prompt_uses_registry_get(self, monkeypatch):
        import prompt_registry

        fake_registry = MagicMock()
        fake_registry.get.return_value = "THE PROMPT BODY"
        monkeypatch.setattr(prompt_registry, "get_registry", lambda: fake_registry)

        result = srv.investyo_registry_prompt("gravity_system")

        fake_registry.get.assert_called_once_with("gravity_system")
        assert "THE PROMPT BODY" in result

    def test_list_registry_prompts(self, monkeypatch):
        import prompt_registry.cache as cache_mod

        monkeypatch.setattr(cache_mod, "list_baseline_ids", lambda: ["a", "b"])

        result = srv.list_registry_prompts()

        assert "- a" in result
        assert "- b" in result


# ---------------------------------------------------------------------------
# Documentation library resource/tool (investyo://docs/index, get_doc) —
# see docs/handovers/mcp_server_split_brain.md for the staleness-signaling
# commit-header rationale.
# ---------------------------------------------------------------------------


class _FakeCompletedProcess:
    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


class TestRepoCommitInfo:
    def test_real_git_checkout_returns_sha_and_date(self):
        # This test file itself lives inside a real git checkout, so the
        # unmocked function should resolve to something other than "unknown".
        result = srv._repo_commit_info()
        assert result != "unknown (not a git checkout, or git unavailable)"
        assert "(" in result and ")" in result

    def test_git_failure_degrades_to_unknown_string(self, monkeypatch):
        monkeypatch.setattr(
            srv.subprocess, "run", lambda *a, **k: _FakeCompletedProcess(returncode=1)
        )
        assert srv._repo_commit_info() == "unknown (not a git checkout, or git unavailable)"

    def test_git_raising_degrades_to_unknown_string(self, monkeypatch):
        def _raise(*a, **k):
            raise FileNotFoundError("git not installed")

        monkeypatch.setattr(srv.subprocess, "run", _raise)
        assert srv._repo_commit_info() == "unknown (not a git checkout, or git unavailable)"


class TestResolveDocPath:
    def test_resolves_top_level_doc(self):
        resolved = srv._resolve_doc_path("docs/RUNBOOK.md")
        assert resolved is not None
        assert resolved.endswith(os.path.join("docs", "RUNBOOK.md"))

    def test_resolves_nested_doc(self):
        resolved = srv._resolve_doc_path("docs/signals/macro_regime.md")
        assert resolved is not None
        assert resolved.endswith(os.path.join("docs", "signals", "macro_regime.md"))

    def test_resolves_claude_md(self):
        resolved = srv._resolve_doc_path("CLAUDE.md")
        assert resolved is not None
        assert resolved.endswith("CLAUDE.md")

    def test_resolves_agents_md(self):
        resolved = srv._resolve_doc_path("AGENTS.md")
        assert resolved is not None
        assert resolved.endswith("AGENTS.md")

    def test_rejects_parent_traversal(self):
        assert srv._resolve_doc_path("docs/../../../etc/passwd") is None

    def test_rejects_absolute_path(self):
        assert srv._resolve_doc_path("/etc/passwd") is None

    def test_rejects_home_relative_path(self):
        assert srv._resolve_doc_path("~/.ssh/id_rsa") is None

    def test_rejects_path_outside_allowed_roots(self):
        # A real, existing repo file -- but not under docs/ or the two root
        # instruction files, so it must still be refused.
        assert srv._resolve_doc_path("settings.py") is None

    def test_rejects_nonexistent_doc(self):
        assert srv._resolve_doc_path("docs/DOES_NOT_EXIST.md") is None

    def test_rejects_empty_path(self):
        assert srv._resolve_doc_path("") is None

    def test_rejects_null_byte(self):
        assert srv._resolve_doc_path("docs/RUNBOOK.md\x00.py") is None

    def test_docs_directory_itself_is_not_a_file_and_is_rejected(self):
        # docs/ (or docs/signals/) is a real directory under the allowed
        # root, but this resolver must only ever return a FILE.
        assert srv._resolve_doc_path("docs") is None
        assert srv._resolve_doc_path("docs/signals") is None


class TestGetDocsIndex:
    def test_returns_commit_header_and_readme_content(self, monkeypatch):
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")

        result = srv.get_docs_index()

        assert result.startswith("> Served from commit abc1234 (2026-01-01T00:00:00Z)")
        assert "Documentation Library" in result

    def test_missing_index_degrades_to_honest_error(self, monkeypatch):
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")
        monkeypatch.setattr(srv, "_resolve_doc_path", lambda p: None)

        result = srv.get_docs_index()

        assert "Error" in result
        assert "docs/README.md not found" in result


class TestGetDoc:
    def test_valid_top_level_path(self, monkeypatch):
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")

        result = srv.get_doc("docs/RUNBOOK.md")

        assert result.startswith("> Served from commit abc1234")
        assert "Runbook" in result

    def test_valid_nested_path(self, monkeypatch):
        # Proves the tool-not-resource-template design choice: FastMCP
        # resource templates can't match a `/` in a path segment, so this
        # nested lookup must go through the plain-string tool argument.
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")

        result = srv.get_doc("docs/signals/macro_regime.md")

        assert "macro_regime" in result.lower()

    def test_valid_claude_md(self, monkeypatch):
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")

        result = srv.get_doc("CLAUDE.md")

        assert "# CLAUDE.md" in result

    def test_invalid_path_returns_honest_error_not_raise(self, monkeypatch):
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")

        result = srv.get_doc("../../../etc/passwd")

        assert "Error" in result
        assert "outside the allowed" in result

    def test_nonexistent_doc_returns_honest_error(self, monkeypatch):
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")

        result = srv.get_doc("docs/DOES_NOT_EXIST.md")

        assert "Error" in result

    def test_read_failure_degrades_to_honest_error(self, monkeypatch, tmp_path):
        # Simulate _resolve_doc_path succeeding but the subsequent read
        # failing (e.g. a permissions error, or a race where the file was
        # deleted between resolution and read).
        monkeypatch.setattr(srv, "_repo_commit_info", lambda: "abc1234 (2026-01-01T00:00:00Z)")
        monkeypatch.setattr(srv, "_resolve_doc_path", lambda p: str(tmp_path / "vanished.md"))

        result = srv.get_doc("docs/whatever.md")

        assert "Error reading" in result


# ---------------------------------------------------------------------------
# query_investyo_db
# ---------------------------------------------------------------------------


class TestQueryInvestyoDb:
    @pytest.mark.parametrize(
        "bad_query",
        ["INSERT INTO x VALUES (1)", "DROP TABLE x", "UPDATE x SET y=1", "delete from x"],
    )
    def test_rejects_non_select(self, bad_query):
        assert "Only SELECT queries are permitted" in srv.query_investyo_db(bad_query)

    def test_accepts_lowercase_and_leading_whitespace_select(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        sqlite3.connect("quant_platform.db").close()
        assert "Only SELECT" not in srv.query_investyo_db("   select 1")

    def test_accepts_with_cte_query(self, monkeypatch, tmp_path):
        """Fixed contract: a read-only ``WITH ... SELECT`` CTE is ACCEPTED
        (the guard is no longer a naive ``startswith('SELECT')``)."""
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE T (symbol TEXT, score REAL)")
        conn.execute("INSERT INTO T VALUES ('AAPL', 1.5)")
        conn.commit()
        conn.close()

        result = srv.query_investyo_db(
            "WITH cte AS (SELECT symbol, score FROM T) SELECT * FROM cte"
        )

        assert "Only SELECT queries are permitted" not in result
        assert "AAPL" in result

    def test_accepts_leading_whitespace_with_cte(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        sqlite3.connect("quant_platform.db").close()
        assert "Only SELECT queries are permitted" not in srv.query_investyo_db(
            "  \n WITH x AS (SELECT 1 AS a) SELECT a FROM x"
        )

    @pytest.mark.parametrize(
        "bad_query",
        [
            "WITH x AS (SELECT 1) INSERT INTO T VALUES (1)",
            "WITH x AS (SELECT 1) DELETE FROM T",
            "  update T set score=1",
            "drop table T",
        ],
    )
    def test_rejects_mutations_even_with_cte_prefix(self, bad_query):
        # A CTE prefix must not be a bypass for a trailing mutation, and bare
        # INSERT/UPDATE/DELETE/DROP stay rejected.
        assert "Only SELECT queries are permitted" in srv.query_investyo_db(bad_query)

    def test_missing_db_returns_error(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        assert "not found" in srv.query_investyo_db("SELECT 1")

    def test_zero_rows_message(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE T (id INTEGER)")
        conn.commit()
        conn.close()

        result = srv.query_investyo_db("SELECT * FROM T")

        assert "returned 0 rows" in result

    def test_formatted_multi_row_result(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE T (symbol TEXT, score REAL)")
        conn.execute("INSERT INTO T VALUES ('AAPL', 1.5)")
        conn.execute("INSERT INTO T VALUES ('MSFT', 2.5)")
        conn.commit()
        conn.close()

        result = srv.query_investyo_db("SELECT symbol, score FROM T ORDER BY symbol")

        assert "symbol, score" in result
        assert "AAPL, 1.5" in result
        assert "MSFT, 2.5" in result

    def test_malformed_sql_degrades_to_error_string(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        sqlite3.connect("quant_platform.db").close()

        result = srv.query_investyo_db("SELECT * FROM nonexistent_table")

        assert "Database query failed" in result

    # -- DATABASE-LEVEL read-only enforcement (layer 2, beneath the regex) -----

    def test_db_query_connection_is_readonly_at_db_level(self, monkeypatch, tmp_path):
        """The property the regex guard alone cannot provide: calling _db_query
        DIRECTLY (bypassing query_investyo_db's regex) must still be rejected by
        the connection itself. This is the path every other _db_query caller —
        and any future caller — takes."""
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE T (symbol TEXT, score REAL)")
        conn.commit()
        conn.close()

        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            srv._db_query("INSERT INTO T VALUES ('X', 1.0)")

    def test_db_query_pragma_query_only_cannot_be_reverted(self, monkeypatch, tmp_path):
        """mode=ro is strictly stronger than PRAGMA query_only: even after asking
        to disable query_only, a write still fails (mode=ro is not revertible)."""
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE T (x INTEGER)")
        conn.commit()
        conn.close()

        # query_only=0 on a mode=ro connection is itself a no-op; the subsequent
        # write is still rejected by the read-only connection.
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            srv._db_query("PRAGMA query_only=0")
            srv._db_query("INSERT INTO T VALUES (1)")

    def test_query_investyo_db_regex_still_first_line_of_defense(self):
        """The friendly regex layer is intact — a mutation gets the clear
        message, not a raw DB error string."""
        assert "Only SELECT queries are permitted" in srv.query_investyo_db(
            "INSERT INTO T VALUES (1)"
        )

    def test_db_query_does_not_create_missing_db_file(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        with pytest.raises(FileNotFoundError):
            srv._db_query("SELECT 1")
        assert not (tmp_path / "quant_platform.db").exists()

    def test_db_query_readonly_creates_no_wal_sidecars(self, monkeypatch, tmp_path):
        """A read over a non-WAL db must not leave -wal/-shm sidecars behind."""
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE T (x INTEGER)")
        conn.execute("INSERT INTO T VALUES (1)")
        conn.commit()
        conn.close()

        srv._db_query("SELECT * FROM T")

        assert not (tmp_path / "quant_platform.db-wal").exists()
        assert not (tmp_path / "quant_platform.db-shm").exists()


# ---------------------------------------------------------------------------
# _db_query internals — dormant/fixed bugs:
#   1. ``sqlalchemy.text(sql)`` doesn't understand SQLite's ``?`` positional
#      placeholders, and a plain tuple params arg raises ArgumentError under
#      SQLAlchemy 2.0 — `_qmark_to_named` rewrites `?` -> `:pN` + a bind dict.
#   2. The sqlite branch silently discarded a caller-configured custom
#      DATABASE_URL and always read the cwd-relative "quant_platform.db"
#      literal — fixed to honor an EXPLICIT custom sqlite DATABASE_URL.
#   3. The DEFAULT case (DATABASE_URL unset) ALSO silently discarded the
#      resolved db_config.resolve_database_url() path and substituted the
#      same hardcoded cwd-relative "quant_platform.db" literal instead --
#      the mirror-image bug to #2, and the one that actually bit in
#      production (see docs/known_issues/forecast_tracker_local_data_root_split.md
#      for the sibling incident this matches). Fixed so BOTH the default and
#      custom cases resolve the sqlite path the same way, via
#      _resolve_sqlite_db_path (sqlalchemy.engine.make_url(...).database).
#      Every chdir-based test in this file was updated to also monkeypatch
#      db_config.resolve_database_url (via _route_default_db_to_tmp_path)
#      instead of relying on chdir alone for isolation.
# ---------------------------------------------------------------------------


class TestQmarkToNamed:
    """Pure-function tests for the `?` -> `:pN` SQLAlchemy bind-rewrite helper."""

    def test_no_params_is_a_noop(self):
        sql = "SELECT * FROM T"
        rewritten, binds = srv._qmark_to_named(sql, ())
        assert rewritten == sql
        assert binds == {}

    def test_single_placeholder(self):
        rewritten, binds = srv._qmark_to_named(
            "SELECT timestamp FROM ExecutionLogs ORDER BY id DESC LIMIT ?", (50,)
        )
        assert "?" not in rewritten
        assert ":p0" in rewritten
        assert binds == {"p0": 50}

    def test_multiple_placeholders_preserve_order(self):
        rewritten, binds = srv._qmark_to_named(
            "SELECT symbol, composite_score FROM DailySignals "
            "WHERE date=? ORDER BY composite_score DESC LIMIT ?",
            ("2026-07-15", 10),
        )
        assert "?" not in rewritten
        assert rewritten.index(":p0") < rewritten.index(":p1")
        assert binds == {"p0": "2026-07-15", "p1": 10}

    def test_matches_read_platform_logs_query(self):
        """Exact call-site query from `read_platform_logs` rewrites cleanly."""
        sql = (
            "SELECT timestamp, status, ticker_count, execution_time_seconds, error_message "
            "FROM ExecutionLogs ORDER BY id DESC LIMIT ?"
        )
        rewritten, binds = srv._qmark_to_named(sql, (25,))
        assert rewritten == sql.replace("?", ":p0")
        assert binds == {"p0": 25}

    def test_matches_get_signal_breakdown_query(self):
        sql = 'SELECT * FROM DailySignals WHERE "Symbol" = ? ORDER BY timestamp DESC LIMIT 1'
        rewritten, binds = srv._qmark_to_named(sql, ("AAPL",))
        assert rewritten == sql.replace("?", ":p0")
        assert binds == {"p0": "AAPL"}

    def test_matches_generate_daily_signals_query(self):
        sql = (
            'SELECT "Symbol", "Score", "Action Signal", "Advisory_Conviction" FROM DailySignals '
            'WHERE DATE(timestamp) = ? ORDER BY "Score" DESC LIMIT ?'
        )
        rewritten, binds = srv._qmark_to_named(sql, ("2026-07-15", 10))
        assert rewritten == (
            'SELECT "Symbol", "Score", "Action Signal", "Advisory_Conviction" FROM DailySignals '
            'WHERE DATE(timestamp) = :p0 ORDER BY "Score" DESC LIMIT :p1'
        )
        assert binds == {"p0": "2026-07-15", "p1": 10}

    def test_mismatched_placeholder_count_raises(self):
        with pytest.raises(ValueError):
            srv._qmark_to_named("SELECT * FROM T WHERE id = ?", (1, 2))

    def test_mismatched_placeholder_count_too_few_params_raises(self):
        with pytest.raises(ValueError):
            srv._qmark_to_named("SELECT * FROM T WHERE id = ? AND x = ?", (1,))


class _FakeSQLAlchemyResult:
    def __init__(self, columns, rows):
        self._columns = columns
        self._rows = rows

    def keys(self):
        return self._columns

    def fetchall(self):
        return self._rows


class _FakeSQLAlchemyConnection:
    def __init__(self, captured, result):
        self._captured = captured
        self._result = result

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, clause, parameters=None):
        self._captured["sql_text"] = str(clause)
        self._captured["parameters"] = parameters
        return self._result


class _FakeSQLAlchemyEngine:
    def __init__(self, captured, result):
        self._captured = captured
        self._result = result

    def connect(self):
        return _FakeSQLAlchemyConnection(self._captured, self._result)


class TestDbQueryPostgresBranch:
    """Integration-style tests mocked at the SQLAlchemy engine boundary --
    no live Postgres server is available in this environment, so
    `db_config.create_readonly_db_engine` (the DATABASE-LEVEL read-only seam
    _db_query actually routes through) is replaced with a fake engine/
    connection that records exactly what `_db_query` passed to `.execute()`."""

    def test_parameterized_query_rewrites_qmarks_and_binds(self, monkeypatch):
        import db_config
        from settings import settings

        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db1")
        captured = {}
        fake_result = _FakeSQLAlchemyResult(["symbol", "date"], [("AAPL", "2026-07-15")])
        # _db_query routes through the cached, DATABASE-LEVEL read-only
        # _readonly_engine() -> db_config.create_readonly_db_engine(), not the
        # write-path create_db_engine -- mock at that boundary instead. A
        # per-test-unique db_url avoids collisions with @lru_cache on
        # _readonly_engine (also cleared explicitly for safety).
        monkeypatch.setattr(
            db_config, "create_readonly_db_engine",
            lambda url: _FakeSQLAlchemyEngine(captured, fake_result),
        )
        srv._readonly_engine.cache_clear()

        columns, rows = srv._db_query(
            "SELECT * FROM DailySignals WHERE symbol = ? ORDER BY date DESC LIMIT 1",
            ("AAPL",),
        )

        assert columns == ["symbol", "date"]
        assert rows == [("AAPL", "2026-07-15")]
        # The `?` placeholder must be gone and replaced with a named bind --
        # this is the exact break the bug report identified (sqlalchemy.text()
        # does not recognize `?`).
        assert "?" not in captured["sql_text"]
        assert ":p0" in captured["sql_text"]
        assert captured["parameters"] == {"p0": "AAPL"}

    def test_no_params_query_passes_empty_bind_dict(self, monkeypatch):
        import db_config
        from settings import settings

        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db2")
        captured = {}
        fake_result = _FakeSQLAlchemyResult(["c"], [(1,)])
        monkeypatch.setattr(
            db_config, "create_readonly_db_engine",
            lambda url: _FakeSQLAlchemyEngine(captured, fake_result),
        )
        srv._readonly_engine.cache_clear()

        columns, rows = srv._db_query("SELECT 1 AS c")

        assert columns == ["c"]
        assert rows == [(1,)]
        assert captured["sql_text"] == "SELECT 1 AS c"
        assert captured["parameters"] == {}

    def test_multi_param_query_rewrites_in_order(self, monkeypatch):
        import db_config
        from settings import settings

        monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p@host/db3")
        captured = {}
        fake_result = _FakeSQLAlchemyResult(["symbol"], [])
        monkeypatch.setattr(
            db_config, "create_readonly_db_engine",
            lambda url: _FakeSQLAlchemyEngine(captured, fake_result),
        )
        srv._readonly_engine.cache_clear()

        srv._db_query(
            "SELECT symbol FROM DailySignals WHERE date = ? ORDER BY composite_score DESC LIMIT ?",
            ("2026-07-15", 10),
        )

        assert captured["parameters"] == {"p0": "2026-07-15", "p1": 10}
        assert "?" not in captured["sql_text"]


class TestDbQuerySqliteDatabaseUrlHonored:
    """DATABASE_URL unset (the default case) must resolve the sqlite path
    through db_config.resolve_database_url() the same way an EXPLICIT
    custom sqlite DATABASE_URL does -- both parsed via
    _resolve_sqlite_db_path (sqlalchemy.engine.make_url(...).database),
    never a hardcoded cwd-relative "quant_platform.db" literal for either
    case. Before this fix, the default case substituted that literal
    instead of the resolved path -- the bug documented in
    docs/known_issues/forecast_tracker_local_data_root_split.md's sibling
    incident, and the two tests below (test_default_case_resolves_via_...
    and test_default_case_reads_the_resolved_file_not_a_decoy_cwd_file) are
    the regression coverage that would have caught it."""

    def test_default_case_resolves_via_resolve_database_url(self, monkeypatch, tmp_path):
        """The default (DATABASE_URL unset) case reads the file
        db_config.resolve_database_url() actually resolves to -- proven here
        by pointing that resolution at an arbitrary tmp_path location (NOT
        the process cwd, which is left untouched) and confirming the query
        reads from there."""
        from settings import settings
        import db_config

        monkeypatch.setattr(settings, "DATABASE_URL", None)
        resolved_db = tmp_path / "resolved" / "quant_platform.db"
        resolved_db.parent.mkdir()
        monkeypatch.setattr(
            db_config, "resolve_database_url", lambda: f"sqlite:///{resolved_db}"
        )
        conn = sqlite3.connect(str(resolved_db))
        conn.execute("CREATE TABLE T (id INTEGER)")
        conn.execute("INSERT INTO T VALUES (7)")
        conn.commit()
        conn.close()

        columns, rows = srv._db_query("SELECT id FROM T")

        assert rows == [(7,)]

    def test_default_case_reads_the_resolved_file_not_a_decoy_cwd_file(self, monkeypatch, tmp_path):
        """Regression guard for the original bug, reproducing it exactly:
        with DATABASE_URL unset (the default case), a same-named
        "quant_platform.db" sitting in the process's CURRENT WORKING
        DIRECTORY must NOT be the file read -- only the file at
        db_config.resolve_database_url()'s actual resolved location. Before
        the fix, the default branch discarded the resolved path and
        substituted a bare cwd-relative literal, so this exact scenario
        would have silently served the decoy file's row (-1) instead of the
        real one (42), with no error at all."""
        from settings import settings
        import db_config

        monkeypatch.setattr(settings, "DATABASE_URL", None)
        monkeypatch.chdir(tmp_path)

        # A decoy "quant_platform.db" sits in the process cwd with a
        # DIFFERENT row -- if the bug were still present, _db_query would
        # read THIS file (via the hardcoded literal) instead of the
        # resolved one below.
        decoy_conn = sqlite3.connect("quant_platform.db")
        decoy_conn.execute("CREATE TABLE T (id INTEGER)")
        decoy_conn.execute("INSERT INTO T VALUES (-1)")
        decoy_conn.commit()
        decoy_conn.close()

        # The REAL resolved location -- deliberately NOT the cwd.
        resolved_db = tmp_path / "elsewhere" / "quant_platform.db"
        resolved_db.parent.mkdir()
        monkeypatch.setattr(
            db_config, "resolve_database_url", lambda: f"sqlite:///{resolved_db}"
        )
        conn = sqlite3.connect(str(resolved_db))
        conn.execute("CREATE TABLE T (id INTEGER)")
        conn.execute("INSERT INTO T VALUES (42)")
        conn.commit()
        conn.close()

        columns, rows = srv._db_query("SELECT id FROM T")

        assert rows == [(42,)]

    def test_custom_sqlite_database_url_is_honored(self, monkeypatch, tmp_path):
        """The core regression: a custom DATABASE_URL pointing at a
        DIFFERENT sqlite file must actually be read from -- not silently
        ignored in favor of the cwd-relative "quant_platform.db" default."""
        from settings import settings

        monkeypatch.chdir(tmp_path)

        # A DIFFERENT default-named DB sits in the cwd with no matching
        # table -- if the bug were still present, `_db_query` would read
        # this file (via the hardcoded "quant_platform.db" literal) and
        # raise/degrade instead of returning the custom DB's row.
        sqlite3.connect("quant_platform.db").close()

        custom_db = tmp_path / "custom_subdir" / "other.db"
        custom_db.parent.mkdir()
        conn = sqlite3.connect(str(custom_db))
        conn.execute("CREATE TABLE T (id INTEGER)")
        conn.execute("INSERT INTO T VALUES (42)")
        conn.commit()
        conn.close()

        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{custom_db}")

        columns, rows = srv._db_query("SELECT id FROM T")

        assert rows == [(42,)]

    def test_custom_sqlite_database_url_missing_file_raises(self, monkeypatch, tmp_path):
        from settings import settings

        monkeypatch.chdir(tmp_path)
        missing_db = tmp_path / "does_not_exist.db"
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{missing_db}")

        with pytest.raises(FileNotFoundError):
            srv._db_query("SELECT 1")

    def test_custom_sqlite_database_url_with_uri_metacharacters_stays_readonly(
        self, monkeypatch, tmp_path
    ):
        """Interaction regression: when a custom DATABASE_URL is honored, its
        path is no longer the hardcoded literal with zero URI metacharacters
        -- an unescaped path containing '?'/'#'/'%' would silently DROP
        ?mode=ro and hand back a READ-WRITE connection (the exact fail-open
        trap db_config.sqlite_readonly_uri exists to prevent). This pins that
        _db_query reuses that helper rather than raw f-string interpolation."""
        from settings import settings

        weird_dir = tmp_path / "100%data"
        weird_dir.mkdir()
        custom_db = weird_dir / "other.db"
        conn = sqlite3.connect(str(custom_db))
        conn.execute("CREATE TABLE T (id INTEGER)")
        conn.execute("INSERT INTO T VALUES (99)")
        conn.commit()
        conn.close()

        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{custom_db}")

        # Round-trips despite the '%' in the path (proves escaping happened).
        columns, rows = srv._db_query("SELECT id FROM T")
        assert rows == [(99,)]

        # And the connection is still genuinely read-only (proves mode=ro
        # wasn't silently dropped by an unescaped metacharacter).
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            srv._db_query("INSERT INTO T VALUES (1)")

    def test_resolve_database_url_failure_falls_back_to_default_path(self, monkeypatch, tmp_path):
        """Dead-letter path: if `resolve_database_url()` itself raises,
        `_db_query` must still fall back to the exact pre-fix relative-path
        behavior, never raise from the resolution step itself. Mocked at
        `db_config`'s own attribute (the module `_db_query` locally
        imports from on every call), matching this file's established
        monkeypatch convention."""
        import db_config

        monkeypatch.chdir(tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE T (id INTEGER)")
        conn.execute("INSERT INTO T VALUES (99)")
        conn.commit()
        conn.close()

        def _raise(*_a, **_k):
            raise RuntimeError("simulated resolve_database_url failure")

        monkeypatch.setattr(db_config, "resolve_database_url", _raise)

        columns, rows = srv._db_query("SELECT id FROM T")

        assert rows == [(99,)]


# ---------------------------------------------------------------------------
# execute_paper_trade
# ---------------------------------------------------------------------------


class TestExecutePaperTrade:
    def test_open_long_position(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.record_trade.return_value = 42
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("aapl", "buy", 150.0, 10.0)

        assert "Trade ID: 42" in result
        assert "long" in result
        fake_store.record_trade.assert_called_once()
        assert fake_store.record_trade.call_args.kwargs["symbol"] == "AAPL"
        assert fake_store.record_trade.call_args.kwargs["side"] == "long"

    def test_open_short_position(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.record_trade.return_value = 7
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("tsla", "short", 200.0, 5.0)

        assert "short" in result
        assert fake_store.record_trade.call_args.kwargs["side"] == "short"

    def test_close_no_open_trade_found(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("aapl", "close", 150.0, 10.0)

        assert "No open paper trades found" in result

    def test_close_success(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame(
            {"symbol": ["AAPL"], "trade_id": [3]}
        )
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("aapl", "close", 155.0, 10.0)

        assert "Closed paper trade ID 3" in result
        fake_store.close_trade.assert_called_once()
        assert fake_store.close_trade.call_args.kwargs["trade_id"] == 3

    def test_invalid_side_returns_error(self, monkeypatch):
        import transactions_store

        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: MagicMock())

        assert "Invalid side" in srv.execute_paper_trade("aapl", "yolo", 1.0, 1.0)

    def test_record_trade_exception_degrades_gracefully(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.record_trade.side_effect = RuntimeError("db locked")
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("aapl", "buy", 1.0, 1.0)

        assert "Failed to record paper trade" in result

    @pytest.mark.parametrize("side", ["buy", "short", "close"])
    @pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf")])
    def test_non_positive_or_non_finite_price_is_refused(self, monkeypatch, side, price):
        # The trades ledger feeds production Kelly: one 0/NaN/inf price
        # poisons the payoff ratio, so the tool refuses it before any write.
        import transactions_store

        fake_store = MagicMock()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("aapl", side, price, 10.0)

        assert "Refused paper trade" in result
        fake_store.record_trade.assert_not_called()
        fake_store.close_trade.assert_not_called()

    @pytest.mark.parametrize("strategy", [None, "", "  "])
    def test_strategy_defaults_to_manual_trade(self, monkeypatch, strategy):
        # A row with no strategy used to land untagged; it is now labelled
        # 'Manual Trade' so no learner can mistake it for model evidence.
        import transactions_store

        fake_store = MagicMock()
        fake_store.record_trade.return_value = 1
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        srv.execute_paper_trade("aapl", "buy", 150.0, 10.0, strategy=strategy)
        assert fake_store.record_trade.call_args.kwargs["strategy"] == "Manual Trade"
        srv.execute_paper_trade("aapl", "buy", 150.0, 10.0)
        assert fake_store.record_trade.call_args.kwargs["strategy"] == "Manual Trade"

    @pytest.mark.parametrize("side", ["buy", "short", "close"])
    @pytest.mark.parametrize("strategy", ["main_pipeline", "MAIN_PIPELINE", " main_pipeline "])
    def test_model_strategy_is_refused(self, monkeypatch, side, strategy):
        # The ledger feeds Kelly, the Edge Ratio and the ML features: a
        # caller-supplied price must never be written as model evidence.
        import transactions_store

        fake_store = MagicMock()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("aapl", side, 150.0, 10.0, strategy=strategy)

        assert "Refused paper trade" in result and "model strategy" in result
        fake_store.record_trade.assert_not_called()
        fake_store.close_trade.assert_not_called()

    def test_refusal_follows_the_allowlist_setting(self, monkeypatch):
        import transactions_store
        from settings import settings

        monkeypatch.setattr(settings, "MODEL_TRADE_STRATEGIES", ["main_pipeline", "rsi2"])
        fake_store = MagicMock()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        assert "Refused paper trade" in srv.execute_paper_trade("aapl", "buy", 1.0, 1.0, strategy="RSI2")
        fake_store.record_trade.assert_not_called()

    def test_close_never_closes_a_model_trade(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame(
            {"symbol": ["AAPL", "AAPL"], "trade_id": [3, 4], "strategy": ["Manual Trade", "main_pipeline"]}
        )
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.execute_paper_trade("aapl", "close", 155.0, 10.0)
        assert "Closed paper trade ID 3" in result  # the manual one, not the newer model row

        fake_store.open_trades_df.return_value = pd.DataFrame(
            {"symbol": ["AAPL"], "trade_id": [4], "strategy": ["main_pipeline"]}
        )
        fake_store.close_trade.reset_mock()
        result = srv.execute_paper_trade("aapl", "close", 155.0, 10.0)
        assert "Refused to close" in result
        fake_store.close_trade.assert_not_called()


# ---------------------------------------------------------------------------
# propose_paper_trade_for_review
# ---------------------------------------------------------------------------


class TestProposePaperTradeForReview:
    def test_happy_path_pending_review(self, monkeypatch):
        import rlhf_calibration_store

        fake_store = MagicMock()
        fake_store.create_proposal.return_value = 5
        fake_store.get_by_id.return_value = {"id": 5, "auto_approved": False}
        monkeypatch.setattr(rlhf_calibration_store, "RlhfCalibrationStore", lambda: fake_store)

        result = srv.propose_paper_trade_for_review("aapl", "buy", "RSI oversold bounce", 0.6)

        assert "Proposal #5" in result
        assert "AAPL BUY" in result
        assert "pending human review" in result
        fake_store.create_proposal.assert_called_once()
        assert fake_store.create_proposal.call_args.kwargs["symbol"] == "aapl"
        assert fake_store.create_proposal.call_args.kwargs["extra_context"] is None

    def test_auto_approved_message(self, monkeypatch):
        import rlhf_calibration_store

        fake_store = MagicMock()
        fake_store.create_proposal.return_value = 9
        fake_store.get_by_id.return_value = {"id": 9, "auto_approved": True}
        monkeypatch.setattr(rlhf_calibration_store, "RlhfCalibrationStore", lambda: fake_store)

        result = srv.propose_paper_trade_for_review("tsla", "sell", "Breakdown below support", 0.95)

        assert "Proposal #9" in result
        assert "auto-approved" in result
        assert "95%" in result

    def test_extra_context_parsed_from_json_string(self, monkeypatch):
        import rlhf_calibration_store

        fake_store = MagicMock()
        fake_store.create_proposal.return_value = 1
        fake_store.get_by_id.return_value = {"id": 1, "auto_approved": False}
        monkeypatch.setattr(rlhf_calibration_store, "RlhfCalibrationStore", lambda: fake_store)

        srv.propose_paper_trade_for_review(
            "aapl", "buy", "reason", 0.5, extra_context='{"vix": 18.2}'
        )

        assert fake_store.create_proposal.call_args.kwargs["extra_context"] == {"vix": 18.2}

    def test_malformed_extra_context_degrades_to_none(self, monkeypatch):
        import rlhf_calibration_store

        fake_store = MagicMock()
        fake_store.create_proposal.return_value = 2
        fake_store.get_by_id.return_value = {"id": 2, "auto_approved": False}
        monkeypatch.setattr(rlhf_calibration_store, "RlhfCalibrationStore", lambda: fake_store)

        result = srv.propose_paper_trade_for_review(
            "aapl", "buy", "reason", 0.5, extra_context="{not valid json"
        )

        assert "Proposal #2" in result
        assert fake_store.create_proposal.call_args.kwargs["extra_context"] is None

    def test_invalid_action_returns_error_string_without_raising(self, monkeypatch):
        import rlhf_calibration_store

        fake_store = MagicMock()
        fake_store.create_proposal.side_effect = ValueError("invalid action: 'YOLO'")
        monkeypatch.setattr(rlhf_calibration_store, "RlhfCalibrationStore", lambda: fake_store)

        result = srv.propose_paper_trade_for_review("aapl", "YOLO", "reason", 0.5)

        assert "Failed to propose paper trade" in result
        assert "invalid action" in result
        fake_store.get_by_id.assert_not_called()

    def test_store_exception_degrades_gracefully(self, monkeypatch):
        import rlhf_calibration_store

        fake_store = MagicMock()
        fake_store.create_proposal.side_effect = RuntimeError("db locked")
        monkeypatch.setattr(rlhf_calibration_store, "RlhfCalibrationStore", lambda: fake_store)

        result = srv.propose_paper_trade_for_review("aapl", "buy", "reason", 0.5)

        assert "Failed to log proposal" in result


# ---------------------------------------------------------------------------
# update_watch_rules
# ---------------------------------------------------------------------------


class TestUpdateWatchRules:
    def test_missing_file_returns_error(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        assert "not found" in srv.update_watch_rules("add", "AAPL", alert_on="conviction_above")

    def test_add_rule(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "watch_rules.yaml").write_text("rules: []\n", encoding="utf-8")

        result = srv.update_watch_rules(
            "add", "aapl", alert_on="conviction_above", threshold=0.8, priority="high"
        )

        assert "Successfully added" in result
        data = yaml.safe_load((tmp_path / "watch_rules.yaml").read_text(encoding="utf-8"))
        assert data["rules"] == [
            {"symbol": "AAPL", "alert_on": "conviction_above", "threshold": 0.8, "priority": "high"}
        ]

    def test_add_without_alert_on_errors(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "watch_rules.yaml").write_text("rules: []\n", encoding="utf-8")

        assert "'alert_on' is required" in srv.update_watch_rules("add", "AAPL")

    _TWO_TSLA_RULES = [
        {"symbol": "TSLA", "alert_on": "action_change", "priority": "high"},
        {"symbol": "TSLA", "alert_on": "conviction_above", "threshold": 0.7, "label": "TSLA strong"},
        {"symbol": "*", "alert_on": "conviction_above", "threshold": 0.85},
    ]

    def _with_rules(self, monkeypatch, tmp_path, rules):
        monkeypatch.chdir(tmp_path)
        path = tmp_path / "watch_rules.yaml"
        path.write_text(yaml.safe_dump({"rules": rules}), encoding="utf-8")
        return lambda: yaml.safe_load(path.read_text(encoding="utf-8"))["rules"]

    def test_update_changes_only_the_matching_trigger(self, monkeypatch, tmp_path):
        """'update' used to delete every other rule of the symbol."""
        read = self._with_rules(monkeypatch, tmp_path, self._TWO_TSLA_RULES)

        result = srv.update_watch_rules("update", "tsla", alert_on="Conviction_Above", threshold=0.8)

        assert "Successfully updated" in result
        assert read() == [
            self._TWO_TSLA_RULES[0],
            {**self._TWO_TSLA_RULES[1], "threshold": 0.8},  # label kept
            self._TWO_TSLA_RULES[2],
        ]

    def test_update_with_a_new_trigger_adds_next_to_the_others(self, monkeypatch, tmp_path):
        read = self._with_rules(monkeypatch, tmp_path, self._TWO_TSLA_RULES)

        srv.update_watch_rules("update", "TSLA", alert_on="conviction_below", threshold=0.3)

        assert read() == self._TWO_TSLA_RULES + [
            {"symbol": "TSLA", "alert_on": "conviction_below", "threshold": 0.3}
        ]

    def test_update_replacing_the_only_rule_says_so(self, monkeypatch, tmp_path):
        read = self._with_rules(monkeypatch, tmp_path, self._TWO_TSLA_RULES[:1])

        result = srv.update_watch_rules("update", "TSLA", alert_on="conviction_above", threshold=0.8)

        assert "'action_change'" in result
        assert read() == [{"symbol": "TSLA", "alert_on": "conviction_above", "threshold": 0.8}]

    def test_update_refuses_when_several_rules_match(self, monkeypatch, tmp_path):
        rules = [
            {"symbol": "TSLA", "alert_on": "conviction_above", "threshold": 0.7},
            {"symbol": "TSLA", "alert_on": "conviction_above", "threshold": 0.9},
        ]
        read = self._with_rules(monkeypatch, tmp_path, rules)

        result = srv.update_watch_rules("update", "TSLA", alert_on="conviction_above", threshold=0.8)

        assert result.startswith("Error: 2")
        assert read() == rules

    @pytest.mark.parametrize("kwargs", [
        {"alert_on": "conviction_abov", "threshold": 0.8},
        {"alert_on": "conviction_above"},
        {"alert_on": "conviction_above", "threshold": 80},
        {"alert_on": "action_change", "priority": "loud"},
    ])
    def test_rule_the_engine_would_ignore_is_not_saved(self, monkeypatch, tmp_path, kwargs):
        read = self._with_rules(monkeypatch, tmp_path, [])

        result = srv.update_watch_rules("add", "TSLA", **kwargs)

        assert result.startswith("Error: rule not saved")
        assert read() == []

    def test_remove_with_alert_on_keeps_the_other_rules(self, monkeypatch, tmp_path):
        read = self._with_rules(monkeypatch, tmp_path, self._TWO_TSLA_RULES)

        srv.update_watch_rules("remove", "TSLA", alert_on="action_change")

        assert read() == self._TWO_TSLA_RULES[1:]

    def test_remove_rule(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "watch_rules.yaml").write_text(
            yaml.safe_dump({"rules": [{"symbol": "AAPL", "alert_on": "x"}]}), encoding="utf-8"
        )

        result = srv.update_watch_rules("remove", "AAPL")

        assert "Successfully removed" in result
        data = yaml.safe_load((tmp_path / "watch_rules.yaml").read_text(encoding="utf-8"))
        assert data["rules"] == []

    def test_remove_no_matching_rule(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "watch_rules.yaml").write_text("rules: []\n", encoding="utf-8")

        assert "No watch rules found" in srv.update_watch_rules("remove", "MSFT")

    def test_invalid_action(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "watch_rules.yaml").write_text("rules: []\n", encoding="utf-8")

        assert "Invalid action" in srv.update_watch_rules("delete_everything", "AAPL")


# ---------------------------------------------------------------------------
# update_universe_tickers
# ---------------------------------------------------------------------------


class TestUpdateUniverseTickers:
    """``shared.env_io`` computes ``ENV_PATH`` from the repo root at import time,
    NOT from the CWD -- ``monkeypatch.chdir()`` alone does not redirect it.
    Every test here must also redirect the module symbol directly, or it will
    silently read/write the real repo ``.env`` file instead of the fixture.
    """

    def _redirect_env(self, monkeypatch, tmp_path):
        import shared.env_io as env_io
        env_file = tmp_path / ".env"
        monkeypatch.setattr(env_io, "ENV_PATH", env_file)
        monkeypatch.chdir(tmp_path)
        return env_file

    @staticmethod
    def _parse_default_tickers(env_text: str) -> list:
        """python-dotenv's ``set_key(quote_mode="auto")`` wraps a value
        containing special characters in a single quote (e.g.
        ``DEFAULT_TICKERS='["AAPL", "TSLA"]'``) -- strip a matching wrapping
        quote before JSON-decoding.
        """
        raw = env_text.split("DEFAULT_TICKERS=", 1)[1].splitlines()[0].strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1]
        return json.loads(raw)

    def test_add_with_no_env_file_seeds_from_the_effective_setting(self, monkeypatch, tmp_path):
        """sw081: with DEFAULT_TICKERS absent from .env the tool used to seed
        from env_io's "[]" default, so an 'add' wrote a one-symbol list that
        wiped the default universe. It now seeds from settings (the effective
        value: env > runtime-flags store > .env > field default)."""
        from settings import settings as live_settings

        env_file = self._redirect_env(monkeypatch, tmp_path)
        monkeypatch.setattr(live_settings, "DEFAULT_TICKERS", ["AAPL", "MSFT", "JNJ", "AGNC"])

        result = srv.update_universe_tickers("add", "tsla")

        assert "TSLA" in result
        tickers = self._parse_default_tickers(env_file.read_text(encoding="utf-8"))
        assert tickers == ["AAPL", "MSFT", "JNJ", "AGNC", "TSLA"]

    def test_add_already_present(self, monkeypatch, tmp_path):
        from settings import settings as live_settings

        self._redirect_env(monkeypatch, tmp_path)
        monkeypatch.setattr(live_settings, "DEFAULT_TICKERS", ["AAPL"])

        assert "already in DEFAULT_TICKERS" in srv.update_universe_tickers("add", "aapl")

    def test_remove_present_ticker(self, monkeypatch, tmp_path):
        from settings import settings as live_settings

        env_file = self._redirect_env(monkeypatch, tmp_path)
        monkeypatch.setattr(live_settings, "DEFAULT_TICKERS", ["AAPL", "MSFT"])

        result = srv.update_universe_tickers("remove", "msft")

        assert "Removed MSFT from DEFAULT_TICKERS" in result
        # sw081: the message no longer claims the symbol left "the active
        # universe" -- DEFAULT_TICKERS is only the empty-universe fallback.
        assert "active universe" not in result
        assert "fallback" in result
        tickers = self._parse_default_tickers(env_file.read_text(encoding="utf-8"))
        assert tickers == ["AAPL"]

    def test_remove_absent_ticker(self, monkeypatch, tmp_path):
        from settings import settings as live_settings

        self._redirect_env(monkeypatch, tmp_path)
        monkeypatch.setattr(live_settings, "DEFAULT_TICKERS", ["AAPL"])

        assert "is not in DEFAULT_TICKERS" in srv.update_universe_tickers("remove", "zzzz")

    def test_stored_runtime_flags_override_is_updated_too(self, monkeypatch, tmp_path):
        """sw081: a stored runtime-flags override beats .env, so the tool must
        rewrite it or the old list silently stays in force."""
        import runtime_flags
        import runtime_flags_writer
        from settings import settings as live_settings

        self._redirect_env(monkeypatch, tmp_path)
        assert runtime_flags_writer.write_override(
            "DEFAULT_TICKERS", ["AAPL", "MSFT"], actor="test").ok
        monkeypatch.setattr(live_settings, "DEFAULT_TICKERS", ["AAPL", "MSFT"])

        result = srv.update_universe_tickers("add", "tsla")

        assert "override was updated" in result
        flags, error = runtime_flags.load_store()
        assert error is None
        assert flags["DEFAULT_TICKERS"] == ["AAPL", "MSFT", "TSLA"]

    def test_invalid_action(self, monkeypatch, tmp_path):
        self._redirect_env(monkeypatch, tmp_path)
        assert "Invalid action" in srv.update_universe_tickers("destroy", "AAPL")

    def test_add_via_env_io_preserves_comments(self, monkeypatch, tmp_path):
        """Fixed contract: the write is routed through
        ``shared.env_io.write_setting("DEFAULT_TICKERS", ...)`` (dotenv ``set_key``,
        which edits in place) instead of rewriting the whole file line-by-line.
        This means unrelated lines -- crucially a comment -- SURVIVE the edit.
        """
        env_file = self._redirect_env(monkeypatch, tmp_path)
        env_file.write_text(
            "# my comment\nDEFAULT_TICKERS=[\"AAPL\"]\n", encoding="utf-8"
        )

        result = srv.update_universe_tickers("add", "tsla")

        assert "TSLA" in result
        text = env_file.read_text(encoding="utf-8")
        # (a) the comment line survives the rewrite.
        assert "# my comment" in text
        # (b) TSLA is present in the parsed DEFAULT_TICKERS.
        tickers = self._parse_default_tickers(text)
        assert "TSLA" in [t.upper() for t in tickers]
        assert "AAPL" in [t.upper() for t in tickers]


# ---------------------------------------------------------------------------
# get_portfolio_summary
# ---------------------------------------------------------------------------


class TestGetPortfolioSummary:
    def test_empty_portfolio(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame()
        fake_store.closed_trades_df.return_value = pd.DataFrame()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.get_portfolio_summary()

        assert "No open positions" in result
        assert "No closed trades recorded yet" in result

    def test_open_long_and_short_unrealized_pl(self, monkeypatch):
        import transactions_store
        import data.market_data as md_mod

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame(
            {
                "trade_id": [1, 2],
                "symbol": ["AAPL", "TSLA"],
                "side": ["long", "short"],
                "entry_price": [100.0, 200.0],
                "shares": [10.0, 5.0],
            }
        )
        fake_store.closed_trades_df.return_value = pd.DataFrame()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        def _fake_quote(sym):
            return md_mod.Quote(
                symbol=sym, price=110.0, bid=109.9, ask=110.1,
                timestamp=datetime(2026, 8, 10), is_stale=False, source="fmp",
            )

        fake_provider = MagicMock()
        fake_provider.get_latest_quote.side_effect = _fake_quote
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_portfolio_summary()

        # AAPL long: (110-100)*10 = +100; TSLA short: (200-110)*5 = +450
        assert "+$100.00" in result or "100.00" in result
        assert "Unrealized" in result
        assert fake_provider.get_latest_quote.call_count == 2

    def test_per_symbol_quote_failure_degrades_to_none(self, monkeypatch):
        # Mirrors this file's "Loops over tickers ... wrap each ticker in
        # try/except" convention -- one bad symbol's quote failure must
        # not blow up the whole summary, and must render "N/A" exactly
        # like the pre-existing per-symbol try/except -> None path did.
        import transactions_store
        import data.market_data as md_mod

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame(
            {
                "trade_id": [1],
                "symbol": ["ZZZZ"],
                "side": ["long"],
                "entry_price": [100.0],
                "shares": [10.0],
            }
        )
        fake_store.closed_trades_df.return_value = pd.DataFrame()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        fake_provider = MagicMock()
        fake_provider.get_latest_quote.side_effect = md_mod.MarketDataError("no quote")
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_portfolio_summary()

        assert "N/A" in result

    def test_missing_and_nan_quotes_excluded_from_totals(self, monkeypatch):
        """f0041: an unpriced position must not become a 0.0 price/P&L, and a
        NaN quote must not turn the totals NaN."""
        import transactions_store
        import data.market_data as md_mod

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame(
            {
                "trade_id": [1, 2, 3],
                "symbol": ["AAPL", "NANQ", "NOQ"],
                "side": ["long", "long", "long"],
                "entry_price": [100.0, 100.0, 100.0],
                "shares": [10.0, 10.0, 10.0],
            }
        )
        fake_store.closed_trades_df.return_value = pd.DataFrame()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        def _fake_quote(sym):
            if sym == "NOQ":
                raise md_mod.MarketDataError("no quote")
            price = float("nan") if sym == "NANQ" else 110.0
            return md_mod.Quote(
                symbol=sym, price=price, bid=1.0, ask=1.0,
                timestamp=datetime(2026, 8, 10), is_stale=False, source="fmp",
            )

        fake_provider = MagicMock()
        fake_provider.get_latest_quote.side_effect = _fake_quote
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_portfolio_summary()

        assert "$nan" not in result.lower()
        assert "Total Unrealized P&L**: $+100.00" in result
        assert "Total Open Holdings Value**: $1,100.00" in result
        assert "(no live quote)**: 2" in result
        assert "$+0.00" not in result.split("## Account Metrics")[0]

    def test_closed_trades_win_rate_and_realized_pl(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.open_trades_df.return_value = pd.DataFrame()
        fake_store.closed_trades_df.return_value = pd.DataFrame(
            {
                "side": ["long", "long"],
                "entry_price": [100.0, 100.0],
                "exit_price": [110.0, 90.0],
                "shares": [1.0, 1.0],
            }
        )
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.get_portfolio_summary()

        assert "Total Closed Trades**: 2" in result
        assert "Win Rate**: 50.0%" in result

    def test_exception_degrades_to_error_string(self, monkeypatch):
        import transactions_store

        def _raise():
            raise RuntimeError("db down")

        monkeypatch.setattr(transactions_store, "TransactionsStore", _raise)

        assert "Failed to retrieve portfolio summary" in srv.get_portfolio_summary()


# ---------------------------------------------------------------------------
# get_robinhood_account_snapshot
# ---------------------------------------------------------------------------


class TestGetRobinhoodAccountSnapshot:
    def _snapshot(self, *, positions=None, stale=False):
        import data.robinhood_portfolio as rhp

        fetched_at = datetime.now(timezone.utc) - (
            timedelta(hours=25) if stale else timedelta(hours=1)
        )
        return rhp.AccountSnapshot(
            positions=positions or {},
            buying_power=5000.0,
            total_equity=12000.0,
            total_dividends=15.5,
            fetched_at=fetched_at,
        )

    def _position(self, **overrides):
        import data.robinhood_portfolio as rhp

        defaults = dict(
            symbol="AAPL",
            quantity=10.0,
            average_cost=100.0,
            current_price=150.0,
            market_value=1500.0,
            unrealized_pl=500.0,
            unrealized_pl_pct=50.0,
            dividends_received=12.5,
            name="Apple Inc.",
        )
        defaults.update(overrides)
        return rhp.PortfolioPosition(**defaults)

    def test_never_forces_a_live_login(self, monkeypatch):
        """Regression: this tool must always call fetch_account_snapshot with
        force=False, allow_live_fetch=False -- it must never be able to spawn
        a device-approval login push on an agent's behalf."""
        import data.robinhood_portfolio as rhp

        calls = []

        def _fake_fetch(*args, **kwargs):
            calls.append((args, kwargs))
            return self._snapshot()

        monkeypatch.setattr(rhp, "fetch_account_snapshot", _fake_fetch)

        srv.get_robinhood_account_snapshot()

        assert len(calls) == 1
        args, kwargs = calls[0]
        assert kwargs.get("force") is False
        assert kwargs.get("allow_live_fetch") is False

    def test_no_cached_snapshot_degrades_honestly(self, monkeypatch):
        import data.robinhood_portfolio as rhp

        def _raise(*args, **kwargs):
            raise RuntimeError("no cache anywhere")

        monkeypatch.setattr(rhp, "fetch_account_snapshot", _raise)

        result = srv.get_robinhood_account_snapshot()

        assert "No cached Robinhood account snapshot is available" in result
        assert "never triggers a live login" in result
        # Never fabricates a number in the failure path.
        assert "$" not in result

    def test_empty_positions_renders_account_totals(self, monkeypatch):
        import data.robinhood_portfolio as rhp

        monkeypatch.setattr(
            rhp, "fetch_account_snapshot", lambda *a, **k: self._snapshot()
        )

        result = srv.get_robinhood_account_snapshot()

        assert "$12,000.00" in result  # total_equity
        assert "$5,000.00" in result  # buying_power
        assert "$15.50" in result  # total_dividends
        assert "No open positions." in result
        assert "Read-only" in result

    def test_positions_render_as_table(self, monkeypatch):
        import data.robinhood_portfolio as rhp

        snap = self._snapshot(positions={"AAPL": self._position()})
        monkeypatch.setattr(rhp, "fetch_account_snapshot", lambda *a, **k: snap)

        result = srv.get_robinhood_account_snapshot()

        assert "AAPL" in result
        assert "$1,500.00" in result  # market value
        assert "+$500.00" in result or "500.00" in result  # unrealized P&L

    def test_unpriced_position_renders_unavailable_not_crash(self, monkeypatch):
        """CONSTRAINT #4: an unpriced holding carries None value fields; the
        table says "unavailable" rather than raising on a None format."""
        import data.robinhood_portfolio as rhp

        unpriced = self._position(
            symbol="UNPX", current_price=None, market_value=None,
            unrealized_pl=None, unrealized_pl_pct=None, dividends_received=None,
        )
        snap = self._snapshot(positions={"UNPX": unpriced})
        monkeypatch.setattr(rhp, "fetch_account_snapshot", lambda *a, **k: snap)

        result = srv.get_robinhood_account_snapshot()

        assert "UNPX" in result
        assert "unavailable" in result
        assert "-100" not in result

    def test_unknown_account_totals_and_avg_cost_render_unavailable(self, monkeypatch):
        """CONSTRAINT #4: None equity / buying power / dividends / avg cost
        render "unavailable" instead of raising on a None money format."""
        import data.robinhood_portfolio as rhp

        snap = self._snapshot(positions={"AAPL": self._position(average_cost=None)})
        import dataclasses

        snap = dataclasses.replace(
            snap, total_equity=None, buying_power=None, total_dividends=None
        )
        monkeypatch.setattr(rhp, "fetch_account_snapshot", lambda *a, **k: snap)

        result = srv.get_robinhood_account_snapshot()

        assert "- **Total equity**: unavailable" in result
        assert "- **Buying power**: unavailable" in result
        assert "- **Total dividends received**: unavailable" in result
        assert "AAPL" in result
        assert "$0.00" not in result
        assert "$None" not in result

    def test_stale_snapshot_is_flagged(self, monkeypatch):
        import data.robinhood_portfolio as rhp

        snap = self._snapshot(stale=True)
        monkeypatch.setattr(rhp, "fetch_account_snapshot", lambda *a, **k: snap)

        result = srv.get_robinhood_account_snapshot()

        assert "STALE" in result


# ---------------------------------------------------------------------------
# read_platform_logs
# ---------------------------------------------------------------------------


class TestReadPlatformLogs:
    def test_nothing_present_returns_message(self, monkeypatch, tmp_path):
        # logs_subdir resolves via settings.LOCAL_DATA_ROOT / "logs" (Bucket 3
        # of the LOCAL_DATA_ROOT consolidation), not a CWD-relative "logs" dir
        # -- unpatched, this found the real, live daemon's actual
        # ~/.stockpy_local/logs/investyo.log instead of genuinely "nothing
        # present". Same isolation TestReadPlatformLogsFindsLogsSubdirectory
        # already applies below.
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        monkeypatch.setattr(srv._settings, "LOCAL_DATA_ROOT", tmp_path)
        assert "No execution logs found" in srv.read_platform_logs()

    def test_db_rows_rendered(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute(
            "CREATE TABLE ExecutionLogs (id INTEGER PRIMARY KEY, timestamp TEXT, status TEXT, "
            "ticker_count INTEGER, execution_time_seconds REAL, error_message TEXT)"
        )
        conn.execute(
            "INSERT INTO ExecutionLogs (timestamp, status, ticker_count, execution_time_seconds, error_message) "
            "VALUES ('2026-01-01', 'OK', 5, 1.23, NULL)"
        )
        conn.commit()
        conn.close()

        result = srv.read_platform_logs(lines=10)

        assert "Database Execution Logs" in result
        assert "OK" in result

    def test_log_file_contents_included(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        (tmp_path / "app.log").write_text("line1\nline2\nline3\n", encoding="utf-8")

        result = srv.read_platform_logs(lines=2)

        assert "app.log" in result
        assert "line2" in result
        assert "line3" in result


# ---------------------------------------------------------------------------
# get_universe_status
# ---------------------------------------------------------------------------


class TestGetUniverseStatus:
    def test_defaults_when_nothing_present(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        # `settings` is a process-wide singleton constructed once on first
        # import, not re-read per call -- whichever test imports it first
        # locks in whatever DEFAULT_TICKERS its real `.env` had at that
        # moment, regardless of this test's own chdir. Patch it explicitly
        # so the "nothing present" branch is deterministic instead of
        # depending on test-collection/import order.
        from settings import settings

        monkeypatch.setattr(settings, "DEFAULT_TICKERS", [])

        result = srv.get_universe_status()

        assert "AAPL" in result  # hardcoded default universe
        # No watch_rules.yaml at all -> the whole section is omitted (the
        # source only renders it when the file exists), not a "none
        # configured" message.
        assert "Active Watch Rules" not in result

    def test_reads_env_and_watch_rules_and_db(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        (tmp_path / ".env").write_text('DEFAULT_TICKERS=["NVDA"]\n', encoding="utf-8")
        (tmp_path / "watch_rules.yaml").write_text(
            yaml.safe_dump({"rules": [{"symbol": "NVDA", "alert_on": "conviction_above", "threshold": 0.9}]}),
            encoding="utf-8",
        )
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE DailySignals (id INTEGER)")
        # Fixed contract: the DB-metrics section counts the `trades` table
        # (TransactionsStore's real table name), NOT a `Transactions` table.
        conn.execute("CREATE TABLE trades (id INTEGER)")
        conn.execute("CREATE TABLE ExecutionLogs (id INTEGER)")
        conn.commit()
        conn.close()

        result = srv.get_universe_status()

        assert "NVDA" in result
        assert "conviction_above" in result
        assert "Daily Signals Table Rows**: 0" in result
        # The section rendered fully -> the trades-table query did not error out.
        assert "Error querying DB stats" not in result

    def test_queries_trades_table_not_transactions(self, monkeypatch, tmp_path):
        """Regression guard for the fixed contract: the DB-metrics section
        must query the real `trades` table. Seeding ONLY DailySignals /
        ExecutionLogs / trades (and NO `Transactions` table) must render the
        metrics without the old ``no such table: Transactions`` error."""
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        conn = sqlite3.connect("quant_platform.db")
        conn.execute("CREATE TABLE DailySignals (id INTEGER)")
        conn.execute("CREATE TABLE ExecutionLogs (id INTEGER)")
        conn.execute("CREATE TABLE trades (id INTEGER)")
        conn.commit()
        conn.close()

        result = srv.get_universe_status()

        assert "Daily Signals Table Rows**: 0" in result
        assert "Error querying DB stats" not in result
        assert "no such table" not in result.lower()


# ---------------------------------------------------------------------------
# Subprocess-wrapping tools
# ---------------------------------------------------------------------------


class TestTriggerDataEngineInProcess:
    """``trigger_data_engine`` is now IN-PROCESS: it fetches/refreshes bars via
    ``data.historical_store.HistoricalStore().get_bars(...)`` instead of shelling
    out to a nonexistent ``data_engine.py`` CLI entrypoint. Mock the store at its
    own module path (it is imported locally inside the tool body)."""

    def _bars(self):
        idx = pd.bdate_range("2024-01-01", periods=3)
        return pd.DataFrame(
            {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100}, index=idx
        )

    def test_success_fetches_bars_in_process(self, monkeypatch):
        import data.historical_store as hs_mod

        fake_store = MagicMock()
        fake_store.get_bars.return_value = self._bars()
        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda *a, **k: fake_store)

        result = srv.trigger_data_engine("aapl", "1D")

        assert isinstance(result, str) and result
        assert "AAPL" in result.upper()
        fake_store.get_bars.assert_called_once()
        # The symbol is threaded into get_bars (as a positional or keyword arg).
        call = fake_store.get_bars.call_args
        passed = [str(v).upper() for v in (list(call.args) + list(call.kwargs.values()))]
        assert "AAPL" in passed

    def test_empty_bars_does_not_raise(self, monkeypatch):
        import data.historical_store as hs_mod

        fake_store = MagicMock()
        fake_store.get_bars.return_value = pd.DataFrame()
        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda *a, **k: fake_store)

        result = srv.trigger_data_engine("ZZZZ")
        assert isinstance(result, str) and result  # dead-letter: a message, never a raise

    def test_store_exception_degrades_gracefully(self, monkeypatch):
        import data.historical_store as hs_mod

        fake_store = MagicMock()
        fake_store.get_bars.side_effect = RuntimeError("db locked")
        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda *a, **k: fake_store)

        result = srv.trigger_data_engine("AAPL")
        assert isinstance(result, str)
        low = result.lower()
        assert "error" in low or "fail" in low or "AAPL" in result.upper()


class TestRunPlatformTests:
    def test_success(self, monkeypatch):
        monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="5 passed", returncode=0))
        assert "Test suite passed successfully" in srv.run_platform_tests()

    def test_failure(self, monkeypatch):
        def _raise(*a, **k):
            raise subprocess.CalledProcessError(1, "pytest", output="1 failed", stderr="AssertionError")

        monkeypatch.setattr(subprocess, "run", _raise)
        result = srv.run_platform_tests()
        assert "Test suite failed" in result
        assert "AssertionError" in result

    def test_subprocess_run_called_with_900_second_timeout(self, monkeypatch):
        """2026-08 structural-timeout fix: run_platform_tests() must never
        block forever on a hung/runaway pytest invocation -- confirm the
        bounded 900s timeout is actually threaded into the subprocess.run
        call, not just documented."""
        captured = {}

        def _mock_run(*a, **k):
            captured.update(k)
            return SimpleNamespace(stdout="5 passed", returncode=0)

        monkeypatch.setattr(subprocess, "run", _mock_run)
        srv.run_platform_tests()

        assert captured.get("timeout") == 900

    def test_timeout_expired_degrades_to_message_instead_of_raising(self, monkeypatch):
        """A subprocess.TimeoutExpired (the suite genuinely hung past the
        900s bound) must degrade to an honest message, not propagate and
        crash the MCP tool call."""
        def _raise(*a, **k):
            raise subprocess.TimeoutExpired(cmd="pytest", timeout=900)

        monkeypatch.setattr(subprocess, "run", _raise)
        result = srv.run_platform_tests()

        assert result == "Test suite timed out after 900 seconds."

    def test_runs_pytest_via_this_interpreter_from_repo_root(self, monkeypatch):
        """Regression: the tool used to call a bare ``pytest`` looked up on
        PATH, which the MCP server's launcher does not include, so every call
        returned "pytest is not installed". It must run ``<this python> -m
        pytest`` from the repo root, offline-only, in parallel."""
        captured = {}

        def _mock_run(cmd, **k):
            captured["cmd"] = cmd
            captured.update(k)
            return SimpleNamespace(stdout="5 passed", returncode=0)

        monkeypatch.setattr(subprocess, "run", _mock_run)
        srv.run_platform_tests()

        assert captured["cmd"][:3] == [sys.executable, "-m", "pytest"]
        assert "not network and not slow" in captured["cmd"]
        assert "-n" in captured["cmd"]
        assert captured["cwd"] == srv._REPO_ROOT
        for var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_THREAD_LIMIT"):
            assert captured["env"][var] == "1", var


class TestRunBugHunter:
    def test_success(self, monkeypatch):
        captured = {}
        def _mock_run(cmd, **k):
            captured["cmd"] = cmd
            return type("Obj", (object,), {"stdout": "Bug hunter pass", "returncode": 0})()
            
        monkeypatch.setattr(subprocess, "run", _mock_run)
        res = srv.run_bug_hunter(quick=True, fail_on="CRITICAL")
        assert "Bug Hunter completed successfully (PASS)" in res
        assert "Bug hunter pass" in res
        assert "--quick" in captured["cmd"]
        assert "--fail-on" in captured["cmd"]
        assert "CRITICAL" in captured["cmd"]

    def test_failure(self, monkeypatch):
        def _raise(*a, **k):
            raise subprocess.CalledProcessError(1, ["python", "scripts/bug_hunter.py"], output="fail", stderr="err")

        monkeypatch.setattr(subprocess, "run", _raise)
        res = srv.run_bug_hunter()
        assert "Bug Hunter found issues (FAIL" in res
        assert "err" in res


class TestListJulesSources:
    def test_success(self, monkeypatch):
        import data.jules_client as jules_mod

        fake_sources = {
            "sources": [
                {"name": "sources/github/acme/widgets", "githubRepo": {"owner": "acme", "repo": "widgets"}},
            ]
        }
        monkeypatch.setattr(jules_mod, "list_sources", lambda: fake_sources)

        result = srv.list_jules_sources()

        assert "acme/widgets" in result
        assert "sources/github/acme/widgets" in result

    def test_unavailable_returns_string_not_exception(self, monkeypatch):
        import data.jules_client as jules_mod

        def _raise():
            raise jules_mod.JulesUnavailable("boom")

        monkeypatch.setattr(jules_mod, "list_sources", _raise)

        result = srv.list_jules_sources()

        assert "boom" in result


class TestRequestJulesDispatchApproval:
    def test_success_returns_token(self, monkeypatch):
        import data.jules_client as jules_mod

        fake_result = {
            "approval_token": "tok-abc123",
            "prompt_hash": "deadbeef" * 8,
            "expires_at": 1893456000.0,
        }
        monkeypatch.setattr(jules_mod, "request_dispatch_approval", lambda *a, **k: fake_result)

        result = srv.request_jules_dispatch_approval(
            prompt="fix the bug",
            title="Fix bug",
            source="sources/github/acme/widgets",
            branch="main",
        )

        assert "tok-abc123" in result
        assert "Approval recorded" in result

    def test_unavailable_returns_string_not_exception(self, monkeypatch):
        import data.jules_client as jules_mod

        def _raise(*a, **k):
            raise jules_mod.JulesUnavailable("disk full")

        monkeypatch.setattr(jules_mod, "request_dispatch_approval", _raise)

        result = srv.request_jules_dispatch_approval(
            prompt="fix the bug",
            title="Fix bug",
            source="sources/github/acme/widgets",
            branch="main",
        )

        assert "disk full" in result


class TestDispatchJulesTask:
    def test_approval_token_passed_through_to_dispatch_session(self, monkeypatch):
        import data.jules_client as jules_mod

        captured = {}

        def _dispatch(**k):
            captured.update(k)
            return {"name": "sessions/abc123"}

        monkeypatch.setattr(jules_mod, "dispatch_session", _dispatch)

        srv.dispatch_jules_task(
            prompt="fix the bug",
            title="Fix bug",
            source="sources/github/acme/widgets",
            branch="main",
            confirm=True,
            approval_token="tok-abc123",
        )

        assert captured["approval_token"] == "tok-abc123"

    def test_empty_approval_token_passed_as_none(self, monkeypatch):
        import data.jules_client as jules_mod

        captured = {}

        def _dispatch(**k):
            captured.update(k)
            return {"name": "sessions/abc123"}

        monkeypatch.setattr(jules_mod, "dispatch_session", _dispatch)

        srv.dispatch_jules_task(
            prompt="fix the bug",
            title="Fix bug",
            source="sources/github/acme/widgets",
            branch="main",
            confirm=True,
        )

        assert captured["approval_token"] is None

    def test_confirm_false_does_not_dispatch(self, monkeypatch):
        import data.jules_client as jules_mod

        called = {"count": 0}

        def _dispatch(*a, **k):
            called["count"] += 1
            return {}

        monkeypatch.setattr(jules_mod, "dispatch_session", _dispatch)

        result = srv.dispatch_jules_task(
            prompt="fix the bug",
            title="Fix bug",
            source="sources/github/acme/widgets",
            branch="main",
            confirm=False,
        )

        assert "confirmation required" in result
        assert called["count"] == 0

    def test_confirm_true_success(self, monkeypatch):
        import data.jules_client as jules_mod

        fake_result = {"name": "sessions/abc123"}
        monkeypatch.setattr(jules_mod, "dispatch_session", lambda **k: fake_result)

        result = srv.dispatch_jules_task(
            prompt="fix the bug",
            title="Fix bug",
            source="sources/github/acme/widgets",
            branch="main",
            confirm=True,
        )

        assert "sessions/abc123" in result
        assert "dispatched successfully" in result

    def test_confirm_true_unavailable_returns_string_not_exception(self, monkeypatch):
        import data.jules_client as jules_mod

        def _raise(**k):
            raise jules_mod.JulesUnavailable("nope")

        monkeypatch.setattr(jules_mod, "dispatch_session", _raise)

        result = srv.dispatch_jules_task(
            prompt="fix the bug",
            title="Fix bug",
            source="sources/github/acme/widgets",
            branch="main",
            confirm=True,
        )

        assert "nope" in result


class TestTriggerEdgarBackfillTimeoutPattern:
    def test_success(self, monkeypatch):
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="done", stderr="", returncode=0)
        )
        assert "completed successfully" in srv.trigger_edgar_backfill("AAPL")

    def test_nonzero_exit(self, monkeypatch):
        monkeypatch.setattr(
            subprocess, "run", lambda *a, **k: SimpleNamespace(stdout="", stderr="oops", returncode=2)
        )
        result = srv.trigger_edgar_backfill()
        assert "exited with code 2" in result

    def test_timeout(self, monkeypatch):
        def _raise(*a, **k):
            raise subprocess.TimeoutExpired(cmd="x", timeout=600)

        monkeypatch.setattr(subprocess, "run", _raise)
        assert "timed out" in srv.trigger_edgar_backfill()

    def test_all_tickers_resolves_universe_and_passes_tickers(self, monkeypatch, tmp_path):
        # Fixed contract: "all" is RESOLVED to the real universe and --tickers is
        # ALWAYS passed (the old code silently omitted the flag, which made the
        # backfill script default to backfilling nothing). chdir to an empty
        # tmp_path so the resolver falls back to its hardcoded default universe
        # rather than reading the repo's real .env.
        monkeypatch.chdir(tmp_path)
        captured = {}

        def _fake_run(cmd, **k):
            captured["cmd"] = cmd
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        monkeypatch.setattr(subprocess, "run", _fake_run)
        srv.trigger_edgar_backfill(tickers="all")

        assert "--tickers" in captured["cmd"]
        idx = captured["cmd"].index("--tickers")
        # At least one resolved ticker follows the flag.
        assert len(captured["cmd"]) > idx + 1

    def test_specific_tickers_included(self, monkeypatch):
        captured = {}

        def _fake_run(cmd, **k):
            captured["cmd"] = cmd
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        monkeypatch.setattr(subprocess, "run", _fake_run)
        srv.trigger_edgar_backfill(tickers="aapl,msft")

        # backfill_edgar_fundamentals.py's --tickers takes ONE comma-joined
        # string (it does `args.tickers.split(",")` internally), not nargs='+'.
        idx = captured["cmd"].index("--tickers")
        assert captured["cmd"][idx + 1] == "AAPL,MSFT"


class _FakeCycleClock:
    """Deterministic stand-in for ``srv._cycle_clock`` / ``srv._cycle_sleep``:
    sleeping just advances the clock, so the tool's polling loop runs instantly
    and the deadline logic is exercised for real."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


_RUN_STARTED = datetime(2026, 10, 11, 12, 0, 0, 123456, tzinfo=timezone.utc)


def _run_status(state, *, started_at=None, error=None, mode="full", reason="manual", run_id="run-1"):
    """A run record in the exact shape ``api/control_api.py::_serialize_run`` emits
    (``started_at`` is ``datetime.isoformat()`` of a UTC-aware datetime)."""
    return {
        "run_id": run_id,
        "state": state,
        "mode": mode,
        "started_at": (started_at or _RUN_STARTED).isoformat(),
        "finished_at": None if state in ("queued", "running") else _RUN_STARTED.isoformat(),
        "duration_seconds": None,
        "error": error,
        "reason": reason,
        "progress": None,
    }


class TestGenerateHtmlReport:
    """``generate_html_report`` triggers a FULL daemon cycle and only reports
    ``daily_report_dashboard.html`` as fresh when the file itself is newer than
    the run's start. Everything external is patched: ``trigger_run`` /
    ``get_run_status`` / ``get_latest_run`` on ``shared.daemon_client``, the
    module's clock/sleep, and ``subprocess`` (which must never be touched)."""

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        from settings import settings
        from shared import daemon_client as dc

        self.dc = dc
        self.out = tmp_path
        self.report = tmp_path / "daily_report_dashboard.html"
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)

        self.clock = _FakeCycleClock()
        monkeypatch.setattr(srv, "_cycle_clock", self.clock.clock)
        monkeypatch.setattr(srv, "_cycle_sleep", self.clock.sleep)

        # The old implementation shelled out to `python main.py`; nothing in the
        # new one may spawn a process.
        def _no_subprocess(*a, **k):
            raise AssertionError(f"generate_html_report must not use subprocess: {a!r}")

        for name in ("run", "Popen", "call", "check_call", "check_output"):
            monkeypatch.setattr(subprocess, name, _no_subprocess)

        # Default every daemon_client call to "unexpected": each test installs
        # exactly the ones it expects (an unplanned call raises, and the tool
        # surfaces that as "Report generation failed", failing the assertion).
        def _unexpected(name):
            def _f(*a, **k):
                raise AssertionError(f"unexpected daemon_client.{name}{a!r}")

            return _f

        self.trigger_calls = 0
        self.status_calls = []
        for name in ("trigger_run", "get_run_status", "get_latest_run"):
            monkeypatch.setattr(dc, name, _unexpected(name))
        self.monkeypatch = monkeypatch

    # -- helpers ----------------------------------------------------------
    def _install(self, trigger, statuses=(), latest=None):
        """*statuses*: successive get_run_status() results; the last repeats."""
        seq = list(statuses)

        def _trigger(*a, **k):
            self.trigger_calls += 1
            return trigger

        def _status(run_id, *a, **k):
            self.status_calls.append(run_id)
            return seq.pop(0) if len(seq) > 1 else (seq[0] if seq else None)

        self.monkeypatch.setattr(self.dc, "trigger_run", _trigger)
        self.monkeypatch.setattr(self.dc, "get_run_status", _status)
        self.monkeypatch.setattr(self.dc, "get_latest_run", lambda *a, **k: latest)

    def _accepted(self, run_id="run-1"):
        return self.dc.TriggerResponse(ok=True, run_id=run_id, state="queued", error=None)

    def _refused(self, error, **kw):
        return self.dc.TriggerResponse(ok=False, run_id=None, state=None, error=error, **kw)

    def _write_report(self, offset_seconds):
        """Write the dashboard with an mtime *offset_seconds* from the run start."""
        self.report.write_text("<html>dashboard</html>", encoding="utf-8")
        ts = _RUN_STARTED.timestamp() + offset_seconds
        os.utime(self.report, (ts, ts))

    # -- success ----------------------------------------------------------
    def test_success_with_fresh_dashboard(self):
        self._write_report(+30)
        self._install(self._accepted(), [_run_status("succeeded")])

        result = srv.generate_html_report("port-1")

        assert "succeeded" in result and "report was refreshed" in result
        assert str(self.report) in result
        assert "not refreshed" not in result
        assert "port-1" in result  # the ignored portfolio_id is disclosed
        assert "run mode not reported" not in result  # mode "full" was reported
        # Since the synthetic-data gate a synthetic cycle renders no report, so a
        # refreshed report carries no "cannot detect synthetic data" caution.
        assert "cannot detect" not in result and "synthetic" not in result.lower()
        assert self.trigger_calls == 1
        assert self.status_calls == ["run-1"]

    def test_polls_until_terminal_with_patched_sleep(self):
        self._write_report(+30)
        self._install(
            self._accepted(),
            [_run_status("queued"), _run_status("running"), _run_status("succeeded")],
        )

        result = srv.generate_html_report("p")

        assert "report was refreshed" in result
        assert self.status_calls == ["run-1"] * 3
        assert self.clock.sleeps == [srv._REPORT_CYCLE_POLL_INTERVAL_SECONDS] * 2

    def test_file_written_exactly_at_started_at_counts_as_fresh(self):
        self._write_report(0)
        self._install(self._accepted(), [_run_status("succeeded")])
        assert "report was refreshed" in srv.generate_html_report("p")

    def test_succeeded_but_dashboard_older_than_started_at_is_not_fresh(self):
        self._write_report(-30)
        self._install(self._accepted(), [_run_status("succeeded")])

        result = srv.generate_html_report("p")

        assert "finished but report not refreshed" in result
        assert "kill switch, stopped cycle" in result
        assert "Advisory paused by kill-switch sentinel" in result  # points at the real log line
        assert "NOT reported as fresh" in result
        assert "report was refreshed" not in result
        # The synthetic-data gate skips the report, so synthetic data is one of
        # the possible causes offered, with the log line to look for.
        assert "synthetic MockDataEngine data" in result
        assert "'SYNTHETIC DATA'" in result

    def test_succeeded_but_dashboard_missing_is_not_fresh(self):
        # A stale legacy daily_report.html must never stand in for the dashboard.
        (self.out / "daily_report.html").write_text("<html>old</html>", encoding="utf-8")
        self._install(self._accepted(), [_run_status("succeeded")])

        result = srv.generate_html_report("p")

        assert "finished but report not refreshed" in result
        assert "does not exist" in result
        assert "report was refreshed" not in result
        assert "synthetic MockDataEngine data" in result  # one of the possible causes

    @pytest.mark.parametrize("file_state", ["fresh_mtime", "stale", "missing"])
    def test_synthetic_run_is_named_and_never_credited_with_the_report(self, file_state):
        # The run is "succeeded" (GET /status contract) but its progress message
        # carries the synthetic-data gate's note: whatever file is there is NOT
        # this run's, even one whose mtime is newer than started_at.
        from pipeline.synthetic_gate import REASON_MOCK_ENGINE, synthetic_progress_message

        if file_state == "fresh_mtime":
            self._write_report(+30)
        elif file_state == "stale":
            self._write_report(-30)
        status = _run_status("succeeded")
        status["progress"] = {"state": "succeeded", "message": synthetic_progress_message(REASON_MOCK_ENGINE)}
        self._install(self._accepted(), [status])

        result = srv.generate_html_report("p")

        assert "finished but report not refreshed" in result
        assert "ran on synthetic data" in result and "by design wrote no report" in result
        assert "MockDataEngine" in result and "FRED_API_KEY" in result
        assert "NOT reported as fresh" in result
        assert "report was refreshed" not in result

    def test_non_synthetic_progress_message_is_ignored(self):
        self._write_report(+30)
        status = _run_status("succeeded")
        status["progress"] = {"state": "succeeded", "message": "succeeded"}
        self._install(self._accepted(), [status])
        assert "report was refreshed" in srv.generate_html_report("p")

    # -- run mode (V2) ----------------------------------------------------
    @pytest.mark.parametrize("mode", ["data", "metrics"])
    @pytest.mark.parametrize("file_state", ["fresh_mtime", "missing"])
    def test_non_full_mode_run_never_counts_as_refreshed(self, mode, file_state):
        # A 409 attach can land on a data-only / metrics-only run. Those never render
        # the dashboard, so even a file whose mtime is newer than started_at (written
        # by something else) must not be credited to this run.
        if file_state == "fresh_mtime":
            self._write_report(+30)
        self._install(self._accepted(), [_run_status("succeeded", mode=mode)])

        result = srv.generate_html_report("p")

        assert f"'{mode}' run (not a full cycle)" in result
        assert "does not render the dashboard" in result
        assert "NOT refreshed by it" in result
        assert "Trigger a full cycle" in result
        assert "report was refreshed" not in result
        assert "Synthetic (MockDataEngine)" not in result  # no freshness caution on a non-claim

    def test_non_full_mode_attach_names_the_run_and_the_attach(self):
        self._write_report(+30)
        self._install(
            self._refused("already_running", existing_run_id="run-data"),
            [_run_status("succeeded", mode="data", run_id="run-data")],
        )
        result = srv.generate_html_report("p")
        assert "run-data" in result and "attached" in result
        assert "'data' run (not a full cycle)" in result
        assert "report was refreshed" not in result

    def test_full_mode_run_is_credited_without_a_mode_flag(self):
        self._write_report(+30)
        self._install(self._accepted(), [_run_status("succeeded", mode="full")])
        result = srv.generate_html_report("p")
        assert "report was refreshed" in result
        assert "run mode not reported" not in result

    @pytest.mark.parametrize("missing", ["absent", "none", "empty"])
    def test_missing_mode_is_not_defaulted_but_flagged(self, missing):
        self._write_report(+30)
        status = _run_status("succeeded")
        if missing == "absent":
            del status["mode"]
        elif missing == "none":
            status["mode"] = None
        else:
            status["mode"] = ""
        self._install(self._accepted(), [status])

        result = srv.generate_html_report("p")

        # The mtime check still decides freshness, but the success text must not
        # pretend the run was known to be a full cycle.
        assert "report was refreshed" in result
        assert "(run mode not reported)" in result

    def test_missing_mode_with_stale_file_is_still_not_fresh(self):
        self._write_report(-30)
        status = _run_status("succeeded")
        del status["mode"]
        self._install(self._accepted(), [status])
        result = srv.generate_html_report("p")
        assert "finished but report not refreshed" in result
        assert "report was refreshed" not in result

    @pytest.mark.parametrize("started_at", [None, "", "not-a-timestamp", 12345])
    def test_unreadable_started_at_is_never_reported_as_fresh(self, started_at):
        self._write_report(+30)
        status = _run_status("succeeded")
        status["started_at"] = started_at
        self._install(self._accepted(), [status])

        result = srv.generate_html_report("p")

        assert "cannot be verified" in result
        assert "Not reporting it as fresh" in result
        assert "report was refreshed" not in result

    def test_parse_run_started_at_formats(self):
        parse = srv._parse_run_started_at
        expected = _RUN_STARTED.timestamp()
        # the real Control API format: datetime.isoformat() of a UTC-aware value
        assert parse(_RUN_STARTED.isoformat()) == expected
        assert parse("2026-10-11T12:00:00.123456Z") == expected
        # a non-UTC offset is converted, not read as UTC
        assert parse("2026-10-11T14:00:00.123456+02:00") == expected
        # naive values are read as UTC (the daemon only emits UTC)
        assert parse("2026-10-11T12:00:00.123456") == expected
        for bad in (None, "", "  ", "yesterday", 0):
            assert parse(bad) is None

    # -- attach on 409 ----------------------------------------------------
    def test_already_running_attaches_to_existing_run(self):
        self._write_report(+30)
        self._install(
            self._refused("already_running", existing_run_id="run-live"),
            [_run_status("succeeded", run_id="run-live")],
        )

        result = srv.generate_html_report("p")

        assert self.trigger_calls == 1
        assert self.status_calls == ["run-live"]
        assert "run-live" in result and "attached" in result
        assert "report was refreshed" in result

    def test_already_running_without_run_id_falls_back_to_latest_run(self):
        # The Control API nests the 409 body under "detail", so a real
        # existing_run_id can arrive as None; GET /run/latest names the in-flight run.
        self._write_report(+30)
        self._install(
            self._refused("already_running", existing_run_id=None),
            [_run_status("succeeded", run_id="run-latest")],
            latest=_run_status("running", run_id="run-latest"),
        )

        result = srv.generate_html_report("p")

        assert self.status_calls == ["run-latest"]
        assert "report was refreshed" in result

    @pytest.mark.parametrize(
        "latest",
        [None, _run_status("succeeded", run_id="run-done"), {"state": "running"}],
    )
    def test_already_running_without_any_verifiable_run_id_is_honest(self, latest):
        self._install(self._refused("already_running", existing_run_id=None), latest=latest)

        result = srv.generate_html_report("p")

        assert "run id could not be determined" in result
        assert "Report NOT generated" in result
        assert self.status_calls == []

    # -- trigger refusals -------------------------------------------------
    @pytest.mark.parametrize(
        "error, kwargs, expected",
        [
            (
                "kill_switch_active",
                {"kill_switch_reason": "manual halt"},
                ["kill switch is active", "HTTP 423", "Kill-switch reason: manual halt"],
            ),
            (
                "kill_switch_active",
                {"kill_switch_reason": None},
                ["kill switch is active", "Kill-switch reason: not reported by the daemon"],
            ),
            ("command_disabled", {}, ["HTTP 403", "ORCHESTRATOR_DAEMON_TOKEN", "not configured"]),
            ("unauthorized", {}, ["HTTP 401", "ORCHESTRATOR_DAEMON_TOKEN", "does not match"]),
            (
                "unavailable",
                {},
                ["HTTP 503", "daemon is not available", "python -m desktop.orchestrator_daemon"],
            ),
            (
                "network_error",
                {},
                [
                    "no cycle was confirmed started",
                    "could not reach",
                    "127.0.0.1:",
                    "connection refused, timeout or unreadable reply",
                    "most likely cause is that the daemon is not running",
                    "python -m desktop.orchestrator_daemon",
                    "may still have started a cycle",
                ],
            ),
            ("unexpected_response", {}, ["unexpected response", "unexpected_response"]),
        ],
    )
    def test_trigger_refusals_give_specific_messages(self, error, kwargs, expected):
        self._install(self._refused(error, **kwargs))

        result = srv.generate_html_report("p")

        assert result.startswith("Report NOT generated")
        for fragment in expected:
            assert fragment in result, (fragment, result)
        if error == "network_error":
            # A client-side timeout can follow a daemon that DID accept the run.
            assert "No cycle was started" not in result
        assert self.status_calls == []  # nothing to poll when no cycle started

    def test_trigger_ok_without_run_id_is_reported(self):
        self._install(self.dc.TriggerResponse(ok=True, run_id=None, state="queued", error=None))
        result = srv.generate_html_report("p")
        assert "no run id" in result
        assert self.status_calls == []

    def test_trigger_exception_is_caught(self):
        def _boom(*a, **k):
            raise RuntimeError("daemon client exploded")

        self.monkeypatch.setattr(self.dc, "trigger_run", _boom)
        assert srv.generate_html_report("p") == "Report generation failed: daemon client exploded"

    # -- failed run -------------------------------------------------------
    def test_failed_run_surfaces_error_and_reason(self):
        self._write_report(+30)  # even a fresh-looking file must not be reported
        self._install(
            self._accepted(),
            [_run_status("failed", error="PipelineFatalError: no data", reason="manual")],
        )

        result = srv.generate_html_report("p")

        assert "FAILED" in result
        assert "PipelineFatalError: no data" in result
        assert "trigger reason: manual" in result
        # Not "predates it": a timed-out snapshot step's worker thread can still
        # write the file later, so the tool only says it was not confirmed.
        assert "was not confirmed refreshed by this run" in result
        assert "predates" not in result
        assert "report was refreshed" not in result

    def test_failed_run_without_error_detail_says_so(self):
        self._install(self._accepted(), [_run_status("failed", error=None)])
        assert "no error detail reported" in srv.generate_html_report("p")

    # -- deadline / unreadable status ------------------------------------
    def test_deadline_exceeded_names_run_and_says_still_running(self):
        self.monkeypatch.setattr(srv, "_REPORT_CYCLE_DEADLINE_SECONDS", 20.0)
        self.monkeypatch.setattr(srv, "_REPORT_CYCLE_POLL_INTERVAL_SECONDS", 5.0)
        self._write_report(+30)  # an existing file must not be passed off as fresh
        self._install(self._accepted("run-slow"), [_run_status("running", run_id="run-slow")])

        result = srv.generate_html_report("p")

        assert "run-slow" in result
        assert "still running after 20s" in result
        assert "NOT been refreshed yet" in result
        assert "report was refreshed" not in result
        assert len(self.status_calls) == 5  # t = 0, 5, 10, 15, 20
        assert sum(self.clock.sleeps) == 20.0

    def test_final_sleep_is_clamped_to_the_remaining_budget(self):
        self.monkeypatch.setattr(srv, "_REPORT_CYCLE_DEADLINE_SECONDS", 12.0)
        self.monkeypatch.setattr(srv, "_REPORT_CYCLE_POLL_INTERVAL_SECONDS", 5.0)
        self._install(self._accepted(), [_run_status("running")])
        srv.generate_html_report("p")
        assert self.clock.sleeps == [5.0, 5.0, 2.0]

    def test_transient_unreadable_status_is_tolerated(self):
        self._write_report(+30)
        self._install(
            self._accepted(),
            [None, None, _run_status("running"), None, _run_status("succeeded")],
        )

        result = srv.generate_html_report("p")

        assert "report was refreshed" in result
        assert len(self.status_calls) == 5

    @pytest.mark.parametrize("state", ["mystery", "cancelled", "SUCCEEDED", 7])
    def test_unrecognised_state_is_reported_as_such(self, state):
        self._write_report(+30)
        self._install(self._accepted(), [{"state": state, "run_id": "run-1"}])

        result = srv.generate_html_report("p")

        assert "unrecognised run state" in result
        assert repr(str(state)) in result  # the offending value is shown
        assert "expected queued, running, succeeded or failed" in result
        assert "report was refreshed" not in result
        # It is a contract mismatch, not an outage: no stopped-daemon / token blame,
        # and no waiting out the unreadable-poll budget.
        assert "STATE_API_TOKEN" not in result and "daemon stopped" not in result
        assert "Could not read the status" not in result
        assert self.status_calls == ["run-1"]
        assert self.clock.sleeps == []

    def test_unrecognised_state_after_normal_polls_names_the_run(self):
        self._install(
            self._accepted(),
            [_run_status("running"), {"state": "mystery", "run_id": "run-1"}],
        )
        result = srv.generate_html_report("p")
        assert result.startswith("Daemon cycle run-1")
        assert "'mystery'" in result
        assert len(self.status_calls) == 2

    @pytest.mark.parametrize("bad", [{}, {"run_id": "run-1"}, {"state": None}, {"state": ""}, "oops"])
    def test_missing_or_blank_state_still_counts_as_unreadable(self, bad):
        self._install(self._accepted(), [bad])
        result = srv.generate_html_report("p")
        assert "Could not read the status" in result
        assert "unrecognised run state" not in result

    def test_permanently_unreadable_status_stops_waiting_early(self):
        self._write_report(+30)  # again: must not be reported as fresh
        self._install(self._accepted(), [None])

        result = srv.generate_html_report("p")

        n = srv._REPORT_CYCLE_MAX_UNREADABLE_POLLS
        assert len(self.status_calls) == n
        assert len(self.clock.sleeps) == n - 1
        assert self.clock.now < srv._REPORT_CYCLE_DEADLINE_SECONDS  # did not burn the deadline
        assert "Could not read the status of daemon cycle run-1" in result
        assert "STATE_API_TOKEN" in result and "ORCHESTRATOR_DAEMON_TOKEN" in result
        assert "report was refreshed" not in result

    # -- no main.py / no mode dependence ---------------------------------
    @pytest.mark.parametrize("mode", ["off", "shadow", "primary"])
    def test_behaviour_does_not_depend_on_agentic_queue_mode(self, mode):
        from settings import settings

        self.monkeypatch.setattr(settings, "DAEMON_AGENTIC_QUEUE_MODE", mode, raising=False)
        self._write_report(+30)
        self._install(self._accepted(), [_run_status("succeeded")])

        result = srv.generate_html_report("p")

        # No early-return pointer in primary: a cycle was really triggered.
        assert self.trigger_calls == 1
        assert "report was refreshed" in result
        assert "retired" not in result

    def test_does_not_shell_out_to_main_py(self):
        import inspect

        # The autouse fixture makes any subprocess call raise; additionally pin
        # the source so a regression cannot reintroduce the shell-out quietly.
        for fn in (
            srv.generate_html_report,
            srv._wait_for_daemon_run,
            srv._describe_report_trigger_failure,
            srv._inflight_daemon_run_id,
        ):
            src = inspect.getsource(fn)
            assert "subprocess" not in src, fn.__name__
            assert "sys.executable" not in src, fn.__name__

    def test_docstring_discloses_full_cycle_side_effects(self):
        doc = srv.generate_html_report.__doc__
        for fragment in (
            "FULL orchestrator-daemon cycle",
            "state_snapshot.json",
            "execution queue",
            "DAEMON_AGENTIC_QUEUE_MODE=primary",
            "paper orders",
            "ADVISORY_ONLY=false",
            "ORCHESTRATOR_DAEMON_TOKEN",
            "daily_report_dashboard.html",
            # synthetic-data cycles: succeeded, but no report (the gate)
            "synthetic MockDataEngine data",
            "still counts as succeeded but by design renders no report",
            "not flag as synthetic",
            # non-full runs are never credited with the report
            "data-only or metrics-only",
        ):
            assert fragment in doc, fragment
        assert "LIMITATION - synthetic data is NOT detected" not in doc


class TestOperatorHintsDoNotMentionMainPy:
    """The retired ``main.py`` entrypoint must not be recommended by tool hints."""

    def test_robinhood_snapshot_hint_points_at_settings_brokers(self, monkeypatch):
        import data.robinhood_portfolio as rp

        def _raise(*a, **k):
            raise RuntimeError("no cache")

        monkeypatch.setattr(rp, "fetch_account_snapshot", _raise)

        result = srv.get_robinhood_account_snapshot()

        assert "Open Settings → Brokers and press Refresh" in result
        assert "ROBINHOOD_SCHEDULED_LOGIN_ENABLED" in result
        assert "main.py" not in result and "--refresh-account" not in result
        assert "main.py" not in srv.get_robinhood_account_snapshot.__doc__

    def test_regime_status_hint_points_at_the_daemon(self, monkeypatch, tmp_path):
        import execution.kill_switch as ks_mod
        from settings import settings

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)  # no state_snapshot.json
        fake_ks = MagicMock()
        fake_ks.is_active.return_value = False
        monkeypatch.setattr(ks_mod, "GlobalKillSwitch", lambda *a, **k: fake_ks)

        result = srv.get_regime_status()

        assert "State snapshot unavailable" in result
        assert "Trigger a cycle with POST /run" in result
        assert "python -m desktop.orchestrator_daemon" in result
        assert "main.py" not in result


class TestRemainingSubprocessToolsArgv:
    """Lighter-touch tests for the tools that REMAIN subprocess-wrapping:
    verify the constructed argv is correct and that a nonzero exit
    produces a readable failure string, without re-deriving the full
    exception-branch matrix already covered above for the pattern.

    (``trigger_forecasting`` / ``trigger_macro_engine`` / ``trigger_full_pipeline``
    became in-process and now have their own dedicated classes below.)"""

    def test_run_validation_harness(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            subprocess,
            "run",
            _capturing_run(captured, SimpleNamespace(stdout="Sharpe: 1.2", returncode=0)),
        )
        result = srv.run_validation_harness("my_strat", "2020-01-01", "2021-01-01")
        assert "my_strat" in result
        # Fixed contract: the flag is --strategies (plural), not --strategy.
        assert "--strategies" in captured["cmd"]
        assert "--strategy" not in captured["cmd"]
        idx = captured["cmd"].index("--strategies")
        assert captured["cmd"][idx + 1] == "my_strat"

    @pytest.mark.parametrize("name", ["default", "all", ""])
    def test_run_validation_harness_all_omits_strategies_flag(self, monkeypatch, name):
        # "default"/"all"/empty means "validate everything" -> --strategies omitted.
        captured = {}
        monkeypatch.setattr(
            subprocess,
            "run",
            _capturing_run(captured, SimpleNamespace(stdout="ok", returncode=0)),
        )
        srv.run_validation_harness(name, "2020-01-01", "2021-01-01")
        assert "--strategies" not in captured["cmd"]

    def test_run_validation_harness_json_last_line_fenced(self, monkeypatch):
        # Real scripts.refresh_validations --json output: table, then one JSON line at the end
        mock_stdout = "Some table header\nSome table row\n" + '{"real_json": true, "pbo": 0.1}'
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **k: SimpleNamespace(stdout=mock_stdout, returncode=0)
        )
        result = srv.run_validation_harness("my_strat", "2020-01-01", "2021-01-01")
        # Should fence only the JSON part
        assert "Some table header\nSome table row\n\n```json\n" in result
        assert '{"real_json": true, "pbo": 0.1}\n```' in result

    def test_run_validation_harness_invalid_json_last_line_unfenced(self, monkeypatch):
        # If the last line isn't valid JSON, it should not crash and just return plain text
        mock_stdout = "Some table header\nSome table row\nNot JSON at all"
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda cmd, **k: SimpleNamespace(stdout=mock_stdout, returncode=0)
        )
        result = srv.run_validation_harness("my_strat", "2020-01-01", "2021-01-01")
        # Should NOT fence anything
        assert "```json" not in result
        assert "Not JSON at all" in result


    def test_compare_strategies(self, monkeypatch):
        calls = []

        def _fake_run(cmd, **k):
            calls.append(list(cmd))
            return SimpleNamespace(stdout="metrics", returncode=0)

        monkeypatch.setattr(subprocess, "run", _fake_run)
        result = srv.compare_strategies("strat_a", "strat_b")
        assert "strat_a vs strat_b" in result
        assert "## strat_a" in result and "## strat_b" in result
        # Fixed contract: --strategies (plural) + --json; NEVER --strategy / --json-output.
        flat = [tok for cmd in calls for tok in cmd]
        assert "--strategies" in flat
        assert "--json" in flat
        assert "--strategy" not in flat
        assert "--json-output" not in flat

    def test_trigger_model_retraining_all(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            subprocess,
            "run",
            _capturing_run(captured, SimpleNamespace(stdout="retrained", returncode=0)),
        )
        result = srv.trigger_model_retraining()
        assert "Model Retraining Complete" in result
        assert "--model" not in captured["cmd"]

    def test_trigger_model_retraining_specific(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            subprocess,
            "run",
            _capturing_run(captured, SimpleNamespace(stdout="", returncode=0)),
        )
        srv.trigger_model_retraining("lgbm_ranker")
        idx = captured["cmd"].index("--model")
        assert captured["cmd"][idx + 1] == "lgbm_ranker"


# ---------------------------------------------------------------------------
# In-process migrations: trigger_forecasting / trigger_macro_engine /
# trigger_full_pipeline. These no longer shell to a nonexistent CLI; they call
# the engines directly. Mock at the engine's OWN module path (imported locally
# inside each tool body).
# ---------------------------------------------------------------------------


def _fake_macro_engine():
    """A MacroEngine stand-in whose likely accessor methods all return a
    numerically-formattable macro DTO, so whichever one the tool calls renders
    without a TypeError. The exact method name is an impl detail we don't pin."""
    fake_dto = SimpleNamespace(
        market_regime="RISK ON",
        vix=15.0,
        sahm_rule_indicator=0.1,
        sahm_rule=0.1,
        yield_curve_spread=0.5,
        yield_curve=0.5,
        high_yield_oas=3.0,
        credit_spread=3.0,
        real_yield=1.0,
        killSwitch=False,
        hmm_risk_on_probability=0.7,
    )
    engine = MagicMock()
    for name in (
        "analyze",
        "run",
        "get_macro_dto",
        "build_macro_dto",
        "_build_macro_dto",
        "compute_regime",
        "get_regime",
        "evaluate",
        "detect_regime",
    ):
        setattr(engine, name, lambda *a, **k: fake_dto)
    engine.compute_hmm_risk_on_probability = lambda *a, **k: 0.7
    return engine


class TestTriggerForecastingInProcess:
    """``trigger_forecasting`` now runs the forecast in-process via
    ``engine.advisory.evaluate(...)`` and reports the recommendation's
    ``.forecast`` value, instead of shelling to a nonexistent
    ``forecasting_engine.py`` CLI."""

    def _fake_rec(self):
        return SimpleNamespace(
            symbol="AAPL",
            action="BUY",
            strategy="momentum",
            conviction=0.8,
            rationale="up",
            suggested_position_pct=0.02,
            forecast=123.45,
            key_indicators={},
            data_quality="OK",
        )

    def test_reports_forecast(self, monkeypatch):
        import engine.advisory as adv_mod

        monkeypatch.setattr(adv_mod, "evaluate", lambda *a, **k: self._fake_rec())
        _patch_advisory_inputs(monkeypatch)

        result = srv.trigger_forecasting("AAPL")

        assert "AAPL" in result
        assert "123.45" in result or "123" in result

    def test_never_persists_a_forecast(self, monkeypatch):
        """sw080: an ad-hoc MCP forecast must pass persist_forecast=False
        (like get_recommendation), or it appends forecast-ledger rows."""
        import engine.advisory as adv_mod

        seen = {}

        def _capture(*a, **k):
            seen.update(k)
            return self._fake_rec()

        monkeypatch.setattr(adv_mod, "evaluate", _capture)
        _patch_advisory_inputs(monkeypatch)
        srv.trigger_forecasting("AAPL")
        assert seen.get("persist_forecast") is False

    def test_exception_degrades_gracefully(self, monkeypatch):
        import engine.advisory as adv_mod

        def _raise(*a, **k):
            raise RuntimeError("forecast down")

        monkeypatch.setattr(adv_mod, "evaluate", _raise)
        _patch_advisory_inputs(monkeypatch)

        result = srv.trigger_forecasting("AAPL")
        assert isinstance(result, str)
        low = result.lower()
        assert "error" in low or "fail" in low or "unavailable" in low


class TestTriggerMacroEngineInProcess:
    """``trigger_macro_engine`` now constructs an in-process ``MacroEngine``
    (fed by a ``DataEngine``) instead of shelling to ``macro_engine.py``."""

    def test_uses_in_process_macro_engine(self, monkeypatch):
        import macro_engine as me_mod
        import data_engine as de_mod

        constructed = {"macro": False}

        def _make_macro(*a, **k):
            constructed["macro"] = True
            return _fake_macro_engine()

        monkeypatch.setattr(me_mod, "MacroEngine", _make_macro)
        monkeypatch.setattr(de_mod, "DataEngine", lambda *a, **k: MagicMock(), raising=False)

        result = srv.trigger_macro_engine()

        assert constructed["macro"] is True
        assert isinstance(result, str) and result

    def test_exception_degrades_gracefully(self, monkeypatch):
        import macro_engine as me_mod
        import data_engine as de_mod

        def _raise(*a, **k):
            raise RuntimeError("macro boom")

        monkeypatch.setattr(me_mod, "MacroEngine", _raise)
        monkeypatch.setattr(de_mod, "DataEngine", lambda *a, **k: MagicMock(), raising=False)

        result = srv.trigger_macro_engine()
        assert isinstance(result, str)
        low = result.lower()
        assert "error" in low or "fail" in low or "boom" in result


class _StubDataEngineForMacroTrigger:
    """A precise DataEngine stand-in -- unlike _fake_macro_engine()'s
    MagicMock (whose .get(...)/.fetch_macro_raw() calls don't behave like a
    real dict/DataEngine), this actually exercises trigger_macro_engine's
    real kill_switch_active/data_unavailable computation."""

    def __init__(self, macro_raw, fabricated_keys=frozenset()):
        self._macro_raw = macro_raw
        self.last_macro_raw_fabricated_keys = fabricated_keys

    def fetch_macro_raw(self):
        return self._macro_raw

    def fetch_macro_raw_snapshot(self):
        return SimpleNamespace(
            values=self._macro_raw,
            fabricated_keys=self.last_macro_raw_fabricated_keys,
            as_of={},
        )


class _StubMacroEngineForMacroTrigger:
    def __init__(self, sahm_val=0.1, sahm_used_fallback=False):
        self._sahm_val = sahm_val
        self._sahm_used_fallback = sahm_used_fallback

    def _calculate_sahm_rule_detailed(self):
        return (self._sahm_val, self._sahm_used_fallback)


class TestTriggerMacroEngineKillSwitchActive:
    """Regression coverage for the fix to trigger_macro_engine's previously
    hardcoded ``"kill_switch_active": False`` -- the existing
    TestTriggerMacroEngineInProcess class above uses fixtures too loose
    (a bare MagicMock DataEngine, whose .fetch_macro_raw() doesn't behave
    like a real dict) to exercise this meaningfully."""

    def _run(self, monkeypatch, macro_raw, fabricated_keys=frozenset(), sahm_val=0.1, sahm_used_fallback=False):
        import macro_engine as me_mod
        import data_engine as de_mod

        stub_de = _StubDataEngineForMacroTrigger(macro_raw, fabricated_keys)
        monkeypatch.setattr(de_mod, "DataEngine", lambda *a, **k: stub_de, raising=False)
        monkeypatch.setattr(
            me_mod, "MacroEngine",
            lambda *a, **k: _StubMacroEngineForMacroTrigger(sahm_val, sahm_used_fallback),
        )
        result = srv.trigger_macro_engine()
        return json.loads(result.split("```json")[1].split("```")[0])

    def test_healthy_reading_reports_kill_switch_inactive(self, monkeypatch):
        payload = self._run(
            monkeypatch,
            macro_raw={"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "UNRATE": 3.8, "VIXCLS": 16.0},
        )
        assert payload["kill_switch_active"] is False
        assert payload["data_unavailable"] is False
        assert payload["market_regime"] == "RISK ON"
        assert payload["high_yield_oas"] == pytest.approx(3.0)
        assert payload["yield_curve"] == pytest.approx(0.5)

    def test_fabricated_but_populated_macro_raw_reports_kill_switch_active(self, monkeypatch):
        """The exact regression this fix closes: a FULLY POPULATED macro_raw
        (as DataEngine's hardcoded emergency fallback would leave it) must
        still report kill_switch_active=True when flagged as fabricated --
        previously this hardcoded False unconditionally, regardless of any
        real computation."""
        payload = self._run(
            monkeypatch,
            macro_raw={"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.5, "UNRATE": 3.8, "VIXCLS": 15.0},
            fabricated_keys=frozenset({"T10Y2Y", "BAMLH0A0HYM2", "UNRATE", "VIXCLS"}),
        )
        assert payload["kill_switch_active"] is True
        assert payload["data_unavailable"] is True
        assert payload["market_regime"] == "RECESSION"

    def test_sahm_fallback_alone_reports_kill_switch_active(self, monkeypatch):
        payload = self._run(
            monkeypatch,
            macro_raw={"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "UNRATE": 3.8, "VIXCLS": 16.0},
            sahm_used_fallback=True,
        )
        assert payload["kill_switch_active"] is True
        assert payload["data_unavailable"] is True

    def test_fallback_sahm_and_fabricated_values_are_null_not_placeholders(self, monkeypatch):
        payload = self._run(
            monkeypatch,
            macro_raw={"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.5, "UNRATE": 3.8, "VIXCLS": 15.0},
            fabricated_keys=frozenset({"VIXCLS", "BAMLH0A0HYM2"}),
            sahm_val=0.0,
            sahm_used_fallback=True,
        )
        assert payload["data_unavailable"] is True
        assert payload["sahm_rule"] is None
        assert payload["vix"] is None
        assert payload["high_yield_oas"] is None
        assert payload["yield_curve"] == pytest.approx(0.5)

    def test_missing_macro_key_reports_kill_switch_active(self, monkeypatch):
        payload = self._run(monkeypatch, macro_raw={})
        assert payload["kill_switch_active"] is True
        assert payload["data_unavailable"] is True
        assert payload["market_regime"] == "RECESSION"


class TestTriggerFullPipelineInProcess:
    """``trigger_full_pipeline``: Step 1 (price bars) and Step 3 (macro) are now
    in-process; Step 2 (EDGAR fundamentals) is STILL a subprocess but now
    ALWAYS passes ``--tickers``."""

    def test_reports_per_step_status_and_edgar_tickers(self, monkeypatch):
        import data.historical_store as hs_mod
        import macro_engine as me_mod
        import data_engine as de_mod

        idx = pd.bdate_range("2024-01-01", periods=3)
        bars = pd.DataFrame(
            {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100}, index=idx
        )
        fake_store = MagicMock()
        fake_store.get_bars.return_value = bars
        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda *a, **k: fake_store)

        monkeypatch.setattr(me_mod, "MacroEngine", lambda *a, **k: _StubMacroEngineForMacroTrigger())
        monkeypatch.setattr(
            de_mod, "DataEngine",
            lambda *a, **k: _StubDataEngineForMacroTrigger(
                {"T10Y2Y": 0.5, "BAMLH0A0HYM2": 3.0, "UNRATE": 3.8, "VIXCLS": 16.0}
            ),
            raising=False,
        )

        calls = []

        def _fake_run(cmd, **k):
            calls.append(list(cmd))
            return SimpleNamespace(stdout="", stderr="", returncode=0)

        monkeypatch.setattr(subprocess, "run", _fake_run)

        result = srv.trigger_full_pipeline("AAPL,MSFT")

        # Per-ticker Step 1 + Step 2 (edgar) + Step 3 (macro) statuses render.
        assert "AAPL" in result and "MSFT" in result
        assert "edgar" in result.lower()
        assert "macro" in result.lower()
        # Step 1 fetched bars in-process for each ticker.
        assert fake_store.get_bars.call_count >= 2
        # Step 2 (edgar) remained a subprocess and always passed --tickers.
        flat = [tok for cmd in calls for tok in cmd]
        assert "--tickers" in flat


# ---------------------------------------------------------------------------
# New read-only market-intelligence tools:
#   get_recommendation / get_options_directive / get_regime_status /
#   get_portfolio_coverage
# Each renders markdown for a human PLUS a fenced ```json block, and each is
# dead-letter safe (an engine exception degrades to an error/"unavailable"
# string, never a raise).
# ---------------------------------------------------------------------------


class TestGetRecommendation:
    def _fake_rec(self):
        return SimpleNamespace(
            symbol="AAPL",
            action="BUY",
            strategy="momentum",
            conviction=0.82,
            rationale="Strong uptrend with a positive 30-day forecast.",
            suggested_position_pct=0.03,
            forecast=155.0,
            key_indicators={"rsi_2": 5.0, "garch_vol": 0.21},
            data_quality="OK",
        )

    def test_happy_path_renders_fields_and_json_block(self, monkeypatch):
        import engine.advisory as adv_mod

        monkeypatch.setattr(adv_mod, "evaluate", lambda *a, **k: self._fake_rec())
        _patch_advisory_inputs(monkeypatch)

        result = srv.get_recommendation("aapl")

        assert "AAPL" in result
        assert "BUY" in result
        assert "```json" in result

    def test_never_persists_forecast_ledger_rows(self, monkeypatch):
        # Finding #6 (2026-11-14 agentic review): a read-only tool must not
        # append forecast-ledger rows, so evaluate() gets persist_forecast=False.
        import engine.advisory as adv_mod

        calls = []

        def _evaluate(*a, **k):
            calls.append(k)
            return self._fake_rec()

        monkeypatch.setattr(adv_mod, "evaluate", _evaluate)
        _patch_advisory_inputs(monkeypatch)

        srv.get_recommendation("aapl")

        assert len(calls) == 1
        assert calls[0].get("persist_forecast") is False

    @pytest.mark.parametrize("flag,expected", [
        (1.0, "none (stand-in $155.00, not a prediction; scored as neutral)"),
        (0.0, "$155.00"),
        (float("nan"), "$155.00"),
    ])
    def test_stand_in_forecast_is_labelled(self, monkeypatch, flag, expected):
        """A fallback forecast is today's price, not a target: both tools say so."""
        import engine.advisory as adv_mod

        rec = self._fake_rec()
        rec.key_indicators = {"forecast_is_fallback": flag}
        monkeypatch.setattr(adv_mod, "evaluate", lambda *a, **k: rec)
        _patch_advisory_inputs(monkeypatch)

        assert f"- **30-Day Forecast**: {expected}\n" in srv.get_recommendation("AAPL")
        assert f"- **30-day blended forecast**: {expected}\n" in srv.trigger_forecasting("AAPL")

    def test_docstring_says_it_is_a_fresh_re_evaluation(self):
        doc = (srv.get_recommendation.__doc__ or "").lower()
        assert "fresh" in doc and "queued" in doc and "context" in doc

    def test_exception_degrades(self, monkeypatch):
        import engine.advisory as adv_mod

        def _raise(*a, **k):
            raise RuntimeError("engine down")

        monkeypatch.setattr(adv_mod, "evaluate", _raise)
        _patch_advisory_inputs(monkeypatch)

        result = srv.get_recommendation("AAPL")
        assert isinstance(result, str)
        low = result.lower()
        assert "error" in low or "unavailable" in low or "fail" in low


class TestRetiredOptionsTools:
    """The options desk was retired (2026-09, step 4a). The three options
    MCP tools stay registered as stubs: each returns an explicit retired
    answer, never raises, and never imports an options module (proven by
    blocking those modules in sys.modules)."""

    _BLOCKED = (
        "technical_options_engine",
        "pilots.options_risk",
        "pilots.volatility_surface",
        "pilots.vol_mispricing",
        "pilots.zero_dte_engine",
    )

    def _block_options_modules(self, monkeypatch):
        import sys

        for name in self._BLOCKED:
            monkeypatch.setitem(sys.modules, name, None)

    def test_get_options_directive_is_retired_stub(self, monkeypatch):
        self._block_options_modules(monkeypatch)
        import investyo_mcp_server as srv

        result = srv.get_options_directive("aapl")
        assert isinstance(result, str)
        assert "retired" in result.lower()
        assert "Net Premium" not in result

    def test_analyze_options_chain_is_retired_stub(self, monkeypatch):
        self._block_options_modules(monkeypatch)
        import investyo_mcp_server as srv

        result = srv.analyze_options_chain("spy", target_dte=7)
        assert result["retired"] is True
        assert result["ticker"] == "SPY"
        assert "retired" in result["error"].lower()
        assert result["directive"] is None
        assert result["surface"] is None
        assert result["mispricing"] is None

    def test_scan_0dte_signals_is_retired_stub(self, monkeypatch):
        self._block_options_modules(monkeypatch)
        import investyo_mcp_server as srv

        result = srv.scan_0dte_signals("qqq", contracts=2)
        assert result["retired"] is True
        assert result["ticker"] == "QQQ"
        assert result["contracts"] == 2
        assert result["signals"] is None
        assert result["live_exit_gate_wired"] is False

    def test_tools_remain_registered(self):
        import asyncio

        import investyo_mcp_server as srv

        names = {t.name for t in asyncio.run(srv.mcp.list_tools())}
        assert {"get_options_directive", "analyze_options_chain", "scan_0dte_signals"} <= names


class TestGetRegimeStatus:
    def _write_snapshot(self, tmp_path, data):
        (tmp_path / "output").mkdir(exist_ok=True)
        (tmp_path / "output" / "state_snapshot.json").write_text(
            json.dumps(data), encoding="utf-8"
        )

    def test_happy_path_renders_regime_and_json_block(self, monkeypatch, tmp_path):
        # settings.OUTPUT_DIR is anchored to the repo root at Settings()
        # construction time (settings.py, fixed for read-only-environment
        # permission handling), not re-derived from the process CWD -- so
        # monkeypatch.chdir(tmp_path) no longer redirects where
        # get_regime_status() reads output/state_snapshot.json from.
        # Patch the setting directly instead, matching
        # tests/test_pilots_dead_letter.py's established pattern for the
        # same reason.
        from settings import settings

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
        self._write_snapshot(
            tmp_path,
            {
                "market_regime": "RISK ON",
                "vix": 14.5,
                "sahm_rule": 0.1,
                "high_yield_oas": 3.2,
                "yield_curve": 0.4,
                "hmm_risk_on_probability": 0.72,
                "macro_regime_gate_enabled": True,
            },
        )
        import execution.kill_switch as ks_mod

        fake_ks = MagicMock()
        fake_ks.is_active.return_value = False
        monkeypatch.setattr(ks_mod, "GlobalKillSwitch", lambda *a, **k: fake_ks)

        result = srv.get_regime_status()

        assert "RISK ON" in result or "14.5" in result
        assert "```json" in result

    def test_exception_degrades(self, monkeypatch, tmp_path):
        # No output/state_snapshot.json at this redirected OUTPUT_DIR (see
        # the comment in test_happy_path_renders_regime_and_json_block
        # above for why OUTPUT_DIR, not chdir, is what actually matters).
        from settings import settings

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
        import execution.kill_switch as ks_mod

        def _raise(*a, **k):
            raise RuntimeError("ks boom")

        monkeypatch.setattr(ks_mod, "GlobalKillSwitch", _raise)

        result = srv.get_regime_status()
        assert isinstance(result, str) and result


class TestGetPortfolioCoverage:
    def _fake_report(self):
        # data.portfolio_sync.SyncReport.symbols is Mapping[str, SymbolStatus]
        # (a dict keyed by ticker), not a list -- match the real contract.
        sym = SimpleNamespace(
            symbol="AAPL",
            coverage="FULL",
            current_price=150.0,
            market_value=1500.0,
            cost_basis_delta_per_share=5.0,
            held=True,
            forecast_available=True,
            watchlists=(),
            diagnostic="",
        )
        return SimpleNamespace(
            symbols={"AAPL": sym},
            provider_source="yfinance",
            fundamentals_source="yahoo_computed",
            n_total=1,
            n_full=1,
            n_equity_only=0,
            n_uncovered=0,
            held_total_equity=lambda: 1500.0,
            generated_at="2026-01-01T00:00:00Z",
        )

    def test_happy_path_renders_coverage_and_json_block(self, monkeypatch):
        import data.portfolio_sync as ps_mod

        monkeypatch.setattr(ps_mod, "build_sync_report", lambda *a, **k: self._fake_report())
        _patch_advisory_inputs(monkeypatch)

        result = srv.get_portfolio_coverage()

        assert "AAPL" in result or "FULL" in result or "Coverage" in result
        assert "```json" in result

    def test_exception_degrades(self, monkeypatch):
        import data.portfolio_sync as ps_mod

        def _raise(*a, **k):
            raise RuntimeError("sync boom")

        monkeypatch.setattr(ps_mod, "build_sync_report", _raise)
        _patch_advisory_inputs(monkeypatch)

        result = srv.get_portfolio_coverage()
        assert isinstance(result, str)
        low = result.lower()
        assert "error" in low or "unavailable" in low or "fail" in low


class TestGetPortfolioCoverageNeverLogsIn:
    def test_snapshot_read_is_cache_only(self, monkeypatch):
        """sw088: the coverage tool must pass allow_live_fetch=False, or with
        ROBINHOOD_AUTO_REFRESH_ENABLED on a headless MCP call could start a
        Robinhood device-approval login nobody is watching."""
        import data.portfolio_sync as ps_mod
        import data.robinhood_portfolio as rp

        seen = {}

        def _fetch(*a, **kw):
            seen.update(kw)
            raise RuntimeError("no cache")

        _patch_advisory_inputs(monkeypatch)
        monkeypatch.setattr(rp, "fetch_account_snapshot", _fetch)
        monkeypatch.setattr(
            ps_mod, "build_sync_report",
            lambda *a, **k: TestGetPortfolioCoverage._fake_report(None),
        )
        srv.get_portfolio_coverage()
        assert seen.get("allow_live_fetch") is False


class TestGetPortfolioContextNote:
    """``get_portfolio_context_note`` — Phase 2 PR3 RAG portfolio contextualizer
    tool. Reads the account snapshot DB-first (never forces a live login);
    the LLM note itself is generated by ``engine.portfolio_context.
    generate_portfolio_context_note`` (tested in isolation in
    tests/test_portfolio_context.py) — here we only verify the tool's own
    markdown rendering + degradation paths, never raising regardless of
    snapshot presence or downstream failure."""

    def _fake_snapshot(self):
        pos = SimpleNamespace(symbol="AAPL", market_value=1000.0)
        return SimpleNamespace(positions={"AAPL": pos}, total_equity=1000.0)

    def test_no_snapshot_degrades(self, monkeypatch):
        import data.historical_store as hs_mod

        monkeypatch.setattr(hs_mod.HistoricalStore, "latest_account_snapshot", lambda self: None)

        result = srv.get_portfolio_context_note()
        assert isinstance(result, str) and result
        assert "No positions" in result

    def test_empty_positions_degrades(self, monkeypatch):
        import data.historical_store as hs_mod

        empty_snap = SimpleNamespace(positions={}, total_equity=0.0)
        monkeypatch.setattr(
            hs_mod.HistoricalStore, "latest_account_snapshot", lambda self: empty_snap
        )

        result = srv.get_portfolio_context_note()
        assert isinstance(result, str) and result
        assert "No positions" in result

    def test_happy_path_renders_exposure_table_flag_disabled(self, monkeypatch):
        # RAG_PORTFOLIO_CONTEXT_ENABLED defaults False -- the tool must still
        # render the deterministic exposure table with no AI note and no crash.
        import data.historical_store as hs_mod

        fake_snap = self._fake_snapshot()
        monkeypatch.setattr(
            hs_mod.HistoricalStore, "latest_account_snapshot", lambda self: fake_snap
        )

        result = srv.get_portfolio_context_note()
        assert "Sector Exposure" in result
        assert "AAPL" in result
        assert "No AI context note available" in result

    def test_happy_path_with_mocked_context_note(self, monkeypatch):
        import data.historical_store as hs_mod
        import engine.portfolio_context as pc_mod
        from engine.portfolio_exposure import SectorExposure

        fake_snap = self._fake_snapshot()
        monkeypatch.setattr(
            hs_mod.HistoricalStore, "latest_account_snapshot", lambda self: fake_snap
        )

        fake_note = SimpleNamespace(
            headline="Tech-heavy concentration",
            tailwind_or_headwind="neutral",
            rationale="Portfolio is concentrated in Technology.",
            affected_sectors=["Technology"],
        )
        fake_result = pc_mod.PortfolioContextResult(
            sector_exposure={
                "Technology": SectorExposure(
                    sector="Technology",
                    net_market_value=1000.0,
                    pct_of_equity=1.0,
                    symbols=["AAPL"],
                )
            },
            total_equity=1000.0,
            context_note=fake_note,
            retrieved_document_count=2,
            retrieved_symbols=["AAPL"],
        )
        monkeypatch.setattr(
            pc_mod, "generate_portfolio_context_note", lambda *a, **k: fake_result
        )

        result = srv.get_portfolio_context_note()
        assert "Technology" in result
        assert "Tech-heavy concentration" in result
        assert "2 retrieved document" in result

    def test_exception_degrades(self, monkeypatch):
        import data.historical_store as hs_mod

        def _raise(self):
            raise RuntimeError("snapshot boom")

        monkeypatch.setattr(hs_mod.HistoricalStore, "latest_account_snapshot", _raise)

        result = srv.get_portfolio_context_note()
        assert isinstance(result, str) and result
        # A snapshot fetch failure degrades to "no snapshot" messaging, not a raise.
        assert "No positions" in result or "unavailable" in result.lower()

    def test_generate_note_exception_degrades(self, monkeypatch):
        import data.historical_store as hs_mod
        import engine.portfolio_context as pc_mod

        fake_snap = self._fake_snapshot()
        monkeypatch.setattr(
            hs_mod.HistoricalStore, "latest_account_snapshot", lambda self: fake_snap
        )

        def _raise(*a, **k):
            raise RuntimeError("context boom")

        monkeypatch.setattr(pc_mod, "generate_portfolio_context_note", _raise)

        result = srv.get_portfolio_context_note()
        assert isinstance(result, str)
        assert "Failed to retrieve portfolio context note" in result


# ---------------------------------------------------------------------------
# PIT tools
# ---------------------------------------------------------------------------


class TestPitTools:
    def test_get_pit_coverage_report_empty(self, monkeypatch):
        import data.historical_store as hs_mod
        import validation.pit_fundamentals as pf_mod

        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda: MagicMock())
        monkeypatch.setattr(pf_mod, "generate_coverage_report", lambda store: pd.DataFrame())

        assert "No PIT fundamental data found" in srv.get_pit_coverage_report()

    def test_get_pit_coverage_report_renders_table(self, monkeypatch):
        import data.historical_store as hs_mod
        import validation.pit_fundamentals as pf_mod

        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda: MagicMock())
        monkeypatch.setattr(
            pf_mod, "generate_coverage_report", lambda store: pd.DataFrame({"symbol": ["AAPL"], "rows": [5]})
        )

        result = srv.get_pit_coverage_report()
        assert "PIT Fundamentals Coverage Report" in result
        assert "AAPL" in result

    def test_run_pit_audit_renders_verdict(self, monkeypatch):
        import data.historical_store as hs_mod
        import validation.pit_fundamentals as pf_mod

        fake_result = SimpleNamespace(
            verdict="PASS", report_date="2026-01-01", fields_checked=["eps"], reason="ok",
            error=None, row_as_of="2026-01-02",
        )
        calls = []
        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda: MagicMock())
        monkeypatch.setattr(pf_mod, "audit_from_historical_store",
                            lambda store, symbol, date, **kw: calls.append(kw) or fake_result)

        result = srv.run_pit_audit("AAPL", "2026-01-01")
        assert "**Verdict**: PASS" in result
        assert "eps" in result
        assert "**Mode**: latest" in result
        assert calls == [{"as_of": False}]

    def test_run_pit_audit_as_of_mode(self, monkeypatch):
        import data.historical_store as hs_mod
        import validation.pit_fundamentals as pf_mod

        fake_result = SimpleNamespace(
            verdict="PASS", report_date="2025-06-30", fields_checked=[], reason="ok",
            error=None, row_as_of="2025-08-01",
        )
        calls = []
        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda: MagicMock())
        monkeypatch.setattr(pf_mod, "audit_from_historical_store",
                            lambda store, symbol, date, **kw: calls.append(kw) or fake_result)

        result = srv.run_pit_audit("AAPL", "2025-08-15", mode="as_of")
        assert calls == [{"as_of": True}]
        assert "**Mode**: as_of" in result
        assert "**Row checked (cached on)**: 2025-08-01" in result

    def test_run_pit_audit_rejects_unknown_mode(self, monkeypatch):
        import validation.pit_fundamentals as pf_mod

        def _never(*a, **k):  # pragma: no cover - must not run
            raise AssertionError("audit must not run for an unknown mode")

        monkeypatch.setattr(pf_mod, "audit_from_historical_store", _never)
        out = srv.run_pit_audit("AAPL", "2025-08-15", mode="yesterday")
        assert out.startswith("PIT audit failed") and "latest or as_of" in out

    def test_run_lookahead_check_isolated(self, monkeypatch):
        import data.historical_store as hs_mod
        import validation.pit_fundamentals as pf_mod

        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda: MagicMock())
        monkeypatch.setattr(pf_mod, "audit_no_lookahead_sample", lambda store, symbol, date: True)

        assert "ISOLATED" in srv.run_lookahead_check("AAPL", "2026-01-01")

    def test_run_lookahead_check_contaminated(self, monkeypatch):
        import data.historical_store as hs_mod
        import validation.pit_fundamentals as pf_mod

        monkeypatch.setattr(hs_mod, "HistoricalStore", lambda: MagicMock())
        monkeypatch.setattr(pf_mod, "audit_no_lookahead_sample", lambda store, symbol, date: False)

        assert "CONTAMINATED" in srv.run_lookahead_check("AAPL", "2026-01-01")


# ---------------------------------------------------------------------------
# get_model_registry_status
# ---------------------------------------------------------------------------


class TestGetModelRegistryStatus:
    def test_missing_file(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        assert "not found" in srv.get_model_registry_status()

    def test_production_shaped_registry(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "ml").mkdir()
        recent = datetime.now().strftime("%Y-%m-%d")
        (tmp_path / "ml" / "registry.yaml").write_text(
            yaml.safe_dump(
                {
                    "models": {
                        "lgbm_ranker": {
                            "role": "cross_sectional_ranker",
                            "trained_date": recent,
                            "cpcv_dsr": 0.99,
                            "pbo": 0.20,
                            "deployable": True,
                            "features": ["momentum", "volatility"],
                        },
                        "meta_labeler_timeseries_momentum": {
                            "role": "meta_labeler",
                            "trained_date": "2025-01-01",
                            "cpcv_dsr": 0.10,
                            "pbo": 0.80,
                            "deployable": False,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        result = srv.get_model_registry_status()

        assert "lgbm_ranker" in result
        assert "Fresh" in result
        assert "✅ DEPLOYABLE" in result
        assert "CPCV DSR**: 0.99" in result
        assert "meta_labeler_timeseries_momentum" in result
        assert "STALE" in result
        assert "❌ NOT DEPLOYABLE" in result

    def test_zero_sample_model_not_evaluated_not_fabricated(self, monkeypatch, tmp_path):
        """CONSTRAINT #4 regression: a model trained on 0 samples must render an
        honest "not evaluated" reason instead of a fabricated numeric PBO/DSR
        (the historical options_meta_labeler registry bug: cpcv_dsr=0.0,
        pbo=1.0, n_train=0 -- indistinguishable from a real CPCV run that
        genuinely failed the deployability gate)."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "ml").mkdir()
        recent = datetime.now().strftime("%Y-%m-%d")
        (tmp_path / "ml" / "registry.yaml").write_text(
            yaml.safe_dump(
                {
                    "models": {
                        "options_meta_labeler": {
                            "role": "options_meta_labeler",
                            "trained_date": recent,
                            "cpcv_dsr": None,
                            "pbo": None,
                            "n_train": 0,
                            "deployable": False,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        result = srv.get_model_registry_status()

        assert "options_meta_labeler" in result
        # No fabricated numeric PBO/DSR anywhere in the output.
        assert "CPCV DSR**: 0.0" not in result
        assert "PBO**: 1.0" not in result
        # An honest reason instead, and NOT the same "NOT DEPLOYABLE" wording
        # used for a real CPCV run that failed the gate -- "no data yet" and
        # "evaluated and failed" must not read the same.
        assert "NOT EVALUATED" in result
        assert "0 training samples" in result
        assert "❌ NOT DEPLOYABLE" not in result
        assert "Training Samples**: 0" in result

    def test_evaluated_and_failed_keeps_numeric_metrics(self, monkeypatch, tmp_path):
        """A genuine CPCV run that failed the gate (real numbers, deployable=False)
        must still render its actual PBO/DSR -- it must NOT be relabeled "not
        evaluated", which would hide a real failure behind the same message
        used for no-data-yet."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "ml").mkdir()
        recent = datetime.now().strftime("%Y-%m-%d")
        (tmp_path / "ml" / "registry.yaml").write_text(
            yaml.safe_dump(
                {
                    "models": {
                        "meta_labeler_timeseries_momentum": {
                            "role": "meta_labeler",
                            "trained_date": recent,
                            "cpcv_dsr": 0.10,
                            "pbo": 0.80,
                            "n_train": 500,
                            "deployable": False,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        result = srv.get_model_registry_status()

        assert "CPCV DSR**: 0.1" in result
        assert "PBO**: 0.8" in result
        assert "❌ NOT DEPLOYABLE" in result
        assert "NOT EVALUATED" not in result

    def test_list_shaped_registry_with_stale_model(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "ml").mkdir()
        old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        (tmp_path / "ml" / "registry.yaml").write_text(
            yaml.safe_dump([{"name": "lgbm_ranker", "last_trained": old_date}]), encoding="utf-8"
        )

        result = srv.get_model_registry_status()

        assert "lgbm_ranker" in result
        assert "STALE" in result

    def test_dict_shaped_registry_fresh_model(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "ml").mkdir()
        recent = datetime.now().strftime("%Y-%m-%d")
        (tmp_path / "ml" / "registry.yaml").write_text(
            yaml.safe_dump({"name": "meta_labeler", "last_trained": recent}), encoding="utf-8"
        )

        result = srv.get_model_registry_status()

        assert "meta_labeler" in result
        assert "Fresh" in result

    def test_empty_registry(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "ml").mkdir()
        (tmp_path / "ml" / "registry.yaml").write_text("", encoding="utf-8")

        assert srv.get_model_registry_status() == "Registry is empty."

    def test_empty_models_mapping(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "ml").mkdir()
        (tmp_path / "ml" / "registry.yaml").write_text("models: {}\n", encoding="utf-8")

        assert srv.get_model_registry_status() == "Registry is empty."


# ---------------------------------------------------------------------------
# get_execution_queue
# ---------------------------------------------------------------------------


class TestGetExecutionQueue:
    """Bug B fix: the tool used to read a schema
    (``orders``/``shares``/``price``/``gate_reason``) the builder has NEVER
    emitted -- ``execution.queue_builder.build_execution_queue`` writes
    ``intents``/``qty``/``target_notional``/``gate_reasons`` (a list). The old
    reader's ``queue.get("orders", [queue])`` fell through to iterating the
    payload DICT itself as one fake order, rendering a row of literal "?"s on
    every real queue. These tests exercise the REAL schema; the old
    list-shaped/``orders``-wrapped fixtures below were testing the bug's own
    behavior, not the actual contract, and have been replaced."""

    def _real_payload(self, **overrides):
        """A real payload shape via the actual builder, so these tests can't
        drift from what build_execution_queue truly emits."""
        from datetime import datetime, timezone
        from execution.queue_builder import build_execution_queue

        class _Rec:
            def __init__(self, symbol, action, conviction, pct=0.0):
                self.symbol = symbol
                self.action = action
                self.conviction = conviction
                self.suggested_position_pct = pct
                self.strategy = "advisory"
                self.rationale = "Momentum broke down below the 200-day; forecast turned negative."

        class _Pos:
            def __init__(self, symbol, quantity, current_price, market_value):
                self.symbol = symbol
                self.quantity = quantity
                self.current_price = current_price
                self.market_value = market_value
                self.average_cost = current_price
                self.unrealized_pl = 0.0

        class _Snap:
            def __init__(self, positions, total_equity):
                self.positions = positions
                self.total_equity = total_equity
                self.buying_power = total_equity

        class _RR:
            def __init__(self, recs, snap):
                self.recommendations = recs
                self.snapshot = snap

        snap = _Snap({"NVDA": _Pos("NVDA", 10, 500.0, 5000.0)}, 100_000.0)
        _SENTINEL = object()
        recs = overrides.pop("recs", _SENTINEL)
        if recs is _SENTINEL:
            recs = [_Rec("NVDA", "SELL", 0.9), _Rec("AAPL", "BUY", 0.9, pct=0.05)]
        return build_execution_queue(
            _RR(recs, snap), mode="review",
            now=datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc),
        )

    def test_missing_file(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        assert "No execution queue file found" in srv.get_execution_queue()

    def test_empty_queue_is_a_real_empty_payload_not_a_bare_list(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        payload = self._real_payload(recs=[])
        assert payload["intents"] == []  # confirms the real builder's empty shape
        (tmp_path / "execution_queue.json").write_text(json.dumps(payload), encoding="utf-8")

        assert "Execution queue is empty" in srv.get_execution_queue()

    def test_real_queue_renders_correct_columns_never_question_marks(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        payload = self._real_payload()
        (tmp_path / "execution_queue.json").write_text(json.dumps(payload), encoding="utf-8")

        result = srv.get_execution_queue()

        # The old bug rendered one row of "?" cells for the whole payload
        # (iterating the dict as a fake order) -- neither real symbol appeared.
        assert "NVDA" in result and "AAPL" in result
        assert "| `?` |" not in result
        # Real fields, not the old nonexistent shares/price/gate_reason keys.
        assert "$5,000.00" in result  # NVDA's target_notional (held market value)
        assert "Momentum broke down below the 200-day" in result  # Bug D's real rationale
        for intent in payload["intents"]:
            assert intent["symbol"] in result

    def test_partial_exit_shows_the_fraction_and_carries_context(self, monkeypatch, tmp_path):
        # Contract C1: a "fraction" SELL keeps the held qty in `qty`; the tool
        # shows the fraction actually intended and passes exit_kind/context on.
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)

        class _Rec:
            symbol, action, conviction = "NVDA", "SELL", 0.9
            suggested_position_pct, suggested_exit_pct = 0.0, 0.5
            strategy, rationale = "advisory", "trim half"

        payload = self._real_payload(recs=[_Rec()])
        assert payload["intents"][0]["exit_kind"] == "fraction"
        (tmp_path / "execution_queue.json").write_text(json.dumps(payload), encoding="utf-8")

        result = srv.get_execution_queue()

        assert "50% of held (10)" in result
        block = result.split("```json", 1)[1].rsplit("```", 1)[0]
        order = json.loads(block)["orders"][0]
        assert order["exit_kind"] == "fraction" and order["exit_fraction"] == 0.5
        assert order["context"]["suggested_exit_pct"] == 0.5

    def test_gate_reasons_list_is_joined_not_a_python_repr(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        payload = self._real_payload()
        (tmp_path / "execution_queue.json").write_text(json.dumps(payload), encoding="utf-8")

        result = srv.get_execution_queue()

        # gate_reasons is a LIST in the real schema (plural) -- must render as
        # joined text, never Python's str(['a', 'b']) list repr.
        assert "['" not in result and '["' not in result

    def test_output_dir_honored_not_a_hardcoded_relative_path(self, monkeypatch, tmp_path):
        """Regression: the old tool hardcoded the relative string
        "output/execution_queue.json", so it was silently cwd-dependent. It
        must read settings.OUTPUT_DIR regardless of the process cwd."""
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        monkeypatch.chdir(tmp_path.parent)  # cwd is deliberately NOT tmp_path
        payload = self._real_payload()
        (tmp_path / "execution_queue.json").write_text(json.dumps(payload), encoding="utf-8")

        assert "NVDA" in srv.get_execution_queue()

    def test_parity_with_gui_reader_on_the_same_payload(self, monkeypatch, tmp_path):
        """Anti-drift guard (tests/test_state_snapshot_parity.py's pattern,
        applied to the two execution-queue readers): a real builder payload
        fed to BOTH the MCP tool and the GUI's read_execution_queue must
        agree on the intent set. shared.robinhood_execution_panel.py already
        reads this schema correctly -- it's the reference this fix matches."""
        from settings import settings
        from shared.robinhood_execution_panel import read_execution_queue

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        payload = self._real_payload()
        queue_path = tmp_path / "execution_queue.json"
        queue_path.write_text(json.dumps(payload), encoding="utf-8")

        mcp_result = srv.get_execution_queue()
        gui_snapshot = read_execution_queue(queue_path)

        assert gui_snapshot is not None
        for intent in gui_snapshot.intents:
            assert intent.symbol in mcp_result
            assert intent.rationale in mcp_result


# ---------------------------------------------------------------------------
# get_trade_journal
# ---------------------------------------------------------------------------


class TestGetTradeJournal:
    def test_filters_by_symbol(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.closed_trades_df.return_value = pd.DataFrame(
            {
                "symbol": ["AAPL", "MSFT"],
                "side": ["long", "long"],
                "entry_price": [100.0, 50.0],
                "exit_price": [110.0, 40.0],
                "shares": [1.0, 1.0],
            }
        )
        fake_store.open_trades_df.return_value = pd.DataFrame()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.get_trade_journal(symbol="aapl")

        assert "AAPL" in result
        assert "MSFT" not in result

    def test_no_trades_at_all(self, monkeypatch):
        import transactions_store

        fake_store = MagicMock()
        fake_store.closed_trades_df.return_value = pd.DataFrame()
        fake_store.open_trades_df.return_value = pd.DataFrame()
        monkeypatch.setattr(transactions_store, "TransactionsStore", lambda: fake_store)

        result = srv.get_trade_journal()

        assert "None." in result


# ---------------------------------------------------------------------------
# configure_alerts / send_test_alert
# (also the regression proof that the alerting_mcp.notifier import fix works)
# ---------------------------------------------------------------------------


class TestConfigureAlerts:
    def test_partial_update_preserves_existing_config(self, monkeypatch):
        import alerting_mcp.notifier as notifier_mod

        existing = {"channels": ["ntfy"], "events": {"signal_fired": True, "model_stale": False}}
        monkeypatch.setattr(notifier_mod, "get_alert_config", lambda: dict(existing))
        saved = {}
        monkeypatch.setattr(notifier_mod, "save_alert_config", lambda cfg: saved.update(cfg))

        result = srv.configure_alerts(pipeline_failed=True)

        assert saved["channels"] == ["ntfy"]
        assert saved["events"]["signal_fired"] is True  # untouched
        assert saved["events"]["pipeline_failed"] is True  # newly set
        assert "Alert Configuration Updated" in result

    def test_channels_string_parsed(self, monkeypatch):
        import alerting_mcp.notifier as notifier_mod

        monkeypatch.setattr(notifier_mod, "get_alert_config", lambda: {"channels": [], "events": {}})
        saved = {}
        monkeypatch.setattr(notifier_mod, "save_alert_config", lambda cfg: saved.update(cfg))

        srv.configure_alerts(channels="ntfy, slack")

        assert saved["channels"] == ["ntfy", "slack"]

    def test_import_resolves_without_error(self, monkeypatch, tmp_path):
        # Unstubbed it wrote alert_config.json into the checkout under test.
        import alerting_mcp.notifier as notifier_mod

        monkeypatch.setattr(notifier_mod, "_ALERT_CONFIG_PATH", str(tmp_path / "alert_config.json"))
        # Regression proof for the alerting.notifier -> alerting_mcp.notifier
        # fix: before the fix this call always raised ModuleNotFoundError
        # (caught, returning "Alert configuration failed: No module named
        # 'alerting.notifier'") on every invocation, real config or not.
        result = srv.configure_alerts()
        assert "Alert configuration failed" not in result


class TestSendTestAlert:
    def test_renders_per_channel_result(self, monkeypatch):
        import alerting_mcp.notifier as notifier_mod

        monkeypatch.setattr(notifier_mod, "send", lambda title, msg, priority="default": {"ntfy": True, "slack": False})

        result = srv.send_test_alert("Hi", "there")

        assert "ntfy**: ✅ Delivered" in result
        assert "slack**: ❌ Failed" in result

    def test_import_resolves_without_error(self, monkeypatch):
        # Stub only the transport: what this pins is that
        # ``from alerting_mcp.notifier import send`` resolves inside the tool.
        # Unstubbed, the default channel list made this test POST a real "Test
        # Alert" push to https://ntfy.sh/investyo-alerts on every suite run
        # (found by the 2026-11-24 offline-suite network sweep).
        import alerting_mcp.notifier as notifier_mod

        monkeypatch.setattr(notifier_mod, "send", lambda title, msg, priority="default": {})

        result = srv.send_test_alert()
        assert "Test alert failed" not in result


# ---------------------------------------------------------------------------
# plot_equity_curve artifact-directory regression (bug fix #2)
# ---------------------------------------------------------------------------


class TestArtifactDirectoryRegression:
    def test_plot_equity_curve_writes_under_settings_output_dir(self, monkeypatch, tmp_path):
        from settings import settings
        import data.market_data as md_mod

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")

        idx = pd.bdate_range("2024-01-01", periods=120)
        hist = pd.DataFrame(
            {
                "Open": 100.0,
                "High": 101.0,
                "Low": 99.0,
                "Close": 100.0 + 0.01 * np.arange(len(idx)),
                "Volume": 1000,
            },
            index=idx,
        )
        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = hist
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.plot_equity_curve("AAPL", "6mo")

        assert "/Users/kevinlee" not in result
        expected_dir = tmp_path / "output" / "artifacts"
        assert str(expected_dir) in result
        assert expected_dir.exists()
        assert any(expected_dir.glob("equity_curve_aapl.png"))
        fake_provider.get_intraday_bars.assert_called_once_with("AAPL", lookback_days=180)

    def test_empty_history_returns_error(self, monkeypatch):
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = pd.DataFrame()
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "No data found" in srv.plot_equity_curve("ZZZZ")

    def test_market_data_error_returns_error(self, monkeypatch):
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.side_effect = md_mod.MarketDataError("all providers failed")
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "No data found" in srv.plot_equity_curve("ZZZZ")

    def test_plot_portfolio_equity_writes_under_settings_output_dir(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        from settings import settings
        import data.market_data as md_mod

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")

        idx = pd.bdate_range("2024-01-01", periods=120)
        hist = pd.DataFrame(
            {
                "Open": 100.0,
                "High": 101.0,
                "Low": 99.0,
                "Close": 100.0 + 0.01 * np.arange(len(idx)),
                "Volume": 1000,
            },
            index=idx,
        )
        # A fresh copy per call: the source code mutates df.columns in place
        # per ticker, and this fixture is also used for the SPY benchmark
        # fetch -- sharing one DataFrame object across calls would leak
        # AAPL's already-lowercased columns into the SPY fetch.
        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.side_effect = lambda symbol, lookback_days: hist.copy()
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        # No .env -> falls back to the hardcoded default universe (4 tickers).
        result = srv.plot_portfolio_equity("6mo")

        assert "/Users/kevinlee" not in result
        expected_dir = tmp_path / "output" / "artifacts"
        assert str(expected_dir) in result
        assert any(expected_dir.glob("portfolio_equity_vs_spy.png"))
        assert "SPY Benchmark Return" in result
        assert '"label": "SPY Benchmark"' in result

    def test_plot_portfolio_equity_omits_benchmark_when_spy_fetch_fails(self, monkeypatch, tmp_path):
        """CONSTRAINT #4 regression: a failed SPY fetch used to draw a flat
        $100k "SP500 (SPY)" line (fillna(0.0) over an empty frame) and report
        a +0.00% benchmark return. The benchmark must be omitted and the text
        must say so."""
        monkeypatch.chdir(tmp_path)
        from settings import settings
        import data.market_data as md_mod
        from data.market_data import MarketDataError

        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
        idx = pd.bdate_range("2024-01-01", periods=120)
        hist = pd.DataFrame(
            {
                "Open": 100.0, "High": 101.0, "Low": 99.0,
                "Close": 100.0 + 0.01 * np.arange(len(idx)), "Volume": 1000,
            },
            index=idx,
        )

        def _bars(symbol, lookback_days):
            if symbol == "SPY":
                raise MarketDataError("SPY unavailable")
            return hist.copy()

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.side_effect = _bars
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.plot_portfolio_equity("6mo")

        assert "Unified Strategy Return" in result
        assert "SPY Benchmark**: unavailable" in result
        assert "omitted" in result
        assert "SPY Benchmark Return" not in result
        assert '"label": "SPY Benchmark"' not in result
        assert '"benchmark_return_pct": null' in result

    def test_plot_portfolio_equity_no_tickers_simulated_returns_error(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = pd.DataFrame()
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "No tickers could be simulated" in srv.plot_portfolio_equity("6mo")


# ---------------------------------------------------------------------------
# run_backtest
# ---------------------------------------------------------------------------


class TestRunBacktest:
    def test_empty_history_returns_error(self, monkeypatch):
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = pd.DataFrame()
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "No historical data found" in srv.run_backtest("ZZZZ")

    def test_market_data_error_returns_no_historical_data(self, monkeypatch):
        # A MarketDataError from get_intraday_bars (unrecoverable provider
        # failure across the whole FMP/yfinance fallback chain) is
        # the "no data" case here, matching the pre-existing "empty result
        # from yfinance" -> "No historical data found" contract.
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.side_effect = md_mod.MarketDataError("all providers failed")
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        assert "No historical data found" in srv.run_backtest("ZZZZ")

    def test_happy_path_delegates_to_simulation_engine(self, monkeypatch):
        import simulation_engine
        import data.market_data as md_mod

        idx = pd.bdate_range("2024-01-01", periods=10)
        hist = pd.DataFrame(
            {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100}, index=idx
        )
        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = hist
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        called = {}

        def _fake_sim(df, market_cap=None):
            called["columns"] = list(df.columns)
            called["market_cap"] = market_cap
            print("Backtrader simulation output")

        monkeypatch.setattr(simulation_engine, "run_backtrader_simulation", _fake_sim)

        result = srv.run_backtest("AAPL", "1y")

        assert "Backtest Results for AAPL" in result
        assert "Backtrader simulation output" in result
        # Column names lowercased for the Backtrader feed.
        assert called["columns"] == ["open", "high", "low", "close", "volume"]
        fake_provider.get_intraday_bars.assert_called_once_with("AAPL", lookback_days=365)

    def test_market_cap_resolved_and_threaded_to_simulation_engine(self, monkeypatch):
        """Regression: run_backtest used to call run_backtrader_simulation(df) with no
        market cap at all, so TieredCostModel's liquidity-tier cost differentiation was
        never actually exercised through this tool. A resolvable real marketCap must now
        be threaded through to the simulation engine."""
        import simulation_engine
        import data.market_data as md_mod

        idx = pd.bdate_range("2024-01-01", periods=10)
        hist = pd.DataFrame(
            {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100}, index=idx
        )
        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = hist
        fake_provider.get_fundamentals.return_value = {"marketCap": 5_000_000_000.0}
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        called = {}

        def _fake_sim(df, market_cap=None):
            called["market_cap"] = market_cap

        monkeypatch.setattr(simulation_engine, "run_backtrader_simulation", _fake_sim)

        srv.run_backtest("AAPL", "1y")

        assert called["market_cap"] == 5_000_000_000.0
        fake_provider.get_fundamentals.assert_called_once_with("AAPL")

    def test_market_cap_defaults_to_none_when_fundamentals_unavailable(self, monkeypatch):
        """A fundamentals fetch failure (or a bad/missing marketCap value) must degrade to
        None -- never a fabricated 0.0 (CONSTRAINT #4) -- and must never crash the backtest."""
        import simulation_engine
        import data.market_data as md_mod

        idx = pd.bdate_range("2024-01-01", periods=10)
        hist = pd.DataFrame(
            {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100}, index=idx
        )
        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = hist
        fake_provider.get_fundamentals.side_effect = md_mod.MarketDataError("fundamentals unavailable")
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        called = {}

        def _fake_sim(df, market_cap=None):
            called["market_cap"] = market_cap

        monkeypatch.setattr(simulation_engine, "run_backtrader_simulation", _fake_sim)

        result = srv.run_backtest("AAPL", "1y")

        assert "Backtest Results for AAPL" in result
        assert called["market_cap"] is None

    def test_engine_exception_degrades_to_error_string(self, monkeypatch):
        import simulation_engine
        import data.market_data as md_mod

        idx = pd.bdate_range("2024-01-01", periods=10)
        hist = pd.DataFrame(
            {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 100}, index=idx
        )
        fake_provider = MagicMock()
        fake_provider.get_intraday_bars.return_value = hist
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        def _raise(df, market_cap=None):
            raise RuntimeError("cerebro exploded")

        monkeypatch.setattr(simulation_engine, "run_backtrader_simulation", _raise)

        assert "Backtest failed" in srv.run_backtest("AAPL")


# ---------------------------------------------------------------------------
# get_signal_breakdown
# ---------------------------------------------------------------------------


class TestGetSignalBreakdown:
    """Builds DailySignals via the real database_setup.initialize_database
    schema (config.COLUMN_SCHEMA-driven, "Symbol"/"timestamp" columns) rather
    than a hand-typed fixture -- a hand-typed fixture that happened to match
    the tool's (buggy) lowercase "symbol"/"date" query previously let this
    exact schema mismatch ship undetected (the tool crashed with "no such
    column: date" against the real table on every call)."""

    def test_missing_db_returns_error(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        assert "not found" in srv.get_signal_breakdown("AAPL")

    def test_symbol_not_found(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")

        result = srv.get_signal_breakdown("aapl")
        assert "No signals found for AAPL" in result
        # Finding #6: say the live pipeline has not scored it and point at the
        # queue intent's context, instead of implying AAPL has no signals.
        assert "has not scored it" in result
        assert "not evidence" in result
        assert "`context`" in result and "execution_queue.json" in result

    def test_renders_most_recent_row_excluding_meta_keys(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")

        conn = sqlite3.connect("quant_platform.db")
        conn.execute(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Score") VALUES (?, ?, ?)',
            ("AAPL", "2026-01-01 09:30:00", 42.5),
        )
        conn.execute(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Score") VALUES (?, ?, ?)',
            ("AAPL", "2026-01-02 09:30:00", 50.0),
        )
        conn.commit()
        conn.close()

        result = srv.get_signal_breakdown("aapl")

        assert "Signal Breakdown: AAPL (2026-01-02 09:30:00)" in result
        assert "**Score**: 50.0" in result
        # Meta keys must not be rendered as "signal" rows.
        assert "**id**" not in result
        assert "**Symbol**" not in result
        assert "**timestamp**" not in result


class TestGetSignalBreakdownFromLivePanel:
    """get_signal_breakdown reads signal_module_scores_daily, the per-module
    score panel every live daemon cycle writes, written here through the real
    SignalScorePanelStore so the schema cannot drift from production."""

    def _db_url(self, tmp_path):
        return f"sqlite:///{tmp_path / 'quant_platform.db'}"

    def _seed(self, tmp_path):
        from data.signal_score_panel_store import SignalScorePanelStore

        store = SignalScorePanelStore(self._db_url(tmp_path))
        store.write_day("2026-11-20", [("JPM", "momentum", 0.10)])
        store.write_day(
            "2026-11-23",
            [
                ("JPM", "momentum", 0.25),
                ("JPM", "rsi2_mean_reversion", -0.5),
                ("JPM", "value", float("nan")),  # never stored, never rendered
                ("MSFT", "momentum", 0.9),
            ],
        )
        return store

    def test_renders_latest_trading_day_raw_scores(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        self._seed(tmp_path)
        monkeypatch.setattr(
            srv._settings, "SIGNAL_WEIGHTS", {"momentum": 0.3}, raising=False
        )

        result = srv.get_signal_breakdown("jpm")

        assert "Signal Breakdown: JPM (trading day 2026-11-23)" in result
        assert "**momentum**: +0.2500 (weight 0.3)" in result
        assert "**rsi2_mean_reversion**: -0.5000" in result
        # rsi2 has no configured weight: nothing invented for it.
        assert "rsi2_mean_reversion**: -0.5000 (weight" not in result
        # Older day, NaN score and other symbols never leak in.
        assert "+0.1000" not in result
        assert "value" not in result.split("```json")[0].split("before weighting")[1]
        assert "+0.9000" not in result
        payload = json.loads(result.split("```json")[1].split("```")[0])
        assert payload["symbol"] == "JPM"
        assert payload["tree"]["value"] is None  # no fabricated composite
        assert {c["name"]: c["value"] for c in payload["tree"]["children"]} == {
            "momentum": 0.25,
            "rsi2_mean_reversion": -0.5,
        }

    def test_panel_wins_over_legacy_daily_signals(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup

        database_setup.initialize_database("quant_platform.db")
        conn = sqlite3.connect("quant_platform.db")
        conn.execute(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Score") VALUES (?, ?, ?)',
            ("JPM", "2026-01-02 09:30:00", 50.0),
        )
        conn.commit()
        conn.close()
        self._seed(tmp_path)

        result = srv.get_signal_breakdown("JPM")
        assert "trading day 2026-11-23" in result
        assert "**Score**" not in result

    def test_symbol_outside_panel_says_not_scored(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        self._seed(tmp_path)

        result = srv.get_signal_breakdown("NVDA")
        assert "No signals found for NVDA" in result
        assert "has not scored it" in result


# ---------------------------------------------------------------------------
# generate_daily_signals
# ---------------------------------------------------------------------------


class TestGenerateDailySignals:
    """Same real-schema convention as TestGetSignalBreakdown above -- the
    real DailySignals table has no "date"/"composite_score"/"action"/
    "conviction" columns under any casing; the real columns are "Symbol",
    "Score", "Action Signal", and "Advisory_Conviction" (config.COLUMN_SCHEMA),
    plus the base "timestamp" insert-time column used for date grouping."""

    def test_missing_db_returns_error(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        assert "not found" in srv.generate_daily_signals()

    def test_no_signals_in_db(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")

        assert "Run the full pipeline first" in srv.generate_daily_signals()

    def test_top_n_ranked_by_score(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")

        conn = sqlite3.connect("quant_platform.db")
        rows = [
            ("AAPL", "2026-01-01 09:30:00", 90.0, "BUY", 0.9),
            ("MSFT", "2026-01-01 09:31:00", 50.0, "HOLD", 0.5),
            ("TSLA", "2026-01-01 09:32:00", 10.0, None, 0.1),
        ]
        conn.executemany(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Score", "Action Signal", '
            '"Advisory_Conviction") VALUES (?, ?, ?, ?, ?)',
            rows,
        )
        conn.commit()
        conn.close()

        result = srv.generate_daily_signals(top_n=2)

        assert "AAPL" in result and "MSFT" in result
        assert "TSLA" not in result  # only top 2 by Score
        aapl_idx = result.index("AAPL")
        msft_idx = result.index("MSFT")
        assert aapl_idx < msft_idx  # ranked descending
        assert "HOLD" in result  # None action defaults to HOLD elsewhere in the row, MSFT's real action


    def test_reads_the_latest_cycles_snapshot(self, monkeypatch, tmp_path):
        """DailySignals has no writer, so the tool never had an answer: it said
        "Run the full pipeline first" however often the pipeline ran."""
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)  # no database at all
        _write_snapshot(tmp_path, [
            {"symbol": "TSLA", "score": 10.0, "action": "SELL", "advisory_conviction": 0.1},
            {"symbol": "NOPE", "score": None, "action": "HOLD", "advisory_conviction": None},
            {"symbol": "AAPL", "score": 90.0, "action": "HOLD", "advisory_conviction": 0.9},
            {"symbol": "MSFT", "score": 50.0, "action": "HOLD", "advisory_conviction": None},
        ], timestamp="2026-12-01T15:00:00+00:00")

        result = srv.generate_daily_signals(top_n=2)

        assert "2026-12-01T15:00:00+00:00" in result
        assert "| 1 | `AAPL` | 90.0 | HOLD | 0.90 |" in result
        assert "| 2 | `MSFT` | 50.0 | HOLD | N/A |" in result
        assert "TSLA" not in result and "NOPE" not in result

    def test_snapshot_without_scores_says_so(self, monkeypatch, tmp_path):
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        _write_snapshot(tmp_path, [{"symbol": "AAPL", "score": None}])
        assert "scored no symbols" in srv.generate_daily_signals()


# ---------------------------------------------------------------------------
# Pilots marketplace tools (list_pilots / get_pilot_detail /
# get_pilot_performance / get_pilot_trades), plus the four retired
# Follow-a-Pilot stubs (archived 2026-09, step 4c).
#
# These wrap pilots.catalog / pilots.scoring / pilots.performance -- each of
# which already has its own
# dedicated test suite (tests/test_pilots_*.py). Tests here therefore focus
# on the MCP tool WIRING: arg validation, markdown+json rendering, unknown-
# pilot 404-equivalent messages, and dead-letter degradation -- not on
# re-proving the pilots.* layer's own math. ``catalog.get_pilot``/
# ``list_pilots`` are real (pure, static, dependency-light) rather than
# mocked; the snapshot/performance/follow layers are monkeypatched for
# determinism.
# ---------------------------------------------------------------------------


class TestListPilots:
    def test_no_snapshot_renders_dashes_and_json(self, monkeypatch):
        import pilots.scoring as scoring_mod

        monkeypatch.setattr(scoring_mod, "load_snapshot", lambda *a, **k: None)

        result = srv.list_pilots()

        assert "# Pilots Marketplace" in result
        assert "trend-following" in result
        assert "```json" in result
        payload = json.loads(result.split("```json")[1].split("```")[0])
        assert isinstance(payload, list) and payload
        assert all(row["holdings_count"] == 0 for row in payload)

    def test_exception_degrades(self, monkeypatch):
        import pilots.catalog as catalog_mod

        def _raise(*a, **k):
            raise RuntimeError("catalog boom")

        monkeypatch.setattr(catalog_mod, "list_pilots", _raise)

        result = srv.list_pilots()
        assert "Failed to list pilots" in result


class TestGetPilotDetail:
    def test_unknown_pilot(self):
        result = srv.get_pilot_detail("does-not-exist")
        assert "No such pilot 'does-not-exist'" in result
        assert "trend-following" in result

    def test_no_snapshot_degrades_honestly(self, monkeypatch):
        import pilots.scoring as scoring_mod

        monkeypatch.setattr(scoring_mod, "load_snapshot", lambda *a, **k: None)

        result = srv.get_pilot_detail("trend-following")

        assert "No state snapshot yet" in result
        assert '"holdings": []' in result

    def test_happy_path_with_holdings(self, monkeypatch):
        import pilots.performance as performance_mod
        import pilots.scoring as scoring_mod

        fake_snapshot = {"timestamp": "2026-01-01T00:00:00Z", "signals": []}
        monkeypatch.setattr(scoring_mod, "load_snapshot", lambda *a, **k: fake_snapshot)
        monkeypatch.setattr(
            scoring_mod,
            "pilot_holdings",
            lambda pilot, snap, top_n=None: [
                {"symbol": "AAPL", "weight": 0.6, "score": 0.5, "price": 150.0, "sector": "Technology"}
            ],
        )
        monkeypatch.setattr(
            scoring_mod, "sector_allocation", lambda holdings: [{"sector": "Technology", "weight": 0.6}]
        )
        monkeypatch.setattr(
            scoring_mod,
            "pilot_trades",
            lambda pilot, **k: [{"date": "2026-01-02", "symbol": "AAPL", "side": "ENTER", "weight_delta": 0.6}],
        )
        monkeypatch.setattr(
            performance_mod,
            "pilot_headline",
            lambda pilot, **k: {"sharpe": 1.2, "dsr": 0.99, "pbo": 0.1, "max_drawdown": 0.2, "deployable": True},
        )

        result = srv.get_pilot_detail("trend-following")

        assert "AAPL" in result
        assert "Technology" in result
        assert "```json" in result

    def test_exception_degrades(self, monkeypatch):
        import pilots.catalog as catalog_mod

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(catalog_mod, "get_pilot", _raise)

        result = srv.get_pilot_detail("trend-following")
        assert "Failed to get pilot detail" in result


class TestComparePilots:
    def test_too_few_rejected(self):
        result = srv.compare_pilots(["trend-following"])
        assert "compare_pilots needs 2-3 distinct pilot ids" in result
        assert "(got 1)" in result

    def test_empty_rejected(self):
        result = srv.compare_pilots([])
        assert "compare_pilots needs 2-3 distinct pilot ids" in result
        assert "(got 0)" in result

    def test_too_many_rejected(self):
        result = srv.compare_pilots(
            ["trend-following", "dip-buyer", "macd-trend", "multifactor"]
        )
        assert "compare_pilots needs 2-3 distinct pilot ids" in result
        assert "(got 4)" in result

    def test_duplicates_deduped_then_rejected_if_below_min(self):
        # Two duplicate ids of the SAME pilot dedupe to 1, below the 2-pilot floor.
        result = srv.compare_pilots(["trend-following", "trend-following"])
        assert "(got 1)" in result

    def test_unknown_pilot_id(self):
        result = srv.compare_pilots(["trend-following", "does-not-exist"])
        assert "No such pilot 'does-not-exist'" in result

    def test_invalid_range(self):
        result = srv.compare_pilots(["trend-following", "dip-buyer"], range="5Y")
        assert "Invalid range '5Y'" in result

    def test_two_pilot_happy_path_with_curves(self, monkeypatch):
        import pilots.performance as performance_mod
        import pilots.scoring as scoring_mod

        monkeypatch.setattr(scoring_mod, "load_snapshot", lambda *a, **k: None)
        monkeypatch.setattr(
            performance_mod,
            "pilot_headline",
            lambda pilot, **k: {
                "sharpe": 1.2,
                "dsr": 0.99,
                "pbo": 0.1,
                "max_drawdown": 0.2,
                "deployable": True,
            },
        )
        monkeypatch.setattr(
            performance_mod,
            "pilot_performance",
            lambda pilot, range="1M", **k: {
                "metrics": {"sharpe": 1.2},
                "curve": [
                    {"date": "2026-01-01", "value": 100.0},
                    {"date": "2026-01-02", "value": 101.0},
                ],
                "benchmark": None,
                "macro_benchmark": None,
                "reason": None,
                "range": range,
            },
        )

        result = srv.compare_pilots(["trend-following", "dip-buyer"], range="1m")

        assert "# Compare Pilots — 1M" in result
        assert "trend-following" in result
        assert "dip-buyer" in result
        assert "2 points" in result
        assert "```json" in result
        payload = json.loads(result.split("```json")[1].split("```")[0])
        assert len(payload) == 2
        assert payload[0]["id"] == "trend-following"
        assert payload[0]["performance"]["curve"] == [
            {"date": "2026-01-01", "value": 100.0},
            {"date": "2026-01-02", "value": 101.0},
        ]

    def test_three_pilot_happy_path(self, monkeypatch):
        import pilots.performance as performance_mod
        import pilots.scoring as scoring_mod

        monkeypatch.setattr(scoring_mod, "load_snapshot", lambda *a, **k: None)
        monkeypatch.setattr(
            performance_mod,
            "pilot_headline",
            lambda pilot, **k: {
                "sharpe": None,
                "dsr": None,
                "pbo": None,
                "max_drawdown": None,
                "deployable": None,
            },
        )
        monkeypatch.setattr(
            performance_mod,
            "pilot_performance",
            lambda pilot, range="1M", **k: {
                "metrics": None,
                "curve": None,
                "benchmark": None,
                "macro_benchmark": None,
                "reason": "no validated backtest for this pilot",
                "range": range,
            },
        )

        result = srv.compare_pilots(["trend-following", "dip-buyer", "macd-trend"])

        payload = json.loads(result.split("```json")[1].split("```")[0])
        assert len(payload) == 3
        for row in payload:
            assert row["performance"]["curve"] is None
            assert row["headline"]["deployable"] is None
        assert "No validated backtest available." in result

    def test_missing_curve_degrades_honestly_not_fabricated(self, monkeypatch):
        import pilots.performance as performance_mod
        import pilots.scoring as scoring_mod

        monkeypatch.setattr(scoring_mod, "load_snapshot", lambda *a, **k: None)
        monkeypatch.setattr(
            performance_mod,
            "pilot_headline",
            lambda pilot, **k: {
                "sharpe": None,
                "dsr": None,
                "pbo": None,
                "max_drawdown": None,
                "deployable": None,
            },
        )
        monkeypatch.setattr(
            performance_mod,
            "pilot_performance",
            lambda pilot, range="1M", **k: {
                "metrics": None,
                "curve": None,
                "benchmark": None,
                "macro_benchmark": None,
                "reason": "no validation summary found",
                "range": range,
            },
        )

        result = srv.compare_pilots(["trend-following", "dip-buyer"])

        assert "unavailable (no validation summary found)" in result
        payload = json.loads(result.split("```json")[1].split("```")[0])
        assert all(row["performance"]["curve"] is None for row in payload)

    def test_exception_degrades(self, monkeypatch):
        import pilots.catalog as catalog_mod

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(catalog_mod, "get_pilot", _raise)

        result = srv.compare_pilots(["trend-following", "dip-buyer"])
        assert "Failed to compare pilots" in result


class TestGetPilotPerformance:
    def test_unknown_pilot(self):
        assert "No such pilot" in srv.get_pilot_performance("nope", "1M")

    def test_invalid_range(self):
        result = srv.get_pilot_performance("trend-following", "5Y")
        assert "Invalid range '5Y'" in result

    def test_case_insensitive_range_and_metrics_rendering(self, monkeypatch):
        import pilots.performance as performance_mod

        monkeypatch.setattr(
            performance_mod,
            "pilot_performance",
            lambda pilot, range="1M", **k: {
                "metrics": {"sharpe": 1.1, "dsr": 0.98, "pbo": 0.05, "max_drawdown": 0.15, "deployable": True},
                "curve": [{"date": "2026-01-01", "value": 100.0}, {"date": "2026-01-02", "value": 101.0}],
                "benchmark": None,
                "macro_benchmark": None,
                "reason": None,
                "range": range,
            },
        )

        result = srv.get_pilot_performance("trend-following", "1m")

        assert "1M" in result
        assert "2 points" in result
        assert "```json" in result

    def test_no_backtest_reason_surfaced(self, monkeypatch):
        import pilots.performance as performance_mod

        monkeypatch.setattr(
            performance_mod,
            "pilot_performance",
            lambda pilot, range="1M", **k: {
                "metrics": None,
                "curve": None,
                "benchmark": None,
                "macro_benchmark": None,
                "reason": "no validated backtest for this pilot",
                "range": range,
            },
        )

        result = srv.get_pilot_performance("regime-navigator", "1M")
        assert "no validated backtest for this pilot" in result

    def test_exception_degrades(self, monkeypatch):
        import pilots.performance as performance_mod

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(performance_mod, "pilot_performance", _raise)

        result = srv.get_pilot_performance("trend-following", "1M")
        assert "Failed to get performance" in result


class TestGetPilotTrades:
    def test_unknown_pilot(self):
        assert "No such pilot" in srv.get_pilot_trades("nope")

    def test_empty_history(self, monkeypatch):
        import pilots.scoring as scoring_mod

        monkeypatch.setattr(scoring_mod, "pilot_trades", lambda *a, **k: [])

        result = srv.get_pilot_trades("trend-following")
        assert "No trade events" in result

    def test_happy_path_respects_limit(self, monkeypatch):
        import pilots.scoring as scoring_mod

        events = [
            {"date": f"2026-01-0{i}", "symbol": "AAPL", "side": "REWEIGHT", "weight_delta": 0.01 * i}
            for i in range(1, 4)
        ]
        monkeypatch.setattr(scoring_mod, "pilot_trades", lambda *a, **k: events)

        result = srv.get_pilot_trades("trend-following", limit=2)

        payload = json.loads(result.split("```json")[1].split("```")[0])
        assert payload == events[-2:]

    def test_exception_degrades(self, monkeypatch):
        import pilots.scoring as scoring_mod

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(scoring_mod, "pilot_trades", _raise)

        result = srv.get_pilot_trades("trend-following")
        assert "Failed to get trades" in result


class TestRetiredFollowTools:
    """Follow-a-Pilot was archived (2026-09, step 4c). The four tool names stay
    registered as stubs that return a clear retired message, never raise, and
    touch no follow state (the follow modules are not even importable here)."""

    @pytest.fixture(autouse=True)
    def _follow_modules_unimportable(self, monkeypatch):
        import sys as _sys

        for name in ("pilots.mirror", "pilots.follows_store", "pilots.portfolio_attribution"):
            monkeypatch.setitem(_sys.modules, name, None)

    @pytest.mark.parametrize(
        "name, call",
        [
            ("get_follows", lambda: srv.get_follows()),
            ("follow_pilot", lambda: srv.follow_pilot("trend-following", 1000.0)),
            ("unfollow_pilot", lambda: srv.unfollow_pilot("trend-following")),
            ("get_portfolio_by_pilot", lambda: srv.get_portfolio_by_pilot()),
        ],
    )
    def test_stub_returns_retired_message(self, name, call, tmp_path, monkeypatch):
        from settings import settings as _settings

        monkeypatch.setattr(_settings, "OUTPUT_DIR", tmp_path, raising=False)
        result = call()
        assert f"`{name}` is retired" in result
        assert "list_pilots" in result  # points at what still works
        assert not (tmp_path / "follows.json").exists()
        assert not (tmp_path / "execution_queue.json").exists()

    @pytest.mark.parametrize(
        "name", ["get_follows", "follow_pilot", "unfollow_pilot", "get_portfolio_by_pilot"]
    )
    def test_stub_is_read_only_and_has_no_widget(self, name):
        tool = srv.mcp._tool_manager.get_tool(name)
        assert tool is not None
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True
        assert not tool.meta

    def test_list_pilots_has_no_follow_proxies(self, monkeypatch):
        import pilots.scoring as scoring_mod

        monkeypatch.setattr(scoring_mod, "load_snapshot", lambda *a, **k: None)
        result = srv.list_pilots()
        assert "aum_proxy" not in result
        assert "followers_proxy" not in result
        assert "AUM" not in result


# ---------------------------------------------------------------------------
# get_quote -- Tool 3 of the "PR A" Pilot marketplace batch. Thin wrapper
# over data.market_data.CompositeProvider.get_latest_quote via get_provider(),
# matching api/data_api.py's GET /data/quotes error-handling convention. No
# widget; readOnlyHint=True.
# ---------------------------------------------------------------------------


class TestGetQuote:
    def test_happy_path_live_quote(self, monkeypatch):
        import data.market_data as md_mod

        ts = datetime(2026, 8, 10, 14, 30, tzinfo=None)
        quote = md_mod.Quote(
            symbol="AAPL", price=150.25, bid=150.20, ask=150.30,
            timestamp=ts, is_stale=False, source="fmp",
        )
        fake_provider = MagicMock()
        fake_provider.get_latest_quote.return_value = quote
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_quote("aapl")

        assert "# Quote: AAPL" in result
        assert "$150.25" in result
        assert "🟢 Live" in result
        assert "fmp" in result
        assert '"is_stale": false' in result
        fake_provider.get_latest_quote.assert_called_once_with("AAPL")

    def test_stale_quote_rendered_honestly(self, monkeypatch):
        import data.market_data as md_mod

        quote = md_mod.Quote(
            symbol="MSFT", price=300.0, bid=299.9, ask=300.1,
            timestamp=datetime(2026, 8, 10), is_stale=True, source="yfinance",
        )
        fake_provider = MagicMock()
        fake_provider.get_latest_quote.return_value = quote
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_quote("MSFT")

        assert "🟡 Delayed" in result
        assert '"is_stale": true' in result

    def test_nan_bid_ask_coerced_to_null(self, monkeypatch):
        import math

        import data.market_data as md_mod

        quote = md_mod.Quote(
            symbol="ILLQ", price=10.0, bid=float("nan"), ask=float("nan"),
            timestamp=datetime(2026, 8, 10), is_stale=True, source="yfinance",
        )
        fake_provider = MagicMock()
        fake_provider.get_latest_quote.return_value = quote
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_quote("ILLQ")

        assert "N/A" in result
        payload = json.loads(result.split("```json")[1].split("```")[0])
        assert payload["bid"] is None
        assert payload["ask"] is None
        assert not math.isnan(payload["price"])

    def test_market_data_error_degrades_honestly(self, monkeypatch):
        import data.market_data as md_mod

        fake_provider = MagicMock()
        fake_provider.get_latest_quote.side_effect = md_mod.MarketDataError("no data for symbol")
        monkeypatch.setattr(md_mod, "get_provider", lambda *a, **k: fake_provider, raising=False)

        result = srv.get_quote("ZZZZ")

        assert "No quote available for 'ZZZZ'" in result
        assert "Failed to get quote" not in result

    def test_generic_exception_degrades(self, monkeypatch):
        import data.market_data as md_mod

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(md_mod, "get_provider", _raise, raising=False)

        result = srv.get_quote("AAPL")
        assert "Failed to get quote for 'AAPL'" in result


# ---------------------------------------------------------------------------
# Prompt Registry version-control tools (Backlog item 9): get_registry_prompt_status,
# get_registry_prompt, diff_registry_prompt, pin_registry_prompt,
# rollback_registry_prompt, sync_prompt_registry.
#
# Uses REAL PromptRegistry + CacheManager instances (mirrors the fixture
# pattern in tests/test_prompt_registry_cli.py) rather than a MagicMock, so
# these tests exercise the actual resolution chain / cache / rollback logic
# the new tools wrap, not just their own control flow. The singleton is
# injected by monkeypatching prompt_registry.get_registry directly (the same
# approach TestPromptRegistryWiring above already uses), since every new tool
# does a local `from prompt_registry import get_registry` inside its body.
# ---------------------------------------------------------------------------


class _PRFakeStore:
    def __init__(self, manifest):
        self._manifest = manifest

    def fetch_manifest(self):
        return self._manifest


class _PRFailingStore:
    def fetch_manifest(self):
        from prompt_registry.store import RegistryFetchError
        raise RegistryFetchError("forced failure")


def _pr_make_record(body, key=None):
    from prompt_registry.models import PromptRecord
    from prompt_registry.signing import compute_sha256, sign

    sha = compute_sha256(body)
    sig = sign(body, key) if key else "unsigned"
    return PromptRecord(body=body, sha256=sha, signature=sig, created_at="2026-06-30T00:00:00Z")


def _pr_make_manifest(entries, key=None):
    from prompt_registry.models import PromptVersion, RegistryManifest

    prompts = {}
    for pid, body in entries.items():
        prompts[pid] = PromptVersion(latest="1.0.0", versions={"1.0.0": _pr_make_record(body, key=key)})
    return RegistryManifest(registry_version="test-mcp", signing_alg="HMAC-SHA256", prompts=prompts)


def _pr_make_registry(tmp_path, *, manifest=None, pins=None, enabled=True, store=None):
    from prompt_registry.cache import CacheManager
    from prompt_registry.registry import PromptRegistry

    cache = CacheManager(tmp_path)
    s = store if store is not None else (_PRFakeStore(manifest) if manifest else None)
    reg = PromptRegistry(store=s, cache=cache, pins=pins or {}, enabled=enabled)
    if manifest is not None:
        reg._manifest = manifest
    return reg


def _pr_inject(monkeypatch, reg):
    import prompt_registry as pr_pkg

    monkeypatch.setattr(pr_pkg, "get_registry", lambda: reg)


class TestGetRegistryPromptStatus:
    def test_no_ids_found_message(self, monkeypatch, tmp_path):
        import prompt_registry.cache as cache_mod

        monkeypatch.setattr(cache_mod, "list_baseline_ids", lambda: [])
        reg = _pr_make_registry(tmp_path, enabled=False)
        _pr_inject(monkeypatch, reg)

        assert "No prompt IDs found" in srv.get_registry_prompt_status()

    def test_renders_markdown_table_with_pin_and_cache_counts(self, monkeypatch, tmp_path):
        manifest = _pr_make_manifest({"custom.test.prompt": "REMOTE BODY"})
        reg = _pr_make_registry(tmp_path, manifest=manifest, pins={"custom.pinned.prompt": "2.0.0"})
        reg._cache.write("custom.pinned.prompt", "1.0.0", _pr_make_record("v1 body"))
        reg._cache.write("custom.pinned.prompt", "2.0.0", _pr_make_record("v2 body"))
        _pr_inject(monkeypatch, reg)

        result = srv.get_registry_prompt_status()

        assert "custom.test.prompt" in result
        assert "remote" in result
        assert "custom.pinned.prompt" in result
        assert "2.0.0" in result  # pinned version shown in its own column
        assert "| 2 |" in result  # cache count of 2 cached versions

    def test_disabled_registry_shows_banner(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path, enabled=False, pins={"custom.test.prompt": "1.0.0"})
        _pr_inject(monkeypatch, reg)

        result = srv.get_registry_prompt_status()

        assert "disabled" in result.lower()


class TestGetRegistryPrompt:
    def test_resolved_body_no_version_uses_remote(self, monkeypatch, tmp_path):
        manifest = _pr_make_manifest({"custom.test.prompt": "REMOTE BODY TEXT"})
        reg = _pr_make_registry(tmp_path, manifest=manifest)
        _pr_inject(monkeypatch, reg)

        result = srv.get_registry_prompt("custom.test.prompt")

        assert "REMOTE BODY TEXT" in result
        assert "custom.test.prompt" in result

    def test_specific_version_found_in_cache(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("CACHED BODY"))
        _pr_inject(monkeypatch, reg)

        result = srv.get_registry_prompt("custom.test.prompt", version="1.0.0")

        assert "CACHED BODY" in result

    def test_specific_version_not_found(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        _pr_inject(monkeypatch, reg)

        result = srv.get_registry_prompt("custom.test.prompt", version="9.9.9")

        assert "not found" in result

    def test_unknown_id_degrades_to_sentinel_message(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        _pr_inject(monkeypatch, reg)

        result = srv.get_registry_prompt("totally_unknown_prompt_id_zzz")

        assert "no body" in result.lower()

    def test_baseline_fallback_when_no_pin_remote_or_cache(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        _pr_inject(monkeypatch, reg)

        result = srv.get_registry_prompt("master_preprompt")

        # Baseline is always present for a known baseline id (CONSTRAINT #4).
        assert "ADVISORY_ONLY" in result


class TestDiffRegistryPrompt:
    def test_diff_produces_unified_diff(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("line one\nline two\n"))
        reg._cache.write("custom.test.prompt", "2.0.0", _pr_make_record("line one\nline TWO CHANGED\n"))
        _pr_inject(monkeypatch, reg)

        result = srv.diff_registry_prompt("custom.test.prompt", "1.0.0", "2.0.0")

        assert "-line two" in result
        assert "+line TWO CHANGED" in result

    def test_no_differences_between_identical_versions(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("same body\n"))
        _pr_inject(monkeypatch, reg)

        result = srv.diff_registry_prompt("custom.test.prompt", "1.0.0", "1.0.0")

        assert "No differences" in result

    def test_version_a_not_found(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("body"))
        _pr_inject(monkeypatch, reg)

        result = srv.diff_registry_prompt("custom.test.prompt", "9.9.9", "1.0.0")

        assert "9.9.9" in result and "not found" in result

    def test_version_b_not_found(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("body"))
        _pr_inject(monkeypatch, reg)

        result = srv.diff_registry_prompt("custom.test.prompt", "1.0.0", "9.9.9")

        assert "9.9.9" in result and "not found" in result


class TestPinRegistryPrompt:
    def test_missing_version_returns_error_and_does_not_set_pin(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        _pr_inject(monkeypatch, reg)

        result = srv.pin_registry_prompt("custom.test.prompt", "9.9.9")

        assert "not found" in result
        assert "pin NOT set" in result
        assert "custom.test.prompt" not in reg._pins

    def test_valid_version_sets_pin_and_writes_env(self, monkeypatch, tmp_path):
        import shared.env_io as env_io
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("body"))
        _pr_inject(monkeypatch, reg)

        env_file = tmp_path / ".env"
        monkeypatch.setattr(env_io, "ENV_PATH", env_file)

        result = srv.pin_registry_prompt("custom.test.prompt", "1.0.0")

        assert "Pinned" in result
        assert reg._pins["custom.test.prompt"] == "1.0.0"
        written = json.loads(env_file.read_text(encoding="utf-8").split("=", 1)[1].strip().strip("'\""))
        assert written == {"custom.test.prompt": "1.0.0"}

    def test_pin_passes_a_real_dict_not_a_pre_encoded_json_string(self, monkeypatch, tmp_path):
        """Regression guard: gui/panels/prompt_registry.py's Streamlit tab calls
        env_io.write_setting("PROMPT_REGISTRY_PINS", json.dumps(...)) -- since
        write_setting's _encode_value() ALSO json.dumps()'s JSON-classified
        keys, that pre-encodes the value TWICE, writing a JSON string literal
        wrapping the real dict rather than the dict itself. This tool must
        pass the dict straight through instead."""
        import shared.env_io as env_io
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("body"))
        _pr_inject(monkeypatch, reg)

        captured = {}
        monkeypatch.setattr(
            env_io, "write_setting",
            lambda key, value: captured.setdefault(key, value) or "",
        )

        srv.pin_registry_prompt("custom.test.prompt", "1.0.0")

        assert captured["PROMPT_REGISTRY_PINS"] == {"custom.test.prompt": "1.0.0"}
        assert isinstance(captured["PROMPT_REGISTRY_PINS"], dict)

    def test_env_write_failure_degrades_to_in_memory_pin(self, monkeypatch, tmp_path):
        import shared.env_io as env_io
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("body"))
        _pr_inject(monkeypatch, reg)

        def _raise(*a, **k):
            raise env_io.DisallowedKeyError("simulated allowlist regression")

        monkeypatch.setattr(env_io, "write_setting", _raise)

        result = srv.pin_registry_prompt("custom.test.prompt", "1.0.0")

        assert "in-memory" in result
        assert reg._pins["custom.test.prompt"] == "1.0.0"  # pin still applied this session


class TestRollbackRegistryPrompt:
    def test_no_older_cached_version_reports_honestly(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("only version"))
        _pr_inject(monkeypatch, reg)

        result = srv.rollback_registry_prompt("custom.test.prompt")

        assert "Cannot roll back" in result
        assert "no older cached version" in result

    def test_no_cached_versions_at_all_reports_honestly(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path)
        _pr_inject(monkeypatch, reg)

        result = srv.rollback_registry_prompt("never_cached_prompt_id")

        assert "Cannot roll back" in result

    def test_rollback_success_writes_env(self, monkeypatch, tmp_path):
        import shared.env_io as env_io
        import time as _time

        reg = _pr_make_registry(tmp_path)
        reg._cache.write("custom.test.prompt", "1.0.0", _pr_make_record("v1"))
        _time.sleep(0.01)
        reg._cache.write("custom.test.prompt", "2.0.0", _pr_make_record("v2"))
        _pr_inject(monkeypatch, reg)

        env_file = tmp_path / ".env"
        monkeypatch.setattr(env_io, "ENV_PATH", env_file)

        result = srv.rollback_registry_prompt("custom.test.prompt")

        assert "Rolled back" in result
        assert reg._pins["custom.test.prompt"] == "1.0.0"
        assert "PROMPT_REGISTRY_PINS" in env_file.read_text(encoding="utf-8")


class TestSyncPromptRegistry:
    def test_disabled_registry_reports_honestly(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path, enabled=False)
        _pr_inject(monkeypatch, reg)

        result = srv.sync_prompt_registry()

        assert "disabled" in result.lower()

    def test_no_store_configured_reports_honestly(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path, enabled=True, store=None)
        _pr_inject(monkeypatch, reg)

        result = srv.sync_prompt_registry()

        assert "No remote store configured" in result

    def test_successful_sync_reports_manifest_info(self, monkeypatch, tmp_path):
        manifest = _pr_make_manifest({"custom.test.prompt": "REMOTE BODY"})
        reg = _pr_make_registry(tmp_path, enabled=True, store=_PRFakeStore(manifest))
        _pr_inject(monkeypatch, reg)

        result = srv.sync_prompt_registry()

        assert "Sync complete" in result
        assert "test-mcp" in result

    def test_failed_sync_reports_failure(self, monkeypatch, tmp_path):
        reg = _pr_make_registry(tmp_path, enabled=True, store=_PRFailingStore())
        _pr_inject(monkeypatch, reg)

        result = srv.sync_prompt_registry()

        assert "Sync failed" in result


# ---------------------------------------------------------------------------
# read_platform_logs — logs/investyo.log path fix
# ---------------------------------------------------------------------------


class TestReadPlatformLogsFindsLogsSubdirectory:
    """Regression test for the path bug: read_platform_logs used to only
    os.listdir(".") for *.log files, so it never found the REAL rotating log
    file alerting.py::setup_logging actually writes (logs/investyo.log, one
    directory down). Fixed to also look inside logs/."""

    def test_finds_investyo_log_in_logs_subdir(self, monkeypatch, tmp_path):
        # logs_subdir now resolves via settings.LOCAL_DATA_ROOT / "logs"
        # (settings.LOCAL_DATA_ROOT, Bucket 3) rather than a CWD-relative
        # "logs" dir, so point LOCAL_DATA_ROOT at tmp_path.
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        monkeypatch.setattr(srv._settings, "LOCAL_DATA_ROOT", tmp_path)
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        (logs_dir / "investyo.log").write_text("line1\nline2\nline3\n", encoding="utf-8")

        result = srv.read_platform_logs(lines=2)

        assert "investyo.log" in result
        assert "line2" in result
        assert "line3" in result

    def test_still_finds_cwd_log_files_too(self, monkeypatch, tmp_path):
        """Backward-compat: a *.log file directly in the cwd (not under
        logs/) is still found -- pins the pre-existing behavior/test."""
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        # Point LOCAL_DATA_ROOT somewhere with no "logs" subdir so this test
        # only exercises the cwd fallback, not the real operator's local data root.
        monkeypatch.setattr(srv._settings, "LOCAL_DATA_ROOT", tmp_path / "_unused_local_data_root")
        (tmp_path / "app.log").write_text("a\nb\n", encoding="utf-8")

        result = srv.read_platform_logs(lines=10)

        assert "app.log" in result

    def test_finds_both_logs_subdir_and_cwd_files(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        monkeypatch.setattr(srv._settings, "LOCAL_DATA_ROOT", tmp_path)
        logs_dir = tmp_path / "logs"
        logs_dir.mkdir()
        (logs_dir / "investyo.log").write_text("db line\n", encoding="utf-8")
        (tmp_path / "other.log").write_text("other line\n", encoding="utf-8")

        result = srv.read_platform_logs(lines=10)

        assert "investyo.log" in result
        assert "other.log" in result


# ==============================================================================
# PHASE 1: READ-ONLY ANALYTICS TOOLS TESTS
# ==============================================================================

class TestGetVarEsMetrics:
    """get_var_es_metrics computes REAL historical/parametric VaR & ES from
    daily returns derived from HistoricalStore.get_bars -- never a hardcoded
    figure. These tests confirm (a) two different return series produce
    DIFFERENT VaR/ES numbers, (b) the honest insufficient-history path is
    exercised and distinct from the computed path, and (c) a deterministic
    fixture produces a real number within an analytically-derivable bound."""

    def test_insufficient_history(self, monkeypatch):
        from investyo_mcp_server import get_var_es_metrics
        def mock_get_bars(self, ticker, lookback_days=504):
            import pandas as pd
            return pd.DataFrame()
        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)
        result = get_var_es_metrics("AAPL")
        assert "insufficient history" in result
        assert "AAPL" in result
        # Never a fabricated percentage alongside the honest-unavailable message.
        assert "VaR" not in result

    def test_degenerate_std_guard(self, monkeypatch):
        """A flat (zero-variance) price series must degrade honestly per the
        repo's < 1e-12 degenerate-std convention, never emit a fabricated
        VaR/ES computed from near-zero noise."""
        from investyo_mcp_server import get_var_es_metrics
        import pandas as pd
        def mock_get_bars(self, ticker, lookback_days=504):
            dates = pd.date_range("2020-01-01", periods=300)
            return pd.DataFrame({"Close": [100.0] * 300}, index=dates)
        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)
        result = get_var_es_metrics("FLAT")
        assert "insufficient history" in result
        assert "degenerate" in result

    def test_valid_history_historical_method(self, monkeypatch):
        from investyo_mcp_server import get_var_es_metrics
        import numpy as np
        import pandas as pd
        dates = pd.date_range("2020-01-01", periods=300)
        np.random.seed(42)
        returns = np.random.normal(0.001, 0.02, size=300)
        prices = (1 + returns).cumprod() * 100

        def mock_get_bars(self, ticker, lookback_days=504):
            return pd.DataFrame({"Close": prices}, index=dates)
        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)

        result_hist = get_var_es_metrics("AAPL", method="historical")
        assert "VaR (95%)" in result_hist
        assert "Expected Shortfall" in result_hist
        assert "Method: historical" in result_hist

        # Real, independently-computed expectation from the same fixture
        # returns series -- not a hardcoded literal.
        real_returns = pd.Series(prices).pct_change().dropna()
        expected_var = np.percentile(real_returns, 5)
        expected_es = real_returns[real_returns <= expected_var].mean()
        assert f"{expected_var:.4%}" in result_hist
        assert f"{expected_es:.4%}" in result_hist

        result_param = get_var_es_metrics("AAPL", method="parametric")
        assert "VaR (95%)" in result_param
        assert "Method: parametric" in result_param
        # Parametric and historical VaR/ES on the same series must not be
        # identical formulas wearing different labels -- confirm they
        # produce genuinely different numbers.
        assert result_param != result_hist

    def test_different_tickers_produce_different_output(self, monkeypatch):
        """Proves the tool is not a hardcoded stub: two distinct return
        series for two distinct tickers must produce distinct VaR/ES."""
        from investyo_mcp_server import get_var_es_metrics
        import numpy as np
        import pandas as pd
        dates = pd.date_range("2020-01-01", periods=300)

        def make_mock(seed, vol):
            def mock_get_bars(self, ticker, lookback_days=504):
                np.random.seed(seed)
                rets = np.random.normal(0.0, vol, size=300)
                prices = (1 + rets).cumprod() * 100
                return pd.DataFrame({"Close": prices}, index=dates)
            return mock_get_bars

        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", make_mock(1, 0.01))
        result_low_vol = get_var_es_metrics("LOWVOL")

        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", make_mock(2, 0.08))
        result_high_vol = get_var_es_metrics("HIGHVOL")

        assert result_low_vol != result_high_vol


class TestRunStressScenarioSimulation:
    """run_stress_scenario_simulation reuses the real
    validation.stress_scenarios.STRESS_SCENARIOS windows against a real
    (cache-only) Robinhood account snapshot's positions and real bars."""

    def test_invalid_portfolio(self):
        from investyo_mcp_server import run_stress_scenario_simulation
        res = run_stress_scenario_simulation("fake", "OCT_2008")
        assert "Only 'live' portfolio_id is currently supported" in res

    def test_scenario_not_found(self):
        """An unknown scenario name is an honest error, never a silently
        substituted default window."""
        from investyo_mcp_server import run_stress_scenario_simulation
        res = run_stress_scenario_simulation("live", "FAKE_SCENARIO")
        assert "scenario not found" in res
        assert "OCT_2008" in res  # lists the real available scenarios

    def test_no_cached_snapshot_degrades_honestly(self, monkeypatch):
        """This tool must never trigger a live broker login and must never
        fabricate a portfolio -- when fetch_account_snapshot(allow_live_fetch=False)
        has no cache to fall back on, it raises, and the tool must surface
        that as an honest, clearly-labeled unavailable message."""
        from investyo_mcp_server import run_stress_scenario_simulation

        def mock_fetch(*args, **kwargs):
            assert kwargs.get("allow_live_fetch") is False, (
                "must call fetch_account_snapshot with allow_live_fetch=False "
                "to guarantee no live broker login is ever attempted"
            )
            raise RuntimeError("No cached Robinhood account snapshot available")

        monkeypatch.setattr("data.robinhood_portfolio.fetch_account_snapshot", mock_fetch)
        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "No cached Robinhood account snapshot available" in res
        # Never a fabricated drawdown alongside the honest-unavailable message.
        assert "Max Drawdown" not in res

    def test_success_uses_real_position_values_and_bars(self, monkeypatch):
        """Exercises the real returns_fn closure end-to-end (does NOT mock
        out run_stress_scenario itself) against a real dict-keyed
        AccountSnapshot.positions and real PortfolioPosition objects, to
        prove the dict .values() iteration and weighting actually work."""
        from investyo_mcp_server import run_stress_scenario_simulation
        from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition
        from datetime import datetime, timezone
        import pandas as pd
        import numpy as np

        def mock_fetch(*args, allow_live_fetch=True, **kwargs):
            return AccountSnapshot(
                positions={
                    "AAPL": PortfolioPosition(
                        symbol="AAPL", quantity=10.0, average_cost=100.0,
                        current_price=150.0, market_value=1500.0,
                        unrealized_pl=500.0, unrealized_pl_pct=50.0,
                        dividends_received=0.0, name="Apple Inc.",
                    ),
                },
                buying_power=1000.0,
                total_equity=2500.0,
                total_dividends=0.0,
                fetched_at=datetime.now(timezone.utc),
            )

        def mock_get_bars(self, symbol, lookback_days=5000, **kwargs):
            dates = pd.date_range("2008-09-01", "2008-11-30", freq="B")
            np.random.seed(7)
            rets = np.random.normal(-0.01, 0.03, size=len(dates))
            prices = (1 + rets).cumprod() * 100
            return pd.DataFrame({"Close": prices}, index=dates)

        monkeypatch.setattr("data.robinhood_portfolio.fetch_account_snapshot", mock_fetch)
        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)

        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "Scenario: OCT_2008" in res
        assert "Max Drawdown" in res
        assert "Survived" in res
        # Real computed max drawdown must be a finite, bounded fraction --
        # not a fabricated placeholder value.
        import re
        m = re.search(r"Max Drawdown: (-?\d+\.\d+)%", res)
        assert m is not None
        dd = float(m.group(1))
        assert 0.0 <= dd <= 100.0

    def _snap(self, symbols):
        from data.robinhood_portfolio import AccountSnapshot, PortfolioPosition
        from datetime import datetime, timezone

        return AccountSnapshot(
            positions={
                s: PortfolioPosition(
                    symbol=s, quantity=10.0, average_cost=100.0,
                    current_price=100.0, market_value=1000.0,
                    unrealized_pl=0.0, unrealized_pl_pct=0.0,
                    dividends_received=0.0, name=s,
                )
                for s in symbols
            },
            buying_power=0.0, total_equity=1000.0 * len(symbols),
            total_dividends=0.0, fetched_at=datetime.now(timezone.utc),
        )

    def test_positions_without_bars_are_reported_not_silently_dropped(self, monkeypatch):
        """f0350: a symbol with no bars used to vanish while its weight stayed
        in total_value (shrinking the loss); it must be named in the output."""
        from investyo_mcp_server import run_stress_scenario_simulation
        import pandas as pd
        import numpy as np

        monkeypatch.setattr(
            "data.robinhood_portfolio.fetch_account_snapshot",
            lambda *a, **k: self._snap(["AAA", "BBB", "CCC"]),
        )

        def mock_get_bars(self, symbol, lookback_days=5000, **kwargs):
            if symbol == "CCC":
                return pd.DataFrame()
            dates = pd.date_range("2008-09-01", "2008-11-30", freq="B")
            np.random.seed(3)
            prices = (1 + np.random.normal(-0.01, 0.02, size=len(dates))).cumprod() * 100
            return pd.DataFrame({"Close": prices}, index=dates)

        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)
        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "Scenario: OCT_2008" in res
        assert "Excluded (no price history in window): CCC" in res
        assert "Coverage: 66.7%" in res

    def test_too_little_coverage_fails_closed(self, monkeypatch):
        from investyo_mcp_server import run_stress_scenario_simulation
        import pandas as pd
        import numpy as np

        monkeypatch.setattr(
            "data.robinhood_portfolio.fetch_account_snapshot",
            lambda *a, **k: self._snap(["AAA", "BBB", "CCC"]),
        )

        def mock_get_bars(self, symbol, lookback_days=5000, **kwargs):
            if symbol != "AAA":
                return pd.DataFrame()
            dates = pd.date_range("2008-09-01", "2008-11-30", freq="B")
            return pd.DataFrame({"Close": np.linspace(100, 80, len(dates))}, index=dates)

        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)
        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "Stress test failed" in res
        assert "BBB" in res and "CCC" in res

    # Batch review 13 (br002): the replay aligns on the union of dates and
    # renormalizes per day; an inner join used to drop every day before one
    # symbol's first bar for the whole book (the crash went unreplayed while
    # coverage still read 100%).
    @staticmethod
    def _crash_bars(start="2008-09-01"):
        import numpy as np
        import pandas as pd

        dates = pd.date_range(start, "2008-11-30", freq="B")
        close = np.full(len(dates), 100.0)
        crash = (dates >= "2008-10-06") & (dates <= "2008-10-10")
        rets = np.where(crash, -0.08, 0.001)
        close = 100.0 * np.cumprod(1 + rets)
        return pd.DataFrame({"Close": close}, index=dates)

    def test_late_listed_symbol_does_not_erase_the_crash_days(self, monkeypatch):
        import re

        import numpy as np
        import pandas as pd
        from investyo_mcp_server import run_stress_scenario_simulation

        monkeypatch.setattr(
            "data.robinhood_portfolio.fetch_account_snapshot",
            lambda *a, **k: self._snap(["AAA", "NEW"]),
        )

        def mock_get_bars(_self, symbol, lookback_days=5000, **kwargs):
            if symbol == "NEW":  # listed after the crash week
                dates = pd.date_range("2008-10-20", "2008-11-30", freq="B")
                return pd.DataFrame({"Close": np.linspace(50, 51, len(dates))}, index=dates)
            return self._crash_bars()

        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)
        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "Scenario: OCT_2008" in res, res
        dd = float(re.search(r"Max Drawdown: (-?\d+\.\d+)%", res).group(1))
        assert dd > 30.0, res  # five -8% days replayed (about 34%), not skipped
        assert "50.0% to 100.0% per day" in res
        assert "Partial days:" in res

    def test_a_day_under_the_minimum_coverage_fails_closed(self, monkeypatch):
        import numpy as np
        import pandas as pd
        from investyo_mcp_server import run_stress_scenario_simulation

        monkeypatch.setattr(
            "data.robinhood_portfolio.fetch_account_snapshot",
            lambda *a, **k: self._snap(["AAA", "BBB", "CCC"]),
        )

        def mock_get_bars(_self, symbol, lookback_days=5000, **kwargs):
            if symbol == "AAA":
                return self._crash_bars()
            dates = pd.date_range("2008-10-20", "2008-11-30", freq="B")  # 2/3 of the book listed late
            return pd.DataFrame({"Close": np.linspace(50, 51, len(dates))}, index=dates)

        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)
        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "Stress test failed" in res and "cover only 33.3%" in res, res

    def test_bars_spanning_too_little_of_the_window_fail_closed(self, monkeypatch):
        import numpy as np
        import pandas as pd
        from investyo_mcp_server import run_stress_scenario_simulation

        monkeypatch.setattr(
            "data.robinhood_portfolio.fetch_account_snapshot",
            lambda *a, **k: self._snap(["AAA", "BBB"]),
        )

        def mock_get_bars(_self, symbol, lookback_days=5000, **kwargs):
            dates = pd.date_range("2008-11-17", "2008-11-30", freq="B")  # the whole book, late
            return pd.DataFrame({"Close": np.linspace(50, 40, len(dates))}, index=dates)

        monkeypatch.setattr("data.historical_store.HistoricalStore.get_bars", mock_get_bars)
        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "Stress test failed" in res and "bars span only" in res, res

    def test_no_positions_degrades_honestly(self, monkeypatch):
        from investyo_mcp_server import run_stress_scenario_simulation
        from data.robinhood_portfolio import AccountSnapshot
        from datetime import datetime, timezone

        def mock_fetch(*args, allow_live_fetch=True, **kwargs):
            return AccountSnapshot(
                positions={}, buying_power=1000.0, total_equity=0.0,
                total_dividends=0.0, fetched_at=datetime.now(timezone.utc),
            )

        monkeypatch.setattr("data.robinhood_portfolio.fetch_account_snapshot", mock_fetch)
        res = run_stress_scenario_simulation("live", "OCT_2008")
        assert "No positions" in res


class TestGetFactorAttributions:
    """get_factor_attributions reads the real, persisted per-cycle
    Value_Z/Quality_Z/LowVol_Z/Size_Z/Multifactor_Composite columns from the
    DailySignals table via _db_query -- the same real-schema convention
    TestGetSignalBreakdown uses, since these z-scores are cross-sectional
    and cannot be honestly recomputed for one ticker in isolation."""

    def test_missing_db_returns_error(self, monkeypatch, tmp_path):
        from investyo_mcp_server import get_factor_attributions
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        res = get_factor_attributions("AAPL")
        assert "no recent factor score for AAPL" in res or "failed" in res

    def test_ticker_not_in_universe(self, monkeypatch, tmp_path):
        from investyo_mcp_server import get_factor_attributions
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")

        res = get_factor_attributions("zzzz")
        assert "no recent factor score for ZZZZ" in res

    def test_real_row_returns_real_values(self, monkeypatch, tmp_path):
        import sqlite3
        from investyo_mcp_server import get_factor_attributions
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")

        conn = sqlite3.connect("quant_platform.db")
        conn.execute(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Value_Z", '
            '"Quality_Z", "LowVol_Z", "Size_Z", "Multifactor_Composite") '
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("AAPL", "2026-01-01 09:30:00", 1.2, -0.4, 0.7, -1.1, 0.35),
        )
        conn.execute(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Value_Z", '
            '"Quality_Z", "LowVol_Z", "Size_Z", "Multifactor_Composite") '
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("AAPL", "2026-01-02 09:30:00", 1.5, -0.2, 0.9, -1.0, 0.42),
        )
        conn.execute(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Value_Z", '
            '"Quality_Z", "LowVol_Z", "Size_Z", "Multifactor_Composite") '
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("MSFT", "2026-01-02 09:30:00", -0.3, 1.8, 0.1, 0.6, 0.55),
        )
        conn.commit()
        conn.close()

        res_aapl = get_factor_attributions("aapl")
        # Most recent row (01-02), not the earlier 01-01 row.
        assert "Value Z-Score: 1.5" in res_aapl
        assert "Quality Z-Score: -0.2" in res_aapl
        assert "LowVol Z-Score: 0.9" in res_aapl
        assert "Size Z-Score: -1.0" in res_aapl
        assert "Multifactor Composite: 0.42" in res_aapl

        res_msft = get_factor_attributions("msft")
        assert "Value Z-Score: -0.3" in res_msft
        assert "Multifactor Composite: 0.55" in res_msft

        # Two different tickers must produce different output -- proves
        # this is a real per-symbol DB read, not a hardcoded stub.
        assert res_aapl != res_msft

    def test_reads_the_latest_cycles_snapshot(self, monkeypatch, tmp_path):
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)  # no database at all
        _write_snapshot(tmp_path, [{
            "symbol": "AAPL", "value_z": 1.5, "quality_z": -0.2, "lowvol_z": None, "size_z": -1.0,
            "multifactor_composite": 0.42,
        }], timestamp="2026-12-01T15:00:00+00:00")

        res = srv.get_factor_attributions("aapl")

        assert "2026-12-01T15:00:00+00:00" in res
        assert "Value Z-Score: 1.5" in res
        assert "LowVol Z-Score: N/A" in res
        assert "Multifactor Composite: 0.42" in res

    def test_symbol_the_cycle_did_not_score_is_not_scored(self, monkeypatch, tmp_path):
        import database_setup

        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        database_setup.initialize_database("quant_platform.db")
        _write_snapshot(tmp_path, [{"symbol": "AAPL", "value_z": None, "multifactor_composite": None}])
        assert "no recent factor score for AAPL" in srv.get_factor_attributions("AAPL")


class TestGetOrderExecutionHistory:
    """transactions_store.TransactionsStore.open_trades_df/closed_trades_df
    are plain METHODS, not properties -- the tool previously read them as
    bare attributes (``store.closed_trades_df`` with no call parens), which
    handed pd.concat a pair of bound-method objects instead of DataFrames
    and always raised (caught by the tool's own except, so every real call
    silently degraded to "failed to get execution history: ..."). These
    tests build a REAL TransactionsStore against a throwaway sqlite file
    (matching TestGetSignalBreakdown's real-schema convention) rather than
    monkeypatching the store's shape, so a regression back to attribute
    access would fail loudly here instead of being masked by a mock."""

    def _isolate_transactions_db(self, monkeypatch, tmp_path):
        # TransactionsStore() (no args, exactly how the tool constructs it)
        # resolves its sqlite file via db_config.resolve_database_url(),
        # which is anchored to db_config.py's OWN directory -- NOT the
        # process cwd -- so monkeypatch.chdir(tmp_path) alone does not
        # isolate it (unlike _db_query's DailySignals access, which IS
        # cwd-relative; see _db_query's own docstring). Route it to a
        # throwaway file via settings.DATABASE_URL instead, matching
        # db_config.resolve_database_url's own precedence.
        from settings import settings
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'tx_test.db'}")

    def test_empty_history_is_honest_not_fabricated(self, monkeypatch, tmp_path):
        self._isolate_transactions_db(monkeypatch, tmp_path)
        from investyo_mcp_server import get_order_execution_history

        result = get_order_execution_history()
        assert "no execution history recorded yet" in result
        # Must never fabricate a slippage figure for an empty book.
        assert "bps" not in result.lower()

    def test_populated_history_reports_real_fills_no_fabricated_slippage(self, monkeypatch, tmp_path):
        self._isolate_transactions_db(monkeypatch, tmp_path)
        from datetime import datetime, timezone
        from transactions_store import TransactionsStore
        from investyo_mcp_server import get_order_execution_history

        store = TransactionsStore()
        closed_id = store.record_trade(
            symbol="AAPL", side="long", entry_ts=datetime(2026, 1, 1, tzinfo=timezone.utc),
            entry_price=100.0, shares=10.0,
        )
        store.close_trade(closed_id, datetime(2026, 1, 2, tzinfo=timezone.utc), 110.0)
        store.record_trade(
            symbol="MSFT", side="long", entry_ts=datetime(2026, 1, 3, tzinfo=timezone.utc),
            entry_price=300.0, shares=5.0,
        )

        result = get_order_execution_history(limit=10)

        assert "showing 2 of 2" in result
        assert "[CLOSED] AAPL LONG 10.0 sh" in result
        assert "entry $100.00" in result and "exit $110.00" in result
        assert "realized P&L $+100.00" in result
        assert "[OPEN] MSFT LONG 5.0 sh @ $300.00" in result
        # No fabricated per-trade or average slippage -- the schema has no
        # comparison basis for it.
        assert "bps" not in result.lower()
        assert "slippage figure is reported" in result

    def test_respects_limit(self, monkeypatch, tmp_path):
        self._isolate_transactions_db(monkeypatch, tmp_path)
        from datetime import datetime, timezone
        from transactions_store import TransactionsStore
        from investyo_mcp_server import get_order_execution_history

        store = TransactionsStore()
        for i, sym in enumerate(["AAPL", "MSFT", "TSLA"]):
            store.record_trade(
                symbol=sym, side="long",
                entry_ts=datetime(2026, 1, 1 + i, tzinfo=timezone.utc),
                entry_price=100.0, shares=1.0,
            )

        result = get_order_execution_history(limit=1)
        assert "showing 1 of 3" in result
        # Most recent (TSLA, latest entry_ts) should be the one shown.
        assert "TSLA" in result
        assert "AAPL" not in result


class TestGetModelDriftReport:
    """forecast_skill_by_symbol_summary requires a `snapshot` positional
    arg -- the tool previously called it with zero arguments, which always
    raised TypeError (caught by the tool's except, degrading to a generic
    failure message on every call, never real drift data)."""

    def test_missing_snapshot_is_honest_not_fabricated(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
        from investyo_mcp_server import get_model_drift_report

        result = get_model_drift_report()
        assert "no drift data yet" in result
        # Must never fabricate a decay percentage.
        assert "%" not in result

    def test_populated_report_reflects_real_summary(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
        (tmp_path / "output").mkdir(exist_ok=True)
        (tmp_path / "output" / "state_snapshot.json").write_text(
            json.dumps({"signals": [{"symbol": "AAPL"}]}), encoding="utf-8"
        )

        captured = {}

        def fake_summary(snapshot, horizon_days=30, window_days=None, min_obs=None):
            captured["snapshot"] = snapshot
            captured["horizon_days"] = horizon_days
            return {
                "horizon_days": horizon_days,
                "rows": [
                    {"symbol": "AAPL", "pending": 2, "completed": 8,
                     "skill_weights": {"cnn_lstm": 0.65}}
                ],
                "reason": None,
            }

        monkeypatch.setattr(
            "pilots.observability.forecast_skill_by_symbol_summary", fake_summary
        )
        from investyo_mcp_server import get_model_drift_report

        result = get_model_drift_report()

        # The snapshot actually loaded from disk was threaded through.
        assert captured["snapshot"]["signals"][0]["symbol"] == "AAPL"
        assert '"symbol": "AAPL"' in result
        assert '"cnn_lstm": 0.65' in result


def _fresh_ts(days_ago: float = 0.0) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


class TestValidateOrderCompliance:
    """The old test suite mocked execution.risk_gate.PreTradeRiskGate.run_all
    directly, which only proved the tool relayed whatever run_all returned
    -- it never exercised the tool's own (unpopulated) RiskContext(), which
    passes EVERY check conservatively regardless of ticker/side/size
    (execution/risk_gate.py's own documented "Unknown / missing context
    fields (None) cause the associated check to pass conservatively"
    contract) and therefore always returned PASSED in real usage. These
    tests build a real DailySignals row (matching TestGetSignalBreakdown's
    real-schema convention) so a genuinely-passing and a genuinely-failing
    case are driven by actual data, not a mocked risk-gate verdict."""

    def _insert_signal_row(self, symbol, kelly, sizing_capped, binding_constraint, ts=None):
        # "VRP"/"True_IVR" left COLUMN_SCHEMA (and so DailySignals) in step 4f.
        conn = sqlite3.connect("quant_platform.db")
        conn.execute(
            'INSERT INTO DailySignals ("Symbol", timestamp, "Kelly Target", '
            '"Sizing_Was_Capped", "Sizing_Binding_Constraint") '
            "VALUES (?, ?, ?, ?, ?)",
            (symbol, ts or _fresh_ts(), kelly, sizing_capped, binding_constraint),
        )
        conn.commit()
        conn.close()

    def test_never_returns_blanket_passed_with_no_data(self, monkeypatch, tmp_path):
        """No DailySignals row at all -- must be UNAVAILABLE, never PASSED."""
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("NOSIGNAL", "buy", 10.0)
        assert "UNAVAILABLE" in result
        assert "PASSED" not in result
        assert "no DailySignals row found" in result

    def test_genuinely_passing_case(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")
        self._insert_signal_row("GOOD", kelly=0.10, sizing_capped="No",
                                 binding_constraint="")
        (tmp_path / "output").mkdir(exist_ok=True)
        (tmp_path / "output" / "state_snapshot.json").write_text(
            json.dumps({"vix": 14.0, "market_regime": "RISK ON"}), encoding="utf-8"
        )
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("GOOD", "buy", 10.0)
        assert "Overall verdict: INCOMPLETE" in result  # the size itself is not checked
        assert "kelly_sizing_cap**: PASS" in result
        # The options VRP regime gate was removed with the options desk.
        assert "vrp_premium_selling_regime" not in result

    def test_genuinely_failing_case_is_different_from_passing(self, monkeypatch, tmp_path):
        from settings import settings
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "output")
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")
        # Kelly Target well beyond settings.KELLY_CAP (0.20), and the
        # per-symbol VRP gate columns fail their thresholds too.
        self._insert_signal_row("BAD", kelly=0.35, sizing_capped="Yes",
                                 binding_constraint="kelly_cap")
        (tmp_path / "output").mkdir(exist_ok=True)
        (tmp_path / "output" / "state_snapshot.json").write_text(
            json.dumps({"vix": 14.0, "market_regime": "RISK ON"}), encoding="utf-8"
        )
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("BAD", "buy", 10.0)
        assert "Overall verdict: FAILED" in result
        assert "kelly_sizing_cap**: FAIL" in result
        assert "exceeds KELLY_CAP" in result
        assert "vrp_premium_selling_regime" not in result

    def _setup(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")

    def _snapshot_verdict(self, monkeypatch, tmp_path, kelly, side="buy", size=10.0, timestamp=None):
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)  # no database at all
        _write_snapshot(tmp_path, [{"symbol": "NVDA", "kelly_target": kelly}], timestamp)
        return srv.validate_order_compliance("nvda", side, size)

    def test_reads_the_latest_cycles_snapshot(self, monkeypatch, tmp_path):
        """DailySignals has no writer, so the Kelly check was always UNAVAILABLE."""
        ok = self._snapshot_verdict(monkeypatch, tmp_path, 0.05)
        assert "kelly_sizing_cap**: PASS" in ok and "Sizing_Was_Capped" not in ok
        assert "Overall verdict: FAILED" in self._snapshot_verdict(monkeypatch, tmp_path, 0.35)
        assert "Overall verdict: UNAVAILABLE" in self._snapshot_verdict(monkeypatch, tmp_path, None)
        old = self._snapshot_verdict(monkeypatch, tmp_path, 0.05, timestamp="2026-01-01T00:00:00+00:00")
        assert "Overall verdict: UNAVAILABLE" in old and "days old" in old

    @pytest.mark.parametrize("side", ["buy", "sell"])
    def test_a_huge_size_is_never_called_passed(self, monkeypatch, tmp_path, side):
        result = self._snapshot_verdict(monkeypatch, tmp_path, 0.05, side, 1_000_000)
        assert "PASSED" not in result
        assert "order_size**: UNAVAILABLE -- 1,000,000 shares not compared" in result

    def test_a_buy_the_pipeline_sizes_at_zero_says_so(self, monkeypatch, tmp_path):
        assert "own target for it is no position" in self._snapshot_verdict(monkeypatch, tmp_path, 0.0)

    def test_unrecognized_side_fails_not_passes(self, monkeypatch, tmp_path):
        """f0349: a typo'd side used to skip the Kelly cap and PASS."""
        self._setup(monkeypatch, tmp_path)
        self._insert_signal_row("TYPO", kelly=0.35, sizing_capped="Yes",
                                 binding_constraint="kelly_cap")
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("TYPO", "buyy", 10.0)
        assert "Overall verdict: FAILED" in result
        assert "order_side**: FAIL" in result

    @pytest.mark.parametrize("size", [0.0, -5.0, float("nan"), float("inf")])
    def test_invalid_size_fails(self, monkeypatch, tmp_path, size):
        self._setup(monkeypatch, tmp_path)
        self._insert_signal_row("SZ", kelly=0.05, sizing_capped="No",
                                 binding_constraint="")
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("SZ", "buy", size)
        assert "Overall verdict: FAILED" in result
        assert "order_size**: FAIL" in result

    def test_stale_signal_row_is_unavailable_not_passed(self, monkeypatch, tmp_path):
        self._setup(monkeypatch, tmp_path)
        self._insert_signal_row("OLD", kelly=0.05, sizing_capped="No",
                                 binding_constraint="", ts=_fresh_ts(days_ago=30))
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("OLD", "buy", 10.0)
        assert "Overall verdict: UNAVAILABLE" in result
        assert "days old" in result

    def test_sell_side_skips_kelly_cap_check(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")
        self._insert_signal_row("SELLME", kelly=0.35, sizing_capped="Yes",
                                 binding_constraint="kelly_cap")
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("SELLME", "sell", 10.0)
        assert "kelly_sizing_cap**: PASS" in result
        assert "not applicable" not in result  # uses the real "only applies to..." wording
        assert "SELL order" in result

    def test_kelly_check_runs_with_vrp_signal_module_unimportable(self, monkeypatch, tmp_path):
        """The Kelly-cap check must not depend on any options module: with
        signals.vrp_premium_selling blocked, the tool still evaluates the
        cap and returns a real verdict, never a blanket "unavailable"."""
        import sys

        monkeypatch.setitem(sys.modules, "signals.vrp_premium_selling", None)
        monkeypatch.chdir(tmp_path)
        _route_default_db_to_tmp_path(monkeypatch, tmp_path)
        import database_setup
        database_setup.initialize_database("quant_platform.db")
        self._insert_signal_row("PARTIAL", kelly=0.05, sizing_capped="No",
                                 binding_constraint="")
        from investyo_mcp_server import validate_order_compliance

        result = validate_order_compliance("PARTIAL", "buy", 10.0)
        assert "Overall verdict: INCOMPLETE" in result  # the size itself is not checked
        assert "kelly_sizing_cap**: PASS" in result
        assert "vrp_premium_selling_regime" not in result
        assert "compliance check unavailable" not in result
