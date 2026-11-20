"""
tests/test_robinhood_client.py
================================
Unit tests for ``data/robinhood_client.py`` — the worker-only login and
the Task 1.4 watchlist-discovery helpers (``discover_watchlists``,
``_file_tickers``, ...) that ``data/portfolio_sync.py`` uses. This module had no
owning test file at all before this suite (flagged in the original
test-coverage audit and carried forward into Phase 5); it was previously
exercised only indirectly through ``tests/test_portfolio_sync.py``'s
higher-level fakes, which never call into the real ``RobinhoodClient``
class or its module-level discovery helpers.

All network I/O is monkeypatched at the ``r`` (``robin_stocks.robinhood``)
module alias ``data.robinhood_client`` imports — no real Robinhood/network
call is ever made.

Coverage
--------
* ``RobinhoodClient.login``: missing credentials short-circuits without
  calling ``r.login``; a successful login sets ``is_authenticated``; a
  response without ``access_token`` is treated as a failed login; an
  exception from ``r.login`` is caught and degrades to ``False``.
* ``RobinhoodClient.list_watchlist_names``: unauthenticated short-circuits
  to ``[]``; both the ``{"results": [...]}`` and bare-list response shapes
  are accepted; non-dict entries and entries without a name are skipped;
  an ``r.get_all_watchlists`` exception degrades to ``[]``.
* ``_suppress_rs_output``: redirects ``robin_stocks``' internal output
  sink for the duration of the block and restores the prior sink
  afterward, even when the block raises; degrades to a harmless
  standalone ``StringIO`` when the ``robin_stocks.robinhood.helper``
  import failed at module load (``_rs_helper is None``).
* ``_sanitize_tickers``: uppercases, strips, dedupes, sorts; drops
  non-string entries and comment-prefixed (``#...``) entries.
* ``_watchlist_tickers``: accepts ``list[{"symbol": ...}]``, a bare list
  of strings, and a ``{"results": [...]}`` wrapper; a per-list exception
  degrades to ``[]`` (dead-letter, never propagates).
* ``discover_watchlists``: unauthenticated short-circuits to ``{}``;
  aggregates ``{name: [tickers]}`` across every watchlist name; a single
  bad watchlist doesn't drop the others (per-list isolation, since
  ``_watchlist_tickers`` degrades that watchlist to ``[]`` individually).
* ``_file_tickers``: missing file returns ``[]``; comment lines and blank
  lines are dropped; a read exception (e.g. permissions) degrades to
  ``[]``.
* ``_watchlist_files_from_env``: parses the colon-separated
  ``SYNC_WATCHLIST_FILES`` env var; empty/unset env returns ``[]``.
* The removed holdings path stays removed: ``RobinhoodClient.fetch_positions``
  and ``discover_universe`` (no production caller; they turned an unknown
  average cost or a failed dividends read into 0.0) must not come back.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock

import pytest

import data.robinhood_client as robinhood_client
from data.robinhood_client import (
    RobinhoodClient,
    _file_tickers,
    _sanitize_tickers,
    _suppress_rs_output,
    _watchlist_files_from_env,
    _watchlist_tickers,
    discover_watchlists,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _make_client(monkeypatch, *, authenticated: bool = True) -> RobinhoodClient:
    """Build a RobinhoodClient without touching real settings/.env, with
    ``is_authenticated`` pre-set so tests can skip the login flow."""
    monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_USERNAME", "user@example.com")
    monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_PASSWORD", "hunter2")
    client = RobinhoodClient()
    client.is_authenticated = authenticated
    return client


class _FakeRHelper:
    """Minimal stand-in for ``robin_stocks.robinhood.helper`` exposing only
    the ``get_output``/``set_output`` pair ``_suppress_rs_output`` uses."""

    def __init__(self) -> None:
        self._sink = "SENTINEL_DEFAULT_SINK"

    def get_output(self):
        return self._sink

    def set_output(self, sink) -> None:
        self._sink = sink


# ---------------------------------------------------------------------------
# RobinhoodClient.login
# ---------------------------------------------------------------------------


class TestLogin:
    """login() now refuses outside the isolated device-approval login worker
    (RH_LOGIN_WORKER=1) -- see data/robinhood_login_worker.py. Every test of
    the underlying credential/response-handling logic below sets that marker
    so it actually exercises that logic rather than accidentally passing
    because the guard alone already returns False for an unrelated reason;
    the guard itself gets its own dedicated test."""

    def test_refuses_outside_isolated_worker(self, monkeypatch):
        """The guard itself: even with good credentials and a login call that
        WOULD succeed, login() refuses unless RH_LOGIN_WORKER=1 is set --
        calling r.login() directly outside the isolated worker risks hanging
        forever on robin_stocks' own no-timeout device-approval prompt loop."""
        monkeypatch.delenv("RH_LOGIN_WORKER", raising=False)
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_USERNAME", "u@example.com")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_PASSWORD", "pw")
        called = []
        monkeypatch.setattr(
            robinhood_client.r,
            "login",
            lambda u, p: called.append(1) or {"access_token": "tok123"},
        )

        client = RobinhoodClient()
        ok = client.login()

        assert ok is False
        assert client.is_authenticated is False
        assert called == []

    def test_missing_credentials_short_circuits(self, monkeypatch):
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_USERNAME", None)
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_PASSWORD", None)
        called = []
        monkeypatch.setattr(robinhood_client.r, "login", lambda *a, **k: called.append(1))

        client = RobinhoodClient()
        ok = client.login()

        assert ok is False
        assert client.is_authenticated is False
        assert called == []

    def test_successful_login_sets_authenticated(self, monkeypatch):
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_USERNAME", "u@example.com")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_PASSWORD", "pw")
        monkeypatch.setattr(
            robinhood_client.r, "login", lambda u, p: {"access_token": "tok123"}
        )

        client = RobinhoodClient()
        ok = client.login()

        assert ok is True
        assert client.is_authenticated is True

    def test_response_without_access_token_is_a_failed_login(self, monkeypatch):
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_USERNAME", "u@example.com")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_PASSWORD", "pw")
        monkeypatch.setattr(robinhood_client.r, "login", lambda u, p: {"detail": "mfa_required"})

        client = RobinhoodClient()
        ok = client.login()

        assert ok is False
        assert client.is_authenticated is False

    def test_login_exception_degrades_to_false(self, monkeypatch):
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_USERNAME", "u@example.com")
        monkeypatch.setattr(robinhood_client.settings, "ROBINHOOD_PASSWORD", "pw")

        def _raise(u, p):
            raise ConnectionError("network down")

        monkeypatch.setattr(robinhood_client.r, "login", _raise)

        client = RobinhoodClient()
        ok = client.login()

        assert ok is False
        assert client.is_authenticated is False


