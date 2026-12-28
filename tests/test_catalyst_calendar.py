"""Tests for data/catalyst_calendar.py (agent tool: merged next-N-days catalysts).

Every FMP call is mocked — either the ``fmp_client`` wrapper or, for the
plan-restriction cases, ``requests.get`` under the REAL ``_fmp_get`` so the
402/403 entitlement latch is exercised end to end. No live network.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from data import catalyst_calendar as cc
from data import fmp_client
from settings import settings

# 2026-11-16 15:00 UTC = 10:00 US/Eastern, a Monday.
NOW = datetime(2026, 11, 16, 15, 0, tzinfo=timezone.utc)


def _earnings_rows():
    return [
        {"symbol": "AAPL", "date": "2026-10-30", "epsActual": 1.6, "epsEstimated": 1.5},
        {"symbol": "AAPL", "date": "2026-11-20", "epsActual": None, "epsEstimated": 1.7,
         "revenueEstimated": 1.0e11, "lastUpdated": "2026-11-10"},
        {"symbol": "AAPL", "date": "2027-02-01", "epsActual": None, "epsEstimated": None},
    ]


def _dividend_rows():
    return [
        {"symbol": "AAPL", "date": "2026-11-18", "recordDate": "2026-11-18",
         "paymentDate": "2026-11-27", "declarationDate": "2026-10-30", "dividend": 0.26},
        {"symbol": "AAPL", "date": "2026-08-11", "paymentDate": "2026-08-14", "dividend": 0.26},
    ]


def _econ_rows():
    return [
        {"date": "2026-11-19 13:30:00", "country": "US", "event": "CPI YoY", "impact": "High",
         "estimate": 2.9, "previous": 3.0},
        {"date": "2026-11-19 13:30:00", "country": "US", "event": "Mortgage apps", "impact": "Low"},
        {"date": "2026-11-20 09:00:00", "country": "DE", "event": "German PPI", "impact": "High"},
        {"date": "2026-11-21 15:00:00", "country": "US", "event": "Unlabelled release"},
    ]


@pytest.fixture
def fmp_ok():
    with patch.object(fmp_client, "earnings", return_value=_earnings_rows()) as e, \
         patch.object(fmp_client, "dividends", return_value=_dividend_rows()) as d, \
         patch.object(fmp_client, "economics_calendar", return_value=_econ_rows()) as m:
        yield e, d, m


@pytest.fixture
def real_client(monkeypatch, tmp_path):
    """Drive the REAL _fmp_get with a key set; requests.get is the only mock."""
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
    monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
    monkeypatch.setattr("data.fmp_client._fmp_throttle_state_path_override", tmp_path / "fmp.state")
    fmp_client.reset_fmp_rate_limiter()
    yield
    fmp_client.reset_fmp_rate_limiter()


def _resp(status=200, payload=None, text=""):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.headers = {}
    r.json.return_value = payload
    return r


class TestHappyPath:
    def test_merged_view(self, fmp_ok):
        rep = cc.build_catalyst_calendar(["aapl"], days=10, now=NOW)
        assert rep["window"] == {"from": "2026-11-16", "to": "2026-11-26", "days": 10,
                                 "timezone": "America/New_York"}
        a = rep["symbols"]["AAPL"]
        e = a["earnings"]
        assert e["status"] == "scheduled" and e["date"] == "2026-11-20" and e["days_until"] == 4
        assert e["source"] == "fmp:/earnings" and e["as_of"].startswith("2026-11-16T15:00")
        assert e["vendor_last_updated"] == "2026-11-10"
        # Ex-div in window, payment (11-27) outside it; the August row is history.
        assert [(x["type"], x["date"]) for x in a["dividends"]["events"]] == [("ex_dividend", "2026-11-18")]
        # Only the US High-impact row; Low, foreign and unlabelled rows are excluded.
        assert [x["event"] for x in rep["macro"]["events"]] == ["CPI YoY"]
        assert rep["macro"]["n_without_impact"] == 1
        # The unlabelled US row makes the list possibly incomplete: flagged, and listed.
        assert rep["macro"]["partial"] is True
        assert [u["event"] for u in rep["macro"]["unclassified"]] == ["Unlabelled release"]
        assert a["macro_coverage"] == {"status": "ok", "partial": True, "reason": None}
        types = [(x["date"], x["type"]) for x in a["events"]]
        assert types == [("2026-11-18", "ex_dividend"), ("2026-11-19", "macro"), ("2026-11-20", "earnings")]
        assert all(x["source"].startswith("fmp:/") and x["as_of"] for x in a["events"])

    def test_outside_window_is_reported_not_hidden(self, fmp_ok):
        rep = cc.build_catalyst_calendar(["AAPL"], days=2, now=NOW)
        e = rep["symbols"]["AAPL"]["earnings"]
        assert e["status"] == "outside_window" and e["date"] == "2026-11-20"
        assert all(x["type"] != "earnings" for x in rep["symbols"]["AAPL"]["events"])

    def test_macro_called_once_for_many_symbols(self, fmp_ok):
        _, _, m = fmp_ok
        cc.build_catalyst_calendar(["AAPL", "MSFT", "NVDA"], now=NOW)
        assert m.call_count == 1

    def test_one_wanted_country_is_sent_as_fmps_filter(self, fmp_ok):
        _, _, m = fmp_ok
        cc.build_catalyst_calendar(["AAPL"], now=NOW)
        assert m.call_args.kwargs["country"] == "US"
        cc.build_catalyst_calendar(["AAPL"], now=NOW, macro_countries=None)
        assert m.call_args.kwargs["country"] is None

    def test_all_countries(self, fmp_ok):
        rep = cc.build_catalyst_calendar(["AAPL"], now=NOW, macro_countries=None)
        assert {x["event"] for x in rep["macro"]["events"]} == {"CPI YoY", "German PPI"}


class TestHonesty:
    def test_402_plan_restriction_surfaces_as_out_of_plan(self, real_client):
        restricted = _resp(402, text="Restricted Endpoint: This endpoint is not available under your current subscription")
        with patch("data.fmp_client.requests.get", return_value=restricted):
            rep = cc.build_catalyst_calendar(["AAPL"], now=NOW)
        a = rep["symbols"]["AAPL"]
        for leg in (a["earnings"], a["dividends"], rep["macro"]):
            assert leg["status"] == "unavailable"
            assert leg["reason"] == cc.REASON_OUT_OF_PLAN
            assert leg["as_of"]
        assert a["events"] == []

    def test_403_on_one_leg_only_degrades_that_leg(self, real_client):
        def fake_get(url, params=None, timeout=None):
            if url.endswith("/dividends"):
                return _resp(403)
            if url.endswith("/earnings"):
                return _resp(200, _earnings_rows())
            return _resp(200, _econ_rows())
        with patch("data.fmp_client.requests.get", side_effect=fake_get):
            rep = cc.build_catalyst_calendar(["AAPL"], now=NOW)
        a = rep["symbols"]["AAPL"]
        assert a["dividends"]["reason"] == cc.REASON_OUT_OF_PLAN
        assert a["earnings"]["status"] == "scheduled"

    def test_missing_key_is_unavailable_with_zero_network(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", None)
        with patch("data.fmp_client.requests.get") as get:
            rep = cc.build_catalyst_calendar(["AAPL"], now=NOW)
        assert get.call_count == 0
        assert rep["symbols"]["AAPL"]["earnings"]["reason"] == cc.REASON_KEY_MISSING
        assert rep["macro"]["reason"] == cc.REASON_KEY_MISSING

    def test_empty_earnings_is_none_listed_not_clear(self, fmp_ok):
        e, _, _ = fmp_ok
        e.return_value = []
        rep = cc.build_catalyst_calendar(["AAPL"], now=NOW)
        leg = rep["symbols"]["AAPL"]["earnings"]
        assert leg["status"] == "none_listed" and leg["date"] is None
        assert "not evidence" in leg["note"]

    @pytest.mark.parametrize("payload", [{"Error": "x"}, "garbage", None, [1, 2], [{"date": "not-a-date"}]])
    def test_malformed_earnings(self, fmp_ok, payload):
        e, _, _ = fmp_ok
        e.return_value = payload
        leg = cc.build_catalyst_calendar(["AAPL"], now=NOW)["symbols"]["AAPL"]["earnings"]
        assert leg["status"] == "unavailable" and leg["reason"] == cc.REASON_MALFORMED

    def test_malformed_rows_are_skipped_and_counted(self, fmp_ok):
        e, _, _ = fmp_ok
        e.return_value = _earnings_rows() + [{"date": None}, "x"]
        leg = cc.build_catalyst_calendar(["AAPL"], now=NOW)["symbols"]["AAPL"]["earnings"]
        assert leg["status"] == "scheduled" and leg["rows_skipped"] == 2

    def test_macro_without_any_impact_is_unavailable_not_high(self, fmp_ok):
        _, _, m = fmp_ok
        m.return_value = [{"date": "2026-11-19", "country": "US", "event": "CPI"}]
        rep = cc.build_catalyst_calendar(["AAPL"], now=NOW)
        assert rep["macro"]["status"] == "unavailable"
        assert rep["macro"]["reason"] == cc.REASON_IMPACT_MISSING
        assert all(x["type"] != "macro" for x in rep["symbols"]["AAPL"]["events"])

    def test_us_rows_without_impact_plus_foreign_row_with_impact_is_not_all_clear(self, fmp_ok):
        """Audit case: impact coverage must be judged over the wanted (US) rows.
        A foreign row's impact must not turn missing US impacts into 'no events'."""
        _, _, m = fmp_ok
        m.return_value = [
            {"date": "2026-11-19 13:30:00", "country": "US", "event": "CPI YoY"},
            {"date": "2026-11-20 13:30:00", "country": "US", "event": "Retail Sales"},
            {"date": "2026-11-20 09:00:00", "country": "DE", "event": "German PPI", "impact": "High"},
        ]
        macro = cc.build_catalyst_calendar(["AAPL"], now=NOW)["macro"]
        assert macro["status"] == "unavailable"
        assert macro["reason"] == cc.REASON_IMPACT_MISSING
        assert {u["event"] for u in macro["unclassified"]} == {"CPI YoY", "Retail Sales"}

    def test_some_us_rows_without_impact_is_partial(self, fmp_ok):
        _, _, m = fmp_ok
        m.return_value = [
            {"date": "2026-11-19 13:30:00", "country": "US", "event": "Mortgage apps", "impact": "Low"},
            {"date": "2026-11-20 13:30:00", "country": "US", "event": "Retail Sales"},
        ]
        rep = cc.build_catalyst_calendar(["AAPL"], now=NOW)
        macro = rep["macro"]
        assert macro["status"] == "ok" and macro["events"] == []
        assert macro["partial"] is True and macro["n_without_impact"] == 1
        assert "not an all-clear" in macro["note"]
        assert rep["symbols"]["AAPL"]["macro_coverage"]["partial"] is True

    def test_rows_without_country_make_a_filtered_list_partial(self, fmp_ok):
        _, _, m = fmp_ok
        m.return_value = [
            {"date": "2026-11-19 13:30:00", "country": "US", "event": "CPI YoY", "impact": "High"},
            {"date": "2026-11-20 13:30:00", "event": "Mystery release", "impact": "High"},
        ]
        macro = cc.build_catalyst_calendar(["AAPL"], now=NOW)["macro"]
        assert [e["event"] for e in macro["events"]] == ["CPI YoY"]
        assert macro["partial"] is True and macro["n_without_country"] == 1

    def test_fully_classified_is_not_partial(self, fmp_ok):
        _, _, m = fmp_ok
        m.return_value = [{"date": "2026-11-19 13:30:00", "country": "US", "event": "CPI", "impact": "High"}]
        macro = cc.build_catalyst_calendar(["AAPL"], now=NOW)["macro"]
        assert macro["partial"] is False and macro["unclassified"] == []

    def test_missing_dividend_amount_stays_null(self, fmp_ok):
        _, d, _ = fmp_ok
        d.return_value = [{"date": "2026-11-18"}]
        ev = cc.build_catalyst_calendar(["AAPL"], now=NOW)["symbols"]["AAPL"]["dividends"]["events"][0]
        assert ev["amount"] is None

    def test_one_bad_symbol_does_not_abort_the_run(self, fmp_ok):
        e, _, _ = fmp_ok

        def per_symbol(sym, *a, **k):
            if sym == "BAD":
                raise RuntimeError("boom")
            return _earnings_rows()
        e.side_effect = per_symbol
        rep = cc.build_catalyst_calendar(["BAD", "AAPL"], now=NOW)
        assert rep["symbols"]["BAD"]["earnings"]["reason"] == cc.REASON_ERROR
        assert rep["symbols"]["AAPL"]["earnings"]["status"] == "scheduled"


