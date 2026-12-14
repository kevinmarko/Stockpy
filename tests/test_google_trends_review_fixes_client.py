"""Review fixes for data/google_trends_client.py (fetch_windows / build_client).

Covers: a 429 is never retried and opens the cooldown; timeouts back off and
retry through the shared request slot; a TrendReq constructor failure is a
client_error that opens the cooldown; a cooldown opening mid-download keeps the
windows already fetched (cut_short); a passed client is reused; the
fetch_overlapping_windows wrapper returns the windows; TrendReq gets a timeout.

pytrends is a lazy in-function import, so a fake ``pytrends.request`` module
is installed in ``sys.modules`` per test (no network).
"""
from unittest import mock
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data import google_trends_client as gtc


class _FakeTooManyRequestsError(Exception):
    """Stands in for pytrends.exceptions.TooManyRequestsError (matched by name)."""


_FakeTooManyRequestsError.__name__ = "TooManyRequestsError"


class _FakeResponseError(Exception):
    def __init__(self, code):
        super().__init__(f"The request failed: Google returned a response with code {code}")
        self.response = MagicMock(status_code=code)


def _frame(term="AAPL", n=5):
    dates = pd.date_range("2023-01-01", periods=n)
    return pd.DataFrame({term: list(range(1, n + 1)), "isPartial": [False] * n}, index=dates)


@pytest.fixture(autouse=True)
def _limiter_and_settings():
    gtc.reset_limiter_state()
    with mock.patch.multiple(
        "settings.settings",
        GOOGLE_TRENDS_ENABLED=True,
        GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS=0.0,
        GOOGLE_TRENDS_MAX_RETRIES=2,
        GOOGLE_TRENDS_COOLDOWN_THRESHOLD=3,
        GOOGLE_TRENDS_COOLDOWN_SECONDS=300.0,
    ):
        yield
    gtc.reset_limiter_state()


@pytest.fixture
def fake_trendreq():
    trend_req = MagicMock(name="TrendReq")
    module = MagicMock()
    module.TrendReq = trend_req
    with patch.dict("sys.modules", {"pytrends": MagicMock(), "pytrends.request": module}):
        yield trend_req


@pytest.fixture
def no_sleep():
    with mock.patch("data.google_trends_client.time.sleep") as sleep:
        yield sleep


@pytest.fixture
def slot_spy(monkeypatch):
    calls = []
    real = gtc.wait_for_request_slot

    def _spy(deadline=None):
        calls.append(deadline)
        return real(deadline)

    monkeypatch.setattr(gtc, "wait_for_request_slot", _spy)
    return calls


# 2023-01-01..2023-06-01 with 90/30 is three windows.
_START, _END = "2023-01-01", "2023-06-01"


@pytest.mark.parametrize("exc", [
    _FakeTooManyRequestsError("Google returned a response with code 429"),
    _FakeResponseError(429),
    Exception("The request failed: Google returned a response with code 429"),
])
def test_429_is_not_retried_and_opens_the_cooldown(fake_trendreq, no_sleep, exc):
    inst = fake_trendreq.return_value
    inst.interest_over_time.side_effect = [_frame(), exc, _frame()]

    res = gtc.fetch_windows("AAPL", _START, _END)

    assert inst.interest_over_time.call_count == 2  # window 1 ok, window 2 429, no retry
    assert len(res.windows) == 1
    assert res.cut_short is True
    assert res.client_error is None
    assert gtc.is_in_cooldown() is True
    no_sleep.assert_not_called()  # no backoff sleep on a 429


def test_timeout_backs_off_and_every_retry_takes_the_request_slot(fake_trendreq, no_sleep, slot_spy):
    import requests

    inst = fake_trendreq.return_value
    inst.interest_over_time.side_effect = [
        requests.exceptions.ReadTimeout("read timed out"),
        _frame(),
        _frame(),
        _frame(),
    ]

    res = gtc.fetch_windows("AAPL", _START, _END)

    assert len(res.windows) == 3
    assert res.cut_short is False and res.client_error is None
    assert inst.interest_over_time.call_count == 4
    # One slot for the client build + one per request, the retry included.
    assert len(slot_spy) == 1 + 4
    assert [c.args[0] for c in no_sleep.call_args_list] == [5.0]
    assert gtc.is_in_cooldown() is False
    assert gtc._consecutive_failures == 0  # the later success closed the streak


def test_5xx_retries_are_bounded_by_max_retries(fake_trendreq, no_sleep):
    inst = fake_trendreq.return_value
    inst.interest_over_time.side_effect = _FakeResponseError(503)
    with patch("settings.settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD", 10):
        res = gtc.fetch_windows("AAPL", _START, "2023-02-01")  # one window
    # MAX_RETRIES=2 -> 3 attempts, backoff 5 s then 10 s.
    assert inst.interest_over_time.call_count == 3
    assert [c.args[0] for c in no_sleep.call_args_list] == [5.0, 10.0]
    assert res.windows == [] and res.cut_short is False


