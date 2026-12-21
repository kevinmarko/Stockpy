"""
tests/test_fmp_client.py
========================
Unit tests for the shared Financial Modeling Prep HTTP seam in
``data/fmp_client.py``.

Everything here is offline. ``requests.get`` is monkeypatched and the module's
``time`` is replaced with a fake clock, so these assert the client's ACTUAL
spacing/backoff/breaker arithmetic rather than waiting it out. No ``responses``,
no ``requests_mock``, no VCR — the repo's convention is
``patch("data.fmp_client.requests.get", ...)`` and ``patch("settings.settings.X", ...)``.

Two of these tests are regression guards for failures that already happened in
this codebase rather than hypotheticals:

``TestCredentialGate.test_key_from_settings_is_used_when_os_environ_is_empty``
    pydantic-settings' ``env_file=".env"`` populates the ``settings`` singleton
    but does NOT copy values into the real ``os.environ``, so an
    ``os.environ.get()`` read returns ``None`` for the normal operator whose key
    lives only in ``.env`` — silently, indistinguishably from "this source has
    nothing". ``signals/news_catalyst.py::build_finnhub_client`` got this wrong
    and produced zero Finnhub documents for six months (confirmed live
    2026-07-29). This test fails if anyone reintroduces the ``os.environ`` read.

``TestCooldownCircuitBreaker`` / ``TestDeadEndpoint``
    Module-level breaker and dead-endpoint state leaks across tests. The root
    ``conftest.py``'s ``_no_fmp_throttle_in_tests`` fixture resets it before and
    after every test; without that, the tests below would leave later tests'
    FMP calls silently short-circuited.
"""
from __future__ import annotations

import logging
import os
from unittest.mock import MagicMock, patch

import pytest

from data.fmp_client import (
    FMPUnavailable,
    _fmp_get,
    batch_quote,
    company_profile,
    get_fmp_call_stats,
    historical_eod,
    historical_eod_full_range,
    intraday,
    profile,
    quote,
    reset_fmp_rate_limiter,
    sector_pe_snapshot,
)
from settings import settings


class FakeClock:
    """Deterministic stand-in for the module's ``time``.

    ``sleep`` advances the clock instead of blocking, so a test can assert
    exactly how long the client *would* have waited without waiting.
    """

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _resp(status: int = 200, *, payload=None, retry_after=None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"Retry-After": retry_after} if retry_after is not None else {}
    resp.json.return_value = payload if payload is not None else [{"symbol": "AAPL"}]
    return resp


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr("data.fmp_client.time", fake)
    # The one throttle sleep per request now happens in the cross-process
    # layer (`_fmp_throttle` hands its in-process wait to `wait_turn`), so that
    # module's clock is the same fake (the pattern
    # tests/test_gdelt_rate_limiter.py already uses).
    monkeypatch.setattr("data.cross_process_throttle.time", fake)
    reset_fmp_rate_limiter()
    yield fake
    reset_fmp_rate_limiter()


@pytest.fixture
def api_key(monkeypatch):
    """A key on the SINGLETON — never via ``patch.dict(os.environ)``, which
    would test a code path this module deliberately does not have."""
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key-abc123")
    return "test-key-abc123"


@pytest.fixture
def client_settings(monkeypatch, api_key, tmp_path):
    """Explicit, non-default throttle knobs. The root conftest zeroes the
    interval for the suite at large; this module's own tests must opt back in
    or they would assert nothing.

    A nonzero interval means `_fmp_throttle` now also calls
    `cross_process_throttle.wait_turn` (see data/fmp_client.py) -- redirect its
    state file to an isolated `tmp_path` location so these tests never touch
    the real machine-shared `LOCAL_DATA_ROOT/rate_limits/fmp.state` (which a
    real concurrent process elsewhere on this machine may be reading/writing).
    """
    monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.25)
    monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 2)
    monkeypatch.setattr(settings, "FMP_RETRY_BACKOFF_SECONDS", 2.0)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 5)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_SECONDS", 300.0)
    monkeypatch.setattr(
        "data.fmp_client._fmp_throttle_state_path_override",
        tmp_path / "fmp.state",
    )
    # The plan-skip record now also feeds a log level (ERROR first time, INFO
    # when already recorded), so a record left by an earlier test in the
    # session-wide OUTPUT_DIR must not leak into this one.
    monkeypatch.setattr(
        "data.fmp_client._fmp_plan_skips_path_override",
        tmp_path / "fmp_plan_skips.json",
    )
    return settings


