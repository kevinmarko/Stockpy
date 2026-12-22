"""Financial Modeling Prep (FMP) HTTP client — the single network seam every
FMP consumer in this platform goes through.

Why one module, one limiter
---------------------------
The FMP rate limit is **per-account**, not per-concern. Six planned consumers
(fundamentals, quotes, bars, analyst, earnings, macro, insider/sector) share
one budget, so a per-consumer limiter would blow that budget *by construction*
— the same reasoning that keeps ONE module-level GDELT limiter in
``data/sentiment_sources.py`` for both of its consumers, and that makes
``legacy/data/etf_holdings.py`` reuse ``data/edgar_fundamentals._throttle`` instead of
opening a second SEC client.

This module is deliberately thin: base URL, credential, throttle/retry/breaker,
and per-endpoint wrappers that return the **raw parsed JSON**. No pandas, no
key mapping, no unit conversion, no math. Every scale decision lives in the
consumer modules so it can be unit-tested with zero mocking.

Credential handling — ``settings.FMP_API_KEY``, NEVER ``os.environ``
-------------------------------------------------------------------
pydantic-settings' ``env_file=".env"`` populates the ``settings`` singleton
directly; it does **not** also copy the value into the process's real
``os.environ``. An operator whose only source for a key is ``.env`` (the
documented, normal case) therefore gets ``None`` from ``os.environ.get()``,
with no error and no warning — indistinguishable from "this source genuinely
has nothing". ``signals/news_catalyst.py::build_finnhub_client`` got exactly
this wrong and silently produced zero Finnhub documents for six months
(confirmed live 2026-07-29). The read below is a lazy
``from settings import settings`` **inside** the function, matching
``data/sentiment_sources.py::_gdelt_get``, so a test can monkeypatch the
singleton and so import of this module never touches configuration.

Three bounds, not one
---------------------
1. **Minimum spacing** (``FMP_MIN_REQUEST_INTERVAL_SECONDS``) between request
   ISSUANCE, with the lock held **across the sleep**. That is what serializes
   issuance: releasing before sleeping lets every waiting thread compute the
   same gap and wake together — a thundering herd that breaks the limit
   precisely when concurrency is added. ``time.monotonic`` (not
   ``time.time``) so an NTP step cannot make ``elapsed`` go negative and skip
   the delay. This matters here specifically because
   ``data_engine.py`` calls ``get_fundamentals`` under an 8-thread pool.
2. **Bounded retry with exponential backoff** on a 429/5xx ONLY, honouring a
   ``Retry-After`` header when the server sends one. A transport error is
   deliberately NOT retried (an immediate retry of a read timeout just times
   out again at full cost) and a 404 is a bad symbol, not an overloaded host.
3. **Cooldown circuit breaker** — after ``FMP_COOLDOWN_THRESHOLD``
   CONSECUTIVE failed requests (429, 5xx, or transport error alike), FMP calls
   are SKIPPED outright, no sleep and no request, for ``FMP_COOLDOWN_SECONDS``.
   From the caller's side "the host is refusing us" and "the host is not
   answering us" have identical cost and identical remedy, so both count.
   Requiring CONSECUTIVE failures is what keeps one flaky socket from opening
   the cooldown; a single served response clears the run and any open cooldown.

Status-code matrix (implemented in :func:`_fmp_get`)
----------------------------------------------------
=====================================  =======  ==============  ==============================
Condition                              Retry?   Breaker++?      Behaviour
=====================================  =======  ==============  ==============================
429 / 5xx                              yes      yes             retry, then ``FMPUnavailable``
transport error (timeout/DNS/reset)    no       yes             ``FMPUnavailable``
401                                    no       **no**          ``FMPUnavailable``; ERROR once per process
403, or a 200 body that is an          no       **no**          ``FMPUnavailable``; endpoint marked dead
  entitlement/"ACCESS DENIED" error                             for the process; ERROR once per endpoint
402/403/200 "Premium Query Parameter"  no       **no**          ``FMPUnavailable``; only that parameter
  (one VALUE off-plan, e.g. ^VIX)                               value skipped, endpoint stays live
400                                    no       no              ``FMPBadRequest``; never latched, never data
404                                    no       no              ``FMPUnavailable``
200, empty ``[]`` / ``{}``             no       no              returned as-is; callers decide
breaker open / no API key /            —        —               ``FMPRequestSkipped`` (an
  dead endpoint / measured out-of-plan                          ``FMPUnavailable``), ZERO network
  endpoint / job not admitted / EOD cap
=====================================  =======  ==============  ==============================

401 and 403 deliberately do NOT advance the breaker: neither is evidence that
the host is unhealthy, and letting a rejected key or a plan entitlement open a
five-minute cooldown would conflate "we are not allowed" with "FMP is down"
— two conditions with completely different remedies. A 403/entitlement body is
instead latched **per endpoint path** for the remainder of the process, because
a plan entitlement does not change mid-run; every later call to that path
short-circuits with zero network cost. This is the Starter-tier degradation
path: an Ultimate-only endpoint costs exactly one request per process.

Honesty note: FMP's published Starter limit is 300 req/min, but the actual
enforcement semantics (per-key vs. per-IP, burst-tolerant vs. strict) were not
verifiable from this sandbox. The defaults are a conservative choice targeting
~240/min, not a documented contract — which is exactly why they are settings.
``FMP_MIN_REQUEST_INTERVAL_SECONDS=0`` with ``FMP_MAX_RETRIES=0`` and
``FMP_COOLDOWN_THRESHOLD=0`` reproduces un-throttled behaviour exactly.

Verified endpoint paths (base ``https://financialmodelingprep.com/stable``,
all take ``?apikey=``), probed live against a Starter account:
``quote``, ``batch-quote``, ``historical-price-eod/{light,full,
dividend-adjusted,non-split-adjusted}``, ``historical-chart/1hour``,
``profile``, ``shares-float``, ``key-metrics-ttm``, ``ratios-ttm``,
``income-statement-ttm``, ``dividends``, ``price-target-consensus``,
``grades-consensus``, ``earnings``, ``treasury-rates``, ``economic-indicators``,
``insider-trading/statistics``, ``sector-pe-snapshot``,
``sector-performance-snapshot``.

CONSTRAINT #6: ``FMPUnavailable`` is an INTERNAL signal. Callers convert it to
``{}`` / ``[]`` / ``NaN``; it must never escape into the pipeline.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote as _urlquote
from urllib.parse import quote_plus as _urlquote_plus
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared limiter / breaker state (module-level on purpose — see the docstring:
# the budget is per-ACCOUNT, so every consumer must share one clock).
# ---------------------------------------------------------------------------
# Three locks, never held nested, so a stats update or a breaker check during
# another thread's throttle sleep cannot block: `_fmp_spacing_lock` guards the
# spacing clock and IS held across the sleep, deliberately (including the
# cross-process `wait_turn`, which can wait on other processes' turns);
# `_fmp_throttle_lock` guards the breaker counters; `_fmp_state_lock` guards the
# per-process latches and the call counters.
_fmp_spacing_lock = threading.Lock()
_fmp_throttle_lock = threading.Lock()
_fmp_state_lock = threading.Lock()

# Share of one interval of timer lateness a request may be credited (see
# `_fmp_throttle` and `data.cross_process_throttle.slot_stamp`). 0.5 keeps every
# gap >= half an interval (125 ms at 0.25 s): at most 5 requests in any second
# and 241 in any minute, against FMP Starter's 300/min, while covering the
# daemon's measured 66-130 ms of lateness. A fixed algorithm constant, not a
# setting: it bounds how much spacing is forgiven, not the rate.
_FMP_SLOT_CREDIT_FRACTION = 0.5

_fmp_last_request_time: float = 0.0
_fmp_consecutive_failures: int = 0
_fmp_cooldown_until: float = 0.0
_fmp_cooldown_logged: bool = False

# Latched once per process: an ERROR for a rejected key would otherwise repeat
# on every symbol of every cycle, drowning the log in a message whose remedy is
# a single one-time action.
_fmp_auth_error_logged: bool = False
# Endpoint latch keys that returned 403 / an entitlement body. A plan
# entitlement does not change mid-run, so re-asking costs a guaranteed-failing
# request. The key is the path, plus ``?period=<value>`` when the request
# carried a ``period`` parameter (see `_latch_key`): FMP restricts some
# endpoints per parameter (e.g. ``income-statement`` with ``period=quarter``
# while serving the annual statements), and one refused variant must not
# latch the others. A bare-path key still covers every variant.
_fmp_dead_endpoints: set[str] = set()
# Endpoint paths that already answered 404 in this process (log-once).
_fmp_not_found_paths: set[str] = set()
# Request keys ``path?<param>=<value>`` whose parameter VALUE FMP refused as
# outside the plan while serving the endpoint itself. FMP words this refusal
# "Premium Query Parameter: 'Special Endpoint : This value set for 'symbol' is
# not available under your current subscription" (measured 2026-11-20: ``^VIX``
# on ``historical-price-eod/dividend-adjusted``, which serves SPY/AAPL on the
# same account). Only that value is skipped for the process; latching the whole
# endpoint instead sent every later stock's bars to the fallback provider until
# a restart. The endpoint-wide refusal reads "Restricted Endpoint" instead.
_fmp_dead_param_values: set[str] = set()

# Request parameters FMP is known to restrict per plan independently of the
# path. Only these become part of the latch key; symbol/limit/date never do
# (a per-symbol key would re-ask a dead endpoint once per symbol).
_PLAN_RESTRICTED_PARAMS: tuple[str, ...] = ("period",)


def _latch_key(path: str, params: Optional[Dict[str, Any]] = None) -> str:
    """``path`` or ``path?period=quarter`` -- the plan-latch key of one request."""
    extra = [
        f"{name}={params[name]}"
        for name in _PLAN_RESTRICTED_PARAMS
        if params and params.get(name) not in (None, "")
    ]
    return f"{path}?{'&'.join(extra)}" if extra else path

# Per-endpoint operator telemetry. `calls` counts requests actually ISSUED to
# the network; `skipped` counts zero-network short-circuits (no key, dead
# endpoint, open cooldown) — keeping them separate is the whole point, since a
# high `skipped` and a low `calls` is a healthy breaker, not a healthy feed.
_fmp_call_stats: Dict[str, Dict[str, int]] = {}

# EOD price variants FMP exposes. Validated rather than interpolated blind: a
# typo'd variant would otherwise become a 404 against a path we constructed
# ourselves, and the caller would read that as "no data for this symbol".
# NOTE the adjustment semantics, which are the highest-corruption risk in the
# whole FMP integration: `light` and `full` are SPLIT-ONLY, while the incumbent
# yfinance path uses `auto_adjust=True` (split AND dividend adjusted).
# `dividend-adjusted` is the matching variant — see settings.FMP_BARS_ADJUSTMENT.
_EOD_VARIANTS: frozenset[str] = frozenset(
    {"light", "full", "dividend-adjusted", "non-split-adjusted"}
)

# Intraday chart intervals FMP documents. Only `1hour` was probed live against
# the Starter account; the rest are accepted on the documented list alone and
# will surface as a 403/404 through the normal path if the plan excludes them.
_INTRADAY_INTERVALS: frozenset[str] = frozenset(
    {"1min", "5min", "15min", "30min", "1hour", "4hour"}
)

# Case-insensitive markers FMP uses in an entitlement refusal. Matched against
# the PARSED payload (not the raw text) so the check is deterministic and does
# not depend on transport-level encoding; FMP returns these as JSON — either a
# bare string or a small dict such as {"Error Message": "Exclusive Endpoint…"}.
_ACCESS_DENIED_MARKERS: tuple[str, ...] = (
    "access denied",
    "exclusive endpoint",
    "special endpoint",
    "upgrade your plan",
    "not available under your current subscription",
    "premium endpoint",
    "legacy endpoint",
)


class FMPUnavailable(Exception):
    """Raised when an FMP request could not be served.

    Named for the CONDITION (FMP is not serving us this call) rather than for
    any one cause of it: a rejected key, an out-of-plan endpoint, an open
    cooldown, an exhausted retry budget and a read timeout all leave the caller
    with the same fact and the same remedy — fall back, or degrade to NaN.

    CONSTRAINT #6: callers convert this to ``{}`` / ``[]`` / ``NaN``. It never
    escapes into the pipeline.

    ``kind`` (2026-12-01) is a machine-readable cause set by ``_fmp_get``:
    the outage kinds :data:`OUTAGE_KINDS` (``transport``, ``http_429``,
    ``http_5xx``, ``http_402_quota``, ``http_quota``, ``retries_exhausted``)
    or a setup/content kind (``auth_401``, ``entitlement``,
    ``param_value_refused``, ``http_404``, ``unparseable``). None = not set
    (an exception raised outside ``_fmp_get``). Read it through
    :func:`is_outage`.
    """

    def __init__(self, message: str = "", kind: Optional[str] = None) -> None:
        super().__init__(message)
        self.kind = kind


#: ``FMPUnavailable.kind`` values that mean "FMP is not serving us right now"
#: (rate limit, data-usage quota, server error, network) as opposed to a setup
#: problem (bad key, out-of-plan endpoint, bad symbol) that a fallback must not
#: paper over. ``http_quota`` is any response whose short body says
#: "limit reach" (FMP's data-usage / rate-limit wording), whatever its status.
OUTAGE_KINDS: frozenset = frozenset({
    "transport", "http_429", "http_5xx", "http_402_quota", "http_quota", "retries_exhausted",
})

#: ``FMPRequestSkipped.cause`` values that are an outage, not a setup problem.
#: ``byte_budget`` is reserved. The usage meter's local refusals
#: (``not_admitted``, ``local_cap``) and the measured plan table
#: (``not_in_plan``) are deliberately NOT here: a local rule is not an FMP
#: outage, so PR 1's paper-fill fallback never fires on one.
OUTAGE_SKIP_CAUSES: frozenset = frozenset({"cooldown", "byte_budget"})

#: Endpoints this account's plan refuses, each MEASURED on this account
#: (plan §5): skipped with zero network as ``FMPRequestSkipped("not_in_plan")``.
#: Endpoints refused only on FMP's pricing page (no production caller) are
#: listed in docs/FMP_INTEGRATION.md, not here. Add an entry only with a
#: measurement.
NOT_IN_PLAN_PATHS: Dict[str, str] = {
    "batch-quote": "measured: 109 calls, 98% refused on the FMP dashboard",
    "income-statement-ttm": "measured: HTTP 402 latched 2026-11-29 and 2026-11-30",
    "historical-chart/1min": "measured: HTTP 402 on 2026-11-26",
    "historical-sp500-constituent": "measured: refused on the FMP dashboard",
    "historical-sp-500": "measured: refused on the FMP dashboard (old path)",
}


def is_outage(exc: BaseException) -> bool:
    """True when ``exc`` says FMP is temporarily not serving us (429, 5xx,
    transport error, data-usage quota, an open cooldown or a byte-budget
    skip), so a caller may use another source for the same fact.

    False for everything else, including a rejected key (401), an out-of-plan
    endpoint or value, a 404, an unparseable body, a skip for a missing key
    or a dead endpoint, an exception that is not an :class:`FMPUnavailable`
    and one with no ``kind``: those are setup or content problems and stay
    fail-closed. Never raises."""
    try:
        if isinstance(exc, FMPRequestSkipped):
            return getattr(exc, "cause", None) in OUTAGE_SKIP_CAUSES
        if isinstance(exc, FMPNotFound):
            return False
        if isinstance(exc, FMPUnavailable):
            return getattr(exc, "kind", None) in OUTAGE_KINDS
    except Exception:  # noqa: BLE001
        return False
    return False


def outage_kind(exc: BaseException) -> Optional[str]:
    """``exc``'s kind for logs and fill tags (``skip_<cause>`` for a skip),
    or None. Never raises."""
    try:
        if isinstance(exc, FMPRequestSkipped):
            return f"skip_{getattr(exc, 'cause', None)}"
        return getattr(exc, "kind", None)
    except Exception:  # noqa: BLE001
        return None


class FMPRequestSkipped(FMPUnavailable):
    """The request was skipped with ZERO network: no API key, an open
    cooldown, or an endpoint / parameter value latched as out of plan.

    ``cause`` is ``"no_api_key"``, ``"cooldown"``, ``"dead_endpoint"`` or
    ``"dead_param_value"``. Still an ``FMPUnavailable``: every existing handler
    degrades exactly as before. Lets a caller with a per-symbol retry budget
    (``execution/extended_quotes.py``) tell an instant skip from a real failed
    request, so a skip does not burn an attempt.
    """

    def __init__(self, message: str, cause: str) -> None:
        super().__init__(message, kind="skipped")
        self.cause = cause


class FMPBadRequest(FMPUnavailable):
    """HTTP 400 from FMP: a malformed request (bad date, parameter or path).
    Its body is an error, never data. Not an outage (``kind="http_400"`` is
    not in :data:`OUTAGE_KINDS`) and never latched: the latch key ignores
    symbol and date, so one bad request must not switch off an endpoint."""

    def __init__(self, message: str) -> None:
        super().__init__(message, kind="http_400")


class FMPIncompletePages(FMPUnavailable):
    """``historical_eod_full_range(strict=True)``: a follow-up page failed,
    repeated dates without reaching earlier ones, or ``max_requests`` ran out
    before ``from_date``. Nothing gathered is returned (B5: a failed page must
    never read as "history starts here"). Not an outage by itself:
    ``page_error`` keeps the follow-up page's own exception (None when no page
    raised), so a caller can tell an outage or a local refusal on that page
    (``is_outage`` / ``FMPRequestSkipped.cause``) from a malformed answer."""

    def __init__(self, message: str, page_error: Optional[BaseException] = None) -> None:
        super().__init__(message, kind="incomplete_pages")
        self.page_error = page_error


def _strict_page_rows(page: Any, symbol: str, variant: str, which: str) -> List[Dict[str, Any]]:
    """Strict mode: only a literal ``[]`` is FMP's definite empty answer. A
    non-list (``{}``, a dict, ``None``, a string) or a list holding any row
    that is not a dict with a parseable ``YYYY-MM-DD`` date is ``unparseable``:
    never read as "no data" (that would be taken as history ending)."""
    if not isinstance(page, list):
        raise FMPUnavailable(
            f"historical_eod_full_range(strict): {which} page for {symbol} ({variant}) is a "
            f"{type(page).__name__}, not a list", kind="unparseable")
    for row in page:
        d = row.get("date") if isinstance(row, dict) else None
        try:
            ok = isinstance(d, str) and datetime.strptime(d, "%Y-%m-%d") is not None
        except ValueError:
            ok = False
        if not ok:
            raise FMPUnavailable(
                f"historical_eod_full_range(strict): {which} page for {symbol} ({variant}) has a row "
                "with no parseable date", kind="unparseable")
    return page


class FMPNotFound(FMPUnavailable):
    """HTTP 404 from FMP (bad symbol / bad query / wrong path).

    ``repeat`` is True from the second 404 on the same endpoint in this
    process, so a caller that logs the failure can drop it to DEBUG instead of
    repeating the same line every cycle. Still an ``FMPUnavailable``: every
    existing handler degrades exactly as before.
    """

    def __init__(self, message: str, repeat: bool = False) -> None:
        super().__init__(message, kind="http_404")
        self.repeat = repeat


# ---------------------------------------------------------------------------
# Credential redaction.
#
# FMP takes its key as a QUERY PARAMETER (``?apikey=...``), so any exception
# text that quotes the request URL carries the secret. ``requests`` does
# exactly that: a ConnectionError stringifies as
# ``HTTPSConnectionPool(host=..., port=443): Max retries exceeded with url:
# /stable/quote?symbol=AAPL&apikey=<KEY> (Caused by NewConnectionError(...))``.
# Callers log the FMPUnavailable text (and the CompositeProvider chain logs it
# again), and ``LOCAL_DATA_ROOT/logs/investyo.log`` is served to LLM clients by
# the ``read_platform_logs`` MCP tool, so an unredacted message is a credential
# leak. Every message this module builds from an exception goes through
# ``_redact_secrets``.
# ---------------------------------------------------------------------------
_REDACTED = "***"
# ``apikey=`` / ``api_key=`` / ``api-key=`` in any case, value up to the next
# ``&``, whitespace or quote. No leading ``\b`` on purpose: ``x_apikey=`` must
# be masked too. Over-redacting is the safe direction.
_SECRET_QUERY_RE = re.compile(r"(?i)(api[-_]?key=)[^&\s'\"]+")
# A configured key shorter than this is not masked as a bare substring (it would
# garble unrelated text); the ``apikey=`` pattern above still covers the URL form.
_MIN_LITERAL_SECRET_LEN = 4


def _redact_secrets(text: Any, api_key: Optional[str] = None) -> str:
    """Return ``text`` with every FMP credential masked. Never raises.

    Masks (1) the value of any ``apikey=`` / ``api_key=`` query parameter,
    case-insensitively, and (2) when the caller passes the configured ``api_key``,
    that literal key (plain and URL-encoded) wherever it appears -- e.g. echoed
    in a response body or a non-query URL form. Pure: it reads no settings (the
    caller already holds the key), so it adds no settings read site.
    """
    try:
        out = str(text)
        # The literal key first: the query pattern stops at '&', whitespace or a
        # quote, so masking the pattern first could leave the tail of a key that
        # contains one of those characters.
        if isinstance(api_key, str) and len(api_key) >= _MIN_LITERAL_SECRET_LEN:
            for variant in {api_key, _urlquote(api_key, safe=""), _urlquote_plus(api_key)}:
                if len(variant) >= _MIN_LITERAL_SECRET_LEN:
                    out = out.replace(variant, _REDACTED)
        out = _SECRET_QUERY_RE.sub(lambda m: m.group(1) + _REDACTED, out)
        return out
    except Exception:  # noqa: BLE001 -- a redactor must never be the thing that raises
        return "<message withheld: could not be redacted>"


# ---------------------------------------------------------------------------
# Connection reuse (2026-12-04). A bare ``requests.get`` builds a throwaway
# Session, so every FMP request paid a fresh TCP + TLS handshake (~0.1 s each,
# ~520 calls per cycle). One ``requests.Session`` PER THREAD keeps the
# connection to the FMP host alive between calls. A Session is not guaranteed
# thread-safe, so it is never shared across threads (``data_engine`` calls
# ``_fmp_get`` from an 8-thread pool). ``max_retries=0`` keeps ``_fmp_get``'s
# own loop the only retry logic; the single exception is ``_http_get`` below,
# which replays a request once when a REUSED connection turns out to have been
# closed by the server.
_http_local = threading.local()

# ``requests.get`` as captured at import. ~260 tests patch
# ``fmp_client.requests.get``; while it is not this original function the
# helper calls ``requests.get`` exactly as before, so those patches still see
# every request (and the session path is only taken for real traffic).
_ORIGINAL_REQUESTS_GET = requests.get

#: The round-trip stopwatch for the ledger's ``elapsed_ms``, bound at import: tests
#: that replace this module's ``time`` with a fake throttle clock do not reach it,
#: and a real measurement never runs on a fake clock.
_perf_counter = time.perf_counter


def _new_http_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=1, pool_maxsize=2, max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _http_get(url: str, params: Dict[str, Any], timeout: float) -> requests.Response:
    """GET ``url`` over this thread's keep-alive Session (see above)."""
    if requests.get is not _ORIGINAL_REQUESTS_GET:
        return requests.get(url, params=params, timeout=timeout)
    session = getattr(_http_local, "session", None)
    reused = session is not None and getattr(_http_local, "used", False)
    if session is None:
        session = _http_local.session = _new_http_session()
        _http_local.used = False
    try:
        resp = session.get(url, params=params, timeout=timeout)
        _http_local.used = True
        return resp
    except (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout):
        raise
    except requests.exceptions.ConnectionError:
        # A pooled connection the server closed while idle can fail on first
        # use. Drop the session and replay ONCE on a fresh connection, only
        # when this session had already served a request (a first-use failure
        # is a real connection problem and goes to ``_fmp_get`` unchanged).
        _http_local.session = None
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass
        if not reused:
            raise
        session = _http_local.session = _new_http_session()
        _http_local.used = False
        # Batch review 26 br003: the caller's stopwatch would span the dead
        # connection's failure plus the new handshake. Mark when the replay was
        # sent so elapsed_ms times the request that produced the body.
        _http_local.replay_sent = _perf_counter()
        resp = session.get(url, params=params, timeout=timeout)
        _http_local.used = True
        return resp


