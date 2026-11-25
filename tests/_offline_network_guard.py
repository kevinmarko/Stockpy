"""The offline suite's network guard: one process-wide install, consulted per test.

Why this exists (2026-11-24 offline-suite sweep): several tests in the offline
suite (``-m "not network and not slow"``) called live vendors they never meant
to -- SEC EDGAR (``data/edgar_fundamentals.py``, reached from
``ProcessingEngine.calculate_fundamental_metrics`` through the default-on
``SNEQR_LIVE_QUALITY_FACTS_ENABLED``), Yahoo (``yfinance``, reached through
``HistoricalStore`` / ``data/market_data.py``), Wikipedia (``universe_engine``)
and ntfy.sh. Where the egress proxy lets a host through they got REAL data
(a 0.8 MB ``company_tickers.json`` plus a ~4 MB companyfacts file per ticker),
so the result depended on the network and the clock; where it does not, each
call cost a timeout. The first fix was a per-module opt-in
(``pytestmark = usefixtures("block_external_network")`` in 29 files); that is
a trap, because the next test file that reaches a vendor by accident forgets
the opt-in, and a module- or session-scoped fixture or a collection-time import
never saw the fixture at all. The guard is therefore ON for every test.

How it is wired (root ``conftest.py``):

* ``pytest_configure`` calls :func:`install` once per process (the xdist
  controller and every worker), so collection-time imports and module- or
  session-scoped fixtures are covered. The patches are never undone; they are
  switched by the module-level ``_ACTIVE`` flag, which every wrapper reads at
  call time. The flag is global, not thread-local, so a thread a test spawns is
  blocked too.
* The root conftest's ``pytest_runtest_setup`` hook (``tryfirst``) sets
  ``_ACTIVE`` for each test BEFORE any of its fixtures are built: False when the
  test's closest ``network`` marker exists (:func:`_network_allowed` --
  ``get_closest_marker`` also sees class-, module- and parametrize-level marks),
  True otherwise; ``pytest_runtest_teardown`` turns it back on once the test and
  its finalizers are done. It is a hook rather than an autouse fixture because a
  ``network`` test's module-scoped fixture (a Yahoo download built once for the
  file) is set up before any function-scoped autouse fixture, so a fixture could
  not exempt it; nor does it request ``monkeypatch`` (asking for it there would
  instantiate it before the other autouse fixtures and change their teardown
  order, see the note on ``_block_real_faiss_in_pytest_process`` in the root
  conftest).

What it blocks: every non-loopback HTTP request made through the three client
libraries the vendors use fails *immediately, the way a blocked network fails*
-- ``urllib`` raises ``URLError(ConnectionRefusedError)``, ``requests`` raises
``requests.exceptions.ConnectionError`` and ``curl_cffi`` (what ``yfinance``
runs on, and which bypasses ``socket``) raises
``curl_cffi.requests.exceptions.ConnectionError``. Those are the exact errors
those libraries raise against a refused connection, so the code under test
takes the same degrade-to-NaN/empty path it takes offline: the test's output is
identical to the offline run, minus the wait. EDGAR is refused one layer
higher, in ``data.edgar_fundamentals._http_get`` before its throttle, so a
blocked call also spends none of the 0.15 s-per-attempt spacing sleep or the
cross-worker ``edgar.state`` lock. Loopback hosts (``127.*``, ``localhost``,
``::1``, ``testserver``) pass through, so tests that talk to an in-process or
local server are unaffected. A test that installs its own mock
(``monkeypatch.setattr(..._http_get, ...)``, a fake provider, a mocked
``urllib.request.urlopen``) still wins, because its patch replaces ours.

Raw ``socket.connect`` is deliberately NOT blocked (phase 2): it would turn a
``ProxyError`` into a ``ConnectionRefusedError`` wherever ``HTTPS_PROXY`` is
set, and none of the observed offenders needs it.

Ad-hoc use (no pytest fixture machinery): ``with blocked_external_network():``
forces the guard on for a block, ``with allowed_external_network():`` forces it
off. A test that genuinely needs the live network carries
``@pytest.mark.network`` (deselected from the offline gate); nothing else
should opt in or out.
"""
from __future__ import annotations

import contextlib
import functools
import threading
import urllib.error
import urllib.request
from urllib.parse import urlparse

import pytest

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "testserver"})

# Read by every wrapper at call time. Module-level and global on purpose (see
# the module docstring): a worker thread spawned by a test sees the same flag.
_ACTIVE = True
_INSTALLED = False
_INSTALL_LOCK = threading.Lock()
# urllib.request.urlopen as it was at install time; the EDGAR wrapper only
# refuses while this is still what ``urllib.request.urlopen`` resolves to.
_REAL_URLOPEN = None

_REFUSED = "Connection refused (offline network guard)"


def _host_of(url) -> str:
    try:
        return (urlparse(str(getattr(url, "full_url", url))).hostname or "").lower()
    except Exception:  # noqa: BLE001 - an unparseable URL is not loopback
        return ""


def _is_loopback(url) -> bool:
    host = _host_of(url)
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


def _network_allowed(node) -> bool:
    """True when this test may use the real network: its closest ``network``
    marker exists. ``get_closest_marker`` walks the item, its class and its
    module, and the item carries its own parametrize marks, so a ``network``
    mark at any of those levels counts. Pure: no pytest state beyond ``node``."""
    return node.get_closest_marker("network") is not None


