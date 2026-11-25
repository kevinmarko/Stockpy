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

What it blocks, in two layers, all failing *immediately, the way a blocked
network fails*, so the code under test takes the same degrade-to-NaN/empty
path it takes offline: the test's output is identical to the offline run,
minus the wait.

1. Client libraries, by request URL. ``urllib`` raises
   ``URLError(ConnectionRefusedError)``, ``requests`` raises
   ``requests.exceptions.ConnectionError``, ``curl_cffi`` (what ``yfinance``
   runs on, and which bypasses ``socket``) raises
   ``curl_cffi.requests.exceptions.ConnectionError`` and ``httpx`` (the
   anthropic / openai / google-genai SDKs, ``api/data_api.py``,
   ``api/ws_api.py``) raises ``httpx.ConnectError`` from
   ``HTTPTransport.handle_request`` / ``AsyncHTTPTransport.handle_async_request``.
   httpx is not imported at pytest startup (it costs ~0.1 s per process), so
   :class:`_PatchHttpxOnImport`, a ``sys.meta_path`` finder, patches it the
   moment anything first imports it, whenever that is (or at install, when it
   is already loaded). EDGAR is refused one layer higher, in
   ``data.edgar_fundamentals._http_get`` before its throttle, so a blocked call
   also spends none of the 0.15 s-per-attempt spacing sleep or the
   cross-worker ``edgar.state`` lock.
2. Sockets. ``socket.socket.connect`` raises ``ConnectionRefusedError`` and
   ``connect_ex`` returns ``ECONNREFUSED`` for an ``AF_INET`` / ``AF_INET6``
   socket whose destination is external. ``socket.socket`` is a Python
   subclass of ``_socket.socket``, so this one class attribute catches every
   client built on it: ``socket.create_connection``, ``http.client``, urllib3,
   ``ssl.SSLSocket`` (its ``_real_connect`` calls ``super().connect``),
   ``smtplib`` (``alerting_mcp/notifier.py``, ``observability/alerts.py``),
   asyncio's selector loop (``sock_connect`` -> ``sock.connect``) and so
   ``asyncio.open_connection`` / anyio / httpx's async path. ``AF_UNIX`` and
   other families always pass through.

"Loopback" (allowed) is a ``127.0.0.0/8``, ``::1``, IPv4-mapped
``::ffff:127.x`` or unspecified (``0.0.0.0`` / ``::``) address, or one of the
names in ``_LOOPBACK_HOSTS`` (``localhost``, ``testserver``), so tests that
talk to an in-process or local server are unaffected. One exception at the
socket layer: a loopback address whose port is that of a proxy configured in
``HTTPS_PROXY`` / ``HTTP_PROXY`` / ``ALL_PROXY`` (either case, read at call
time) is external, because every proxied request -- to any host -- connects
there (a sandbox egress proxy listens on ``127.0.0.1``). Nothing about a
proxy URL, credentials included, is ever logged or put in an error.
A test that installs its own mock (``monkeypatch.setattr(..._http_get, ...)``,
a fake provider, a mocked ``urllib.request.urlopen``, its own
``socket.socket.connect``) still wins, because its patch replaces ours.

Still NOT covered: a socket created from ``_socket.socket`` directly (not
through ``socket.socket``); native clients that open their own sockets in C
(libcurl outside the ``curl_cffi`` ``Session.request`` wrapper, grpc C-core);
uvloop (its loop connects in C); a Windows proactor loop (``ConnectEx``);
datagram ``sendto`` without ``connect``; DNS lookups (``getaddrinfo`` runs
before ``connect``); and subprocesses, which do not inherit the patches
(a child pytest under the root conftest installs its own).