# ---------------------------------------------------------------------------
# RobinhoodClient.list_watchlist_names
# ---------------------------------------------------------------------------


class TestListWatchlistNames:
    def test_unauthenticated_short_circuits_to_empty(self, monkeypatch):
        client = _make_client(monkeypatch, authenticated=False)
        assert client.list_watchlist_names() == []

    def test_results_wrapper_shape(self, monkeypatch):
        client = _make_client(monkeypatch)
        monkeypatch.setattr(
            robinhood_client.r,
            "get_all_watchlists",
            lambda: {"results": [{"display_name": "Tech"}, {"name": "Dividends"}]},
        )

        assert client.list_watchlist_names() == ["Tech", "Dividends"]

    def test_bare_list_shape(self, monkeypatch):
        client = _make_client(monkeypatch)
        monkeypatch.setattr(
            robinhood_client.r,
            "get_all_watchlists",
            lambda: [{"display_name": "Solo List"}],
        )

        assert client.list_watchlist_names() == ["Solo List"]

    def test_non_dict_and_unnamed_entries_are_skipped(self, monkeypatch):
        client = _make_client(monkeypatch)
        monkeypatch.setattr(
            robinhood_client.r,
            "get_all_watchlists",
            lambda: {"results": ["not-a-dict", {}, {"display_name": "Kept"}]},
        )

        assert client.list_watchlist_names() == ["Kept"]

    def test_unexpected_shape_returns_empty(self, monkeypatch):
        client = _make_client(monkeypatch)
        monkeypatch.setattr(robinhood_client.r, "get_all_watchlists", lambda: {"results": "not-a-list"})

        assert client.list_watchlist_names() == []

    def test_exception_degrades_to_empty(self, monkeypatch):
        client = _make_client(monkeypatch)

        def _raise():
            raise RuntimeError("API down")

        monkeypatch.setattr(robinhood_client.r, "get_all_watchlists", _raise)

        assert client.list_watchlist_names() == []