def _request_started(sent: float) -> float:
    """When the request that produced this outcome was sent: ``sent``, or the
    moment ``_http_get`` replayed it on a fresh connection after a pooled one
    had been closed by the server. Both the response row and the transport-error
    row time from here, so neither spans the dead connection's failure plus the
    new handshake (batch review 26 br003, batch review 27 br002)."""
    replay_sent = getattr(_http_local, "replay_sent", None)
    return sent if replay_sent is None else replay_sent


def reset_fmp_rate_limiter() -> None:
    """Clear ALL module-level client state: the spacing clock, the
    consecutive-failure run, any open cooldown, the once-per-process log
    latches, the dead-endpoint set, and the call counters.

    Required by the root ``conftest.py`` autouse fixture. This state is
    module-level by design, which means it leaks across tests: a test that
    exercises the breaker would otherwise leave an open cooldown (or a latched
    dead endpoint) behind and silently turn every LATER test's FMP calls into
    zero-network skips — a whole file of tests passing for the wrong reason.
    Same rationale as ``reset_gdelt_rate_limiter``.

    Also useful for a long-lived process (the orchestrator daemon) that wants
    to give a recovered/upgraded account a fresh budget without a restart;
    never needed on the normal path.
    """
    global _fmp_last_request_time, _fmp_consecutive_failures
    global _fmp_cooldown_until, _fmp_cooldown_logged, _fmp_auth_error_logged
    with _fmp_spacing_lock:
        _fmp_last_request_time = 0.0
    with _fmp_throttle_lock:
        _fmp_consecutive_failures = 0
        _fmp_cooldown_until = 0.0
        _fmp_cooldown_logged = False
    with _fmp_state_lock:
        _fmp_auth_error_logged = False
        _fmp_dead_endpoints.clear()
        _fmp_not_found_paths.clear()
        _fmp_dead_param_values.clear()
        _fmp_call_stats.clear()
    from data import fmp_usage

    fmp_usage.reset_state()


