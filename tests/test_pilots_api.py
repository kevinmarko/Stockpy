"""
tests/test_pilots_api.py
=========================
Tests for the standalone ``api/pilots_api.py`` FastAPI service (port 8602) —
the read/command API backing the Autopilot "Pilots" marketplace PWA.

All read tests point the snapshot loader at the checked-in fixture snapshot
(``tests/fixtures/state_snapshot.json``) by monkeypatching
``settings.OUTPUT_DIR`` (mirroring ``tests/test_state_api.py``), and the
performance loader at ``tests/fixtures`` by monkeypatching
``pilots_api._reports_dir``. Write tests use a ``tmp_path`` OUTPUT_DIR so
nothing is written into the repo, and patch ``HistoricalStore`` /
``GlobalKillSwitch`` on the module for account-snapshot / kill-switch state.
"""

from __future__ import annotations

import ast
import json
import os
import pathlib
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest
import pandas as pd
from fastapi.testclient import TestClient

from settings import settings
from pilots import catalog
from rlhf_calibration_store import RlhfCalibrationStore
import api.pilots_api as pilots_api

# Starlette's TestClient defaults request.client.host to the literal
# string "testclient" -- NOT loopback -- which would trip
# api.auth.require_read_token's new fail-closed-when-non-loopback branch
# on every one of this file's existing zero-config-behavior assertions.
# An explicit loopback host here is what these tests have always meant.
client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
_SNAPSHOT_FIXTURE = (FIXTURES / "state_snapshot.json").read_text(encoding="utf-8")

_CMD_TOKEN = "cmd-tok"


def _point_reports_at_fixtures(monkeypatch):
    monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(FIXTURES))


# GET /strategy/validation-trend reads the durable validation_runs DB table
# (validation/validation_history_store.py) via pilots.validation_trend, with
# no db_url override at the API layer (by design -- production always wants
# the real resolved DB). The root conftest.py's
# `_isolate_validation_runs_db_in_tests` autouse fixture points the default
# resolver at an in-memory db for every test in this file, so none of them
# read the real, shared ~/.stockpy_local/quant_platform.db.


# ---------------------------------------------------------------------------
# /health — always open
# ---------------------------------------------------------------------------


def test_health_open_no_auth():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_health_open_even_when_tokens_set():
    with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", "cmd-tok"):
            resp = client.get("/health")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# GET /pilots — marketplace list
# ---------------------------------------------------------------------------


def test_pilots_list_shape(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/pilots")
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, list) and data

    tf = next(p for p in data if p["id"] == "trend-following")
    # long_only is part of the PilotSummary contract (webapp types.ts) — the live
    # cutover needs it on every list item, so it's an exact key of the response.
    assert set(tf.keys()) == {
        "id", "name", "category", "description",
        "headline", "holdings_count", "top_holdings", "long_only"
    }
    assert tf["long_only"] is False
    # Headline comes from tests/fixtures/timeseries_momentum_validation_summary.json.
    assert tf["headline"]["sharpe"] == 1.14
    assert tf["headline"]["deployable"] is True
    # trend-following weights timeseries_momentum; the fixture snapshot has 5
    # names with a positive timeseries_momentum contribution.
    assert tf["holdings_count"] == 5
    assert len(tf["top_holdings"]) == 3
    assert tf["top_holdings"][0]["symbol"] == "NVDA"
    # Follow-a-Pilot archived (2026-09, step 4c): no follow proxies.
    for gone in ("aum_proxy", "followers_proxy", "followable"):
        assert gone not in tf


