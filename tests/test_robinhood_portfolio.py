# =============================================================================
# TESTS: data/robinhood_portfolio.py
# File: tests/test_robinhood_portfolio.py
#
# All tests are fully offline — no Robinhood network calls are made.
# robin_stocks functions and _login_with() are monkeypatched. Robinhood login
# is device-approval push (the operator taps "approve" in the Robinhood app),
# not TOTP/SMS — there is no mfa_code path any more (see
# data/robinhood_portfolio.py's _login_with() docstring).
#
# Coverage:
#   PortfolioPosition   — round-trip serialisation, frozen immutability
#   AccountSnapshot     — round-trip JSON, age_hours, is_stale, UTC tz-aware,
#                         no secrets in serialised payload
#   Cache I/O           — write-then-read, missing file → None, corrupt → None
#   fetch_account_snapshot
#                       — cache hit (no live call), cache miss (live + write),
#                         force=True bypasses fresh cache, live fail + stale
#                         cache → stale snapshot, live fail + no cache → raises
#   Dividend logic      — paid + reinvested counted; pending excluded;
#                         UUID correlation via instrument URL
#   Unrealized P/L math — computed correctly from holdings data
#   Per-symbol isolation— one bad position does not abort the rest
#   Safety audit        — module must not reference any order/execution fn
# =============================================================================

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Stub env vars BEFORE importing the module under test.
# (The module reads credentials via the `settings` singleton, not os.environ,
# at function-call time inside _login_with()/_fetch_live_snapshot() -- not at
# import time. These os.environ.setdefault calls are a defensive belt-and-
# suspenders for whatever real .env this test session's settings.Settings()
# singleton was constructed against; individual tests below patch
# data.robinhood_portfolio._settings.RH_X directly, which is what actually
# controls the login path's behavior.)
# ---------------------------------------------------------------------------
os.environ.setdefault("RH_USERNAME", "test@example.com")
os.environ.setdefault("RH_PASSWORD", "testpassword123")

import data.robinhood_portfolio as robinhood_portfolio  # noqa: E402
from data.robinhood_portfolio import (  # noqa: E402
    AccountSnapshot,
    PortfolioPosition,
    RobinhoodApprovalRequired,
    _fetch_live_snapshot,
    _login_with,
    _read_cache,
    _write_cache,
    account_snapshot_to_robinhood_positions,
    fetch_account_snapshot,
)
from dto_models import RobinhoodPositionDTO  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _make_position(
    symbol: str = "AAPL",
    quantity: float = 10.0,
    average_cost: float = 150.0,
    current_price: float = 180.0,
    dividends_received: float = 5.0,
) -> PortfolioPosition:
    market_value = quantity * current_price
    cost_basis = quantity * average_cost
    unrealized_pl = market_value - cost_basis
    unrealized_pl_pct = unrealized_pl / cost_basis * 100.0
    return PortfolioPosition(
        symbol=symbol,
        quantity=quantity,
        average_cost=average_cost,
        current_price=current_price,
        market_value=market_value,
        unrealized_pl=unrealized_pl,
        unrealized_pl_pct=unrealized_pl_pct,
        dividends_received=dividends_received,
        name=f"{symbol} Inc.",
    )


def _make_snapshot(age_hours: float = 0.0) -> AccountSnapshot:
    """Return a synthetic AccountSnapshot with the given age."""
    fetched = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    pos = _make_position()
    return AccountSnapshot(
        positions={"AAPL": pos},
        buying_power=500.0,
        total_equity=2300.0,
        total_dividends=5.0,
        fetched_at=fetched,
    )


# ---------------------------------------------------------------------------
# PortfolioPosition
# ---------------------------------------------------------------------------

class TestPortfolioPosition:
    def test_round_trip_serialisation(self) -> None:
        pos = _make_position(symbol="MSFT", quantity=5.0, average_cost=300.0,
                             current_price=420.0, dividends_received=12.50)
        restored = PortfolioPosition.from_dict(pos.to_dict())
        assert restored == pos

    def test_to_dict_all_fields_present(self) -> None:
        pos = _make_position()
        d = pos.to_dict()
        for field in (
            "symbol", "quantity", "average_cost", "current_price",
            "market_value", "unrealized_pl", "unrealized_pl_pct",
            "dividends_received", "name",
        ):
            assert field in d, f"Missing field '{field}' in to_dict() output"

    def test_frozen_raises_on_mutation(self) -> None:
        pos = _make_position()
        with pytest.raises((AttributeError, TypeError)):
            pos.quantity = 99.0  # type: ignore[misc]

    def test_from_dict_coerces_strings_to_float(self) -> None:
        d = {
            "symbol": "JNJ",
            "quantity": "3",
            "average_cost": "120.5",
            "current_price": "155.0",
            "market_value": "465.0",
            "unrealized_pl": "103.5",
            "unrealized_pl_pct": "28.71",
            "dividends_received": "4.25",
            "name": "Johnson & Johnson",
        }
        pos = PortfolioPosition.from_dict(d)
        assert pos.quantity == pytest.approx(3.0)
        assert pos.average_cost == pytest.approx(120.5)


# ---------------------------------------------------------------------------
# AccountSnapshot
# ---------------------------------------------------------------------------

class TestAccountSnapshot:
    def test_round_trip_json(self) -> None:
        snap = _make_snapshot(age_hours=1.0)
        blob = json.dumps(snap.to_dict())
        restored = AccountSnapshot.from_dict(json.loads(blob))
        assert restored.buying_power == pytest.approx(snap.buying_power)
        assert restored.total_equity == pytest.approx(snap.total_equity)
        assert "AAPL" in restored.positions
        assert restored.positions["AAPL"].symbol == "AAPL"

    def test_fetched_at_is_utc(self) -> None:
        snap = _make_snapshot()
        assert snap.fetched_at.tzinfo is not None
        assert snap.fetched_at.tzinfo == timezone.utc

    def test_age_hours_fresh(self) -> None:
        snap = _make_snapshot(age_hours=0.0)
        assert snap.age_hours() < 0.1  # within 6 seconds of "now"

    def test_age_hours_five_hours(self) -> None:
        snap = _make_snapshot(age_hours=5.0)
        assert 4.9 < snap.age_hours() < 5.1

    def test_is_stale_returns_false_for_fresh(self) -> None:
        snap = _make_snapshot(age_hours=1.0)
        assert not snap.is_stale(max_age_hours=20.0)

    def test_is_stale_returns_true_for_old(self) -> None:
        snap = _make_snapshot(age_hours=21.0)
        assert snap.is_stale(max_age_hours=20.0)

    def test_no_secrets_in_serialised_dict(self) -> None:
        snap = _make_snapshot()
        blob = json.dumps(snap.to_dict()).lower()
        for forbidden in ("password", "mfa_secret", "access_token", "rh_password"):
            assert forbidden not in blob, (
                f"Secret key '{forbidden}' found in serialised snapshot"
            )

    def test_fetched_at_preserved_across_json_round_trip(self) -> None:
        snap = _make_snapshot(age_hours=3.5)
        restored = AccountSnapshot.from_dict(json.loads(json.dumps(snap.to_dict())))
        # timezone-aware datetime must survive the round-trip
        diff = abs((restored.fetched_at - snap.fetched_at).total_seconds())
        assert diff < 1.0, "fetched_at changed by more than 1s across JSON round-trip"


# ---------------------------------------------------------------------------
# Cache I/O
# ---------------------------------------------------------------------------

class TestCache:
    def test_write_then_read_roundtrip(self, tmp_path, monkeypatch) -> None:
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        snap = _make_snapshot()
        _write_cache(snap)
        assert cache_file.exists()
        loaded = _read_cache()
        assert loaded is not None
        assert loaded.buying_power == pytest.approx(snap.buying_power)
        assert loaded.total_equity == pytest.approx(snap.total_equity)

    def test_read_missing_returns_none(self, tmp_path, monkeypatch) -> None:
        cache_file = tmp_path / "nonexistent_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        assert _read_cache() is None

    def test_read_corrupt_json_returns_none(self, tmp_path, monkeypatch) -> None:
        cache_file = tmp_path / "corrupt.json"
        cache_file.write_text("this is not valid json {{{{")
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        assert _read_cache() is None

    def test_cache_dir_created_when_absent(self, tmp_path, monkeypatch) -> None:
        cache_file = tmp_path / "new_subdir" / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        _write_cache(_make_snapshot())
        assert cache_file.exists()

    def test_write_is_atomic_tmp_removed_on_success(self, tmp_path, monkeypatch) -> None:
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        _write_cache(_make_snapshot())
        tmp_file = cache_file.with_suffix(".tmp")
        assert not tmp_file.exists(), ".tmp file left behind after successful write"