def test_retry_count_is_capped_whatever_the_setting(fake_trendreq, no_sleep):
    inst = fake_trendreq.return_value
    inst.interest_over_time.side_effect = TimeoutError("slow")
    with mock.patch.multiple(
        "settings.settings", GOOGLE_TRENDS_MAX_RETRIES=1000, GOOGLE_TRENDS_COOLDOWN_THRESHOLD=0,
    ):
        gtc.fetch_windows("AAPL", _START, "2023-02-01")
    assert inst.interest_over_time.call_count == gtc._MAX_RETRIES_CAP + 1
    assert max(c.args[0] for c in no_sleep.call_args_list) <= gtc._MAX_BACKOFF_SECONDS


def test_constructor_failure_is_a_client_error_that_opens_the_cooldown(fake_trendreq):
    fake_trendreq.side_effect = ConnectionError("DNS resolution failed")

    res = gtc.fetch_windows("AAPL", _START, _END)

    assert res.windows == []
    assert res.client_error and "DNS resolution failed" in res.client_error
    assert gtc.is_in_cooldown() is True
    fake_trendreq.assert_called_once()

    # The next term sends nothing, not even another cookie GET.
    res2 = gtc.fetch_windows("MSFT", _START, _END)
    assert res2.cut_short is True and res2.client_error is None
    fake_trendreq.assert_called_once()


def test_build_client_failure_returns_none_and_opens_the_cooldown(fake_trendreq, slot_spy):
    fake_trendreq.side_effect = OSError("network down")
    assert gtc.build_client() is None
    assert gtc.is_in_cooldown() is True
    assert len(slot_spy) == 1  # the cookie GET was paced


def test_pytrends_missing_is_a_client_error():
    with patch.dict("sys.modules", {"pytrends": None, "pytrends.request": None}):
        res = gtc.fetch_windows("AAPL", _START, _END)
    assert res.windows == [] and res.client_error


def test_trendreq_gets_an_explicit_timeout(fake_trendreq):
    client = gtc.build_client()
    assert client is fake_trendreq.return_value
    assert fake_trendreq.call_args.kwargs["timeout"] == gtc._REQUEST_TIMEOUT


def test_cooldown_opening_mid_download_keeps_fetched_windows(fake_trendreq, no_sleep):
    inst = fake_trendreq.return_value
    # Window 1 succeeds; window 2 fails non-retryably and that failure
    # reaches the threshold (1) -> the cooldown opens after it.
    with patch("settings.settings.GOOGLE_TRENDS_COOLDOWN_THRESHOLD", 1):
        inst.interest_over_time.side_effect = [_frame(), ValueError("bad payload")]
        res = gtc.fetch_windows("AAPL", _START, _END)
    assert len(res.windows) == 1
    assert res.cut_short is True


def test_cooldown_found_open_at_top_of_window_keeps_fetched_windows(fake_trendreq, monkeypatch):
    inst = fake_trendreq.return_value
    inst.interest_over_time.return_value = _frame()
    real_success = gtc.note_request_success

    def _success_then_other_consumer_opens_cooldown():
        real_success()
        gtc.open_cooldown()  # e.g. the attention overlay hit a 429 meanwhile

    monkeypatch.setattr(gtc, "note_request_success", _success_then_other_consumer_opens_cooldown)
    res = gtc.fetch_windows("AAPL", _START, _END)
    assert inst.interest_over_time.call_count == 1
    assert len(res.windows) == 1
    assert res.cut_short is True


def test_passed_client_is_reused_across_fetches(fake_trendreq):
    inst = fake_trendreq.return_value
    inst.interest_over_time.return_value = _frame()

    client = gtc.build_client()
    r1 = gtc.fetch_windows("AAPL", _START, _END, client=client)
    r2 = gtc.fetch_windows("AAPL", _START, _END, client=client)

    fake_trendreq.assert_called_once()
    assert len(r1.windows) == 3 and len(r2.windows) == 3


def test_wrapper_returns_the_windows(fake_trendreq):
    fake_trendreq.return_value.interest_over_time.return_value = _frame()
    out = gtc.fetch_overlapping_windows("AAPL", _START, _END, window_days=90, overlap_days=30)
    assert isinstance(out, list) and len(out) == 3
    assert all(isinstance(s, pd.Series) for s in out)


def test_fetch_windows_never_raises_on_bad_dates():
    res = gtc.fetch_windows("AAPL", "nope", _END)
    assert res == gtc.TrendsFetchResult()
