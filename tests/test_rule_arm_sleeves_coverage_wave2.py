"""tests/test_rule_arm_sleeves_coverage_wave2.py

Coverage wave 2 for ``execution/rule_arm_sleeves.py``: the degraded, missing-data
and fail-closed branches the sibling files leave untested.

* report/JSON helpers (NaN/inf never leak, atomic state files);
* store-read failures: each unreadable read is None/empty for what it covers,
  never 0 (``_read_cycle_state``), a corrupt no-row file restarts;
* the capacity-log reader (missing, torn, out-of-session, unreadable);
* seed helpers (``_main_open_at_start``, ``_main_post_start``,
  ``_shadow_control_open_at``) with unknown/failed lookups;
* runner degradations: unreadable store state, unmeasured quote, unmeasured
  weight scale, tiny sleeve cash, ``may_persist`` refusing, with the
  isolation invariant that a sleeve never writes a main_pipeline row.

Fixtures and helpers come from ``tests/test_rule_arm_sleeves.py``; every DB is a
temp file under ``tmp_path``, no network.
"""
from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

import execution.rule_arm_sleeves as ras
from settings import settings

from tests.test_rule_arm_sleeves import (  # noqa: F401
    NOW, PRICES, STUDY, S3, _FakeBroker, _capacity_lines, _held, _rows, _run, _sleeve,
    paper_env, sid, wall,
)


# ---------------------------------------------------------------------------
# _json_safe / _utc / small numeric helpers
# ---------------------------------------------------------------------------

class TestJsonSafe:
    def test_non_finite_floats_become_none_never_zero(self):
        out = ras._json_safe({"a": float("nan"), "b": float("inf"), "c": -float("inf"), "d": 1.5})
        assert out == {"a": None, "b": None, "c": None, "d": 1.5}

    def test_containers_datetimes_and_sets_are_normalised(self):
        at = datetime(2026, 11, 25, 15, tzinfo=timezone.utc)
        out = ras._json_safe({"t": at, "s": {"b", "a"}, "l": (1, float("nan")), 3: "x"})
        assert out == {"t": at.isoformat(), "s": ["a", "b"], "l": [1, None], "3": "x"}
        json.dumps(out, allow_nan=False)

    def test_numpy_scalars_use_item_and_nan_numpy_is_none(self):
        np = pytest.importorskip("numpy")
        assert ras._json_safe(np.float64(2.5)) == 2.5
        assert ras._json_safe(np.float64("nan")) is None

    def test_a_failing_item_falls_through_to_isoformat_then_str(self):
        class BadItem:
            def item(self):
                raise ValueError("no")

            def isoformat(self):
                return "iso!"

        class BadBoth:
            def item(self):
                raise ValueError("no")

            def isoformat(self):
                raise ValueError("no")

            def __str__(self):
                return "plain"

        assert ras._json_safe(BadItem()) == "iso!"
        assert ras._json_safe(BadBoth()) == "plain"
        assert ras._json_safe(date(2026, 11, 25)) == "2026-11-25"
        assert ras._json_safe(object).startswith("<class")