class TestRobinhoodCrossCheck:
    @pytest.mark.parametrize("rh, verdict, disagreement", [
        ({"AAPL": "2026-11-20"}, "agree", False),
        ({"AAPL": "2026-11-21"}, "disagree", True),
        ({"AAPL": None}, "rh_none_fmp_in_window", True),
        ({}, "rh_not_checked", None),
        ({"AAPL": "11/20/2026"}, "rh_unparseable", None),
    ])
    def test_verdicts(self, fmp_ok, rh, verdict, disagreement):
        rep = cc.build_catalyst_calendar(["AAPL"], now=NOW, rh_earnings=rh)
        cx = rep["symbols"]["AAPL"]["earnings"]["cross_check"]
        assert cx["verdict"] == verdict and cx["disagreement"] is disagreement
        # Never picks one: FMP's date is left as FMP reported it.
        assert rep["symbols"]["AAPL"]["earnings"]["date"] == "2026-11-20"
        assert rep["earnings_disagreements"] == (["AAPL"] if disagreement else [])

    def test_both_none_listed_is_not_an_agreement_that_none_is_coming(self, fmp_ok):
        e, _, _ = fmp_ok
        e.return_value = []
        cx = cc.build_catalyst_calendar(["AAPL"], now=NOW, rh_earnings={"AAPL": None})[
            "symbols"]["AAPL"]["earnings"]["cross_check"]
        assert cx["verdict"] == "both_none_listed" and cx["disagreement"] is False
        assert "not evidence" in cx["fmp_note"]

    def test_disagreement_carries_both_dates(self, fmp_ok):
        cx = cc.build_catalyst_calendar(["AAPL"], now=NOW, rh_earnings={"AAPL": "2026-11-24"})[
            "symbols"]["AAPL"]["earnings"]["cross_check"]
        assert cx["fmp_date"] == "2026-11-20" and cx["rh_date"] == "2026-11-24" and cx["days_apart"] == 4

    def test_rh_date_but_fmp_none(self, fmp_ok):
        e, _, _ = fmp_ok
        e.return_value = []
        cx = cc.build_catalyst_calendar(["AAPL"], now=NOW, rh_earnings={"AAPL": "2026-11-20"})[
            "symbols"]["AAPL"]["earnings"]["cross_check"]
        assert cx["verdict"] == "rh_date_fmp_none" and cx["disagreement"] is True

    def test_fmp_unavailable_cannot_be_compared(self, fmp_ok):
        e, _, _ = fmp_ok
        e.side_effect = fmp_client.FMPUnavailable("down")
        cx = cc.build_catalyst_calendar(["AAPL"], now=NOW, rh_earnings={"AAPL": "2026-11-20"})[
            "symbols"]["AAPL"]["earnings"]["cross_check"]
        assert cx["verdict"] == "fmp_unavailable" and cx["disagreement"] is None

    def test_unreadable_file(self, tmp_path):
        p = tmp_path / "earnings.json"
        p.write_text("[not json", encoding="utf-8")
        m, err = cc.load_rh_earnings(str(p))
        assert m is None and "unreadable" in err