def get_fmp_call_stats() -> Dict[str, Dict[str, int]]:
    """Per-endpoint call telemetry, as a snapshot copy.

    ``{path: {"calls", "successes", "failures", "skipped"}}`` where ``calls``
    counts HTTP requests ACTUALLY ISSUED (so retries are counted individually —
    they each spend budget) and ``skipped`` counts zero-network short-circuits.
    Reported separately on purpose: a high ``skipped`` with a low ``calls`` is
    the breaker doing its job, and collapsing the two would make an outage look
    like a quiet cycle.
    """
    with _fmp_state_lock:
        return {path: dict(counts) for path, counts in _fmp_call_stats.items()}


def _bump(path: str, field: str) -> None:
    """Increment one per-endpoint counter (thread-safe)."""
    with _fmp_state_lock:
        entry = _fmp_call_stats.setdefault(
            path, {"calls": 0, "successes": 0, "failures": 0, "skipped": 0}
        )
        entry[field] = entry.get(field, 0) + 1


# Cross-process state-file path, monkeypatchable so tests never touch the real
# machine-shared LOCAL_DATA_ROOT (see tests/test_fmp_client.py's `client_settings`
# fixture, which redirects this to a `tmp_path` location before re-enabling a
# nonzero interval). `None` (the default) means "resolve from settings at call
# time" -- see `_fmp_throttle_state_path()`.
_fmp_throttle_state_path_override: Optional[Path] = None


def _fmp_throttle_state_path() -> Path:
    if _fmp_throttle_state_path_override is not None:
        return _fmp_throttle_state_path_override
    from settings import settings as _settings
    return _settings.LOCAL_DATA_ROOT / "rate_limits" / "fmp.state"


def _fmp_throttle(min_interval: float) -> None:
    """Space request ISSUANCE by at least ``min_interval`` seconds.

    The lock is deliberately held across the sleep (see the module docstring).
    ``time.monotonic`` — not ``time.time`` — so an NTP step cannot make the
    elapsed gap go negative and skip the delay.

    Two layers, one sleep: the in-process clock (threads within THIS process)
    works out its remaining wait and hands it to the cross-process layer
    (`data/cross_process_throttle.py`; see its module docstring for why the
    budget is per-account and why this repo's many concurrent git worktrees need
    both), which sleeps for the longer of that and the machine-wide gap. Only
    if that layer could not apply spacing (no fcntl, an I/O error) does the
    in-process layer sleep for itself, and never twice for the same slot.

    Both layers record the SCHEDULED slot, not the wake: a sleep always wakes
    late (macOS timer coalescing), and stamping the wake added that lateness to
    every request for good (0.32-0.38 s per request at a 0.25 s interval). The
    credit is capped at `_FMP_SLOT_CREDIT_FRACTION` of an interval, so no two
    requests are ever closer than half an interval
    (docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md).
    """
    global _fmp_last_request_time
    if min_interval <= 0:
        return
    from data.cross_process_throttle import slot_stamp, wait_turn
    credit = min_interval * _FMP_SLOT_CREDIT_FRACTION
    if not math.isfinite(credit):
        credit = 0.0  # NaN/inf interval: no credit; wait_turn applies its fallback
    with _fmp_spacing_lock:
        now = time.monotonic()
        wait = min_interval - (now - _fmp_last_request_time)
        if not (wait > 0 and math.isfinite(wait)):
            # NaN/inf interval: no in-process wait (never time.sleep(inf));
            # wait_turn applies its bounded non-finite fallback instead.
            wait = 0.0
        scheduled = now + wait
        applied = wait_turn(_fmp_throttle_state_path(), min_interval,
                            min_wait=wait, max_credit=credit)
        woke = time.monotonic()
        if not applied:
            # The file layer applied no spacing (it may or may not have slept
            # before failing): the in-process slot still holds, without a
            # second full sleep.
            remaining = scheduled - woke
            if remaining > 0:
                time.sleep(remaining)
                woke = time.monotonic()
        _fmp_last_request_time = slot_stamp(scheduled, woke, credit)


def _fmp_in_cooldown() -> bool:
    """True when the limiter is inside a post-failure cooldown, so the caller
    must skip the request entirely rather than issue one that will almost
    certainly fail."""
    global _fmp_cooldown_logged
    with _fmp_throttle_lock:
        if _fmp_cooldown_until <= 0.0:
            return False
        remaining = _fmp_cooldown_until - time.monotonic()
        if remaining <= 0:
            return False
        if not _fmp_cooldown_logged:
            logger.warning(
                "FMP cooldown active for another %.0fs after %d consecutive "
                "failed requests (429/5xx/transport); skipping FMP calls until "
                "it expires (every other data source is unaffected).",
                remaining, _fmp_consecutive_failures,
            )
            _fmp_cooldown_logged = True
        return True


def _fmp_note_failure(threshold: int, cooldown_seconds: float) -> None:
    """Record one failed request — a 429, a 5xx, or a transport error, all of
    which mean the host is not serving us. Opens the cooldown once ``threshold``
    CONSECUTIVE ones have been seen."""
    global _fmp_consecutive_failures, _fmp_cooldown_until, _fmp_cooldown_logged
    with _fmp_throttle_lock:
        _fmp_consecutive_failures += 1
        if threshold > 0 and _fmp_consecutive_failures >= threshold:
            _fmp_cooldown_until = time.monotonic() + max(0.0, cooldown_seconds)
            _fmp_cooldown_logged = False


def _fmp_note_answered() -> None:
    """Record that the host gave us a DEFINITE answer, clearing the
    consecutive-failure run and any open cooldown.

    Deliberately called for 200, 401, 403 and 404 alike: the breaker's question
    is "is this host answering us?", and a 401 or a 404 answers it just as
    squarely as a 200 does. Conflating "we are not allowed" or "that symbol
    doesn't exist" with "FMP is down" would open a five-minute cooldown for a
    condition a cooldown cannot possibly fix.
    """
    global _fmp_consecutive_failures, _fmp_cooldown_until, _fmp_cooldown_logged
    with _fmp_throttle_lock:
        _fmp_consecutive_failures = 0
        _fmp_cooldown_until = 0.0
        _fmp_cooldown_logged = False


# Longest FMP Retry-After wait honored per retry, in seconds.
_RETRY_AFTER_CAP_SECONDS = 30.0


def _fmp_retry_after_seconds(resp: Any, fallback: float) -> float:
    """Seconds to wait before retrying, preferring the server's own
    ``Retry-After`` header over our computed backoff when it is present and
    parseable as a delta-seconds value (the form FMP/its CDN emits)."""
    try:
        raw = resp.headers.get("Retry-After")
    except Exception:
        return fallback
    if not raw:
        return fallback
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(value):
        return fallback
    # Capped: the retry sleep cannot be interrupted, and an uncapped server
    # value (e.g. Retry-After: 3600) would park this worker -- and the fetch
    # batch that joins it -- for that long (codebase review 2026-11-22).
    return min(_RETRY_AFTER_CAP_SECONDS, max(0.0, value))


def _is_access_denied(payload: Any) -> bool:
    """True when a 200-status payload is really an entitlement refusal.

    FMP answers an out-of-plan endpoint with HTTP 200 and an error BODY at
    least as often as with a 403, so a status-only check would hand the caller
    a dict that looks like data. Only small scalar/dict payloads are inspected:
    a populated list is real data, and stringifying a 500-row response on every
    successful call to grep it would be pure waste.
    """
    if isinstance(payload, str):
        text = payload
    elif isinstance(payload, dict):
        # An entitlement refusal is a handful of keys ("Error Message"), never
        # a full data record — bounding this keeps a legitimate dict response
        # with a long text field from being scanned on every call.
        if len(payload) > 4:
            return False
        text = " ".join(str(v) for v in payload.values())
    else:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in _ACCESS_DENIED_MARKERS)


_VALUE_REFUSAL_PARAM_RE = re.compile(r"value set for\s*'([A-Za-z_][A-Za-z0-9_]*)'", re.IGNORECASE)


def _entitlement_text(source: Any) -> str:
    """The refusal text of a response (``.text``) or a parsed 200 payload."""
    try:
        if isinstance(source, str):
            text = source
        elif isinstance(source, dict):
            text = " ".join(str(v) for v in source.values())
        else:
            text = str(getattr(source, "text", "") or "")
    except Exception:  # noqa: BLE001 -- a refusal we cannot read is not a value refusal
        return ""
    return text[:2000]


def _param_value_keys(path: str, params: Optional[Dict[str, Any]]) -> List[str]:
    """Every ``path?<param>=<value>`` key one request could be refused under."""
    return [
        f"{path}?{name}={value}"
        for name, value in (params or {}).items()
        if name != "apikey" and value not in (None, "")
    ]


