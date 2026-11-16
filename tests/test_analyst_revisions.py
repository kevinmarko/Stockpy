"""Tests for data/analyst_revisions.py (agent tool: dated analyst snapshots and
revision reports).

FMP is mocked (the ``fmp_client`` wrappers, or ``requests.get`` under the real
``_fmp_get`` for the 402 case). The store always points at a temp SQLite file,
and one test proves the root-conftest isolation fixture keeps a bare
``AnalystRevisionStore()`` off the operator's real database. No live network.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import db_config
from data import analyst_revisions as ar
from data import fmp_client
from settings import settings

T0 = datetime(2026, 10, 1, 21, 0, tzinfo=timezone.utc)


def _pt(consensus, high=250.0, low=150.0, median=None):
    return [{"symbol": "AAPL", "targetConsensus": consensus, "targetHigh": high, "targetLow": low,
             "targetMedian": median if median is not None else consensus}]


def _grades(sb=10, b=20, h=5, s=1, ss=0, consensus="Buy"):
    return [{"symbol": "AAPL", "strongBuy": sb, "buy": b, "hold": h, "sell": s, "strongSell": ss,
             "consensus": consensus}]


@pytest.fixture
def store(tmp_path):
    return ar.AnalystRevisionStore(f"sqlite:///{tmp_path / 'revisions.db'}")


def _snap(store, when, pt=None, grades=None, symbol="AAPL"):
    with patch.object(fmp_client, "price_target_consensus", return_value=pt if pt is not None else _pt(200.0)), \
         patch.object(fmp_client, "grades_summary", return_value=grades if grades is not None else _grades()):
        return ar.take_snapshots([symbol], store, now=when, min_interval_hours=0)


class TestSnapshot:
    def test_stores_one_dated_row(self, store):
        res = _snap(store, T0)
        assert res["symbols"]["AAPL"]["status"] == "stored"
        rows = store.history("AAPL")
        assert len(rows) == 1
        r = rows[0]
        assert r["observed_at"] == "2026-10-01T21:00:00+00:00"
        assert r["target_consensus"] == 200.0 and r["grade_buy"] == 20 and r["grade_consensus"] == "Buy"
        assert r["target_status"] == "ok" and r["grades_status"] == "ok"

    def test_402_on_both_legs_stores_nothing(self, store, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "FMP_API_KEY", "test-key")
        monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
        monkeypatch.setattr("data.fmp_client._fmp_throttle_state_path_override", tmp_path / "fmp.state")
        fmp_client.reset_fmp_rate_limiter()
        resp = MagicMock(status_code=402, text="Restricted Endpoint: not available under your current subscription",
                         headers={})
        with patch("data.fmp_client.requests.get", return_value=resp):
            res = ar.take_snapshots(["AAPL"], store, now=T0)
        fmp_client.reset_fmp_rate_limiter()
        out = res["symbols"]["AAPL"]
        assert out["status"] == "not_stored"
        assert out["legs"]["target"]["reason"].startswith(ar.REASON_OUT_OF_PLAN)
        assert out["legs"]["grades"]["reason"].startswith(ar.REASON_OUT_OF_PLAN)
        assert store.history("AAPL") == []

    def test_one_leg_unavailable_stays_null_not_zero(self, store):
        with patch.object(fmp_client, "price_target_consensus", side_effect=fmp_client.FMPUnavailable("x")), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            ar.take_snapshots(["AAPL"], store, now=T0)
        r = store.history("AAPL")[0]
        assert r["target_status"] == "unavailable"
        assert all(r[f] is None for f in ar.TARGET_FIELDS)
        assert r["grade_hold"] == 5

    @pytest.mark.parametrize("payload, status", [([], "empty"), ({}, "empty"), ("garbage", "unavailable"),
                                                 ([{"unrelated": 1}], "unavailable")])
    def test_empty_and_malformed_target(self, store, payload, status):
        with patch.object(fmp_client, "price_target_consensus", return_value=payload), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            ar.take_snapshots(["AAPL"], store, now=T0)
        r = store.history("AAPL")[0]
        assert r["target_status"] == status
        assert r["target_consensus"] is None

    def test_non_integer_grade_count_is_null(self, store):
        _snap(store, T0, grades=_grades(sb="n/a", b=2.5))
        r = store.history("AAPL")[0]
        assert r["grade_strong_buy"] is None and r["grade_buy"] is None and r["grade_hold"] == 5

    def test_min_interval_skip_and_force(self, store):
        _snap(store, T0)
        with patch.object(fmp_client, "price_target_consensus") as pt:
            res = ar.take_snapshots(["AAPL"], store, now=T0 + timedelta(hours=2), min_interval_hours=20)
        assert res["symbols"]["AAPL"]["status"] == "skipped_recent" and pt.call_count == 0
        with patch.object(fmp_client, "price_target_consensus", return_value=_pt(201.0)), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            res = ar.take_snapshots(["AAPL"], store, now=T0 + timedelta(hours=2), force=True)
        assert res["symbols"]["AAPL"]["status"] == "stored"
        assert len(store.history("AAPL")) == 2

    def test_one_bad_symbol_does_not_abort(self, store):
        def pt(sym):
            if sym == "BAD":
                raise RuntimeError("boom")
            return _pt(200.0)
        with patch.object(fmp_client, "price_target_consensus", side_effect=pt), \
             patch.object(fmp_client, "grades_summary", side_effect=lambda s: [] if s == "BAD" else _grades()):
            res = ar.take_snapshots(["BAD", "AAPL"], store, now=T0)
        assert res["symbols"]["BAD"]["status"] == "not_stored"
        assert res["symbols"]["AAPL"]["status"] == "stored"


class TestPerSymbolStampAndRetry:
    def test_observed_at_is_each_symbols_fetch_time_not_run_start(self, store, monkeypatch):
        """Point-in-time: a later symbol must be stamped when IT was fetched."""
        clock = {"t": T0}

        def tick(minutes):
            clock["t"] = clock["t"] + timedelta(minutes=minutes)

        monkeypatch.setattr(ar, "_utcnow", lambda: clock["t"])

        def slow_pt(sym):
            tick(5)  # each fetch takes "5 minutes"
            return _pt(200.0)

        with patch.object(fmp_client, "price_target_consensus", side_effect=slow_pt), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            res = ar.take_snapshots(["AAPL", "MSFT"], store, min_interval_hours=0)
        assert res["generated_at"] == "2026-10-01T21:00:00+00:00"          # run start
        assert res["symbols"]["AAPL"]["observed_at"] == "2026-10-01T21:05:00+00:00"
        assert res["symbols"]["MSFT"]["observed_at"] == "2026-10-01T21:10:00+00:00"
        assert store.history("MSFT")[0]["observed_at"] == "2026-10-01T21:10:00+00:00"
        # An as-of between the two fetches sees AAPL but not MSFT.
        cut = T0 + timedelta(minutes=7)
        assert len(store.history("AAPL", as_of=cut)) == 1
        assert store.history("MSFT", as_of=cut) == []

    def test_snapshot_with_a_failed_leg_is_retried_not_skipped(self, store):
        with patch.object(fmp_client, "price_target_consensus", side_effect=fmp_client.FMPUnavailable("x")), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            ar.take_snapshots(["AAPL"], store, now=T0)
        with patch.object(fmp_client, "price_target_consensus", return_value=_pt(200.0)) as pt, \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            res = ar.take_snapshots(["AAPL"], store, now=T0 + timedelta(hours=2), min_interval_hours=20)
        assert pt.call_count == 1 and res["symbols"]["AAPL"]["status"] == "stored"

    def test_empty_leg_counts_as_settled(self, store):
        with patch.object(fmp_client, "price_target_consensus", return_value=[]), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            ar.take_snapshots(["AAPL"], store, now=T0)
        with patch.object(fmp_client, "price_target_consensus") as pt:
            res = ar.take_snapshots(["AAPL"], store, now=T0 + timedelta(hours=2), min_interval_hours=20)
        assert pt.call_count == 0 and res["symbols"]["AAPL"]["status"] == "skipped_recent"

    def test_record_failure_is_error_and_next_symbol_still_stored(self, store):
        real_record = store.record

        def record(snap):
            if snap["symbol"] == "BAD":
                raise RuntimeError("disk full")
            return real_record(snap)

        with patch.object(store, "record", side_effect=record), \
             patch.object(fmp_client, "price_target_consensus", return_value=_pt(200.0)), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            res = ar.take_snapshots(["BAD", "AAPL"], store, now=T0)
        assert res["symbols"]["BAD"]["status"] == "error" and "disk full" in res["symbols"]["BAD"]["reason"]
        assert res["symbols"]["AAPL"]["status"] == "stored"
        assert store.history("BAD") == [] and len(store.history("AAPL")) == 1


class TestReport:
    def test_single_snapshot_is_insufficient_history(self, store):
        _snap(store, T0)
        rep = ar.revision_report(store, ["AAPL"], days=30, as_of=T0 + timedelta(days=1))
        a = rep["symbols"]["AAPL"]
        assert a["status"] == "insufficient_history"
        assert a["target"]["status"] == "insufficient_history" and a["target"]["n_snapshots"] == 1
        assert "revisions" not in a["target"]

    def test_no_snapshots(self, store):
        rep = ar.revision_report(store, ["MSFT"], as_of=T0)
        assert rep["symbols"]["MSFT"]["status"] == "insufficient_history"

    def test_revision_reports_both_dates(self, store):
        _snap(store, T0, pt=_pt(200.0), grades=_grades(b=20, consensus="Buy"))
        _snap(store, T0 + timedelta(days=3), pt=_pt(200.0), grades=_grades(b=20, consensus="Buy"))
        _snap(store, T0 + timedelta(days=7), pt=_pt(220.0), grades=_grades(b=22, s=0, consensus="Strong Buy"))
        rep = ar.revision_report(store, ["AAPL"], days=30, as_of=T0 + timedelta(days=8))
        t = rep["symbols"]["AAPL"]["target"]
        assert t["status"] == "ok" and t["n_snapshots"] == 3 and t["changed"] is True
        assert t["from"]["observed_at"] == "2026-10-01T21:00:00+00:00"
        assert t["to"]["observed_at"] == "2026-10-08T21:00:00+00:00"
        nc = t["net_change"]["target_consensus"]
        assert nc == {"from": 200.0, "to": 220.0, "delta": 20.0, "pct": 10.0}
        # Only the day-3 -> day-7 step changed; the unchanged step is not a revision.
        assert len(t["revisions"]) == 1
        assert t["revisions"][0]["from_date"] == "2026-10-04T21:00:00+00:00"
        assert t["revisions"][0]["to_date"] == "2026-10-08T21:00:00+00:00"
        g = rep["symbols"]["AAPL"]["grades"]
        assert g["net_change"]["grade_buy"]["delta"] == 2
        assert g["net_change"]["grade_consensus"] == {"from": "Buy", "to": "Strong Buy"}

    def test_as_of_excludes_later_snapshots(self, store):
        """Point-in-time: a snapshot observed after --as-of must not leak in."""
        _snap(store, T0, pt=_pt(200.0))
        _snap(store, T0 + timedelta(days=2), pt=_pt(200.0))
        _snap(store, T0 + timedelta(days=5), pt=_pt(260.0))
        before = ar.revision_report(store, ["AAPL"], days=30, as_of=T0 + timedelta(days=3))
        t = before["symbols"]["AAPL"]["target"]
        assert t["changed"] is False and t["to"]["target_consensus"] == 200.0
        assert t["to"]["observed_at"] == "2026-10-03T21:00:00+00:00"
        # Adding a later snapshot never changes an earlier as-of answer.
        _snap(store, T0 + timedelta(days=6), pt=_pt(300.0))
        again = ar.revision_report(store, ["AAPL"], days=30, as_of=T0 + timedelta(days=3))
        assert again == before

    def test_baseline_before_window_is_flagged(self, store):
        _snap(store, T0, pt=_pt(200.0))
        _snap(store, T0 + timedelta(days=40), pt=_pt(180.0))
        rep = ar.revision_report(store, ["AAPL"], days=30, as_of=T0 + timedelta(days=41))
        t = rep["symbols"]["AAPL"]["target"]
        assert t["baseline_before_window"] is True and t["n_snapshots"] == 2
        assert t["net_change"]["target_consensus"]["pct"] == -10.0

    def test_unavailable_leg_is_a_gap_not_a_revision(self, store):
        _snap(store, T0, pt=_pt(200.0))
        with patch.object(fmp_client, "price_target_consensus", side_effect=fmp_client.FMPUnavailable("x")), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            ar.take_snapshots(["AAPL"], store, now=T0 + timedelta(days=1), min_interval_hours=0)
        rep = ar.revision_report(store, ["AAPL"], as_of=T0 + timedelta(days=2))
        assert rep["symbols"]["AAPL"]["target"]["status"] == "insufficient_history"
        assert rep["symbols"]["AAPL"]["grades"]["status"] == "ok"

    def test_degenerate_denominator_pct_is_null(self, store):
        _snap(store, T0, pt=_pt(0.0))
        _snap(store, T0 + timedelta(days=1), pt=_pt(5.0))
        nc = ar.revision_report(store, ["AAPL"], as_of=T0 + timedelta(days=2))[
            "symbols"]["AAPL"]["target"]["net_change"]["target_consensus"]
        assert nc["pct"] is None and nc["delta"] == 5.0

    def test_store_read_failure_degrades(self, store):
        with patch.object(store, "history", side_effect=RuntimeError("db gone")):
            rep = ar.revision_report(store, ["AAPL"], as_of=T0)
        assert rep["symbols"]["AAPL"]["status"] == "unavailable"


class TestIsolationAndCli:
    def test_default_store_is_isolated_from_real_db(self, tmp_path):
        real_default = db_config.DEFAULT_DATABASE_URL
        assert ar.resolve_database_url() != real_default
        assert "isolated_analyst_revisions" in ar.resolve_database_url()
        s = ar.AnalystRevisionStore()
        _snap(s, T0)
        assert len(ar.AnalystRevisionStore().history("AAPL")) == 1

    def test_cli_snapshot_then_report(self, capsys):
        with patch.object(fmp_client, "price_target_consensus", return_value=_pt(200.0)), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            assert ar.main(["snapshot", "--symbols", "aapl", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["symbols"]["AAPL"]["status"] == "stored" and out["symbols_source"] == "argument"
        assert ar.main(["report", "--symbols", "AAPL", "--days", "30", "--json"]) == 0
        rep = json.loads(capsys.readouterr().out)
        assert rep["symbols"]["AAPL"]["status"] == "insufficient_history"

    def test_cli_report_before_any_snapshot(self, capsys):
        assert ar.main(["report", "--symbols", "AAPL", "--json"]) == 0
        rep = json.loads(capsys.readouterr().out)
        assert rep["status"] == "insufficient_history"
        assert rep["symbols"]["AAPL"]["n_snapshots_total"] == 0

    def test_cli_snapshot_exit_2_when_nothing_stored(self, capsys, monkeypatch):
        monkeypatch.setattr(settings, "FMP_API_KEY", None)
        assert ar.main(["snapshot", "--symbols", "AAPL,MSFT", "--json"]) == 2
        out = json.loads(capsys.readouterr().out)
        assert out["counts"] == {"not_stored": 2}

    def test_cli_report_exit_2_when_every_symbol_unreadable(self, capsys):
        ar.AnalystRevisionStore()  # creates the (empty) table in the isolated DB
        with patch.object(ar.AnalystRevisionStore, "history", side_effect=RuntimeError("corrupt")):
            assert ar.main(["report", "--symbols", "AAPL", "--json"]) == 2
        assert json.loads(capsys.readouterr().out)["symbols"]["AAPL"]["status"] == "unavailable"

    def test_cli_report_bad_as_of(self, capsys):
        assert ar.main(["report", "--as-of", "yesterday", "--json"]) == 2

    def test_cli_snapshot_default_universe(self, capsys):
        with patch.object(ar, "default_universe", return_value=(["MSFT"], "test universe")), \
             patch.object(fmp_client, "price_target_consensus", return_value=_pt(400.0)), \
             patch.object(fmp_client, "grades_summary", return_value=_grades()):
            assert ar.main(["snapshot", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert list(out["symbols"]) == ["MSFT"] and out["symbols_source"] == "test universe"

    def test_default_universe_uses_builder_and_cache_only_snapshot(self):
        build = MagicMock()
        build.symbols = ["AAPL", "NVDA"]
        with patch("data.robinhood_portfolio.fetch_account_snapshot", return_value="SNAP") as fas, \
             patch("pipeline.advisory_inputs.build_universe_detailed", return_value=build) as bud:
            syms, _note = ar.default_universe()
        fas.assert_called_once_with(allow_live_fetch=False)
        bud.assert_called_once_with("SNAP")
        assert syms == ["AAPL", "NVDA"]

    def test_default_universe_without_cache_says_so(self):
        build = MagicMock()
        build.symbols = ["SPY"]
        with patch("data.robinhood_portfolio.fetch_account_snapshot", side_effect=RuntimeError("no cache")), \
             patch("pipeline.advisory_inputs.build_universe_detailed", return_value=build) as bud:
            _syms, note = ar.default_universe()
        bud.assert_called_once_with(None)
        assert "WITHOUT held positions" in note
