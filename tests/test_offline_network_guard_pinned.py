"""The offline suite's network guard is on for every test, and stays that way.

``tests/_offline_network_guard.py`` fails every non-loopback urllib / requests /
curl_cffi / EDGAR call the way a refused connection does. It used to be a
per-module opt-in (``pytestmark = usefixtures("block_external_network")`` in 29
files), so the next file that reached a vendor by accident, and every module- or
session-scoped fixture and collection-time import, ran against the live network
(``docs/known_issues/offline_suite_hidden_network_2026_11.md``). The root
``conftest.py`` now installs the patches once per process (``pytest_configure``)
and the ``pytest_runtest_setup`` / ``pytest_runtest_teardown`` hooks switch them
per test, before any fixture is built, exempting a test whose closest marker is
``network``.

Four layers pin that:

* pure AST detectors, each with a self-test on both good and bad snippets;
* a repo scan: the root conftest keeps the autouse guard and the install hook,
  no test module re-adds the per-module opt-in, and a module that makes a real
  Yahoo / requests / urlopen call is ``network``-marked;
* behavior checks against the live guard: a non-loopback call fails fast, a
  loopback server still works (also from a thread), the EDGAR layer refuses
  before its throttle and falls through when ``urlopen`` is mocked;
* an end-to-end run of a throwaway test file under the real root conftest that
  proves the ``network`` exemption holds for module-, class- and
  parametrize-level marks, and that the guard is back on afterwards.
"""
from __future__ import annotations

import ast
import functools
import http.server
import os
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from tests import _offline_network_guard as guard

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent
_ROOT_CONFTEST = _REPO_ROOT / "conftest.py"
_GUARD_MODULE = _TESTS_DIR / "_offline_network_guard.py"

# "tests/<file>.py" -> the reviewed reason a real-looking call is safe without a
# ``network`` marker. These three talk to a server on 127.0.0.1 (loopback is
# deliberately not blocked).
LOOPBACK_ALLOWLIST: Dict[str, str] = {
    "tests/test_alerting_ntfy_non_ascii_title.py": "urlopen against a local HTTPServer",
    "tests/test_fmp_client_key_redaction.py": "requests.get against a local HTTPServer",
    "tests/test_urllib_opener_isolation.py": "urlopen('http://127.0.0.1:1/') on purpose",
}

_LIVE_VENDOR_CALLS = frozenset({
    "yf.download", "yf.Ticker", "yf.Tickers",
    "yfinance.download", "yfinance.Ticker", "yfinance.Tickers",
    "requests.get", "requests.post", "requests.put", "requests.request",
    "urllib.request.urlopen", "urlopen",
})
_OPT_IN_FIXTURE = "block_external_network"


# ---------------------------------------------------------------------------
# Pure detectors
# ---------------------------------------------------------------------------
@functools.lru_cache(maxsize=None)
def _tree(source: str) -> ast.AST:
    """Parse once per distinct source: the two repo scans read every test file."""
    return ast.parse(source)