# ---------------------------------------------------------------------------
# fetch_account_snapshot — caching behaviour
# ---------------------------------------------------------------------------

class TestFetchAccountSnapshot:
    """All network I/O is suppressed via monkeypatching."""

    @pytest.fixture(autouse=True)
    def _no_db(self, monkeypatch):
        """Patch out the DB tier so existing tests only see JSON cache + live path."""
        from unittest.mock import MagicMock
        mock_store = MagicMock()
        mock_store.latest_account_snapshot.return_value = None
        mock_store.save_account_snapshot.return_value = 1
        monkeypatch.setattr("data.historical_store.HistoricalStore", lambda **kw: mock_store)

    @pytest.fixture(autouse=True)
    def _auto_refresh_enabled_by_default(self, monkeypatch):
        """Restore the pre-device-approval default (True) for tests in this
        class that don't care about this flag one way or the other --
        settings.ROBINHOOD_AUTO_REFRESH_ENABLED's default flipped to False
        when Robinhood login moved to device-approval push (an unattended
        Tier-3 login can never complete without a human tapping approve).
        Tests that specifically exercise the False behavior
        (TestAutoRefreshDisabled* below) override this within their own body
        -- a later monkeypatch.setattr call in the same test wins over this
        fixture's earlier one."""
        monkeypatch.setattr("settings.settings.ROBINHOOD_AUTO_REFRESH_ENABLED", True)

    @pytest.fixture(autouse=True)
    def _login_limits_open(self, monkeypatch, tmp_path):
        """The 2026-12-21 auto-refresh login limits (trading day, not before the
        scheduled login, one failure per ET day) depend on the clock and on a
        state file. These tests are about the read tiers, not the limits
        (``TestAutoRefreshLoginLimits`` covers those), so the gate is held open
        and its state file lives in this test's own tmp dir: a failure one test
        records can never gate another."""
        monkeypatch.setattr("data.robinhood_portfolio._auto_refresh_state_path",
                            lambda: tmp_path / "rh_auto_refresh_state.json")
        monkeypatch.setattr("data.robinhood_portfolio._auto_refresh_login_allowed",
                            lambda now_utc: (True, ""))

    def _setup(self, monkeypatch, tmp_path, live_snap=None):
        """Redirect cache path and wire in a fake live-fetch function."""
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        live_called = []

        def fake_live():
            live_called.append(True)
            return live_snap or _make_snapshot(age_hours=0.0)

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", fake_live)
        return cache_file, live_called

    def test_fresh_cache_hit_no_live_call(self, tmp_path, monkeypatch) -> None:
        """A non-stale cache must be returned without any live network call."""
        cache_file, live_called = self._setup(monkeypatch, tmp_path)

        # Pre-seed the cache with a 1-hour-old snapshot (well within the 20 h window)
        fresh_cached = _make_snapshot(age_hours=1.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(fresh_cached.to_dict()))

        result = fetch_account_snapshot(max_age_hours=20.0, force=False)

        assert not live_called, "Live fetch was called despite fresh cache"
        assert result.buying_power == pytest.approx(fresh_cached.buying_power)

    def test_missing_cache_triggers_live_fetch(self, tmp_path, monkeypatch) -> None:
        fresh = _make_snapshot(age_hours=0.0)
        cache_file, live_called = self._setup(monkeypatch, tmp_path, live_snap=fresh)

        result = fetch_account_snapshot(max_age_hours=20.0, force=False)

        assert live_called, "Live fetch was NOT called despite missing cache"
        assert result.total_equity == pytest.approx(fresh.total_equity)
        assert cache_file.exists(), "Cache file was not written after live fetch"

    def test_stale_cache_triggers_live_fetch(self, tmp_path, monkeypatch) -> None:
        """Cache older than max_age_hours must trigger a live refresh."""
        live_fresh = _make_snapshot(age_hours=0.0)
        # Give the fresh snapshot a marker value
        live_fresh_marked = AccountSnapshot(
            positions=live_fresh.positions,
            buying_power=77777.0,
            total_equity=live_fresh.total_equity,
            total_dividends=live_fresh.total_dividends,
            fetched_at=live_fresh.fetched_at,
        )
        cache_file, live_called = self._setup(monkeypatch, tmp_path, live_snap=live_fresh_marked)

        # Pre-seed a stale (25 h old) cache
        stale = _make_snapshot(age_hours=25.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(stale.to_dict()))

        result = fetch_account_snapshot(max_age_hours=20.0, force=False)

        assert live_called, "Live fetch was NOT called despite stale cache"
        assert result.buying_power == pytest.approx(77777.0)

    def test_force_bypasses_fresh_cache(self, tmp_path, monkeypatch) -> None:
        live_fresh_marked = AccountSnapshot(
            positions={},
            buying_power=88888.0,
            total_equity=0.0,
            total_dividends=0.0,
            fetched_at=datetime.now(timezone.utc),
        )
        cache_file, live_called = self._setup(monkeypatch, tmp_path, live_snap=live_fresh_marked)

        # Pre-seed a fresh cache (would NOT be refreshed without force=True)
        fresh_cached = _make_snapshot(age_hours=1.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(fresh_cached.to_dict()))

        result = fetch_account_snapshot(max_age_hours=20.0, force=True)

        assert live_called, "Live fetch was NOT called despite force=True"
        assert result.buying_power == pytest.approx(88888.0)

    def test_auto_refresh_disabled_stale_cache_returns_stale_no_live_call(
        self, tmp_path, monkeypatch
    ) -> None:
        """ROBINHOOD_AUTO_REFRESH_ENABLED=False must skip Tier 3 entirely, even
        when the cache is stale — the whole point is no unattended login."""
        monkeypatch.setattr("settings.settings.ROBINHOOD_AUTO_REFRESH_ENABLED", False)
        cache_file, live_called = self._setup(monkeypatch, tmp_path)

        stale = _make_snapshot(age_hours=101.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(stale.to_dict()))

        result = fetch_account_snapshot(max_age_hours=20.0, force=False)

        assert not live_called, "Live fetch was called despite ROBINHOOD_AUTO_REFRESH_ENABLED=False"
        assert result.buying_power == pytest.approx(stale.buying_power)
        assert result.is_stale(max_age_hours=20.0)

    def test_auto_refresh_disabled_force_still_calls_live(self, tmp_path, monkeypatch) -> None:
        """force=True is the explicit 'I want it now' override and must bypass
        ROBINHOOD_AUTO_REFRESH_ENABLED=False just like it bypasses a fresh cache."""
        monkeypatch.setattr("settings.settings.ROBINHOOD_AUTO_REFRESH_ENABLED", False)
        live_fresh_marked = AccountSnapshot(
            positions={},
            buying_power=99999.0,
            total_equity=0.0,
            total_dividends=0.0,
            fetched_at=datetime.now(timezone.utc),
        )
        cache_file, live_called = self._setup(monkeypatch, tmp_path, live_snap=live_fresh_marked)

        stale = _make_snapshot(age_hours=101.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(stale.to_dict()))

        result = fetch_account_snapshot(max_age_hours=20.0, force=True)

        assert live_called, "Live fetch was NOT called despite force=True"
        assert result.buying_power == pytest.approx(99999.0)

    def test_auto_refresh_disabled_no_cache_raises(self, tmp_path, monkeypatch) -> None:
        """With auto-refresh off and nothing cached anywhere, there is nothing to
        return — must raise rather than silently attempt a live login."""
        monkeypatch.setattr("settings.settings.ROBINHOOD_AUTO_REFRESH_ENABLED", False)
        cache_file, live_called = self._setup(monkeypatch, tmp_path)

        with pytest.raises(RuntimeError, match="ROBINHOOD_AUTO_REFRESH_ENABLED"):
            fetch_account_snapshot(max_age_hours=20.0, force=False)

        assert not live_called, "Live fetch was called despite ROBINHOOD_AUTO_REFRESH_ENABLED=False"

    def test_live_fail_returns_stale_cache(self, tmp_path, monkeypatch) -> None:
        """Live-fetch failure with an existing cache must return the stale cache."""
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)

        old_snap = _make_snapshot(age_hours=25.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(old_snap.to_dict()))

        def fail_live():
            raise ConnectionError("Robinhood unreachable")

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", fail_live)

        result = fetch_account_snapshot(max_age_hours=20.0)

        assert result.is_stale(max_age_hours=20.0), "Returned snapshot should be stale"
        assert result.buying_power == pytest.approx(old_snap.buying_power)

    def test_live_fail_no_cache_raises(self, tmp_path, monkeypatch) -> None:
        """Live-fetch failure with no cache at all must re-raise the exception."""
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)

        def fail_live():
            raise ConnectionError("Robinhood unreachable")

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", fail_live)

        with pytest.raises(ConnectionError):
            fetch_account_snapshot(max_age_hours=20.0)

    def test_login_running_in_another_process_falls_back_to_stale_cache(
        self, tmp_path, monkeypatch
    ) -> None:
        """Tier 3 with auto-refresh on while ANOTHER process holds the
        cross-process login lock: the real _fetch_live_snapshot ->
        login_blocking -> start_login path raises RobinhoodLoginInProgress
        (job=None) without spawning a worker, and fetch_account_snapshot
        treats it like any login failure -> the stale cached snapshot."""
        import fcntl

        import data.robinhood_login as robinhood_login

        monkeypatch.delenv("RH_LOGIN_WORKER", raising=False)
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        old_snap = _make_snapshot(age_hours=25.0)
        cache_file.write_text(json.dumps(old_snap.to_dict()))

        class _NoSpawn:
            def __getattr__(self, name):
                import subprocess

                return getattr(subprocess, name)

            def Popen(self, *a, **k):  # noqa: N802
                raise AssertionError("no login worker may be spawned while another process holds the lock")

        monkeypatch.setattr(robinhood_login, "subprocess", _NoSpawn())
        monkeypatch.setattr(robinhood_login, "_active_job", None)

        lock_dir = robinhood_login._lock_dir()
        lock_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_dir / robinhood_login.LOCK_FILENAME), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # "another process"
            with pytest.raises(robinhood_login.RobinhoodLoginInProgress) as exc_info:
                robinhood_login.login_blocking("refresh")
            assert exc_info.value.job is None

            result = fetch_account_snapshot(max_age_hours=20.0, force=False)
        finally:
            os.close(fd)

        assert result.is_stale(max_age_hours=20.0)
        assert result.buying_power == pytest.approx(old_snap.buying_power)