class TestCli:
    def _queue(self, tmp_path):
        q = tmp_path / "execution_queue.json"
        q.write_text(json.dumps({"intents": [{"symbol": "aapl"}, {"symbol": "AAPL"}, {"symbol": "msft"}]}))
        return q

    def test_symbols_from_queue_when_omitted(self, fmp_ok, tmp_path, capsys):
        q = self._queue(tmp_path)
        assert cc.main(["--queue", str(q), "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert sorted(out["symbols"]) == ["AAPL", "MSFT"]
        assert out["symbols_source"].startswith("queue:")

    def test_default_queue_path_is_output_dir(self, fmp_ok, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
        self._queue(tmp_path)
        assert cc.main(["--json"]) == 0
        assert sorted(json.loads(capsys.readouterr().out)["symbols"]) == ["AAPL", "MSFT"]

    def test_unreadable_queue_exits_2(self, tmp_path, capsys):
        assert cc.main(["--queue", str(tmp_path / "missing.json"), "--json"]) == 2
        assert "queue unreadable" in json.loads(capsys.readouterr().out)["error"]

    def test_rh_earnings_flag(self, fmp_ok, tmp_path, capsys, monkeypatch):
        # main() has no --now: pin its market date to the fixtures' clock.
        monkeypatch.setattr(cc, "market_today", lambda now=None: NOW.date())
        p = tmp_path / "earnings.json"
        p.write_text(json.dumps({"AAPL": "2026-11-21"}))
        assert cc.main(["--symbols", "AAPL", "--rh-earnings", str(p), "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["rh_earnings"]["status"] == "loaded"
        assert out["symbols"]["AAPL"]["earnings"]["cross_check"]["verdict"] == "disagree"

    def test_exit_2_when_every_leg_is_unavailable(self, monkeypatch, capsys):
        monkeypatch.setattr(settings, "FMP_API_KEY", None)
        assert cc.main(["--symbols", "AAPL,MSFT", "--json"]) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["symbols"]["AAPL"]["earnings"]["reason"] == cc.REASON_KEY_MISSING

    def test_exit_0_when_one_leg_is_readable(self, fmp_ok, capsys):
        _, d, m = fmp_ok
        d.side_effect = fmp_client.FMPUnavailable("x")
        m.side_effect = fmp_client.FMPUnavailable("x")
        assert cc.main(["--symbols", "AAPL", "--json"]) == 0

    def test_text_output(self, fmp_ok, capsys):
        assert cc.main(["--symbols", "AAPL"]) == 0
        assert "AAPL: earnings" in capsys.readouterr().out

    def test_never_reaches_order_code(self):
        import inspect
        src = inspect.getsource(cc)
        for banned in ("place_order", "submit_order", "OrderManager", "place_equity_order"):
            assert banned not in src