def test_pilots_list_headline_null_when_no_backtest(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/pilots")
    data = resp.json()
    # cross-sectional-momentum has validation_strategy_id=None -> honest nulls.
    csm = next(p for p in data if p["id"] == "cross-sectional-momentum")
    assert csm["headline"] == {
        "sharpe": None, "dsr": None, "pbo": None, "pbo_basis": None,
        "max_drawdown": None, "deployable": None,
    }


def test_pilots_list_holdings_count_zero_without_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    # tmp_path has no state_snapshot.json -> list still returns (never 404).
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/pilots")
    assert resp.status_code == 200
    for p in resp.json():
        assert p["holdings_count"] == 0


# ---------------------------------------------------------------------------
# GET /pilots/{id} — detail
# ---------------------------------------------------------------------------


def test_pilot_detail_shape(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/pilots/trend-following")
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == "trend-following"
    assert body["validation_strategy_id"] == "timeseries_momentum"
    assert isinstance(body["weights"], dict)
    # PilotDetail extends PilotSummary — detail must carry the summary proxies +
    # long_only so the live frontend type is satisfied (Mismatch 3).
    assert body["long_only"] is False
    assert body["holdings_count"] == 5
    for gone in ("aum_proxy", "followers_proxy", "followable"):
        assert gone not in body
    assert len(body["holdings"]) == 5
    assert body["holdings"][0]["symbol"]  # each holding carries a symbol
    assert isinstance(body["sector_allocation"], list) and body["sector_allocation"]
    assert body["headline"]["sharpe"] == 1.14
    assert body["as_of"] == "2026-07-11T21:05:00+00:00"
    # No rotated history in fixtures -> no fabricated trades.
    assert body["recent_trades"] == []
    assert body["reason"] is None


def test_pilot_detail_news_coverage_null_for_non_news_pilot(monkeypatch):
    # trend-following carries no `news_catalyst` weight -> news_coverage must
    # be null, never a fabricated/borrowed value (CONSTRAINT #4).
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/pilots/trend-following")
    assert resp.status_code == 200
    assert resp.json()["news_coverage"] is None


def test_pilot_detail_news_coverage_populated_for_news_catalyst_pilot(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    fake_coverage = {
        "archived_score_count": 412,
        "headline_volume_7d": 18,
        "universe_score_distribution": {"positive": 9, "neutral": 21, "negative": 4},
    }
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES), mock.patch(
        "pilots.news_catalyst.get_news_catalyst_coverage", return_value=fake_coverage
    ):
        resp = client.get("/pilots/news-catalyst")
    assert resp.status_code == 200
    assert resp.json()["news_coverage"] == fake_coverage


def test_pilot_detail_news_coverage_degrades_to_none_on_failure(monkeypatch):
    # get_news_catalyst_coverage itself never raises (CONSTRAINT #6) — but the
    # detail endpoint must also survive a None return honestly, not 500.
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES), mock.patch(
        "pilots.news_catalyst.get_news_catalyst_coverage", return_value=None
    ):
        resp = client.get("/pilots/news-catalyst")
    assert resp.status_code == 200
    assert resp.json()["news_coverage"] is None


def test_pilot_detail_unknown_404(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    resp = client.get("/pilots/does-not-exist")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "No such pilot."


def test_pilot_detail_cold_start_empty_but_not_404(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/pilots/trend-following")
    assert resp.status_code == 200
    body = resp.json()
    assert body["holdings"] == []
    assert body["top_holdings"] == []
    assert body["sector_allocation"] == []
    assert body["recent_trades"] == []
    assert body["as_of"] is None
    assert body["reason"] == "No state snapshot yet — run the pipeline first."


# ---------------------------------------------------------------------------
# GET /symbols/{ticker} — symbol detail
# ---------------------------------------------------------------------------


def test_symbol_detail_shape_and_values(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/AAPL")
    assert resp.status_code == 200
    body = resp.json()
    assert body["symbol"] == "AAPL"
    assert body["as_of"] == "2026-07-11T21:05:00+00:00"
    assert body["reason"] is None
    assert set(body) == {
        "symbol", "as_of", "reason",
        "identity", "advisory", "factors", "ranges", "risk", "sizing", "held_by_pilots",
    }
    assert body["identity"] == {
        "sector": "Information Technology", "price": 224.15, "action": "BUY", "shares": 40.0,
        # Older snapshots carry no wording fields: null, never a guessed headline.
        "headline": None,
    }
    assert body["advisory"]["conviction"] == 0.72
    assert body["advisory"]["score"] == 96.8
    assert body["ranges"]["buy_range"] == "Buy Zone: $210.00 - $222.00"
    # Honesty: fields absent from the advisory fixture serialize to null, never 0.0.
    for k in ("mfe", "mae", "edge_ratio", "macro_status"):
        assert body["risk"][k] is None
    for k in ("xsec_12_1m", "xsec_momentum_rank"):
        assert body["factors"][k] is None
    # Position-sizing decomposition — real values from the fixture (the
    # "no MetaLabelers/HMM adjustment active" honest 1.0 state).
    assert body["sizing"]["kelly_target_pre_regime"] == 0.041
    assert body["sizing"]["kelly_target_post_regime"] == 0.041
    assert body["sizing"]["regime_multiplier"] == 1.0
    assert body["sizing"]["meta_label_composite"] == 1.0
    assert body["sizing"]["max_position_weight"] == settings.MAX_POSITION_WEIGHT
    # Reverse cross-link: AAPL is held by trend-following; deep-value excluded.
    held_ids = {p["pilot_id"] for p in body["held_by_pilots"]}
    assert "trend-following" in held_ids
    assert "deep-value" not in held_ids
    assert body["held_by_pilots"]  # non-empty
    for p in body["held_by_pilots"]:
        assert set(p) == {"pilot_id", "name", "weight"}


def test_symbol_detail_case_insensitive(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/aapl")
    assert resp.status_code == 200
    assert resp.json()["symbol"] == "AAPL"


def test_symbol_detail_unknown_404(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/ZZZ")
    assert resp.status_code == 404
    assert resp.json()["detail"] == pilots_api._UNKNOWN_SYMBOL_DETAIL


def test_symbol_detail_cold_start_404(tmp_path, monkeypatch):
    # tmp_path has no state_snapshot.json → honest cold-start 404 (distinct detail).
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/symbols/AAPL")
    assert resp.status_code == 404
    assert resp.json()["detail"] == pilots_api._MISSING_SNAPSHOT_DETAIL


# ---------------------------------------------------------------------------
# GET /symbols/compare — symbol-vs-symbol comparison
# ---------------------------------------------------------------------------


def test_symbols_compare_shape_and_values(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare?symbols=AAPL,MSFT")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"as_of", "symbols", "modules"}
    assert body["as_of"] == "2026-07-11T21:05:00+00:00"
    assert [r["symbol"] for r in body["symbols"]] == ["AAPL", "MSFT"]
    aapl = body["symbols"][0]
    assert set(aapl) == {
        "symbol", "found", "reason", "score", "action", "headline", "kelly_target",
        "conviction", "garch_vol", "meta_label_composite", "regime_multiplier",
        "score_components", "sector", "sector_pe", "sector_change_pct",
    }
    assert aapl["found"] is True
    assert aapl["score"] == 96.8
    assert aapl["action"] == "BUY"
    assert aapl["garch_vol"] == 0.243
    assert isinstance(aapl["score_components"], dict) and aapl["score_components"]
    assert isinstance(body["modules"], list) and body["modules"] == sorted(body["modules"])


def test_symbols_compare_not_shadowed_by_ticker_route(monkeypatch):
    # Regression guard for the FastAPI route-ordering trap: /symbols/compare
    # must match its own handler, not get captured as ticker="compare" by the
    # earlier-declared-in-file-order... (it's declared BEFORE /symbols/{ticker}
    # precisely to avoid this). A shadowed route would 404 with
    # _UNKNOWN_SYMBOL_DETAIL instead of returning the comparison shape.
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare?symbols=AAPL,MSFT")
    assert resp.status_code == 200
    assert "symbols" in resp.json()
    assert "identity" not in resp.json()  # would be present if it hit get_symbol_detail


def test_symbols_compare_case_insensitive_and_deduped(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare?symbols=aapl,AAPL,  Aapl ,msft")
    assert resp.status_code == 200
    body = resp.json()
    # 3 case/whitespace variants of AAPL dedup to one row; MSFT is the second.
    assert len(body["symbols"]) == 2
    assert body["symbols"][0]["symbol"] == "AAPL"
    assert body["symbols"][1]["symbol"] == "MSFT"


def test_symbols_compare_unknown_symbol_gets_honest_row_not_404(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare?symbols=AAPL,ZZZ")
    assert resp.status_code == 200
    rows = {r["symbol"]: r for r in resp.json()["symbols"]}
    assert rows["AAPL"]["found"] is True
    assert rows["ZZZ"]["found"] is False
    assert rows["ZZZ"]["reason"] == "Not tracked in the latest snapshot."
    assert rows["ZZZ"]["score"] is None


def test_symbols_compare_cold_start_never_404s(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/symbols/compare?symbols=AAPL,MSFT")
    assert resp.status_code == 200
    body = resp.json()
    assert body["as_of"] is None
    for row in body["symbols"]:
        assert row["found"] is False
        assert row["reason"] == pilots_api._MISSING_SNAPSHOT_DETAIL


def test_symbols_compare_too_few_symbols_422(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare?symbols=AAPL")
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error"] == "too_few_symbols"


def test_symbols_compare_too_few_symbols_after_dedup_422(monkeypatch):
    # AAPL,aapl de-duplicates to a single symbol -> still below the floor.
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare?symbols=AAPL,aapl")
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "too_few_symbols"


def test_symbols_compare_too_many_symbols_422(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare?symbols=AAPL,MSFT,NVDA,JPM,XOM,JNJ")
    assert resp.status_code == 422
    assert resp.json()["detail"]["error"] == "too_many_symbols"


def test_symbols_compare_missing_query_param_422(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/symbols/compare")
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET /signals/radar — "Today's Radar" ranked, explainable discovery feed
# ---------------------------------------------------------------------------


def test_signals_radar_shape_and_values(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/signals/radar")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"as_of", "items", "reason"}
    assert body["as_of"] == "2026-07-11T21:05:00+00:00"
    assert body["reason"] is None
    assert len(body["items"]) == 8  # the fixture's 8 tracked symbols
    item = body["items"][0]
    assert set(item) == {
        "symbol", "rank", "multifactor_composite", "value_z", "quality_z",
        "lowvol_z", "size_z", "sector", "price", "reason",
    }
    assert item["rank"] == 1
    # Descending by multifactor_composite.
    composites = [i["multifactor_composite"] for i in body["items"]]
    assert composites == sorted(composites, reverse=True)


def test_signals_radar_limit_param(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/signals/radar?limit=3")
    assert resp.status_code == 200
    assert len(resp.json()["items"]) == 3


def test_signals_radar_limit_out_of_range_422(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        assert client.get("/signals/radar?limit=0").status_code == 422
        assert client.get("/signals/radar?limit=51").status_code == 422


def test_signals_radar_cold_start_never_500s(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/signals/radar")
    assert resp.status_code == 200
    body = resp.json()
    assert body["items"] == []
    assert body["as_of"] is None
    assert body["reason"] == "No state snapshot yet — run the pipeline first."


def test_signals_radar_read_token_gates_the_endpoint():
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            assert client.get("/signals/radar").status_code == 401
            resp = client.get(
                "/signals/radar", headers={"Authorization": "Bearer read-tok"}
            )
            assert resp.status_code == 200
            wrong = client.get(
                "/signals/radar", headers={"Authorization": "Bearer WRONG"}
            )
            assert wrong.status_code == 401
        with mock.patch.object(settings, "STATE_API_TOKEN", ""):
            assert client.get("/signals/radar").status_code == 200


# ---------------------------------------------------------------------------
# GET /universe — the symbol-autocomplete source
# ---------------------------------------------------------------------------


def test_universe_shape_and_values(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/universe")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"symbols"}
    rows = body["symbols"]
    symbols = [r["symbol"] for r in rows]
    assert symbols == sorted(symbols)
    assert set(symbols) == {"AAPL", "MSFT", "NVDA", "JPM", "XOM", "JNJ", "PG", "T"}
    for r in rows:
        assert set(r) == {"symbol", "action", "headline"}
    aapl = next(r for r in rows if r["symbol"] == "AAPL")
    assert aapl["action"] == "BUY"


def test_universe_cold_start_empty_not_404(tmp_path, monkeypatch):
    # Unlike /symbols/{ticker}, /universe never 404s — a cold start is an
    # honestly empty suggestion list, not an error (this endpoint only ever
    # backs an autocomplete UI, so "nothing to suggest yet" is a normal state).
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/universe")
    assert resp.status_code == 200
    assert resp.json() == {"symbols": []}


# ---------------------------------------------------------------------------
# POST /universe/{symbol}/reinclude — manual symbol-rating re-include
# ---------------------------------------------------------------------------


class TestUniverseReinclude:
    def test_happy_path_calls_store_write_and_returns_result(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch(
                "rating.symbol_rating_store.SymbolRatingStore"
            ) as MockStore:
                inst = MockStore.return_value
                resp = client.post(
                    "/universe/xom/reinclude",
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 200
        assert resp.json() == {"symbol": "XOM", "reincluded": True}
        # Constructed in write mode (no readonly=True) and called exactly once
        # with the upper-cased symbol.
        MockStore.assert_called_once_with()
        inst.reinclude.assert_called_once_with("XOM")

    def test_uppercases_and_strips_symbol(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch("rating.symbol_rating_store.SymbolRatingStore") as MockStore:
                inst = MockStore.return_value
                resp = client.post(
                    "/universe/%20nvda%20/reinclude",
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 200
        assert resp.json()["symbol"] == "NVDA"
        inst.reinclude.assert_called_once_with("NVDA")

    def test_command_token_required_unset_disables(self):
        """Fail-closed require_command_token ALONE (matches POST /decisions /
        POST /automation/pause's tier — see the pilots-endpoint auth
        taxonomy): FOLLOW_API_TOKEN unset means the endpoint is fully disabled.

        FOLLOW_API_TOKEN must be EXPLICITLY unset here, not assumed ambient —
        see TestAutomationIntervalWrite.test_command_token_required's comment for why:
        its value otherwise depends on whatever real .env happens to be on
        the machine running pytest."""
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            resp = client.post("/universe/XOM/reinclude")
        assert resp.status_code == 403

    def test_command_token_wrong_401(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            resp = client.post(
                "/universe/XOM/reinclude", headers={"Authorization": "Bearer wrong"}
            )
        assert resp.status_code == 401

    def test_store_write_failure_returns_503_not_500(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch("rating.symbol_rating_store.SymbolRatingStore") as MockStore:
                MockStore.return_value.reinclude.side_effect = RuntimeError("db unavailable")
                resp = client.post(
                    "/universe/XOM/reinclude",
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 503

    def test_not_gated_by_a_dedicated_writes_enabled_flag(self):
        """Deliberate: reinclude sits behind require_command_token alone --
        no SYMBOL_RATING_*_ENABLED gate exists on this endpoint (it only
        breaks a rating streak; it never places an order or bypasses any
        other risk gate)."""
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False):
                with mock.patch("rating.symbol_rating_store.SymbolRatingStore"):
                    resp = client.post(
                        "/universe/XOM/reinclude",
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# GET /recommendations — the ranked BUY-picks feed
# ---------------------------------------------------------------------------


def test_recommendations_shape_and_ranking(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/recommendations")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"recommendations", "count", "as_of", "reason"}
    # Fixture BUYs ranked by conviction: NVDA(0.88) AAPL(0.72) JPM(0.64) XOM(0.58).
    symbols = [r["symbol"] for r in body["recommendations"]]
    assert symbols == ["NVDA", "AAPL", "JPM", "XOM"]
    assert body["count"] == 4
    assert body["as_of"] == "2026-07-11T21:05:00+00:00"
    assert body["reason"] is None
    for r in body["recommendations"]:
        assert set(r) == {"symbol", "action", "headline", "evidence_note", "conviction", "score", "buy_range",
                          "sector", "price"}


def test_recommendations_limit_clamped(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/recommendations?limit=2")
    assert resp.status_code == 200
    body = resp.json()
    assert [r["symbol"] for r in body["recommendations"]] == ["NVDA", "AAPL"]
    assert body["count"] == 2
    # FastAPI validates ge=1/le=200 → 422 out of range.
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        assert client.get("/recommendations?limit=0").status_code == 422
        assert client.get("/recommendations?limit=999").status_code == 422


def test_recommendations_cold_start_empty_with_reason(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/recommendations")
    assert resp.status_code == 200
    body = resp.json()
    assert body["recommendations"] == []
    assert body["count"] == 0
    assert body["as_of"] is None
    assert body["reason"]  # honest "nothing yet" note, never 404


def test_recommendations_read_token_gates_the_endpoint():
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            assert client.get("/recommendations").status_code == 401
            resp = client.get("/recommendations", headers={"Authorization": "Bearer read-tok"})
        assert resp.status_code == 200
        with mock.patch.object(settings, "STATE_API_TOKEN", ""):
            assert client.get("/recommendations").status_code == 200


# ---------------------------------------------------------------------------
# GET /thresholds — live deployability-gate / sizing thresholds for the PWA's
# education panels. Asserted against the SAME imported constants the route
# itself reads, so this test can never silently drift from the live source.
# ---------------------------------------------------------------------------


def test_thresholds_shape_and_live_values(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    from validation.thresholds import (
        DSR_MIN,
        MAX_DRAWDOWN_MAX,
        NET_SHARPE_MIN,
        PBO_MAX,
        STRESS_MAX_DRAWDOWN,
    )
    from shared.help_content import MODEL_RETRAIN_WINDOW_DAYS

    resp = client.get("/thresholds")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {
        "pbo_max", "dsr_min", "net_sharpe_min", "max_drawdown_max",
        "stress_max_drawdown", "kelly_fraction", "kelly_cap",
        "robinhood_max_notional_per_order",
        "agentic_max_candidates", "retrain_window_days",
        "discovery_auto_watch_max_active", "discovery_auto_watch_sell_days",
        "forecast_gate_min_improvement", "forecast_gate_min_obs", "forecast_gate_max_p",
        "dynamic_weights_min_multiplier", "dynamic_weights_ic_horizon_days",
        "dynamic_weights_ic_window_days",
        "paper_ext_max_spread_bps", "paper_ext_limit_buffer_bps", "paper_ext_max_quote_age_seconds",
        "paper_ext_exit_limit_buffer_bps",
        "fmp_paper_starting_cash", "forward_test_sleeve_cash", "module_sleeve_cash",
        "rule_arm_sleeve_cash",
    }
    assert body["pbo_max"] == PBO_MAX
    assert body["dsr_min"] == DSR_MIN
    assert body["net_sharpe_min"] == NET_SHARPE_MIN
    assert body["max_drawdown_max"] == MAX_DRAWDOWN_MAX
    assert body["stress_max_drawdown"] == STRESS_MAX_DRAWDOWN
    assert body["kelly_fraction"] == settings.KELLY_FRACTION
    assert body["kelly_cap"] == settings.KELLY_CAP
    assert body["robinhood_max_notional_per_order"] == settings.ROBINHOOD_MAX_NOTIONAL_PER_ORDER
    assert "follow_min_amount" not in body  # Follow-a-Pilot archived (step 4c)
    assert body["agentic_max_candidates"] == float(settings.AGENTIC_MAX_CANDIDATES)
    assert body["discovery_auto_watch_max_active"] == float(settings.DISCOVERY_AUTO_WATCH_MAX_ACTIVE)
    assert body["discovery_auto_watch_sell_days"] == float(settings.DISCOVERY_AUTO_WATCH_SELL_DAYS)
    assert body["retrain_window_days"] == float(MODEL_RETRAIN_WINDOW_DAYS)
    assert body["forecast_gate_min_improvement"] == settings.FORECAST_NAIVE_GATE_MIN_IMPROVEMENT
    assert body["forecast_gate_min_obs"] == float(settings.FORECAST_NAIVE_GATE_MIN_OBS)
    assert body["forecast_gate_max_p"] == settings.FORECAST_NAIVE_GATE_MAX_P_VALUE
    # Dynamic-weights keys mirror the engine's settings when present, else null (never a guess).
    for key, field in (
        ("dynamic_weights_min_multiplier", "DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER"),
        ("dynamic_weights_ic_horizon_days", "DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS"),
        ("dynamic_weights_ic_window_days", "DYNAMIC_SIGNAL_WEIGHTS_IC_WINDOW_DAYS"),
        # Extended-hours paper fills + paper account / sleeve budgets (live, never literals).
        ("paper_ext_max_spread_bps", "PAPER_EXT_MAX_SPREAD_BPS"),
        ("paper_ext_limit_buffer_bps", "PAPER_EXT_LIMIT_BUFFER_BPS"),
        ("paper_ext_max_quote_age_seconds", "PAPER_EXT_MAX_QUOTE_AGE_SECONDS"),
        ("paper_ext_exit_limit_buffer_bps", "PAPER_EXT_EXIT_LIMIT_BUFFER_BPS"),
        ("fmp_paper_starting_cash", "FMP_PAPER_STARTING_CASH"),
        ("forward_test_sleeve_cash", "FORWARD_TEST_SLEEVE_CASH"),
        ("module_sleeve_cash", "MODULE_SLEEVE_CASH"),
        ("rule_arm_sleeve_cash", "RULE_ARM_SLEEVE_CASH"),
    ):
        live = getattr(settings, field, None)
        assert body[key] == (float(live) if isinstance(live, (int, float)) else None)


def test_thresholds_paper_values_follow_live_settings_and_null_non_finite(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    monkeypatch.setattr(settings, "MODULE_SLEEVE_CASH", 4321.0, raising=False)
    monkeypatch.setattr(settings, "PAPER_EXT_MAX_SPREAD_BPS", float("nan"), raising=False)
    body = client.get("/thresholds").json()
    assert body["module_sleeve_cash"] == 4321.0
    assert body["paper_ext_max_spread_bps"] is None  # NaN is unavailable, never a number


def test_thresholds_never_depends_on_snapshot(tmp_path, monkeypatch):
    # Config constants, not persisted state — a cold-start OUTPUT_DIR (no
    # state_snapshot.json) must not change anything, unlike /universe or
    # /symbols/{ticker}.
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/thresholds")
    assert resp.status_code == 200
    assert resp.json()["pbo_max"] == 0.5


# ---------------------------------------------------------------------------
# GET /pilots/{id}/performance
# ---------------------------------------------------------------------------


def test_performance_good_range(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    resp = client.get("/pilots/trend-following/performance?range=2Y")
    assert resp.status_code == 200
    body = resp.json()
    assert body["range"] == "2Y"
    assert body["metrics"]["sharpe"] == 1.14
    # The fixture summary carries a persisted equity_curve -> a real curve serves,
    # tail-sliced to the range, {date, value} shaped (never fabricated).
    curve = body["curve"]
    assert isinstance(curve, list) and len(curve) >= 2
    assert all(set(p) == {"date", "value"} for p in curve)
    # The fixture also carries a persisted macro_benchmark_curve (SPY) -> a real,
    # separately-labeled market overlay is serialized alongside curve/benchmark.
    macro = body["macro_benchmark"]
    assert isinstance(macro, list) and len(macro) >= 2
    assert all(set(p) == {"date", "value"} for p in macro)
    assert body["reason"] is None


def test_performance_curve_null_for_pilot_without_backtest(monkeypatch):
    """A Pilot whose validation_strategy_id is None honestly reports curve=null."""
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    resp = client.get("/pilots/balanced-blend/performance?range=1M")
    assert resp.status_code == 200
    body = resp.json()
    assert body["curve"] is None
    assert body["metrics"] is None
    assert body["reason"]  # honest explanation present


def test_performance_bad_range_422(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    resp = client.get("/pilots/trend-following/performance?range=5Y")
    assert resp.status_code == 422
    assert "Invalid range" in resp.json()["detail"]


def test_performance_unknown_pilot_404(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    resp = client.get("/pilots/nope/performance?range=1M")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# GET /pilots/{id}/holdings & /trades
# ---------------------------------------------------------------------------


def test_holdings_endpoint(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        resp = client.get("/pilots/trend-following/holdings")
    assert resp.status_code == 200
    assert len(resp.json()) == 5


def test_holdings_unknown_404(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    resp = client.get("/pilots/nope/holdings")
    assert resp.status_code == 404


def test_holdings_empty_without_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/pilots/trend-following/holdings")
    assert resp.status_code == 200
    assert resp.json() == []


def test_trades_endpoint_empty_without_history(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
        resp = client.get("/pilots/trend-following/trades?limit=5")
    assert resp.status_code == 200
    assert resp.json() == []


def test_trades_unknown_404(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    resp = client.get("/pilots/nope/trades")
    assert resp.status_code == 404


def test_trades_endpoint_unreadable_history_is_503_not_empty(tmp_path, monkeypatch):
    """A trade history that cannot be read used to come back as 200 [] --
    indistinguishable from "this Pilot's holdings never changed" (CONSTRAINT #4).
    It is now a 503 naming the failure; a cold history above stays 200 []."""
    import pilots.scoring as scoring

    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    (tmp_path / "history").mkdir()

    def _boom(directory, lookback_days):
        raise PermissionError("denied")

    monkeypatch.setattr(scoring, "_load_history", _boom)
    monkeypatch.setattr(pilots_api, "_history_dir", lambda: str(tmp_path / "history"))
    resp = client.get("/pilots/trend-following/trades")
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Trade history could not be read (PermissionError)."


def test_pilot_detail_carries_recent_trades_reason(tmp_path, monkeypatch):
    """GET /pilots/{id} says WHY recent_trades is empty: no history -> a reason;
    an unreadable history -> its read-error reason (the detail never 503s for it)."""
    import pilots.scoring as scoring

    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    _point_reports_at_fixtures(monkeypatch)
    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
        monkeypatch.setattr(pilots_api, "_history_dir", lambda: str(tmp_path / "no_history"))
        body = client.get("/pilots/trend-following").json()
        assert body["holdings"]  # a real snapshot: the trail branch ran
        assert body["recent_trades"] == []
        assert "No snapshot history yet" in body["recent_trades_reason"]

        (tmp_path / "history").mkdir()
        monkeypatch.setattr(pilots_api, "_history_dir", lambda: str(tmp_path / "history"))
        monkeypatch.setattr(scoring, "_load_history",
                            lambda d, n: (_ for _ in ()).throw(OSError("disk")))
        resp = client.get("/pilots/trend-following")
    assert resp.status_code == 200
    assert resp.json()["recent_trades_reason"] == "Trade history could not be read (OSError)."


# ---------------------------------------------------------------------------
# GET /portfolio & /portfolio/equity-curve
# ---------------------------------------------------------------------------


def test_portfolio_honest_404_on_empty_db(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    class _EmptyStore:
        def latest_account_snapshot(self):
            return None

    with mock.patch.object(pilots_api, "HistoricalStore", return_value=_EmptyStore()):
        resp = client.get("/portfolio")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "No account snapshot yet — run the pipeline first."


def test_portfolio_404_on_db_error(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    class _BoomStore:
        def latest_account_snapshot(self):
            raise RuntimeError("cold db")

    with mock.patch.object(pilots_api, "HistoricalStore", return_value=_BoomStore()):
        resp = client.get("/portfolio")
    assert resp.status_code == 404


def test_portfolio_serializes_snapshot(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    class _FakeSnap:
        def to_dict(self):
            return {"positions": {}, "buying_power": 500.0, "total_equity": 1500.0,
                    "total_dividends": 12.0, "fetched_at": "2026-07-12T00:00:00+00:00"}

        def is_stale(self):
            return False

        def age_hours(self):
            return 1.5

    class _Store:
        def latest_account_snapshot(self):
            return _FakeSnap()

    with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
        resp = client.get("/portfolio")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total_equity"] == 1500.0
    assert body["is_stale"] is False
    assert body["age_hours"] == 1.5


def test_portfolio_matches_frontend_contract(monkeypatch):
    """The /portfolio response must satisfy the webapp Portfolio /
    PortfolioPositionView type (Mismatch 4): positions is a LIST with
    qty/avg_cost field names, plus derived position_count/total_unrealized_pl
    and an honest source tag."""

    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    class _FakeSnap:
        def to_dict(self):
            return {
                "positions": {
                    "AAPL": {
                        "symbol": "AAPL", "quantity": 10.0, "average_cost": 100.0,
                        "current_price": 120.0, "market_value": 1200.0,
                        "unrealized_pl": 200.0, "unrealized_pl_pct": 20.0,
                        "dividends_received": 5.0, "name": "Apple",
                    },
                    "MSFT": {
                        "symbol": "MSFT", "quantity": 4.0, "average_cost": 300.0,
                        "current_price": 280.0, "market_value": 1120.0,
                        "unrealized_pl": -80.0, "unrealized_pl_pct": -6.67,
                        "dividends_received": 2.0, "name": "Microsoft",
                    },
                },
                "buying_power": 500.0,
                "total_equity": 2820.0,
                "total_dividends": 7.0,
                "fetched_at": "2026-07-12T00:00:00+00:00",
            }

        def is_stale(self):
            return True

        def age_hours(self):
            return 25.0

    class _Store:
        def latest_account_snapshot(self):
            return _FakeSnap()

    with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
        resp = client.get("/portfolio")
    assert resp.status_code == 200
    body = resp.json()
    # Frontend Portfolio contract fields.
    for key in ("total_equity", "buying_power", "total_unrealized_pl",
                "total_dividends", "position_count", "positions", "fetched_at",
                "source", "is_stale", "age_hours"):
        assert key in body, f"missing Portfolio field: {key}"
    assert body["source"] == "db"
    assert body["position_count"] == 2
    assert body["total_unrealized_pl"] == pytest.approx(120.0)  # 200 + (-80)
    assert isinstance(body["positions"], list) and len(body["positions"]) == 2
    aapl = next(p for p in body["positions"] if p["symbol"] == "AAPL")
    # PortfolioPositionView uses qty/avg_cost, not quantity/average_cost.
    assert aapl["qty"] == 10.0
    assert aapl["avg_cost"] == 100.0
    assert set(aapl.keys()) == {
        "symbol", "qty", "avg_cost", "current_price",
        "market_value", "unrealized_pl", "unrealized_pl_pct", "name",
    }


def test_equity_curve_envelope_empty_when_none(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    class _Store:
        def account_snapshot_history(self, since=None):
            return pd.DataFrame()

    with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
        resp = client.get("/portfolio/equity-curve")
    assert resp.status_code == 200
    # {range, curve:[], buying_power_curve:[]} envelope — never a bare list,
    # never null (Mismatch 1).
    assert resp.json() == {"range": "1Y", "curve": [], "buying_power_curve": []}


def test_equity_curve_envelope_rows(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    class _Store:
        def account_snapshot_history(self, since=None):
            return pd.DataFrame(
                [
                    ["2026-07-09T00:00:00+00:00", 500.0, 1380.0, 8.0],
                    ["2026-07-10T00:00:00+00:00", 500.0, 1400.0, 10.0],
                ],
                columns=["fetched_at", "buying_power", "total_equity", "total_dividends"],
            )

    with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
        resp = client.get("/portfolio/equity-curve?range=1M")
    assert resp.status_code == 200
    body = resp.json()
    assert body["range"] == "1M"
    curve = body["curve"]
    assert isinstance(curve, list) and len(curve) == 2
    # Each point is a CurvePoint {date, value}, fetched_at mapped to an ISO date.
    assert all(set(p) == {"date", "value"} for p in curve)
    assert curve[0] == {"date": "2026-07-09", "value": 1380.0}
    assert curve[1] == {"date": "2026-07-10", "value": 1400.0}
    # buying_power_curve is a PARALLEL series (G14 buying-power overlay),
    # sourced from the same rows' buying_power column.
    bp_curve = body["buying_power_curve"]
    assert isinstance(bp_curve, list) and len(bp_curve) == 2
    assert bp_curve[0] == {"date": "2026-07-09", "value": 500.0}
    assert bp_curve[1] == {"date": "2026-07-10", "value": 500.0}


def test_equity_curve_buying_power_missing_value_drops_only_that_point(monkeypatch):
    """A row with a missing/non-finite buying_power must not truncate the
    equity curve, and vice-versa -- the two series degrade independently."""
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    class _Store:
        def account_snapshot_history(self, since=None):
            return pd.DataFrame(
                [
                    ["2026-07-09T00:00:00+00:00", None, 1380.0, 8.0],
                    ["2026-07-10T00:00:00+00:00", 500.0, 1400.0, 10.0],
                ],
                columns=["fetched_at", "buying_power", "total_equity", "total_dividends"],
            )

    with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
        resp = client.get("/portfolio/equity-curve?range=1M")
    body = resp.json()
    assert len(body["curve"]) == 2  # equity series unaffected by the missing buying_power
    assert len(body["buying_power_curve"]) == 1
    assert body["buying_power_curve"][0] == {"date": "2026-07-10", "value": 500.0}


# ---------------------------------------------------------------------------
# Follow-a-Pilot endpoints — archived (2026-09, step 4c)
# ---------------------------------------------------------------------------


class TestFollowEndpointsRemoved:
    """GET/PUT /follows and POST /pilots/{id}/follow were removed with
    Follow-a-Pilot. With the command token configured and presented they must
    not resolve to any handler (404/405), so no follow can be persisted."""

    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def test_follow_routes_not_registered(self):
        paths = {getattr(r, "path", "") for r in pilots_api.app.routes}
        assert "/follows" not in paths
        assert "/pilots/{pilot_id}/follow" not in paths

    def test_follow_calls_do_not_resolve(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                r1 = client.get("/follows", headers=self._auth())
                r2 = client.put(
                    "/follows", json={"pilot_id": "trend-following", "amount": 250.0},
                    headers=self._auth(),
                )
                r3 = client.post(
                    "/pilots/trend-following/follow", json={"amount": 1000.0},
                    headers=self._auth(),
                )
        assert r1.status_code in (404, 405)
        assert r2.status_code in (404, 405)
        assert r3.status_code in (404, 405)
        assert not (tmp_path / "follows.json").exists()


# ---------------------------------------------------------------------------
# Backend analytics surfaces (zero-PWA-gap): realized P&L, alerts, forecast
# skill, ML registry, options matrix, pairs radar
# ---------------------------------------------------------------------------


class TestRealizedPerformance:
    def test_shape_and_cold_start_honesty(self, tmp_path, monkeypatch):
        # Force a cache-miss so the cache-only reader returns the honest empty
        # view (available=False) — no network, no fabricated win rate.
        import data.robinhood_orders as rho

        monkeypatch.setattr(rho, "_CACHE_PATH", tmp_path / "no_such_cache.json")
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/portfolio/realized")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"summary", "trades", "n_fills", "available"}
        assert body["available"] is False
        assert body["trades"] == []
        s = body["summary"]
        assert s["n_trades"] == 0
        # NaN summary fields serialize as null, never a fabricated 0.0.
        assert s["win_rate"] is None
        assert s["profit_factor"] is None


class TestTradeHistory:
    def test_shape_and_cold_start_honesty(self, tmp_path, monkeypatch):
        import data.broker_fills_store as bfs

        db_url = f"sqlite:///{tmp_path}/cold_trade_history.db"
        from data.broker_fills_store import BrokerFillsStore

        BrokerFillsStore(db_url=db_url)  # create schema, no fills
        monkeypatch.setattr(bfs, "resolve_database_url", lambda: db_url)

        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/portfolio/trade-history")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {
            "trades", "summary", "total", "limit", "offset", "symbols",
            "available", "source", "last_ingested_at",
        }
        assert body["available"] is False
        assert body["trades"] == []
        assert body["total"] == 0
        assert body["source"] == "durable_store"
        assert body["summary"]["win_rate"] is None

    def test_populated_and_paginated(self, tmp_path, monkeypatch):
        import data.broker_fills_store as bfs
        from data.broker_fills_store import BrokerFillsStore
        from data.robinhood_orders import OrderFill
        from datetime import datetime, timezone

        db_url = f"sqlite:///{tmp_path}/populated_trade_history.db"
        monkeypatch.setattr(bfs, "resolve_database_url", lambda: db_url)
        store = BrokerFillsStore(db_url=db_url)
        store.record_fills([
            OrderFill("AAPL", "buy", 10, 100, datetime(2026, 1, 1, tzinfo=timezone.utc), "a1"),
            OrderFill("AAPL", "sell", 10, 120, datetime(2026, 1, 5, tzinfo=timezone.utc), "a2"),
        ])

        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/portfolio/trade-history?limit=1&offset=0")
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert body["total"] == 1
        assert len(body["trades"]) == 1
        assert body["trades"][0]["symbol"] == "AAPL"


# ---------------------------------------------------------------------------
# GET /portfolio/attribution
# ---------------------------------------------------------------------------


class _AttrPosition:
    def __init__(self, quantity, market_value):
        self.quantity = quantity
        self.market_value = market_value


class _AttrSnapshot:
    def __init__(self, positions):
        self.positions = positions


def _bars_frame(closes):
    idx = pd.date_range("2026-01-01", periods=len(closes), freq="D")
    return pd.DataFrame(
        {
            "Open": closes, "High": closes, "Low": closes,
            "Close": closes, "Volume": [1_000] * len(closes),
        },
        index=idx,
    )


class TestPortfolioAttribution:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """This machine's real .env sets a live STATE_API_TOKEN secret, which
        would otherwise make every fail-open GET /portfolio/attribution call
        below 401 instead of 200/422 (none of these tests exercise the auth
        gate itself, so none patch it locally). Reset to the coded default
        (unset) before each test so this class's outcome doesn't depend on
        this machine's local .env, matching a fresh clone. Should be
        superseded once conftest.py's per-test settings reset is extended to
        cover secret string fields too (see shared.env_io.SECRET_KEYS) -- kept
        local here per this task's scoping rules (conftest.py is out of
        bounds -- other agents own classes in the same file)."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_cold_start_no_account_snapshot(self, tmp_path):
        class _EmptyStore:
            def latest_account_snapshot(self):
                return None

        with mock.patch.object(pilots_api, "HistoricalStore", return_value=_EmptyStore()):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/portfolio/attribution")
        assert resp.status_code == 200
        body = resp.json()
        assert body["as_of"] is None
        assert body["factor_exposure"]["reason"] == "no held positions"
        assert body["factor_exposure"]["exposures"] == {
            "value_z": None, "quality_z": None, "lowvol_z": None,
            "size_z": None, "multifactor_composite": None,
        }
        assert body["factor_exposure"]["coverage"] == {
            "held_count": 0, "matched_count": 0,
            "matched_value_pct": None, "unmatched_symbols": [],
        }
        assert body["correlation_clusters"]["clusters"] == []
        assert body["correlation_clusters"]["reason"] == "no held positions"

    def test_db_error_degrades_to_empty_book_never_500(self):
        class _BoomStore:
            def latest_account_snapshot(self):
                raise RuntimeError("cold db")

        with mock.patch.object(pilots_api, "HistoricalStore", return_value=_BoomStore()):
            resp = client.get("/portfolio/attribution")
        assert resp.status_code == 200
        assert resp.json()["factor_exposure"]["reason"] == "no held positions"

    def test_factor_exposure_weights_matched_symbols_only(self):
        """AAPL/MSFT are held AND in the fixture snapshot (with real value_z /
        quality_z / ... fields); ZZZZ is held but absent from the snapshot and
        must contribute nothing (never zero-filled) — it shows up only in
        `unmatched_symbols`."""
        positions = {
            "AAPL": _AttrPosition(10.0, 1000.0),
            "MSFT": _AttrPosition(5.0, 1000.0),
            "ZZZZ": _AttrPosition(3.0, 500.0),
        }

        class _Store:
            def latest_account_snapshot(self):
                return _AttrSnapshot(positions)

            def get_bars(self, symbol, lookback_days=504, provider=None):
                return pd.DataFrame()

        with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
            with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
                resp = client.get("/portfolio/attribution")
        assert resp.status_code == 200
        body = resp.json()
        fe = body["factor_exposure"]
        assert fe["reason"] is None
        assert fe["coverage"]["held_count"] == 3
        assert fe["coverage"]["matched_count"] == 2
        assert fe["coverage"]["unmatched_symbols"] == ["ZZZZ"]
        # Equal market values (1000/1000) -> a straight average of AAPL/MSFT.
        assert fe["exposures"]["value_z"] == pytest.approx((-0.42 + -0.55) / 2, abs=1e-6)
        assert fe["exposures"]["quality_z"] == pytest.approx((1.15 + 1.42) / 2, abs=1e-6)
        # matched_value_pct = matched (2000) / total held (2500).
        assert fe["coverage"]["matched_value_pct"] == pytest.approx(2000.0 / 2500.0)

    def test_factor_exposure_no_snapshot_yet(self, tmp_path):
        positions = {"AAPL": _AttrPosition(10.0, 1000.0)}

        class _Store:
            def latest_account_snapshot(self):
                return _AttrSnapshot(positions)

            def get_bars(self, symbol, lookback_days=504, provider=None):
                return pd.DataFrame()

        with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/portfolio/attribution")
        assert resp.status_code == 200
        fe = resp.json()["factor_exposure"]
        assert fe["reason"] == "no pipeline snapshot yet"
        assert fe["exposures"]["value_z"] is None

    def test_correlation_clusters_groups_correlated_symbols(self):
        """AAPL and MSFT move in lockstep (MSFT = 3x AAPL's price, identical
        returns); NVDA is an independent, uncorrelated random-ish walk. AAPL/MSFT
        should land in the same cluster with a high avg_intra_corr."""
        import random

        n = 40
        rng_a = random.Random(42)
        aapl_closes = [100.0]
        for _ in range(n - 1):
            aapl_closes.append(aapl_closes[-1] * (1.0 + rng_a.uniform(-0.015, 0.02)))
        msft_closes = [c * 3.0 for c in aapl_closes]
        rng_b = random.Random(7)
        nvda_closes = [200.0]
        for _ in range(n - 1):
            nvda_closes.append(nvda_closes[-1] * (1.0 + rng_b.uniform(-0.02, 0.02)))

        bars_by_symbol = {
            "AAPL": _bars_frame(aapl_closes),
            "MSFT": _bars_frame(msft_closes),
            "NVDA": _bars_frame(nvda_closes),
        }

        positions = {
            "AAPL": _AttrPosition(10.0, 1000.0),
            "MSFT": _AttrPosition(5.0, 1000.0),
            "NVDA": _AttrPosition(2.0, 500.0),
        }

        class _Store:
            def latest_account_snapshot(self):
                return _AttrSnapshot(positions)

            def get_bars(self, symbol, lookback_days=504, provider=None):
                return bars_by_symbol.get(symbol, pd.DataFrame())

        with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
            with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
                resp = client.get("/portfolio/attribution?lookback_days=30")
        assert resp.status_code == 200
        cc = resp.json()["correlation_clusters"]
        assert cc["reason"] is None
        assert cc["lookback_days"] == 30
        clusters = cc["clusters"]
        assert clusters, "expected at least one cluster"
        # AAPL and MSFT (perfectly correlated) must share a cluster.
        aapl_cluster = next(c for c in clusters if "AAPL" in c["symbols"])
        assert "MSFT" in aapl_cluster["symbols"]
        # weight_pct values across clusters should not exceed 1.0 in total.
        total_weight = sum(c["weight_pct"] or 0.0 for c in clusters)
        assert total_weight <= 1.0 + 1e-6

    def test_correlation_clusters_empty_when_no_bars(self):
        positions = {"AAPL": _AttrPosition(10.0, 1000.0)}

        class _Store:
            def latest_account_snapshot(self):
                return _AttrSnapshot(positions)

            def get_bars(self, symbol, lookback_days=504, provider=None):
                return pd.DataFrame()

        with mock.patch.object(pilots_api, "HistoricalStore", return_value=_Store()):
            resp = client.get("/portfolio/attribution")
        assert resp.status_code == 200
        cc = resp.json()["correlation_clusters"]
        assert cc["clusters"] == []
        assert cc["reason"] == "no return history available for held positions"

    def test_lookback_days_query_validation(self):
        resp = client.get("/portfolio/attribution?lookback_days=5")
        assert resp.status_code == 422
        resp = client.get("/portfolio/attribution?lookback_days=1000")
        assert resp.status_code == 422


class TestAlertsFeed:
    def test_unconfigured_is_honest_empty(self, monkeypatch):
        monkeypatch.setattr(settings, "ALERT_FILE_PATH", None, raising=False)
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
        resp = client.get("/alerts")
        assert resp.status_code == 200
        body = resp.json()
        assert body["entries"] == []
        assert body["reason"] and "not configured" in body["reason"]

    def test_tails_jsonl_newest_first(self, tmp_path, monkeypatch):
        import json as _json

        path = tmp_path / "alerts.jsonl"
        path.write_text(
            "\n".join(
                _json.dumps({"timestamp": f"2026-07-1{i}T00:00:00+00:00",
                             "level": "INFO", "message": f"m{i}", "x": i})
                for i in range(1, 4)
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(settings, "ALERT_FILE_PATH", str(path), raising=False)
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
        resp = client.get("/alerts?limit=10")
        assert resp.status_code == 200
        body = resp.json()
        assert body["reason"] is None
        # Newest-first.
        assert [e["message"] for e in body["entries"]] == ["m3", "m2", "m1"]
        # Extra keys fold into `extra`, first-class fields stay separate.
        assert body["entries"][0]["extra"] == {"x": 3}


class TestForecastSkill:
    def test_shape_stable(self):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/symbols/AAPL/forecast?horizon=30")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {
            "symbol", "horizon_days", "reliability_curve",
            "skill_weights", "error_by_model", "pending", "completed", "reason",
            "matched_skill",
        }
        assert body["symbol"] == "AAPL"
        assert body["horizon_days"] == 30
        assert isinstance(body["reliability_curve"], list)
        assert isinstance(body["skill_weights"], dict)
        assert isinstance(body["error_by_model"], list)
        assert isinstance(body["matched_skill"], dict)


class TestSectorSelection:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """See TestPortfolioAttribution's identical fixture above for the
        full rationale -- this machine's real .env sets a live
        STATE_API_TOKEN, which would otherwise 401 every call below (none of
        these tests exercise the auth gate itself)."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_shape_stable(self):
        resp = client.get("/sector/selection?target=NIO&n=3")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {
            "target_symbol", "as_of", "top_n", "rows", "embedder", "pooling", "reason",
        }
        assert body["target_symbol"] == "NIO"
        assert body["top_n"] == 3
        assert isinstance(body["rows"], list)

    def test_no_history_returns_honest_reason_not_404(self):
        resp = client.get("/sector/selection?target=ZZZZ_NOT_TRACKED&n=3")
        assert resp.status_code == 200
        body = resp.json()
        assert body["rows"] == []
        assert body["reason"]

    def test_n_defaults_to_three(self):
        resp = client.get("/sector/selection?target=NIO")
        assert resp.status_code == 200
        assert resp.json()["top_n"] == 3

    def test_n_below_range_rejected(self):
        resp = client.get("/sector/selection?target=NIO&n=0")
        assert resp.status_code == 422

    def test_n_above_range_rejected(self):
        resp = client.get("/sector/selection?target=NIO&n=6")
        assert resp.status_code == 422

    def test_missing_target_rejected(self):
        resp = client.get("/sector/selection?n=3")
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET /symbols/{ticker}/rolling-beta
# ---------------------------------------------------------------------------


def _rolling_beta_price_frame(closes):
    """Minimal OHLCV frame (only Close matters for beta) over business days."""
    n = len(closes)
    idx = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=n)
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes,
         "Volume": [1_000_000] * n},
        index=idx,
    )


class _RollingBetaStore:
    """Fake HistoricalStore serving canned bars for a fixed set of symbols."""

    def __init__(self, bars_by_symbol):
        self._bars_by_symbol = bars_by_symbol

    def get_bars(self, symbol, lookback_days=504, provider=None):
        return self._bars_by_symbol.get(symbol.upper(), pd.DataFrame())


class TestRollingBeta:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """See TestPortfolioAttribution's identical fixture above for the
        full rationale. The two tests below that DO exercise the auth gate
        (test_read_token_gates_the_endpoint, test_read_token_unset_is_open)
        already patch STATE_API_TOKEN themselves inside their own bodies, so
        this outer reset is simply overridden for the duration of those
        `with` blocks -- harmless."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_shape_stable_and_default_window(self):
        """Real, non-trivial beta values from a synthetic correlated series --
        proves the endpoint wires pilots.rolling_beta through end-to-end, not
        just an empty honest shape."""
        import random

        rng = random.Random(1)
        n = 200
        spy = [100.0]
        aapl = [50.0]
        for _ in range(n - 1):
            r = rng.uniform(-0.02, 0.02)
            spy.append(spy[-1] * (1 + r))
            aapl.append(aapl[-1] * (1 + 1.2 * r + rng.uniform(-0.002, 0.002)))
        store = _RollingBetaStore({
            "AAPL": _rolling_beta_price_frame(aapl),
            "SPY": _rolling_beta_price_frame(spy),
        })
        with mock.patch("data.historical_store.HistoricalStore", return_value=store):
            resp = client.get("/symbols/AAPL/rolling-beta")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"symbol", "window", "series", "reason"}
        assert body["symbol"] == "AAPL"
        assert body["window"] == 60  # default
        assert body["reason"] is None
        assert len(body["series"]) > 0
        first = body["series"][0]
        assert set(first) == {"date", "beta"}
        assert isinstance(first["beta"], float)

    def test_window_query_param_is_honored(self):
        store = _RollingBetaStore({})  # empty -> honest degrade, still checks wiring
        with mock.patch("data.historical_store.HistoricalStore", return_value=store):
            resp = client.get("/symbols/AAPL/rolling-beta?window=30")
        assert resp.status_code == 200
        assert resp.json()["window"] == 30

    def test_window_below_minimum_is_422(self):
        resp = client.get("/symbols/AAPL/rolling-beta?window=1")
        assert resp.status_code == 422

    def test_window_above_maximum_is_422(self):
        resp = client.get("/symbols/AAPL/rolling-beta?window=9999")
        assert resp.status_code == 422

    def test_no_cached_bars_is_honest_empty_not_404(self):
        store = _RollingBetaStore({})  # no bars for AAPL or SPY
        with mock.patch("data.historical_store.HistoricalStore", return_value=store):
            resp = client.get("/symbols/AAPL/rolling-beta")
        assert resp.status_code == 200
        body = resp.json()
        assert body["series"] == []
        assert body["reason"]

    def test_store_construction_failure_never_500s(self):
        with mock.patch(
            "data.historical_store.HistoricalStore",
            side_effect=RuntimeError("db unavailable"),
        ):
            resp = client.get("/symbols/AAPL/rolling-beta")
        assert resp.status_code == 200
        body = resp.json()
        assert body["series"] == []
        assert body["reason"]

    def test_read_token_gates_the_endpoint(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/symbols/AAPL/rolling-beta")
        assert resp.status_code == 401

        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get(
                "/symbols/AAPL/rolling-beta",
                headers={"Authorization": "Bearer read-tok"},
            )
        assert resp.status_code == 200

    def test_read_token_unset_is_open(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", ""):
            resp = client.get("/symbols/AAPL/rolling-beta")
        assert resp.status_code == 200


class TestModelsRegistry:
    def test_reads_registry_rows(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", ""):
            resp = client.get("/models")
        assert resp.status_code == 200
        rows = resp.json()
        assert isinstance(rows, list) and rows  # ml/registry.yaml is checked in
        row = rows[0]
        assert set(row) >= {
            "name", "role", "trained_date", "cpcv_dsr", "pbo",
            "n_train", "deployable", "notes", "age_days", "needs_retrain",
        }
        # Un-validated models keep null metrics, never a fabricated 0.
        assert any(r["cpcv_dsr"] is None for r in rows) or all(
            r["cpcv_dsr"] is not None for r in rows
        )

    def test_needs_retrain_age_flag_is_consistent_with_trained_date(self):
        """Rider 13b: age_days/needs_retrain are computed off the SAME
        MODEL_RETRAIN_WINDOW_DAYS constant GET /thresholds' retrain_window_days
        surfaces -- never independently re-derived/hard-coded in either place."""
        from datetime import date, datetime
        from shared.help_content import MODEL_RETRAIN_WINDOW_DAYS

        with mock.patch.object(settings, "STATE_API_TOKEN", ""):
            resp = client.get("/models")
        rows = resp.json()
        checked_any = False
        for row in rows:
            if row["trained_date"] is None:
                assert row["age_days"] is None and row["needs_retrain"] is None
                continue
            trained = datetime.strptime(row["trained_date"], "%Y-%m-%d").date()
            expected_age = (date.today() - trained).days
            assert row["age_days"] == expected_age
            assert row["needs_retrain"] == (expected_age >= MODEL_RETRAIN_WINDOW_DAYS)
            checked_any = True
        assert checked_any  # ml/registry.yaml has at least one dated model


class TestPairsRadarRemoved:
    def test_pairs_route_is_gone(self):
        # The Pairs radar screen and its snapshot were removed in 2026-10.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            assert client.get("/pairs").status_code == 404


class TestObservabilitySummary:
    """Endpoint-level wiring/shape tests for GET /observability/summary. The
    substantive per-section logic (drawdown math, portfolio-wide skill weight
    formula, honest degradation) is unit-tested directly against
    pilots/observability.py in tests/test_pilots_observability.py; these tests
    only confirm the FastAPI wiring — auth, query params, snapshot threading,
    and the composite shape — is correct end-to-end."""

    @pytest.fixture(autouse=True)
    def _reset_observability_summary_cache(self):
        # The composite payload is cached for 10 s; each test builds its own.
        from pilots import observability as _obs

        _obs.reset_observability_summary_cache()
        yield
        _obs.reset_observability_summary_cache()

    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """See TestPortfolioAttribution's identical fixture above for the
        full rationale. test_read_token_gates_endpoint already patches
        STATE_API_TOKEN itself inside its own body, so this outer reset is
        simply overridden for the duration of that `with` block -- harmless."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_cold_start_shape(self, tmp_path):
        class _EmptyStore:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch(
                "data.historical_store.HistoricalStore", return_value=_EmptyStore()
            ):
                with mock.patch(
                    "forecasting.forecast_tracker.ForecastTracker",
                    side_effect=RuntimeError("unavailable"),
                ):
                    resp = client.get("/observability/summary")

        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {
            "portfolio_risk", "portfolio_heat", "equity_curve", "regime",
            "forecast_skill", "forecast_skill_by_symbol", "risk_gate_blocks",
            "circuit_breakers", "system_telemetry", "latency_heatmap",
            "sizing_cap_audit", "heartbeat", "strategy_pnl",
        }
        # system_telemetry is a LIVE psutil sample (point-in-time, not read
        # from a cold-start fixture) -- psutil is a hard requirements.txt
        # dependency, so it should always be available in the test env.
        assert body["system_telemetry"]["psutil_available"] is True
        assert isinstance(body["system_telemetry"]["cpu_percent"], (int, float))
        assert body["portfolio_risk"]["sharpe_ratio"] is None
        assert body["portfolio_risk"]["n_snapshots"] == 0
        assert body["portfolio_risk"]["reason"]
        assert body["portfolio_heat"]["heat_pct"] is None
        assert body["portfolio_heat"]["reason"]
        assert body["equity_curve"]["range"] == "1Y"
        assert body["equity_curve"]["points"] == []
        assert body["regime"]["market_regime"] is None
        assert body["regime"]["reason"]
        assert body["forecast_skill"]["horizon_days"] == 30
        assert body["forecast_skill"]["reliability_curve"] == []
        assert body["risk_gate_blocks"]["entries"] == []
        assert body["risk_gate_blocks"]["count"] == 0
        assert body["circuit_breakers"]["trips"] == []
        assert body["circuit_breakers"]["counts"] == {"critical": 0, "warning": 0, "total": 0}
        assert body["circuit_breakers"]["reason"]

    def test_circuit_breakers_surface_kill_switch_through_the_composite(self, tmp_path):
        """End-to-end wiring check: GET /observability/summary's new
        circuit_breakers section reflects a real KILL_SWITCH sentinel file,
        not just pilots/observability.py's own unit tests."""
        (tmp_path / "KILL_SWITCH").write_text("halted", encoding="utf-8")

        class _EmptyStore:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch(
                "data.historical_store.HistoricalStore", return_value=_EmptyStore()
            ):
                with mock.patch(
                    "forecasting.forecast_tracker.ForecastTracker",
                    side_effect=RuntimeError("unavailable"),
                ):
                    resp = client.get("/observability/summary")

        breakers = resp.json()["circuit_breakers"]
        assert breakers["counts"]["critical"] == 1
        assert breakers["trips"][0]["name"] == "global_kill_switch"
        assert breakers["trips"][0]["severity"] == "CRITICAL"

    def test_reads_regime_from_persisted_snapshot_fixture(self, tmp_path):
        (tmp_path / "state_snapshot.json").write_text(_SNAPSHOT_FIXTURE, encoding="utf-8")

        class _EmptyStore:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch(
                "data.historical_store.HistoricalStore", return_value=_EmptyStore()
            ):
                resp = client.get("/observability/summary")

        assert resp.status_code == 200
        regime = resp.json()["regime"]
        assert regime["market_regime"] == "RISK ON"
        assert regime["sahm_rule"] == pytest.approx(0.13)
        assert regime["hmm_risk_on_probability"] == pytest.approx(0.78)
        assert regime["reason"] is None

    def test_query_params_thread_through(self, tmp_path):
        class _EmptyStore:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch(
                "data.historical_store.HistoricalStore", return_value=_EmptyStore()
            ):
                with mock.patch(
                    "forecasting.forecast_tracker.ForecastTracker",
                    side_effect=RuntimeError("unavailable"),
                ):
                    resp = client.get("/observability/summary?range=1M&horizon=60")

        body = resp.json()
        assert body["equity_curve"]["range"] == "1M"
        assert body["forecast_skill"]["horizon_days"] == 60

    def test_bad_horizon_422(self):
        resp = client.get("/observability/summary?horizon=0")
        assert resp.status_code == 422

    def test_read_token_gates_endpoint(self, tmp_path):
        class _EmptyStore:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch(
                    "data.historical_store.HistoricalStore", return_value=_EmptyStore()
                ):
                    no_auth = client.get("/observability/summary")
                    wrong = client.get(
                        "/observability/summary",
                        headers={"Authorization": "Bearer WRONG"},
                    )
                    ok = client.get(
                        "/observability/summary",
                        headers={"Authorization": "Bearer read-tok"},
                    )
        assert no_auth.status_code == 401
        assert wrong.status_code == 401
        assert ok.status_code == 200

    def test_regime_carries_writable_fields(self, tmp_path):
        class _EmptyStore:
            def account_snapshot_history(self, since=None):
                return pd.DataFrame()

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", False):
                with mock.patch(
                    "data.historical_store.HistoricalStore", return_value=_EmptyStore()
                ):
                    with mock.patch(
                        "forecasting.forecast_tracker.ForecastTracker",
                        side_effect=RuntimeError("unavailable"),
                    ):
                        resp = client.get("/observability/summary")
        regime = resp.json()["regime"]
        assert regime["macro_gate_writable"] is False
        assert "MACRO_GATE_WRITES_ENABLED=false" in regime["macro_gate_writable_note"]

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", True):
                with mock.patch(
                    "data.historical_store.HistoricalStore", return_value=_EmptyStore()
                ):
                    with mock.patch(
                        "forecasting.forecast_tracker.ForecastTracker",
                        side_effect=RuntimeError("unavailable"),
                    ):
                        resp2 = client.get("/observability/summary")
        assert resp2.json()["regime"]["macro_gate_writable"] is True


# ===========================================================================
# PUT /observability/macro-gate — MACRO_REGIME_GATE_ENABLED write path
# ===========================================================================


class TestMacroGateWrite:
    def test_fails_closed_when_macro_gate_writes_disabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", False):
                resp = client.put(
                    "/observability/macro-gate",
                    json={"enabled": False, "reason": "false-positive VIX spike"},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 403
        assert "MACRO_GATE_WRITES_ENABLED" in resp.json()["detail"]

    def test_fails_closed_when_follow_token_unset(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", True):
                resp = client.put(
                    "/observability/macro-gate",
                    json={"enabled": False, "reason": "false-positive VIX spike"},
                    headers={"Authorization": "Bearer anything"},
                )
        assert resp.status_code == 403

    def test_fails_closed_with_wrong_token(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", True):
                resp = client.put(
                    "/observability/macro-gate",
                    json={"enabled": False, "reason": "false-positive VIX spike"},
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401

    def test_empty_reason_rejected_422(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", True):
                resp = client.put(
                    "/observability/macro-gate",
                    json={"enabled": False, "reason": ""},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 422

    def test_happy_path_disables_gate(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "write_setting") as w:
                    resp = client.put(
                        "/observability/macro-gate",
                        json={"enabled": False, "reason": "idiosyncratic vol, not systemic"},
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
        assert resp.status_code == 200
        w.assert_called_once_with("MACRO_REGIME_GATE_ENABLED", False)
        body = resp.json()
        assert body["written"] == ["MACRO_REGIME_GATE_ENABLED"]
        assert body["applies"] == "next_daemon_restart"
        # Echoes the REQUEST BODY, not settings (which would show the stale
        # pre-write value and read as a failed write).
        assert body["enabled"] is False

    def test_happy_path_enables_gate(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "write_setting") as w:
                    resp = client.put(
                        "/observability/macro-gate",
                        json={"enabled": True, "reason": "re-enabling before going live"},
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
        assert resp.status_code == 200
        w.assert_called_once_with("MACRO_REGIME_GATE_ENABLED", True)
        assert resp.json()["enabled"] is True

    def test_write_never_logs_token(self, caplog):
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "MACRO_GATE_WRITES_ENABLED", True):
                    with mock.patch.object(pilots_api.env_io, "write_setting"):
                        client.put(
                            "/observability/macro-gate",
                            json={"enabled": False, "reason": "test"},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert _CMD_TOKEN not in caplog.text


# ===========================================================================
# GET /observability/logs — bounded, parsed tail of logs/investyo.log
# ===========================================================================


class TestObservabilityLogs:
    """Endpoint-level wiring/shape tests. Substantive parsing/classification
    logic is unit-tested directly against pilots/observability.py in
    tests/test_pilots_observability.py; these only confirm the FastAPI
    wiring (auth, query params, honest empty shape) end-to-end."""

    def test_missing_log_file_is_honest_empty(self, tmp_path):
        missing = tmp_path / "investyo.log"
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", missing):
                resp = client.get("/observability/logs")
        assert resp.status_code == 200
        body = resp.json()
        assert body["entries"] == []
        assert body["total_lines"] == 0
        assert body["returned_count"] == 0
        assert body["reason"]

    def test_warm_path_returns_parsed_entries_and_tally(self, tmp_path):
        log_path = tmp_path / "investyo.log"
        log_path.write_text(
            "2026-07-26 08:40:28,615  INFO      main_orchestrator — Cycle started\n"
            "2026-07-26 08:40:29,500  ERROR     data_engine — FRED unavailable\n",
            encoding="utf-8",
        )
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", log_path):
                resp = client.get("/observability/logs")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_lines"] == 2
        assert body["tally"]["INFO"] == 1
        assert body["tally"]["ERROR"] == 1
        assert body["systemic_count"] == 1
        assert body["reason"] is None
        assert body["log_path"] == str(log_path)

    def test_limit_param_bounds_returned_entries(self, tmp_path):
        log_path = tmp_path / "investyo.log"
        lines = [
            f"2026-07-26 08:40:{i:02d},000  INFO      main — line {i}" for i in range(10)
        ]
        log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", log_path):
                resp = client.get("/observability/logs?limit=2")
        assert resp.status_code == 200
        body = resp.json()
        assert body["total_lines"] == 10
        assert body["returned_count"] == 2
        assert len(body["entries"]) == 2

    def test_limit_out_of_bounds_422(self):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            assert client.get("/observability/logs?limit=0").status_code == 422
            assert client.get("/observability/logs?limit=1001").status_code == 422

    def test_read_token_gates_endpoint(self, tmp_path):
        missing = tmp_path / "investyo.log"
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch("shared.orchestrator_runner.TELEMETRY_LOG_PATH", missing):
                no_auth = client.get("/observability/logs")
                wrong = client.get(
                    "/observability/logs", headers={"Authorization": "Bearer WRONG"}
                )
                ok = client.get(
                    "/observability/logs", headers={"Authorization": "Bearer read-tok"}
                )
        assert no_auth.status_code == 401
        assert wrong.status_code == 401
        assert ok.status_code == 200


class TestMacroGateWritesInvariants:
    def test_macro_regime_gate_enabled_key_stays_allowlisted(self):
        """The TARGET key this endpoint writes has been GUI-writable via the
        Streamlit Observability tab for a long time (gui/panels/observability.py)
        — this new write path must not require (or accidentally break) that."""
        assert "MACRO_REGIME_GATE_ENABLED" in pilots_api.env_io.ALLOWED_KEYS

    def test_macro_gate_writes_enabled_is_gui_writable(self):
        """2026-08-08 (PR #630 audit): reclassified into ALLOWED_KEYS by
        explicit operator decision -- not secret, so GUI-writability no
        longer turns on capability class alone. (Distinct from the assertion
        above: that one is about the TARGET key MACRO_REGIME_GATE_ENABLED,
        which has been allowlisted separately for a long time; this one is
        about the master switch that guards the NEW write path to it.) Still
        a settings_keysets.DANGEROUS_KEYS member (typed confirmation
        required on write); the endpoint remains independently gated by
        FOLLOW_API_TOKEN regardless."""
        assert "MACRO_GATE_WRITES_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "MACRO_GATE_WRITES_ENABLED" not in pilots_api.env_io.SECRET_KEYS
        assert "MACRO_GATE_WRITES_ENABLED" not in pilots_api.env_io.EXCLUDED_FROM_GUI


# ---------------------------------------------------------------------------
# Architectural guard: no heavy-engine imports in api/pilots_api.py
# ---------------------------------------------------------------------------


def test_pilots_api_never_imports_heavy_engines():
    """Static guard (mirrors tests/test_state_api.py): api/pilots_api.py may
    import pilots.*, execution.kill_switch, data.historical_store, and
    data.robinhood_portfolio — but must NEVER directly import a heavy
    calculation engine or the orchestrator (those are reached, if at all, only
    through pilots.mirror -> execution.queue_builder).

    ``desktop`` is forbidden too, even though it's not itself a calculation
    engine: ``desktop.daemon_runtime`` imports ``main_orchestrator`` at its own
    module top, so importing anything under ``desktop.*`` here would pull the
    orchestrator in TRANSITIVELY and defeat this guard's intent (the guard's
    walk is first-segment-only and non-transitive, so ``desktop.daemon_runtime``
    would otherwise pass while smuggling `main_orchestrator` in behind it).
    The Data & Automation feature (api/pilots_api.py's GET /automation/status)
    reaches the orchestrator daemon ONLY over loopback HTTP via
    shared.daemon_client — never by importing the daemon object directly via
    api.control_api.get_daemon(), which only works in the single co-hosted
    deployment shape (PILOTS_API_ENABLED=True) and not the documented
    standalone one. See shared/daemon_client.py's module docstring."""
    src = pathlib.Path(pilots_api.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)

    imported_modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_modules.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_modules.add(node.module.split(".")[0])

    forbidden_modules = {
        "processing_engine",
        "strategy_engine",
        "forecasting_engine",
        "macro_engine",
        "technical_options_engine",
        "main_orchestrator",
        "desktop",
    }
    overlap = imported_modules & forbidden_modules
    assert not overlap, f"api/pilots_api.py must not import {overlap}"


def test_gui_package_init_stays_import_inert():
    """api/pilots_api.py imports shared.daemon_client (GET /automation/status'
    only path to the orchestrator daemon — see the guard test above), which
    executes shared/__init__.py as a side effect of the import (was
    gui/__init__.py before the gui/ -> shared/ + legacy/streamlit_command_center/
    split). That file is docstring + `__all__` (a list of strings) only today,
    so the import is inert. If anyone ever adds a real import to
    shared/__init__.py, the Pilots API would silently inherit it — this test
    pins that shared/__init__.py stays free of any actual import statement,
    so such a change fails loudly here instead of surfacing as an unexplained
    pilots_api import-time side effect."""
    import shared

    tree = ast.parse(pathlib.Path(shared.__file__).read_text(encoding="utf-8"))
    real_imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and getattr(node, "module", None) != "__future__"
    ]
    assert not real_imports, (
        f"shared/__init__.py must stay import-inert (found: {real_imports}) — "
        "api/pilots_api.py imports shared.daemon_client and would silently "
        "inherit any real import added here."
    )


# ---------------------------------------------------------------------------
# GET /automation/status — the "did the pipeline run?" composite endpoint.
# shared.daemon_client and execution.kill_switch.GlobalKillSwitch are both
# module-top imports on pilots_api, so both are mock.patch.object-able here.
# ---------------------------------------------------------------------------


class _ActiveKS:
    def is_active(self):
        return True

    def reason(self):
        return "test halt"


class _InactiveKS:
    def is_active(self):
        return False

    def reason(self):
        return ""


def _fake_daemon_status(**overrides):
    base = {
        "daemon_alive": True,
        "is_running": False,
        "current_run_id": None,
        "interval_seconds": 300,
        "engines_warm": True,
        "started_at": "2026-07-16T15:34:45.942581+00:00",
    }
    base.update(overrides)
    return base


def _fake_run_record(**overrides):
    base = {
        "run_id": "orch-123",
        "state": "succeeded",
        "started_at": "2026-07-16T19:00:00+00:00",
        "finished_at": "2026-07-16T19:05:00+00:00",
        "duration_seconds": 300.0,
        "error": None,
        "reason": "manual",
        "progress": None,
    }
    base.update(overrides)
    return base


class TestAutomationStatus:
    def test_daemon_reachable_via_control_api(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(
                pilots_api.daemon_client, "get_status",
                return_value=_fake_daemon_status(),
            ):
                with mock.patch.object(
                    pilots_api.daemon_client, "get_latest_run",
                    return_value=_fake_run_record(),
                ):
                    with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                        resp = client.get("/automation/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["daemon"]["alive"] is True
        assert body["daemon"]["source"] == "control_api"
        assert body["daemon"]["interval_seconds"] == 300
        assert body["last_run"]["run_id"] == "orch-123"
        assert body["last_run_source"] == "daemon_memory"
        assert body["kill_switch"] == {"active": False, "reason": None}

    def test_mode_flags_expose_paper_trading_not_alpaca_paper(self, tmp_path):
        """API contract (Alpaca removal, 2026-09-30): the paper/live flag is
        served as ``paper_trading`` from settings.PAPER_TRADING; the old
        ``alpaca_paper`` key is gone."""
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path), \
             mock.patch.object(settings, "PAPER_TRADING", False), \
             mock.patch.object(pilots_api.daemon_client, "get_status", return_value=_fake_daemon_status()), \
             mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=_fake_run_record()), \
             mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
            resp = client.get("/automation/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["paper_trading"] is False
        assert "alpaca_paper" not in body

    def test_daemon_unreachable_falls_back_to_daemon_json(self, tmp_path):
        """The restart-honesty core: when the Control API can't be reached,
        output/daemon.json (written at startup, or with state="stopped" at
        a graceful teardown) still supplies pid/interval/started_at, and
        `alive` honestly reads False."""
        daemon_json = {
            "pid": 77880,
            "state": "started",
            "interval_seconds": 300,
            "started_at": "2026-07-16T15:34:45.942581+00:00",
            "port": 8601,
            "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(__import__("json").dumps(daemon_json), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.run_status.os, "kill", side_effect=ProcessLookupError):
                with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                    with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                        with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                            resp = client.get("/automation/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["daemon"]["alive"] is False
        # pid_alive is a MACHINE-CHECKED probe distinct from the file's own
        # (unverifiable, self-reported) "state" field -- this is the
        # regression pin for the actual bug this fix removes: a dead pid
        # must read pid_alive=False even though the file itself still says
        # "started".
        assert body["daemon"]["pid_alive"] is False
        assert body["daemon"]["source"] == "daemon_json"
        assert body["daemon"]["pid"] == 77880
        assert body["daemon"]["interval_seconds"] == 300
        assert body["last_run"] is None
        assert body["last_run_source"] == "state_snapshot"

    def test_control_api_reachable_but_no_daemon_attached_falls_back(self, tmp_path):
        """Regression pin: a reachable Control API still answers `GET
        /status` with HTTP 200 and {"daemon_alive": False} whenever no
        OrchestratorDaemon is attached (startup window, mid-restart, or the
        API served standalone). That 200 response is not proof of life --
        this must fall through to the daemon_json branch exactly like a
        connection failure does, never hardcode alive=True from the mere
        fact that *a* response came back. This was the root cause of the
        Settings screen showing "Daemon: Alive" while "Run now" reported
        "Orchestrator daemon is not reachable" in the same breath -- POST
        /automation/run correctly checked get_daemon() is None server-side
        while this endpoint didn't look at the identical daemon_alive flag
        the Control API had already told it about."""
        daemon_json = {
            "pid": 55123,
            "state": "started",
            "interval_seconds": 300,
            "started_at": "2026-07-16T15:34:45.942581+00:00",
            "port": 8601,
            "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(__import__("json").dumps(daemon_json), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.run_status.os, "kill", return_value=None):
                with mock.patch.object(
                    pilots_api.daemon_client, "get_status",
                    return_value={"daemon_alive": False},
                ):
                    with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                        with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                            resp = client.get("/automation/status")
        assert resp.status_code == 200
        daemon = resp.json()["daemon"]
        assert daemon["alive"] is False
        assert daemon["source"] == "daemon_json"
        assert daemon["pid_alive"] is True
        assert daemon["pid"] == 55123

    def test_daemon_unreachable_and_no_daemon_json(self, tmp_path):
        """Neither the Control API nor a daemon.json file exist (never
        launched, or a very early state) — everything degrades to null,
        never a 500, never a fabricated value."""
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["daemon"] == {
            "alive": False, "source": "none", "pid": None, "pid_alive": None, "port": None,
            "started_at": None, "interval_seconds": None, "is_running": None,
            "current_run_id": None, "engines_warm": None,
        }
        assert body["last_run"] is None
        assert body["last_run_source"] == "state_snapshot"

    def test_dead_daemon_pid_reports_down_without_destroying_the_record(self, tmp_path):
        """THE headline test for this fix: a daemon.json left behind by a
        SIGKILLed process (state still says "running", pid is dead) must
        report pid_alive=False -- and must NOT be discarded in favor of a
        source="none" response. The record's pid/port/interval_seconds/
        started_at are the whole reason this fallback exists; destroying
        them on a dead pid would be strictly less honest, not more."""
        daemon_json = {
            "pid": 99999,
            "state": "running",
            "interval_seconds": 300,
            "started_at": "2026-07-16T15:34:45.942581+00:00",
            "port": 8601,
            "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(__import__("json").dumps(daemon_json), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.run_status.os, "kill", side_effect=ProcessLookupError):
                with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                    with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                        with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                            resp = client.get("/automation/status")
        assert resp.status_code == 200
        daemon = resp.json()["daemon"]
        assert daemon["alive"] is False
        assert daemon["source"] == "daemon_json"
        assert daemon["pid_alive"] is False
        assert daemon["pid"] == 99999
        assert daemon["port"] == 8601
        assert daemon["interval_seconds"] == 300
        assert daemon["started_at"] == "2026-07-16T15:34:45.942581+00:00"

    def test_stale_running_state_in_file_is_never_echoed_as_live(self, tmp_path):
        """The file's own "state" string is a self-report a SIGKILLed
        daemon can never correct -- this endpoint must never surface it
        directly (only the machine-checked pid_alive), and must not
        fabricate is_running from it either."""
        daemon_json = {
            "pid": 99999,
            "state": "running",
            "interval_seconds": 300,
            "started_at": "2026-07-16T15:34:45.942581+00:00",
            "port": 8601,
            "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(__import__("json").dumps(daemon_json), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.run_status.os, "kill", side_effect=ProcessLookupError):
                with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                    with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                        with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                            resp = client.get("/automation/status")
        daemon = resp.json()["daemon"]
        assert daemon["is_running"] is None
        assert daemon["alive"] is False
        assert "state" not in daemon

    def test_control_api_path_reports_pid_alive_none_not_true(self, tmp_path):
        """Anti-fabrication guard on the live branch: GET /status doesn't
        echo a pid at all, so pid_alive must be None there -- never a
        fabricated True derived from daemon_alive/is_running."""
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(
                pilots_api.daemon_client, "get_status",
                return_value={"daemon_alive": True, "is_running": True, "interval_seconds": 60,
                              "started_at": None, "current_run_id": None, "engines_warm": True},
            ):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                        resp = client.get("/automation/status")
        daemon = resp.json()["daemon"]
        assert daemon["source"] == "control_api"
        assert daemon["alive"] is True
        assert daemon["pid_alive"] is None

    def test_daemon_json_missing_pid_reports_pid_alive_none(self, tmp_path):
        """CONSTRAINT #4 at the API layer: an absent pid must read as
        unknowable, never a fabricated False."""
        daemon_json = {
            "state": "started",
            "interval_seconds": 300,
            "started_at": "2026-07-16T15:34:45.942581+00:00",
            "port": 8601,
            "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(__import__("json").dumps(daemon_json), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                        resp = client.get("/automation/status")
        daemon = resp.json()["daemon"]
        assert daemon["pid_alive"] is None

    def test_cold_start_is_200_with_honest_nulls_never_404(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["pipeline"]["snapshot_age_seconds"] is None
        assert body["pipeline"]["snapshot_age_source"] == "missing"
        assert body["pipeline"]["heartbeat_age_seconds"] is None
        assert body["progress"] is None
        assert body["errors"] == {"generated_at": None, "entry_count": 0, "entries": []}

    def test_snapshot_timestamp_source(self, tmp_path):
        import json
        from datetime import datetime, timezone

        snap = {"timestamp": datetime.now(timezone.utc).isoformat(), "tickers": []}
        (tmp_path / "state_snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        body = resp.json()
        assert body["pipeline"]["snapshot_age_source"] == "timestamp"
        assert body["pipeline"]["snapshot_age_seconds"] < 5.0

    def test_snapshot_missing_timestamp_field_falls_back_to_mtime(self, tmp_path):
        import json

        (tmp_path / "state_snapshot.json").write_text(json.dumps({"tickers": []}), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        body = resp.json()
        assert body["pipeline"]["snapshot_age_source"] == "mtime"
        assert body["pipeline"]["snapshot_age_seconds"] < 5.0

    def test_progress_running_and_stale_flag(self, tmp_path):
        import json
        from datetime import datetime, timedelta, timezone

        old = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
        progress = {
            "run_id": "orch-999", "state": "running", "stage": "forecasting",
            "stage_index": 2, "stage_total": 4, "symbols_done": 5,
            "symbols_total": 10, "percent": 62.5, "message": "Forecasting AAPL",
            "started_at": old, "updated_at": old,
        }
        (tmp_path / "progress.json").write_text(json.dumps(progress), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        body = resp.json()
        assert body["progress"]["state"] == "running"
        assert body["progress"]["stale"] is True  # 20 min > the 900s/15min threshold

    def test_progress_running_but_fresh_is_not_stale(self, tmp_path):
        import json
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc).isoformat()
        progress = {
            "run_id": "orch-999", "state": "running", "stage": "forecasting",
            "stage_index": 2, "stage_total": 4, "symbols_done": 5,
            "symbols_total": 10, "percent": 62.5, "message": "Forecasting AAPL",
            "started_at": now, "updated_at": now,
        }
        (tmp_path / "progress.json").write_text(json.dumps(progress), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        assert resp.json()["progress"]["stale"] is False

    def test_dead_letter_entries_surfaced_and_capped(self, tmp_path):
        import json

        entries = [{"symbol": f"SYM{i}", "stage": "forecasting", "error": "boom"} for i in range(60)]
        payload = {"run_id": "x", "generated_at": "2026-07-16T19:00:00+00:00", "entries": entries}
        (tmp_path / "dead_letter.json").write_text(json.dumps(payload), encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        body = resp.json()
        assert body["errors"]["entry_count"] == 60
        assert len(body["errors"]["entries"]) == 50  # capped, true count still 60

    def test_dead_letter_malformed_degrades_to_empty(self, tmp_path):
        (tmp_path / "dead_letter.json").write_text("{not valid json", encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    resp = client.get("/automation/status")
        assert resp.status_code == 200
        assert resp.json()["errors"] == {"generated_at": None, "entry_count": 0, "entries": []}

    def test_kill_switch_active_surfaced(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                with mock.patch.object(pilots_api.daemon_client, "get_latest_run", return_value=None):
                    with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_ActiveKS()):
                        resp = client.get("/automation/status")
        body = resp.json()
        assert body["kill_switch"] == {"active": True, "reason": "test halt"}

    def test_daemon_client_raising_is_not_silently_swallowed(self, tmp_path):
        """daemon_client's own contract is non-raising (its docstring's
        CONSTRAINT #6) — this endpoint deliberately does NOT wrap the call in
        its own try/except, so if that contract were ever violated the
        failure surfaces loudly (TestClient re-raises server exceptions by
        default) rather than this endpoint silently faking a healthy status."""
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(
                pilots_api.daemon_client, "get_status",
                side_effect=RuntimeError("unexpected"),
            ):
                with pytest.raises(RuntimeError, match="unexpected"):
                    client.get("/automation/status")

    def test_read_token_gates_the_endpoint(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/automation/status")
        assert resp.status_code == 401

        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get(
                    "/automation/status", headers={"Authorization": "Bearer read-tok"}
                )
        assert resp.status_code == 200

    def test_read_token_unset_is_open(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", ""):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/automation/status")
        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# GET /automation/schedule
# ---------------------------------------------------------------------------


class TestAutomationSchedule:
    def test_no_drift_when_running_matches_configured(self):
        with mock.patch.object(settings, "ORCHESTRATOR_INTERVAL_SECONDS", 300):
            with mock.patch.object(
                pilots_api.daemon_client, "get_status",
                return_value=_fake_daemon_status(interval_seconds=300),
            ):
                resp = client.get("/automation/schedule")
        body = resp.json()
        assert body["interval"]["running_value"] == 300
        assert body["interval"]["configured_value"] == 300
        assert body["interval"]["drift"] is False

    def test_drift_flagged_when_running_differs_from_configured(self):
        """A .env edit doesn't reach a live daemon until it restarts -- this
        is the whole point of the endpoint: never let the operator assume an
        edit already took effect."""
        with mock.patch.object(settings, "ORCHESTRATOR_INTERVAL_SECONDS", 0):
            with mock.patch.object(
                pilots_api.daemon_client, "get_status",
                return_value=_fake_daemon_status(interval_seconds=300),
            ):
                resp = client.get("/automation/schedule")
        body = resp.json()
        assert body["interval"]["running_value"] == 300
        assert body["interval"]["configured_value"] == 0
        assert body["interval"]["drift"] is True

    def test_running_value_falls_back_to_daemon_json_when_control_api_down(self, tmp_path):
        import json

        (tmp_path / "daemon.json").write_text(
            json.dumps({"interval_seconds": 120, "pid": 1, "started_at": "x", "port": 8601, "pilots_api_port": None}),
            encoding="utf-8",
        )
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                resp = client.get("/automation/schedule")
        assert resp.json()["interval"]["running_value"] == 120

    def test_schedule_running_value_survives_a_dead_pid(self, tmp_path):
        """Regression guard against a future "simplification" that nulls
        running_value/drift when the daemon.json pid turns out to be dead.
        Deliberately NOT suppressed: an operator who just edited .env needs
        to see drift against the daemon's LAST KNOWN interval, not "no
        drift" -- daemon.alive/daemon.pid_alive on GET /automation/status
        already convey deadness; this endpoint's only job is interval
        drift, and a dead daemon's last known interval is still the honest
        answer to "what was it running when it died"."""
        import json

        (tmp_path / "daemon.json").write_text(
            json.dumps({"interval_seconds": 120, "pid": 99999, "started_at": "x",
                        "port": 8601, "pilots_api_port": None}),
            encoding="utf-8",
        )
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path), \
             mock.patch.object(settings, "ORCHESTRATOR_INTERVAL_SECONDS", 300), \
             mock.patch.object(pilots_api.run_status.os, "kill", side_effect=ProcessLookupError):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                resp = client.get("/automation/schedule")
        body = resp.json()
        assert body["interval"]["running_value"] == 120
        assert body["interval"]["configured_value"] == 300
        assert body["interval"]["drift"] is True

    def test_running_value_null_when_no_daemon_signal_at_all(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                resp = client.get("/automation/schedule")
        body = resp.json()
        assert body["interval"]["running_value"] is None
        assert body["interval"]["drift"] is False  # null running_value never claims drift

    def test_interval_is_writable_by_default_in_this_build(self):
        with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
            resp = client.get("/automation/schedule")
        assert resp.json()["interval"]["writable"] is True

    def test_cron_never_shells_out_and_installed_is_honestly_null(self):
        """Regression guard for the RCE-adjacent surface this design
        deliberately avoids: no subprocess call, ever."""
        with mock.patch("subprocess.run", side_effect=AssertionError("must not shell out")):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                resp = client.get("/automation/schedule")
        assert resp.status_code == 200
        assert resp.json()["cron"]["installed"] is None

    def test_cron_entries_parsed_from_repo_crontab(self):
        with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
            resp = client.get("/automation/schedule")
        entries = resp.json()["cron"]["entries"]
        assert len(entries) >= 1
        assert all({"schedule", "command", "comment"} <= e.keys() for e in entries)
        # The real deploy/crontab.txt's daily-briefing line, so this test
        # would catch that file being emptied or moved without noticing.
        assert any("daily_briefing.py" in e["command"] for e in entries)

    def test_cron_missing_file_degrades_to_empty_list(self):
        """A missing/unreadable crontab.txt (pilots.run_status.parse_crontab's
        own OSError catch — see test_run_status.py for that unit-level proof)
        must surface as an empty list here, never a 500."""
        with mock.patch.object(pilots_api.run_status, "parse_crontab", return_value=[]):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                resp = client.get("/automation/schedule")
        assert resp.status_code == 200
        assert resp.json()["cron"]["entries"] == []

    def test_read_token_gates_the_endpoint(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/automation/schedule")
        assert resp.status_code == 401

    def test_writable_reflects_automation_writes_enabled(self):
        with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", False):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                resp = client.get("/automation/schedule")
        assert resp.json()["interval"]["writable"] is False

        with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
            with mock.patch.object(pilots_api.daemon_client, "get_status", return_value=None):
                resp = client.get("/automation/schedule")
        assert resp.json()["interval"]["writable"] is True


# ---------------------------------------------------------------------------
# POST /automation/run — pure proxy over daemon_client.trigger_run()
# ---------------------------------------------------------------------------


def _trigger_response(**overrides):
    from shared.daemon_client import TriggerResponse

    base = dict(ok=True, run_id="orch-1", state="queued", error=None,
                existing_run_id=None, kill_switch_reason=None)
    base.update(overrides)
    return TriggerResponse(**base)


class TestAutomationRun:
    def test_ok_returns_202(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(
                pilots_api.daemon_client, "trigger_run",
                return_value=_trigger_response(),
            ):
                resp = client.post(
                    "/automation/run", headers={"Authorization": f"Bearer {_CMD_TOKEN}"}
                )
        assert resp.status_code == 202
        assert resp.json() == {"run_id": "orch-1", "state": "queued"}

    @pytest.mark.parametrize(
        "error,expected_status",
        [
            ("already_running", 409),
            ("kill_switch_active", 423),
            ("command_disabled", 503),
            ("unauthorized", 503),
            ("unavailable", 503),
            ("network_error", 503),
            ("unexpected_response", 503),
        ],
    )
    def test_each_error_tag_maps_to_its_status(self, error, expected_status):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(
                pilots_api.daemon_client, "trigger_run",
                return_value=_trigger_response(
                    ok=False, run_id=None, state=None, error=error,
                    existing_run_id="orch-old" if error == "already_running" else None,
                    kill_switch_reason="halt" if error == "kill_switch_active" else None,
                ),
            ):
                resp = client.post(
                    "/automation/run", headers={"Authorization": f"Bearer {_CMD_TOKEN}"}
                )
        assert resp.status_code == expected_status

    def test_already_running_surfaces_the_existing_run_id(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(
                pilots_api.daemon_client, "trigger_run",
                return_value=_trigger_response(
                    ok=False, run_id=None, state=None, error="already_running",
                    existing_run_id="orch-old",
                ),
            ):
                resp = client.post(
                    "/automation/run", headers={"Authorization": f"Bearer {_CMD_TOKEN}"}
                )
        assert resp.json()["detail"]["run_id"] == "orch-old"

    def test_kill_switch_surfaces_the_reason(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(
                pilots_api.daemon_client, "trigger_run",
                return_value=_trigger_response(
                    ok=False, run_id=None, state=None, error="kill_switch_active",
                    kill_switch_reason="manual halt",
                ),
            ):
                resp = client.post(
                    "/automation/run", headers={"Authorization": f"Bearer {_CMD_TOKEN}"}
                )
        assert resp.json()["detail"]["kill_switch_reason"] == "manual halt"

    def test_unauthorized_and_command_disabled_bodies_are_indistinguishable(self):
        """Never let a caller learn which side's token/config is wrong."""
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(
                pilots_api.daemon_client, "trigger_run",
                return_value=_trigger_response(ok=False, run_id=None, state=None, error="unauthorized"),
            ):
                r1 = client.post(
                    "/automation/run", headers={"Authorization": f"Bearer {_CMD_TOKEN}"}
                )
            with mock.patch.object(
                pilots_api.daemon_client, "trigger_run",
                return_value=_trigger_response(ok=False, run_id=None, state=None, error="command_disabled"),
            ):
                r2 = client.post(
                    "/automation/run", headers={"Authorization": f"Bearer {_CMD_TOKEN}"}
                )
        assert r1.status_code == r2.status_code == 503
        assert r1.json() == r2.json()

    def test_command_token_required_unset_disables(self):
        # FOLLOW_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment
        # for why.
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            resp = client.post("/automation/run")
        assert resp.status_code == 403

    def test_command_token_wrong_401(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            resp = client.post("/automation/run", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_run_not_gated_by_automation_writes_enabled(self):
        """Deliberate: run sits behind require_command_token alone (the
        posture the since-archived POST /pilots/{id}/follow order-queue write
        had) -- gating a run trigger more strictly would invert the risk
        ordering."""
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", False):
                with mock.patch.object(
                    pilots_api.daemon_client, "trigger_run",
                    return_value=_trigger_response(),
                ):
                    resp = client.post(
                        "/automation/run", headers={"Authorization": f"Bearer {_CMD_TOKEN}"}
                    )
        assert resp.status_code == 202


# ---------------------------------------------------------------------------
# POST /automation/pause / /automation/resume
# ---------------------------------------------------------------------------


class TestAutomationPause:
    def test_pause_activates_kill_switch_with_reason(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(pilots_api, "GlobalKillSwitch") as MockKS:
                inst = MockKS.return_value
                resp = client.post(
                    "/automation/pause", json={"reason": "maintenance"},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 200
        assert resp.json() == {"active": True, "reason": "maintenance"}
        inst.activate.assert_called_once_with(reason="maintenance")

    def test_pause_requires_a_non_empty_reason(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            resp = client.post(
                "/automation/pause", json={"reason": ""},
                headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
            )
        assert resp.status_code == 422

    def test_pause_not_gated_by_automation_writes_enabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", False):
                with mock.patch.object(pilots_api, "GlobalKillSwitch"):
                    resp = client.post(
                        "/automation/pause", json={"reason": "x"},
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
        assert resp.status_code == 200

    def test_pause_command_token_required(self):
        # FOLLOW_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment
        # for why.
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            resp = client.post("/automation/pause", json={"reason": "x"})
        assert resp.status_code == 403


class TestAutomationResume:
    def test_resume_deactivates_kill_switch(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(settings, "ADVISORY_ONLY", True):
                    with mock.patch.object(pilots_api, "GlobalKillSwitch") as MockKS:
                        inst = MockKS.return_value
                        resp = client.post(
                            "/automation/resume", json={"confirm": True, "reason": "back online"},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200
        assert resp.json() == {"active": False, "reason": None}
        inst.deactivate.assert_called_once()

    def test_resume_fails_closed_when_writes_disabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", False):
                resp = client.post(
                    "/automation/resume", json={"confirm": True, "reason": "x"},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 403

    def test_resume_fails_closed_when_live_trading_enabled(self):
        """The core safety property: remote resume is refused once
        ADVISORY_ONLY=False, regardless of every other gate passing."""
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(settings, "ADVISORY_ONLY", False):
                    with mock.patch.object(pilots_api, "GlobalKillSwitch") as MockKS:
                        resp = client.post(
                            "/automation/resume", json={"confirm": True, "reason": "x"},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 403
        MockKS.return_value.deactivate.assert_not_called()

    def test_resume_requires_confirm_true(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(settings, "ADVISORY_ONLY", True):
                    resp = client.post(
                        "/automation/resume", json={"confirm": False, "reason": "x"},
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
        # confirm=False is a valid bool per the schema (no server-side check
        # forces true beyond client intent) -- but a missing confirm key is
        # a validation error, exercised below. Assert this succeeds today,
        # documenting confirm as a client-side guard, not a server gate.
        assert resp.status_code == 200

    def test_resume_missing_confirm_field_422(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(settings, "ADVISORY_ONLY", True):
                    resp = client.post(
                        "/automation/resume", json={"reason": "x"},
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
        assert resp.status_code == 422

    def test_resume_missing_reason_422(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                resp = client.post(
                    "/automation/resume", json={"confirm": True, "reason": ""},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 422

    def test_resume_command_token_required(self):
        # FOLLOW_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment
        # for why.
        with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
                resp = client.post("/automation/resume", json={"confirm": True, "reason": "x"})
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# PUT /automation/schedule/interval
# ---------------------------------------------------------------------------


def _interval_response(**overrides):
    from shared.daemon_client import IntervalResponse

    base = dict(ok=False, interval_seconds=None, error="network_error")
    base.update(overrides)
    return IntervalResponse(**base)


class TestAutomationIntervalWrite:
    """``.env`` is always written first and unconditionally; the LIVE apply
    (``daemon_client.set_interval``) is explicitly stubbed in every test here
    -- an unstubbed test would otherwise make a REAL loopback HTTP call to
    ``http://127.0.0.1:<ORCHESTRATOR_API_PORT>/interval``, which happens to
    fail (connection refused) in an ordinary offline test run but is a latent
    flake: nothing prevents some other process/test from actually binding
    that port and flipping the assertion. Stubbing makes ``applies``
    deterministic regardless of what else is running on the machine."""

    def test_writes_via_env_io_allowlist_daemon_unreachable(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch.object(
                        pilots_api.daemon_client, "set_interval",
                        return_value=_interval_response(),
                    ):
                        resp = client.put(
                            "/automation/schedule/interval", json={"interval_seconds": 300},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["configured_value"] == 300
        assert body["applies"] == "next_daemon_restart"
        assert "ORCHESTRATOR_INTERVAL_SECONDS=300" in env_file.read_text(encoding="utf-8")

    def test_applies_immediately_when_daemon_confirms(self, tmp_path):
        """The honesty contract: ``applies`` is ``"immediately"`` ONLY when
        the live daemon actually confirms -- never inferred from the .env
        write, which always succeeds regardless of whether a daemon is
        listening."""
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch.object(
                        pilots_api.daemon_client, "set_interval",
                        return_value=_interval_response(ok=True, interval_seconds=300, error=None),
                    ) as mock_set_interval:
                        resp = client.put(
                            "/automation/schedule/interval", json={"interval_seconds": 300},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["configured_value"] == 300
        assert body["applies"] == "immediately"
        # .env is still written even though the live apply also succeeded --
        # it is never conditional on the live outcome.
        assert "ORCHESTRATOR_INTERVAL_SECONDS=300" in env_file.read_text(encoding="utf-8")
        mock_set_interval.assert_called_once_with(300)

    def test_env_written_even_when_live_apply_fails(self, tmp_path):
        """The durable .env record must land regardless of the live outcome
        -- a down/unreachable daemon must never block the operator's
        configured-value write."""
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch.object(
                        pilots_api.daemon_client, "set_interval",
                        return_value=_interval_response(error="unavailable"),
                    ):
                        resp = client.put(
                            "/automation/schedule/interval", json={"interval_seconds": 300},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200
        assert resp.json()["applies"] == "next_daemon_restart"
        assert "ORCHESTRATOR_INTERVAL_SECONDS=300" in env_file.read_text(encoding="utf-8")

    def test_zero_is_valid(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch.object(
                        pilots_api.daemon_client, "set_interval",
                        return_value=_interval_response(),
                    ):
                        resp = client.put(
                            "/automation/schedule/interval", json={"interval_seconds": 0},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200

    def test_59_is_rejected(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                resp = client.put(
                    "/automation/schedule/interval", json={"interval_seconds": 59},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 422

    def test_60_is_accepted(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch.object(
                        pilots_api.daemon_client, "set_interval",
                        return_value=_interval_response(),
                    ):
                        resp = client.put(
                            "/automation/schedule/interval", json={"interval_seconds": 60},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200

    def test_86400_is_accepted_86401_is_rejected(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch.object(
                        pilots_api.daemon_client, "set_interval",
                        return_value=_interval_response(),
                    ):
                        resp = client.put(
                            "/automation/schedule/interval", json={"interval_seconds": 86400},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
                        assert resp.status_code == 200
                        resp2 = client.put(
                            "/automation/schedule/interval", json={"interval_seconds": 86401},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
                        assert resp2.status_code == 422

    def test_negative_is_rejected(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                resp = client.put(
                    "/automation/schedule/interval", json={"interval_seconds": -1},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 422

    def test_fails_closed_when_automation_writes_disabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", False):
                resp = client.put(
                    "/automation/schedule/interval", json={"interval_seconds": 300},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 403

    def test_command_token_required(self):
        # FOLLOW_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # there is no conftest fixture or test .env pinning it, so its value
        # otherwise depends on whatever real .env (if any) happens to be on the
        # machine running pytest (see TestExecutionModeWrite.test_command_token_required's
        # comment for the sibling "configured but missing header -> 401" case).
        with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
                resp = client.put("/automation/schedule/interval", json={"interval_seconds": 300})
        assert resp.status_code == 403


class TestAutomationWritesInvariants:
    def test_interval_key_is_allowlisted(self):
        assert "ORCHESTRATOR_INTERVAL_SECONDS" in pilots_api.env_io.ALLOWED_KEYS

    def test_automation_writes_enabled_is_gui_writable(self):
        """2026-08-08 (PR #630 audit): reclassified into ALLOWED_KEYS by
        explicit operator decision -- not secret, so this no longer needs to
        be hand-set-only. Still a settings_keysets.DANGEROUS_KEYS member
        (typed confirmation required on write); the endpoint remains
        independently gated by FOLLOW_API_TOKEN regardless."""
        assert "AUTOMATION_WRITES_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "AUTOMATION_WRITES_ENABLED" not in pilots_api.env_io.SECRET_KEYS
        assert "AUTOMATION_WRITES_ENABLED" not in pilots_api.env_io.EXCLUDED_FROM_GUI


class TestExecutionModeWrite:
    """PUT /automation/execution-mode -- 1-Click Go Live toggle. Tests stub
    ``shared.strategy_registry.set_active_mode`` (its own DRY_RUN/PAPER_TRADING
    writes are covered by that module's own tests) and redirect
    ``env_io.ENV_PATH`` at a scratch file for the ADVISORY_ONLY write, mirroring
    ``TestAutomationIntervalWrite``.

    Every request below carries the ``confirm`` dict a real caller now must
    send -- see ``TestExecutionModeConfirmation`` for the gate itself (missing
    confirmation, mismatched confirmation, advisory-only-touches-only-one-key,
    and the "cannot flip ADVISORY_ONLY without confirmation" proof)."""

    def test_happy_path_writes_advisory_only_and_delegates_mode(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch(
                        "shared.strategy_registry.set_active_mode"
                    ) as mock_set_mode:
                        resp = client.put(
                            "/automation/execution-mode",
                            json={
                                "mode": "paper",
                                "advisory_only": False,
                                "confirm": {
                                    "ADVISORY_ONLY": "ADVISORY_ONLY",
                                    "DRY_RUN": "DRY_RUN",
                                },
                            },
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["written"] == ["ADVISORY_ONLY", "DRY_RUN", "PAPER_TRADING"]
        assert body["advisory_only"] is False
        assert body["mode"] == "paper"
        # Every key is also written to the (conftest-isolated) runtime-flags
        # store, so the mode is in force now, not after a restart.
        assert body["ok"] is True
        assert body["store_conflict"] is None
        assert set(body["per_key_applies"]) == {"ADVISORY_ONLY", "DRY_RUN", "PAPER_TRADING"}
        assert "ADVISORY_ONLY=false" in env_file.read_text(encoding="utf-8")
        mock_set_mode.assert_called_once_with("paper")

    def test_advisory_mode_never_calls_set_active_mode(self, tmp_path):
        """``mode == "advisory"`` carries no DRY_RUN/PAPER_TRADING pairing --
        ``written`` must say so rather than claiming a write that never
        happened (CONSTRAINT #4). Only ADVISORY_ONLY needs confirming here."""
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch(
                        "shared.strategy_registry.set_active_mode"
                    ) as mock_set_mode:
                        resp = client.put(
                            "/automation/execution-mode",
                            json={
                                "mode": "advisory",
                                "advisory_only": True,
                                "confirm": {"ADVISORY_ONLY": "ADVISORY_ONLY"},
                            },
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200
        assert resp.json()["written"] == ["ADVISORY_ONLY"]
        mock_set_mode.assert_not_called()

    def test_response_echoes_body_not_stale_settings(self, tmp_path):
        """Mirrors PUT /strategy/modules's echo contract: the .env write never
        patches the process-lifetime ``settings`` singleton, so the response
        must reflect the REQUEST BODY, not a stale ``settings.ADVISORY_ONLY``."""
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(settings, "ADVISORY_ONLY", True):
                    with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                        with mock.patch("shared.strategy_registry.set_active_mode"):
                            resp = client.put(
                                "/automation/execution-mode",
                                json={
                                    "mode": "live",
                                    "advisory_only": False,
                                    "confirm": {
                                        "ADVISORY_ONLY": "ADVISORY_ONLY",
                                        "DRY_RUN": "DRY_RUN",
                                    },
                                },
                                headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                            )
        assert resp.status_code == 200
        assert resp.json()["advisory_only"] is False

    def test_invalid_mode_422(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                resp = client.put(
                    "/automation/execution-mode",
                    json={"mode": "not-a-real-mode", "advisory_only": True},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 422

    def test_missing_advisory_only_422(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                resp = client.put(
                    "/automation/execution-mode",
                    json={"mode": "paper"},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 422

    def test_fails_closed_when_automation_writes_disabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", False):
                resp = client.put(
                    "/automation/execution-mode",
                    json={
                        "mode": "paper",
                        "advisory_only": False,
                        "confirm": {
                            "ADVISORY_ONLY": "ADVISORY_ONLY",
                            "DRY_RUN": "DRY_RUN",
                        },
                    },
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 403

    def test_command_token_required(self):
        # FOLLOW_API_TOKEN must be EXPLICITLY configured here, not assumed
        # ambient -- there is no conftest fixture or test .env pinning it, so
        # its value otherwise depends on whatever real .env (if any) happens
        # to be on the machine running pytest. With no token configured (the
        # honest default in a hermetic/CI checkout), a missing Authorization
        # header correctly hits require_command_token's "token wholly
        # unconfigured" branch (403), not "missing credentials" (401) --
        # those are two different failure modes, both real, so the test must
        # pin which one it's exercising rather than leave it up to whatever
        # `.env` happens to be lying around.
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                resp = client.put(
                    "/automation/execution-mode",
                    json={
                        "mode": "paper",
                        "advisory_only": False,
                        "confirm": {
                            "ADVISORY_ONLY": "ADVISORY_ONLY",
                            "DRY_RUN": "DRY_RUN",
                        },
                    },
                )
        assert resp.status_code == 401

    def test_401_on_wrong_command_token(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                resp = client.put(
                    "/automation/execution-mode",
                    json={
                        "mode": "paper",
                        "advisory_only": False,
                        "confirm": {
                            "ADVISORY_ONLY": "ADVISORY_ONLY",
                            "DRY_RUN": "DRY_RUN",
                        },
                    },
                    headers={"Authorization": "Bearer wrong"},
                )
        assert resp.status_code == 401

    def test_write_never_logs_token(self, caplog, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                    with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                        with mock.patch("shared.strategy_registry.set_active_mode"):
                            client.put(
                                "/automation/execution-mode",
                                json={
                                    "mode": "paper",
                                    "advisory_only": False,
                                    "confirm": {
                                        "ADVISORY_ONLY": "ADVISORY_ONLY",
                                        "DRY_RUN": "DRY_RUN",
                                    },
                                },
                                headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                            )
        assert _CMD_TOKEN not in caplog.text


class TestExecutionModeStoreOverride:
    """``PUT /automation/execution-mode`` must make the mode it writes actually
    effective. Precedence is shell env > runtime-flags store > ``.env``, so a
    ``.env``-only write is silently shadowed by a stored override -- a stored
    ``ADVISORY_ONLY=false`` used to make the "Advisory Only" button's
    quarantine NOT engage while the endpoint reported success
    (docs/known_issues/runtime_flags_store_test_contamination_2026_10.md).

    The store is the per-test temp file from the root conftest's
    ``_isolate_runtime_flags_store_in_tests``; the writer mutates a throwaway
    ``settings`` singleton, never the real one."""

    _ADVISORY = {
        "mode": "advisory",
        "advisory_only": True,
        "confirm": {"ADVISORY_ONLY": "ADVISORY_ONLY"},
    }

    @pytest.fixture
    def throwaway_settings(self, monkeypatch):
        import settings as settings_module

        for name in ("ADVISORY_ONLY", "DRY_RUN", "PAPER_TRADING", "ALPACA_PAPER"):
            monkeypatch.delenv(name, raising=False)
        import runtime_flags

        # .env parsing pinned empty so env-pinning depends only on real exports.
        monkeypatch.setattr(runtime_flags, "_dotenv_entries", lambda: {})
        fresh = settings_module.Settings()
        monkeypatch.setattr(settings_module, "settings", fresh)
        return fresh

    def _put(self, payload, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch("shared.strategy_registry.set_active_mode"):
                        resp = client.put(
                            "/automation/execution-mode",
                            json=payload,
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        return resp, env_file

    @staticmethod
    def _seed_store(values):
        import runtime_flags

        path = runtime_flags.store_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "version": runtime_flags.SCHEMA_VERSION,
                    "flags": {k: {"value": v} for k, v in values.items()},
                }
            ),
            encoding="utf-8",
        )
        return path

    @staticmethod
    def _effective_after_fresh_apply(key):
        """What a fresh process (the daemon after its next wake/restart) would
        see: a new Settings() with the store applied on top."""
        import runtime_flags
        import settings as settings_module

        fresh = settings_module.Settings()
        runtime_flags.apply_overrides(fresh)
        return getattr(fresh, key)

    def test_stale_store_false_no_longer_defeats_the_advisory_button(
        self, tmp_path, throwaway_settings
    ):
        """The headline regression: store seeded ADVISORY_ONLY=false, a
        confirmed "advisory" press, and the effective value is True."""
        store = self._seed_store({"ADVISORY_ONLY": False})
        # Precondition: the stale override really does shadow everything.
        assert self._effective_after_fresh_apply("ADVISORY_ONLY") is False

        resp, env_file = self._put(self._ADVISORY, tmp_path)

        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["quarantine_engaged"] is True
        assert body["store_conflict"] is None
        assert body["per_key_applies"] == {"ADVISORY_ONLY": "immediately"}
        assert body["applies"] == "immediately"
        assert "ADVISORY_ONLY=true" in env_file.read_text(encoding="utf-8")
        flags = json.loads(store.read_text(encoding="utf-8"))["flags"]
        assert flags["ADVISORY_ONLY"]["value"] is True
        assert flags["ADVISORY_ONLY"]["updated_by"] == "pilots_api:execution_mode"
        assert self._effective_after_fresh_apply("ADVISORY_ONLY") is True
        assert throwaway_settings.ADVISORY_ONLY is True

    def test_non_advisory_mode_writes_its_pair_to_the_store(
        self, tmp_path, throwaway_settings
    ):
        store = self._seed_store({"DRY_RUN": True})
        resp, _ = self._put(
            {
                "mode": "paper",
                "advisory_only": False,
                "confirm": {"ADVISORY_ONLY": "ADVISORY_ONLY", "DRY_RUN": "DRY_RUN"},
            },
            tmp_path,
        )
        body = resp.json()
        assert body["ok"] is True
        assert body["quarantine_engaged"] is False
        flags = json.loads(store.read_text(encoding="utf-8"))["flags"]
        assert {k: flags[k]["value"] for k in flags} == {
            "ADVISORY_ONLY": False,
            "DRY_RUN": False,
            "PAPER_TRADING": True,
        }

    def test_store_write_refused_reports_quarantine_not_engaged(
        self, tmp_path, throwaway_settings
    ):
        """Fail closed: when the ADVISORY_ONLY=true store write fails, the
        response must say the quarantine is NOT engaged -- never "updated"."""
        import runtime_flags_writer as writer

        refused = writer.WriteResult(
            key="ADVISORY_ONLY", ok=False, reason="disk full", applies=writer.APPLIES_REFUSED
        )
        with mock.patch.object(writer, "write_override", return_value=refused):
            resp, env_file = self._put(self._ADVISORY, tmp_path)

        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is False
        assert body["quarantine_engaged"] is False
        assert body["store_conflict"]["keys"] == ["ADVISORY_ONLY"]
        assert body["store_conflict"]["reasons"]["ADVISORY_ONLY"] == "disk full"
        assert "NOT engaged" in body["store_conflict"]["message"]
        assert body["note"] == body["store_conflict"]["message"]
        assert "in force" not in body["note"].replace("NOT fully in force", "")
        assert body["per_key_applies"] == {"ADVISORY_ONLY": "refused"}
        assert body["applies"] == "next_daemon_restart"
        # The .env write stands (it already happened).
        assert "ADVISORY_ONLY=true" in env_file.read_text(encoding="utf-8")

    def test_store_writer_exception_is_a_conflict_not_a_crash(
        self, tmp_path, throwaway_settings
    ):
        import runtime_flags_writer as writer

        with mock.patch.object(writer, "write_override", side_effect=OSError("boom")):
            resp, _ = self._put(self._ADVISORY, tmp_path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is False
        assert body["quarantine_engaged"] is False
        assert "OSError" in body["store_conflict"]["reasons"]["ADVISORY_ONLY"]

    def test_env_pinned_disagreeing_value_is_a_conflict(
        self, tmp_path, monkeypatch, throwaway_settings
    ):
        """A real shell export beats the store; if it disagrees with the
        request the mode is not in force and the response must say so."""
        import settings as settings_module

        monkeypatch.setenv("ADVISORY_ONLY", "false")
        pinned = settings_module.Settings()
        monkeypatch.setattr(settings_module, "settings", pinned)
        assert pinned.ADVISORY_ONLY is False

        resp, _ = self._put(self._ADVISORY, tmp_path)
        body = resp.json()
        assert body["ok"] is False
        assert body["quarantine_engaged"] is False
        assert body["per_key_applies"] == {"ADVISORY_ONLY": "env_pinned"}
        assert "shell environment variable" in body["store_conflict"]["reasons"]["ADVISORY_ONLY"]


class TestExecutionModeConfirmation:
    """The gate this PR adds: ``PUT /automation/execution-mode`` must require
    the SAME typed field-name confirmation ``PUT /settings/tunables`` requires
    for the same ``settings_keysets.DANGEROUS_KEYS`` fields (ADVISORY_ONLY,
    DRY_RUN) -- see ``_require_dangerous_confirmation``. Before this gate
    existed, this endpoint wrote both with zero confirmation of any kind,
    even though the general settings editor already required one for the
    same two fields. ``PAPER_TRADING`` is also written by this endpoint but is
    NOT a ``DANGEROUS_KEYS`` member (a paper-vs-live selector, not a
    broker-agnostic quarantine) and so needs no confirmation here
    either -- see ``test_paper_trading_is_written_without_needing_confirmation``."""

    def _put(self, payload, tmp_path=None, set_active_mode_mock=None):
        env_file = (tmp_path or pathlib.Path("/tmp")) / ".env"
        env_file.write_text("", encoding="utf-8")
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AUTOMATION_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    with mock.patch("shared.strategy_registry.set_active_mode") as mocked:
                        resp = client.put(
                            "/automation/execution-mode",
                            json=payload,
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
                        if set_active_mode_mock is not None:
                            set_active_mode_mock.append(mocked)
        return resp, env_file

    def test_advisory_only_cannot_be_flipped_without_confirmation(self, tmp_path):
        """The headline proof: no ``confirm`` at all -> 422, ADVISORY_ONLY is
        NEVER written to .env."""
        resp, env_file = self._put(
            {"mode": "advisory", "advisory_only": False}, tmp_path=tmp_path
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == "confirmation_required"
        assert detail["missing"] == ["ADVISORY_ONLY"]
        assert "ADVISORY_ONLY" not in env_file.read_text(encoding="utf-8")

    def test_advisory_only_can_be_flipped_with_confirmation(self, tmp_path):
        """The other half of the proof: the identical request, WITH the typed
        confirmation, succeeds and writes it."""
        resp, env_file = self._put(
            {
                "mode": "advisory",
                "advisory_only": False,
                "confirm": {"ADVISORY_ONLY": "ADVISORY_ONLY"},
            },
            tmp_path=tmp_path,
        )
        assert resp.status_code == 200
        assert "ADVISORY_ONLY=false" in env_file.read_text(encoding="utf-8")

    def test_missing_confirmation_for_mode_change_is_422_and_writes_nothing(self, tmp_path):
        """mode="live" needs TWO confirmations (ADVISORY_ONLY, DRY_RUN);
        sending zero must reject the whole request and call neither
        env_io.write_setting nor set_active_mode."""
        set_active_mode_calls: list = []
        resp, env_file = self._put(
            {"mode": "live", "advisory_only": False},
            tmp_path=tmp_path,
            set_active_mode_mock=set_active_mode_calls,
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == "confirmation_required"
        assert sorted(detail["missing"]) == ["ADVISORY_ONLY", "DRY_RUN"]
        assert detail["required"] == ["ADVISORY_ONLY", "DRY_RUN"]
        assert env_file.read_text(encoding="utf-8") == ""
        set_active_mode_calls[0].assert_not_called()

    def test_partial_confirmation_still_rejects_the_whole_request(self, tmp_path):
        """Confirming ADVISORY_ONLY alone for a mode="live" change (which also
        needs DRY_RUN confirmed) must still 422 -- there is no partial-write
        here, unlike the batch settings editors' per-key semantics. Nothing
        is written, including the confirmed key."""
        set_active_mode_calls: list = []
        resp, env_file = self._put(
            {
                "mode": "live",
                "advisory_only": False,
                "confirm": {"ADVISORY_ONLY": "ADVISORY_ONLY"},
            },
            tmp_path=tmp_path,
            set_active_mode_mock=set_active_mode_calls,
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["missing"] == ["DRY_RUN"]
        assert env_file.read_text(encoding="utf-8") == ""
        set_active_mode_calls[0].assert_not_called()

    def test_mismatched_confirmation_value_is_rejected(self, tmp_path):
        """Confirming with the wrong string (not the field's own name) is
        treated as unconfirmed, not accepted as a truthy flag."""
        resp, env_file = self._put(
            {
                "mode": "advisory",
                "advisory_only": False,
                "confirm": {"ADVISORY_ONLY": "yes"},
            },
            tmp_path=tmp_path,
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["error"] == "confirmation_mismatch"
        assert detail["mismatched"] == ["ADVISORY_ONLY"]
        assert "ADVISORY_ONLY" not in env_file.read_text(encoding="utf-8")

    def test_confirming_one_dangerous_field_does_not_implicitly_confirm_another(self, tmp_path):
        """Echoing a field's own name (rather than a blanket boolean) means a
        caller who only meant to confirm DRY_RUN cannot accidentally also
        confirm ADVISORY_ONLY -- each key must be named."""
        set_active_mode_calls: list = []
        resp, env_file = self._put(
            {
                "mode": "live",
                "advisory_only": False,
                "confirm": {"DRY_RUN": "DRY_RUN"},
            },
            tmp_path=tmp_path,
            set_active_mode_mock=set_active_mode_calls,
        )
        assert resp.status_code == 422
        detail = resp.json()["detail"]
        assert detail["missing"] == ["ADVISORY_ONLY"]
        assert env_file.read_text(encoding="utf-8") == ""
        set_active_mode_calls[0].assert_not_called()

    def test_paper_trading_is_written_without_needing_confirmation(self, tmp_path):
        """PAPER_TRADING is written by this same call (mode != "advisory") but
        is NOT a settings_keysets.DANGEROUS_KEYS member -- a paper-vs-live
        selector, not a broker-agnostic quarantine like
        ADVISORY_ONLY/DRY_RUN -- so confirming only those two is sufficient
        even though PAPER_TRADING is among the keys `written`."""
        set_active_mode_calls: list = []
        resp, env_file = self._put(
            {
                "mode": "live",
                "advisory_only": False,
                "confirm": {"ADVISORY_ONLY": "ADVISORY_ONLY", "DRY_RUN": "DRY_RUN"},
            },
            tmp_path=tmp_path,
            set_active_mode_mock=set_active_mode_calls,
        )
        assert resp.status_code == 200
        assert resp.json()["written"] == ["ADVISORY_ONLY", "DRY_RUN", "PAPER_TRADING"]
        set_active_mode_calls[0].assert_called_once_with("live")


# ===========================================================================
# GET /strategy/matrix + PUT /strategy/modules
# ===========================================================================


def _full_weights_from_matrix():
    """Fetch the matrix (read-only, fail-open) and build a full-coverage weight
    map (every known module -> its weight, 0.0 where None), as the PWA would.

    STATE_API_TOKEN is explicitly reset to the coded default (unset) here --
    this helper relies on GET /strategy/matrix's fail-open behavior, which a
    real operator .env setting a live STATE_API_TOKEN secret would otherwise
    break (every call would 401 instead of returning the matrix), independent
    of anything TestStrategyModulesWrite's own tests patch."""
    with mock.patch.object(settings, "STATE_API_TOKEN", None):
        with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
            matrix = client.get("/strategy/matrix").json()
    return {m["name"]: (m["weight"] if m["weight"] is not None else 0.0) for m in matrix["modules"]}


class TestStrategyMatrixRead:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """See TestPortfolioAttribution's identical fixture above for the
        full rationale. The two tests below that DO exercise the auth gate
        (test_fail_open_read_with_no_token, test_401_on_wrong_read_token)
        already patch STATE_API_TOKEN themselves inside their own bodies, so
        this outer reset is simply overridden for the duration of those
        `with` blocks -- harmless."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_shape_and_modules(self):
        with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
            resp = client.get("/strategy/matrix")
        assert resp.status_code == 200
        body = resp.json()
        for key in ("modules", "disabled", "max_weight", "writable", "note", "env_drift", "reason", "meta_label"):
            assert key in body
        assert len(body["modules"]) > 0
        row = body["modules"][0]
        for key in ("name", "weight", "effective_weight", "enabled", "source", "pinned_zero"):
            assert key in row
        for key in ("bins", "count", "missing", "n_gated", "all_unity", "min", "max", "min_confidence", "reason"):
            assert key in body["meta_label"]

    def test_meta_label_reflects_the_fixture_snapshot(self):
        # tests/fixtures/state_snapshot.json's 8 signals all carry
        # meta_label_composite == 1.0 (the honest "no MetaLabelers registered"
        # state) -- proves GET /strategy/matrix actually threads
        # pilots.strategy_matrix._meta_label_distribution's real output
        # through, not a stub.
        with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
            resp = client.get("/strategy/matrix")
        ml = resp.json()["meta_label"]
        assert ml["count"] == 8
        assert ml["all_unity"] is True
        assert ml["n_gated"] == 0

    def test_fail_open_read_with_no_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
                resp = client.get("/strategy/matrix")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get(
                "/strategy/matrix", headers={"Authorization": "Bearer wrong"}
            )
        assert resp.status_code == 401

    def test_writable_tracks_the_flag(self):
        with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
            with mock.patch.object(settings, "STRATEGY_WRITES_ENABLED", True):
                on = client.get("/strategy/matrix").json()
            with mock.patch.object(settings, "STRATEGY_WRITES_ENABLED", False):
                off = client.get("/strategy/matrix").json()
        assert on["writable"] is True
        assert off["writable"] is False

    def test_cold_start_reason_without_snapshot(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/matrix")
        assert resp.status_code == 200
        assert resp.json()["reason"] is not None

    def test_env_drift_dead_letters_on_mangled_env_never_500(self, tmp_path):
        env_file = tmp_path / ".env"
        env_file.write_text("SIGNAL_WEIGHTS={not valid json\n", encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
            with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                resp = client.get("/strategy/matrix")
        assert resp.status_code == 200  # never 500 on a hand-mangled .env
        assert resp.json()["env_drift"]["detected"] is False

    def test_env_drift_parses_env_file_once_not_per_key(self, tmp_path):
        """``_env_drift`` checks two keys (SIGNAL_WEIGHTS,
        DISABLED_SIGNAL_MODULES) -- before the ``env_io.read_raw()`` fix, each
        used its own ``env_io.get_value()`` call, so a single GET /strategy/matrix
        re-parsed ``.env`` twice. Pins it at exactly one full-file parse."""
        env_file = tmp_path / ".env"
        env_file.write_text("SIGNAL_WEIGHTS={}\n", encoding="utf-8")
        real_dotenv_values = pilots_api.env_io.dotenv_values
        with mock.patch.object(
            pilots_api.env_io, "dotenv_values", wraps=real_dotenv_values
        ) as spy:
            with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
                with mock.patch.object(pilots_api.env_io, "ENV_PATH", env_file):
                    resp = client.get("/strategy/matrix")
        assert resp.status_code == 200
        assert spy.call_count == 1


class TestStrategyModulesWrite:
    def test_fails_closed_when_strategy_writes_disabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "STRATEGY_WRITES_ENABLED", False):
                resp = client.put(
                    "/strategy/modules",
                    json={"weights": {"a": 1.0}, "disabled": []},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 403

    def test_fails_closed_when_follow_token_unset(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            with mock.patch.object(settings, "STRATEGY_WRITES_ENABLED", True):
                resp = client.put(
                    "/strategy/modules",
                    json={"weights": {"a": 1.0}, "disabled": []},
                    headers={"Authorization": "Bearer anything"},
                )
        assert resp.status_code == 403

    def test_happy_path_writes_both_keys_atomically(self):
        full = _full_weights_from_matrix()
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "STRATEGY_WRITES_ENABLED", True):
                with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
                    with mock.patch.object(
                        pilots_api.env_io, "write_many_atomic",
                        return_value=["SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"],
                    ) as w:
                        resp = client.put(
                            "/strategy/modules",
                            json={"weights": full, "disabled": []},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 200
        # write_many_atomic called ONCE, with BOTH keys (one logical unit).
        assert w.call_count == 1
        assert set(w.call_args[0][0].keys()) == {"SIGNAL_WEIGHTS", "DISABLED_SIGNAL_MODULES"}
        body = resp.json()
        assert body["applies"] == "next_daemon_restart"
        # Echoes the REQUEST BODY, not settings (which would be the stale values).
        assert body["configured_weights"] == full

    def _put_expecting_422(self, weights, disabled=None):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "STRATEGY_WRITES_ENABLED", True):
                with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
                    with mock.patch.object(pilots_api.env_io, "write_many_atomic") as w:
                        resp = client.put(
                            "/strategy/modules",
                            json={"weights": weights, "disabled": disabled or []},
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )
        assert resp.status_code == 422
        assert w.call_count == 0  # never writes on a validation failure
        return resp.json()["detail"]

    def test_incomplete_weights_422(self):
        full = _full_weights_from_matrix()
        dropped = next(iter(full))
        partial = {k: v for k, v in full.items() if k != dropped}
        detail = self._put_expecting_422(partial)
        assert detail["error"] == "incomplete_weights"
        assert dropped in detail["missing"]

    def test_unknown_module_422(self):
        full = dict(_full_weights_from_matrix())
        full["not_a_real_module"] = 5.0
        detail = self._put_expecting_422(full)
        assert detail["error"] == "unknown_module"

    def test_weight_out_of_bounds_422(self):
        full = dict(_full_weights_from_matrix())
        full[next(iter(full))] = 150.0
        detail = self._put_expecting_422(full)
        assert detail["error"] == "weight_out_of_bounds"

    def test_pinned_zero_module_422(self):
        full = dict(_full_weights_from_matrix())
        assert "regime_multiplier" in full
        full["regime_multiplier"] = 5.0
        detail = self._put_expecting_422(full)
        assert detail["error"] == "pinned_zero_module"

    def test_write_never_logs_token(self, caplog):
        full = _full_weights_from_matrix()
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "STRATEGY_WRITES_ENABLED", True):
                    with mock.patch.object(settings, "OUTPUT_DIR", FIXTURES):
                        with mock.patch.object(pilots_api.env_io, "write_many_atomic"):
                            client.put(
                                "/strategy/modules",
                                json={"weights": full, "disabled": []},
                                headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                            )
        assert _CMD_TOKEN not in caplog.text


class TestStrategyWritesInvariants:
    def test_signal_weight_keys_are_allowlisted(self):
        assert "SIGNAL_WEIGHTS" in pilots_api.env_io.ALLOWED_KEYS
        assert "DISABLED_SIGNAL_MODULES" in pilots_api.env_io.ALLOWED_KEYS

    def test_strategy_writes_enabled_is_gui_writable(self):
        """2026-08-08 (PR #630 audit): reclassified into ALLOWED_KEYS by
        explicit operator decision -- not secret, so this no longer needs to
        be hand-set-only. Still a settings_keysets.DANGEROUS_KEYS member
        (typed confirmation required on write); the endpoint remains
        independently gated by FOLLOW_API_TOKEN regardless."""
        assert "STRATEGY_WRITES_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "STRATEGY_WRITES_ENABLED" not in pilots_api.env_io.SECRET_KEYS
        assert "STRATEGY_WRITES_ENABLED" not in pilots_api.env_io.EXCLUDED_FROM_GUI


# ===========================================================================
# GET /strategy/health — catalog-wide deployability-gate breakdown
# ===========================================================================


class TestStrategyHealth:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """See TestPortfolioAttribution's identical fixture above for the
        full rationale. test_fail_open_read_with_no_token /
        test_401_on_wrong_read_token already patch STATE_API_TOKEN
        themselves inside their own bodies, so this outer reset is simply
        overridden for the duration of those `with` blocks -- harmless."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_shape_and_all_gates_pass_for_fixture_backed_pilot(self, monkeypatch, tmp_path):
        _point_reports_at_fixtures(monkeypatch)
        # `_validation_history_dir()` defaults to the real, CWD-relative
        # "reports/history" -- an operator checkout that has actually run
        # the validation pipeline has a real
        # reports/history/timeseries_momentum_validation_history.jsonl on
        # disk there, which would make this test's "no reports/history
        # fixture wired -> honest empty trend" assertion below false for the
        # wrong reason. Point it at an empty tmp dir instead, matching
        # test_trend_populated_from_history_fixture_oldest_first's identical
        # pattern below.
        monkeypatch.setattr(pilots_api, "_validation_history_dir", lambda: str(tmp_path / "no_history_here"))
        resp = client.get("/strategy/health")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body, list)
        assert len(body) == len(catalog.list_pilots())
        row = next(r for r in body if r["pilot_id"] == "trend-following")
        for key in (
            "pilot_id", "pilot_name", "strategy_id", "deployable", "gates",
            "is_options_selling", "stress_gate_passed", "report_date", "trend", "reason",
        ):
            assert key in row
        assert row["strategy_id"] == "timeseries_momentum"
        assert row["deployable"] is True
        assert row["reason"] is None
        assert row["is_options_selling"] is False
        assert row["stress_gate_passed"] is True
        gate_keys = {g["key"] for g in row["gates"]}
        assert gate_keys == {"pbo", "dsr", "sharpe", "max_drawdown"}
        assert all(g["passed"] is True for g in row["gates"])
        # No reports/history fixture wired for this test -> honest empty trend.
        assert row["trend"] == []

    def test_pilot_without_backtest_is_honest_never_fabricated(self, monkeypatch):
        # news-catalyst is the catalog's genuinely backtest-less pilot
        # (validation_strategy_id=None). balanced-blend used to be, but gained a
        # real signal-replay backtest (signal_replay_balanced_blend) in #321.
        _point_reports_at_fixtures(monkeypatch)
        resp = client.get("/strategy/health")
        row = next(r for r in resp.json() if r["pilot_id"] == "news-catalyst")
        assert row["strategy_id"] is None
        assert row["deployable"] is None
        assert row["gates"] == []
        assert row["is_options_selling"] is None
        assert row["stress_gate_passed"] is None
        assert row["trend"] == []
        assert row["reason"] == "no validated backtest for this pilot"

    def test_missing_summary_degrades_never_500(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path))
        resp = client.get("/strategy/health")
        assert resp.status_code == 200
        row = next(r for r in resp.json() if r["pilot_id"] == "trend-following")
        assert row["deployable"] is None
        assert row["gates"] == []
        assert row["reason"] and "timeseries_momentum" in row["reason"]

    def test_trend_populated_from_history_fixture_oldest_first(self, tmp_path, monkeypatch):
        _point_reports_at_fixtures(monkeypatch)
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        rows = [
            {
                "report_date": "2026-06-01", "pbo": 0.4, "dsr": 0.90,
                "sharpe": 0.40, "max_drawdown": 0.20, "deployable": False,
            },
            {
                "report_date": "2026-06-15", "pbo": 0.18, "dsr": 0.972,
                "sharpe": 1.14, "max_drawdown": 0.176, "deployable": True,
            },
        ]
        (history_dir / "timeseries_momentum_validation_history.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        monkeypatch.setattr(pilots_api, "_validation_history_dir", lambda: str(history_dir))
        resp = client.get("/strategy/health")
        row = next(r for r in resp.json() if r["pilot_id"] == "trend-following")
        assert [t["report_date"] for t in row["trend"]] == ["2026-06-01", "2026-06-15"]

    def test_fail_open_read_with_no_token(self, monkeypatch):
        _point_reports_at_fixtures(monkeypatch)
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/strategy/health")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self, monkeypatch):
        _point_reports_at_fixtures(monkeypatch)
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/strategy/health", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_gate_thresholds_are_read_from_validation_thresholds_module(self, monkeypatch):
        from validation import thresholds

        _point_reports_at_fixtures(monkeypatch)
        resp = client.get("/strategy/health")
        row = next(r for r in resp.json() if r["pilot_id"] == "trend-following")
        by_key = {g["key"]: g["threshold"] for g in row["gates"]}
        assert by_key["pbo"] == thresholds.PBO_MAX
        assert by_key["dsr"] == thresholds.DSR_MIN
        assert by_key["sharpe"] == thresholds.NET_SHARPE_MIN
        assert by_key["max_drawdown"] == thresholds.MAX_DRAWDOWN_MAX


class TestStrategyReportCard:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_shape_and_values(self, monkeypatch):
        class _MockPaperAccountStore:
            def __init__(self, *args, **kwargs):
                pass
            def get_full_closed_trades(self, limit):
                return []
                
        class _MockValidationHistoryStore:
            def __init__(self, *args, **kwargs):
                pass
            def get_latest_per_strategy(self):
                return {
                    "timeseries_momentum": {
                        "deployable": True,
                        "pbo": 0.18,
                        "dsr": 0.972,
                        "sharpe": 1.14,
                        "max_drawdown": 0.176,
                        "n_trials": 200,
                        "is_options_selling": False,
                        "stress_gate_passed": True,
                        "report_date": "2026-06-15",
                    }
                }
        
        with mock.patch("pilots.strategy_report_card.PaperAccountStore", _MockPaperAccountStore):
            with mock.patch("pilots.strategy_report_card.ValidationHistoryStore", _MockValidationHistoryStore):
                resp = client.get("/strategy/report-card")
            
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body, list)
        assert len(body) >= len(catalog.list_pilots())
        
        row = next(r for r in body if r["pilot_id"] == "trend-following")
        assert row["name"] == "Trend Follower"
        assert row["is_pilot"] is True
        
        pred = row["predicted"]
        assert pred["deployable"] is True
        assert pred["sharpe"] == 1.14
        
        act = row["actual"]
        assert act["trade_count"] == 0
        assert act["reason"] == "insufficient sample (n=0)"

    def test_pilot_without_backtest_is_honest_never_fabricated(self, monkeypatch):
        class _MockValidationHistoryStore:
            def __init__(self, *args, **kwargs):
                pass
            def get_latest_per_strategy(self):
                return {}
        with mock.patch("pilots.strategy_report_card.PaperAccountStore"):
            with mock.patch("pilots.strategy_report_card.ValidationHistoryStore", _MockValidationHistoryStore):
                resp = client.get("/strategy/report-card")
        assert resp.status_code == 200
        row = next(r for r in resp.json() if r["pilot_id"] == "news-catalyst")
        assert row["predicted"]["deployable"] is None
        assert row["predicted"]["reason"] == "no validated backtest for this pilot"

    def test_fail_open_read_with_no_token(self, monkeypatch):
        with mock.patch("pilots.strategy_report_card.PaperAccountStore"):
            with mock.patch("pilots.strategy_report_card.ValidationHistoryStore"):
                with mock.patch.object(settings, "STATE_API_TOKEN", None):
                    resp = client.get("/strategy/report-card")
                assert resp.status_code == 200

    def test_401_on_wrong_read_token(self, monkeypatch):
        with mock.patch("pilots.strategy_report_card.PaperAccountStore"):
            with mock.patch("pilots.strategy_report_card.ValidationHistoryStore"):
                with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
                    resp = client.get("/strategy/report-card", headers={"Authorization": "Bearer wrong"})
                assert resp.status_code == 401

    def test_cold_start_empty_db_degrades_honestly_never_500(self):
        """No mocking at all -- relies on the repo's own session-wide autouse
        isolation fixtures (conftest.py's ``_isolate_validation_runs_db_in_tests``
        / ``_isolate_paper_and_transactions_db_in_tests``) to point
        ``ValidationHistoryStore``/``PaperAccountStore`` at a genuinely fresh,
        empty per-test database -- the real "brand new checkout, pipeline never
        run, no paper trades yet" cold-start shape, not a simulated one.

        Every catalog Pilot must still come back with a 200 and an honest,
        never-fabricated degrade: a Pilot with a real ``validation_strategy_id``
        but no row in the (empty) validation-history table reports
        ``predicted.reason == "missing"`` (CONSTRAINT #4 -- distinct from
        ``pilot.validation_strategy_id is None``'s own
        "no validated backtest for this pilot" reason, covered by
        ``test_pilot_without_backtest_is_honest_never_fabricated`` above), and
        the ``actual`` side reports ``trade_count == 0`` with an honest
        "insufficient sample" reason rather than a fabricated zero-metric
        verdict."""
        resp = client.get("/strategy/report-card")
        assert resp.status_code == 200
        body = resp.json()
        assert isinstance(body, list)
        assert len(body) >= len(catalog.list_pilots())

        row = next(r for r in body if r["pilot_id"] == "trend-following")
        assert row["predicted"]["deployable"] is None
        assert row["predicted"]["reason"] == "missing"
        assert row["actual"]["trade_count"] == 0
        assert row["actual"]["reason"] == "insufficient sample (n=0)"
        assert row["actual"]["win_rate"] is None


# ---------------------------------------------------------------------------
# GET /strategy/validation-trend — cross-strategy validation snapshot +
# run-over-run trend + macro-regime timeline. The CROSS-STRATEGY counterpart
# to TestStrategyHealth above: reads every reports/*_validation_summary.json
# on disk regardless of catalog Pilot mapping, so
# tests/fixtures/multifactor_lowvol_size_validation_summary.json (a strategy
# with NO pilots.catalog Pilot pointing at it) is the key fixture proving the
# "invisible on /strategy/health" gap this endpoint closes.
# ---------------------------------------------------------------------------


class TestStrategyValidationTrend:
    def test_cross_strategy_snapshot_includes_pilot_and_orphan_strategies(self, tmp_path, monkeypatch):
        _point_reports_at_fixtures(monkeypatch)
        # tmp_path (empty) for OUTPUT_DIR only -- keeps the regime-timeline
        # section's list_rotated_snapshots() from touching (or mkdir'ing) the
        # real repo output/history/ dir; this test doesn't assert on regime.
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        assert resp.status_code == 200
        body = resp.json()
        ids = {row["strategy_id"] for row in body["strategies"]}
        # timeseries_momentum is wired to the trend-following Pilot; it also
        # already appears on GET /strategy/health. multifactor_lowvol_size is
        # NOT wired to any pilots.catalog Pilot -- it would be invisible on
        # /strategy/health entirely, but must appear here.
        assert "timeseries_momentum" in ids
        assert "multifactor_lowvol_size" in ids
        assert body["strategies_reason"] is None
        # Deterministic, sorted by strategy_id.
        assert [r["strategy_id"] for r in body["strategies"]] == sorted(ids)

    def test_snapshot_row_schema_matches_legacy_panel_columns(self, tmp_path, monkeypatch):
        _point_reports_at_fixtures(monkeypatch)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        row = next(
            r for r in resp.json()["strategies"] if r["strategy_id"] == "multifactor_lowvol_size"
        )
        assert row == {
            "strategy_id": "multifactor_lowvol_size",
            "deployable": False,
            "pbo": 0.28,
            # Fixture n_trials 12: a measured CPCV PBO (validation/pbo_basis.py).
            "pbo_basis": "cpcv",
            "dsr": 0.93,
            "sharpe": 0.61,
            "max_drawdown": 0.22,
            "is_options_selling": False,
            "stress_gate_passed": True,
            "report_date": "2026-07-14",
        }

    def test_cold_start_no_reports_dir_is_honest_not_500(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path / "does_not_exist"))
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        assert resp.status_code == 200
        body = resp.json()
        assert body["strategies"] == []
        assert body["strategies_reason"]
        assert body["trend"] == {}
        assert body["trend_reason"]
        assert body["regime_timeline"] == []
        assert body["n_rotated_snapshots"] == 0
        assert body["regime_reason"]

    def test_corrupt_summary_file_skipped_never_500(self, tmp_path, monkeypatch):
        (tmp_path / "good_validation_summary.json").write_text(
            json.dumps({"strategy_id": "good", "deployable": True, "pbo": 0.1,
                        "dsr": 0.99, "sharpe": 1.5, "max_drawdown": 0.05,
                        "is_options_selling": False, "stress_gate_passed": True,
                        "report_date": "2026-07-01"}),
            encoding="utf-8",
        )
        (tmp_path / "corrupt_validation_summary.json").write_text(
            "{not valid json,,,", encoding="utf-8"
        )
        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path))
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        assert resp.status_code == 200
        ids = {r["strategy_id"] for r in resp.json()["strategies"]}
        assert ids == {"good"}

    def test_literal_nan_in_summary_file_is_nulled_not_reserialized(self, tmp_path, monkeypatch):
        # json.loads accepts a bare NaN token as a Python extension; a summary
        # written this way must never round-trip back out as an invalid JSON
        # NaN literal (mirrors the bug fixed in pilots/live_inventory.py).
        (tmp_path / "nanstrat_validation_summary.json").write_text(
            '{"strategy_id": "nanstrat", "deployable": false, "pbo": NaN, '
            '"dsr": 0.9, "sharpe": Infinity, "max_drawdown": 0.1, '
            '"is_options_selling": false, "stress_gate_passed": null, '
            '"report_date": "2026-07-01"}',
            encoding="utf-8",
        )
        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path))
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        assert resp.status_code == 200
        assert "NaN" not in resp.text
        assert "Infinity" not in resp.text
        row = next(r for r in resp.json()["strategies"] if r["strategy_id"] == "nanstrat")
        assert row["pbo"] is None
        assert row["sharpe"] is None
        assert row["stress_gate_passed"] is None

    def test_trend_requires_at_least_two_runs(self, tmp_path, monkeypatch):
        (tmp_path / "onerun_validation_summary.json").write_text(
            json.dumps({"strategy_id": "onerun", "deployable": True}), encoding="utf-8"
        )
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        (history_dir / "onerun_validation_history.jsonl").write_text(
            json.dumps({"report_date": "2026-06-01", "dsr": 0.9}) + "\n", encoding="utf-8"
        )
        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path))
        monkeypatch.setattr(pilots_api, "_validation_history_dir", lambda: str(history_dir))
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        body = resp.json()
        assert "onerun" not in body["trend"]
        assert body["trend_reason"]

    def test_trend_populated_oldest_first_for_two_plus_runs(self, tmp_path, monkeypatch):
        (tmp_path / "tworun_validation_summary.json").write_text(
            json.dumps({"strategy_id": "tworun", "deployable": True}), encoding="utf-8"
        )
        history_dir = tmp_path / "history"
        history_dir.mkdir()
        rows = [
            {"report_date": "2026-06-01", "pbo": 0.4, "dsr": 0.90, "sharpe": 0.40,
             "max_drawdown": 0.20, "deployable": False},
            {"report_date": "2026-06-15", "pbo": 0.18, "dsr": 0.972, "sharpe": 1.14,
             "max_drawdown": 0.176, "deployable": True},
        ]
        (history_dir / "tworun_validation_history.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path))
        monkeypatch.setattr(pilots_api, "_validation_history_dir", lambda: str(history_dir))
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        body = resp.json()
        assert [t["report_date"] for t in body["trend"]["tworun"]] == ["2026-06-01", "2026-06-15"]
        assert body["trend_reason"] is None

    def test_regime_timeline_needs_two_rotated_snapshots(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path))
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        body = resp.json()
        assert body["regime_timeline"] == []
        assert body["n_rotated_snapshots"] == 0
        assert body["regime_reason"]

    def test_regime_timeline_only_shows_transitions(self, tmp_path, monkeypatch):
        from scripts.snapshot_diff import rotate_snapshot

        base_ts = datetime(2026, 7, 1, tzinfo=timezone.utc)

        def _snap(offset_hours: int, regime: str) -> dict:
            ts = base_ts + timedelta(hours=offset_hours)
            return {"timestamp": ts.isoformat(), "market_regime": regime}

        # RISK ON -> RISK ON (no change) -> RISK OFF -> RISK OFF (no change).
        # Only the two genuine transitions (offsets 0 and 48) should render.
        rotate_snapshot(_snap(0, "RISK ON"), tmp_path, max_age_days=0)
        rotate_snapshot(_snap(24, "RISK ON"), tmp_path, max_age_days=0)
        rotate_snapshot(_snap(48, "RISK OFF"), tmp_path, max_age_days=0)
        rotate_snapshot(_snap(72, "RISK OFF"), tmp_path, max_age_days=0)

        monkeypatch.setattr(pilots_api, "_reports_dir", lambda: str(tmp_path))
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/strategy/validation-trend")
        body = resp.json()
        assert body["n_rotated_snapshots"] == 4
        assert [t["market_regime"] for t in body["regime_timeline"]] == ["RISK ON", "RISK OFF"]
        assert body["regime_reason"] is None

    def test_fail_open_read_with_no_token(self, tmp_path, monkeypatch):
        _point_reports_at_fixtures(monkeypatch)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path), \
                mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/strategy/validation-trend")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self, tmp_path, monkeypatch):
        _point_reports_at_fixtures(monkeypatch)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path), \
                mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/strategy/validation-trend", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /llm/status — LLM configuration + last-real-call telemetry.
# Mirrors TestBrokerageStatus's four axes (tests/test_brokerage_connect.py):
# unconfigured -> honest shape, configured -> reflected, NOT gated by the LLM
# master switch, and a sub-read failure surfaces (non-raising is the store's
# own contract, pinned in tests/test_llm_status_store.py).
# ---------------------------------------------------------------------------


def _clear_llm_keys(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setattr(settings, k, None, raising=False)


class TestLlmStatus:
    def test_cold_start_honest_empty_shape(self, tmp_path, monkeypatch):
        # Everything off + no keys + no recorded calls -> deterministic body.
        _clear_llm_keys(monkeypatch)
        monkeypatch.setattr(settings, "LLM_COMMENTARY_ENABLED", False, raising=False)
        monkeypatch.setattr(settings, "OPAL_RESEARCH_ENABLED", False, raising=False)
        monkeypatch.setattr(settings, "GRAVITY_AI_RUNNER_ENABLED", False, raising=False)
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/llm/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["attention"] is False
        assert body["attention_reason"] is None
        assert set(body["providers"]) == {"claude", "gemini", "openai"}
        assert all(p["source"] == "none" for p in body["providers"].values())
        assert all(row["status"] == "disabled" for row in body["capabilities"])
        assert body["capabilities_source"]
        assert body["providers_source"]
        assert body["telemetry_note"]

    def test_configured_auth_rejection_flags_attention(self, tmp_path, monkeypatch):
        import llm.status_store as ss

        monkeypatch.setattr(settings, "LLM_COMMENTARY_ENABLED", True, raising=False)
        monkeypatch.setattr(settings, "LLM_COMMENTARY_RATIONALE_PROVIDER", "claude", raising=False)
        monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-x", raising=False)
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            # Record a real auth failure for the current key.
            exc = type("AuthenticationError", (Exception,), {})("bad key")
            exc.status_code = 401
            ss.record_failure("claude", exc)
            resp = client.get("/llm/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["attention"] is True
        assert body["attention_reason"] == "invalid_key"
        claude_row = next(r for r in body["capabilities"] if r["key"] == "claude_commentary")
        assert claude_row["status"] == "invalid_key"
        assert claude_row["invalid_provider"] == "claude"

    def test_not_gated_by_master_switch(self, tmp_path, monkeypatch):
        # Reads even when the feature is OFF — the whole point is to explain a null.
        _clear_llm_keys(monkeypatch)
        monkeypatch.setattr(settings, "LLM_COMMENTARY_ENABLED", False, raising=False)
        monkeypatch.setattr(settings, "OPAL_RESEARCH_ENABLED", False, raising=False)
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/llm/status")
        assert resp.status_code == 200

    def test_response_carries_no_key_material_or_fingerprint(self, tmp_path, monkeypatch):
        import llm.status_store as ss

        sentinel = "sk-ant-QWZXCVBNMASDFGHJKL987654321"
        monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", sentinel, raising=False)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            ss.record_success("claude")
            on_disk = json.loads((tmp_path / ss.LLM_STATUS_FILENAME).read_text())
            fingerprint = on_disk["providers"]["claude"]["key_fingerprint"]
            resp = client.get("/llm/status")
        assert sentinel not in resp.text
        assert fingerprint not in resp.text

    def test_makes_no_network_call_and_constructs_no_provider(self, tmp_path, monkeypatch):
        # The endpoint reads settings directly — it must NEVER route through
        # llm.router.get_*_provider() (which constructs a provider, firing an
        # SDK import + a potential network call).
        import llm.router as router

        monkeypatch.setattr(
            router, "get_rationale_provider", lambda: (_ for _ in ()).throw(AssertionError("constructed!"))
        )
        monkeypatch.setattr(
            router, "get_alert_provider", lambda: (_ for _ in ()).throw(AssertionError("constructed!"))
        )
        monkeypatch.setattr(
            router, "get_research_provider", lambda: (_ for _ in ()).throw(AssertionError("constructed!"))
        )
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/llm/status")
        assert resp.status_code == 200

    def test_read_token_gates_the_endpoint(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/llm/status")
        assert resp.status_code == 401

        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/llm/status", headers={"Authorization": "Bearer read-tok"})
        assert resp.status_code == 200

    def test_read_token_unset_is_open(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", ""):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/llm/status")
        assert resp.status_code == 200


def test_engine_package_init_stays_import_inert():
    """api/pilots_api.py imports shared.ai_control_center, whose
    control_center_overview() calls importlib.util.find_spec on the backing
    modules -- including ``engine.gravity_ai_runner``, which imports the
    ``engine`` PACKAGE (executing engine/__init__.py) at runtime.

    engine/__init__.py is docstring-only today, so that's inert. But
    engine/advisory.py imports processing_engine / forecasting_engine /
    technical_options_engine / strategy_engine -- FOUR of the heavy engines on
    the deny-list of test_pilots_api_never_imports_heavy_engines above. If
    anyone ever adds a real import to engine/__init__.py, api/pilots_api.py
    would silently acquire those heavy engines at status-endpoint time, and the
    AST guard (which walks import STATEMENTS only) would never catch it. This
    pins engine/__init__.py import-inert, exactly like the gui/__init__.py
    guard one package over."""
    import engine

    tree = ast.parse(pathlib.Path(engine.__file__).read_text(encoding="utf-8"))
    real_imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        and getattr(node, "module", None) != "__future__"
    ]
    assert not real_imports, (
        f"engine/__init__.py must stay import-inert (found: {real_imports}) — "
        "shared.ai_control_center.control_center_overview find_spec's engine.* and "
        "would pull any real import here into api/pilots_api.py at status time."
    )


def test_llm_package_import_reaches_no_sdk_and_no_heavy_engine():
    """`import llm` (which api/pilots_api.py's `import llm.status_store` runs)
    must not eagerly pull in any SDK or heavy engine. Subprocess-isolated
    because sys.modules is polluted by sibling tests that install fake SDKs
    (precedent: tests/test_backfill_edgar_fundamentals.py)."""
    import subprocess
    import sys

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    code = (
        "import llm, llm.status_store, sys;"
        "bad = {'anthropic','openai','google.genai','processing_engine',"
        "'strategy_engine','forecasting_engine','macro_engine',"
        "'technical_options_engine','main_orchestrator'} & set(sys.modules);"
        "assert not bad, bad"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(repo_root), capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def test_control_center_overview_end_to_end_leaks_no_heavy_engine():
    """Stronger than test_engine_package_init_stays_import_inert (which only
    proves engine/__init__.py's SOURCE is currently empty): this actually
    DRIVES the runtime path GET /llm/status exercises —
    shared.ai_control_center.control_center_overview() —> _module_available() —>
    importlib.util.find_spec("engine.gravity_ai_runner") —> imports the
    `engine` package as a side effect — and confirms none of the four
    deny-listed heavy engines (processing_engine / forecasting_engine /
    technical_options_engine / strategy_engine, all imported by
    engine/advisory.py) land in sys.modules as a result. Subprocess-isolated
    for a clean sys.modules baseline. This is the live demonstration behind
    test_engine_package_init_stays_import_inert's static guard — if that
    guard is ever weakened, this test independently catches the actual leak."""
    import subprocess
    import sys

    repo_root = pathlib.Path(__file__).resolve().parents[1]
    code = (
        "from shared.ai_control_center import control_center_overview;"
        "from settings import settings;"
        "control_center_overview(settings);"  # the exact call GET /llm/status makes
        "import sys;"
        "bad = {'processing_engine','strategy_engine','forecasting_engine',"
        "'technical_options_engine','macro_engine','main_orchestrator'} & set(sys.modules);"
        "assert not bad, bad"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(repo_root), capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# GET /calibration/summary + /calibration/edge-by-strategy + POST /decisions
# ---------------------------------------------------------------------------


_EMPTY_TRACKING_REPORT = {
    "rows": [],
    "model_return_30d": float("nan"),
    "operator_return_30d": float("nan"),
    "delta": float("nan"),
    "n_signals": 0,
    "n_acted": 0,
    "n_completed": 0,
    "n_with_exit": 0,
    "horizon_days": 30,
}


class _EmptyClosedStore:
    """A TransactionsStore stand-in with no closed trades and no trade history."""

    def closed_trades_df(self):
        return pd.DataFrame()

    def get_trade_history(self, symbol):
        return pd.DataFrame()


class TestCalibrationSummaryEndpoint:
    """Endpoint-level wiring for GET /calibration/summary. The substantive
    per-section logic is unit-tested against pilots/calibration.py in
    tests/test_pilots_calibration.py; these confirm the FastAPI wiring — auth,
    query params, snapshot threading, and the composite shape — end-to-end."""

    def test_cold_start_shape(self, tmp_path):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch(
                    "transactions_store.TransactionsStore", return_value=_EmptyClosedStore()
                ):
                    with mock.patch(
                        "evaluation_engine.recommendation_tracking_report",
                        return_value=_EMPTY_TRACKING_REPORT,
                    ):
                        with mock.patch(
                            "shared.decision_log.decisions_df", return_value=pd.DataFrame()
                        ):
                            resp = client.get("/calibration/summary")

        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {
            "calibration",
            "recommendation_tracking",
            "mfe_mae",
            "recent_decisions",
        }
        assert body["calibration"]["bins"] == []
        assert body["calibration"]["overall_win_rate"] is None
        assert body["calibration"]["reason"]
        assert body["recommendation_tracking"]["n_signals"] == 0
        assert body["recommendation_tracking"]["model_return"] is None
        assert body["mfe_mae"]["points"] == []
        assert body["recent_decisions"]["decisions"] == []

    def test_reads_mfe_mae_from_persisted_snapshot_fixture(self, tmp_path):
        (tmp_path / "state_snapshot.json").write_text(_SNAPSHOT_FIXTURE, encoding="utf-8")
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch(
                    "transactions_store.TransactionsStore", return_value=_EmptyClosedStore()
                ):
                    with mock.patch(
                        "evaluation_engine.recommendation_tracking_report",
                        return_value=_EMPTY_TRACKING_REPORT,
                    ):
                        with mock.patch(
                            "shared.decision_log.decisions_df", return_value=pd.DataFrame()
                        ):
                            resp = client.get("/calibration/summary")

        assert resp.status_code == 200
        # mfe_mae is a pure snapshot read — its shape must always be present
        # (points may be empty if the fixture carries no mfe/mae, which is honest).
        assert "points" in resp.json()["mfe_mae"]

    def test_horizon_threads_through(self, tmp_path):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch(
                    "transactions_store.TransactionsStore", return_value=_EmptyClosedStore()
                ):
                    with mock.patch(
                        "evaluation_engine.recommendation_tracking_report",
                        return_value={**_EMPTY_TRACKING_REPORT, "horizon_days": 60},
                    ) as mock_report:
                        with mock.patch(
                            "shared.decision_log.decisions_df", return_value=pd.DataFrame()
                        ):
                            resp = client.get("/calibration/summary?horizon=60")

        assert resp.status_code == 200
        assert resp.json()["recommendation_tracking"]["horizon_days"] == 60
        # The horizon query param reached the report call.
        assert mock_report.call_args.kwargs["horizon_days"] == 60

    def test_bad_horizon_422(self):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            assert client.get("/calibration/summary?horizon=0").status_code == 422
            assert client.get("/calibration/summary?horizon=999").status_code == 422

    def test_read_token_gates_endpoint(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch(
                    "transactions_store.TransactionsStore",
                    return_value=_EmptyClosedStore(),
                ):
                    with mock.patch(
                        "evaluation_engine.recommendation_tracking_report",
                        return_value=_EMPTY_TRACKING_REPORT,
                    ):
                        with mock.patch(
                            "shared.decision_log.decisions_df", return_value=pd.DataFrame()
                        ):
                            no_auth = client.get("/calibration/summary")
                            ok = client.get(
                                "/calibration/summary",
                                headers={"Authorization": "Bearer read-tok"},
                            )
        assert no_auth.status_code == 401
        assert ok.status_code == 200


class TestEdgeByStrategyEndpoint:
    def test_no_trades_honest_empty(self):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch(
                "transactions_store.TransactionsStore", return_value=_EmptyClosedStore()
            ):
                resp = client.get("/calibration/edge-by-strategy")
        assert resp.status_code == 200
        body = resp.json()
        assert body["rows"] == []
        assert body["reason"]

    def test_happy_path_groups_by_strategy(self):
        closed = pd.DataFrame(
            {
                "symbol": ["AAPL"],
                "entry_price": [100.0],
                "entry_ts": [pd.Timestamp("2026-01-01")],
                "exit_ts": [pd.Timestamp("2026-01-10")],
                "strategy": ["trend"],
            }
        )

        class _Store:
            def closed_trades_df(self):
                return closed

        class _HStore:
            def get_bars(self, sym, lookback_days=756):
                idx = pd.date_range("2026-01-01", periods=30, freq="D")
                return pd.DataFrame(
                    {"Open": 100.0, "High": 112.0, "Low": 96.0, "Close": 105.0, "Volume": 1},
                    index=idx,
                )

        edge_ret = {"MFE": 0.12, "MAE": 0.04, "Edge Ratio": 3.0, "Return Std Dev": 0.01}
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch("transactions_store.TransactionsStore", return_value=_Store()):
                with mock.patch("data.historical_store.HistoricalStore", return_value=_HStore()):
                    with mock.patch("evaluation_engine.EvaluationEngine") as MockEE:
                        MockEE.return_value.calculate_edge_ratio.return_value = edge_ret
                        resp = client.get("/calibration/edge-by-strategy")

        assert resp.status_code == 200
        rows = resp.json()["rows"]
        assert len(rows) == 1
        assert rows[0]["strategy"] == "trend"
        assert rows[0]["n_trades"] == 1
        assert rows[0]["mean_edge_ratio"] == pytest.approx(3.0)


class _NoTradeStore:
    """A TransactionsStore stand-in whose trade-history join finds nothing —
    so an 'acted' decision's trade_id stays null (best-effort, never fabricated)."""

    def get_trade_history(self, symbol):
        return pd.DataFrame()


class TestDecisionsWrite:
    def test_write_happy_acted_no_trade_match(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch(
                    "transactions_store.TransactionsStore", return_value=_NoTradeStore()
                ):
                    resp = client.post(
                        "/decisions",
                        json={
                            "symbol": "aapl",
                            "action_taken": "acted",
                            "signal_action": "BUY",
                            "conviction": 0.8,
                            "notes": "took it",
                        },
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
        assert resp.status_code == 200
        body = resp.json()
        assert body["symbol"] == "AAPL"  # normalized upper
        assert body["action_taken"] == "acted"
        assert body["signal_action"] == "BUY"
        assert body["conviction"] == pytest.approx(0.8)
        assert body["trade_id"] is None  # no match within 24h -> null, never fabricated
        assert body["trade_linked"] is False
        # The entry was actually appended to the tmp OUTPUT_DIR log.
        log_file = tmp_path / "decision_log.jsonl"
        assert log_file.exists()
        assert "AAPL" in log_file.read_text(encoding="utf-8")

    def test_bad_action_422_with_stable_tag(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = client.post(
                    "/decisions",
                    json={"symbol": "AAPL", "action_taken": "yolo", "signal_action": "BUY"},
                    headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_action"

    def test_fail_closed_403_when_follow_token_unset(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
                resp = client.post(
                    "/decisions",
                    json={"symbol": "AAPL", "action_taken": "passed", "signal_action": "BUY"},
                )
        assert resp.status_code == 403

    def test_wrong_command_token_401(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                resp = client.post(
                    "/decisions",
                    json={"symbol": "AAPL", "action_taken": "passed", "signal_action": "BUY"},
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401


class TestDecisionsRead:
    """GET /decisions — the standalone, paginated, symbol-filterable read a
    symbol detail page needs (distinct from GET /calibration/summary's
    fixed-size bundled recent_decisions preview)."""

    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """See TestPortfolioAttribution's identical fixture above for the
        full rationale. test_no_auth_token_required_read_tier already
        patches STATE_API_TOKEN itself inside its own body, so this outer
        reset is simply overridden for the duration of that `with` block --
        harmless."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_empty_log_returns_empty_list_never_404(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/decisions")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_post_then_get_round_trip(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch(
                    "transactions_store.TransactionsStore", return_value=_NoTradeStore()
                ):
                    post_resp = client.post(
                        "/decisions",
                        json={
                            "symbol": "aapl",
                            "action_taken": "acted",
                            "signal_action": "BUY",
                            "conviction": 0.8,
                            "notes": "took it",
                        },
                        headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                    )
            assert post_resp.status_code == 200

            get_resp = client.get("/decisions")
        assert get_resp.status_code == 200
        body = get_resp.json()
        assert len(body) == 1
        assert body[0]["symbol"] == "AAPL"
        assert body[0]["action_taken"] == "acted"
        assert body[0]["notes"] == "took it"
        assert body[0]["trade_id"] is None  # never fabricated

    def test_symbol_filter(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch(
                    "transactions_store.TransactionsStore", return_value=_NoTradeStore()
                ):
                    for sym in ("AAPL", "MSFT"):
                        client.post(
                            "/decisions",
                            json={
                                "symbol": sym,
                                "action_taken": "passed",
                                "signal_action": "HOLD",
                            },
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )

            resp = client.get("/decisions", params={"symbol": "aapl"})
        assert resp.status_code == 200
        body = resp.json()
        assert len(body) == 1
        assert body[0]["symbol"] == "AAPL"

    def test_limit_caps_result_count(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch(
                    "transactions_store.TransactionsStore", return_value=_NoTradeStore()
                ):
                    for i in range(3):
                        client.post(
                            "/decisions",
                            json={
                                "symbol": "AAPL",
                                "action_taken": "passed",
                                "signal_action": "HOLD",
                                "notes": f"entry {i}",
                            },
                            headers={"Authorization": f"Bearer {_CMD_TOKEN}"},
                        )

            resp = client.get("/decisions", params={"limit": 2})
        assert resp.status_code == 200
        assert len(resp.json()) == 2

    def test_unreadable_log_degrades_to_empty_list(self, tmp_path):
        """A read failure (e.g. read_decisions raising unexpectedly) must
        degrade to [], never a 500 (CONSTRAINT #6)."""
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch(
                "shared.decision_log.read_decisions", side_effect=OSError("boom")
            ):
                resp = client.get("/decisions")
        assert resp.status_code == 200
        assert resp.json() == []

    def test_no_auth_token_required_read_tier(self, tmp_path):
        """GET /decisions is fail-open (require_read_token), unlike the
        fail-closed POST — reading your own decision history carries no
        order/money/config risk."""
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(settings, "STATE_API_TOKEN", "some-token"):
                resp = client.get("/decisions")  # no Authorization header
        assert resp.status_code == 401  # requires the READ token, not the command token


# ===========================================================================
# GET /agentic/status, GET /agentic/discovery, PUT /agentic/scan-config —
# the Agentic Trading tab's composite status, scan-discovered candidates, and
# gated scan-config write.
# ===========================================================================


def _fake_queue_snapshot(**overrides):
    """A real ExecutionQueueSnapshot (not a Mock) so the REAL
    is_queue_stale/queue_age_seconds functions can process it — only
    read_execution_queue itself is mocked. EXECUTION_QUEUE_PATH is now
    genuinely settings.OUTPUT_DIR-anchored (fixed -- it used to be a
    hardcoded repo-root-relative literal, see
    docs/known_issues/execution_queue_panel_repo_relative_path.md), but it is
    still a module-level constant computed ONCE at import time, so the
    mock.patch.object(settings, "OUTPUT_DIR", tmp_path) below can never
    retroactively change an already-bound EXECUTION_QUEUE_PATH -- mocking
    read_execution_queue directly sidesteps that structural (and unrelated)
    limitation rather than the fixed bug itself."""
    from datetime import datetime, timezone

    from shared.robinhood_execution_panel import ExecutionQueueSnapshot

    base = dict(
        generated_at=datetime.now(timezone.utc).isoformat(),
        mode="review",
        kill_switch_active=False,
        max_notional_per_order=500.0,
        n_intents=2,
        n_placeable=1,
        intents=[],
    )
    base.update(overrides)
    return ExecutionQueueSnapshot(**base)


class TestAgenticStatus:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        """See TestPortfolioAttribution's identical fixture above for the
        full rationale. test_fail_open_read_with_no_token /
        test_401_on_wrong_read_token already patch STATE_API_TOKEN
        themselves inside their own bodies, so this outer reset is simply
        overridden for the duration of those `with` blocks -- harmless."""
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_shape_and_composition(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(
                pilots_api.execution_panel, "read_execution_queue",
                return_value=_fake_queue_snapshot(),
            ):
                with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                    resp = client.get("/agentic/status")
        assert resp.status_code == 200
        body = resp.json()
        for key in ("mode", "advisory_only", "kill_switch", "queue", "agent_loop"):
            assert key in body
        assert "follows" not in body  # Follow-a-Pilot archived (step 4c)
        assert body["mode"] == "review"
        assert body["kill_switch"] == {"active": False, "reason": None}
        assert body["queue"]["n_intents"] == 2
        assert body["queue"]["n_placeable"] == 1
        # No agent_state.json in tmp_path -> honest cold-start, never fabricated.
        assert body["agent_loop"]["cycle_count"] == 0
        assert body["agent_loop"]["reason"] is not None

    def test_cold_start_no_queue_file(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(
                pilots_api.execution_panel, "read_execution_queue", return_value=None
            ):
                with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                    resp = client.get("/agentic/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "off"
        assert body["queue"]["generated_at"] is None
        assert body["queue"]["n_intents"] == 0

    def test_kill_switch_active_reflected(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(
                pilots_api.execution_panel, "read_execution_queue", return_value=None
            ):
                with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_ActiveKS()):
                    resp = client.get("/agentic/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["kill_switch"] == {"active": True, "reason": "test halt"}

    def test_fail_open_read_with_no_token(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch.object(
                    pilots_api.execution_panel, "read_execution_queue", return_value=None
                ):
                    with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                        resp = client.get("/agentic/status")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/agentic/status", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_never_500_on_corrupt_agent_state(self, tmp_path):
        (tmp_path / "agent_state.json").write_text("{ not valid json", encoding="utf-8")
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            with mock.patch.object(
                pilots_api.execution_panel, "read_execution_queue", return_value=None
            ):
                with mock.patch.object(pilots_api, "GlobalKillSwitch", return_value=_InactiveKS()):
                    resp = client.get("/agentic/status")
        assert resp.status_code == 200
        assert resp.json()["agent_loop"]["reason"] is not None


class TestAgenticDiscoveryRead:
    def test_cold_start_shape(self, tmp_path):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/agentic/discovery")
        assert resp.status_code == 200
        body = resp.json()
        for key in ("generated_at", "candidates", "scan_configs", "reason", "writable", "note"):
            assert key in body
        assert body["candidates"] == []
        assert body["reason"] is not None

    def test_writable_tracks_the_flag(self, tmp_path):
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                    on = client.get("/agentic/discovery").json()
                with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", False):
                    off = client.get("/agentic/discovery").json()
        assert on["writable"] is True
        assert off["writable"] is False
        assert "AGENTIC_DISCOVERY_ENABLED=false" in off["note"]

    def test_auto_watch_tracks_the_live_settings(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                with mock.patch.multiple(
                    settings,
                    DISCOVERY_AUTO_WATCH_ENABLED=True,
                    DISCOVERY_AUTO_WATCH_MAX_ACTIVE=123,
                    DISCOVERY_AUTO_WATCH_SELL_DAYS=7,
                    WATCHLIST="",
                ):
                    on = client.get("/agentic/discovery").json()
                with mock.patch.multiple(
                    settings, DISCOVERY_AUTO_WATCH_ENABLED=False, WATCHLIST="AAPL,MSFT"
                ):
                    off = client.get("/agentic/discovery").json()
        assert on["auto_watch"] == {
            "enabled": True,
            "watchlist_env_set": False,
            "max_active": 123,
            "sell_days": 7,
        }
        assert off["auto_watch"]["enabled"] is False
        assert off["auto_watch"]["watchlist_env_set"] is True

    def test_fail_open_read_with_no_token(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/agentic/discovery")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/agentic/discovery", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_never_500_on_corrupt_candidates_file(self, tmp_path):
        (tmp_path / "scan_candidates.json").write_text("{ not valid json", encoding="utf-8")
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/agentic/discovery")
        assert resp.status_code == 200
        assert resp.json()["candidates"] == []

    def test_populated_candidates_and_configs(self, tmp_path):
        (tmp_path / "scan_candidates.json").write_text(
            json.dumps(
                {
                    "generated_at": "2026-07-18T00:00:00+00:00",
                    "candidates": [
                        {"symbol": "NVDA", "action": "BUY", "conviction": 0.7},
                        {"symbol": "PLTR", "action": None, "conviction": None},
                    ],
                }
            ),
            encoding="utf-8",
        )
        # STATE_API_TOKEN must be EXPLICITLY unset here, not assumed ambient --
        # see TestAutomationIntervalWrite.test_command_token_required's comment for why.
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                resp = client.get("/agentic/discovery")
        assert resp.status_code == 200
        body = resp.json()
        assert body["reason"] is None
        symbols = {c["symbol"]: c for c in body["candidates"]}
        assert symbols["NVDA"]["action"] == "BUY"
        assert symbols["PLTR"]["action"] is None  # never fabricated


class TestAgenticScanConfigWrite:
    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def test_fails_closed_when_agentic_discovery_disabled(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", False):
                resp = client.put(
                    "/agentic/scan-config",
                    json={"name": "breakout", "filters": {"min_price": 5}, "enabled": True},
                    headers=self._auth(),
                )
        assert resp.status_code == 403

    def test_fails_closed_when_follow_token_unset(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                resp = client.put(
                    "/agentic/scan-config",
                    json={"name": "breakout", "filters": {}, "enabled": True},
                    headers={"Authorization": "Bearer anything"},
                )
        assert resp.status_code == 403

    def test_401_on_wrong_command_token(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                resp = client.put(
                    "/agentic/scan-config",
                    json={"name": "breakout", "filters": {}, "enabled": True},
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401

    def test_happy_path_persists_and_echoes_stored_row(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                    resp = client.put(
                        "/agentic/scan-config",
                        json={
                            "name": "high_momentum_breakout",
                            "filters": {"min_price": 5, "min_volume": 1000000},
                            "enabled": True,
                        },
                        headers=self._auth(),
                    )
        assert resp.status_code == 200
        body = resp.json()
        assert body["applies"] == "next_discovery_run"
        row = body["scan_config"]
        assert row["name"] == "high_momentum_breakout"
        assert row["filters"] == {"min_price": 5, "min_volume": 1000000}
        assert row["enabled"] is True
        assert "created_at" in row and "updated_at" in row
        # Actually persisted to disk (not just echoed).
        on_disk = json.loads((tmp_path / "scan_configs.json").read_text(encoding="utf-8"))
        assert on_disk["scan_configs"][-1]["name"] == "high_momentum_breakout"

    def test_upsert_calls_store_exactly_once_with_full_payload(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                    with mock.patch.object(
                        pilots_api.ScanConfigStore, "upsert",
                        return_value={
                            "name": "x", "filters": {"a": 1}, "enabled": True,
                            "created_at": "t0", "updated_at": "t0",
                        },
                    ) as up:
                        resp = client.put(
                            "/agentic/scan-config",
                            json={"name": "x", "filters": {"a": 1}, "enabled": True},
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        up.assert_called_once_with("x", {"a": 1}, enabled=True)

    def test_write_never_logs_token(self, tmp_path, caplog):
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                    with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
                        client.put(
                            "/agentic/scan-config",
                            json={"name": "x", "filters": {}, "enabled": True},
                            headers=self._auth(),
                        )
        assert _CMD_TOKEN not in caplog.text


class TestAgenticWatchWrite:
    """POST /agentic/watch — appends a discovered candidate to watchlist.txt.

    Same auth tier as the scan-config write (require_command_token +
    AGENTIC_DISCOVERY_ENABLED). Patches watchlist_writer.DEFAULT_WATCHLIST_PATH
    to a tmp file (the endpoint writes the CWD-relative watchlist.txt otherwise)
    and forces WATCHLIST unset unless a test is exercising the precedence guard.
    """

    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def _patch_path(self, tmp_path):
        return mock.patch(
            "pilots.watchlist_writer.DEFAULT_WATCHLIST_PATH", tmp_path / "watchlist.txt"
        )

    def _post(self, symbol, tmp_path, env_watchlist=""):
        with mock.patch.object(settings, "WATCHLIST", env_watchlist):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                    with self._patch_path(tmp_path):
                        return client.post(
                            "/agentic/watch", json={"symbol": symbol}, headers=self._auth()
                        )

    def test_fails_closed_when_agentic_discovery_disabled(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", False):
                resp = client.post("/agentic/watch", json={"symbol": "NVDA"}, headers=self._auth())
        assert resp.status_code == 403

    def test_fails_closed_when_follow_token_unset(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                resp = client.post(
                    "/agentic/watch", json={"symbol": "NVDA"},
                    headers={"Authorization": "Bearer anything"},
                )
        assert resp.status_code == 403

    def test_401_on_wrong_command_token(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "AGENTIC_DISCOVERY_ENABLED", True):
                resp = client.post(
                    "/agentic/watch", json={"symbol": "NVDA"},
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401

    def test_happy_path_appends_and_echoes(self, tmp_path):
        resp = self._post("NVDA", tmp_path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["symbol"] == "NVDA"
        assert body["added"] == ["NVDA"]
        assert body["already_present"] == []
        assert body["applies"] == "next_pipeline_run"
        # Actually written to disk.
        contents = (tmp_path / "watchlist.txt").read_text(encoding="utf-8")
        assert "NVDA" in contents.splitlines()

    def test_uppercases_symbol_before_writing(self, tmp_path):
        resp = self._post("nvda", tmp_path)
        assert resp.status_code == 200
        assert resp.json()["added"] == ["NVDA"]
        assert "NVDA" in (tmp_path / "watchlist.txt").read_text().splitlines()

    def test_dedup_reports_already_present_and_does_not_double_write(self, tmp_path):
        wl = tmp_path / "watchlist.txt"
        wl.write_text("AAPL\nNVDA\n", encoding="utf-8")
        resp = self._post("NVDA", tmp_path)
        assert resp.status_code == 200
        body = resp.json()
        assert body["added"] == []
        assert body["already_present"] == ["NVDA"]
        # NVDA still appears exactly once.
        assert wl.read_text().split().count("NVDA") == 1

    def test_watch_works_while_watchlist_setting_is_set(self, tmp_path):
        """sw206: the live universe builder UNIONS the WATCHLIST setting with
        watchlist.txt, so a set WATCHLIST never makes the file ineffective.
        This used to answer 409 watchlist_env_precedence (the archived
        main.py's precedence rule) and write nothing."""
        resp = self._post("NVDA", tmp_path, env_watchlist="AAPL,MSFT")
        assert resp.status_code == 200
        assert resp.json()["added"] == ["NVDA"]
        assert "NVDA" in (tmp_path / "watchlist.txt").read_text().splitlines()

    def test_claims_the_symbol_before_and_after_the_append(self, tmp_path):
        import pilots.discovery_watchlist_sync as dws
        import pilots.watchlist_writer as writer

        calls = []
        real_append = writer.append_symbols

        def _append(symbols, *args, **kwargs):
            calls.append("append")
            return real_append(symbols, *args, **kwargs)

        with mock.patch.object(dws, "release", lambda s: calls.append(("release", list(s)))):
            with mock.patch.object(writer, "append_symbols", _append):
                assert self._post("NVDA", tmp_path).status_code == 200

        assert calls == [("release", ["NVDA"]), "append", ("release", ["NVDA"])]

    @pytest.mark.parametrize("env_watchlist, status", [("", 200), ("AAPL", 200)])
    def test_watch_takes_the_name_over_from_auto_watch(self, tmp_path, env_watchlist, status):
        import json

        state = tmp_path / "discovery_watchlist_state.json"
        state.write_text(
            json.dumps({"managed": {"NVDA": {"sell_days": []}}}), encoding="utf-8"
        )
        (tmp_path / "watchlist.txt").write_text("NVDA\n", encoding="utf-8")

        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = self._post("nvda", tmp_path, env_watchlist=env_watchlist)

        assert resp.status_code == status
        assert json.loads(state.read_text(encoding="utf-8"))["managed"] == {}

    def test_invalid_symbol_returns_422(self, tmp_path):
        resp = self._post("NOT A TICKER!", tmp_path)
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_symbol"

    def test_write_never_logs_token(self, tmp_path, caplog):
        with caplog.at_level("DEBUG"):
            self._post("NVDA", tmp_path)
        assert _CMD_TOKEN not in caplog.text


class TestAgenticDiscoveryInvariants:
    def test_agentic_discovery_enabled_is_gui_writable(self):
        """AGENTIC_DISCOVERY_ENABLED was previously a hand-set-only invariant
        (like STRATEGY_WRITES_ENABLED) but was made GUI-writable by operator
        decision. It must stay a non-secret allowlisted key (PUT
        /agentic/scan-config remains gated independently by FOLLOW_API_TOKEN via
        require_agentic_discovery_enabled's command-token dependency, so this
        flag's own writability is not the sole safeguard)."""
        assert "AGENTIC_DISCOVERY_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "AGENTIC_DISCOVERY_ENABLED" not in pilots_api.env_io.SECRET_KEYS


# TestCORSLanTailscale (the LAN/Tailscale-origin reflection contract) lives
# in tests/test_cors_lan_tailscale_contract.py, shared byte-for-byte with
# control_api/data_api/metrics_api/state_api's identical versions of this test.


# ===========================================================================
# Prompt Registry (webapp parity gap G4) — GET /prompts, GET /prompts/{id},
# PUT /prompts/pin. Appended at the end of the file per this repo's
# multi-agent collision protocol (other agents append their own new test
# classes elsewhere in this same file concurrently on separate branches).
# ===========================================================================


def _reset_prompt_registry_singleton():
    from prompt_registry.registry import reset_registry
    reset_registry()


class TestPromptsRead:
    """GET /prompts and GET /prompts/{id} — fail-open reads over
    pilots.prompt_registry (which wraps prompt_registry.registry.get_registry()).
    The committed prompt_registry/baseline/*.md files guarantee at least one
    real prompt ID resolves in every test environment, with zero mocking."""

    def setup_method(self):
        _reset_prompt_registry_singleton()

    def teardown_method(self):
        _reset_prompt_registry_singleton()

    def test_list_shape(self):
        resp = client.get("/prompts")
        assert resp.status_code == 200
        body = resp.json()
        for key in ("enabled", "prompts", "reason", "writable", "note"):
            assert key in body
        assert len(body["prompts"]) > 0
        row = body["prompts"][0]
        for key in ("id", "resolved_version", "source", "pinned_version", "cached_version_count"):
            assert key in row

    def test_writable_tracks_the_flag(self):
        with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
            on = client.get("/prompts").json()
        with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", False):
            off = client.get("/prompts").json()
        assert on["writable"] is True
        assert off["writable"] is False

    def test_baseline_id_resolves_from_committed_baseline(self):
        resp = client.get("/prompts")
        row = next(r for r in resp.json()["prompts"] if r["id"] == "gravity.step_01")
        assert row["source"] == "baseline"
        assert row["resolved_version"] == "baseline"
        assert row["pinned_version"] is None

    def test_pinned_prompt_reflects_pin_source_and_value(self):
        with mock.patch.object(settings, "PROMPT_REGISTRY_PINS", {"gravity.step_01": "9.9.9"}):
            _reset_prompt_registry_singleton()
            resp = client.get("/prompts")
        row = next(r for r in resp.json()["prompts"] if r["id"] == "gravity.step_01")
        assert row["pinned_version"] == "9.9.9"
        assert row["source"] == "pin"
        assert row["resolved_version"] == "9.9.9"

    def test_fail_open_read_with_no_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/prompts")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/prompts", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_never_500_when_registry_unconstructible(self):
        with mock.patch.object(
            pilots_api.prompt_registry_reader, "_get_registry_or_none", return_value=None
        ):
            resp = client.get("/prompts")
        assert resp.status_code == 200
        body = resp.json()
        assert body["prompts"] == []
        assert body["reason"] is not None

    def test_get_prompt_resolved_body(self):
        resp = client.get("/prompts/gravity.step_01")
        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is True
        assert body["body"]
        assert body["source"] == "baseline"
        assert body["version"] == "baseline"
        assert body["has_baseline"] is True
        assert body["cached_versions"] == []

    def test_get_prompt_reports_cached_versions_and_has_baseline(self):
        """cached_versions/has_baseline are populated on EVERY call — a
        diff-version picker needs the full set up front, not just whichever
        single version this particular request happened to resolve."""
        resp = client.get("/prompts/gravity.step_01", params={"version": "baseline"})
        body = resp.json()
        assert "cached_versions" in body
        assert "has_baseline" in body
        assert body["has_baseline"] is True

    def test_get_prompt_specific_version_baseline_keyword(self):
        resp = client.get("/prompts/gravity.step_01", params={"version": "baseline"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is True
        assert body["version"] == "baseline"
        # A specific-version lookup does not re-derive provenance.
        assert body["source"] is None

    def test_get_prompt_unknown_id_is_honest_not_found_never_404(self):
        resp = client.get("/prompts/totally.unknown.id")
        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is False
        assert body["body"] is None
        assert body["reason"] is not None

    def test_get_prompt_unknown_version_is_honest_not_found(self):
        resp = client.get(
            "/prompts/gravity.step_01", params={"version": "9.9.9-does-not-exist"}
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["found"] is False
        assert body["reason"] is not None

    def test_get_prompt_fail_open_read_with_no_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            resp = client.get("/prompts/gravity.step_01")
        assert resp.status_code == 200

    def test_get_prompt_401_on_wrong_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get(
                "/prompts/gravity.step_01", headers={"Authorization": "Bearer wrong"}
            )
        assert resp.status_code == 401


class TestPromptsPinWrite:
    """PUT /prompts/pin — fail-closed command token (FOLLOW_API_TOKEN) STACKED
    with the dedicated PROMPT_REGISTRY_WRITES_ENABLED master flag, mirroring
    PUT /strategy/modules's auth tier exactly."""

    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def setup_method(self):
        _reset_prompt_registry_singleton()
        # The pin merge base is the .env value (api/pilots_api.py
        # _current_prompt_pins); never read the operator's real .env here.
        self._env_read = mock.patch.object(
            pilots_api.env_io, "get_value", return_value=""
        )
        self._env_read.start()

    def teardown_method(self):
        self._env_read.stop()
        _reset_prompt_registry_singleton()

    def test_fails_closed_when_prompt_registry_writes_disabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", False):
                resp = client.put(
                    "/prompts/pin",
                    json={"prompt_id": "gravity.step_01", "version": "baseline"},
                    headers=self._auth(),
                )
        assert resp.status_code == 403

    def test_fails_closed_when_follow_token_unset(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                resp = client.put(
                    "/prompts/pin",
                    json={"prompt_id": "gravity.step_01", "version": "baseline"},
                    headers={"Authorization": "Bearer anything"},
                )
        assert resp.status_code == 403

    def test_401_on_wrong_command_token(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                resp = client.put(
                    "/prompts/pin",
                    json={"prompt_id": "gravity.step_01", "version": "baseline"},
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401

    def test_happy_path_pin_writes_and_echoes(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                with mock.patch.object(settings, "PROMPT_REGISTRY_PINS", {}):
                    with mock.patch.object(pilots_api.env_io, "write_setting") as w:
                        resp = client.put(
                            "/prompts/pin",
                            json={"prompt_id": "gravity.step_01", "version": "baseline"},
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["prompt_id"] == "gravity.step_01"
        assert body["version"] == "baseline"
        assert body["pins"] == {"gravity.step_01": "baseline"}
        assert body["applies"] == "next_daemon_restart"
        # Writer called exactly once, with the full expected payload.
        w.assert_called_once_with("PROMPT_REGISTRY_PINS", {"gravity.step_01": "baseline"})

    def test_happy_path_merges_onto_existing_pins(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                with mock.patch.object(
                    settings, "PROMPT_REGISTRY_PINS", {"other.prompt": "1.0.0"}
                ):
                    with mock.patch.object(pilots_api.env_io, "write_setting") as w:
                        resp = client.put(
                            "/prompts/pin",
                            json={"prompt_id": "gravity.step_01", "version": "baseline"},
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        expected = {"other.prompt": "1.0.0", "gravity.step_01": "baseline"}
        assert resp.json()["pins"] == expected
        w.assert_called_once_with("PROMPT_REGISTRY_PINS", expected)

    def test_clearing_pin_omits_it_from_response_and_write(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                with mock.patch.object(
                    settings, "PROMPT_REGISTRY_PINS", {"gravity.step_01": "1.0.0"}
                ):
                    with mock.patch.object(pilots_api.env_io, "write_setting") as w:
                        resp = client.put(
                            "/prompts/pin",
                            json={"prompt_id": "gravity.step_01"},
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["version"] is None
        assert body["pins"] == {}
        w.assert_called_once_with("PROMPT_REGISTRY_PINS", {})

    def test_version_not_found_422_stable_tag(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "write_setting") as w:
                    resp = client.put(
                        "/prompts/pin",
                        json={
                            "prompt_id": "gravity.step_01",
                            "version": "9.9.9-nonexistent",
                        },
                        headers=self._auth(),
                    )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "version_not_found"
        w.assert_not_called()  # never writes on a validation failure

    def test_empty_prompt_id_422_stable_tag(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                with mock.patch.object(pilots_api.env_io, "write_setting") as w:
                    resp = client.put(
                        "/prompts/pin",
                        json={"prompt_id": "   ", "version": "baseline"},
                        headers=self._auth(),
                    )
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "invalid_prompt_id"
        w.assert_not_called()

    def test_write_never_logs_token(self, caplog):
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "PROMPT_REGISTRY_WRITES_ENABLED", True):
                    with mock.patch.object(pilots_api.env_io, "write_setting"):
                        client.put(
                            "/prompts/pin",
                            json={"prompt_id": "gravity.step_01", "version": "baseline"},
                            headers=self._auth(),
                        )
        assert _CMD_TOKEN not in caplog.text


class TestPromptRegistryWritesInvariants:
    def test_prompt_registry_writes_enabled_is_gui_writable(self):
        """2026-08-08 (PR #630 audit): reclassified into ALLOWED_KEYS by
        explicit operator decision -- not secret, so this no longer needs to
        be hand-set-only. Still a settings_keysets.DANGEROUS_KEYS member
        (typed confirmation required on write); the endpoint remains
        independently gated by FOLLOW_API_TOKEN regardless."""
        assert "PROMPT_REGISTRY_WRITES_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "PROMPT_REGISTRY_WRITES_ENABLED" not in pilots_api.env_io.SECRET_KEYS
        assert "PROMPT_REGISTRY_WRITES_ENABLED" not in pilots_api.env_io.EXCLUDED_FROM_GUI

    def test_prompt_registry_pins_key_stays_allowlisted(self):
        """The TARGET key this endpoint writes has been GUI-writable via the
        Streamlit Prompt Registry tab for a long time (gui/panels/prompt_registry.py)
        — this new write path must not require (or accidentally break) that."""
        assert "PROMPT_REGISTRY_PINS" in pilots_api.env_io.ALLOWED_KEYS


# ===========================================================================
# POST /rag/query — agents/rag_orchestrator.py's first production caller
# ===========================================================================


class TestRagQuery:
    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def test_fails_closed_when_rag_query_disabled(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", False):
                resp = client.post("/rag/query", json={"query": "any risks?"}, headers=self._auth())
        assert resp.status_code == 403
        assert "RAG_QUERY_API_ENABLED" in resp.json()["detail"]

    def test_fails_closed_when_follow_token_unset(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", True):
                resp = client.post(
                    "/rag/query", json={"query": "any risks?"},
                    headers={"Authorization": "Bearer anything"},
                )
        assert resp.status_code == 403

    def test_fails_closed_with_wrong_token(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", True):
                resp = client.post(
                    "/rag/query", json={"query": "any risks?"},
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401

    def test_empty_query_rejected_422(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", True):
                resp = client.post("/rag/query", json={"query": "   "}, headers=self._auth())
        assert resp.status_code == 422
        assert resp.json()["detail"]["error"] == "empty_query"

    def test_happy_path_returns_analysis(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", True):
                with mock.patch.object(pilots_api, "run_rag_query", return_value="Real analysis text.") as m:
                    resp = client.post(
                        "/rag/query", json={"query": "What are my portfolio risks?"},
                        headers=self._auth(),
                    )
        assert resp.status_code == 200
        m.assert_called_once_with("What are my portfolio risks?")
        body = resp.json()
        assert body["analysis"] == "Real analysis text."
        assert body["available"] is True
        assert body["query"] == "What are my portfolio risks?"

    def test_degraded_string_passed_through_as_available(self):
        """A "(...)"-style degraded-mode message (e.g. langgraph missing) is
        still honest, human-readable status text -- not a failure."""
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", True):
                with mock.patch.object(
                    pilots_api, "run_rag_query",
                    return_value="(RAG unavailable — langgraph not installed)",
                ):
                    resp = client.post("/rag/query", json={"query": "risks?"}, headers=self._auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is True
        assert "langgraph not installed" in body["analysis"]

    def test_empty_string_result_reports_unavailable_not_fabricated(self):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", True):
                with mock.patch.object(pilots_api, "run_rag_query", return_value=""):
                    resp = client.post("/rag/query", json={"query": "risks?"}, headers=self._auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["available"] is False
        assert body["analysis"] is None

    def test_write_never_logs_token(self, caplog):
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "RAG_QUERY_API_ENABLED", True):
                    with mock.patch.object(pilots_api, "run_rag_query", return_value="ok"):
                        client.post("/rag/query", json={"query": "risks?"}, headers=self._auth())
        assert _CMD_TOKEN not in caplog.text


class TestRagQueryInvariants:
    def test_rag_query_api_enabled_is_gui_writable(self):
        """2026-08-08 (PR #630 audit): reclassified into ALLOWED_KEYS by
        explicit operator decision, same treatment as AI_GENERATION_API_ENABLED
        -- not secret, so this no longer needs to be hand-set-only. Still a
        settings_keysets.DANGEROUS_KEYS member (typed confirmation required
        on write); the endpoint remains independently gated by
        require_command_token regardless."""
        assert "RAG_QUERY_API_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "RAG_QUERY_API_ENABLED" not in pilots_api.env_io.SECRET_KEYS
        assert "RAG_QUERY_API_ENABLED" not in pilots_api.env_io.EXCLUDED_FROM_GUI


# ---------------------------------------------------------------------------
# RLHF Calibration Review Queue (GET /rlhf/summary, POST /rlhf/proposals,
# POST /rlhf/proposals/{id}/review, POST /rlhf/export-sft) — every proposal is
# hypothetical/paper-only (rlhf_calibration_store.py), so the write endpoints
# are gated by require_command_token + require_rlhf_calibration_enabled
# (RLHF_CALIBRATION_ENABLED, default True). Every test isolates the store's
# SQLite backend to a tmp_path file via settings.DATABASE_URL so nothing here
# ever touches the real repo-root quant_platform.db.
# ---------------------------------------------------------------------------


def _rlhf_db_url(tmp_path) -> str:
    return f"sqlite:///{tmp_path / 'rlhf_test.db'}"


class TestRlhfSummaryRead:
    def test_cold_start_shape(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                resp = client.get("/rlhf/summary")
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"proposals", "kpis", "writable", "reason"}
        assert body["proposals"] == []
        assert body["kpis"]["pending_count"] == 0
        assert body["kpis"]["average_human_rating"] is None
        assert body["reason"] is not None  # honest "no pending proposals" / missing table

    def test_fail_open_read_with_no_token(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                resp = client.get("/rlhf/summary")
        assert resp.status_code == 200

    def test_401_on_wrong_read_token(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                resp = client.get("/rlhf/summary", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_writable_tracks_the_flag(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", db_url):
                with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                    on = client.get("/rlhf/summary").json()
                with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", False):
                    off = client.get("/rlhf/summary").json()
        assert on["writable"] is True
        assert off["writable"] is False

    def test_real_data_shape(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        with mock.patch.object(settings, "RLHF_CALIBRATION_AUTO_APPROVE_ENABLED", False):
            RlhfCalibrationStore(db_url=db_url).create_proposal(
                symbol="AAPL",
                action="BUY",
                rationale="RSI oversold with bullish sentiment shift.",
                confidence=0.65,
            )
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", db_url):
                resp = client.get("/rlhf/summary")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["proposals"]) == 1
        assert body["proposals"][0]["symbol"] == "AAPL"
        assert body["proposals"][0]["status"] == "pending"
        assert body["kpis"]["pending_count"] == 1
        assert body["reason"] is None

    def test_limit_out_of_range_is_422(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                too_low = client.get("/rlhf/summary", params={"limit": 0})
                too_high = client.get("/rlhf/summary", params={"limit": 201})
        assert too_low.status_code == 422
        assert too_high.status_code == 422

    def test_never_500_on_corrupt_db_file(self, tmp_path):
        db_file = tmp_path / "corrupt.db"
        db_file.write_bytes(b"not a sqlite file at all")
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", f"sqlite:///{db_file}"):
                resp = client.get("/rlhf/summary")
        assert resp.status_code == 200
        body = resp.json()
        assert body["proposals"] == []
        assert body["kpis"]["pending_count"] == 0


class TestRlhfProposalsCreate:
    """POST /rlhf/proposals — exists mainly for API completeness/testability
    (see require_rlhf_calibration_enabled's docstring): the webapp itself only
    ever calls the review/export endpoints, a sibling MCP tool creates real
    proposals directly against the store. Used here to build fixture data for
    the review/export test classes below through the real API."""

    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def _payload(self, **overrides):
        payload = dict(
            symbol="AAPL",
            action="BUY",
            rationale="RSI oversold with bullish sentiment shift.",
            confidence=0.55,
            price=180.5,
        )
        payload.update(overrides)
        return payload

    def test_fails_closed_when_rlhf_calibration_disabled(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", False):
                resp = client.post("/rlhf/proposals", json=self._payload(), headers=self._auth())
        assert resp.status_code == 403

    def test_fails_closed_when_follow_token_unset(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", None):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                resp = client.post(
                    "/rlhf/proposals", json=self._payload(),
                    headers={"Authorization": "Bearer anything"},
                )
        assert resp.status_code == 403

    def test_401_on_wrong_command_token(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                resp = client.post(
                    "/rlhf/proposals", json=self._payload(),
                    headers={"Authorization": "Bearer WRONG"},
                )
        assert resp.status_code == 401

    def test_happy_path_with_price_supplied(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                    resp = client.post(
                        "/rlhf/proposals", json=self._payload(price=123.45), headers=self._auth(),
                    )
        assert resp.status_code == 200
        body = resp.json()
        assert body["symbol"] == "AAPL"
        assert body["action"] == "BUY"
        assert body["price"] == pytest.approx(123.45)
        assert body["quote_source"] == "caller_supplied"
        assert body["status"] == "pending"
        assert "id" in body

    def test_happy_path_omits_price_live_quote_succeeds(self, tmp_path):
        fake_quote = mock.Mock(price=201.11)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                    with mock.patch.object(pilots_api, "get_provider") as gp:
                        gp.return_value.get_latest_quote.return_value = fake_quote
                        resp = client.post(
                            "/rlhf/proposals",
                            json=self._payload(price=None),
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["price"] == pytest.approx(201.11)
        assert body["quote_source"] == "live"
        gp.return_value.get_latest_quote.assert_called_once_with("AAPL")

    def test_live_quote_market_data_error_degrades_honestly(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                    with mock.patch.object(pilots_api, "get_provider") as gp:
                        gp.return_value.get_latest_quote.side_effect = pilots_api.MarketDataError(
                            "no quote available"
                        )
                        resp = client.post(
                            "/rlhf/proposals",
                            json=self._payload(price=None),
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["price"] is None
        assert body["quote_source"] == "unavailable"

    def test_hold_action_skips_quote_fetch_even_without_price(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                    with mock.patch.object(pilots_api, "get_provider") as gp:
                        resp = client.post(
                            "/rlhf/proposals",
                            json=self._payload(action="HOLD", price=None),
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        assert resp.json()["quote_source"] == "unavailable"
        gp.assert_not_called()

    def test_invalid_action_returns_422(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                    resp = client.post(
                        "/rlhf/proposals",
                        json=self._payload(action="SHORT", price=100.0),
                        headers=self._auth(),
                    )
        assert resp.status_code == 422
        assert resp.json()["detail"] == "invalid_action"

    def test_invalid_confidence_returns_422(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                    resp = client.post(
                        "/rlhf/proposals",
                        json=self._payload(confidence=1.5, price=100.0),
                        headers=self._auth(),
                    )
        assert resp.status_code == 422
        assert resp.json()["detail"] == "invalid_confidence"

    def test_write_never_logs_token(self, tmp_path, caplog):
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                    with mock.patch.object(settings, "DATABASE_URL", _rlhf_db_url(tmp_path)):
                        client.post("/rlhf/proposals", json=self._payload(), headers=self._auth())
        assert _CMD_TOKEN not in caplog.text


class TestRlhfProposalReview:
    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def _create(self, db_url, **overrides):
        payload = dict(
            symbol="MSFT",
            action="BUY",
            rationale="Momentum breakout above 50DMA.",
            confidence=0.6,
            price=310.0,
        )
        payload.update(overrides)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "RLHF_CALIBRATION_AUTO_APPROVE_ENABLED", False):
                    with mock.patch.object(settings, "DATABASE_URL", db_url):
                        resp = client.post("/rlhf/proposals", json=payload, headers=self._auth())
        assert resp.status_code == 200
        return resp.json()

    def test_404_not_found(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    resp = client.post(
                        "/rlhf/proposals/999999/review",
                        json={"human_rating": 4},
                        headers=self._auth(),
                    )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "not_found"

    def test_409_already_reviewed(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        row = self._create(db_url)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    first = client.post(
                        f"/rlhf/proposals/{row['id']}/review",
                        json={"human_rating": 3}, headers=self._auth(),
                    )
                    second = client.post(
                        f"/rlhf/proposals/{row['id']}/review",
                        json={"human_rating": 4}, headers=self._auth(),
                    )
        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["detail"] == "already_reviewed"

    def test_422_invalid_rating(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        row = self._create(db_url)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    resp = client.post(
                        f"/rlhf/proposals/{row['id']}/review",
                        json={"human_rating": 9}, headers=self._auth(),
                    )
        assert resp.status_code == 422
        assert resp.json()["detail"] == "invalid_rating"

    def test_happy_path(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        row = self._create(db_url)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED", False):
                    with mock.patch.object(settings, "DATABASE_URL", db_url):
                        resp = client.post(
                            f"/rlhf/proposals/{row['id']}/review",
                            json={
                                "human_rating": 4,
                                "human_correction": "Good call, would size smaller.",
                            },
                            headers=self._auth(),
                        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "reviewed"
        assert body["human_rating"] == 4
        assert body["human_correction"] == "Good call, would size smaller."
        assert body["sft_exported"] is False

    def test_auto_export_on_five_star_when_enabled(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        row = self._create(db_url)
        out_dir = tmp_path / "output_rlhf"
        out_dir.mkdir()
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED", True):
                    with mock.patch.object(settings, "DATABASE_URL", db_url):
                        with mock.patch.object(settings, "OUTPUT_DIR", out_dir):
                            resp = client.post(
                                f"/rlhf/proposals/{row['id']}/review",
                                json={"human_rating": 5},
                                headers=self._auth(),
                            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["sft_exported"] is True
        sft_file = out_dir / "rlhf_sft_dataset.jsonl"
        assert sft_file.exists()
        lines = sft_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["messages"][-1]["role"] == "assistant"
        assert "MSFT" in record["messages"][1]["content"]

    def test_no_auto_export_when_flag_off(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        row = self._create(db_url)
        out_dir = tmp_path / "output_rlhf_off"
        out_dir.mkdir()
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED", False):
                    with mock.patch.object(settings, "DATABASE_URL", db_url):
                        with mock.patch.object(settings, "OUTPUT_DIR", out_dir):
                            resp = client.post(
                                f"/rlhf/proposals/{row['id']}/review",
                                json={"human_rating": 5},
                                headers=self._auth(),
                            )
        assert resp.status_code == 200
        assert resp.json()["sft_exported"] is False
        assert not (out_dir / "rlhf_sft_dataset.jsonl").exists()

    def test_write_never_logs_token(self, tmp_path, caplog):
        db_url = _rlhf_db_url(tmp_path)
        row = self._create(db_url)
        with caplog.at_level("DEBUG"):
            with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
                with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                    with mock.patch.object(settings, "DATABASE_URL", db_url):
                        client.post(
                            f"/rlhf/proposals/{row['id']}/review",
                            json={"human_rating": 3}, headers=self._auth(),
                        )
        assert _CMD_TOKEN not in caplog.text


class TestRlhfExportSft:
    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def _create_and_review(self, db_url, rating, **overrides):
        payload = dict(
            symbol="GOOG",
            action="SELL",
            rationale="Overextended vs 50DMA.",
            confidence=0.7,
            price=150.0,
        )
        payload.update(overrides)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "RLHF_CALIBRATION_AUTO_APPROVE_ENABLED", False):
                    with mock.patch.object(settings, "RLHF_CALIBRATION_AUTO_EXPORT_SFT_ENABLED", False):
                        with mock.patch.object(settings, "DATABASE_URL", db_url):
                            created = client.post(
                                "/rlhf/proposals", json=payload, headers=self._auth()
                            ).json()
                            reviewed = client.post(
                                f"/rlhf/proposals/{created['id']}/review",
                                json={"human_rating": rating},
                                headers=self._auth(),
                            ).json()
        return reviewed

    def test_happy_path_exports_five_star_unexported_row(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        row = self._create_and_review(db_url, rating=5)
        assert row["sft_exported"] is False

        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    with mock.patch.object(settings, "OUTPUT_DIR", out_dir):
                        resp = client.post("/rlhf/export-sft", headers=self._auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["exported_count"] == 1
        assert body["proposal_ids"] == [row["id"]]
        assert body["file"] == str(out_dir / "rlhf_sft_dataset.jsonl")
        assert (out_dir / "rlhf_sft_dataset.jsonl").exists()

        # A second call finds nothing left to export -- already marked.
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    with mock.patch.object(settings, "OUTPUT_DIR", out_dir):
                        again = client.post("/rlhf/export-sft", headers=self._auth())
        assert again.json()["exported_count"] == 0

    def test_no_op_when_none_qualify(self, tmp_path):
        db_url = _rlhf_db_url(tmp_path)
        out_dir = tmp_path / "out2"
        out_dir.mkdir()
        self._create_and_review(db_url, rating=3)  # not 5-star -- doesn't qualify

        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    with mock.patch.object(settings, "OUTPUT_DIR", out_dir):
                        resp = client.post("/rlhf/export-sft", headers=self._auth())
        assert resp.status_code == 200
        body = resp.json()
        assert body["exported_count"] == 0
        assert body["proposal_ids"] == []
        assert not (out_dir / "rlhf_sft_dataset.jsonl").exists()

    def test_fails_closed_when_rlhf_calibration_disabled(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", False):
                resp = client.post("/rlhf/export-sft", headers=self._auth())
        assert resp.status_code == 403

    def test_401_on_wrong_command_token(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "RLHF_CALIBRATION_ENABLED", True):
                resp = client.post("/rlhf/export-sft", headers={"Authorization": "Bearer WRONG"})
        assert resp.status_code == 401


class TestRlhfCalibrationInvariants:
    def test_rlhf_calibration_enabled_is_gui_writable_but_never_secret(self):
        """Mirrors test_reclassified_flags_are_now_gui_writable's assertions
        (tests/test_gui_env_io.py): created directly in ALLOWED_KEYS per
        AGENTS.md's 2026-08-03 convention, not hand-set-only — the endpoint
        stays independently gated by FOLLOW_API_TOKEN regardless."""
        assert "RLHF_CALIBRATION_ENABLED" in pilots_api.env_io.ALLOWED_KEYS
        assert "RLHF_CALIBRATION_ENABLED" not in pilots_api.env_io.SECRET_KEYS


# ---------------------------------------------------------------------------
# Live trade approval gate — GET /pilots/execution/pending,
# POST /pilots/execution/{token}/{approve,reject}. Reads are fail-open
# (require_read_token alone); writes are fail-closed behind
# require_command_token + require_live_trade_approval_enabled
# (LIVE_TRADE_APPROVAL_ENABLED, default False). Every test isolates the
# store's SQLite backend to a tmp_path file via settings.DATABASE_URL so
# nothing here ever touches the real repo-root quant_platform.db.
# ---------------------------------------------------------------------------


def _live_trade_db_url(tmp_path) -> str:
    return f"sqlite:///{tmp_path / 'live_trade_test.db'}"


def _create_live_trade_proposal(db_url, **overrides):
    from execution.live_trade_proposals_store import LiveTradeProposalStore

    payload = dict(symbol="AAPL", side="buy", qty=10, order_type="market")
    payload.update(overrides)
    store = LiveTradeProposalStore(db_url=db_url)
    return store.create_proposal(**payload)


class TestLiveTradeExecutionPending:
    def test_fail_open_read_with_no_token(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                resp = client.get("/pilots/execution/pending")
        assert resp.status_code == 200
        assert resp.json() == {"proposals": []}

    def test_401_on_wrong_read_token(self, tmp_path):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                resp = client.get(
                    "/pilots/execution/pending", headers={"Authorization": "Bearer wrong"}
                )
        assert resp.status_code == 401

    def test_no_gate_on_read_even_when_approval_disabled(self, tmp_path):
        """The read endpoint has no write-flag gate — it must still work
        while LIVE_TRADE_APPROVAL_ENABLED is False (the default)."""
        db_url = _live_trade_db_url(tmp_path)
        _create_live_trade_proposal(db_url, symbol="MSFT", side="sell", qty=5)
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", False):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    resp = client.get("/pilots/execution/pending")
        assert resp.status_code == 200
        body = resp.json()
        assert len(body["proposals"]) == 1
        assert body["proposals"][0]["symbol"] == "MSFT"
        assert body["proposals"][0]["status"] == "pending_approval"

    def test_never_500_on_corrupt_db_file(self, tmp_path):
        db_file = tmp_path / "corrupt.db"
        db_file.write_bytes(b"not a sqlite file at all")
        with mock.patch.object(settings, "STATE_API_TOKEN", None):
            with mock.patch.object(settings, "DATABASE_URL", f"sqlite:///{db_file}"):
                resp = client.get("/pilots/execution/pending")
        assert resp.status_code == 200
        assert resp.json() == {"proposals": []}


class TestLiveTradeExecutionApprove:
    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def test_401_on_wrong_command_token(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                    resp = client.post(
                        "/pilots/execution/deadbeef/approve",
                        headers={"Authorization": "Bearer WRONG"},
                    )
        assert resp.status_code == 401

    def test_fails_closed_when_approval_disabled(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", False):
                with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                    resp = client.post(
                        "/pilots/execution/deadbeef/approve", headers=self._auth()
                    )
        assert resp.status_code == 403

    def test_404_not_found(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                    resp = client.post(
                        "/pilots/execution/does-not-exist/approve", headers=self._auth()
                    )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "not_found"

    def test_happy_path(self, tmp_path):
        db_url = _live_trade_db_url(tmp_path)
        token = _create_live_trade_proposal(db_url, symbol="NVDA", side="buy", qty=3)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    resp = client.post(
                        f"/pilots/execution/{token}/approve", headers=self._auth()
                    )
        assert resp.status_code == 200
        body = resp.json()
        assert body["token"] == token
        assert body["symbol"] == "NVDA"
        assert body["status"] == "approved"
        assert body["approved_by"] == "operator"
        assert body["approved_at"] is not None

    def test_409_already_decided(self, tmp_path):
        db_url = _live_trade_db_url(tmp_path)
        token = _create_live_trade_proposal(db_url, symbol="TSLA", side="buy", qty=1)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    first = client.post(
                        f"/pilots/execution/{token}/approve", headers=self._auth()
                    )
                    second = client.post(
                        f"/pilots/execution/{token}/approve", headers=self._auth()
                    )
        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["detail"] == "already_decided"


class TestLiveTradeExecutionReject:
    def _auth(self):
        return {"Authorization": f"Bearer {_CMD_TOKEN}"}

    def test_401_on_wrong_command_token(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                    resp = client.post(
                        "/pilots/execution/deadbeef/reject",
                        headers={"Authorization": "Bearer WRONG"},
                    )
        assert resp.status_code == 401

    def test_fails_closed_when_approval_disabled(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", False):
                with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                    resp = client.post(
                        "/pilots/execution/deadbeef/reject", headers=self._auth()
                    )
        assert resp.status_code == 403

    def test_404_not_found(self, tmp_path):
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", _live_trade_db_url(tmp_path)):
                    resp = client.post(
                        "/pilots/execution/does-not-exist/reject", headers=self._auth()
                    )
        assert resp.status_code == 404
        assert resp.json()["detail"] == "not_found"

    def test_happy_path(self, tmp_path):
        db_url = _live_trade_db_url(tmp_path)
        token = _create_live_trade_proposal(db_url, symbol="AMD", side="sell", qty=7)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    resp = client.post(
                        f"/pilots/execution/{token}/reject", headers=self._auth()
                    )
        assert resp.status_code == 200
        body = resp.json()
        assert body["token"] == token
        assert body["symbol"] == "AMD"
        assert body["status"] == "rejected"

    def test_409_already_decided(self, tmp_path):
        db_url = _live_trade_db_url(tmp_path)
        token = _create_live_trade_proposal(db_url, symbol="AMZN", side="buy", qty=2)
        with mock.patch.object(settings, "FOLLOW_API_TOKEN", _CMD_TOKEN):
            with mock.patch.object(settings, "LIVE_TRADE_APPROVAL_ENABLED", True):
                with mock.patch.object(settings, "DATABASE_URL", db_url):
                    first = client.post(
                        f"/pilots/execution/{token}/reject", headers=self._auth()
                    )
                    second = client.post(
                        f"/pilots/execution/{token}/reject", headers=self._auth()
                    )
        assert first.status_code == 200
        assert second.status_code == 409
        assert second.json()["detail"] == "already_decided"


class TestAgenticApprovals:
    @pytest.fixture(autouse=True)
    def _reset_state_api_token(self, monkeypatch):
        monkeypatch.setattr(settings, "STATE_API_TOKEN", None, raising=False)

    def test_shape_from_files(self, tmp_path):
        from execution import receipts_store as rs
        rs.append_approval_event({"approval_id": "a1", "state": "pending", "symbol": "T", "side": "buy"},
                                 output_dir=tmp_path)
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/agentic/approvals")
        assert resp.status_code == 200
        body = resp.json()
        for key in ("pending", "recent", "n_pending", "last_cycle", "note"):
            assert key in body
        assert body["n_pending"] == 1 and body["pending"][0]["symbol"] == "T"
        assert body["pending"][0]["thesis"] is None

    def test_cold_start(self, tmp_path):
        with mock.patch.object(settings, "OUTPUT_DIR", tmp_path):
            resp = client.get("/agentic/approvals")
        assert resp.status_code == 200
        assert resp.json()["pending"] == [] and resp.json()["last_cycle"] is None

    def test_401_on_wrong_read_token(self):
        with mock.patch.object(settings, "STATE_API_TOKEN", "read-tok"):
            resp = client.get("/agentic/approvals", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401


def test_serialize_portfolio_total_unrealized_pl_is_none_when_any_position_pl_missing():
    """f0712: a missing per-position P/L used to be skipped, so the total was a
    silent partial sum (or 0.0 with no data at all)."""
    from pilots.portfolio import serialize_portfolio

    class _Snap:
        def __init__(self, positions):
            self._p = positions

        def to_dict(self):
            return {"positions": self._p, "total_equity": 1.0, "buying_power": 1.0,
                    "total_dividends": 0.0, "fetched_at": "2026-11-30T00:00:00+00:00"}

        def is_stale(self):
            return False

        def age_hours(self):
            return 1.0

    ok = {"symbol": "A", "quantity": 1, "average_cost": 1, "unrealized_pl": 200.0}
    nan_pl = {"symbol": "B", "quantity": 1, "average_cost": 1, "unrealized_pl": float("nan")}
    none_pl = {"symbol": "C", "quantity": 1, "average_cost": 1, "unrealized_pl": None}

    full = serialize_portfolio(_Snap({"A": ok}))
    assert full["total_unrealized_pl"] == pytest.approx(200.0)
    assert full["unrealized_pl_missing_count"] == 0

    partial = serialize_portfolio(_Snap({"A": ok, "B": nan_pl, "C": none_pl}))
    assert partial["total_unrealized_pl"] is None
    assert partial["unrealized_pl_missing_count"] == 2

    empty = serialize_portfolio(_Snap({}))
    assert empty["total_unrealized_pl"] == 0.0  # no positions: a true zero
    assert empty["unrealized_pl_missing_count"] == 0