# ---------------------------------------------------------------------------
# Dividend correlation logic
# ---------------------------------------------------------------------------

# Shared synthetic Robinhood API responses used by dividend + P/L tests
_MOCK_HOLDINGS = {
    "AAPL": {
        "quantity": "10.0",
        "average_buy_price": "150.00",
        "equity": "1800.00",
        "price": "180.00",
        "name": "Apple Inc.",
        "id": "aapl-instrument-uuid",
    },
    "MSFT": {
        "quantity": "5.0",
        "average_buy_price": "300.00",
        "equity": "2100.00",
        "price": "420.00",
        "name": "Microsoft Corporation",
        "id": "msft-instrument-uuid",
    },
}

_MOCK_DIVIDENDS = [
    {
        "state": "paid",
        "amount": "3.00",
        "instrument": "https://api.robinhood.com/instruments/aapl-instrument-uuid/",
    },
    {
        "state": "reinvested",
        "amount": "2.00",
        "instrument": "https://api.robinhood.com/instruments/aapl-instrument-uuid/",
    },
    {
        "state": "pending",    # must NOT be counted
        "amount": "99.00",
        "instrument": "https://api.robinhood.com/instruments/aapl-instrument-uuid/",
    },
    {
        "state": "paid",
        "amount": "4.50",
        "instrument": "https://api.robinhood.com/instruments/msft-instrument-uuid/",
    },
    {
        "state": "scheduled",  # must NOT be counted
        "amount": "10.00",
        "instrument": "https://api.robinhood.com/instruments/msft-instrument-uuid/",
    },
]


def _patch_robinhood(monkeypatch, holdings=None, dividends=None,
                     portfolio=None, account=None, login_result=None):
    """Apply monkeypatches for all robin_stocks calls used by _fetch_live_snapshot.

    Forces the RH_LOGIN_WORKER=1 in-process login branch (mode='device_approval')
    so these tests exercise the real holdings/dividends/P&L-math code path
    without spawning the isolated login subprocess (data/robinhood_login.py) --
    that subprocess boundary is covered separately by tests/test_robinhood_login.py.
    """
    monkeypatch.setenv("RH_LOGIN_WORKER", "1")
    monkeypatch.setattr("data.robinhood_portfolio._settings.RH_USERNAME", "user@example.com")
    monkeypatch.setattr("data.robinhood_portfolio._settings.RH_PASSWORD", "pw")
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.login",
        lambda username, password, **kwargs: (login_result or {"access_token": "mock-token"}),
    )
    # robin_stocks' session-pickle guard touches the real filesystem
    # (~/.tokens) -- no-op it out for these offline unit tests. See
    # tests/test_robinhood_session.py for dedicated coverage of that module.
    monkeypatch.setattr("data.robinhood_session.ensure_session_pickle", lambda: None)
    monkeypatch.setattr("data.robinhood_session.backup_session_pickle", lambda: None)
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.build_holdings",
        lambda: holdings if holdings is not None else _MOCK_HOLDINGS,
    )
    monkeypatch.setattr(
        "data.robinhood_portfolio._fetch_dividend_records",
        lambda: dividends if dividends is not None else _MOCK_DIVIDENDS,
    )
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.load_portfolio_profile",
        lambda: portfolio if portfolio is not None else {"equity": "3900.00"},
    )
    monkeypatch.setattr(
        "data.robinhood_portfolio.r.load_account_profile",
        lambda: account if account is not None else {"buying_power": "500.00"},
    )
    # A readable fill history with no sale: every dividend counts. The sold-shares
    # cases live in tests/test_robinhood_dividends_fetch.py.
    monkeypatch.setattr("data.robinhood_portfolio._load_fills_by_symbol", lambda: {"OTHER": []})


class TestDividendCorrelation:
    def test_paid_and_reinvested_counted(self, monkeypatch) -> None:
        _patch_robinhood(monkeypatch)
        snap = _fetch_live_snapshot()
        # AAPL: $3 paid + $2 reinvested = $5; $99 pending excluded
        assert snap.positions["AAPL"].dividends_received == pytest.approx(5.0)

    def test_pending_excluded(self, monkeypatch) -> None:
        _patch_robinhood(monkeypatch)
        snap = _fetch_live_snapshot()
        # The $99 "pending" AAPL dividend must not appear
        assert snap.positions["AAPL"].dividends_received == pytest.approx(5.0)

    def test_scheduled_excluded(self, monkeypatch) -> None:
        _patch_robinhood(monkeypatch)
        snap = _fetch_live_snapshot()
        # The $10 "scheduled" MSFT dividend must not appear
        assert snap.positions["MSFT"].dividends_received == pytest.approx(4.5)

    def test_total_dividends_sum(self, monkeypatch) -> None:
        _patch_robinhood(monkeypatch)
        snap = _fetch_live_snapshot()
        # $3 + $2 (AAPL) + $4.50 (MSFT) = $9.50; pending/scheduled excluded
        assert snap.total_dividends == pytest.approx(9.5)

    def test_uuid_extracted_from_instrument_url(self, monkeypatch) -> None:
        """Dividend correlation depends on stripping the trailing slash and
        taking the last URL segment as the instrument UUID."""
        _patch_robinhood(monkeypatch)
        snap = _fetch_live_snapshot()
        # If UUID extraction is wrong, dividends would be 0 for both symbols
        assert snap.positions["AAPL"].dividends_received > 0
        assert snap.positions["MSFT"].dividends_received > 0

    def test_unknown_instrument_skipped_gracefully(self, monkeypatch) -> None:
        """A dividend with an unrecognised instrument UUID is counted in
        total_dividends but not assigned to any symbol."""
        divs = [
            {
                "state": "paid",
                "amount": "1.00",
                "instrument": "https://api.robinhood.com/instruments/unknown-uuid/",
            }
        ]
        _patch_robinhood(monkeypatch, dividends=divs)
        snap = _fetch_live_snapshot()
        assert snap.total_dividends == pytest.approx(1.0)
        for pos in snap.positions.values():
            assert pos.dividends_received == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Unrealized P/L math
# ---------------------------------------------------------------------------