def _refused_param_value(
    path: str, params: Optional[Dict[str, Any]], source: Any
) -> Optional[tuple[str, Optional[str]]]:
    """``(name, key)`` when an entitlement refusal is about one parameter's
    VALUE rather than the endpoint, else None.

    ``key`` is ``path?<name>=<value>`` when the body names a parameter this
    request carried, else None (still a value refusal: the endpoint is NOT
    latched, the request just fails). A refusal naming no parameter and
    lacking FMP's "Premium Query Parameter" wording stays an endpoint latch.
    """
    text = _entitlement_text(source)
    lowered = text.lower()
    match = _VALUE_REFUSAL_PARAM_RE.search(text)
    if match is None and "premium query parameter" not in lowered:
        return None
    name = match.group(1) if match else ""
    value = (params or {}).get(name) if name else None
    if value in (None, ""):
        return name, None
    return name, f"{path}?{name}={value}"


def _mark_param_value_dead(path: str, name: str, key: Optional[str]) -> None:
    """Skip ``key`` for the rest of the process; INFO once per key. The value
    (an index symbol such as ``^VIX``) is expected to be off-plan on Starter,
    so this is not an ERROR, and it is never written to ``fmp_plan_skips.json``,
    whose entries mean "endpoint out of plan"."""
    if key is None:
        logger.info(
            "FMP refused a parameter value on '%s' as outside the plan (%s); "
            "the endpoint stays live for other requests.", path, name or "unnamed",
        )
        return
    with _fmp_state_lock:
        if key in _fmp_dead_param_values:
            return
        _fmp_dead_param_values.add(key)
    logger.info(
        "FMP request '%s' is outside this account's plan (that %s value only); "
        "it is skipped for the rest of this process and '%s' stays live for "
        "every other value.", key, name, path,
    )


#: FMP's data-usage / rate-limit wording ("Limit Reach . Please upgrade your
#: plan ..."). Matched case-insensitively on a SHORT body only.
_QUOTA_LIMIT_MARKER = "limit reach"
#: Longest body read as a possible quota message: FMP's refusal is one line;
#: a real data response is longer, and a news article that happens to say
#: "debt limit reached" must never read as a quota refusal.
_QUOTA_BODY_MAX_CHARS = 2000


def _is_quota_limit_response(resp: Any) -> bool:
    """True when a response's short body is FMP's data-usage / rate-limit
    refusal ("Limit Reach ..."), whatever its HTTP status.

    That body also says "upgrade your plan", one of the entitlement markers,
    so without this check a 200/402/403 carrying it latched the endpoint dead
    for the life of the process (no recovery when the quota resets). Only a
    string body of at most ``_QUOTA_BODY_MAX_CHARS`` that is a bare string or
    a small JSON object (<= 4 keys) counts; a list (real data) never does.
    Never raises."""
    try:
        # Raw byte length first: a real data response (often MBs) is never
        # decoded a second time just to be ruled out.
        raw = getattr(resp, "content", None)
        if isinstance(raw, (bytes, bytearray)) and len(raw) > 4 * _QUOTA_BODY_MAX_CHARS:
            return False
        text = getattr(resp, "text", None)
        if not isinstance(text, str) or not text or len(text) > _QUOTA_BODY_MAX_CHARS:
            return False
        if _QUOTA_LIMIT_MARKER not in text.lower():
            return False
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return True  # plain-text refusal
        if isinstance(parsed, str):
            return True
        if isinstance(parsed, dict):
            return len(parsed) <= 4
        return False
    except Exception:  # noqa: BLE001
        return False


def _is_plan_restriction_402(resp: Any) -> bool:
    """True when a 402 body says the endpoint is outside this account's plan
    (FMP: "Restricted Endpoint: ... not available under your current
    subscription"), as opposed to a billing/quota 402 that may clear. A
    "limit reach" quota body is never a plan restriction."""
    if _is_quota_limit_response(resp):
        return False
    try:
        text = str(getattr(resp, "text", "") or "")[:2000].lower()
    except Exception:
        return False
    return "restricted endpoint" in text or any(m in text for m in _ACCESS_DENIED_MARKERS)


# ---------------------------------------------------------------------------
# Persisted plan-skip record (observability only).
#
# `_fmp_dead_endpoints` lives in process memory, so nothing outside the daemon
# process could tell which FMP feeds a cycle ran without. `_mark_endpoint_dead`
# (which fires once per endpoint per process) therefore also merges one entry
# into OUTPUT_DIR/fmp_plan_skips.json, read by `observability/data_health.py`.
#
# * It records a REAL HTTP answer from FMP (402/403/entitlement body), which
#   does not depend on the cycle's market data, so it is the "real vendor data"
#   class the synthetic-data gate deliberately keeps
#   (pipeline/synthetic_gate.py); this client has no cycle context anyway.
# * Each endpoint keeps one latch per pid, so a reader can tell the running
#   daemon's skips from those of an earlier process or a script, and a
#   script's latch never overwrites the daemon's (the latch itself resets on
#   restart; the file does not). Cross-process writes are read-merge-replace
#   with no file lock: two processes latching in the same instant can still
#   lose one entry (last writer wins); the next latch by the losing process
#   (i.e. its next restart) re-adds it.
# * Written atomically (temp + os.replace) and NEVER raises: a failed write is
#   a DEBUG line and changes nothing about the request path (CONSTRAINT #6).
# * Tests: the root conftest redirects OUTPUT_DIR to a temp dir; tests that
#   assert on the file point `_fmp_plan_skips_path_override` at tmp_path.
# ---------------------------------------------------------------------------
FMP_PLAN_SKIPS_FILENAME = "fmp_plan_skips.json"
# v2: one latch per pid per endpoint ({"latches": [...]}), so a script latching
# the same endpoint can never overwrite the daemon's entry. v1 (one flat entry
# with a single pid) is still read and converted on the next write.
FMP_PLAN_SKIPS_SCHEMA_VERSION = 2
FMP_PLAN_SKIPS_MAX_LATCHES = 20  # per endpoint; oldest pids dropped first
_fmp_plan_skips_path_override: Optional[Path] = None
_fmp_plan_skips_lock = threading.Lock()


def _merge_latch(prev: Any, reason: str, now: str, pid: int) -> Dict[str, Any]:
    """Return the endpoint's entry with this process's latch added/refreshed."""
    latches: List[Dict[str, Any]] = []
    if isinstance(prev, dict):
        if isinstance(prev.get("latches"), list):
            latches = [x for x in prev["latches"] if isinstance(x, dict)]
        elif "pid" in prev:  # v1 flat entry
            latches = [{k: prev.get(k) for k in
                        ("pid", "reason", "first_latched_at", "last_latched_at")}]
    mine = next((x for x in latches if x.get("pid") == pid), None)
    if mine is None:
        mine = {"pid": pid, "first_latched_at": now}
        latches.append(mine)
    mine["reason"] = reason
    mine["last_latched_at"] = now
    latches.sort(key=lambda x: str(x.get("last_latched_at") or ""))
    return {"latches": latches[-FMP_PLAN_SKIPS_MAX_LATCHES:]}


def _fmp_plan_skips_path() -> Optional[Path]:
    """Where the plan-skip record lives (``settings.OUTPUT_DIR``), or None."""
    if _fmp_plan_skips_path_override is not None:
        return _fmp_plan_skips_path_override
    from settings import settings as _settings
    out = getattr(_settings, "OUTPUT_DIR", None)
    return Path(out) / FMP_PLAN_SKIPS_FILENAME if out else None


def _persist_plan_skip(path: str, reason: str) -> None:
    """Merge one plan-skip entry into ``fmp_plan_skips.json``. Never raises."""
    try:
        target = _fmp_plan_skips_path()
        if target is None:
            return
        now = datetime.now(timezone.utc).isoformat()
        with _fmp_plan_skips_lock:
            endpoints: Dict[str, Any] = {}
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("endpoints"), dict):
                    endpoints = loaded["endpoints"]
            except (OSError, ValueError):
                endpoints = {}
            endpoints[path] = _merge_latch(endpoints.get(path), reason, now, os.getpid())
            record = {
                "schema_version": FMP_PLAN_SKIPS_SCHEMA_VERSION,
                "updated_at": now,
                "endpoints": endpoints,
            }
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, target)
    except Exception as exc:  # noqa: BLE001 -- observability must never break a fetch
        logger.debug("FMP plan-skip record not written (non-critical): %s", exc)


def _plan_skip_already_recorded(path: str) -> bool:
    """True when ``fmp_plan_skips.json`` already records ``path``.

    Log-level input ONLY: the record never skips a request (a plan can change
    between restarts, so each process still learns the answer itself). Never
    raises; an unreadable or absent file is simply "not recorded".
    """
    try:
        target = _fmp_plan_skips_path()
        if target is None:
            return False
        loaded = json.loads(target.read_text(encoding="utf-8"))
        endpoints = loaded.get("endpoints") if isinstance(loaded, dict) else None
        return isinstance(endpoints, dict) and path in endpoints
    except Exception:  # noqa: BLE001 -- observability only
        return False


def _mark_endpoint_dead(path: str, reason: str) -> None:
    """Latch ``path`` as unavailable for the remainder of the process, logging
    an ERROR exactly once for it (INFO when `fmp_plan_skips.json` already records
    it from an earlier process; the file never skips a request), and record it in ``fmp_plan_skips.json``.

    Per ENDPOINT, not globally: Starter serves ``/quote`` perfectly well while
    refusing Form 13F, and one refusal must not disable the feeds that work.
    """
    with _fmp_state_lock:
        if path in _fmp_dead_endpoints:
            return
        _fmp_dead_endpoints.add(path)
    # Read BEFORE persisting, or this process's own write would always match.
    known = _plan_skip_already_recorded(path)
    _persist_plan_skip(path, reason)
    logger.log(
        logging.INFO if known else logging.ERROR,
        "FMP endpoint '%s' is not available on this account's plan (%s). "
        "It is now skipped for the rest of this process — a plan entitlement "
        "does not change mid-run. Every consumer of it degrades to NaN/empty "
        "rather than a fabricated default.",
        path, reason,
    )


def is_endpoint_out_of_plan(path: str) -> bool:
    """True once ``path`` has been latched as not on this account's plan.

    ``path`` may be a bare path (``"income-statement"``: True only when the
    whole endpoint is latched) or a latch key with its restricting parameter
    (``"income-statement?period=quarter"``: True when that variant OR the
    whole endpoint is latched).
    """
    base = str(path).split("?", 1)[0]
    if base in NOT_IN_PLAN_PATHS:
        return True
    with _fmp_state_lock:
        return path in _fmp_dead_endpoints or base in _fmp_dead_endpoints


def _attribution_symbols(value: Any) -> Optional[str]:
    """Ledger ``symbol`` for a comma-separated ``symbols`` parameter (FMP PR 5's
    merged news stream): one symbol as is, several as ``FIRST+N`` (N = the others)
    so the column stays short; None when blank."""
    if not value:
        return None
    parts = [p.strip() for p in str(value).split(",") if p.strip()]
    if not parts:
        return None
    return parts[0] if len(parts) == 1 else f"{parts[0]}+{len(parts) - 1}"