class TestCredentialGate:
    def test_missing_key_raises_without_touching_the_network(self, clock, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", None)
        with patch("data.fmp_client.requests.get") as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 0  # zero network cost, not a failed request

    def test_empty_string_key_is_treated_as_missing(self, clock, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", "")
        with patch("data.fmp_client.requests.get") as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 0

    def test_key_from_settings_is_used_when_os_environ_is_empty(
        self, clock, monkeypatch
    ):
        """THE regression guard for the six-month Finnhub incident.

        ``.env`` populates the settings singleton but NOT ``os.environ``. A
        client that read ``os.environ.get("FMP_API_KEY")`` would see nothing
        here and skip every request forever, with no error and no warning.
        """
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        assert os.environ.get("FMP_API_KEY") is None  # the operator's real case
        monkeypatch.setattr(settings, "FMP_API_KEY", "only-in-dot-env")

        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            _fmp_get("quote", {"symbol": "AAPL"})

        assert get.call_count == 1
        assert get.call_args.kwargs["params"]["apikey"] == "only-in-dot-env"

    def test_caller_params_dict_is_not_mutated_with_the_key(self, clock, api_key):
        """The caller's dict may be reused across symbols, and this runs under
        an 8-thread pool — leaking the credential into it would be both a
        correctness and a hygiene bug."""
        params = {"symbol": "AAPL"}
        with patch("data.fmp_client.requests.get", return_value=_resp()):
            _fmp_get("quote", params)
        assert params == {"symbol": "AAPL"}


class TestUrlConstruction:
    def test_base_url_and_path_are_joined_without_a_double_slash(self, clock, api_key, monkeypatch):
        monkeypatch.setattr(settings, "FMP_BASE_URL", "https://example.test/stable/")
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            _fmp_get("/quote", {"symbol": "AAPL"})
        assert get.call_args.args[0] == "https://example.test/stable/quote"

    def test_timeout_is_passed_through_from_settings(self, clock, api_key, monkeypatch):
        monkeypatch.setattr(settings, "FMP_TIMEOUT_SECONDS", 3.5)
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_args.kwargs["timeout"] == 3.5


class TestThrottleSpacing:
    def test_consecutive_requests_are_spaced_by_the_minimum_interval(
        self, clock, client_settings
    ):
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("quote", {"symbol": "MSFT"})
            _fmp_get("quote", {"symbol": "NVDA"})

        assert get.call_count == 3
        # The first request is issued immediately (the clock starts far past
        # the zero-initialised last-request time); each subsequent one waits
        # the full interval because the fake transport returns instantly.
        assert clock.sleeps == [0.25, 0.25]

    def test_elapsed_time_is_credited_against_the_interval(self, clock, client_settings):
        """A slow request must not then also sleep the full interval — the
        spacing is between issuance times, not an unconditional delay."""
        def slow_get(*_args, **_kwargs):
            clock.now += 0.20  # the request itself took 200 ms
            return _resp()

        with patch("data.fmp_client.requests.get", side_effect=slow_get):
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("quote", {"symbol": "MSFT"})

        assert clock.sleeps == [pytest.approx(0.05)]  # 0.25 interval - 0.20 elapsed

    def test_the_budget_is_shared_across_different_endpoints(self, clock, client_settings):
        """The FMP rate limit is per-ACCOUNT. Two different endpoints must
        share one spacing clock, or six consumers would blow the budget by
        construction — the whole reason this is one module."""
        with patch("data.fmp_client.requests.get", return_value=_resp()):
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("ratios-ttm", {"symbol": "AAPL"})
        assert clock.sleeps == [0.25]


class TestThrottleLayersIndependently:
    """``_fmp_throttle`` has TWO spacing layers -- the in-process clock behind
    ``_fmp_spacing_lock`` and ``cross_process_throttle.wait_turn``'s ``flock``.
    Since 2026-12-10 a request sleeps ONCE: the in-process layer hands its
    remaining wait to ``wait_turn`` (``min_wait``), which sleeps for the longer
    of that and the machine-wide gap; the in-process layer sleeps for itself
    only when ``wait_turn`` applied no spacing
    (docs/known_issues/fmp_throttle_late_wake_drift_2026_12.md). The ``clock``
    fixture puts both modules on one fake, so ``TestThrottleSpacing`` sees the
    combined result; these two tests take each layer away in turn.

    Mirrors ``tests/test_edgar_fundamentals.py``'s
    ``TestThrottleLayersIndependently`` -- see that class's docstring for why
    the two layers matter for different, non-interchangeable reasons (threads
    within one process vs. this repo's many concurrent git worktrees).
    """

    def test_in_process_layer_alone_serializes_request_issuance(
        self, clock, client_settings, monkeypatch
    ):
        """Neutralize wait_turn entirely (so it cannot contribute any
        spacing, real or fake) and confirm the in-process fake-clock spacing
        is unchanged from ``TestThrottleSpacing``'s own assertion.

        Fails if the in-process sleep is removed or the lock stops being held
        across it; unaffected by anything done to ``wait_turn``.
        """
        monkeypatch.setattr(
            "data.cross_process_throttle.wait_turn", lambda *a, **k: None
        )
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("quote", {"symbol": "MSFT"})
            _fmp_get("quote", {"symbol": "NVDA"})
        assert get.call_count == 3
        assert clock.sleeps == [0.25, 0.25]

    def test_cross_process_layer_alone_serializes_request_issuance(
        self, clock, client_settings, monkeypatch
    ):
        """Make the in-process layer ask for nothing: its clock jumps an hour
        on every read, so it always sees the interval as long elapsed, hands
        ``wait_turn`` a ``min_wait`` of 0 and never sleeps for itself. Give the
        cross-process layer its OWN fake clock, as
        tests/test_gdelt_rate_limiter.py does. Its sleeps alone, from its own
        state file's gap, must space the three requests.

        Fails if ``wait_turn``'s sleep is removed or if ``_fmp_throttle``
        stops calling it. Unaffected by anything done to the in-process block.
        (A real-clock gap check would be wrong here: with slot credit a gap may
        legitimately be shorter than the interval by the previous wake's
        lateness.)
        """
        monkeypatch.setattr(clock, "sleep", lambda *_a, **_k: None)
        ticks = iter(range(10_000, 10_000_000, 3_600))
        monkeypatch.setattr(clock, "monotonic", lambda: float(next(ticks)))
        cross = FakeClock()
        monkeypatch.setattr("data.cross_process_throttle.time", cross)

        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("quote", {"symbol": "MSFT"})
            _fmp_get("quote", {"symbol": "NVDA"})

        assert get.call_count == 3
        assert cross.sleeps == [0.25, 0.25]


class TestUnthrottledEquivalence:
    def test_zero_interval_zero_retries_zero_threshold_reproduce_raw_behaviour(
        self, clock, api_key, monkeypatch
    ):
        monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
        monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 0)
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 2   # exactly one request each
        assert clock.sleeps == []    # and no waiting at all


class TestRetryAndBackoff:
    def test_429_is_retried_with_exponential_backoff_then_raises(
        self, clock, client_settings
    ):
        with patch("data.fmp_client.requests.get", return_value=_resp(429)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})

        # 1 initial attempt + FMP_MAX_RETRIES(2) retries.
        assert get.call_count == 3
        # 2 s backoff (2 * 2**0) already exceeds the 0.25 s issuance spacing, so
        # the throttle adds nothing on top — double-waiting would be the bug.
        # Then 4 s (2 * 2**1); the third attempt is the last, so it gives up.
        assert clock.sleeps == [2.0, 4.0]

    def test_a_retry_that_succeeds_returns_the_payload(self, clock, client_settings):
        ok = _resp(200, payload=[{"symbol": "AAPL", "price": 1.0}])
        with patch(
            "data.fmp_client.requests.get", side_effect=[_resp(429), ok]
        ) as get:
            assert _fmp_get("quote", {"symbol": "AAPL"}) == [
                {"symbol": "AAPL", "price": 1.0}
            ]
        assert get.call_count == 2

    def test_retry_after_header_takes_precedence_over_computed_backoff(
        self, clock, client_settings
    ):
        with patch(
            "data.fmp_client.requests.get",
            side_effect=[_resp(429, retry_after="30"), _resp(200)],
        ):
            _fmp_get("quote", {"symbol": "AAPL"})
        assert 30.0 in clock.sleeps  # the server's number, not our 2 s
        assert 2.0 not in clock.sleeps

    def test_unparseable_retry_after_falls_back_to_computed_backoff(
        self, clock, client_settings
    ):
        with patch(
            "data.fmp_client.requests.get",
            side_effect=[_resp(429, retry_after="Wed, 21 Oct 2026 07:28:00 GMT"), _resp(200)],
        ):
            _fmp_get("quote", {"symbol": "AAPL"})
        assert 2.0 in clock.sleeps

    def test_5xx_is_retried_like_a_429(self, clock, client_settings):
        with patch("data.fmp_client.requests.get", return_value=_resp(503)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 3

    def test_404_is_not_retried(self, clock, client_settings):
        """A bad symbol is not an overloaded host. Retrying it spends budget
        that the NEXT symbol — which may be perfectly fine — then does not have."""
        with patch("data.fmp_client.requests.get", return_value=_resp(404)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "NOTATICKER"})
        assert get.call_count == 1

    def test_404_does_not_advance_the_breaker(self, clock, client_settings, monkeypatch):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 2)
        with patch("data.fmp_client.requests.get", return_value=_resp(404)) as get:
            for _ in range(4):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "NOTATICKER"})
        assert get.call_count == 4  # every one actually issued, nothing skipped

    def test_404_marks_only_repeats_for_the_log_once_contract(self, clock, client_settings):
        """First 404 on an endpoint is `repeat=False`; later ones `repeat=True`
        so a caller can log them at DEBUG. Still an FMPUnavailable, still
        issued every time (no latch)."""
        from data.fmp_client import FMPNotFound

        with patch("data.fmp_client.requests.get", return_value=_resp(404)) as get:
            with pytest.raises(FMPNotFound) as first:
                _fmp_get("peers", {"symbol": "AAA"})
            with pytest.raises(FMPNotFound) as second:
                _fmp_get("peers", {"symbol": "BBB"})
            with pytest.raises(FMPNotFound) as other:
                _fmp_get("economic-calendar-x", {})
        assert first.value.repeat is False
        assert second.value.repeat is True
        assert other.value.repeat is False  # per ENDPOINT
        assert isinstance(first.value, FMPUnavailable)
        assert get.call_count == 3

    def test_economic_calendar_wrapper_uses_the_working_stable_path(self, clock, client_settings):
        from data.fmp_client import economics_calendar

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            economics_calendar("2026-11-20", "2026-11-27")
        called = get.call_args.args[0] if get.call_args.args else get.call_args.kwargs["url"]
        assert called.rstrip("/").endswith("/economic-calendar")

    def test_transport_error_is_not_retried(self, clock, client_settings):
        """An immediate retry of a read timeout just times out again at full
        cost — measured on GDELT (2026-07-29) as 26 windows x 10 s for zero
        documents, which is the same arithmetic here."""
        with patch(
            "data.fmp_client.requests.get", side_effect=RuntimeError("read timed out")
        ) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1

    def test_transport_error_is_wrapped_not_leaked(self, clock, client_settings):
        """CONSTRAINT #6: the data layer never raises a raw transport exception
        into the pipeline — callers catch exactly one type."""
        with patch(
            "data.fmp_client.requests.get", side_effect=RuntimeError("connection reset")
        ):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})