class TestUtcAndNumbers:
    def test_naive_is_utc_aware_is_converted_none_stays_none(self):
        assert ras._utc(None) is None
        naive = datetime(2026, 11, 25, 15)
        assert ras._utc(naive) == naive.replace(tzinfo=timezone.utc)
        est = datetime(2026, 11, 25, 10, tzinfo=timezone(timedelta(hours=-5)))
        assert ras._utc(est) == datetime(2026, 11, 25, 15, tzinfo=timezone.utc)

    def test_strings_parse_and_garbage_or_nat_is_none(self):
        assert ras._utc("2026-11-25T15:00:00") == datetime(2026, 11, 25, 15, tzinfo=timezone.utc)
        assert ras._utc("not a date") is None
        assert ras._utc(object()) is None

    @pytest.mark.xfail(strict=True, reason="BUG: execution/rule_arm_sleeves.py:_utc (~line 440) tests "
                       "isinstance(dt, datetime), which pd.NaT satisfies (NaT subclasses datetime), "
                       "so the pd.isna -> None branch is skipped and _utc(NaT) returns NaT, not None")
    def test_nat_is_unknown_none(self):
        assert ras._utc(pd.NaT) is None

    @pytest.mark.parametrize("bad", [None, True, "x", float("nan"), float("inf"), 0, -3])
    def test_positive_finite_rejects_unmeasured_values(self, bad):
        assert ras._positive_finite(bad) is None

    def test_positive_finite_accepts_numeric_strings(self):
        assert ras._positive_finite("2.5") == 2.5

    def test_float_or_nan_never_fabricates_zero(self):
        assert math.isnan(ras._float_or_nan(None))
        assert math.isnan(ras._float_or_nan("abc"))
        assert ras._float_or_nan("3") == 3.0

    def test_upper_rows_drops_blank_and_non_mapping_rows_first_wins(self):
        out = ras._upper_rows({" aaa ": {"p": 1}, "AAA": {"p": 2}, "": {"p": 3}, "bbb": 5, None: {"p": 4}})
        assert out == {"AAA": {"p": 1}}
        assert ras._upper_rows(None) == {}


class TestGateReason:
    def test_pre_trade_gate_message_names_the_check(self):
        res = SimpleNamespace(error_message="PRE-TRADE GATE [hmm_regime] blocked", status=None)
        assert ras._gate_reason(res) == "risk_gate:hmm_regime"

    def test_other_rejections_use_the_status_value_or_unknown(self):
        res = SimpleNamespace(error_message="nope", status=SimpleNamespace(value="rejected"))
        assert ras._gate_reason(res) == "rejected:rejected"
        assert ras._gate_reason(SimpleNamespace(error_message=None)) == "rejected:unknown"