def _fmp_get(path: str, params: Optional[Dict[str, Any]] = None, *, job: Any = None) -> Any:
    """Issue one throttled, retrying, breaker-guarded GET against FMP.

    Returns the parsed JSON payload (which may legitimately be an empty ``[]``
    or ``{}`` — callers decide what that means). Raises :class:`FMPUnavailable`
    for every failure mode; see the module docstring's status matrix.

    Every response is written to the byte ledger (``data/fmp_usage.py``).
    ``job`` is an admitted ``fmp_usage.Job``: its requests are tagged with its
    id and refused once its reservation is used. Outside a job a request is
    never refused for budget; only EOD bars are capped per process label per
    ET day (``fmp_usage.EOD_RUNAWAY_CAP_MB``).
    """
    global _fmp_auth_error_logged

    from data import fmp_usage
    from settings import settings as _settings

    api_key = getattr(_settings, "FMP_API_KEY", None)
    if not api_key:
        # Zero network. Not an error worth logging per call: an operator with
        # no key has simply not enabled FMP, and every FMP_*_ENABLED gate
        # defaults False, so this path is normal for a fresh clone.
        _bump(path, "skipped")
        raise FMPRequestSkipped(
            "FMP_API_KEY is not set (settings.FMP_API_KEY); request skipped.", "no_api_key"
        )

    base_path = str(path).split("?", 1)[0]
    if base_path in NOT_IN_PLAN_PATHS:
        _bump(path, "skipped")
        raise FMPRequestSkipped(
            f"FMP endpoint '{base_path}' is not on this account's plan "
            f"({NOT_IN_PLAN_PATHS[base_path]}); request skipped.", "not_in_plan"
        )

    latch = _latch_key(path, params)
    with _fmp_state_lock:
        dead_key = next((k for k in (latch, path) if k in _fmp_dead_endpoints), None)
    if dead_key is not None:
        _bump(path, "skipped")
        raise FMPRequestSkipped(
            f"FMP endpoint '{dead_key}' is out of plan; request skipped.", "dead_endpoint"
        )
    with _fmp_state_lock:
        dead_value = next(
            (k for k in _param_value_keys(path, params) if k in _fmp_dead_param_values), None
        )
    if dead_value is not None:
        _bump(path, "skipped")
        raise FMPRequestSkipped(
            f"FMP request '{dead_value}' is outside the plan (that value only); request skipped.",
            "dead_param_value",
        )

    if _fmp_in_cooldown():
        _bump(path, "skipped")
        raise FMPRequestSkipped("FMP cooldown is open; request skipped.", "cooldown")

    # Local budget rules (never an outage: see OUTAGE_SKIP_CAUSES).
    if job is not None:
        refusal = fmp_usage.job_request_refusal(job)
        if refusal is not None:
            _bump(path, "skipped")
            raise FMPRequestSkipped(f"{refusal}; request skipped.", "not_admitted")
    else:
        refusal = fmp_usage.local_cap_refusal(path)
        if refusal is not None:
            _bump(path, "skipped")
            raise FMPRequestSkipped(refusal, "local_cap")

    base = str(getattr(_settings, "FMP_BASE_URL", "")).rstrip("/")
    timeout = float(getattr(_settings, "FMP_TIMEOUT_SECONDS", 10.0))
    min_interval = float(getattr(_settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.25))
    max_retries = int(getattr(_settings, "FMP_MAX_RETRIES", 2))
    backoff = float(getattr(_settings, "FMP_RETRY_BACKOFF_SECONDS", 2.0))
    threshold = int(getattr(_settings, "FMP_COOLDOWN_THRESHOLD", 5))
    cooldown = float(getattr(_settings, "FMP_COOLDOWN_SECONDS", 300.0))

    url = f"{base}/{path.lstrip('/')}"
    # Copy rather than mutate: the caller's dict may be reused across symbols,
    # and this function runs under an 8-thread pool (data_engine.py).
    query: Dict[str, Any] = dict(params or {})
    query["apikey"] = api_key
    # Ledger attribution (FMP PR 4): the request's own symbol and window, and
    # the code site that asked, so a top-up and a wide pull can be told apart.
    _p = params or {}
    attribution: Dict[str, Any] = {
        "symbol": _p.get("symbol") or _attribution_symbols(_p.get("symbols")),
        "from_date": _p.get("from"), "to_date": _p.get("to"),
        "caller": fmp_usage.caller_label(),
    }

    last_exc: Optional[Exception] = None
    for attempt in range(max(0, max_retries) + 1):
        _fmp_throttle(min_interval)
        _bump(path, "calls")
        transport_error: Optional[str] = None
        # The round trip alone (after the throttle wait), for the ledger's
        # elapsed_ms: FMP latency vs our own queueing (2026-12-07).
        sent = _perf_counter()
        _http_local.replay_sent = None
        try:
            resp = _http_get(url, query, timeout)
        except Exception as exc:
            # A replay that failed too is timed from the replay (batch review 27 br002).
            fmp_usage.record(path, nbytes=None, status=None, kind="transport", job=job,
                             elapsed_ms=(_perf_counter() - _request_started(sent)) * 1000.0,
                             **attribution)
            # A transport error (read timeout / DNS / connection reset) is NOT
            # retried — an immediate retry of a timeout just times out again at
            # full cost — but it DOES count toward the cooldown, because from
            # here "the host is refusing us" and "the host is not answering us"
            # have identical cost and identical remedy.
            _fmp_note_failure(threshold, cooldown)
            _bump(path, "failures")
            # The raw exception text quotes the request URL, which carries
            # ``apikey=<KEY>``: keep only the TYPE and the redacted text.
            transport_error = (
                f"FMP transport error on '{path}': {type(exc).__name__}: "
                f"{_redact_secrets(exc, api_key)}"
            )
        if transport_error is not None:
            # Raised OUTSIDE the handler and ``from None`` so the unredacted
            # exception is reachable neither as ``__cause__`` nor as
            # ``__context__`` (an ``exc_info=True`` log or a chain walk would
            # otherwise print the key).
            raise FMPUnavailable(transport_error, kind="transport") from None

        elapsed_ms = (_perf_counter() - _request_started(sent)) * 1000.0
        try:
            status = int(getattr(resp, "status_code", 200))
        except (TypeError, ValueError):
            status = 200
        # One ledger row per response, error bodies and retries included. A
        # usage-limit body is tagged: every process then stops new jobs and
        # job requests for FMP_COOLDOWN_SECONDS (the shared quota stop).
        nbytes, content_length = fmp_usage.response_size(resp)
        is_quota = status in (200, 402, 403, 429) and _is_quota_limit_response(resp)
        fmp_usage.record(path, nbytes=nbytes, content_length=content_length, status=status,
                         kind="http_quota" if is_quota else None, job=job,
                         elapsed_ms=elapsed_ms, **attribution)

        if status == 429 or 500 <= status < 600:
            _fmp_note_failure(threshold, cooldown)
            _bump(path, "failures")
            if status == 429:
                kind = "http_quota" if _is_quota_limit_response(resp) else "http_429"
            else:
                kind = "http_5xx"
            last_exc = FMPUnavailable(f"FMP returned HTTP {status} for '{path}'.", kind=kind)
            if attempt >= max_retries or _fmp_in_cooldown():
                break
            wait = _fmp_retry_after_seconds(resp, backoff * (2 ** attempt))
            logger.info(
                "FMP HTTP %d on '%s' — retrying in %.0fs (attempt %d/%d).",
                status, path, wait, attempt + 1, max_retries,
            )
            if wait > 0:
                time.sleep(wait)
            continue

        if status in (200, 402, 403) and _is_quota_limit_response(resp):
            # FMP's data-usage / rate-limit refusal ("Limit Reach . Please
            # upgrade your plan ..."), whatever the status it came with. It
            # also says "upgrade your plan", an entitlement marker, so it is
            # caught HERE, before the 402/403/200-entitlement paths below
            # would latch the endpoint dead for the life of the process: it is
            # transient (counts toward the cooldown, never latched), so a
            # long-lived daemon recovers once the quota resets (2026-12-01,
            # docs/known_issues/fmp_data_usage_limit_2026_11.md).
            _fmp_note_failure(threshold, cooldown)
            _bump(path, "failures")
            raise FMPUnavailable(
                f"FMP refused '{path}' with a usage-limit body (HTTP {status}).", kind="http_quota",
            )

        if status == 402 and not _is_plan_restriction_402(resp):
            # A 402 that is NOT a plan restriction (billing lapse, quota or
            # bandwidth limit) is transient: it counts toward the cooldown
            # like a 429/5xx, but never latches the endpoint for the rest of
            # the process, so a long-lived daemon recovers once FMP does.
            _fmp_note_failure(threshold, cooldown)
            _bump(path, "failures")
            raise FMPUnavailable(
                f"FMP returned HTTP 402 (not a plan restriction) for '{path}'.", kind="http_402_quota",
            )

        # Everything below is a DEFINITE answer from a responsive host, so the
        # consecutive-failure run is cleared regardless of what the answer is.
        _fmp_note_answered()

        if status == 401:
            _bump(path, "failures")
            with _fmp_state_lock:
                should_log = not _fmp_auth_error_logged
                _fmp_auth_error_logged = True
            if should_log:
                # Once per process: repeating this per symbol per cycle would
                # bury a message whose remedy is a single one-time action.
                logger.error(
                    "FMP_API_KEY rejected (HTTP 401). Every FMP feed will "
                    "degrade to its fallback/NaN path until the key is fixed "
                    "in .env. Logged once per process."
                )
            raise FMPUnavailable(f"FMP rejected the API key (HTTP 401) on '{path}'.", kind="auth_401")

        if status in (402, 403):
            # FMP answers an out-of-plan endpoint with 402 "Restricted Endpoint"
            # (plain text, e.g. /batch-quote on Starter) as well as 403. Both are
            # plan entitlements, not host health: latch the endpoint, skip JSON.
            # (A 402 reaching here passed _is_plan_restriction_402 above.)
            # A "Premium Query Parameter" refusal is about one VALUE (e.g. an
            # index symbol): skip that value, never the endpoint.
            _bump(path, "failures")
            refused = _refused_param_value(path, params, resp)
            if refused is not None:
                _mark_param_value_dead(path, *refused)
                raise FMPUnavailable(
                    f"FMP refused {refused[0] or 'a parameter'} value on '{path}' "
                    f"(HTTP {status}); the endpoint stays live.",
                    kind="param_value_refused",
                )
            _mark_endpoint_dead(latch, f"HTTP {status}")
            raise FMPUnavailable(f"FMP endpoint '{latch}' returned HTTP {status}.", kind="entitlement")

        if status == 400:
            # A malformed request: the body is an error message, never data,
            # and not an outage. Never latched (the latch key ignores symbol
            # and date, so one bad date would switch the endpoint off).
            _bump(path, "failures")
            raise FMPBadRequest(f"FMP returned HTTP 400 (bad request) for '{path}'.")

        if status == 404:
            # A bad symbol / bad query, not an unhealthy host. No retry, no
            # breaker, no endpoint latch — the NEXT symbol may be fine.
            _bump(path, "failures")
            with _fmp_state_lock:
                repeat = path in _fmp_not_found_paths
                _fmp_not_found_paths.add(path)
            raise FMPNotFound(f"FMP returned HTTP 404 for '{path}'.", repeat=repeat)

        try:
            payload = resp.json()
        except Exception as exc:
            # A 200 whose body will not parse is a content problem, not a host
            # availability problem, so it does not advance the breaker.
            _bump(path, "failures")
            raise FMPUnavailable(
                f"FMP returned an unparseable body for '{path}': "
                f"{type(exc).__name__}: {_redact_secrets(exc, api_key)}",
                kind="unparseable",
            ) from None

        if _is_access_denied(payload):
            # FMP answers an out-of-plan endpoint with 200 + an error body at
            # least as often as with a 403. Same treatment as the 403 above,
            # for the same reason.
            _bump(path, "failures")
            refused = _refused_param_value(path, params, payload)
            if refused is not None:
                _mark_param_value_dead(path, *refused)
                raise FMPUnavailable(
                    f"FMP refused {refused[0] or 'a parameter'} value on '{path}' "
                    "(HTTP 200 entitlement body); the endpoint stays live.",
                    kind="param_value_refused",
                )
            _mark_endpoint_dead(latch, "HTTP 200 with an entitlement error body")
            raise FMPUnavailable(
                f"FMP endpoint '{latch}' returned an entitlement error body.", kind="entitlement",
            )

        # An empty [] / {} is returned as-is, NOT raised: "this symbol has no
        # dividends" and "this endpoint is broken" are different facts, and only
        # the caller knows which one matters for its column.
        _bump(path, "successes")
        return payload

    # Reached only when the retry budget was exhausted against a 429/5xx —
    # every one of those attempts already incremented `failures` above.
    raise last_exc or FMPUnavailable(f"FMP request to '{path}' failed.", kind="retries_exhausted")