class TestCooldownCircuitBreaker:
    def test_transport_errors_do_advance_the_breaker(self, clock, client_settings, monkeypatch):
        """From the caller's side "the host is refusing us" and "the host is
        not answering us" have identical cost and identical remedy."""
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 3)
        with patch(
            "data.fmp_client.requests.get", side_effect=RuntimeError("read timed out")
        ) as get:
            for _ in range(3):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "AAPL"})
            assert get.call_count == 3

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 0  # skipped, not issued

    def test_one_transport_error_does_not_open_the_cooldown(self, clock, client_settings):
        """A single flaky socket must not blind the platform to FMP for five
        minutes — the breaker needs CONSECUTIVE failures, not one."""
        with patch(
            "data.fmp_client.requests.get", side_effect=RuntimeError("connection reset")
        ):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 1  # not skipped — one failure is not a trend

    def test_cooldown_opens_after_the_threshold_and_skips_without_requesting(
        self, clock, client_settings, monkeypatch
    ):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 3)
        with patch("data.fmp_client.requests.get", return_value=_resp(429)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
            calls_during_first = get.call_count
            # Threshold is 3 and the first call already produced 3 rate-limited
            # responses (its retries included), so the cooldown is now open:
            # this must not touch the network at all.
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "MSFT"})
            assert get.call_count == calls_during_first

    def test_cooldown_expires_and_requests_resume(self, clock, client_settings, monkeypatch):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 3)
        with patch("data.fmp_client.requests.get", return_value=_resp(429)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})

        clock.now += 301.0  # past FMP_COOLDOWN_SECONDS
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 1

    def test_one_success_clears_the_consecutive_count(self, clock, client_settings, monkeypatch):
        """Two isolated 429s separated by a success must not accumulate toward
        the threshold — the breaker is for a sustained block, not noise."""
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 3)
        with patch(
            "data.fmp_client.requests.get",
            side_effect=[_resp(429), _resp(200), _resp(429), _resp(200)],
        ) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 4  # nothing was skipped

    def test_zero_threshold_disables_the_cooldown(self, clock, client_settings, monkeypatch):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 0)
        with patch("data.fmp_client.requests.get", return_value=_resp(429)) as get:
            for _ in range(3):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "AAPL"})
        # 3 calls x (1 attempt + 2 retries) — every one actually issued.
        assert get.call_count == 9

    def test_reset_clears_an_open_cooldown(self, clock, client_settings, monkeypatch):
        """Exactly what the root conftest fixture relies on: without this, a
        breaker-exercising test would silently turn every LATER test's FMP
        calls into zero-network skips."""
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 3)
        with patch("data.fmp_client.requests.get", return_value=_resp(429)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})

        reset_fmp_rate_limiter()

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 1


class TestAuthRejection:
    def test_401_raises_and_is_not_retried(self, clock, client_settings):
        with patch("data.fmp_client.requests.get", return_value=_resp(401)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1

    def test_401_does_not_advance_the_breaker(self, clock, client_settings, monkeypatch):
        """A rejected key is not evidence the host is unhealthy, and a cooldown
        cannot fix it — conflating the two would hide the real remedy."""
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 2)
        with patch("data.fmp_client.requests.get", return_value=_resp(401)) as get:
            for _ in range(4):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 4  # every one issued; nothing was skipped

    def test_401_logs_an_error_once_per_process(self, clock, client_settings, caplog):
        caplog.set_level(logging.ERROR, logger="data.fmp_client")
        with patch("data.fmp_client.requests.get", return_value=_resp(401)):
            for _ in range(5):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "AAPL"})

        rejected = [r for r in caplog.records if "FMP_API_KEY rejected" in r.message]
        assert len(rejected) == 1
        assert rejected[0].levelno == logging.ERROR


