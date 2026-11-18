"""
tests/test_fmp_client_key_redaction.py
======================================
The FMP API key travels as a query parameter (``?apikey=...``), and
``requests`` quotes the full request URL in its transport exceptions
(``... Max retries exceeded with url: /stable/quote?symbol=AAPL&apikey=<KEY>``).
Before the 2026-11-18 data-pipeline review ``data/fmp_client.py::_fmp_get`` put
that text straight into ``FMPUnavailable`` (and chained the raw exception with
``from exc``), so callers' ``logger.error("... failed: %s", exc)`` wrote the
key to ``LOCAL_DATA_ROOT/logs/investyo.log`` -- which the ``read_platform_logs``
MCP tool returns, unredacted, to LLM clients.

Everything here is offline (``requests.get`` is patched; one test makes a real
``requests`` call to a closed localhost port so the exception text is the real
library's, not a hand-written imitation).
"""
from __future__ import annotations

import logging
import socket
from unittest.mock import patch

import pytest
import requests

from data import fmp_client
from data.fmp_client import (
    FMPUnavailable,
    _fmp_get,
    _redact_secrets,
    company_profile,
    get_fmp_call_stats,
    historical_eod_full_range,
    reset_fmp_rate_limiter,
)
from data.market_data import FMPProvider, MarketDataError
from settings import settings

SECRET = "SECRET_KEY_123"

_RAW_CONNECTION_ERROR = (
    "HTTPSConnectionPool(host='financialmodelingprep.com', port=443): Max "
    f"retries exceeded with url: /stable/quote?symbol=AAPL&apikey={SECRET} "
    "(Caused by NewConnectionError('<urllib3.connection.HTTPSConnection "
    "object at 0x7f>: Failed to establish a new connection: [Errno -3] "
    "Temporary failure in name resolution'))"
)


