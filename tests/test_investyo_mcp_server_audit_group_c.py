"""Regression tests for the group-C audit fixes in investyo_mcp_server.py."""

from __future__ import annotations

import pytest

import investyo_mcp_server as srv


class TestCompareScreenSnapshotsSsrf:
    """f0351: route is appended to http://localhost:5173 without normalization."""

    @pytest.mark.parametrize(
        "route",
        ["@attacker.example/x", "//attacker.example", "/\\attacker", "/a b", "x@y"],
    )
    def test_hostile_routes_refused_without_fetch(self, route, monkeypatch):
        import urllib.request

        from settings import settings

        monkeypatch.setattr(settings, "BROWSER_DIAGNOSTICS_ENABLED", False)

        def _boom(*a, **k):
            raise AssertionError("must not fetch")

        monkeypatch.setattr(urllib.request, "urlopen", _boom)
        monkeypatch.setattr(urllib.request, "Request", _boom)
        out = srv.compare_screen_snapshots(route)
        assert "refused" in out

    def test_local_url_helper_normal_routes(self):
        assert srv._local_pwa_url("/signals") == "http://localhost:5173/signals"
        assert srv._local_pwa_url("signals?a=1") == "http://localhost:5173/signals?a=1"
        assert srv._local_pwa_url("/") == "http://localhost:5173/"