class TestDeadEndpoint:
    def test_403_marks_only_that_endpoint_dead_and_skips_the_next_call(
        self, clock, client_settings
    ):
        with patch("data.fmp_client.requests.get", return_value=_resp(403)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("institutional-ownership", {"symbol": "AAPL"})
            assert get.call_count == 1

        # Second call to the SAME path: zero network. A plan entitlement does
        # not change mid-run, so re-asking is a guaranteed-failing request.
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("institutional-ownership", {"symbol": "MSFT"})
        assert get.call_count == 0

    def test_402_restricted_endpoint_is_latched_like_a_403(self, clock, client_settings):
        """FMP refuses /batch-quote on Starter with HTTP 402 and a plain-text
        "Restricted Endpoint" body. It must latch as out of plan, not surface
        as an unparseable-body error that is retried every call."""
        from data.fmp_client import is_endpoint_out_of_plan

        resp = _resp(402)
        resp.text = (
            "Restricted Endpoint: This endpoint is not available under your "
            "current subscription please visit our subscription page"
        )
        resp.json.side_effect = ValueError("Expecting value")
        with patch("data.fmp_client.requests.get", return_value=resp) as get:
            with pytest.raises(FMPUnavailable, match="HTTP 402"):
                _fmp_get("batch-aftermarket-quote", {"symbols": "AAPL,MSFT"})
        assert get.call_count == 1
        assert is_endpoint_out_of_plan("batch-aftermarket-quote")
        assert not is_endpoint_out_of_plan("quote")

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("batch-aftermarket-quote", {"symbols": "AAPL"})
        assert get.call_count == 0

    def test_402_that_is_not_a_plan_restriction_is_transient(self, clock, client_settings, monkeypatch):
        """A billing/quota 402 on /quote must not latch it for the life of the
        daemon: it counts toward the cooldown, and the next call goes out."""
        from data.fmp_client import is_endpoint_out_of_plan

        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 5)
        resp = _resp(402)
        resp.text = "Payment required: your last invoice failed."
        with patch("data.fmp_client.requests.get", return_value=resp) as get:
            with pytest.raises(FMPUnavailable, match="not a plan restriction"):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1  # never retried in a tight loop
        assert not is_endpoint_out_of_plan("quote")

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1

    def test_non_plan_402s_open_the_cooldown(self, clock, client_settings, monkeypatch):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 2)
        resp = _resp(402)
        resp.text = "Bandwidth limit reached"
        with patch("data.fmp_client.requests.get", return_value=resp):
            for _ in range(2):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "AAPL"})
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPUnavailable, match="cooldown"):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 0

    def test_a_dead_endpoint_does_not_disable_the_others(self, clock, client_settings):
        """Starter serves /quote perfectly well while refusing Form 13F. One
        refusal must not take the working feeds down with it."""
        with patch("data.fmp_client.requests.get", return_value=_resp(403)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("institutional-ownership", {"symbol": "AAPL"})

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1

    def test_403_does_not_advance_the_breaker(self, clock, client_settings, monkeypatch):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 2)
        with patch("data.fmp_client.requests.get", return_value=_resp(403)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("etf/holdings", {"symbol": "SPY"})
            with pytest.raises(FMPUnavailable):
                _fmp_get("form-13f", {"symbol": "SPY"})

        # If those two 403s had advanced the breaker (threshold 2), this would
        # be skipped with zero network instead of issued.
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1

    def test_403_logs_an_error_once_per_endpoint(self, clock, client_settings, caplog):
        caplog.set_level(logging.ERROR, logger="data.fmp_client")
        with patch("data.fmp_client.requests.get", return_value=_resp(403)):
            for _ in range(3):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("form-13f", {"symbol": "AAPL"})

        dead = [r for r in caplog.records if "form-13f" in r.message]
        assert len(dead) == 1
        assert dead[0].levelno == logging.ERROR

    def test_a_200_body_with_an_entitlement_error_is_treated_as_a_403(
        self, clock, client_settings
    ):
        """FMP answers an out-of-plan endpoint with 200 + an error BODY at
        least as often as with a 403. A status-only check would hand the caller
        a dict that looks like data."""
        denied = _resp(
            200,
            payload={
                "Error Message": (
                    "Exclusive Endpoint: This endpoint is not available under "
                    "your current subscription. Please upgrade your plan."
                )
            },
        )
        with patch("data.fmp_client.requests.get", return_value=denied) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("institutional-ownership", {"symbol": "AAPL"})
            assert get.call_count == 1

        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("institutional-ownership", {"symbol": "MSFT"})
        assert get.call_count == 0

    def test_a_bare_access_denied_string_body_is_recognised(self, clock, client_settings):
        denied = _resp(200, payload="ACCESS DENIED. Please upgrade your plan.")
        with patch("data.fmp_client.requests.get", return_value=denied):
            with pytest.raises(FMPUnavailable):
                _fmp_get("form-13f", {"symbol": "AAPL"})

    def test_a_real_payload_is_not_mistaken_for_an_entitlement_error(
        self, clock, client_settings
    ):
        """Negative guard on the marker scan: a genuine record that happens to
        contain prose must not latch its endpoint dead for the whole process."""
        real = _resp(
            200,
            payload=[
                {
                    "symbol": "AAPL",
                    "description": "Apple Inc. designs premium endpoint devices.",
                }
            ],
        )
        with patch("data.fmp_client.requests.get", return_value=real) as get:
            assert _fmp_get("profile", {"symbol": "AAPL"})[0]["symbol"] == "AAPL"
            _fmp_get("profile", {"symbol": "MSFT"})
        assert get.call_count == 2  # endpoint never latched


class TestPerParameterPlanLatch:
    """FMP restricts some endpoints per parameter (``period=quarter``), not per
    path: a refused quarterly income statement must not latch the annual one
    (2026-11-17)."""

    def test_quarter_refusal_does_not_latch_annual(self, clock, client_settings):
        from data.fmp_client import income_statement, is_endpoint_out_of_plan

        with patch("data.fmp_client.requests.get", return_value=_resp(403)) as get:
            with pytest.raises(FMPUnavailable, match=r"income-statement\?period=quarter"):
                income_statement("AAPL", period="quarter")
        assert get.call_count == 1
        assert is_endpoint_out_of_plan("income-statement?period=quarter")
        assert not is_endpoint_out_of_plan("income-statement")
        assert not is_endpoint_out_of_plan("income-statement?period=annual")

        # Annual still goes to the network ...
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=[{"date": "x"}])) as get:
            assert income_statement("AAPL", period="annual") == [{"date": "x"}]
        assert get.call_count == 1
        # ... while the refused quarterly variant is skipped with zero network.
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPUnavailable, match="out of plan"):
                income_statement("MSFT", period="quarter")
        assert get.call_count == 0

    def test_bare_path_latch_still_covers_every_variant(self, clock, client_settings):
        from data import fmp_client

        fmp_client._mark_endpoint_dead("income-statement", "HTTP 403")
        assert fmp_client.is_endpoint_out_of_plan("income-statement?period=annual")
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPUnavailable, match="out of plan"):
                fmp_client.income_statement("AAPL", period="annual")
        assert get.call_count == 0

    def test_latch_key_only_uses_restricting_params(self):
        from data.fmp_client import _latch_key

        assert _latch_key("quote", {"symbol": "AAPL"}) == "quote"
        assert _latch_key("income-statement", {"symbol": "AAPL", "period": "quarter", "limit": 4}) \
            == "income-statement?period=quarter"
        assert _latch_key("income-statement", None) == "income-statement"

    def test_persisted_under_the_variant_key(self, clock, client_settings, tmp_path, monkeypatch):
        import json as _json

        from data.fmp_client import income_statement

        target = tmp_path / "fmp_plan_skips.json"
        monkeypatch.setattr("data.fmp_client._fmp_plan_skips_path_override", target)
        with patch("data.fmp_client.requests.get", return_value=_resp(403)):
            with pytest.raises(FMPUnavailable):
                income_statement("AAPL", period="quarter")
        rec = _json.loads(target.read_text())
        assert list(rec["endpoints"]) == ["income-statement?period=quarter"]
        assert rec["endpoints"]["income-statement?period=quarter"]["latches"][0]["reason"] == "HTTP 403"