def find_redundant_optins(source: str) -> List[Tuple[int, str]]:
    """``(lineno, what)`` of each per-module opt-in to the guard: a
    ``usefixtures("block_external_network")`` mark or an import of that fixture."""
    found: List[Tuple[int, str]] = []
    for node in ast.walk(_tree(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "usefixtures"
                and any(isinstance(a, ast.Constant) and a.value == _OPT_IN_FIXTURE
                        for a in node.args)):
            found.append((node.lineno, "usefixtures"))
        elif isinstance(node, ast.ImportFrom) and any(
                alias.name == _OPT_IN_FIXTURE for alias in node.names):
            found.append((node.lineno, "import"))
    return sorted(found)


def find_live_vendor_calls(source: str) -> List[Tuple[int, str]]:
    """``(lineno, dotted name)`` of each call that would reach Yahoo / a URL."""
    found: List[Tuple[int, str]] = []
    for node in ast.walk(_tree(source)):
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name in _LIVE_VENDOR_CALLS:
                found.append((node.lineno, name))
    return sorted(found)


def has_network_marker(source: str) -> bool:
    """True when the module spells ``pytest.mark.network`` anywhere (a
    ``pytestmark``, a class or function decorator, a parametrize mark)."""
    return any(
        isinstance(node, ast.Attribute) and ast.unparse(node) == "pytest.mark.network"
        for node in ast.walk(_tree(source))
    )


def _called_attrs(fn: ast.AST) -> set:
    return {
        node.func.attr
        for node in ast.walk(fn)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


def _hookimpl_kwargs(fn: ast.AST) -> Dict[str, object]:
    """Keyword arguments of the ``@pytest.hookimpl(...)`` decorator, if any."""
    for deco in getattr(fn, "decorator_list", []):
        if isinstance(deco, ast.Call) and ast.unparse(deco.func) == "pytest.hookimpl":
            return {kw.arg: getattr(kw.value, "value", None) for kw in deco.keywords}
    return {}


def conftest_guard_problems(source: str) -> List[str]:
    """What the root conftest is missing: the process-wide ``install`` hook, a
    ``tryfirst`` ``pytest_runtest_setup`` that consults ``_network_allowed`` and
    flips the flag BEFORE any fixture (a ``network`` test's module-scoped
    fixture is built before any function-scoped autouse fixture), and a
    ``pytest_runtest_teardown`` that turns it back on."""
    problems: List[str] = []
    tree = _tree(source)
    funcs = {
        n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    configure = funcs.get("pytest_configure")
    if configure is None or "install" not in _called_attrs(configure):
        problems.append("pytest_configure does not call <guard>.install()")
    setup = funcs.get("pytest_runtest_setup")
    if setup is None or not {"_network_allowed", "set_active"} <= _called_attrs(setup):
        problems.append("pytest_runtest_setup does not call _network_allowed(...) and set_active(...)")
    elif _hookimpl_kwargs(setup).get("tryfirst") is not True:
        problems.append("pytest_runtest_setup is not @pytest.hookimpl(tryfirst=True) (fixtures would run first)")
    teardown = funcs.get("pytest_runtest_teardown")
    if teardown is None or "set_active" not in _called_attrs(teardown):
        problems.append("pytest_runtest_teardown does not call set_active(...) to turn the guard back on")
    for fn in tree.body:
        if (isinstance(fn, ast.FunctionDef) and fn.name.startswith("_offline_network_guard")
                and "monkeypatch" in {a.arg for a in fn.args.args}):
            problems.append(f"{fn.name} requests monkeypatch (changes autouse teardown order)")
    return problems


def guard_module_problems(source: str) -> List[str]:
    """``_network_allowed`` must read the closest ``network`` marker."""
    tree = _tree(source)
    for fn in tree.body:
        if isinstance(fn, ast.FunctionDef) and fn.name == "_network_allowed":
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "get_closest_marker"
                        and [a.value for a in node.args if isinstance(a, ast.Constant)] == ["network"]):
                    return []
            return ['_network_allowed does not call get_closest_marker("network")']
    return ["_network_allowed is missing"]


# ---------------------------------------------------------------------------
# Detector self-tests
# ---------------------------------------------------------------------------
def test_detector_flags_redundant_optins():
    src = (
        "import pytest\n"
        "from tests._offline_network_guard import block_external_network  # noqa\n"
        'pytestmark = pytest.mark.usefixtures("block_external_network")\n'
        '@pytest.mark.usefixtures("block_external_network")\n'
        "class TestX:\n"
        "    pass\n"
    )
    assert find_redundant_optins(src) == [(2, "import"), (3, "usefixtures"), (4, "usefixtures")]
    clean = (
        "import pytest\n"
        'pytestmark = pytest.mark.usefixtures("other_fixture")\n'
        "from tests._offline_network_guard import blocked_external_network\n"
    )
    assert find_redundant_optins(clean) == []


def test_detector_flags_live_vendor_calls_and_network_markers():
    src = (
        "import yfinance as yf, requests\n"
        "def helper():\n"
        "    yf.download('SPY')\n"
        "    return requests.get('http://x'), yf.Ticker('A')\n"
        "def mocked():\n"
        "    patch('requests.get')\n"
        "    requests.get.return_value = 1\n"
    )
    assert find_live_vendor_calls(src) == [(3, "yf.download"), (4, "requests.get"), (4, "yf.Ticker")]
    assert not has_network_marker(src)
    assert has_network_marker("import pytest\npytestmark = pytest.mark.network\n")
    assert has_network_marker("import pytest\n@pytest.mark.network\ndef test_a():\n    pass\n")
    assert not has_network_marker("import pytest\n@pytest.mark.slow\ndef test_a():\n    pass\n")


_GOOD_CONFTEST = textwrap.dedent(
    """
    import pytest
    def pytest_configure(config):
        from tests import _offline_network_guard
        _offline_network_guard.install()
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_setup(item):
        from tests import _offline_network_guard as guard
        guard.set_active(not guard._network_allowed(item))
    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_teardown(item, nextitem):
        try:
            yield
        finally:
            from tests import _offline_network_guard as guard
            guard.set_active(True)
    """
)


def test_detector_validates_the_conftest_guard():
    assert conftest_guard_problems(_GOOD_CONFTEST) == []
    # no install hook
    no_hook = _GOOD_CONFTEST.replace("_offline_network_guard.install()", "pass")
    assert conftest_guard_problems(no_hook) == ["pytest_configure does not call <guard>.install()"]
    # setup hook never consults the marker predicate
    no_pred = _GOOD_CONFTEST.replace("guard._network_allowed(item)", "False")
    assert any("pytest_runtest_setup" in p for p in conftest_guard_problems(no_pred))
    # not tryfirst: a network test's module-scoped fixture would be built first
    late = _GOOD_CONFTEST.replace("(tryfirst=True)", "()")
    assert any("tryfirst" in p for p in conftest_guard_problems(late))
    # an autouse fixture instead of the hook (function-scoped: too late for module fixtures)
    as_fixture = _GOOD_CONFTEST.replace(
        "@pytest.hookimpl(tryfirst=True)\ndef pytest_runtest_setup(item):",
        "@pytest.fixture(autouse=True)\ndef pytest_runtest_setup_fixture(item):",
    )
    assert any("pytest_runtest_setup" in p for p in conftest_guard_problems(as_fixture))
    # guard never turned back on
    no_reset = _GOOD_CONFTEST.replace("guard.set_active(True)", "pass")
    assert any("pytest_runtest_teardown" in p for p in conftest_guard_problems(no_reset))


def test_detector_validates_the_predicate_reads_the_closest_network_marker():
    good = 'def _network_allowed(node):\n    return node.get_closest_marker("network") is not None\n'
    assert guard_module_problems(good) == []
    wrong = 'def _network_allowed(node):\n    return node.get_closest_marker("slow") is not None\n'
    assert guard_module_problems(wrong)
    assert guard_module_problems("x = 1\n") == ["_network_allowed is missing"]


# ---------------------------------------------------------------------------
# Repo scans
# ---------------------------------------------------------------------------
def test_root_conftest_keeps_the_process_wide_guard():
    assert conftest_guard_problems(_ROOT_CONFTEST.read_text(encoding="utf-8")) == []


def test_guard_module_predicate_reads_the_closest_network_marker():
    assert guard_module_problems(_GUARD_MODULE.read_text(encoding="utf-8")) == []


def test_no_test_module_opts_in_to_the_guard_by_hand():
    offenders = []
    for path in sorted(_TESTS_DIR.rglob("*.py")):
        if path in (_GUARD_MODULE, Path(__file__).resolve()):
            continue
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for lineno, what in find_redundant_optins(path.read_text(encoding="utf-8")):
            offenders.append(f"{rel}:{lineno} ({what})")
    assert not offenders, (
        "the root conftest already guards every test; a per-module opt-in is "
        "redundant (and hides the next module that forgot it):\n  " + "\n  ".join(offenders)
    )


def test_modules_that_make_live_vendor_calls_are_network_marked():
    offenders = []
    seen_allowlisted = set()
    for path in sorted(_TESTS_DIR.rglob("test_*.py")):
        if path == Path(__file__).resolve():
            continue
        rel = path.relative_to(_REPO_ROOT).as_posix()
        source = path.read_text(encoding="utf-8")
        calls = find_live_vendor_calls(source)
        if not calls:
            continue
        if rel in LOOPBACK_ALLOWLIST:
            seen_allowlisted.add(rel)
            continue
        if has_network_marker(source):
            continue
        offenders.append(f"{rel}: " + ", ".join(f"{n} (line {ln})" for ln, n in calls))
    assert not offenders, (
        "these modules make a real Yahoo / requests / urlopen call but carry no "
        "pytest.mark.network, so the root guard would fail them (or, worse, a "
        "mock slipped and they hit the network):\n  " + "\n  ".join(offenders)
    )
    stale = set(LOOPBACK_ALLOWLIST) - seen_allowlisted
    assert not stale, f"allowlist entries with no matching call (remove them): {sorted(stale)}"


# ---------------------------------------------------------------------------
# The predicate (pure)
# ---------------------------------------------------------------------------
class _Node:
    def __init__(self, *marks: str):
        self._marks = set(marks)

    def get_closest_marker(self, name):
        return object() if name in self._marks else None


def test_network_allowed_follows_the_closest_network_marker():
    assert guard._network_allowed(_Node("network")) is True
    assert guard._network_allowed(_Node("network", "slow")) is True
    assert guard._network_allowed(_Node("slow")) is False
    assert guard._network_allowed(_Node()) is False


# ---------------------------------------------------------------------------
# Behavior against the live guard (this module is not network-marked, so the
# guard is ON for every test below)
# ---------------------------------------------------------------------------
def test_guard_is_active_for_an_ordinary_test():
    assert guard.is_active() is True


def test_non_loopback_urlopen_fails_fast_as_a_refused_connection():
    start = time.monotonic()
    with pytest.raises(urllib.error.URLError) as excinfo:
        urllib.request.urlopen("http://example.com/", timeout=5)  # nosec B310 - blocked by the guard
    assert isinstance(excinfo.value.reason, ConnectionRefusedError)
    assert time.monotonic() - start < 2.0


def test_non_loopback_requests_fails_fast_as_a_connection_error():
    import requests

    start = time.monotonic()
    with pytest.raises(requests.exceptions.ConnectionError):
        requests.get("http://example.com/", timeout=5)
    assert time.monotonic() - start < 2.0


def test_non_loopback_curl_cffi_fails_fast_as_a_connection_error():
    curl_cffi = pytest.importorskip("curl_cffi")
    from curl_cffi.requests import exceptions as cr_exc

    start = time.monotonic()
    with pytest.raises(cr_exc.ConnectionError):
        curl_cffi.requests.Session().get("http://example.com/", timeout=5)
    assert time.monotonic() - start < 2.0


def test_non_loopback_call_from_a_spawned_thread_is_blocked_too():
    outcome: list = []

    def _worker():
        try:
            urllib.request.urlopen("http://example.com/", timeout=5)  # nosec B310 - blocked
            outcome.append("reached the network")
        except urllib.error.URLError as exc:
            outcome.append(type(exc.reason).__name__)

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=10)
    assert outcome == ["ConnectionRefusedError"]


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server API
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence
        pass


@pytest.fixture
def loopback_url():
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_loopback_server_still_works_through_urllib_and_requests(loopback_url):
    import requests

    # ProxyHandler({}) / trust_env=False: an HTTP(S)_PROXY in the environment
    # must not turn this loopback request into a proxy request.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(loopback_url, timeout=5) as response:
        assert response.read() == b"ok"
    with requests.Session() as session:
        session.trust_env = False
        assert session.get(loopback_url, timeout=5).content == b"ok"


class _Reached(Exception):
    pass


class _TripwireHandler(urllib.request.HTTPHandler):
    """Raises when a request gets past the guard, with no network involved."""

    def http_open(self, req):
        raise _Reached(req.full_url)


def test_flag_switches_the_wrappers_without_unpatching():
    opener = urllib.request.OpenerDirector()
    opener.add_handler(_TripwireHandler())
    with pytest.raises(urllib.error.URLError):  # guard on: refused before the handler
        opener.open("http://example.com/", timeout=5)
    with guard.allowed_external_network():
        assert guard.is_active() is False
        with pytest.raises(_Reached):  # guard off: the request reaches the handler
            opener.open("http://example.com/", timeout=5)
    assert guard.is_active() is True
    with guard.allowed_external_network():
        with guard.blocked_external_network():
            assert guard.is_active() is True
        assert guard.is_active() is False
    assert guard.is_active() is True


def test_edgar_is_refused_before_its_throttle(monkeypatch):
    import data.edgar_fundamentals as edgar

    def _boom():
        raise AssertionError("the blocked EDGAR call reached _throttle()")

    monkeypatch.setattr(edgar, "_throttle", _boom)
    with pytest.raises(urllib.error.URLError) as excinfo:
        edgar._http_get("https://www.sec.gov/files/company_tickers.json")
    assert isinstance(excinfo.value.reason, ConnectionRefusedError)


def test_edgar_falls_through_to_the_real_fetch_when_urlopen_is_mocked(monkeypatch):
    """tests/test_edgar_fundamentals.py drives the real ``_http_get`` (throttle,
    429 cooldown) against a mocked ``urlopen``; the guard must not pre-empt it."""
    import data.edgar_fundamentals as edgar

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"ok": true}'

    seen = []
    monkeypatch.setattr(edgar, "_throttle", lambda: seen.append("throttled"))
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _Response())
    assert edgar._http_get("https://www.sec.gov/files/company_tickers.json") == b'{"ok": true}'
    assert seen == ["throttled"]