class TestUnrealizedPL:
    def test_pl_and_pct_correct(self, monkeypatch) -> None:
        holdings = {
            "TSLA": {
                "quantity": "2.0",
                "average_buy_price": "200.00",
                "equity": "500.00",   # Robinhood-provided market value
                "price": "250.00",
                "name": "Tesla Inc.",
                "id": "tsla-uuid",
            }
        }
        _patch_robinhood(monkeypatch, holdings=holdings, dividends=[],
                         portfolio={"equity": "500.00"},
                         account={"buying_power": "100.00"})
        snap = _fetch_live_snapshot()
        pos = snap.positions["TSLA"]
        # market_value = equity = 500
        # cost_basis   = 2 * 200 = 400
        # unrealized_pl = 500 - 400 = 100
        # unrealized_pl_pct = 100 / 400 * 100 = 25 %
        assert pos.market_value == pytest.approx(500.0)
        assert pos.unrealized_pl == pytest.approx(100.0)
        assert pos.unrealized_pl_pct == pytest.approx(25.0)

    def test_pl_negative_when_underwater(self, monkeypatch) -> None:
        holdings = {
            "XOM": {
                "quantity": "5.0",
                "average_buy_price": "120.00",
                "equity": "500.00",   # 5 * 100
                "price": "100.00",
                "name": "ExxonMobil",
                "id": "xom-uuid",
            }
        }
        _patch_robinhood(monkeypatch, holdings=holdings, dividends=[],
                         portfolio={"equity": "500.00"},
                         account={"buying_power": "0.00"})
        snap = _fetch_live_snapshot()
        pos = snap.positions["XOM"]
        assert pos.unrealized_pl == pytest.approx(-100.0)
        assert pos.unrealized_pl_pct == pytest.approx(-100.0 / 600.0 * 100.0)

    def test_equity_field_fallback_to_qty_times_price(self, monkeypatch) -> None:
        """When the 'equity' field is missing, fall back to quantity * price."""
        holdings = {
            "NFLX": {
                "quantity": "3.0",
                "average_buy_price": "400.00",
                "equity": None,        # missing — must fall back
                "price": "450.00",
                "name": "Netflix",
                "id": "nflx-uuid",
            }
        }
        _patch_robinhood(monkeypatch, holdings=holdings, dividends=[],
                         portfolio={"equity": "1350.00"},
                         account={"buying_power": "50.00"})
        snap = _fetch_live_snapshot()
        pos = snap.positions["NFLX"]
        assert pos.market_value == pytest.approx(3.0 * 450.0)


# ---------------------------------------------------------------------------
# Per-symbol exception isolation
# ---------------------------------------------------------------------------

class TestPositionIsolation:
    def test_bad_position_skipped_good_position_retained(self, monkeypatch) -> None:
        holdings = {
            "GOOD": {
                "quantity": "1.0",
                "average_buy_price": "100.00",
                "equity": "110.00",
                "price": "110.00",
                "name": "Good Corp",
                "id": "good-uuid",
            },
            "BAD": {
                "quantity": "NOT_A_NUMBER",   # will cause ValueError
                "average_buy_price": "50.00",
                "equity": None,
                "price": None,
                "name": "Bad Corp",
                "id": "bad-uuid",
            },
        }
        _patch_robinhood(monkeypatch, holdings=holdings, dividends=[],
                         portfolio={"equity": "110.00"},
                         account={"buying_power": "200.00"})
        snap = _fetch_live_snapshot()
        assert "GOOD" in snap.positions, "Valid position was dropped"
        assert "BAD" not in snap.positions, "Invalid position was not dropped"

    def test_all_none_fields_produce_zero_position(self, monkeypatch) -> None:
        """All-None holdings fields produce a zero-filled (not skipped) position.

        The module guards against None via ``data.get(...) or 0.0`` before
        calling float(), so None fields saturate to 0.0 instead of raising.
        This is intentional: a zero-quantity position is a valid edge-case
        (fractional share rounding, cash-position placeholder) and is surfaced
        to the caller rather than silently dropped.
        """
        holdings = {
            "JUNK": {
                "quantity": None,
                "average_buy_price": None,
                "equity": None,
                "price": None,
                "name": None,
                "id": "junk-uuid",
            },
        }
        _patch_robinhood(monkeypatch, holdings=holdings, dividends=[],
                         portfolio={"equity": "0.00"},
                         account={"buying_power": "0.00"})
        snap = _fetch_live_snapshot()
        # All-None fields → the position is built, not skipped. Quantity/cost
        # still default to 0.0, but a missing price is NOT coerced: every
        # price-derived value field is None (CONSTRAINT #4).
        assert "JUNK" in snap.positions
        pos = snap.positions["JUNK"]
        assert pos.quantity == 0.0
        assert pos.current_price is None
        assert pos.market_value is None
        assert pos.unrealized_pl is None
        assert pos.unrealized_pl_pct is None
        assert pos.name == "JUNK"  # falls back to symbol when name is None


class TestUnpricedPositionIsNotFabricated:
    """CONSTRAINT #4 regression: ``price or 0.0`` used to give market_value 0,
    unrealized_pl = -cost_basis and unrealized_pl_pct = -100.0 for a holding
    Robinhood returned no price for."""

    @pytest.mark.parametrize("price", [None, "", "0.00", "-1.0"])
    def test_missing_or_nonpositive_price_gives_none_values(self, monkeypatch, price) -> None:
        holdings = {
            "UNPX": {
                "quantity": "4.0",
                "average_buy_price": "50.00",
                "equity": None,
                "price": price,
                "name": "Unpriced Co",
                "id": "unpx-uuid",
            }
        }
        _patch_robinhood(monkeypatch, holdings=holdings, dividends=[],
                         portfolio={"equity": "200.00"},
                         account={"buying_power": "0.00"})
        pos = _fetch_live_snapshot().positions["UNPX"]
        assert pos.quantity == pytest.approx(4.0)
        assert pos.average_cost == pytest.approx(50.0)
        assert pos.current_price is None
        assert pos.market_value is None
        assert pos.unrealized_pl is None
        assert pos.unrealized_pl_pct is None

    def test_zero_cost_basis_gives_none_pl(self, monkeypatch) -> None:
        holdings = {
            "FREE": {
                "quantity": "3.0",
                "average_buy_price": None,   # no real cost basis
                "equity": None,
                "price": "20.00",
                "name": "Free Shares",
                "id": "free-uuid",
            }
        }
        _patch_robinhood(monkeypatch, holdings=holdings, dividends=[],
                         portfolio={"equity": "60.00"},
                         account={"buying_power": "0.00"})
        pos = _fetch_live_snapshot().positions["FREE"]
        assert pos.current_price == pytest.approx(20.0)
        assert pos.market_value == pytest.approx(60.0)
        assert pos.unrealized_pl is None
        assert pos.unrealized_pl_pct is None

    def test_none_values_round_trip_through_json_cache(self) -> None:
        pos = PortfolioPosition(
            symbol="UNPX", quantity=4.0, average_cost=50.0, current_price=None,
            market_value=None, unrealized_pl=None, unrealized_pl_pct=None,
            dividends_received=None, name="Unpriced Co",
        )
        restored = PortfolioPosition.from_dict(json.loads(json.dumps(pos.to_dict())))
        assert restored == pos


# ---------------------------------------------------------------------------
# Account-level equity and buying power
# ---------------------------------------------------------------------------

class TestAccountLevelFields:
    def test_equity_and_buying_power_populated(self, monkeypatch) -> None:
        _patch_robinhood(monkeypatch,
                         portfolio={"equity": "12345.67"},
                         account={"buying_power": "999.99"})
        snap = _fetch_live_snapshot()
        assert snap.total_equity == pytest.approx(12345.67)
        assert snap.buying_power == pytest.approx(999.99)

    def test_extended_hours_equity_fallback(self, monkeypatch) -> None:
        """When 'equity' is absent, fall back to 'extended_hours_equity'."""
        _patch_robinhood(monkeypatch,
                         portfolio={"extended_hours_equity": "9876.54"},
                         account={"buying_power": "0.00"})
        snap = _fetch_live_snapshot()
        assert snap.total_equity == pytest.approx(9876.54)

    def test_buying_power_cash_fallback(self, monkeypatch) -> None:
        """When 'buying_power' is absent, fall back to 'cash'."""
        _patch_robinhood(monkeypatch,
                         portfolio={"equity": "1000.00"},
                         account={"cash": "250.00"})
        snap = _fetch_live_snapshot()
        assert snap.buying_power == pytest.approx(250.0)


# ---------------------------------------------------------------------------
# Fails-closed on a swallowed robin_stocks API failure (CONSTRAINT #4 fix)
#
# robin_stocks' own request_get(..., dataType='indexzero') helper — what
# load_portfolio_profile()/load_account_profile() call internally — does NOT
# raise on a non-200 response, a missing "results" key, or an empty
# "results" list; it swallows the failure and returns bare `None`. Before
# this fix, `_fetch_live_snapshot()`'s `portfolio_profile.get(...) or "0"`
# fallbacks silently turned that into a fabricated $0 equity/buying-power
# reading with no indication anything went wrong. See
# docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md.
# ---------------------------------------------------------------------------