def is_active() -> bool:
    return _ACTIVE


def set_active(active: bool) -> bool:
    """Switch the guard on or off; returns the previous state. Used by the root
    conftest's runtest hooks and by the context managers below."""
    global _ACTIVE
    previous = _ACTIVE
    _ACTIVE = bool(active)
    return previous


@contextlib.contextmanager
def blocked_external_network():
    """Force the guard ON inside the block (installing it if this process has
    not yet), restoring the previous state afterwards. Needs no ``monkeypatch``,
    so a module- or session-scoped fixture can use it."""
    install()
    previous = set_active(True)
    try:
        yield
    finally:
        set_active(previous)


@contextlib.contextmanager
def allowed_external_network():
    """Force the guard OFF inside the block, restoring the previous state."""
    previous = set_active(False)
    try:
        yield
    finally:
        set_active(previous)


@pytest.fixture
def block_external_network():
    """Force the guard on for one test (it already is, unless the test is
    ``network``-marked). Kept for a ``network``-marked test that wants a
    section blocked; do NOT use it to opt a normal test in -- that is the
    per-module opt-in this guard replaced."""
    with blocked_external_network():
        yield


def install() -> None:
    """Patch urllib / requests / curl_cffi / the EDGAR fetch once per process.
    Idempotent and thread-safe. The wrappers consult ``_ACTIVE``; nothing is
    ever unpatched."""
    global _INSTALLED, _REAL_URLOPEN
    if _INSTALLED:
        return
    with _INSTALL_LOCK:
        if _INSTALLED:
            return
        _REAL_URLOPEN = urllib.request.urlopen
        _install_urllib()
        _install_edgar()
        _install_requests()
        _install_curl_cffi()
        _INSTALLED = True


def _install_urllib() -> None:
    # urlopen -> OpenerDirector.open (EDGAR, ntfy.sh, ...)
    real_open = urllib.request.OpenerDirector.open

    def _open(self, fullurl, *args, **kwargs):
        if not _ACTIVE or _is_loopback(fullurl):
            return real_open(self, fullurl, *args, **kwargs)
        raise urllib.error.URLError(ConnectionRefusedError(111, _REFUSED))

    urllib.request.OpenerDirector.open = _open  # type: ignore[method-assign]


def _install_edgar() -> None:
    # SEC EDGAR: refuse BEFORE its throttle. ``_http_get`` calls ``_throttle()``
    # first: a real 0.15 s in-process sleep per attempt plus a cross-process
    # file lock that spaces EVERY xdist worker's EDGAR attempts and rewrites
    # ``LOCAL_DATA_ROOT/rate_limits/edgar.state`` (shared by all workers --
    # ``tests/test_scoring_parity_diff.py::test_run_writes_nothing`` snapshots
    # that directory and fails when another worker's attempt lands inside its
    # window). A request that never reaches the host must not spend that
    # budget, so fail here exactly as ``urlopen`` would (``URLError``, which
    # ``get_cik`` and ``fetch_companyfacts`` already degrade on).
    #
    # Refuse ONLY while ``urllib.request.urlopen`` is still the real one. When a
    # test has mocked ``urlopen`` it is exercising the real ``_http_get``
    # (throttle, 429 cooldown) against that mock, and the call never reaches a
    # host, so it must fall through (tests/test_edgar_fundamentals.py).
    try:
        import data.edgar_fundamentals as _edgar
    except ImportError:  # pragma: no cover - EDGAR layer absent
        return

    real_http_get = _edgar._http_get

    @functools.wraps(real_http_get)
    def _http_get(url, *args, **kwargs):
        if _ACTIVE and urllib.request.urlopen is _REAL_URLOPEN and not _is_loopback(url):
            raise urllib.error.URLError(ConnectionRefusedError(111, _REFUSED))
        return real_http_get(url, *args, **kwargs)

    _edgar._http_get = _http_get


def _install_requests() -> None:
    # requests (Wikipedia, ...): Session.request -> HTTPAdapter.send
    try:
        import requests
        import requests.adapters as _adapters
    except ImportError:  # pragma: no cover - requests is a hard dependency
        return

    real_send = _adapters.HTTPAdapter.send

    def _send(self, request, *args, **kwargs):
        if not _ACTIVE or _is_loopback(request.url):
            return real_send(self, request, *args, **kwargs)
        raise requests.exceptions.ConnectionError(_REFUSED, request=request)

    _adapters.HTTPAdapter.send = _send  # type: ignore[method-assign]


def _install_curl_cffi() -> None:
    # curl_cffi (yfinance): native libcurl, never touches ``socket``.
    try:
        from curl_cffi import requests as _cr
        from curl_cffi.requests import exceptions as _cr_exc
    except ImportError:  # pragma: no cover - yfinance's transport, optional here
        return

    real_request = _cr.Session.request

    def _request(self, method, url, *args, **kwargs):
        if not _ACTIVE or _is_loopback(url):
            return real_request(self, method, url, *args, **kwargs)
        raise _cr_exc.ConnectionError(f"Failed to connect: {_REFUSED}")

    _cr.Session.request = _request  # type: ignore[method-assign]