@pytest.fixture
def fmp_key(monkeypatch):
    """Key on the settings SINGLETON (never os.environ) + deterministic,
    network-free client knobs. The root conftest resets the module-level
    breaker state around every test; the explicit reset keeps this file
    self-evidently independent of that."""
    monkeypatch.setattr(settings, "FMP_API_KEY", SECRET)
    monkeypatch.setattr(settings, "FMP_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 5)
    monkeypatch.setattr(settings, "FMP_COOLDOWN_SECONDS", 300.0)
    reset_fmp_rate_limiter()
    yield SECRET
    reset_fmp_rate_limiter()


def _conn_error() -> requests.exceptions.ConnectionError:
    return requests.exceptions.ConnectionError(_RAW_CONNECTION_ERROR)


# ---------------------------------------------------------------------------
# The redaction helper, in isolation.
# ---------------------------------------------------------------------------
class TestRedactSecrets:
    @pytest.mark.parametrize("param", ["apikey", "api_key", "APIKEY", "ApiKey", "API_KEY", "api-key"])
    def test_masks_the_value_of_every_spelling(self, param):
        out = _redact_secrets(f"GET /stable/quote?symbol=AAPL&{param}=abc123XYZ&x=1", api_key="")
        assert "abc123XYZ" not in out
        assert f"{param}=***" in out
        assert "symbol=AAPL" in out and "&x=1" in out  # only the value is masked

    def test_key_param_first_in_the_query(self):
        out = _redact_secrets("/stable/quote?apikey=abc123XYZ&symbol=AAPL", api_key="")
        assert out == "/stable/quote?apikey=***&symbol=AAPL"

    def test_key_at_end_of_string(self):
        assert _redact_secrets("url ...?symbol=AAPL&apikey=abc123XYZ", api_key="") == (
            "url ...?symbol=AAPL&apikey=***"
        )

    def test_trailing_ampersand_is_preserved(self):
        assert _redact_secrets("?apikey=abc123XYZ&", api_key="") == "?apikey=***&"

    def test_value_ends_at_whitespace(self):
        out = _redact_secrets("with url: /q?apikey=abc123XYZ (Caused by X)", api_key="")
        assert out == "with url: /q?apikey=*** (Caused by X)"

    @pytest.mark.parametrize("quote", ["'", '"'])
    def test_value_ends_at_a_quote(self, quote):
        out = _redact_secrets(f"{quote}/q?apikey=abc123XYZ{quote} failed", api_key="")
        assert "abc123XYZ" not in out
        assert out == f"{quote}/q?apikey=***{quote} failed"

    def test_multiple_occurrences_are_all_masked(self):
        out = _redact_secrets("a?apikey=one111&b b?API_KEY=two222", api_key="")
        assert "one111" not in out and "two222" not in out

    def test_masks_the_literal_configured_key_outside_a_query(self):
        out = _redact_secrets(f"server echoed token {SECRET} in its body", api_key=SECRET)
        assert SECRET not in out
        assert "server echoed token *** in its body" == out

    def test_masks_the_url_encoded_literal_key(self):
        key = "ab/cd+ef=gh"
        out = _redact_secrets("echo ab%2Fcd%2Bef%3Dgh and ab%2Fcd%2Bef%3Dgh", api_key=key)
        assert "ab%2Fcd" not in out

    def test_is_pure_it_does_not_read_settings(self, monkeypatch):
        """No key passed -> only the ``apikey=`` pattern applies; the helper never
        reaches into ``settings`` (the caller already holds the key)."""
        monkeypatch.setattr(settings, "FMP_API_KEY", "configured-key-777")
        assert _redact_secrets("body: configured-key-777") == "body: configured-key-777"
        assert _redact_secrets("body: configured-key-777", "configured-key-777") == "body: ***"

    def test_very_short_literal_key_is_not_substring_masked(self):
        """A 2-char "key" would garble unrelated text; the ``apikey=`` pattern
        still covers the URL form."""
        assert _redact_secrets("abc plain text", api_key="ab") == "abc plain text"
        assert _redact_secrets("/q?apikey=ab", api_key="ab") == "/q?apikey=***"

    def test_clean_text_is_unchanged(self):
        text = "FMP returned HTTP 404 for 'quote'."
        assert _redact_secrets(text, api_key=SECRET) == text

    def test_accepts_an_exception_and_no_key(self):
        out = _redact_secrets(ValueError("bad ?apikey=abc123XYZ"))
        assert out == "bad ?apikey=***"

    def test_never_raises_on_a_hostile_str(self):
        class Hostile:
            def __str__(self) -> str:
                raise RuntimeError("no str for you")

        out = _redact_secrets(Hostile(), api_key=SECRET)
        assert isinstance(out, str) and SECRET not in out


# ---------------------------------------------------------------------------
# _fmp_get's transport-error branch.
# ---------------------------------------------------------------------------
class TestTransportErrorIsRedacted:
    def test_message_has_no_secret_and_keeps_the_exception_type(self, fmp_key):
        with patch("data.fmp_client.requests.get", side_effect=_conn_error()):
            with pytest.raises(FMPUnavailable) as info:
                _fmp_get("quote", {"symbol": "AAPL"})
        text = str(info.value)
        assert SECRET not in text
        assert "apikey=***" in text
        assert "ConnectionError" in text  # type survives, for triage
        assert "FMP transport error on 'quote'" in text
        assert "symbol=AAPL" in text  # the rest of the diagnostic is intact

    def test_raw_exception_is_not_reachable_through_the_chain(self, fmp_key):
        with patch("data.fmp_client.requests.get", side_effect=_conn_error()):
            with pytest.raises(FMPUnavailable) as info:
                _fmp_get("quote", {"symbol": "AAPL"})
        exc = info.value
        assert exc.__cause__ is None
        assert exc.__suppress_context__ is True
        # Stronger than "traceback hides it": a chain walk finds nothing either.
        assert exc.__context__ is None

    def test_formatted_traceback_has_no_secret(self, fmp_key):
        import traceback

        with patch("data.fmp_client.requests.get", side_effect=_conn_error()):
            with pytest.raises(FMPUnavailable) as info:
                _fmp_get("quote", {"symbol": "AAPL"})
        rendered = "".join(traceback.format_exception(info.value))
        assert SECRET not in rendered

    def test_breaker_accounting_is_unchanged(self, fmp_key):
        """The redaction must not have disturbed the failure bookkeeping."""
        with patch("data.fmp_client.requests.get", side_effect=_conn_error()) as get:
            with pytest.raises(FMPUnavailable):
                _fmp_get("quote", {"symbol": "AAPL"})
        assert get.call_count == 1  # transport errors are still never retried
        assert fmp_client._fmp_consecutive_failures == 1
        stats = get_fmp_call_stats()["quote"]
        assert stats["calls"] == 1 and stats["failures"] == 1

    def test_consecutive_transport_errors_still_open_the_cooldown(self, fmp_key, monkeypatch):
        monkeypatch.setattr(settings, "FMP_COOLDOWN_THRESHOLD", 2)
        with patch("data.fmp_client.requests.get", side_effect=_conn_error()):
            for _ in range(2):
                with pytest.raises(FMPUnavailable):
                    _fmp_get("quote", {"symbol": "AAPL"})
        with patch("data.fmp_client.requests.get") as get:
            with pytest.raises(FMPUnavailable, match="cooldown"):
                _fmp_get("quote", {"symbol": "MSFT"})
        assert get.call_count == 0

    def test_a_plain_non_requests_exception_is_redacted_too(self, fmp_key):
        with patch(
            "data.fmp_client.requests.get",
            side_effect=RuntimeError(f"boom api_key={SECRET}&symbol=AAPL"),
        ):
            with pytest.raises(FMPUnavailable) as info:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert SECRET not in str(info.value)
        assert "RuntimeError" in str(info.value)

    def test_literal_key_without_the_param_name_is_masked(self, fmp_key):
        with patch(
            "data.fmp_client.requests.get",
            side_effect=RuntimeError(f"proxy rejected credential {SECRET}"),
        ):
            with pytest.raises(FMPUnavailable) as info:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert SECRET not in str(info.value)

    def test_real_requests_exception_text_is_redacted(self, fmp_key, monkeypatch):
        """Not a hand-written imitation: a real ``requests`` ConnectionError
        from a closed localhost port, so this keeps proving the property if the
        library's message format changes."""
        for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy",
                    "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

        with socket.socket() as s:  # grab a port nothing is listening on
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        monkeypatch.setattr(settings, "FMP_BASE_URL", f"http://127.0.0.1:{port}/stable")
        monkeypatch.setattr(settings, "FMP_TIMEOUT_SECONDS", 2.0)

        # Premise: the real library really does leak the key in its message.
        try:
            requests.get(
                f"http://127.0.0.1:{port}/stable/quote",
                params={"symbol": "AAPL", "apikey": SECRET},
                timeout=2,
            )
        except requests.exceptions.ConnectionError as raw:
            if SECRET not in str(raw):
                pytest.skip("this requests version no longer quotes the URL in its error")
        else:  # pragma: no cover -- something is listening after all
            pytest.skip("port unexpectedly accepted the connection")

        with pytest.raises(FMPUnavailable) as info:
            _fmp_get("quote", {"symbol": "AAPL"})
        assert SECRET not in str(info.value)
        assert info.value.__cause__ is None and info.value.__context__ is None


# ---------------------------------------------------------------------------
# Other messages built from an exception.
# ---------------------------------------------------------------------------
class TestOtherMessagesAreRedacted:
    def test_unparseable_body_message_is_redacted_and_unchained(self, fmp_key):
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b"<html>not json</html>"
        with patch("data.fmp_client.requests.get", return_value=resp):
            with pytest.raises(FMPUnavailable) as info:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert "unparseable body" in str(info.value)
        assert SECRET not in str(info.value)
        assert info.value.__cause__ is None

    def test_unparseable_body_with_a_key_echoing_decoder_error(self, fmp_key):
        class _Resp:
            status_code = 200
            headers: dict = {}

            def json(self):
                raise ValueError(f"cannot decode ?apikey={SECRET}")

        with patch("data.fmp_client.requests.get", return_value=_Resp()):
            with pytest.raises(FMPUnavailable) as info:
                _fmp_get("quote", {"symbol": "AAPL"})
        assert SECRET not in str(info.value)

    def test_company_profile_warning_has_no_secret(self, fmp_key, monkeypatch, caplog):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        with patch("data.fmp_client.requests.get", side_effect=_conn_error()):
            with caplog.at_level(logging.DEBUG):
                assert company_profile("AAPL") is None
        assert caplog.records  # the failure was logged ...
        assert SECRET not in caplog.text  # ... without the key

    def test_company_profile_generic_exception_branch_is_redacted(
        self, fmp_key, monkeypatch, caplog
    ):
        monkeypatch.setattr(settings, "FMP_PROFILE_ENABLED", True)
        with patch(
            "data.fmp_client.profile",
            side_effect=RuntimeError(f"surprise ?apikey={SECRET}"),
        ):
            with caplog.at_level(logging.DEBUG):
                assert company_profile("AAPL") is None
        assert "surprise" in caplog.text
        assert SECRET not in caplog.text

    def test_full_range_follow_up_warning_has_no_secret(self, fmp_key, caplog):
        first = [{"date": "2026-06-01", "close": 1.0}]
        calls = {"n": 0}

        def _fake_eod(symbol, variant="dividend-adjusted", from_date=None, to_date=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return first
            raise RuntimeError(f"HTTPSConnectionPool: url: /x?apikey={SECRET} refused")

        with patch("data.fmp_client.historical_eod", side_effect=_fake_eod):
            with caplog.at_level(logging.DEBUG):
                rows = historical_eod_full_range(
                    "AAPL",
                    variant="dividend-adjusted",
                    from_date="2020-01-01",
                    to_date="2026-06-30",
                )
        assert rows == first  # partial result still returned
        assert "follow-up request failed" in caplog.text
        assert SECRET not in caplog.text


# ---------------------------------------------------------------------------
# The downstream logger the review actually traced the leak through.
# ---------------------------------------------------------------------------
class TestProviderLogsDoNotLeakTheKey:
    def test_get_latest_quote_failure_log_and_error_have_no_secret(self, fmp_key, caplog):
        provider = FMPProvider(api_key=SECRET)
        with patch("data.fmp_client.requests.get", side_effect=_conn_error()):
            with caplog.at_level(logging.DEBUG):
                with pytest.raises(MarketDataError) as info:
                    provider.get_latest_quote("AAPL")

        assert "FMPProvider.get_latest_quote(AAPL) failed" in caplog.text
        assert SECRET not in caplog.text
        assert SECRET not in str(info.value)

        # exc_info=True style rendering: walk every exception in the chain.
        seen, cur = [], info.value
        while cur is not None and cur not in seen:
            seen.append(cur)
            assert SECRET not in str(cur)
            cur = cur.__cause__ or cur.__context__
        assert len(seen) >= 2  # MarketDataError <- FMPUnavailable

    def test_log_record_args_and_exc_text_have_no_secret(self, fmp_key, caplog):
        """caplog.text is the formatted message; also check the raw record
        fields a structured handler (JSON/file) would serialise."""
        provider = FMPProvider(api_key=SECRET)
        with patch("data.fmp_client.requests.get", side_effect=_conn_error()):
            with caplog.at_level(logging.DEBUG):
                with pytest.raises(MarketDataError):
                    provider.get_latest_quote("AAPL")
        for rec in caplog.records:
            assert SECRET not in rec.getMessage()
            assert SECRET not in str(rec.args)
            assert SECRET not in (rec.exc_text or "")


def test_a_key_containing_an_ampersand_is_fully_masked():
    """The literal key is masked before the ``apikey=`` pattern, so a key with
    a character the pattern stops at ('&') leaves no tail behind."""
    from data.fmp_client import _redact_secrets

    key = "abcd&efgh1234"
    out = _redact_secrets(f"GET /quote?symbol=X&apikey={key} failed", api_key=key)
    assert "efgh1234" not in out and "abcd" not in out