class TestFetchLiveSnapshotFailsClosedOnMalformedProfile:
    """Scenario A: build_holdings() succeeds with real position(s), but a
    profile call returns an empty/malformed response. Must raise instead of
    silently persisting a fabricated $0 snapshot."""

    def test_empty_portfolio_profile_raises(self, monkeypatch) -> None:
        """load_portfolio_profile() returning {} (the swallowed-failure
        signal) must raise, even though holdings and account_profile both
        succeeded with real, non-zero values."""
        _patch_robinhood(
            monkeypatch,
            holdings=_MOCK_HOLDINGS,  # real AAPL/MSFT positions
            dividends=[],
            portfolio={},  # <- swallowed robin_stocks failure
            account={"buying_power": "500.00"},
        )
        with pytest.raises(RuntimeError, match="load_portfolio_profile"):
            _fetch_live_snapshot()

    def test_empty_account_profile_raises(self, monkeypatch) -> None:
        """load_account_profile() returning {} must likewise raise, even
        though holdings and portfolio_profile both succeeded."""
        _patch_robinhood(
            monkeypatch,
            holdings=_MOCK_HOLDINGS,
            dividends=[],
            portfolio={"equity": "12345.67"},
            account={},  # <- swallowed robin_stocks failure
        )
        with pytest.raises(RuntimeError, match="load_account_profile"):
            _fetch_live_snapshot()

    def test_none_portfolio_profile_raises(self, monkeypatch) -> None:
        """robin_stocks' real failure mode is returning bare None (not {}) —
        confirm the `... or {}` normalization still trips the guard.

        (Note: _patch_robinhood(portfolio=None) means "use its own default"
        by convention -- monkeypatch load_portfolio_profile directly here to
        actually reproduce robin_stocks' real None return value.)"""
        _patch_robinhood(
            monkeypatch,
            holdings=_MOCK_HOLDINGS,
            dividends=[],
            account={"buying_power": "500.00"},
        )
        monkeypatch.setattr("data.robinhood_portfolio.r.load_portfolio_profile", lambda: None)
        with pytest.raises(RuntimeError, match="load_portfolio_profile"):
            _fetch_live_snapshot()

    def test_failure_flows_through_three_tier_fallback_to_stale_cache(
        self, tmp_path, monkeypatch
    ) -> None:
        """The raised exception must correctly reach fetch_account_snapshot()'s
        existing DB -> JSON-cache -> live fallback logic, exactly like any
        other live-fetch exception -- this is the whole point of raising
        instead of fabricating: it re-engages logic that already existed but
        was never triggered before this fix."""
        from unittest.mock import MagicMock

        # No DB snapshot available -- fall through to the JSON cache tier.
        mock_store = MagicMock()
        mock_store.latest_account_snapshot.return_value = None
        monkeypatch.setattr("data.historical_store.HistoricalStore", lambda **kw: mock_store)

        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        stale = _make_snapshot(age_hours=30.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(stale.to_dict()))

        # Reproduce Scenario A through the REAL, unmodified _fetch_live_snapshot
        # code path (not a monkeypatched stand-in) via force=True, which
        # bypasses the cache tiers and goes straight to a live-fetch attempt.
        _patch_robinhood(
            monkeypatch,
            holdings=_MOCK_HOLDINGS,
            dividends=[],
            portfolio={},
            account={"buying_power": "500.00"},
        )
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")

        result = fetch_account_snapshot(max_age_hours=20.0, force=True)

        # The fabricated-$0 outcome would have been a "successful" fetch with
        # buying_power/total_equity == 0.0 and real AAPL/MSFT positions.
        # Instead we must get back the honest stale cache.
        assert result.buying_power == pytest.approx(stale.buying_power)
        assert result.total_equity == pytest.approx(stale.total_equity)
        assert result.is_stale(max_age_hours=20.0)


class TestFetchLiveSnapshotHoldingsAmbiguity:
    """Scenario B and the genuinely-empty-account case: build_holdings()
    returning {} is deliberately NOT treated as a failure signal on its own
    -- it is ambiguous (could be a real zero-position account, e.g. a cash-
    only account that hasn't bought anything yet) and robin_stocks' own
    build_holdings() already returns {} whenever ANY of its three internal
    calls (including its own separate load_portfolio_profile()/
    load_account_profile() round-trips) come back falsy -- see
    docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md
    for the full reasoning on why this is a deliberate scope boundary, not a
    gap. The unambiguous signal this fix guards on is this module's OWN,
    separate, later load_portfolio_profile()/load_account_profile() calls
    coming back empty."""

    def test_holdings_empty_but_profiles_well_formed_does_not_raise(self, monkeypatch) -> None:
        """Still true when the profile carries NO market_value (as here):
        without it an empty book cannot be told from a cash-only account.
        With market_value > 0 this case now raises after one retry, see
        TestFetchLiveSnapshotEmptyHoldingsWithMarketValue (2026-11-20).

        Reproduces Scenario B: build_holdings()'s own internal profile
        round-trip transiently failed (returning {} from build_holdings()),
        but THIS module's later, separate direct profile calls succeeded
        with real values. Since the two profile dicts this module actually
        reads from are well-formed, this must NOT raise -- positions={} with
        a real nonzero equity/buying_power is an accepted, internally-
        inconsistent-looking but not-fabricated result (every field is
        either a real fetched value or an honestly-empty dict), not
        something this narrowly-scoped fix can safely disambiguate from a
        legitimate cash-heavy zero-position account."""
        _patch_robinhood(
            monkeypatch,
            holdings={},  # build_holdings()'s own internal hiccup
            dividends=[],
            portfolio={"equity": "50000.00"},
            account={"buying_power": "1234.56"},
        )
        snap = _fetch_live_snapshot()
        assert snap.positions == {}
        assert snap.total_equity == pytest.approx(50000.0)
        assert snap.buying_power == pytest.approx(1234.56)

    def test_genuinely_empty_new_account_not_flagged_as_failure(self, monkeypatch) -> None:
        """A brand-new account with zero positions and zero equity is a real,
        valid state -- both profile dicts are non-empty (they carry real,
        legitimately-zero "0.00" values), so this must NOT raise."""
        _patch_robinhood(
            monkeypatch,
            holdings={},
            dividends=[],
            portfolio={"equity": "0.00"},
            account={"buying_power": "0.00"},
        )
        snap = _fetch_live_snapshot()
        assert snap.positions == {}
        assert snap.total_equity == pytest.approx(0.0)
        assert snap.buying_power == pytest.approx(0.0)


class TestFetchLiveSnapshotEmptyHoldingsWithMarketValue:
    """Scenario B closed (2026-11-20): build_holdings() returns {} whenever
    one of its own internal calls fails, which used to give a fabricated
    empty book for an account that holds stock. The portfolio profile's
    ``market_value`` (the value of the securities held, excluding cash)
    tells the two apart: above 0 means the account holds something, so an
    empty holdings dict is a failed read. It is retried once, then the live
    fetch raises and fetch_account_snapshot()'s DB -> JSON-cache fallback
    takes over, as for Scenario A."""

    def _patch_holdings_sequence(self, monkeypatch, *results):
        calls = []

        def fake_build_holdings():
            calls.append(1)
            return results[min(len(calls), len(results)) - 1]

        monkeypatch.setattr("data.robinhood_portfolio.r.build_holdings", fake_build_holdings)
        return calls

    def test_empty_holdings_with_market_value_raises_after_one_retry(self, monkeypatch) -> None:
        _patch_robinhood(
            monkeypatch,
            holdings={},
            dividends=[],
            portfolio={"equity": "5500.00", "market_value": "5000.00"},
            account={"buying_power": "500.00"},
        )
        calls = self._patch_holdings_sequence(monkeypatch, {}, {})
        with pytest.raises(RuntimeError, match="build_holdings"):
            _fetch_live_snapshot()
        assert len(calls) == 2

    def test_extended_hours_market_value_also_counts(self, monkeypatch) -> None:
        _patch_robinhood(
            monkeypatch,
            holdings={},
            dividends=[],
            portfolio={"equity": "5500.00", "market_value": None,
                       "extended_hours_market_value": "5000.00"},
            account={"buying_power": "500.00"},
        )
        self._patch_holdings_sequence(monkeypatch, {}, {})
        with pytest.raises(RuntimeError, match="build_holdings"):
            _fetch_live_snapshot()

    def test_retry_that_returns_holdings_is_used(self, monkeypatch) -> None:
        _patch_robinhood(
            monkeypatch,
            dividends=[],
            portfolio={"equity": "3900.00", "market_value": "3400.00"},
            account={"buying_power": "500.00"},
        )
        calls = self._patch_holdings_sequence(monkeypatch, {}, _MOCK_HOLDINGS)
        snap = _fetch_live_snapshot()
        assert len(calls) == 2
        assert set(snap.positions) == set(_MOCK_HOLDINGS)

    def test_cash_only_account_is_not_a_failure(self, monkeypatch) -> None:
        _patch_robinhood(
            monkeypatch,
            holdings={},
            dividends=[],
            portfolio={"equity": "50000.00", "market_value": "0.0000"},
            account={"buying_power": "50000.00"},
        )
        calls = self._patch_holdings_sequence(monkeypatch, {})
        snap = _fetch_live_snapshot()
        assert snap.positions == {}
        assert snap.total_equity == pytest.approx(50000.0)
        assert len(calls) == 1

    def test_public_fetch_falls_back_to_cache_not_an_empty_book(self, tmp_path, monkeypatch) -> None:
        """End to end: the raise reaches fetch_account_snapshot()'s fallback,
        which serves the last real snapshot instead of persisting {}."""
        from unittest.mock import MagicMock

        mock_store = MagicMock()
        mock_store.latest_account_snapshot.return_value = None
        monkeypatch.setattr("data.historical_store.HistoricalStore", lambda **kw: mock_store)
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        stale = _make_snapshot(age_hours=30.0)
        cache_file.write_text(json.dumps(stale.to_dict()))
        _patch_robinhood(
            monkeypatch,
            holdings={},
            dividends=[],
            portfolio={"equity": "5500.00", "market_value": "5000.00"},
            account={"buying_power": "500.00"},
        )
        self._patch_holdings_sequence(monkeypatch, {}, {})
        result = fetch_account_snapshot(max_age_hours=20.0, force=True)
        assert set(result.positions) == {"AAPL"}
        assert result.is_stale(max_age_hours=20.0)
        mock_store.save_account_snapshot.assert_not_called()