# ---------------------------------------------------------------------------
# _suppress_rs_output
# ---------------------------------------------------------------------------


class TestSuppressRsOutput:
    def test_redirects_and_restores_output_sink(self, monkeypatch):
        fake_helper = _FakeRHelper()
        monkeypatch.setattr(robinhood_client, "_rs_helper", fake_helper)

        with _suppress_rs_output() as buf:
            print("captured noise", file=fake_helper.get_output())
            assert fake_helper.get_output() is buf

        assert fake_helper.get_output() == "SENTINEL_DEFAULT_SINK"
        assert "captured noise" in buf.getvalue()

    def test_restores_sink_even_when_block_raises(self, monkeypatch):
        fake_helper = _FakeRHelper()
        monkeypatch.setattr(robinhood_client, "_rs_helper", fake_helper)

        with pytest.raises(ValueError):
            with _suppress_rs_output():
                raise ValueError("boom")

        assert fake_helper.get_output() == "SENTINEL_DEFAULT_SINK"

    def test_none_helper_yields_harmless_stringio(self, monkeypatch):
        monkeypatch.setattr(robinhood_client, "_rs_helper", None)

        with _suppress_rs_output() as buf:
            buf.write("fine, goes nowhere")

        # No exception, and nothing external was touched.
        assert buf.getvalue() == "fine, goes nowhere"


# ---------------------------------------------------------------------------
# _sanitize_tickers
# ---------------------------------------------------------------------------


class TestSanitizeTickers:
    def test_uppercases_strips_dedupes_sorts(self):
        assert _sanitize_tickers([" aapl ", "MSFT", "aapl"]) == ["AAPL", "MSFT"]

    def test_non_string_entries_dropped(self):
        assert _sanitize_tickers(["AAPL", 123, None, {"x": 1}]) == ["AAPL"]

    def test_comment_prefixed_entries_dropped(self):
        assert _sanitize_tickers(["AAPL", "# a comment", ""]) == ["AAPL"]


# ---------------------------------------------------------------------------
# _watchlist_tickers
# ---------------------------------------------------------------------------


class TestWatchlistTickers:
    def test_list_of_dicts_with_symbol_key(self, monkeypatch):
        monkeypatch.setattr(
            robinhood_client.r,
            "get_watchlist_by_name",
            lambda name: [{"symbol": "aapl"}, {"symbol": "msft"}],
        )
        assert _watchlist_tickers("Tech") == ["AAPL", "MSFT"]

    def test_bare_list_of_strings(self, monkeypatch):
        monkeypatch.setattr(
            robinhood_client.r, "get_watchlist_by_name", lambda name: ["aapl", "msft"]
        )
        assert _watchlist_tickers("Tech") == ["AAPL", "MSFT"]

    def test_results_wrapper_shape(self, monkeypatch):
        monkeypatch.setattr(
            robinhood_client.r,
            "get_watchlist_by_name",
            lambda name: {"results": [{"symbol": "aapl"}]},
        )
        assert _watchlist_tickers("Tech") == ["AAPL"]

    def test_exception_degrades_to_empty(self, monkeypatch):
        def _raise(name):
            raise RuntimeError("400 for system list")

        monkeypatch.setattr(robinhood_client.r, "get_watchlist_by_name", _raise)

        assert _watchlist_tickers("100 Most Popular") == []

    def test_unexpected_shape_returns_empty(self, monkeypatch):
        monkeypatch.setattr(robinhood_client.r, "get_watchlist_by_name", lambda name: 42)
        assert _watchlist_tickers("Weird") == []


# ---------------------------------------------------------------------------
# discover_watchlists
# ---------------------------------------------------------------------------