class TestPlanSkipPersistence:
    """The latch is also recorded in OUTPUT_DIR/fmp_plan_skips.json so
    observability/data_health.py can see it from outside the process."""

    @pytest.fixture
    def skips_file(self, tmp_path, monkeypatch):
        path = tmp_path / "out" / "fmp_plan_skips.json"
        monkeypatch.setattr("data.fmp_client._fmp_plan_skips_path_override", path)
        return path

    @staticmethod
    def _restricted_402():
        resp = _resp(402)
        resp.text = "Restricted Endpoint: not available under your current subscription"
        resp.json.side_effect = ValueError("Expecting value")
        return resp

    def test_plan_402_is_persisted_with_pid_and_reason(self, clock, client_settings, skips_file):
        import json as _json

        with patch("data.fmp_client.requests.get", return_value=self._restricted_402()):
            with pytest.raises(FMPUnavailable):
                _fmp_get("batch-aftermarket-quote", {"symbols": "AAPL"})
        rec = _json.loads(skips_file.read_text())
        assert rec["schema_version"] == 2
        (latch,) = rec["endpoints"]["batch-aftermarket-quote"]["latches"]
        assert latch["reason"] == "HTTP 402"
        assert latch["pid"] == os.getpid()
        assert latch["first_latched_at"] == latch["last_latched_at"]
        # no temp files left behind
        assert [p.name for p in skips_file.parent.iterdir()] == ["fmp_plan_skips.json"]

    def test_first_latch_logs_error_later_process_logs_info(self, clock, client_settings,
                                                            skips_file, caplog):
        """The record only picks the log LEVEL: a restart that finds the endpoint
        already recorded logs INFO, yet still latches and still skips the call."""
        import logging
        from data import fmp_client

        with caplog.at_level(logging.INFO, logger="data.fmp_client"):
            with patch("data.fmp_client.requests.get", return_value=self._restricted_402()):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("batch-aftermarket-quote", {"symbols": "AAPL"})
        recs = [r for r in caplog.records if "not available on this account" in r.getMessage()]
        assert [r.levelno for r in recs] == [logging.ERROR]

        # "New process": in-memory latch cleared, record file kept.
        fmp_client._fmp_dead_endpoints.clear()
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="data.fmp_client"):
            with patch("data.fmp_client.requests.get", return_value=self._restricted_402()) as get:
                with pytest.raises(FMPUnavailable):
                    _fmp_get("batch-aftermarket-quote", {"symbols": "AAPL"})
            assert get.call_count == 1  # the file did NOT skip the request
            assert fmp_client.is_endpoint_out_of_plan("batch-aftermarket-quote")
        recs = [r for r in caplog.records if "not available on this account" in r.getMessage()]
        assert [r.levelno for r in recs] == [logging.INFO]

    def test_another_process_latch_is_kept_not_overwritten(self, clock, client_settings,
                                                           skips_file):
        """A script latching the same endpoint must not erase the daemon's latch
        (and vice versa): latches are kept per pid. A v1 flat entry is converted."""
        import json as _json

        skips_file.parent.mkdir(parents=True)
        skips_file.write_text(_json.dumps({"schema_version": 1, "endpoints": {
            "news/stock": {"reason": "HTTP 402", "first_latched_at": "2026-11-01T00:00:00+00:00",
                           "last_latched_at": "2026-11-01T00:00:00+00:00", "pid": 1}}}))
        with patch("data.fmp_client.requests.get", return_value=self._restricted_402()):
            with pytest.raises(FMPUnavailable):
                _fmp_get("news/stock", {"symbols": "AAPL"})
        with patch("data.fmp_client.requests.get", return_value=_resp(403)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("form-13f", {"symbol": "AAPL"})
        eps = _json.loads(skips_file.read_text())["endpoints"]
        assert set(eps) == {"news/stock", "form-13f"}
        by_pid = {x["pid"]: x for x in eps["news/stock"]["latches"]}
        assert set(by_pid) == {1, os.getpid()}
        assert by_pid[1]["last_latched_at"] == "2026-11-01T00:00:00+00:00"  # untouched
        assert eps["form-13f"]["latches"][0]["reason"] == "HTTP 403"

    def test_same_pid_relatch_keeps_first_latch_time(self):
        from data.fmp_client import _merge_latch

        a = _merge_latch(None, "HTTP 402", "2026-11-01T00:00:00+00:00", 7)
        b = _merge_latch(a, "HTTP 403", "2026-11-02T00:00:00+00:00", 7)
        (latch,) = b["latches"]
        assert latch["first_latched_at"] == "2026-11-01T00:00:00+00:00"
        assert latch["last_latched_at"] == "2026-11-02T00:00:00+00:00"
        assert latch["reason"] == "HTTP 403"

    def test_latches_are_capped_oldest_first(self):
        from data.fmp_client import FMP_PLAN_SKIPS_MAX_LATCHES, _merge_latch

        entry = None
        for pid in range(FMP_PLAN_SKIPS_MAX_LATCHES + 5):
            entry = _merge_latch(entry, "HTTP 402", f"2026-11-01T00:00:{pid:02d}+00:00", pid)
        pids = [x["pid"] for x in entry["latches"]]
        assert len(pids) == FMP_PLAN_SKIPS_MAX_LATCHES and pids[0] == 5

    def test_entitlement_body_is_persisted(self, clock, client_settings, skips_file):
        import json as _json

        denied = _resp(200, payload="ACCESS DENIED. Please upgrade your plan.")
        with patch("data.fmp_client.requests.get", return_value=denied):
            with pytest.raises(FMPUnavailable):
                _fmp_get("form-13f", {"symbol": "AAPL"})
        eps = _json.loads(skips_file.read_text())["endpoints"]
        assert eps["form-13f"]["latches"][0]["reason"] == "HTTP 200 with an entitlement error body"

    def test_non_plan_402_and_429_are_not_persisted(self, clock, client_settings, skips_file,
                                                    monkeypatch):
        monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
        billing = _resp(402)
        billing.text = "Payment required: your last invoice failed."
        with patch("data.fmp_client.requests.get", return_value=billing):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        with patch("data.fmp_client.requests.get", return_value=_resp(429)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert not skips_file.exists()

    def test_corrupt_existing_file_is_replaced_not_raised(self, clock, client_settings, skips_file):
        import json as _json

        skips_file.parent.mkdir(parents=True)
        skips_file.write_text("{not json")
        with patch("data.fmp_client.requests.get", return_value=_resp(403)):
            with pytest.raises(FMPUnavailable, match="HTTP 403"):
                _fmp_get("form-13f", {"symbol": "AAPL"})
        assert set(_json.loads(skips_file.read_text())["endpoints"]) == {"form-13f"}

    def test_unwritable_location_never_breaks_the_request_path(self, clock, client_settings,
                                                               tmp_path, monkeypatch):
        from data.fmp_client import is_endpoint_out_of_plan

        blocker = tmp_path / "a_file"
        blocker.write_text("x")
        monkeypatch.setattr("data.fmp_client._fmp_plan_skips_path_override",
                            blocker / "sub" / "fmp_plan_skips.json")
        with patch("data.fmp_client.requests.get", return_value=_resp(403)):
            with pytest.raises(FMPUnavailable, match="HTTP 403"):  # same error as before
                _fmp_get("form-13f", {"symbol": "AAPL"})
        assert is_endpoint_out_of_plan("form-13f")

    def test_default_path_is_under_output_dir(self, monkeypatch, tmp_path):
        from data import fmp_client

        monkeypatch.setattr(fmp_client, "_fmp_plan_skips_path_override", None)
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        assert fmp_client._fmp_plan_skips_path() == tmp_path / "fmp_plan_skips.json"


class TestEmptyPayloads:
    def test_an_empty_list_is_returned_not_raised(self, clock, client_settings):
        """"This symbol has no dividends" and "this endpoint is broken" are
        different facts; only the caller knows which one matters for its column."""
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=[])):
            assert _fmp_get("dividends", {"symbol": "AAPL"}) == []

    def test_an_empty_dict_is_returned_not_raised(self, clock, client_settings):
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload={})):
            assert _fmp_get("key-metrics-ttm", {"symbol": "AAPL"}) == {}

    def test_an_empty_payload_does_not_advance_the_breaker(
        self, clock, client_settings, monkeypatch
    ):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 2)
        with patch(
            "data.fmp_client.requests.get", return_value=_resp(200, payload=[])
        ) as get:
            for _ in range(4):
                _fmp_get("dividends", {"symbol": "AAPL"})
        assert get.call_count == 4

    def test_an_unparseable_body_raises_rather_than_returning_garbage(
        self, clock, client_settings
    ):
        resp = _resp(200)
        resp.json.side_effect = ValueError("Expecting value: line 1 column 1")
        with patch("data.fmp_client.requests.get", return_value=resp):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})