class TestLiveFetchExceptionFallbackChecksBothTiers:
    """The live-fetch-EXCEPTION handler (fetch_account_snapshot's outer
    try/except around _fetch_live_snapshot()) must check the DB tier before
    falling through to the JSON cache, matching the "auto-refresh disabled"
    branch's DB-then-JSON order a few lines above it -- not JSON-cache-only,
    which was asymmetric and left a JSON-cache-missing-but-DB-present split
    unhandled (e.g. a LOCAL_DATA_ROOT/worktree desync -- see
    docs/known_issues/forecast_tracker_local_data_root_split.md for a prior
    instance of exactly this class of gap)."""

    def test_db_snapshot_used_when_json_cache_absent(self, tmp_path, monkeypatch) -> None:
        from data.historical_store import HistoricalStore

        # No JSON cache file at all.
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)

        # A real, fresh-ish snapshot sitting in the DB tier only.
        db_path = str(tmp_path / "test.db")
        store = HistoricalStore(db_path=db_path)
        db_snap = _make_snapshot(age_hours=2.0)
        store.save_account_snapshot(db_snap)
        monkeypatch.setattr(
            "data.historical_store.HistoricalStore", lambda **kw: HistoricalStore(db_path=db_path)
        )

        def fail_live():
            raise ConnectionError("Robinhood unreachable")

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", fail_live)

        result = fetch_account_snapshot(max_age_hours=20.0, force=True)

        assert result.buying_power == pytest.approx(db_snap.buying_power)
        assert result.total_equity == pytest.approx(db_snap.total_equity)

    def test_json_cache_used_when_db_read_fails(self, tmp_path, monkeypatch) -> None:
        """DB read error in the exception-handler fallback must still fall
        through to the JSON cache, never crash."""
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        json_snap = _make_snapshot(age_hours=5.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(json_snap.to_dict()))

        def _broken_store(**kw):
            raise RuntimeError("DB unavailable")

        monkeypatch.setattr("data.historical_store.HistoricalStore", _broken_store)

        def fail_live():
            raise ConnectionError("Robinhood unreachable")

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", fail_live)

        result = fetch_account_snapshot(max_age_hours=20.0, force=True)

        assert result.buying_power == pytest.approx(json_snap.buying_power)
        assert result.total_equity == pytest.approx(json_snap.total_equity)

    def test_raises_when_neither_tier_has_data(self, tmp_path, monkeypatch) -> None:
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)

        from unittest.mock import MagicMock
        mock_store = MagicMock()
        mock_store.latest_account_snapshot.return_value = None
        monkeypatch.setattr("data.historical_store.HistoricalStore", lambda **kw: mock_store)

        def fail_live():
            raise ConnectionError("Robinhood unreachable")

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", fail_live)

        with pytest.raises(ConnectionError):
            fetch_account_snapshot(max_age_hours=20.0, force=True)


# ---------------------------------------------------------------------------
# Safety audit — no order/execution function references
# ---------------------------------------------------------------------------

def test_no_order_functions_in_module_source() -> None:
    """Confirm the module contains no order-submission or execution function names.

    This is a static safety check: any of these names in the module source
    would indicate an accidental introduction of execution capability.
    """
    import inspect
    import data.robinhood_portfolio as mod

    source = inspect.getsource(mod)
    forbidden_patterns = [
        "place_order",
        "submit_order",
        "cancel_order",
        "order_buy",
        "order_sell",
        "buy_stock_market",
        "sell_stock_market",
        "create_order",
        "modify_order",
        "order_option",
    ]
    for pattern in forbidden_patterns:
        assert pattern not in source, (
            f"Forbidden execution-function reference '{pattern}' found in "
            f"data/robinhood_portfolio.py"
        )


# ---------------------------------------------------------------------------
# Login Flow Tests -- device-approval push (no TOTP/SMS/mfa_code path exists
# any more; passing an mfa_code to robin_stocks short-circuits its
# device-approval workflow entirely -- see _login_with()'s docstring).
# ---------------------------------------------------------------------------

class TestLoginWith:
    """_login_with() -- the low-level r.login() wrapper used by both
    data.robinhood_login_worker (mode='connect') and _fetch_live_snapshot's
    in-worker branch (mode='refresh')."""

    def test_reject_mode_raises_approval_required(self, monkeypatch) -> None:
        """Default mode='reject' raises immediately, without ever calling r.login."""
        def boom_login(*args, **kwargs):
            raise AssertionError("r.login must not be called in reject mode")

        monkeypatch.setattr("data.robinhood_portfolio.r.login", boom_login)

        with pytest.raises(RobinhoodApprovalRequired):
            _login_with("user@example.com", "pw")

    def test_reject_mode_is_the_default(self, monkeypatch) -> None:
        """mode is optional and defaults to 'reject' -- callers cannot
        accidentally fall into the real login path by omission."""
        def boom_login(*args, **kwargs):
            raise AssertionError("r.login must not be called in reject mode")

        monkeypatch.setattr("data.robinhood_portfolio.r.login", boom_login)

        with pytest.raises(RobinhoodApprovalRequired):
            _login_with("user@example.com", "pw", mode="reject")

    def test_device_approval_without_worker_marker_raises_runtime_error(self, monkeypatch) -> None:
        """mode='device_approval' outside the isolated login worker
        (RH_LOGIN_WORKER unset) is a structural guard violation -- a plain
        RuntimeError, distinct from RobinhoodApprovalRequired."""
        def boom_login(*args, **kwargs):
            raise AssertionError("r.login must not be called without the worker marker")

        monkeypatch.setattr("data.robinhood_portfolio.r.login", boom_login)
        monkeypatch.delenv("RH_LOGIN_WORKER", raising=False)

        with pytest.raises(RuntimeError):
            _login_with("user@example.com", "pw", mode="device_approval")

    def test_device_approval_with_worker_marker_calls_login_with_no_mfa_kwarg(self, monkeypatch) -> None:
        """The one path that actually calls r.login() -- store_session=True
        and nothing else. No mfa_code kwarg at all: passing one would
        short-circuit robin_stocks' device-approval push workflow entirely."""
        calls = []

        def mock_login(username, password, **kwargs):
            calls.append((username, password, kwargs))
            return {"access_token": "tok"}

        monkeypatch.setattr("data.robinhood_portfolio.r.login", mock_login)
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")

        result = _login_with("user@example.com", "pw", mode="device_approval")

        assert result == {"access_token": "tok"}
        assert len(calls) == 1
        username, password, kwargs = calls[0]
        assert username == "user@example.com"
        assert password == "pw"
        assert kwargs == {"store_session": True}
        assert "mfa_code" not in kwargs

    def test_login_failure_no_access_token_raises_runtime_error(self, monkeypatch) -> None:
        """If login fails (does not return a dict with an access_token), raise RuntimeError."""
        monkeypatch.setattr(
            "data.robinhood_portfolio.r.login", lambda *a, **k: {"detail": "bad credentials"}
        )
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")

        with pytest.raises(RuntimeError, match="Robinhood login failed"):
            _login_with("user@example.com", "pw", mode="device_approval")

    def test_login_returns_none_raises_runtime_error(self, monkeypatch) -> None:
        monkeypatch.setattr("data.robinhood_portfolio.r.login", lambda *a, **k: None)
        monkeypatch.setenv("RH_LOGIN_WORKER", "1")

        with pytest.raises(RuntimeError, match="Robinhood login failed"):
            _login_with("user@example.com", "pw", mode="device_approval")


