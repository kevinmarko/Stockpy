"""ntfy push titles with non-Latin-1 characters (emoji, em dash, check mark).

Bug (2026-11-18): ``alerting.notify`` and ``alerting_mcp.notifier._send_ntfy``
put the title straight into the ``Title`` HTTP header. ``http.client`` encodes
header values as Latin-1, so a title such as "🔄 Rebalance" raised
``UnicodeEncodeError`` before anything was sent: the push was dropped (notify)
or the exception escaped to the caller (_send_ntfy only caught URLError /
OSError). The live daemon log showed 56 dropped alerts between 2026-11-16 and
2026-11-18.

Fix: ``alerting.ntfy_header_value`` sends non-ASCII titles as an RFC 2047
encoded word, which ntfy decodes (https://docs.ntfy.sh/publish/).

``notify`` is exercised end to end against a real local HTTP server, so the
request goes through the real ``urllib``/``http.client`` header encoding that
used to fail -- not a mock that would accept any string.
"""
from __future__ import annotations

import email.header
import http.server
import threading
import urllib.request

import pytest

import alerting
from alerting_mcp import notifier
from settings import settings

TITLES = [
    "InvestYo ✓ Complete",
    "🔄 Rebalance — 3 names",
    "🎯 Target hit",
    "Plain ASCII title",
]


def _decode(value: str) -> str:
    """Decode an RFC 2047 header value the way ntfy does."""
    parts = email.header.decode_header(value)
    return "".join(b.decode(c or "ascii") if isinstance(b, bytes) else b for b, c in parts)


class _Recorder(http.server.BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):  # noqa: N802 (http.server API)
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        type(self).received.append(
            {"title": self.headers.get("Title"), "priority": self.headers.get("Priority"),
             "body": body.decode("utf-8")}
        )
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):  # keep test output quiet
        pass


@pytest.fixture
def local_ntfy(monkeypatch):
    _Recorder.received = []
    server = http.server.HTTPServer(("127.0.0.1", 0), _Recorder)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(alerting, "_NTFY_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setattr(settings, "ALERT_NTFY_TOPIC", "test-topic")
    yield _Recorder.received
    server.shutdown()
    server.server_close()


class TestNtfyHeaderValue:
    @pytest.mark.parametrize("title", TITLES)
    def test_is_latin1_encodable_and_round_trips(self, title):
        value = alerting.ntfy_header_value(title)
        value.encode("latin-1")  # what http.client does; must not raise
        assert _decode(value) == title

    def test_ascii_passes_through_unchanged(self):
        assert alerting.ntfy_header_value("Plain ASCII title") == "Plain ASCII title"

    def test_non_ascii_uses_rfc2047_base64(self):
        value = alerting.ntfy_header_value("✓")
        assert value.startswith("=?UTF-8?B?") and value.endswith("?=")

    @pytest.mark.parametrize("title", ["two\nlines", "a\r\nb", "🔄 one\ntwo"])
    def test_line_breaks_are_flattened(self, title):
        value = alerting.ntfy_header_value(title)
        assert "\n" not in value and "\r" not in value
        assert "\n" not in _decode(value)


class TestNotifyEndToEnd:
    def test_raw_non_ascii_header_is_what_used_to_fail(self, local_ntfy):
        """Documents the bug: the unencoded title cannot be sent at all."""
        req = urllib.request.Request(
            url=f"{alerting._NTFY_BASE_URL}/test-topic", data=b"x", method="POST",
            headers={"Title": "🔄 Rebalance"},
        )
        with pytest.raises(UnicodeEncodeError):
            urllib.request.urlopen(req, timeout=5)  # nosec B310 (local test server)
        assert local_ntfy == []

    @pytest.mark.parametrize("title", TITLES)
    def test_push_arrives_with_original_title(self, local_ntfy, title):
        assert alerting.notify(title, "body ✓ ünïcode", priority="high") is True
        assert len(local_ntfy) == 1
        got = local_ntfy[0]
        assert _decode(got["title"]) == title
        assert got["priority"] == "high"
        assert got["body"] == "body ✓ ünïcode"


class TestMcpNotifier:
    @pytest.mark.parametrize("title", TITLES)
    def test_send_ntfy_headers_are_latin1_safe(self, monkeypatch, title):
        monkeypatch.setattr(settings, "ALERT_NTFY_TOPIC", "test-topic")
        sent = {}

        class _Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _fake_urlopen(req, timeout=None):
            # Same check http.client applies when it writes each header.
            for _, value in req.header_items():
                value.encode("latin-1")
            sent["title"] = req.get_header("Title")
            return _Resp()

        monkeypatch.setattr(notifier, "urlopen", _fake_urlopen)
        assert notifier._send_ntfy(title, "m") is True
        assert _decode(sent["title"]) == title

    def test_unexpected_error_is_swallowed_not_raised(self, monkeypatch):
        monkeypatch.setattr(settings, "ALERT_NTFY_TOPIC", "test-topic")

        def _raise(req, timeout=None):
            raise UnicodeEncodeError("latin-1", "x", 0, 1, "ordinal not in range(256)")

        monkeypatch.setattr(notifier, "urlopen", _raise)
        assert notifier._send_ntfy("t", "m") is False