Ad-hoc use (no pytest fixture machinery): ``with blocked_external_network():``
forces the guard on for a block, ``with allowed_external_network():`` forces it
off. A test that genuinely needs the live network carries
``@pytest.mark.network`` (deselected from the offline gate); nothing else
should opt in or out.
"""
from __future__ import annotations

import contextlib
import errno
import functools
import importlib.abc
import ipaddress
import os
import socket
import sys
import threading
import urllib.error
import urllib.request
from urllib.parse import urlparse, urlsplit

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


def _is_loopback_host(host) -> bool:
    """True for a loopback / unspecified IP literal (IPv4-mapped included) or a
    name in ``_LOOPBACK_HOSTS``. Never resolves a name (that would be DNS)."""
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    host = host.strip("[]").lower()
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_loopback or ip.is_unspecified


def _is_loopback(url) -> bool:
    return _is_loopback_host(_host_of(url))


_PROXY_ENV_VARS = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")
_PROXY_DEFAULT_PORTS = {"http": 80, "https": 443, "socks": 1080, "socks4": 1080,
                        "socks4a": 1080, "socks5": 1080, "socks5h": 1080}


def _proxy_endpoints() -> set:
    """``{(host, port)}`` of every proxy configured in the environment, read
    now (so ``monkeypatch.setenv`` counts). A value without a scheme is taken as
    ``http://``; a missing port is the scheme's default. Unparseable values are
    skipped. Credentials in the URL are discarded, never returned or logged."""
    endpoints = set()
    for name in _PROXY_ENV_VARS:
        for key in (name, name.lower()):
            value = (os.environ.get(key) or "").strip()
            if not value:
                continue
            if "://" not in value:
                value = "http://" + value
            try:
                parts = urlsplit(value)
                host = (parts.hostname or "").lower()
                port = parts.port or _PROXY_DEFAULT_PORTS.get(parts.scheme.lower())
            except ValueError:
                continue
            if host and port:
                endpoints.add((host, int(port)))
    return endpoints


def _is_external_address(address) -> bool:
    """For an ``AF_INET`` / ``AF_INET6`` ``connect`` address ``(host, port)`` or
    ``(host, port, flowinfo, scope_id)``: True unless it is loopback and not a
    configured proxy's endpoint. A loopback destination on a loopback proxy's
    port counts as that proxy whatever spelling either side uses
    (``localhost`` vs ``127.0.0.1`` vs ``::1``)."""
    if not isinstance(address, tuple) or len(address) < 2:
        return False  # not an INET address: let the real connect reject it
    host, port = address[0], address[1]
    if not _is_loopback_host(host):
        return True
    for proxy_host, proxy_port in _proxy_endpoints():
        if proxy_port == port and _is_loopback_host(proxy_host):
            return True
    return False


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
    """Patch urllib / requests / curl_cffi / httpx / the EDGAR fetch / socket
    connects once per process. Idempotent and thread-safe. The wrappers consult
    ``_ACTIVE``; nothing is ever unpatched."""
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
        _install_httpx()
        _install_socket()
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


def _install_socket() -> None:
    # Every INET client built on ``socket.socket`` (create_connection, urllib3,
    # SSLSocket, smtplib, asyncio's selector sock_connect, anyio, httpx).
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    inet = (socket.AF_INET, socket.AF_INET6)

    def connect(self, address):
        if _ACTIVE and self.family in inet and _is_external_address(address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, _REFUSED)
        return real_connect(self, address)

    def connect_ex(self, address):
        if _ACTIVE and self.family in inet and _is_external_address(address):
            return errno.ECONNREFUSED
        return real_connect_ex(self, address)

    connect.__doc__ = real_connect.__doc__
    connect_ex.__doc__ = real_connect_ex.__doc__
    socket.socket.connect = connect  # type: ignore[method-assign]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign]


_HTTPX_PATCHED = False


def _patch_httpx(httpx) -> None:
    """Wrap httpx's two real transports (idempotent). The request URL is the
    real destination even through a proxy, so the plain loopback rule applies."""
    global _HTTPX_PATCHED
    if _HTTPX_PATCHED:
        return
    real_handle = httpx.HTTPTransport.handle_request
    real_handle_async = httpx.AsyncHTTPTransport.handle_async_request

    def handle_request(self, request):
        if _ACTIVE and not _is_loopback_host(request.url.host):
            raise httpx.ConnectError(_REFUSED, request=request)
        return real_handle(self, request)

    async def handle_async_request(self, request):
        if _ACTIVE and not _is_loopback_host(request.url.host):
            raise httpx.ConnectError(_REFUSED, request=request)
        return await real_handle_async(self, request)

    httpx.HTTPTransport.handle_request = handle_request  # type: ignore[method-assign]
    httpx.AsyncHTTPTransport.handle_async_request = handle_async_request  # type: ignore[method-assign]
    _HTTPX_PATCHED = True


class _PatchHttpxOnImport(importlib.abc.MetaPathFinder):
    """Patches httpx right after its first import, so the guard costs nothing
    in a process that never imports it. ``find_spec`` asks the finders behind
    it for the real spec and wraps that spec's (per-import) loader so that
    ``exec_module`` patches the freshly executed package; it then takes itself
    off ``sys.meta_path``. Every other name returns None at once."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "httpx" or _HTTPX_PATCHED:
            return None
        spec = None
        for finder in list(sys.meta_path):
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(fullname, path, target)
            if spec is not None:
                break
        if spec is None or spec.loader is None or not hasattr(spec.loader, "exec_module"):
            return spec
        real_exec = spec.loader.exec_module

        def exec_module(module):
            real_exec(module)
            try:
                _patch_httpx(module)
            finally:
                _remove_httpx_finder()

        spec.loader.exec_module = exec_module
        return spec


def _remove_httpx_finder() -> None:
    sys.meta_path[:] = [f for f in sys.meta_path if not isinstance(f, _PatchHttpxOnImport)]


def _install_httpx() -> None:
    if "httpx" in sys.modules:
        _patch_httpx(sys.modules["httpx"])
        return
    if not any(isinstance(f, _PatchHttpxOnImport) for f in sys.meta_path):
        sys.meta_path.insert(0, _PatchHttpxOnImport())
