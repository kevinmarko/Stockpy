"""Opt-in hermetic guard for tests that reach a vendor only BY ACCIDENT.

Why this exists (2026-11-24 offline-suite sweep): several tests in the offline
suite (``-m "not network and not slow"``) called live vendors they never meant
to -- SEC EDGAR (``data/edgar_fundamentals.py``, reached from
``ProcessingEngine.calculate_fundamental_metrics`` through the default-on
``SNEQR_LIVE_QUALITY_FACTS_ENABLED``), Yahoo (``yfinance``, reached through
``HistoricalStore`` / ``data/market_data.py``), Wikipedia (``universe_engine``)
and ntfy.sh. Where the egress proxy lets a host through they got REAL data
(a 0.8 MB ``company_tickers.json`` plus a ~4 MB companyfacts file per ticker),
so the result depended on the network and the clock; where it does not, each
call cost a timeout. The repo's own rule is that tests never touch the network
(``tests/conftest.py::disable_historical_store`` documents the same trap).

What it does: ``block_external_network`` makes every non-loopback HTTP request
made through the three client libraries the vendors use fail *immediately, the
way a blocked network fails* -- ``urllib`` raises
``URLError(ConnectionRefusedError)``, ``requests`` raises
``requests.exceptions.ConnectionError`` and ``curl_cffi`` (what ``yfinance``
runs on, and which bypasses ``socket``) raises
``curl_cffi.requests.exceptions.ConnectionError``. Those are the exact errors
those libraries raise against a refused connection, so the code under test
takes the same degrade-to-NaN/empty path it takes offline: the test's output is
identical to the offline (CI) run, minus the wait. EDGAR is refused one layer
higher, in ``data.edgar_fundamentals._http_get`` before its throttle, so a blocked
call also spends none of the 0.15 s-per-attempt spacing sleep or the cross-worker
``edgar.state`` lock. Loopback hosts
(``127.*``, ``localhost``, ``::1``, ``testserver``) pass through, so tests that
talk to an in-process or local server are unaffected, and a test that installs
its own mock (``monkeypatch.setattr(..._http_get, ...)``, a fake provider)
still wins because its patch runs after this fixture.

Use it from a test module with::

    from tests._offline_network_guard import block_external_network  # noqa: F401  (fixture)
    pytestmark = pytest.mark.usefixtures("block_external_network")

or per class/test with ``@pytest.mark.usefixtures("block_external_network")``. A
module- or session-scoped fixture (no ``monkeypatch`` available) wraps its build
in ``with blocked_external_network():``.

This is a stop-gap per file: the structural fix is one autouse fixture of this
shape in the root ``conftest.py`` (see the sweep report).
"""
from __future__ import annotations

import contextlib
import urllib.error
import urllib.request
from urllib.parse import urlparse

import pytest

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})


def _host_of(url) -> str:
    try:
        return (urlparse(str(getattr(url, "full_url", url))).hostname or "").lower()
    except Exception:  # noqa: BLE001 - an unparseable URL is not loopback
        return ""


def _is_loopback(url) -> bool:
    host = _host_of(url)
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


@contextlib.contextmanager
def blocked_external_network():
    """Context-manager form of ``block_external_network`` for module- or
    session-scoped fixtures, which cannot request the function-scoped
    ``monkeypatch``: ``with blocked_external_network(): <build the fixture>``."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        _install(monkeypatch)
        yield


@pytest.fixture
def block_external_network():
    """Fail every non-loopback urllib / requests / curl_cffi call as a refused
    connection does (see the module docstring). Function-scoped; undone at
    teardown."""
    with blocked_external_network():
        yield


def _install(monkeypatch) -> None:
    # --- urllib (EDGAR, ntfy.sh, ...): urlopen -> OpenerDirector.open ---------
    real_open = urllib.request.OpenerDirector.open

    def _open(self, fullurl, *args, **kwargs):
        if _is_loopback(fullurl):
            return real_open(self, fullurl, *args, **kwargs)
        raise urllib.error.URLError(
            ConnectionRefusedError(111, "Connection refused (block_external_network)")
        )

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _open)

    # --- SEC EDGAR: refuse BEFORE its throttle ---------------------------------
    # ``data/edgar_fundamentals.py::_http_get`` calls ``_throttle()`` first: a real
    # 0.15 s in-process sleep per attempt plus a cross-process file lock that
    # spaces EVERY xdist worker's EDGAR attempts and rewrites
    # ``LOCAL_DATA_ROOT/rate_limits/edgar.state`` (shared by all workers --
    # ``tests/test_scoring_parity_diff.py::test_run_writes_nothing`` snapshots that
    # directory and fails when another worker's attempt lands inside its window).
    # A request that never reaches the host must not spend that budget, so fail
    # here exactly as ``urlopen`` would (``URLError``, which ``get_cik`` and
    # ``fetch_companyfacts`` already degrade on).
    try:
        import data.edgar_fundamentals as _edgar

        def _http_get(url):
            raise urllib.error.URLError(
                ConnectionRefusedError(111, "Connection refused (block_external_network)")
            )

        monkeypatch.setattr(_edgar, "_http_get", _http_get)
    except ImportError:  # pragma: no cover - EDGAR layer absent
        pass

    # --- requests (Wikipedia, ...): Session.request -> HTTPAdapter.send --------
    try:
        import requests
        import requests.adapters as _adapters

        real_send = _adapters.HTTPAdapter.send

        def _send(self, request, *args, **kwargs):
            if _is_loopback(request.url):
                return real_send(self, request, *args, **kwargs)
            raise requests.exceptions.ConnectionError(
                "Connection refused (block_external_network)", request=request
            )

        monkeypatch.setattr(_adapters.HTTPAdapter, "send", _send)
    except ImportError:  # pragma: no cover - requests is a hard dependency
        pass

    # --- curl_cffi (yfinance): native libcurl, never touches ``socket`` -------
    try:
        from curl_cffi import requests as _cr
        from curl_cffi.requests import exceptions as _cr_exc

        real_request = _cr.Session.request

        def _request(self, method, url, *args, **kwargs):
            if _is_loopback(url):
                return real_request(self, method, url, *args, **kwargs)
            raise _cr_exc.ConnectionError(
                "Failed to connect: Connection refused (block_external_network)"
            )

        monkeypatch.setattr(_cr.Session, "request", _request)
    except ImportError:  # pragma: no cover - yfinance's transport, optional here
        pass