class TestCallStats:
    def test_calls_successes_and_failures_are_counted_per_endpoint(
        self, clock, client_settings
    ):
        with patch("data.fmp_client.requests.get", return_value=_resp(200)):
            _fmp_get("quote", {"symbol": "AAPL"})
            _fmp_get("quote", {"symbol": "MSFT"})
        with patch("data.fmp_client.requests.get", return_value=_resp(404)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("profile", {"symbol": "NOTATICKER"})

        stats = get_fmp_call_stats()
        assert stats["quote"]["calls"] == 2
        assert stats["quote"]["successes"] == 2
        assert stats["quote"]["failures"] == 0
        assert stats["profile"]["failures"] == 1
        assert stats["profile"]["successes"] == 0

    def test_zero_network_short_circuits_count_as_skipped_not_calls(
        self, clock, client_settings, monkeypatch
    ):
        """A high `skipped` with a low `calls` is the breaker doing its job.
        Collapsing the two would make an outage look like a quiet cycle."""
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 3)
        with patch("data.fmp_client.requests.get", return_value=_resp(429)):
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "MSFT"})  # cooldown open

        stats = get_fmp_call_stats()
        assert stats["quote"]["calls"] == 3      # 1 attempt + 2 retries
        assert stats["quote"]["skipped"] == 1    # the second call never issued

    def test_reset_clears_the_counters(self, clock, client_settings):
        with patch("data.fmp_client.requests.get", return_value=_resp(200)):
            _fmp_get("quote", {"symbol": "AAPL"})
        assert get_fmp_call_stats()["quote"]["calls"] == 1
        reset_fmp_rate_limiter()
        assert get_fmp_call_stats() == {}

    def test_the_snapshot_is_a_copy_not_the_live_dict(self, clock, client_settings):
        with patch("data.fmp_client.requests.get", return_value=_resp(200)):
            _fmp_get("quote", {"symbol": "AAPL"})
        snapshot = get_fmp_call_stats()
        snapshot["quote"]["calls"] = 999
        assert get_fmp_call_stats()["quote"]["calls"] == 1


class TestEndpointWrappers:
    def test_quote_hits_the_verified_path_with_an_upper_cased_symbol(
        self, clock, client_settings
    ):
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            quote("aapl")
        assert get.call_args.args[0].endswith("/quote")
        assert get.call_args.kwargs["params"]["symbol"] == "AAPL"

    def test_batch_quote_sends_one_comma_joined_symbols_param(self, clock, client_settings):
        """One request for the whole universe instead of 33 — the single
        largest rate-limit saving available."""
        from data import fmp_client

        # This account's plan refuses /batch-quote (NOT_IN_PLAN_PATHS); a plan
        # that serves it gets one comma-joined request.
        with patch.dict(fmp_client.NOT_IN_PLAN_PATHS):
            fmp_client.NOT_IN_PLAN_PATHS.pop("batch-quote", None)
            with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
                batch_quote(["aapl", "MSFT", " nvda ", ""])
        assert get.call_count == 1
        assert get.call_args.args[0].endswith("/batch-quote")
        assert get.call_args.kwargs["params"]["symbols"] == "AAPL,MSFT,NVDA"

    def test_historical_eod_builds_the_variant_path_and_date_range(
        self, clock, client_settings
    ):
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            historical_eod(
                "AAPL",
                variant="dividend-adjusted",
                from_date="2024-01-01",
                to_date="2024-12-31",
            )
        assert get.call_args.args[0].endswith(
            "/historical-price-eod/dividend-adjusted"
        )
        assert get.call_args.kwargs["params"]["from"] == "2024-01-01"
        assert get.call_args.kwargs["params"]["to"] == "2024-12-31"

    def test_an_unknown_eod_variant_raises_before_any_request(self, clock, client_settings):
        """A typo'd variant would otherwise build a path that 404s, which the
        caller would read as "this symbol has no history"."""
        with patch("data.fmp_client.requests.get") as get:
            with pytest.raises(ValueError):
                historical_eod("AAPL", variant="adjusted")
        assert get.call_count == 0

    def test_an_unknown_intraday_interval_raises_before_any_request(
        self, clock, client_settings
    ):
        with patch("data.fmp_client.requests.get") as get:
            with pytest.raises(ValueError):
                intraday("AAPL", "3hour")
        assert get.call_count == 0

    def test_intraday_builds_the_verified_hourly_path(self, clock, client_settings):
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            intraday("AAPL", "1hour")
        assert get.call_args.args[0].endswith("/historical-chart/1hour")

    def test_intraday_extended_flag_is_sent_only_when_asked(self, clock, client_settings):
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            intraday("AAPL", "5min", from_date="2026-11-18", to_date="2026-11-18")
        assert "extended" not in get.call_args.kwargs["params"]
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            intraday("AAPL", "5min", extended=True)
        assert get.call_args.kwargs["params"]["extended"] == "true"
        assert get.call_args.kwargs["timeout"]

    def test_sector_snapshot_always_sends_the_date(self, clock, client_settings):
        """The one new FMP feed with a real point-in-time story — an undated
        call would throw that away."""
        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            sector_pe_snapshot("2026-07-31")
        assert get.call_args.kwargs["params"]["date"] == "2026-07-31"

    def test_wrappers_return_the_raw_parsed_json_unmapped(self, clock, client_settings):
        """The client does no key mapping and no unit conversion — every scale
        decision lives in a pure, I/O-free consumer module so it can be tested
        without a single mock."""
        raw = [{"symbol": "AAPL", "debtToEquityRatioTTM": 1.5, "beta": 1.2}]
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=raw)):
            assert profile("AAPL") == raw


def _bars(dates: list, **extra) -> list:
    """A minimal ``historical_eod``-shaped payload — only ``date`` matters
    for these tests unless ``extra`` is used to make rows distinguishable
    (e.g. for the dedup/first-seen-wins test)."""
    return [{"symbol": "SPY", "date": d, **extra} for d in dates]