class TestRegimeRiskSkip:
    def test_off_skips_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", False, raising=False)
        assert ras.regime_risk_skip(SimpleNamespace(data_unavailable=False)) == frozenset()

    def test_unavailable_macro_keeps_the_macro_check_fail_closed(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", True, raising=False)
        got = ras.regime_risk_skip(SimpleNamespace(data_unavailable=True))
        assert "macro_kill_switch" not in got and "hmm_regime" in got

    def test_unreadable_macro_is_treated_as_unavailable(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", True, raising=False)

        class Boom:
            @property
            def data_unavailable(self):
                raise RuntimeError("bad dto")

        assert "macro_kill_switch" not in ras.regime_risk_skip(Boom())

    def test_available_macro_skips_both_vetoes(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", True, raising=False)
        got = ras.regime_risk_skip(SimpleNamespace(data_unavailable=False))
        assert {"hmm_regime", "macro_kill_switch"} <= got


class TestSizingOnlyArmsDegrades:
    def test_unreadable_study_yields_no_sizing_only_arms(self):
        assert ras.sizing_only_arms(object()) == frozenset()

    def test_a_missing_control_profile_yields_none(self):
        study = SimpleNamespace(control_arm="A", entry_profiles={"B": object()})
        assert ras.sizing_only_arms(study) == frozenset()

    def test_a_study_with_no_profiles_yields_none(self):
        assert ras.sizing_only_arms(SimpleNamespace(control_arm="A", entry_profiles=None)) == frozenset()


def test_rotated_empty_is_empty():
    assert ras.rotated([], date(2026, 11, 25)) == []


def test_sleeve_dataclass_skip_zero_is_ignored_and_held_longs_ignore_unmeasured_qty():
    sl = ras._Sleeve("rulearm/zz/A", SimpleNamespace(study_id="zz"), "A", 2.0)
    sl.skip("x", 0)
    sl.skip("y", 2)
    sl.skip("y")
    sl.hold("no_row")
    assert sl.skips == {"y": 3} and sl.holds == {"no_row": 1}
    sl.positions = [SimpleNamespace(qty=2.0), SimpleNamespace(qty=float("nan")),
                    SimpleNamespace(qty=-1.0), SimpleNamespace(qty=None)]
    assert [p.qty for p in sl.held_longs()] == [2.0]
    assert sl.study_id == "zz"


# ---------------------------------------------------------------------------
# State files
# ---------------------------------------------------------------------------

class TestNoRowState:
    def test_missing_file_is_empty(self, tmp_path):
        assert ras._read_no_row_state(tmp_path / "none.json") == {}

    def test_corrupt_file_restarts_the_counts(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text("{not json", encoding="utf-8")
        assert ras._read_no_row_state(p) == {}

    def test_non_mapping_root_is_empty(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text("[1, 2]", encoding="utf-8")
        assert ras._read_no_row_state(p) == {}

    def test_symbols_are_upper_cased_days_deduped_and_bad_entries_dropped(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps({"s1": {"aaa": ["2026-11-25", "2026-11-25", "2026-11-24"],
                                        "bbb": "oops", "ccc": None},
                                 "s2": "bad"}), encoding="utf-8")
        assert ras._read_no_row_state(p) == {"s1": {"AAA": ["2026-11-24", "2026-11-25"]}}


class TestAtomicWriters:
    def test_write_json_atomic_refuses_nan_and_leaves_no_temp_or_partial_file(self, tmp_path):
        target = tmp_path / "d" / "state.json"
        with pytest.raises(ValueError):
            ras._write_json_atomic(target, {"x": float("nan")})
        assert not target.exists()
        assert list((tmp_path / "d").glob(".ras_*")) == []

    def test_write_json_atomic_round_trips(self, tmp_path):
        target = tmp_path / "state.json"
        ras._write_json_atomic(target, {"b": 1, "a": [1, 2]})
        assert json.loads(target.read_text()) == {"a": [1, 2], "b": 1}

    def test_append_jsonl_nothing_creates_no_file(self, tmp_path):
        ras._append_jsonl(tmp_path / "x" / "log.jsonl", [])
        assert not (tmp_path / "x").exists()

    def test_append_jsonl_sanitises_nan_and_keeps_a_torn_last_line_on_its_own_line(self, tmp_path):
        path = tmp_path / "log.jsonl"
        path.write_text('{"torn": ', encoding="utf-8")  # no trailing newline
        ras._append_jsonl(path, [{"v": float("nan"), "k": 1}])
        lines = path.read_text().splitlines()
        assert lines[0] == '{"torn": ' and json.loads(lines[1]) == {"k": 1, "v": None}
        assert list(tmp_path.glob(".ras_*")) == []


# ---------------------------------------------------------------------------
# _read_cycle_state: every failed read is None for what it covers, never 0
# ---------------------------------------------------------------------------

class _FailingStore:
    """A real temp paper store whose named reads raise (hand-written wrapper)."""

    def __init__(self, inner, fail):
        self._inner = inner
        self._fail = set(fail)
        self.Session = inner.Session if "Session" not in self._fail else None

    def closed_trade_stats_by_strategy(self, ids):
        if "stats" in self._fail:
            raise RuntimeError("stats down")
        return self._inner.closed_trade_stats_by_strategy(ids)

    def open_position_entry_indicators(self, sid_):
        if "indicators" in self._fail:
            raise RuntimeError("indicators down")
        return self._inner.open_position_entry_indicators(sid_)

    def open_position_entry_ts_by_strategy(self, ids):
        if "entry_ts" in self._fail:
            raise RuntimeError("entry ts down")
        return self._inner.open_position_entry_ts_by_strategy(ids)


class TestReadCycleStateDegrades:
    DAY0 = datetime(2026, 11, 25, 5, tzinfo=timezone.utc)
    DAY1 = DAY0 + timedelta(days=1)

    def _store(self, paper_env, fail=()):
        broker = _FakeBroker(PRICES)
        return _FailingStore(broker.store, fail)

    def test_healthy_empty_store_reads_empty_not_none(self, paper_env, tmp_path):
        st = self._store(paper_env)
        out = ras._read_cycle_state(st, [sid("A")], [], self.DAY0, self.DAY1, self.DAY0,
                                    tmp_path / "nr.json")
        assert out["stats"] == {} and out["buys_today"] == {} and out["cooldown"] == {}
        assert out["entry_fees"] == {} and out["main_open_ts"] == {}

    def test_unreadable_stats_is_none_so_entries_fail_closed(self, paper_env, tmp_path):
        st = self._store(paper_env, fail={"stats"})
        out = ras._read_cycle_state(st, [sid("A")], [], self.DAY0, self.DAY1, None, tmp_path / "nr.json")
        assert out["stats"] is None
        assert out["cooldown"] == {}  # cooldown off -> known empty, not None

    def test_unreadable_session_leaves_db_backed_reads_none(self, paper_env, tmp_path):
        st = self._store(paper_env, fail={"Session"})
        out = ras._read_cycle_state(st, [sid("A")], [], self.DAY0, self.DAY1, self.DAY0,
                                    tmp_path / "nr.json")
        assert out["buys_today"] is None and out["cooldown"] is None
        assert out["entry_fees"] is None and out["fees_by_pos"] is None

    def test_unreadable_entry_snapshots_fall_back_to_empty_per_sleeve(self, paper_env, tmp_path):
        st = self._store(paper_env, fail={"indicators"})
        out = ras._read_cycle_state(st, [sid("A")], [sid("A")], self.DAY0, self.DAY1, None,
                                    tmp_path / "nr.json")
        assert out["indicators"] == {sid("A"): {}}

    def test_unreadable_entry_times_leave_main_and_sleeve_open_ts_none(self, paper_env, tmp_path):
        st = self._store(paper_env, fail={"entry_ts"})
        out = ras._read_cycle_state(st, [sid("A")], [], self.DAY0, self.DAY1, None, tmp_path / "nr.json")
        assert out["main_open_ts"] is None and out["sleeve_open_ts"] is None

    def test_realized_pnl_is_limited_to_trades_entered_since_the_study_start(self, paper_env, tmp_path):
        broker = _FakeBroker(PRICES)
        st = broker.store
        # Two closed trades on one sleeve: one entered before the start, one after.
        for i, (qty_px, when) in enumerate([(10.0, datetime(2026, 11, 20, 15)),
                                            (12.0, datetime(2026, 11, 25, 16))]):
            import data.paper_account_store as pas
            from tests.test_rule_arm_sleeves import _freeze_store_clock

            class _Mp:  # minimal monkeypatch-free freeze: patch module attr directly
                pass

            orig = pas.datetime

            class _Frozen(datetime):
                @classmethod
                def now(cls, tz=None, _w=when):
                    return _w.replace(tzinfo=timezone.utc) if tz is not None else _w

                @classmethod
                def utcnow(cls, _w=when):
                    return _w

            pas.datetime = _Frozen
            try:
                st.apply_fill(client_order_id=f"b{i}", symbol=f"S{i}", side="buy", qty=1.0,
                              fill_price=5.0, strategy_id=sid("A"))
                st.apply_fill(client_order_id=f"s{i}", symbol=f"S{i}", side="sell", qty=1.0,
                              fill_price=qty_px, strategy_id=sid("A"))
            finally:
                pas.datetime = orig
        since = datetime(2026, 11, 25, 5, tzinfo=timezone.utc)
        got = ras._realized_since(st, [sid("A")], since)
        assert got[sid("A")]["realized_pnl"] == pytest.approx(7.0, abs=1e-9)
        assert ras._realized_since(st, [], since) == {}


# ---------------------------------------------------------------------------
# Capacity-log reader
# ---------------------------------------------------------------------------

def _row_line(strategy, decided, *, session="2026-11-25", entry_reason=None, reason="cycle_ran"):
    return json.dumps({"strategy_id": strategy, "decided_at": decided, "session_date": session,
                       "entry_reason": entry_reason, "reason": reason}, sort_keys=True)


class TestEvaluatedDecisions:
    T1 = "2026-11-25T15:00:00+00:00"
    T2 = "2026-11-25T15:10:00+00:00"

    def test_missing_log_means_nothing_evaluated(self, tmp_path):
        assert ras._evaluated_decisions(tmp_path / "none.jsonl") == {}

    def test_unreadable_log_is_none_so_the_caller_fails_closed(self, tmp_path):
        d = tmp_path / "dir.jsonl"
        d.mkdir()
        assert ras._evaluated_decisions(d) is None

    def test_only_evaluated_cycle_ran_rows_count_and_bad_rows_are_skipped(self, tmp_path):
        p = tmp_path / "log.jsonl"
        p.write_text("\n".join([
            _row_line("s1", self.T1),
            _row_line("s1", self.T2, entry_reason="paused"),       # not evaluated
            _row_line("s2", self.T2, reason="skipped_cycle_ran"),  # reason mismatch -> ignored
            "cycle_ran {broken",                                   # unparseable
            _row_line("s3", "garbage-time"),                       # unusable decision time
            "",
            "[1]  cycle_ran",                                      # not json
        ]) + "\n", encoding="utf-8")
        out = ras._evaluated_decisions(p)
        assert out == {"s1": {datetime(2026, 11, 25, 15, tzinfo=timezone.utc)}}

    def test_wanted_filters_to_the_open_legs_decision_times(self, tmp_path):
        p = tmp_path / "log.jsonl"
        p.write_text("\n".join([_row_line("s1", self.T1), _row_line("s1", self.T2)]) + "\n")
        want = {datetime(2026, 11, 25, 15, 10, tzinfo=timezone.utc)}
        assert ras._evaluated_decisions(p, wanted=want) == {"s1": want}

    def test_tail_read_stops_at_the_first_earlier_session(self, tmp_path):
        p = tmp_path / "log.jsonl"
        p.write_text("\n".join([
            _row_line("old", "2026-11-20T15:00:00+00:00", session="2026-11-20"),
            _row_line("s1", self.T1, session="2026-11-25"),
        ]) + "\n")
        out = ras._evaluated_decisions(p, since_session=date(2026, 11, 24))
        assert set(out) == {"s1"}

    def test_lines_from_tail_walks_blocks_last_line_first(self, tmp_path):
        p = tmp_path / "t.txt"
        lines = [f"line-{i:03d}" for i in range(40)]
        p.write_text("\n".join(lines), encoding="utf-8")  # no trailing newline
        got = list(ras._lines_from_tail(p, block=16))
        assert got == list(reversed(lines))

    def test_row_session_reads_the_key_without_parsing(self):
        assert ras._row_session('{"session_date": "2026-11-25", "x": 1}') == "2026-11-25"
        assert ras._row_session('{"session_date": "bad"}') is None
        assert ras._row_session("{}") is None


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------

class TestMainOpenAtStart:
    DECIDED = datetime(2026, 11, 25, 15, tzinfo=timezone.utc)

    def test_open_at_start_accepts_strings_and_mappings_and_drops_blanks(self):
        got, src = ras._main_open_at_start(
            {"open_at_start": [" aaa ", {"symbol": "bbb"}, {"symbol": ""}, None]}, None, self.DECIDED)
        assert got == {"AAA", "BBB"} and src == "open_at_start"

    def test_neither_source_readable_is_none_unavailable(self):
        assert ras._main_open_at_start({}, None, self.DECIDED) == (None, "unavailable")

    def test_store_fallback_counts_unknown_entry_times_and_excludes_later_entries(self):
        ts = {"AAA": self.DECIDED - timedelta(hours=1), "BBB": None, "CCC": "garbage",
              "DDD": self.DECIDED + timedelta(minutes=1)}
        got, src = ras._main_open_at_start({"open_at_start": "not-a-list"}, ts, self.DECIDED)
        assert src == "paper_store_fallback"
        assert got == {"AAA", "BBB", "CCC"}  # DDD was entered after the decision


class TestMainPostStart:
    DECIDED = datetime(2026, 11, 25, 15, tzinfo=timezone.utc)

    def test_empty_book_is_empty(self):
        assert ras._main_post_start(S3, {}, set(), None, None, self.DECIDED) == set()

    def test_failed_closed_lookup_is_pre_study_the_stricter_reading(self, monkeypatch):
        import execution.rule_shadow as rs

        def boom(*a, **k):
            raise RuntimeError("ledger down")

        monkeypatch.setattr(rs, "_closed_entry_ts_this_session", boom)
        got = ras._main_post_start(S3, {}, {"AAA"}, None, object(), self.DECIDED)
        assert got == set()

    def test_entry_time_decides_post_vs_pre_study(self):
        late = self.DECIDED - timedelta(minutes=30)
        early = datetime(2026, 11, 1, 15, tzinfo=timezone.utc)
        ec = {"open_at_start": [{"symbol": "NEW", "entry_ts": late},
                                {"symbol": "OLD", "entry_ts": early},
                                {"symbol": "", "entry_ts": late}]}
        got = ras._main_post_start(S3, ec, {"NEW", "OLD"}, None, None, self.DECIDED)
        assert got == {"NEW"}

    def test_open_position_time_is_used_only_when_before_the_decision(self):
        late = self.DECIDED - timedelta(minutes=30)
        got = ras._main_post_start(S3, {}, {"NEW", "FUTURE"},
                                   {"NEW": late, "FUTURE": self.DECIDED + timedelta(minutes=5)},
                                   None, self.DECIDED)
        assert got == {"NEW"}


class TestShadowControlOpenAtDegrades:
    START = datetime(2026, 11, 25, 15, tzinfo=timezone.utc)

    class _Shadow:
        def __init__(self, df=None, exc=None):
            self.df, self.exc = df, exc

        def legs_open_at(self, study_id, arm, at, strict=False):
            if self.exc is not None:
                raise self.exc
            return self.df

    def test_none_or_empty_frame_is_no_legs(self):
        assert ras._shadow_control_open_at(self._Shadow(None), S3, self.START) == {}
        empty = pd.DataFrame({"symbol": [], "source_entry_ts": []})
        assert ras._shadow_control_open_at(self._Shadow(empty), S3, self.START) == {}

    def test_unreadable_ledger_raises_so_the_caller_fails_closed(self):
        with pytest.raises(RuntimeError):
            ras._shadow_control_open_at(self._Shadow(exc=RuntimeError("db")), S3, self.START)

    def test_blank_symbols_are_dropped_and_unknown_times_still_mark_the_symbol(self):
        df = pd.DataFrame({"symbol": [" aaa ", "", None, "BBB"],
                           "source_entry_ts": [pd.Timestamp("2026-11-25T15:00:00Z"),
                                               pd.Timestamp("2026-11-25T15:00:00Z"),
                                               pd.Timestamp("2026-11-25T15:00:00Z"), pd.NaT]})
        out = ras._shadow_control_open_at(self._Shadow(df), S3, self.START)
        assert set(out) == {"AAA", "BBB"}
        (t,) = out["AAA"]
        assert type(t) is datetime

    @pytest.mark.xfail(strict=True, reason="BUG: _utc(pd.NaT) returns NaT (see TestUtcAndNumbers), so "
                       "_shadow_control_open_at records a NaT as a leg's decision time instead of "
                       "leaving the symbol with no known time")
    def test_an_unknown_source_entry_ts_records_no_time(self):
        df = pd.DataFrame({"symbol": ["BBB"], "source_entry_ts": [pd.NaT]})
        out = ras._shadow_control_open_at(self._Shadow(df), S3, self.START)
        assert out == {"BBB": set()}


class TestControlMirroredDegrades:
    def test_pre_start_positions_represent_nothing_and_shadow_names_are_normalised(self):
        ctrl = ras._Sleeve("rulearm/zz/A", SimpleNamespace(study_id="zz"), "A", 2.0)
        ctrl.positions = [SimpleNamespace(symbol="old", qty=1.0), SimpleNamespace(symbol="new", qty=2.0),
                          SimpleNamespace(symbol="", qty=1.0)]
        ctrl.pre_start = {"OLD"}
        got = ras._control_mirrored(ctrl, [(" bought ", None), ("", None)], {" shad ", ""})
        assert got == {"NEW", "BOUGHT", "SHAD"}

    @pytest.mark.parametrize("args", [(None, [], set()), ("ctrl", None, set()), ("ctrl", [], None)])
    def test_any_unknown_part_is_none(self, args):
        ctrl = ras._Sleeve("rulearm/zz/A", SimpleNamespace(study_id="zz"), "A", 2.0)
        a, b, c = args
        assert ras._control_mirrored(ctrl if a else None, b, c) is None


# ---------------------------------------------------------------------------
# Runner degradations (real runner over a temp-file paper ledger)
# ---------------------------------------------------------------------------

def _pipeline_rows(broker):
    return [p for p in broker.store.get_open_positions() if p.strategy_id == "main_pipeline"]


def _all_sleeve_orders(report):
    return [o for s in report.sleeves for o in s["orders"]]


class TestRunnerDegrades:
    def test_unreadable_store_state_places_no_entries_and_stays_json_safe(self, paper_env, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("store state down")

        monkeypatch.setattr(ras, "_read_cycle_state", boom)
        broker = _FakeBroker(PRICES)
        report = _run(broker)
        assert report.ran
        assert broker.submitted == [] and _held(broker) == {}
        arm_a = _sleeve(report, "A")
        # equity is unmeasured (NaN stats -> None), never a fabricated number
        assert arm_a["sleeve_equity"] is None
        assert sum(arm_a["skips"].values()) > 0
        json.dumps(report.to_dict(), allow_nan=False)

    def test_unmeasured_quote_opens_nothing_with_a_reason(self, paper_env):
        broker = _FakeBroker({})  # no quote for any symbol

        async def no_quote(symbol):
            return None

        broker.get_live_quote_price = no_quote
        report = _run(broker)
        assert broker.submitted == []
        skips = _sleeve(report, "A")["skips"]
        assert skips.get(ras.SKIP_QUOTE_UNMEASURED, 0) > 0

    def test_a_raising_quote_source_is_an_unmeasured_quote_not_a_crash(self, paper_env):
        broker = _FakeBroker(PRICES)

        async def boom(symbol):
            raise RuntimeError("quote service down")

        broker.get_live_quote_price = boom
        report = _run(broker)
        assert report.ran and broker.submitted == []
        assert _sleeve(report, "A")["skips"].get(ras.SKIP_QUOTE_UNMEASURED, 0) > 0

    def test_unmeasured_weight_scale_opens_nothing(self, paper_env, monkeypatch):
        monkeypatch.setattr(settings, "RULE_ARM_SLEEVE_WEIGHT_SCALE", 0.0, raising=False)
        broker = _FakeBroker(PRICES)
        report = _run(broker)
        assert report.weight_scale is None
        assert broker.submitted == []
        assert _sleeve(report, "A")["skips"].get(ras.SKIP_SCALE_UNMEASURED, 0) > 0

    def test_a_tiny_sleeve_cash_never_lets_a_buy_exceed_the_sleeve_budget(self, paper_env, monkeypatch):
        monkeypatch.setattr(settings, "RULE_ARM_SLEEVE_CASH", 1.0, raising=False)
        broker = _FakeBroker(PRICES)
        report = _run(broker)
        assert report.ran
        for intent in broker.submitted:
            assert intent.qty * PRICES[intent.symbol] <= 1.0 + 1e-9
        assert all(i.strategy_id.startswith("rulearm/") for i in broker.submitted)

    def test_may_persist_raising_places_nothing(self, paper_env):
        def boom():
            raise RuntimeError("abandon check failed")

        broker = _FakeBroker(PRICES)
        report = _run(broker, may_persist=boom)
        assert broker.submitted == []
        assert not any(o["status"] in ("filled", "accepted") for o in _all_sleeve_orders(report))

    def test_abandoned_cycle_places_nothing_and_never_reaches_main_pipeline(self, paper_env):
        broker = _FakeBroker(PRICES)
        report = _run(broker, may_persist=lambda: False)
        assert broker.submitted == []
        assert _pipeline_rows(broker) == []
        assert _held(broker) == {}
        json.dumps(report.to_dict(), allow_nan=False)

    def test_synthetic_cycle_gate_stops_the_step_wrapper_before_the_runner(self):
        """The pipeline step honors the synthetic/abandon gates (pipeline/*)."""
        from pipeline.cycle_abandon import should_persist
        from pipeline.synthetic_gate import is_cycle_synthetic

        ctx = SimpleNamespace(context_extras={"data_is_synthetic": True})
        assert is_cycle_synthetic(ctx) is True
        assert should_persist(ctx) is False

    def test_missing_rows_for_every_candidate_open_nothing(self, paper_env):
        broker = _FakeBroker(PRICES)
        report = _run(broker, rows={})
        assert report.ran
        assert _pipeline_rows(broker) == []

    def test_sleeve_trades_are_tagged_never_main_pipeline(self, paper_env):
        broker = _FakeBroker(PRICES)
        report = _run(broker)
        assert broker.submitted, "the happy path must trade for this isolation check to mean anything"
        assert all(i.strategy_id.startswith("rulearm/") for i in broker.submitted)
        assert all(i.strategy_id != "main_pipeline" for i in broker.submitted)
        assert _pipeline_rows(broker) == []
        assert any(s["orders"] for s in report.sleeves)

    def test_no_row_for_a_held_name_is_counted_in_the_state_file_not_sold(self, paper_env, monkeypatch, wall):
        from tests.test_rule_arm_sleeves import LATER, _at, _hold_rows, _seed

        broker = _FakeBroker(PRICES)
        _seed(broker)
        before = dict(_held(broker)[sid("A")])
        _at(monkeypatch, wall, LATER)
        rows = _hold_rows(PRICES, AAA=None)
        report = _run(broker, now=LATER, rows=rows, payload=None)
        assert _held(broker)[sid("A")] == before  # nothing sold on a missing row
        a = _sleeve(report, "A")
        assert "AAA" in a["held_no_row"] and a["holds"].get(ras.HOLD_NO_ROW, 0) >= 1
        state = json.loads((paper_env / ras.STATE_DIRNAME / ras.NO_ROW_FILENAME).read_text())
        assert "AAA" in state[sid("A")]

    def test_corrupt_no_row_file_does_not_break_the_cycle(self, paper_env, monkeypatch, wall):
        from tests.test_rule_arm_sleeves import LATER, _at, _hold_rows, _seed

        broker = _FakeBroker(PRICES)
        _seed(broker)
        path = paper_env / ras.STATE_DIRNAME / ras.NO_ROW_FILENAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{corrupt", encoding="utf-8")
        _at(monkeypatch, wall, LATER)
        report = _run(broker, now=LATER, rows=_hold_rows(PRICES, AAA=None), payload=None)
        assert report.ran
        assert "AAA" in _sleeve(report, "A")["held_no_row"]

    def test_capacity_lines_are_json_safe_after_a_degraded_cycle(self, paper_env, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("down")

        monkeypatch.setattr(ras, "_read_cycle_state", boom)
        _run(_FakeBroker(PRICES))
        for line in _capacity_lines(paper_env):
            json.dumps(line, allow_nan=False)