class TestFetchLiveSnapshotLoginDelegation:
    """_fetch_live_snapshot()'s branch on RH_LOGIN_WORKER: inside the isolated
    worker it logs in directly in-process (mode='device_approval') and
    proceeds with the holdings/dividends/profile fetch in the SAME process;
    everywhere else it delegates the entire login+fetch to
    data.robinhood_login.login_blocking() (bounded, killable -- see
    tests/test_robinhood_login.py) and reads back whatever that worker
    persisted, rather than attempting a login in this process at all."""

    def test_delegates_to_login_blocking_when_worker_marker_unset(self, monkeypatch) -> None:
        monkeypatch.delenv("RH_LOGIN_WORKER", raising=False)
        calls = []

        def fake_login_blocking(mode, **kwargs):
            calls.append(mode)

        monkeypatch.setattr("data.robinhood_login.login_blocking", fake_login_blocking)
        cached = _make_snapshot(age_hours=0.0)
        monkeypatch.setattr("data.robinhood_portfolio._read_cache", lambda: cached)

        result = _fetch_live_snapshot()

        assert calls == ["refresh"], "must delegate via mode='refresh', never 'connect'"
        assert result is cached

    def test_raises_when_worker_persisted_no_snapshot(self, monkeypatch) -> None:
        """login_blocking() succeeding (no exception) but leaving nothing in
        the cache is an honest, distinguishable failure -- never silently
        returns None or fabricates an empty snapshot."""
        monkeypatch.delenv("RH_LOGIN_WORKER", raising=False)
        monkeypatch.setattr("data.robinhood_login.login_blocking", lambda mode, **kw: None)
        monkeypatch.setattr("data.robinhood_portfolio._read_cache", lambda: None)

        with pytest.raises(RuntimeError, match="no account snapshot was persisted"):
            _fetch_live_snapshot()

    def test_propagates_login_blocking_exception(self, monkeypatch) -> None:
        """A RobinhoodLoginTimeout/RobinhoodLoginFailed (or anything else)
        raised by login_blocking() must propagate unchanged -- the caller
        (fetch_account_snapshot) is what decides whether a cached snapshot
        can paper over it."""
        monkeypatch.delenv("RH_LOGIN_WORKER", raising=False)

        def boom(mode, **kwargs):
            raise RuntimeError("Robinhood login failed: timeout")

        monkeypatch.setattr("data.robinhood_login.login_blocking", boom)

        with pytest.raises(RuntimeError, match="timeout"):
            _fetch_live_snapshot()

    def test_worker_marker_set_calls_login_with_device_approval_mode(self, monkeypatch) -> None:
        """RH_LOGIN_WORKER=1: _fetch_live_snapshot logs in directly, in THIS
        process, via _login_with(mode='device_approval') -- never delegating
        to data.robinhood_login (that would be the worker re-entering its own
        launcher)."""
        calls = []

        def mock_login(username, password, **kwargs):
            calls.append((username, password, kwargs))
            return {"access_token": "tok"}

        monkeypatch.setenv("RH_LOGIN_WORKER", "1")
        monkeypatch.setattr("data.robinhood_portfolio._settings.RH_USERNAME", "user@example.com")
        monkeypatch.setattr("data.robinhood_portfolio._settings.RH_PASSWORD", "pw")
        monkeypatch.setattr("data.robinhood_portfolio.r.login", mock_login)
        monkeypatch.setattr("data.robinhood_session.ensure_session_pickle", lambda: None)
        monkeypatch.setattr("data.robinhood_session.backup_session_pickle", lambda: None)
        monkeypatch.setattr("data.robinhood_portfolio.r.build_holdings", lambda: {})
        monkeypatch.setattr("data.robinhood_portfolio._fetch_dividend_records", lambda: [])
        # Non-empty (genuinely-empty-account) profile dicts -- an *empty*
        # dict here is a swallowed robin_stocks API failure, not a
        # legitimate empty account, and now raises (see TestFetchLiveSnapshotFailsClosed
        # below) -- this test only cares about the r.login() call args, not
        # that fabrication path.
        monkeypatch.setattr("data.robinhood_portfolio.r.load_portfolio_profile", lambda: {"equity": "0.00"})
        monkeypatch.setattr("data.robinhood_portfolio.r.load_account_profile", lambda: {"buying_power": "0.00"})

        _fetch_live_snapshot()

        assert len(calls) == 1
        username, password, kwargs = calls[0]
        assert username == "user@example.com"
        assert password == "pw"
        assert kwargs == {"store_session": True}


# ---------------------------------------------------------------------------
# DB Integration Tests (Tier 2.3 Phase 2)
# ---------------------------------------------------------------------------

class TestDBIntegration:
    """Verify the three-tier read order: DB → JSON cache → live."""

    def _setup_no_live(self, monkeypatch, tmp_path):
        """Redirect _CACHE_PATH to a temp file and wire a sentinel live-fetch."""
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)
        live_calls: list = []

        def _no_live():
            live_calls.append(True)
            raise RuntimeError("live fetch must not be called in this test")

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", _no_live)
        return cache_file, live_calls

    def test_db_read_path_used_when_fresh(self, tmp_path, monkeypatch):
        """DB-cached fresh snapshot → no live fetch and no JSON read."""
        from data.historical_store import HistoricalStore

        # Redirect JSON cache to an empty path and wire live-sentinel
        cache_file, live_calls = self._setup_no_live(monkeypatch, tmp_path)

        # Build a fresh snapshot and persist it in a temp DB
        db_path = str(tmp_path / "test.db")
        store = HistoricalStore(db_path=db_path)
        fresh = _make_snapshot(age_hours=1.0)
        store.save_account_snapshot(fresh)

        # Patch HistoricalStore so it returns our pre-seeded store
        def _make_store():
            return HistoricalStore(db_path=db_path)

        monkeypatch.setattr("data.historical_store.HistoricalStore", _make_store)

        result = fetch_account_snapshot(max_age_hours=20.0, force=False)

        assert not live_calls, "Live fetch must NOT have been called"
        assert result.buying_power == pytest.approx(fresh.buying_power)
        assert result.total_equity == pytest.approx(fresh.total_equity)
        # JSON cache must not have been written (no live fetch happened)
        assert not cache_file.exists()

    def test_falls_through_to_json_on_db_error(self, tmp_path, monkeypatch):
        """DB error → falls through to JSON cache, never crashes."""
        cache_file = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", cache_file)

        # Seed the JSON cache with a fresh snapshot
        fresh = _make_snapshot(age_hours=1.0)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(fresh.to_dict()))

        # Wire live-fetch to a sentinel that fails if reached
        monkeypatch.setattr(
            "data.robinhood_portfolio._fetch_live_snapshot",
            lambda: (_ for _ in ()).throw(RuntimeError("must not reach live")),
        )

        # Make HistoricalStore raise on instantiation
        def _broken_store():
            raise RuntimeError("DB unavailable")

        monkeypatch.setattr("data.historical_store.HistoricalStore", _broken_store)

        result = fetch_account_snapshot(max_age_hours=20.0, force=False)

        assert result is not None, "Expected JSON fallback to succeed"
        assert result.buying_power == pytest.approx(fresh.buying_power)
        assert result.total_equity == pytest.approx(fresh.total_equity)


# ---------------------------------------------------------------------------
# account_snapshot_to_robinhood_positions — RobinhoodPositionDTO adapter
# ---------------------------------------------------------------------------