class TestHistoricalEodFullRange:
    """``historical_eod_full_range`` — pagination past FMP's undocumented,
    silent ~5,000-row-per-request cap on ``/historical-price-eod/{variant}``.

    Mocks at the ``historical_eod`` boundary (module-level function patch),
    not ``requests.get`` — this is testing the pagination/merge algorithm,
    not the HTTP layer, which ``TestEndpointWrappers`` above already covers.
    Mirrors ``tests/test_fmp_news.py::TestFMPNewsSource``'s pagination-test
    convention. None of these need the ``clock``/``client_settings``
    fixtures since ``historical_eod`` itself never runs.
    """

    def test_single_request_suffices_when_first_page_reaches_from_date(self):
        payload = _bars(["2010-01-01", "2010-01-02", "2010-01-03"])
        with patch("data.fmp_client.historical_eod", return_value=payload) as mock:
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2010-01-01", to_date="2010-01-03",
            )
        assert mock.call_count == 1
        assert [r["date"] for r in result] == ["2010-01-01", "2010-01-02", "2010-01-03"]

    def test_truncation_triggers_one_follow_up_call_with_corrected_to_date(self):
        first_page = _bars(["2006-10-05", "2006-10-06"])
        follow_up = _bars(["2005-01-01", "2005-01-02"])
        with patch(
            "data.fmp_client.historical_eod", side_effect=[first_page, follow_up]
        ) as mock:
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2005-01-01", to_date="2026-08-21",
            )
        assert mock.call_count == 2
        second_call_kwargs = mock.call_args_list[1].kwargs
        assert second_call_kwargs["from_date"] == "2005-01-01"
        assert second_call_kwargs["to_date"] == "2006-10-04"  # earliest - 1 day
        assert [r["date"] for r in result] == [
            "2005-01-01", "2005-01-02", "2006-10-05", "2006-10-06",
        ]

    def test_multiple_rounds_of_truncation_keep_paging_until_from_date_is_reached(self):
        page1 = _bars(["2015-01-01", "2015-01-02"])
        page2 = _bars(["2010-01-01", "2010-01-02"])
        page3 = _bars(["2000-01-01", "2000-01-02"])
        with patch(
            "data.fmp_client.historical_eod", side_effect=[page1, page2, page3]
        ) as mock:
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2000-01-01", to_date="2020-01-01",
            )
        assert mock.call_count == 3
        # Each follow-up's `to_date` derives from the PRIOR round's new
        # earliest date, not the original request's `to_date`.
        assert mock.call_args_list[1].kwargs["to_date"] == "2014-12-31"
        assert mock.call_args_list[2].kwargs["to_date"] == "2009-12-31"
        assert [r["date"] for r in result] == [
            "2000-01-01", "2000-01-02", "2010-01-01", "2010-01-02",
            "2015-01-01", "2015-01-02",
        ]

    def test_exhausted_history_stops_cleanly_on_empty_follow_up(self, caplog):
        """A follow-up bounded before the symbol's real IPO returns nothing —
        the loop must stop cleanly (not raise) and disclose via WARNING that
        the result is short of the requested ``from_date``."""
        page1 = _bars(["2015-01-01"])
        with patch(
            "data.fmp_client.historical_eod", side_effect=[page1, []]
        ) as mock, caplog.at_level(logging.WARNING, logger="data.fmp_client"):
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="1990-01-01", to_date="2020-01-01",
            )
        assert mock.call_count == 2
        assert [r["date"] for r in result] == ["2015-01-01"]
        assert any("exhausted history" in rec.message for rec in caplog.records)

    def test_no_new_earlier_dates_in_follow_up_stops_the_loop(self, caplog):
        """An anomalous follow-up that returns rows but none earlier than
        what's already collected must not spin forever — one more call, then
        stop, with a WARNING distinguishing this from clean completion."""
        page1 = _bars(["2015-01-01"])
        follow_up_no_progress = _bars(["2015-01-01"])  # same date, no progress
        with patch(
            "data.fmp_client.historical_eod",
            side_effect=[page1, follow_up_no_progress],
        ) as mock, caplog.at_level(logging.WARNING, logger="data.fmp_client"):
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="1990-01-01", to_date="2020-01-01",
            )
        assert mock.call_count == 2
        assert len(result) == 1  # deduped, not doubled
        assert any("no new earlier dates" in rec.message for rec in caplog.records)

    def test_max_requests_safety_stop_logs_warning_and_returns_partial(self, caplog):
        """A pathological response that keeps making SOME progress every
        round, but never reaches ``from_date``, must still be bounded by
        ``max_requests`` — never an unbounded call budget."""
        pages = [
            _bars(["2010-01-05"]),
            _bars(["2010-01-04"]),
            _bars(["2010-01-03"]),
            _bars(["2010-01-02"]),  # would be requested if the cap didn't hold
        ]
        with patch(
            "data.fmp_client.historical_eod", side_effect=pages
        ) as mock, caplog.at_level(logging.WARNING, logger="data.fmp_client"):
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="1900-01-01", to_date="2020-01-01",
                max_requests=3,
            )
        assert mock.call_count == 3  # never 4 — the 4th page is never consumed
        assert [r["date"] for r in result] == ["2010-01-03", "2010-01-04", "2010-01-05"]
        assert any("max_requests" in rec.message for rec in caplog.records)

    def test_dedup_correctness_on_overlapping_dates_between_pages(self):
        """Overlapping dates between the two pages must collapse to one row
        each, and the FIRST-seen row (from the earlier/original call) wins on
        conflict — not silently overwritten by the follow-up's version."""
        page1 = _bars(["2006-01-01", "2006-01-02"], source="page1")
        page2 = _bars(["2005-01-01", "2005-12-31", "2006-01-01"], source="page2")
        with patch(
            "data.fmp_client.historical_eod", side_effect=[page1, page2]
        ) as mock:
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2005-01-01", to_date="2006-01-02",
            )
        assert mock.call_count == 2
        dates = [r["date"] for r in result]
        assert dates == ["2005-01-01", "2005-12-31", "2006-01-01", "2006-01-02"]
        overlapping_row = next(r for r in result if r["date"] == "2006-01-01")
        assert overlapping_row["source"] == "page1"  # first-seen wins

    def test_first_call_empty_returns_empty_no_follow_up(self):
        with patch("data.fmp_client.historical_eod", return_value=[]) as mock:
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2010-01-01", to_date="2010-01-05",
            )
        assert result == []
        assert mock.call_count == 1

    def test_first_call_exception_propagates_unchanged(self):
        with patch(
            "data.fmp_client.historical_eod", side_effect=RuntimeError("boom")
        ) as mock, pytest.raises(RuntimeError, match="boom"):
            historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2010-01-01", to_date="2010-01-05",
            )
        assert mock.call_count == 1

    def test_follow_up_exception_returns_partial_result_with_warning(self, caplog):
        page1 = _bars(["2010-01-01"])
        with patch(
            "data.fmp_client.historical_eod",
            side_effect=[page1, RuntimeError("network blip")],
        ) as mock, caplog.at_level(logging.WARNING, logger="data.fmp_client"):
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2000-01-01", to_date="2020-01-01",
            )
        assert mock.call_count == 2
        assert [r["date"] for r in result] == ["2010-01-01"]
        assert any("follow-up request failed" in rec.message for rec in caplog.records)

    def test_result_is_sorted_ascending_by_date_regardless_of_input_order(self):
        scrambled = _bars(["2010-01-03", "2010-01-01", "2010-01-02"])
        with patch("data.fmp_client.historical_eod", return_value=scrambled):
            result = historical_eod_full_range(
                "SPY", variant="dividend-adjusted",
                from_date="2010-01-01", to_date="2010-01-03",
            )
        dates = [r["date"] for r in result]
        assert dates == sorted(dates)
        assert dates == ["2010-01-01", "2010-01-02", "2010-01-03"]