# ---------------------------------------------------------------------------
# Thin typed wrappers.
#
# Each is 2-5 lines and returns the RAW parsed JSON — no key mapping, no unit
# conversion, no pandas. That boundary is the point: every scale decision (the
# x100 debtToEquity contract, the dividendYield fraction guard, the NaN-vs-0.0
# choices) lives in a pure, I/O-free consumer module that can be tested without
# a single mock. A wrapper that "helpfully" normalised a field here would move
# the highest-risk code in the integration behind an HTTP mock.
# ---------------------------------------------------------------------------

def _sym(symbol: str) -> str:
    """Normalise a symbol for the wire (FMP uses upper-case tickers)."""
    return str(symbol).strip().upper()


def quote(symbol: str) -> Any:
    """Latest quote for one symbol (``/quote``)."""
    return _fmp_get("quote", {"symbol": _sym(symbol)})


def aftermarket_quote(symbol: str) -> Any:
    """Latest pre/post-market bid/ask for one symbol (``/aftermarket-quote``).

    Per-symbol only: ``/batch-aftermarket-quote`` is not on this plan (HTTP 402).
    ``timestamp`` is in milliseconds.
    """
    return _fmp_get("aftermarket-quote", {"symbol": _sym(symbol)})


def exchange_market_hours(exchange: str = "NASDAQ") -> Any:
    """Live market-hours state for one exchange (``/exchange-market-hours``),
    including ``isMarketOpen`` (FMP accounts for holidays and early closes)."""
    return _fmp_get("exchange-market-hours", {"exchange": exchange})


def batch_quote(symbols: List[str]) -> Any:
    """Latest quotes for MANY symbols in one request (``/batch-quote``).

    The single largest rate-limit saving available: a 33-symbol universe costs
    one request here instead of 33.
    """
    joined = ",".join(_sym(s) for s in symbols if str(s).strip())
    return _fmp_get("batch-quote", {"symbols": joined})


def historical_eod(
    symbol: str,
    *,
    variant: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    job: Any = None,
) -> Any:
    """Daily OHLCV bars (``/historical-price-eod/{variant}``).

    ``job`` is an admitted ``data.fmp_usage.Job`` for bulk work (its
    reservation is the limit); without one the request is daemon-class and
    counts toward the per-label EOD runaway cap.

    ``variant`` is validated against :data:`_EOD_VARIANTS` rather than
    interpolated blind — a typo would otherwise build a path that 404s, which
    the caller would read as "this symbol has no history".

    **Adjustment conventions are load-bearing.** ``light`` and ``full`` are
    split-only; the incumbent yfinance path is ``auto_adjust=True`` (split AND
    dividend adjusted), so ``dividend-adjusted`` is the matching variant.
    Mixing them corrupts every return series, indicator, GARCH fit and
    backtest — plausibly, so nothing fails loudly. See
    ``settings.FMP_BARS_ADJUSTMENT``.
    """
    if variant not in _EOD_VARIANTS:
        raise ValueError(
            f"Unknown FMP EOD variant {variant!r}; expected one of "
            f"{sorted(_EOD_VARIANTS)}."
        )
    params: Dict[str, Any] = {"symbol": _sym(symbol)}
    if from_date:
        params["from"] = from_date
    if to_date:
        params["to"] = to_date
    if job is not None:
        return _fmp_get(f"historical-price-eod/{variant}", params, job=job)
    return _fmp_get(f"historical-price-eod/{variant}", params)


#: ``historical_eod_full_range``: a first row up to this many business days
#: after ``from_date`` is just the next session (a weekend, plus up to two
#: holidays, after a ``from_date`` that was not a session), not a short history.
_EOD_START_GAP_TRIVIAL_BUSINESS_DAYS = 3