# ---------------------------------------------------------------------------
# End to end under the real root conftest
# ---------------------------------------------------------------------------
_PROBE = '''
import pytest
from tests import _offline_network_guard as guard

def test_unmarked_is_guarded():
    assert guard.is_active() is True

@pytest.mark.network
def test_function_mark_is_exempt():
    assert guard.is_active() is False

@pytest.mark.network
class TestClassMark:
    def test_inherits_the_class_mark(self):
        assert guard.is_active() is False

class TestUnmarkedClass:
    def test_is_guarded(self):
        assert guard.is_active() is True

@pytest.mark.parametrize("n", [pytest.param(1, marks=pytest.mark.network), 2])
def test_param_mark_only_exempts_its_own_case(n):
    assert guard.is_active() is (n != 1)

def test_guard_is_back_on_after_the_exempt_tests():
    assert guard.is_active() is True

def test_installed_once_before_any_test():
    assert guard._INSTALLED is True

# A module-scoped fixture is built before any function-scoped autouse fixture:
# the exemption must already hold when it is built for a network test.
@pytest.fixture(scope="module")
def built_state():
    return guard.is_active()

@pytest.mark.network
def test_module_fixture_of_a_network_test_is_built_unguarded(built_state):
    assert built_state is False
'''


def test_network_exemption_holds_for_function_class_and_param_marks_end_to_end(tmp_path):
    probe = tmp_path / "test_probe_network_exemption.py"
    probe.write_text(_PROBE, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_REPO_ROOT)] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else [])
    )
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_XDIST_WORKER", None)
    env.pop("PYTEST_CURRENT_TEST", None)
    result = subprocess.run(
        [
            sys.executable, "-m", "pytest", str(probe),
            "-p", "conftest", "-p", "no:cacheprovider", "-p", "no:xdist",
            "-o", "markers=network: real network", "--rootdir", str(tmp_path),
            "-c", os.devnull, "-q", "--no-header", "-p", "no:randomly",
        ],
        cwd=str(tmp_path), env=env, capture_output=True, text=True, timeout=180,
    )
    assert result.returncode == 0, result.stdout[-3000:] + result.stderr[-2000:]
    assert "9 passed" in result.stdout, result.stdout[-2000:]