class TestCompanyProfile:
    """Unit tests for the gated company_profile(symbol) wrapper."""

    def test_company_profile_success_returns_first_record(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        mock_data = [
            {
                "symbol": "AAPL",
                "companyName": "Apple Inc.",
                "description": "Apple Inc. designs, manufactures, and markets smartphones...",
                "sector": "Technology",
                "industry": "Consumer Electronics",
                "exchange": "NASDAQ",
                "website": "https://www.apple.com",
                "ceo": "Timothy D. Cook",
                "mktCap": 3450000000000,
            }
        ]
        with patch("data.fmp_client.profile", return_value=mock_data) as mock_p:
            res = company_profile("AAPL")
            assert res == mock_data[0]
            mock_p.assert_called_once_with("AAPL")

    def test_company_profile_dict_return_handling(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        single_dict = {"symbol": "MSFT", "companyName": "Microsoft Corp", "description": "Software giant"}
        with patch("data.fmp_client.profile", return_value=single_dict):
            res = company_profile("MSFT")
            assert res == single_dict

    def test_company_profile_disabled_returns_none(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", False)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        with patch("data.fmp_client.profile") as mock_p, caplog.at_level(logging.INFO):
            res = company_profile("AAPL")
            assert res is None
            mock_p.assert_not_called()
            assert any("FMP_PROFILE_ENABLED is False" in rec.message for rec in caplog.records)

    def test_company_profile_missing_key_returns_none(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", None)
        with patch("data.fmp_client.profile") as mock_p, caplog.at_level(logging.INFO):
            res = company_profile("AAPL")
            assert res is None
            mock_p.assert_not_called()
            assert any("FMP_API_KEY is not configured" in rec.message for rec in caplog.records)

    def test_company_profile_empty_list_returns_none(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        with patch("data.fmp_client.profile", return_value=[]):
            res = company_profile("INVALID")
            assert res is None

    def test_company_profile_fmp_unavailable_caught_returns_none(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        with patch("data.fmp_client.profile", side_effect=FMPUnavailable("rate limit")), \
             caplog.at_level(logging.WARNING):
            res = company_profile("AAPL")
            assert res is None
            assert any("unavailable" in rec.message for rec in caplog.records)

    def test_company_profile_general_exception_caught_returns_none(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        with patch("data.fmp_client.profile", side_effect=RuntimeError("unexpected crash")), \
             caplog.at_level(logging.WARNING):
            res = company_profile("AAPL")
            assert res is None
            assert any("failed" in rec.message for rec in caplog.records)

    def test_company_profile_never_fabricates_description(self, monkeypatch):
        """Honesty mandate: no fabricated placeholder text or fake profile dictionaries."""
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        with patch("data.fmp_client.profile", return_value=None):
            res = company_profile("AAPL")
            assert res is None



class TestRequestSkippedSubclass:
    """Zero-network skips raise FMPRequestSkipped (still an FMPUnavailable)
    with a ``cause``; real failed requests stay plain FMPUnavailable."""

    def test_missing_key_cause(self, clock, monkeypatch):
        from data.fmp_client import FMPRequestSkipped

        monkeypatch.setattr(settings, "FMP_API_KEY", None)
        with pytest.raises(FMPRequestSkipped) as exc:
            _fmp_get("quote", {"symbol": "AAPL"})
        assert exc.value.cause == "no_api_key"
        assert isinstance(exc.value, FMPUnavailable)

    def test_cooldown_cause_and_real_failure_is_not_a_skip(self, clock, client_settings, monkeypatch):
        from data.fmp_client import FMPRequestSkipped

        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 1)
        with patch("data.fmp_client.requests.get", side_effect=RuntimeError("read timed out")):
            with pytest.raises(FMPUnavailable) as first:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert not isinstance(first.value, FMPRequestSkipped)  # a real request failed
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            with pytest.raises(FMPRequestSkipped) as exc:
                _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 0
        assert exc.value.cause == "cooldown"


# ---------------------------------------------------------------------------
# FMP plan PR 2a: measured plan table, HTTP 400, paths, country, strict pages
# ---------------------------------------------------------------------------
from data import fmp_client as _fmp_client_module  # noqa: E402


class TestPlanTableAndBadRequest:
    @pytest.mark.parametrize("path", sorted(_fmp_client_module.NOT_IN_PLAN_PATHS))
    def test_measured_out_of_plan_endpoints_make_zero_calls(self, clock, client_settings, path):
        from data.fmp_client import FMPRequestSkipped, is_endpoint_out_of_plan, is_outage

        with patch("data.fmp_client.requests.get") as get:
            with pytest.raises(FMPRequestSkipped) as exc:
                _fmp_get(path, {"symbol": "AAPL"})
        get.assert_not_called()
        assert exc.value.cause == "not_in_plan"
        assert not is_outage(exc.value)
        assert is_endpoint_out_of_plan(path)

    def test_400_raises_is_not_an_outage_and_never_latches(self, clock, client_settings):
        from data import fmp_client

        bad = _resp(400, payload={"Error Message": "Invalid date"})
        with patch("data.fmp_client.requests.get", return_value=bad) as get:
            with pytest.raises(fmp_client.FMPBadRequest) as exc:
                historical_eod("AAPL", variant="full", from_date="2026-13-01")
        assert get.call_count == 1  # not retried
        assert exc.value.kind == "http_400" and not fmp_client.is_outage(exc.value)
        assert not fmp_client.is_endpoint_out_of_plan("historical-price-eod/full")
        with patch("data.fmp_client.requests.get", return_value=_resp(200)) as get:
            assert historical_eod("AAPL", variant="full") == [{"symbol": "AAPL"}]
        assert get.call_count == 1

    @pytest.mark.parametrize("status", [200, 402, 403, 429])
    def test_a_quota_body_never_latches(self, clock, client_settings, monkeypatch, status):
        from data import fmp_client

        monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
        resp = _resp(status)
        resp.text = "Limit Reach . Please upgrade your plan or visit our documentation"
        resp.content = resp.text.encode()
        with patch("data.fmp_client.requests.get", return_value=resp):
            with pytest.raises(FMPUnavailable) as exc:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert exc.value.kind == "http_quota"
        assert not fmp_client.is_endpoint_out_of_plan("quote")

    def test_economics_calendar_sends_the_country(self, clock, client_settings):
        from data.fmp_client import economics_calendar

        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=[])) as get:
            economics_calendar("2026-12-01", "2026-12-31", country="US")
        assert get.call_args.kwargs["params"]["country"] == "US"
        with patch("data.fmp_client.requests.get", return_value=_resp(200, payload=[])) as get:
            economics_calendar("2026-12-01", "2026-12-31")
        assert "country" not in get.call_args.kwargs["params"]

    def test_peers_uses_the_stock_peers_path(self, clock, client_settings):
        from data.fmp_client import peers

        with patch("data.fmp_client.requests.get", return_value=_resp()) as get:
            peers("aapl")
        assert get.call_args.args[0].endswith("/stock-peers")

    def test_standard_deviation_wrapper_is_gone(self):
        from data import fmp_client

        assert not hasattr(fmp_client, "standard_deviation")


class TestDividendsJob:
    def test_job_is_forwarded_only_when_given(self, monkeypatch):
        from data import fmp_client

        seen = []
        monkeypatch.setattr(fmp_client, "_fmp_get",
                            lambda path, params=None, **kw: seen.append((path, params, kw)) or [])
        job = object()
        fmp_client.dividends("aapl", job=job)
        fmp_client.dividends("aapl")
        assert seen == [("dividends", {"symbol": "AAPL"}, {"job": job}), ("dividends", {"symbol": "AAPL"}, {})]


def _page(*dates):
    return [{"date": d, "close": 1.0} for d in dates]


class TestStrictFullRange:
    def _run(self, pages, **kw):
        from data import fmp_client

        calls = []

        def fake(symbol, *, variant, from_date=None, to_date=None, job=None):
            calls.append((from_date, to_date, job))
            item = pages.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with patch.object(fmp_client, "historical_eod", side_effect=fake):
            out = fmp_client.historical_eod_full_range("SPY", variant="full", from_date="2000-01-01",
                                                       to_date="2026-12-01", **kw)
        return out, calls

    def test_a_failed_follow_up_page_raises_in_strict_mode(self):
        from data.fmp_client import FMPIncompletePages, is_outage

        with pytest.raises(FMPIncompletePages) as exc:
            self._run([_page("2010-01-04", "2026-12-01"), FMPUnavailable("boom", kind="http_5xx")], strict=True)
        assert not is_outage(exc.value)
        # The default keeps returning the partial window (unchanged callers).
        out, _ = self._run([_page("2010-01-04", "2026-12-01"), FMPUnavailable("boom", kind="http_5xx")])
        assert [r["date"] for r in out] == ["2010-01-04", "2026-12-01"]

    def test_an_empty_follow_up_is_an_answer_not_a_failure(self):
        out, calls = self._run([_page("2010-01-04", "2026-12-01"), []], strict=True)
        assert [r["date"] for r in out] == ["2010-01-04", "2026-12-01"]
        assert calls[1][1] == "2010-01-03"

    def test_no_new_earlier_dates_or_max_requests_raise_in_strict_mode(self):
        from data.fmp_client import FMPIncompletePages

        with pytest.raises(FMPIncompletePages):
            self._run([_page("2010-01-04"), _page("2010-01-04")], strict=True)
        with pytest.raises(FMPIncompletePages):
            self._run([_page("2010-01-04"), _page("2005-01-03")], strict=True, max_requests=2)

    def test_job_is_passed_to_every_page(self):
        job = object()
        _, calls = self._run([_page("2010-01-04"), _page("2000-01-01")], job=job)
        assert [c[2] for c in calls] == [job, job]