class TestDiscoverWatchlists:
    def test_unauthenticated_short_circuits_to_empty(self, monkeypatch):
        client = _make_client(monkeypatch, authenticated=False)
        assert discover_watchlists(client) == {}

    def test_aggregates_across_all_watchlists(self, monkeypatch):
        client = _make_client(monkeypatch)
        monkeypatch.setattr(
            robinhood_client.r,
            "get_all_watchlists",
            lambda: {"results": [{"display_name": "Tech"}, {"display_name": "Dividends"}]},
        )

        def _by_name(name):
            return {
                "Tech": [{"symbol": "AAPL"}],
                "Dividends": [{"symbol": "KO"}, {"symbol": "PG"}],
            }[name]

        monkeypatch.setattr(robinhood_client.r, "get_watchlist_by_name", _by_name)

        assert discover_watchlists(client) == {
            "Tech": ["AAPL"],
            "Dividends": ["KO", "PG"],
        }

    def test_one_bad_watchlist_does_not_drop_the_others(self, monkeypatch):
        client = _make_client(monkeypatch)
        monkeypatch.setattr(
            robinhood_client.r,
            "get_all_watchlists",
            lambda: {"results": [{"display_name": "Good"}, {"display_name": "100 Most Popular"}]},
        )

        def _by_name(name):
            if name == "100 Most Popular":
                raise RuntimeError("400 Bad Request")
            return [{"symbol": "AAPL"}]

        monkeypatch.setattr(robinhood_client.r, "get_watchlist_by_name", _by_name)

        result = discover_watchlists(client)

        assert result["Good"] == ["AAPL"]
        assert result["100 Most Popular"] == []


# ---------------------------------------------------------------------------
# _file_tickers / _watchlist_files_from_env
# ---------------------------------------------------------------------------


class TestFileTickers:
    def test_missing_file_returns_empty(self, tmp_path):
        assert _file_tickers(tmp_path / "does_not_exist.txt") == []

    def test_reads_and_sanitizes_lines(self, tmp_path):
        f = tmp_path / "watchlist.txt"
        f.write_text("aapl\n# a comment\n\nmsft\n", encoding="utf-8")

        assert _file_tickers(f) == ["AAPL", "MSFT"]

    def test_read_exception_degrades_to_empty(self, monkeypatch, tmp_path):
        f = tmp_path / "watchlist.txt"
        f.write_text("aapl\n", encoding="utf-8")

        def _raise(*a, **k):
            raise OSError("permission denied")

        monkeypatch.setattr(Path, "read_text", _raise)

        assert _file_tickers(f) == []


class TestWatchlistFilesFromEnv:
    """_watchlist_files_from_env() reads settings.SYNC_WATCHLIST_FILES via the
    `settings` singleton, not os.environ (fixed 2026-08) -- pydantic-settings
    loads .env into Settings only, never into the real process environment."""

    def test_unset_env_returns_empty(self, monkeypatch):
        monkeypatch.setattr(robinhood_client.settings, "SYNC_WATCHLIST_FILES", None)
        assert _watchlist_files_from_env() == []

    def test_parses_colon_separated_paths(self, monkeypatch):
        monkeypatch.setattr(
            robinhood_client.settings, "SYNC_WATCHLIST_FILES", "/a/b.txt: /c/d.txt :"
        )
        paths = _watchlist_files_from_env()
        assert [str(p) for p in paths] == ["/a/b.txt", "/c/d.txt"]


# ---------------------------------------------------------------------------
# Removed holdings path
# ---------------------------------------------------------------------------


class TestRemovedHoldingsPath:
    """``fetch_positions`` read ``float(average_buy_price or 0.0)`` and
    ``r.get_dividends() or []``, so an unknown cost or a failed dividends read
    became 0.0. Holdings come from
    ``data.robinhood_portfolio.fetch_account_snapshot`` (unknown is ``None``)."""

    def test_fetch_positions_is_gone(self):
        assert not hasattr(RobinhoodClient, "fetch_positions")

    def test_discover_universe_is_gone(self):
        assert not hasattr(robinhood_client, "discover_universe")

    def test_module_never_calls_get_dividends_or_build_holdings(self):
        src = Path(robinhood_client.__file__).read_text(encoding="utf-8")
        assert "get_dividends" not in src
        assert "build_holdings" not in src