def _business_days_before(from_date: str, earliest: str) -> Optional[int]:
    """Monday-Friday days in ``[from_date, earliest)``: how many weekdays the
    first returned row lies after the requested start. ``None`` when either
    date is unreadable (the caller then treats the gap as real). No holiday
    calendar: a holiday counts as a business day, so the figure only errs high
    and a real gap is never hidden."""
    try:
        lo = datetime.strptime(str(from_date)[:10], "%Y-%m-%d").date()
        hi = datetime.strptime(str(earliest)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    if hi <= lo:
        return 0
    if (hi - lo).days > 30:  # far beyond "a few sessions": no need to count
        return (hi - lo).days
    return sum(1 for i in range((hi - lo).days) if (lo + timedelta(days=i)).weekday() < 5)


def historical_eod_full_range(
    symbol: str,
    *,
    variant: str,
    from_date: str,
    to_date: str,
    max_requests: int = 10,
    job: Any = None,
    strict: bool = False,
) -> List[Dict[str, Any]]:
    """Full-range daily OHLCV bars, transparently paginating past FMP's
    undocumented, silent 5,000-row-per-request cap on
    ``/historical-price-eod/{variant}`` (see :func:`historical_eod`'s own
    docstring for the adjustment-convention contract, which applies here
    unchanged).

    FMP does not paginate this endpoint via ``page``/``limit`` (verified live
    2026-08: passing them is silently ignored). Instead, when the requested
    ``[from_date, to_date]`` window would return more than ~5,000 rows, FMP
    silently serves only the most RECENT ~5,000 rows and drops the OLDER
    portion — no error, no truncation flag, nothing in the response shape
    that distinguishes "this is everything" from "this is capped". A single
    :func:`historical_eod` call for a ~20+-year window is therefore silently
    incomplete; this function detects that and re-fetches the missing older
    window(s) explicitly.

    Algorithm: call :func:`historical_eod` once for ``[from_date, to_date]``.
    If the EARLIEST date in that response is still later than ``from_date``,
    truncation is presumed — issue a follow-up call bounded to
    ``[from_date, earliest_date - 1 day]``, merge the two payloads
    (de-duplicated by ``date``), and repeat against the new earliest date.
    Stops on whichever of these is met first:

    1. The earliest merged date reaches (``<=``) ``from_date`` — the window
       is complete. The only "clean" termination; no warning is logged.
    2. A follow-up call raises, returns nothing, or introduces no date
       earlier than what's already merged — the symbol's own history is
       exhausted (e.g. the window reached back past its IPO date) or FMP
       returned something anomalous. Logged at WARNING either way: the
       caller must not treat a clean loop-stop as proof of completeness.
    3. ``max_requests`` requests have been issued without reaching
       ``from_date``. Logged at WARNING. Default ``10`` is a safety valve,
       not an expected budget — at ~5,000 rows/request (~19.8 trading
       years), 10 requests would cover ~198 years; hitting this in practice
       signals something is wrong, not a genuinely long window.

    In every case this function returns whatever was gathered — it NEVER
    raises due to truncation and NEVER silently claims completeness it
    doesn't have. A caller that must know for certain can check
    ``result[0]["date"] <= from_date`` itself. The one exception is the
    FIRST call: if it raises, that propagates unchanged (matching
    :func:`historical_eod`'s own no-swallow contract), so a totally-
    unreachable symbol still fails loudly rather than returning ``[]``
    indistinguishably from "no data in range."

    Termination is guaranteed independent of ``max_requests``: every
    iteration issues exactly one request and then requires the merged
    earliest date to have strictly decreased, or it stops — this can never
    spin indefinitely even under a pathological/looping API response.

    Returns the SAME raw list-of-dicts shape as :func:`historical_eod`
    (rows un-normalised beyond what FMP itself returns), sorted by ``date``
    ASCENDING — a guarantee :func:`historical_eod` itself does not make, but
    this function must impose since it may merge multiple pages. An
    entirely-empty first-call result (nothing in range at all, not
    truncation) returns ``[]`` immediately, no follow-up call issued.

    ``job`` is passed to every page's request (an admitted bulk job).

    ``strict=True`` (the bar store, plan B5) never returns a partial window
    that could be mistaken for a complete one: it raises
    :class:`FMPIncompletePages` when a follow-up page FAILS, when a follow-up
    returns rows but no earlier date, or when ``max_requests`` runs out before
    ``from_date``. Only a literal ``[]`` is an empty answer in strict mode: a
    non-list page (``{}``, ``None``) or a row with no parseable date raises
    ``FMPUnavailable(kind="unparseable")``, first page or follow-up alike.
    An EMPTY follow-up is a definite vendor answer ("nothing
    before this date"), so strict mode returns the rows gathered, exactly like
    the default: raising there would make every symbol listed after
    ``from_date`` permanently unfetchable. The caller tells "history starts
    here" from "complete" by comparing ``result[0]["date"]`` with ``from_date``.
    """
    def _page(to: str) -> Any:
        if job is not None:
            return historical_eod(symbol, variant=variant, from_date=from_date, to_date=to, job=job)
        return historical_eod(symbol, variant=variant, from_date=from_date, to_date=to)

    first_page = _page(to_date)
    if strict:
        _strict_page_rows(first_page, symbol, variant, "first")
    if not first_page:
        return []

    # ISO "YYYY-MM-DD" strings compare lexicographically in chronological
    # order -- load-bearing throughout this function.
    collected: Dict[str, Dict[str, Any]] = {}
    for row in first_page:
        d = row.get("date")
        if d is None:
            logger.warning(
                "historical_eod_full_range: row missing 'date' for %s (%s), dropped",
                symbol, variant,
            )
            continue
        collected[d] = row

    if not collected:
        return []

    requests_made = 1
    earliest = min(collected)

    while earliest > from_date and requests_made < max_requests:
        next_to = (
            datetime.strptime(earliest, "%Y-%m-%d") - timedelta(days=1)
        ).strftime("%Y-%m-%d")
        try:
            follow_up = _page(next_to)
        except Exception as exc:  # noqa: BLE001 -- partial result beats discarding it
            if strict:
                raise FMPIncompletePages(
                    f"historical_eod_full_range(strict): follow-up page for {symbol} ({variant}) "
                    f"before {earliest} failed after {requests_made} request(s): {_redact_secrets(exc)}",
                    page_error=exc,
                ) from None
            logger.warning(
                "historical_eod_full_range: follow-up request failed for %s "
                "(%s) after %d request(s); returning %d partial rows "
                "spanning %s..%s (requested from %s): %s",
                symbol, variant, requests_made, len(collected), earliest,
                to_date, from_date, _redact_secrets(exc),
            )
            break
        requests_made += 1
        if strict:
            _strict_page_rows(follow_up, symbol, variant, "follow-up")

        if not follow_up:
            # A from_date on a weekend or holiday makes the first row the next
            # session and the follow-up page empty by construction: not a short
            # history, so no warning (it fired for ~200 names a lab fill day).
            gap = _business_days_before(from_date, earliest)
            level = (
                logging.DEBUG
                if gap is not None and gap <= _EOD_START_GAP_TRIVIAL_BUSINESS_DAYS
                else logging.WARNING
            )
            logger.log(
                level,
                "historical_eod_full_range: exhausted history for %s (%s) "
                "-- no data before %s; returning %d rows spanning %s..%s "
                "(requested from %s)",
                symbol, variant, earliest, len(collected), earliest,
                to_date, from_date,
            )
            break

        new_earliest = earliest
        for row in follow_up:
            d = row.get("date")
            if d is None:
                continue
            collected.setdefault(d, row)
            new_earliest = min(new_earliest, d)

        if new_earliest == earliest:
            if strict:
                raise FMPIncompletePages(
                    f"historical_eod_full_range(strict): follow-up for {symbol} ({variant}) returned "
                    f"rows but nothing before {earliest}"
                )
            logger.warning(
                "historical_eod_full_range: follow-up for %s (%s) returned "
                "no new earlier dates (possible exhausted history or API "
                "anomaly) after %d request(s); returning %d rows spanning "
                "%s..%s (requested from %s)",
                symbol, variant, requests_made, len(collected), earliest,
                to_date, from_date,
            )
            break

        earliest = new_earliest

    if earliest > from_date and requests_made >= max_requests:
        if strict:
            raise FMPIncompletePages(
                f"historical_eod_full_range(strict): max_requests={max_requests} ran out for {symbol} "
                f"({variant}) at {earliest}, before {from_date}"
            )
        logger.warning(
            "historical_eod_full_range: max_requests=%d exhausted for %s "
            "(%s); returning %d rows spanning %s..%s -- INCOMPLETE, still "
            "missing %s..%s",
            max_requests, symbol, variant, len(collected), earliest,
            to_date, from_date, earliest,
        )

    return sorted(collected.values(), key=lambda r: r["date"])


def intraday(
    symbol: str,
    interval: str,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    extended: bool = False,
) -> Any:
    """Intraday OHLCV bars (``/historical-chart/{interval}``).

    ``extended=True`` sends ``extended=true`` so the response also carries the
    pre-market and after-hours sessions; the default sends no such parameter
    (regular-session bars, unchanged for every existing caller).

    Only ``1hour`` was probed live against the Starter account; the other
    documented intervals are accepted here and will surface as a 403/404
    through the normal path if the plan excludes them.
    """
    if interval not in _INTRADAY_INTERVALS:
        raise ValueError(
            f"Unknown FMP intraday interval {interval!r}; expected one of "
            f"{sorted(_INTRADAY_INTERVALS)}."
        )
    params: Dict[str, Any] = {"symbol": _sym(symbol)}
    if from_date:
        params["from"] = from_date
    if to_date:
        params["to"] = to_date
    if extended:
        params["extended"] = "true"
    return _fmp_get(f"historical-chart/{interval}", params)


def profile(symbol: str) -> Any:
    """Company profile — name, sector, industry, market cap (``/profile``)."""
    return _fmp_get("profile", {"symbol": _sym(symbol)})


def company_profile(symbol: str) -> Optional[Dict[str, Any]]:
    """Company profile wrapper gated by ``settings.FMP_PROFILE_ENABLED`` (``/profile``).

    Returns the first profile record dictionary for *symbol*, or ``None`` when
    disabled, unconfigured, or unavailable. Fails cleanly with an honest
    missing-data status (CONSTRAINT #4 / #6) — never fabricates a description
    or placeholder prose.
    """
    from settings import settings as _settings

    if not getattr(_settings, "FMP_PROFILE_ENABLED", True):
        logger.info("FMP company_profile skipped: FMP_PROFILE_ENABLED is False")
        return None

    fmp_key = getattr(_settings, "FMP_API_KEY", None)
    if not fmp_key:
        logger.info("FMP company_profile skipped: FMP_API_KEY is not configured")
        return None

    try:
        raw = profile(symbol)
    except FMPUnavailable as exc:
        logger.warning(
            "FMP company_profile unavailable for %s: %s", symbol, _redact_secrets(exc, fmp_key)
        )
        return None
    except Exception as exc:
        logger.warning(
            "FMP company_profile failed for %s: %s", symbol, _redact_secrets(exc, fmp_key)
        )
        return None

    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                return item
        return None
    if isinstance(raw, dict):
        return raw
    return None


def shares_float(symbol: str) -> Any:
    """Float and shares-outstanding counts (``/shares-float``)."""
    return _fmp_get("shares-float", {"symbol": _sym(symbol)})


def key_metrics_ttm(symbol: str) -> Any:
    """Trailing-twelve-month key metrics (``/key-metrics-ttm``)."""
    return _fmp_get("key-metrics-ttm", {"symbol": _sym(symbol)})


def ratios_ttm(symbol: str) -> Any:
    """Trailing-twelve-month financial ratios (``/ratios-ttm``)."""
    return _fmp_get("ratios-ttm", {"symbol": _sym(symbol)})


def income_statement_ttm(symbol: str) -> Any:
    """Trailing-twelve-month income statement (``/income-statement-ttm``)."""
    return _fmp_get("income-statement-ttm", {"symbol": _sym(symbol)})


def income_statement(symbol: str, period: str = "quarter", limit: int = 4) -> Any:
    """Reported income statements (``/income-statement``), newest first.

    Each row carries its own period end (``date``), ``period`` and
    ``fiscalYear`` — unlike ``key-metrics-ttm`` / ``ratios-ttm``, which carry
    no date at all. Shape probed 2026-11-16 (FMP MCP connector, AAPL,
    ``period=quarter``); whether THIS account's plan serves it was not
    verified — an out-of-plan 402/403 latches only this ``period`` variant
    (latch key ``income-statement?period=<period>``), never the annual
    statements as well. Consumer: ``data/fundamentals_crosscheck.py``.
    """
    return _fmp_get("income-statement", {"symbol": _sym(symbol), "period": period, "limit": int(limit)})


def historical_market_cap(symbol: str, *, from_date: str, to_date: str, chunk_years: int = 4) -> List[Dict[str, Any]]:
    """Daily market value history (``/historical-market-capitalization``),
    rows ``{"symbol", "date", "marketCap"}``, sorted by date ascending.

    Fetched in windows of ``chunk_years`` years so no single request comes
    near FMP's row cap. Checked through the FMP connector on 2026-11-30:
    BRK-B's value is the whole company's (both share classes) and KO's goes
    back to 2009. Raises :class:`FMPUnavailable` (as :func:`_fmp_get`) when
    any window fails, so a partial history is never returned as complete.
    Consumer: the paper lab's L8 share-class screen
    (``validation/lab_value.py``), which uses it only as a cross-check.
    """
    start = date.fromisoformat(str(from_date)[:10])
    end = date.fromisoformat(str(to_date)[:10])
    rows: Dict[str, Dict[str, Any]] = {}
    lo = start
    while lo <= end:
        hi = min(end, date(lo.year + int(chunk_years), lo.month, 1) - timedelta(days=1))
        if hi < lo:
            hi = end
        payload = _fmp_get("historical-market-capitalization",
                           {"symbol": _sym(symbol), "from": lo.isoformat(), "to": hi.isoformat(), "limit": 5000})
        if not isinstance(payload, list):
            raise FMPUnavailable(f"historical-market-capitalization for {symbol}: unexpected payload shape")
        for r in payload:
            if isinstance(r, dict) and r.get("date"):
                rows[str(r["date"])[:10]] = r
        lo = hi + timedelta(days=1)
    return [rows[d] for d in sorted(rows)]


def dividends(symbol: str, limit: Optional[int] = None, *, job: Any = None) -> Any:
    """Historical dividend record (``/dividends``), newest first.

    ``job`` is an admitted ``data.fmp_usage.Job`` for bulk work (the lab's L16
    dividend fetch): its requests are tagged with its id and refused once its
    reservation is used. ``None`` (every other caller) is unchanged.

    The real-history replacement for the fabricated 2% constant that
    ``dto_models.py`` currently falls back to for ``dividend_growth_rate``.

    ``limit`` asks FMP for only that many rows (omitted when ``None``, the full
    history the dividend-growth fundamentals need). Probed live 2026-12-01
    (AAPL, ``limit=8``): exactly 8 rows, newest first. A caller that sends it
    must still check the order (``data/fmp_recent_rows.py``).
    """
    params: Dict[str, Any] = {"symbol": _sym(symbol)}
    if limit is not None:
        params["limit"] = int(limit)
    if job is not None:
        return _fmp_get("dividends", params, job=job)
    return _fmp_get("dividends", params)


def splits(symbol: str) -> Any:
    """Historical (and announced) stock splits (``/splits``), newest first.

    Row shape checked through the FMP connector on 2026-11-25 (NVDA):
    ``{"symbol", "date", "numerator", "denominator", "splitType"}``, where
    ``date`` is the effective (ex) date and a 10-for-1 split reads
    ``numerator=10, denominator=1``. Whether THIS account's plan serves the
    endpoint was not verified from the sandbox: an out-of-plan 403 latches the
    path for the process like any other endpoint. Consumer:
    ``execution/paper_corporate_actions.py`` (paper split adjustment).
    """
    return _fmp_get("splits", {"symbol": _sym(symbol)})


def splits_calendar(from_date: str, to_date: str) -> Any:
    """Market-wide stock splits and stock dividends with an effective (ex) date in
    ``[from_date, to_date]`` (``/splits-calendar``, ISO dates).

    Probed through the FMP connector on 2026-12-03: a JSON list of
    ``{"symbol", "date", "numerator", "denominator", "splitType"}`` (``splitType``
    is ``stock-split`` or ``stock-dividend``; a CBSH 21:20 stock dividend was in
    the 11-26..12-03 window), 48 rows (~5 KB) for seven days. Consumer:
    ``data/split_calendar.py`` (the fundamentals price-basis guard), one call per
    ET day.
    """
    return _fmp_get("splits-calendar", {"from": str(from_date), "to": str(to_date)})


def dividends_calendar(from_date: str, to_date: str) -> Any:
    """Market-wide cash dividends with an ex-date in ``[from_date, to_date]``
    (``/dividends-calendar``, ISO dates).

    Probed through the FMP connector on 2026-12-03 (one request, that single day):
    a JSON list of ``{"symbol", "date" (the ex-date), "recordDate", "paymentDate",
    "declarationDate", "adjDividend", "dividend", "yield", "frequency"}``, about
    165 rows (~37 KB) for the one day, with foreign OTC symbols and income ETFs
    included (DIV, SDIV and SRET were listed for 2026-12-03). Consumer:
    ``data/dividend_calendar.py`` (the paper-lab corporate-actions dividend
    gate), one call per ET day. Only ``symbol`` and ``date`` are ever read:
    nothing is booked from a calendar row.
    """
    return _fmp_get("dividends-calendar", {"from": str(from_date), "to": str(to_date)})


def price_target_consensus(symbol: str) -> Any:
    """Analyst price-target consensus (``/price-target-consensus``).

    NOT point-in-time: FMP serves only the CURRENT consensus, and targets get
    revised. Diagnostic use only.
    """
    return _fmp_get("price-target-consensus", {"symbol": _sym(symbol)})


def grades_summary(symbol: str) -> Any:
    """Aggregated analyst grade counts (``/grades-consensus``). Not point-in-time.

    The function keeps its old name; the path is ``grades-consensus``. FMP has
    no ``/stable/grades-summary`` (HTTP 404 on the operator's account,
    2026-11-23), while ``grades-consensus?symbol=JPM`` returned
    ``strongBuy``/``buy``/``hold``/``sell``/``strongSell`` + ``consensus``.
    """
    return _fmp_get("grades-consensus", {"symbol": _sym(symbol)})


def grades(symbol: str, *, job: Any = None) -> Any:
    """Per-event analyst rating changes (``/grades``): ``symbol``, ``date``,
    ``gradingCompany``, ``previousGrade``, ``newGrade``, ``action``.

    Research use only (``scripts/lab_grades_coverage.py``, inside an admitted
    job). Whether the history is point-in-time is exactly what that script
    measures; nothing in the pipeline reads this.
    """
    return _fmp_get("grades", {"symbol": _sym(symbol)}, job=job)


def earnings(symbol: str, limit: Optional[int] = None, *, job: Any = None) -> Any:
    """Earnings calendar + surprises for one symbol (``/earnings``).

    ``job`` is an admitted ``data.fmp_usage.Job`` for bulk work (the lab's L13
    events fetch): its requests are tagged with its id and refused once its
    reservation is used. ``None`` (every other caller) is unchanged.

    Rows are BOTH historical and future-dated. A row is "actual" **iff**
    ``epsActual is not None`` — never treat ``null`` as ``0``. Knowing a
    scheduled FUTURE date is not lookahead (it is publicly announced in
    advance); knowing the future RESULT would be. That distinction is the
    consumer's to enforce, not this wrapper's.
    """
    params: Dict[str, Any] = {"symbol": _sym(symbol)}
    if limit is not None:
        params["limit"] = int(limit)
    if job is not None:
        return _fmp_get("earnings", params, job=job)
    return _fmp_get("earnings", params)


def stock_news(
    symbols: str,
    *,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
) -> Any:
    """Company news headlines for one or more symbols (``/news/stock``).

    ``symbols`` is a single ticker or a comma-separated list (FMP's own
    convention — this wrapper does not validate or split it). ``from_date``/
    ``to_date`` are ``"YYYY-MM-DD"`` strings; both are optional but SHOULD be
    passed together to bound a window (an unbounded call returns only the
    most recent articles). ``page``/``limit`` paginate — verified live
    2026-08 against a real FMP key: a single page returns up to ~100
    articles for a multi-day window, so a wide backfill window needs several
    pages (the caller's job, not this wrapper's — mirrors :func:`earnings`'s
    "raw rows, no pagination-looping" contract).

    Returns a list of dicts with (at least) ``symbol``, ``publishedDate``
    (a naive ``"YYYY-MM-DD HH:MM:SS"`` string — see
    ``signals/news_catalyst.py``'s FMP dispatch path for the verified
    timezone), ``publisher``, ``site``, ``title``, ``text``, ``url``. A
    symbol with no news in the window returns ``[]``, not an error — same
    "empty is not failure" contract as every other wrapper in this module.

    Deliberately NOT wrapping ``/news/press-releases``: that endpoint
    returned "Restricted Endpoint" (a plan-entitlement rejection) against
    the account this integration was verified with — see
    ``docs/FMP_INTEGRATION.md`` for the full verification note.
    """
    params: Dict[str, Any] = {"symbols": symbols}
    if from_date is not None:
        params["from"] = from_date
    if to_date is not None:
        params["to"] = to_date
    if page is not None:
        params["page"] = int(page)
    if limit is not None:
        params["limit"] = int(limit)
    return _fmp_get("news/stock", params)


# ``publishedDate`` is a NAIVE "YYYY-MM-DD HH:MM:SS" string with no timezone
# marker. Verified live 2026-08 by cross-referencing a real article: FMP
# reported ``publishedDate: "2026-08-02 14:51:00"`` for a GlobeNewswire
# release whose OWN page states "August 02, 2026 14:51 ET" -- an exact
# match. FMP's news timestamps are therefore US EASTERN TIME, not UTC.
# ``ZoneInfo("America/New_York")`` (not a fixed UTC-4/UTC-5 offset) handles
# EDT/EST daylight-saving transitions correctly year-round. Lives HERE
# (rather than in a consumer module) because it's a property of FMP's own
# wire format, and both ``data/sentiment_sources.py`` (FMPNewsSource) and
# ``signals/news_catalyst.py`` (fetch_company_headlines) need it without
# importing from each other, which would be circular (sentiment_sources.py
# already imports FROM news_catalyst.py).
NEWS_TZ = ZoneInfo("America/New_York")


def parse_news_published_date(raw: str) -> Optional[datetime]:
    """Parse a ``stock_news()`` article's ``publishedDate`` into a UTC-aware
    ``datetime``. Returns ``None`` on any parse failure (a malformed/missing
    timestamp is a data-quality gap, not a crash)."""
    if not raw:
        return None
    try:
        naive = datetime.strptime(raw, "%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    return naive.replace(tzinfo=NEWS_TZ).astimezone(timezone.utc)


def treasury_rates(from_date: str, to_date: str) -> Any:
    """Full daily Treasury yield curve over a date range (``/treasury-rates``).

    As-of and unrevised, so genuinely point-in-time safe — unlike the revised
    macro series from :func:`economic_indicator`.
    """
    return _fmp_get("treasury-rates", {"from": from_date, "to": to_date})


def economic_indicator(name: str, from_date: str, to_date: str) -> Any:
    """One named macro series over a date range (``/economic-indicators``).

    NOT point-in-time: GDP/CPI/unemployment ARE revised and FMP serves the
    latest vintage (the same limitation FRED already has on this path).
    """
    return _fmp_get(
        "economic-indicators", {"name": name, "from": from_date, "to": to_date}
    )


def insider_trade_statistics(symbol: str) -> Any:
    """Aggregated insider buy/sell statistics (``/insider-trading/statistics``).

    Keyed by ``(year, quarter)``, and a quarter's aggregate keeps CHANGING as
    late Form 4s land — the consumer must only read quarters that ended far
    enough in the past (``settings.FMP_INSIDER_MIN_LAG_DAYS``).
    """
    return _fmp_get("insider-trading/statistics", {"symbol": _sym(symbol)})


def sector_pe_snapshot(date: str, exchange: Optional[str] = None) -> Any:
    """Sector P/E ratios as of a specific date (``/sector-pe-snapshot``).

    Always call the DATED form: this is the one new FMP feed with a real
    point-in-time story, and an undated call would throw that away.
    """
    params: Dict[str, Any] = {"date": date}
    if exchange:
        params["exchange"] = exchange
    return _fmp_get("sector-pe-snapshot", params)


def sector_performance_snapshot(date: str, exchange: Optional[str] = None) -> Any:
    """Sector performance as of a specific date (``/sector-performance-snapshot``).

    Dated form, for the same point-in-time reason as :func:`sector_pe_snapshot`.
    """
    params: Dict[str, Any] = {"date": date}
    if exchange:
        params["exchange"] = exchange
    return _fmp_get("sector-performance-snapshot", params)


def financial_scores(symbol: str) -> Any:
    """Financial health & solvency scores — Altman Z and Piotroski F (``/financial-scores``)."""
    return _fmp_get("financial-scores", {"symbol": _sym(symbol)})


# NOTE: stock_news is NOT redefined here — the richer, tested implementation
# above (with from_date/to_date/page/limit, no case-transformation of
# `symbols`) is the one and only definition. A near-duplicate second
# `def stock_news(symbol, limit=10)` briefly existed here (a merge artifact:
# two independent PRs each added a same-named function to this file, and a
# textual merge doesn't detect a duplicate top-level def) and silently shadowed
# the real one, breaking tests/test_fmp_news.py. data/fmp_feeds_company.py's
# fetch_stock_news() calls the one true stock_news(symbol, limit=limit) above.


def economics_calendar(
    from_date: Optional[str] = None, to_date: Optional[str] = None, country: Optional[str] = None,
) -> Any:
    """Macroeconomic events calendar (``/economic-calendar``).

    ``country`` (e.g. ``"US"``) is FMP's documented filter; the platform's
    callers want US events only, and the unfiltered answer is about 368 KB
    larger per call (FMP API usage guide §3.1)."""
    params: Dict[str, Any] = {}
    if country:
        params["country"] = country
    if from_date:
        params["from"] = from_date
    if to_date:
        params["to"] = to_date
    return _fmp_get("economic-calendar", params)



def batch_index_quotes() -> Any:
    """Quotes for major market volatility indices (``/batch-index-quotes``)."""
    return _fmp_get("batch-index-quotes", {})


def historical_sp500_changes() -> Any:
    """Full history of S&P 500 constituent additions/removals
    (``/historical-sp500-constituent``, the documented path; the old
    ``historical-sp-500`` was wrong). Both are in :data:`NOT_IN_PLAN_PATHS`
    (refused on this account), so Starter never calls it. Used by ``data/fmp_universe.py`` as the primary
    source for ``universe_engine.py``'s point-in-time survivorship-bias
    reconstruction, with the legacy Wikipedia changes-table scrape demoted to
    a fallback. NOTE: the exact path segment and response field names
    (candidates: ``date``, ``symbol``/``addedSecurity``, ``removedTicker``)
    have not been confirmed against a live account in this environment — see
    ``docs/FMP_INTEGRATION.md`` §8 for verification status before relying on
    this as the *working* primary path rather than a safe no-op."""
    return _fmp_get("historical-sp500-constituent", {})


def peers(symbol: str) -> Any:
    """Stock peer group comparison tickers (``/stock-peers``, the documented
    stable path; ``/peers`` was wrong, FMP API usage guide M14)."""
    return _fmp_get("stock-peers", {"symbol": _sym(symbol)})


def search_name(query: str, limit: Optional[int] = None) -> Any:
    """Company-name search (``/search-name``). Returns a list of
    ``{symbol, name, currency, exchangeFullName, exchange}`` — every exchange
    variant of a matching name (e.g. searching "Apple" also returns its
    Frankfurt/XETRA/Mexico listings alongside the primary NASDAQ ``AAPL``).
    Verified live 2026-08 via an external FMP MCP connector (a real, working
    FMP account) — NOT yet exercised through this repo's own ``_fmp_get``
    throttle/retry/cooldown path or the operator's own ``FMP_API_KEY``/tier.
    See ``docs/FMP_INTEGRATION.md`` §9."""
    params: Dict[str, Any] = {"query": query}
    if limit is not None:
        params["limit"] = int(limit)
    return _fmp_get("search-name", params)


def search_symbol(query: str, limit: Optional[int] = None) -> Any:
    """Stock ticker search (``/search-symbol``). Same response shape as
    :func:`search_name`, matched against the symbol rather than the company
    name. Same verification-status caveat as :func:`search_name`."""
    params: Dict[str, Any] = {"query": query}
    if limit is not None:
        params["limit"] = int(limit)
    return _fmp_get("search-symbol", params)


def company_screener(**filters: Any) -> Any:
    """Stock screener (``/company-screener``). Filters by sector,
    industry, market cap, price, beta, dividend, volume, country, exchange,
    ``isEtf``/``isFund``/``isActivelyTrading``, ``limit``/``page`` — pass any
    of ``sector``, ``industry``, ``marketCapMoreThan``, ``marketCapLowerThan``,
    ``priceMoreThan``, ``priceLowerThan``, ``betaMoreThan``, ``betaLowerThan``,
    ``dividendMoreThan``, ``dividendLowerThan``, ``volumeMoreThan``,
    ``volumeLowerThan``, ``country``, ``exchange``, ``isEtf``, ``isFund``,
    ``isActivelyTrading``, ``limit``, ``page`` as keyword args; only
    non-``None`` values are sent. Returns a list of ``{symbol, companyName,
    marketCap, sector, industry, beta, price, lastAnnualDividend, volume,
    exchange, exchangeShortName, country, isEtf, isFund, isActivelyTrading}``.
    Same verification-status caveat as :func:`search_name`."""
    params = {k: v for k, v in filters.items() if v is not None}
    return _fmp_get("company-screener", params)


def available_sectors() -> Any:
    """Sector enum for the screener (``/available-sectors``), e.g.
    ``[{"sector": "Technology"}, ...]``. Same verification-status caveat as
    :func:`search_name`."""
    return _fmp_get("available-sectors", {})


def available_industries() -> Any:
    """Industry enum for the screener (``/available-industries``), e.g.
    ``[{"industry": "Semiconductors"}, ...]``. Same verification-status
    caveat as :func:`search_name`."""
    return _fmp_get("available-industries", {})