class TestAccountSnapshotToRobinhoodPositions:
    """Pure field-mapping adapter: AccountSnapshot.positions -> RobinhoodPositionDTO.

    Verifies quantity->shares and dividends_received->total_dividends are not
    swapped, empty/None inputs degrade to {} without raising, and dict keys
    match the input ticker symbols exactly.
    """

    def _make_multi_snapshot(self) -> AccountSnapshot:
        aapl = _make_position(
            symbol="AAPL", quantity=10.0, average_cost=150.0,
            current_price=180.0, dividends_received=5.0,
        )
        msft = _make_position(
            symbol="MSFT", quantity=5.0, average_cost=300.0,
            current_price=420.0, dividends_received=12.5,
        )
        tsla = _make_position(
            symbol="TSLA", quantity=2.0, average_cost=200.0,
            current_price=250.0, dividends_received=0.0,
        )
        return AccountSnapshot(
            positions={"AAPL": aapl, "MSFT": msft, "TSLA": tsla},
            buying_power=1000.0,
            total_equity=5000.0,
            total_dividends=17.5,
            fetched_at=datetime.now(timezone.utc),
        )

    def test_multi_position_field_mapping(self) -> None:
        snap = self._make_multi_snapshot()
        result = account_snapshot_to_robinhood_positions(snap)

        assert set(result.keys()) == {"AAPL", "MSFT", "TSLA"}

        aapl_dto = result["AAPL"]
        assert isinstance(aapl_dto, RobinhoodPositionDTO)
        assert aapl_dto.ticker == "AAPL"
        assert aapl_dto.shares == pytest.approx(10.0)
        assert aapl_dto.average_cost == pytest.approx(150.0)
        assert aapl_dto.total_dividends == pytest.approx(5.0)

        msft_dto = result["MSFT"]
        assert msft_dto.shares == pytest.approx(5.0)
        assert msft_dto.average_cost == pytest.approx(300.0)
        assert msft_dto.total_dividends == pytest.approx(12.5)

        tsla_dto = result["TSLA"]
        assert tsla_dto.shares == pytest.approx(2.0)
        assert tsla_dto.total_dividends == pytest.approx(0.0)

    def test_quantity_and_dividends_not_swapped(self) -> None:
        """Distinct quantity/dividends values catch an accidental field swap."""
        pos = _make_position(
            symbol="JNJ", quantity=42.0, average_cost=100.0,
            current_price=110.0, dividends_received=7.0,
        )
        snap = AccountSnapshot(
            positions={"JNJ": pos}, buying_power=0.0, total_equity=0.0,
            total_dividends=7.0, fetched_at=datetime.now(timezone.utc),
        )
        dto = account_snapshot_to_robinhood_positions(snap)["JNJ"]
        assert dto.shares == pytest.approx(42.0)
        assert dto.total_dividends == pytest.approx(7.0)
        assert dto.shares != dto.total_dividends

    def test_unknown_cost_and_dividends_stay_unknown_end_to_end(self) -> None:
        """The snapshot keeps an unknown average cost / dividend total as None
        (#1202); the DTO used to turn both back into 0.0, which became a
        "$0.00 avg cost" column and a fabricated "Up 0.00%" advice."""
        pos = PortfolioPosition(
            symbol="UPT", quantity=7.0, average_cost=None, current_price=95.0,
            market_value=665.0, unrealized_pl=None, unrealized_pl_pct=None,
            dividends_received=None, name="UPT Inc.",
        )
        snap = AccountSnapshot(
            positions={"UPT": pos}, buying_power=None, total_equity=None,
            total_dividends=None, fetched_at=datetime.now(timezone.utc),
        )
        dto = account_snapshot_to_robinhood_positions(snap)["UPT"]
        assert dto.shares == pytest.approx(7.0)
        assert dto.average_cost is None
        assert dto.total_dividends is None
        assert dto.true_break_even is None

    def test_empty_positions_returns_empty_dict(self) -> None:
        snap = AccountSnapshot(
            positions={}, buying_power=0.0, total_equity=0.0,
            total_dividends=0.0, fetched_at=datetime.now(timezone.utc),
        )
        assert account_snapshot_to_robinhood_positions(snap) == {}

    def test_none_snapshot_returns_empty_dict(self) -> None:
        assert account_snapshot_to_robinhood_positions(None) == {}

    def test_keys_match_ticker_symbols_exactly(self) -> None:
        snap = self._make_multi_snapshot()
        result = account_snapshot_to_robinhood_positions(snap)
        for symbol, dto in result.items():
            assert symbol == dto.ticker
            assert symbol == symbol.upper()


class TestAutoRefreshLoginLimits:
    """2026-12-21: unattended (non-forced) Tier-3 logins are limited to NYSE
    trading days, not before the scheduled login time, and one failed attempt
    per ET day. Clock pinned through ``_now_utc``; ``_fetch_live_snapshot``
    stubbed; no network, no real login. The state file is per test."""

    MON_0414 = datetime(2026, 12, 21, 9, 14, tzinfo=timezone.utc)   # 04:14 ET, trading day
    MON_0914 = datetime(2026, 12, 21, 14, 14, tzinfo=timezone.utc)  # 09:14 ET
    MON_1014 = datetime(2026, 12, 21, 15, 14, tzinfo=timezone.utc)  # 10:14 ET
    TUE_0914 = datetime(2026, 12, 22, 14, 14, tzinfo=timezone.utc)  # next trading day
    SAT_1200 = datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc)   # Saturday
    XMAS_1200 = datetime(2026, 12, 25, 17, 0, tzinfo=timezone.utc)  # NYSE holiday

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        from unittest.mock import MagicMock
        store = MagicMock()
        store.latest_account_snapshot.return_value = None
        monkeypatch.setattr("data.historical_store.HistoricalStore", lambda **kw: store)
        monkeypatch.setattr("settings.settings.ROBINHOOD_AUTO_REFRESH_ENABLED", True)
        monkeypatch.setattr("settings.settings.ROBINHOOD_SCHEDULED_LOGIN_ENABLED", True)
        monkeypatch.setattr("settings.settings.ROBINHOOD_SCHEDULED_LOGIN_TIME_ET", "08:40")
        monkeypatch.setattr("data.robinhood_portfolio._auto_refresh_state_path",
                            lambda: tmp_path / "rh_auto_refresh_state.json")
        self.cache = tmp_path / "account_snapshot.json"
        monkeypatch.setattr("data.robinhood_portfolio._CACHE_PATH", self.cache)
        _write_cache(_make_snapshot(age_hours=67.0))  # the weekend-stale cache
        self.live = []
        self.live_result = "fail"

        def fake_live():
            self.live.append(1)
            if self.live_result == "fail":
                raise RuntimeError("Robinhood login did not receive approval within 180s.")
            return _make_snapshot(age_hours=0.0)

        monkeypatch.setattr("data.robinhood_portfolio._fetch_live_snapshot", fake_live)
        self.mp = monkeypatch

    def _at(self, when):
        self.mp.setattr("data.robinhood_portfolio._now_utc", lambda: when)
        return fetch_account_snapshot(max_age_hours=20.0)

    def test_no_login_on_a_weekend(self):
        snap = self._at(self.SAT_1200)
        assert self.live == [] and snap.age_hours() > 60  # the stale cache, honestly aged

    def test_no_login_on_an_nyse_holiday(self):
        self._at(self.XMAS_1200)
        assert self.live == []

    def test_no_login_before_the_scheduled_login_time(self):
        self._at(self.MON_0414)
        assert self.live == []

    def test_one_attempt_after_the_scheduled_time_then_held_for_the_day(self):
        self._at(self.MON_0914)
        assert self.live == [1]                     # the one unattended attempt
        self._at(self.MON_1014)
        assert self.live == [1]                     # held: already unanswered today
        self._at(self.TUE_0914)
        assert self.live == [1, 1]                  # a new ET day: allowed again

    def test_a_successful_forced_refresh_clears_the_day(self):
        self._at(self.MON_0914)                     # unattended attempt fails
        self.live_result = "ok"
        self.mp.setattr("data.robinhood_portfolio._now_utc", lambda: self.MON_1014)
        fetch_account_snapshot(force=True)          # the operator's Refresh
        assert self.live == [1, 1]
        self.cache.unlink()
        _write_cache(_make_snapshot(age_hours=30.0))
        self._at(self.MON_1014)                     # unattended allowed again
        assert self.live == [1, 1, 1]

    def test_force_is_never_gated(self):
        self.live_result = "ok"
        self.mp.setattr("data.robinhood_portfolio._now_utc", lambda: self.SAT_1200)
        fetch_account_snapshot(force=True)
        assert self.live == [1]

    def test_without_a_scheduled_login_the_time_rule_is_skipped(self):
        self.mp.setattr("settings.settings.ROBINHOOD_SCHEDULED_LOGIN_ENABLED", False)
        self._at(self.MON_0414)
        assert self.live == [1]

    def test_an_unparseable_scheduled_time_skips_the_time_rule(self):
        self.mp.setattr("settings.settings.ROBINHOOD_SCHEDULED_LOGIN_TIME_ET", "nonsense")
        self._at(self.MON_0414)
        assert self.live == [1]

    def test_calendar_unavailable_fails_closed(self):
        self.mp.setattr("shared.market_hours.is_nyse_trading_day", lambda d: None)
        self._at(self.MON_0914)
        assert self.live == []

    def test_an_unreadable_state_file_never_raises(self, tmp_path):
        (tmp_path / "rh_auto_refresh_state.json").write_text("{not json")
        self._at(self.MON_0914)
        assert self.live == [1]

    def test_the_reason_is_logged(self, caplog):
        with caplog.at_level("INFO", logger="data.robinhood_portfolio"):
            self._at(self.MON_0414)
        assert any("held until the scheduled login at 08:40 ET" in r.getMessage() for r in caplog.records)
