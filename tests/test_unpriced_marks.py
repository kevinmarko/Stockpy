"""Unpriced paper marks: execution/unpriced_marks.py, the paper store's
AccountSnapshot unpriced fields, and the start-of-day equity rule.

2026-11-30: a few illiquid holdings (~0.3% of a ~$995k paper account) had no
live quote, and every main_pipeline paper BUY was blocked all day: the size
and heat checks failed closed on ANY estimated mark and start-of-day equity
was never recorded (every writer refused a book with an estimated mark), so
the daily loss check failed closed too
(docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md). The gate side
is in tests/test_risk_gate_unpriced_marks.py.
"""

from __future__ import annotations

import dataclasses
import json
import math
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import data.paper_account_store as pas
from data.paper_account_store import PaperAccountStore
from execution import start_of_day_equity as sod
from execution import unpriced_marks as um
from execution.broker_base import AccountSnapshot, PositionSnapshot

MORNING = datetime(2026, 11, 30, 14, 45, tzinfo=timezone.utc)   # 09:45 ET
AFTERNOON = datetime(2026, 11, 30, 19, 0, tzinfo=timezone.utc)  # 14:00 ET, same session


def _acct(equity=100_000.0, **kw) -> AccountSnapshot:
    return AccountSnapshot(equity=equity, cash=equity, buying_power=equity, **kw)


def _pos(symbol, qty=10.0, avg=10.0, upl=0.0, est=False, mv=None, sid="main_pipeline"):
    return PositionSnapshot(
        symbol=symbol, qty=qty, avg_entry_price=avg,
        market_value=qty * avg + upl if mv is None else mv,
        unrealized_pl=upl, strategy_id=sid, mark_is_estimated=est,
    )


# ---------------------------------------------------------------------------
# unpriced_exposure
# ---------------------------------------------------------------------------


class TestUnpricedExposure:
    def test_nothing_unpriced(self):
        exp = um.unpriced_exposure(_acct(), [_pos("AAA")])
        assert exp.any is False and exp.measurable is True
        assert exp.ledger_value == 0.0 and exp.context_value == 0.0 and exp.symbols == ()

    def test_default_account_and_no_positions_is_nothing(self):
        # Every non-paper source (Robinhood queue, flatten proposals) builds
        # AccountSnapshot with the defaults.
        exp = um.unpriced_exposure(AccountSnapshot(equity=5.0, cash=0.0, buying_power=0.0), [])
        assert exp.any is False

    def test_value_from_positions_when_account_reports_nothing(self):
        # An older AccountSnapshot (no unpriced fields) + flagged positions.
        exp = um.unpriced_exposure(_acct(), [_pos("AAA"), _pos("ZZZ", qty=30, avg=10, est=True)])
        assert exp.any and exp.measurable
        assert exp.ledger_value == pytest.approx(300.0)
        assert exp.context_value == pytest.approx(300.0)
        assert exp.symbols == ("ZZZ",)
        assert exp.fraction == pytest.approx(0.003)
        assert exp.priced_equity == pytest.approx(99_700.0)

    def test_two_scopes_take_the_larger_ledger_value(self):
        # The account (whole ledger, one marking) and the context positions
        # (a subset, another marking) flag DIFFERENT names.
        acct = _acct(mark_is_estimated=True, unpriced_value=400.0, unpriced_symbols=("FUNR", "CRAC"))
        exp = um.unpriced_exposure(acct, [_pos("STLY", qty=10, avg=25, est=True)])
        assert exp.symbols == ("CRAC", "FUNR", "STLY")
        assert exp.context_value == pytest.approx(250.0)
        assert exp.ledger_value == pytest.approx(400.0)  # max(400, 250)
        acct2 = dataclasses.replace(acct, unpriced_value=100.0)
        exp2 = um.unpriced_exposure(acct2, [_pos("STLY", qty=10, avg=25, est=True)])
        assert exp2.ledger_value == pytest.approx(250.0)  # max(100, 250)

    def test_context_cost_uses_the_larger_of_cost_and_market_value(self):
        exp = um.unpriced_exposure(_acct(), [_pos("ZZZ", qty=10, avg=10, est=True, mv=120.0)])
        assert exp.context_value == pytest.approx(120.0)

    def test_account_flagged_without_value_is_unmeasurable(self):
        exp = um.unpriced_exposure(_acct(mark_is_estimated=True, unpriced_symbols=("ZZZ",)), [])
        assert exp.any and not exp.measurable
        assert exp.ledger_value is None and exp.priced_equity is None

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0])
    def test_non_finite_or_negative_account_value_is_unmeasurable(self, bad):
        exp = um.unpriced_exposure(_acct(mark_is_estimated=True, unpriced_value=bad,
                                         unpriced_symbols=("ZZZ",)), [])
        assert exp.any and not exp.measurable

    def test_non_finite_value_without_flag_is_still_unmeasurable(self):
        exp = um.unpriced_exposure(_acct(unpriced_value=float("nan")), [])
        assert exp.any and not exp.measurable

    @pytest.mark.parametrize("field,value", [("qty", float("nan")), ("avg_entry_price", float("inf"))])
    def test_non_finite_flagged_position_is_unmeasurable(self, field, value):
        p = dataclasses.replace(_pos("ZZZ", est=True), **{field: value})
        exp = um.unpriced_exposure(_acct(), [p])
        assert exp.any and not exp.measurable

    def test_short_is_flagged_from_either_scope(self):
        assert um.unpriced_exposure(_acct(), [_pos("ZZZ", qty=-5, est=True)]).has_short
        acct = _acct(mark_is_estimated=True, unpriced_value=50.0, unpriced_symbols=("SPY",),
                     unpriced_has_short=True)
        assert um.unpriced_exposure(acct, []).has_short

    def test_equity_not_finite_leaves_fraction_unknown(self):
        exp = um.unpriced_exposure(_acct(equity=float("nan")), [_pos("ZZZ", est=True)])
        assert exp.any and exp.equity is None and exp.fraction is None


class TestExposureBlockReason:
    def test_within_limit_writes_down(self):
        exp = um.unpriced_exposure(_acct(), [_pos("ZZZ", qty=30, avg=10, est=True)])  # 0.3%
        assert um.exposure_block_reason(exp, 0.005) is None

    def test_equal_to_limit_passes_and_over_blocks(self):
        at = um.unpriced_exposure(_acct(), [_pos("ZZZ", qty=50, avg=10, est=True)])  # 0.5%
        assert um.exposure_block_reason(at, 0.005) is None
        over = um.unpriced_exposure(_acct(), [_pos("ZZZ", qty=50.1, avg=10, est=True)])
        reason = um.exposure_block_reason(over, 0.005)
        assert reason and "ZZZ" in reason and "no live mark" in reason and "0.50%" in reason

    @pytest.mark.parametrize("exp_kwargs,needle", [
        ({"account": _acct(mark_is_estimated=True, unpriced_symbols=("ZZZ",)), "positions": []},
         "cannot be measured"),
        ({"account": _acct(), "positions": [_pos("ZZZ", qty=-1, est=True)]}, "SHORT"),
        ({"account": _acct(equity=0.0), "positions": [_pos("ZZZ", est=True)]}, "finite number > 0"),
        ({"account": None, "positions": [_pos("ZZZ", est=True)]}, "finite number > 0"),
    ])
    def test_fail_closed_cases(self, exp_kwargs, needle):
        exp = um.unpriced_exposure(exp_kwargs["account"], exp_kwargs["positions"])
        reason = um.exposure_block_reason(exp, 0.005)
        assert reason and needle in reason and "failing closed" in reason

    @pytest.mark.parametrize("limit", [float("nan"), None, -0.1, "x"])
    def test_unusable_limit_fails_closed(self, limit):
        exp = um.unpriced_exposure(_acct(), [_pos("ZZZ", est=True)])
        assert um.exposure_block_reason(exp, limit)

    def test_nothing_unpriced_never_blocks(self):
        exp = um.unpriced_exposure(_acct(), [_pos("AAA")])
        assert um.exposure_block_reason(exp, float("nan")) is None


# ---------------------------------------------------------------------------
# Start-of-day helpers
# ---------------------------------------------------------------------------


class TestSodEquityToRecord:
    def test_fully_priced_records_equity(self):
        assert um.sod_equity_to_record(_acct(), [_pos("AAA")], 0.005) == 100_000.0

    def test_within_limit_records_reported_equity_not_e_minus_u(self):
        # E, not E - U: see the helper's docstring.
        assert um.sod_equity_to_record(_acct(), [_pos("ZZZ", qty=30, avg=10, est=True)], 0.005) == 100_000.0

    def test_lab_ledger_shape(self):
        # The lab ledger: $100,000, $5,000 per arm; one arm's $200 holding unpriced.
        acct = _acct(mark_is_estimated=True, unpriced_value=200.0, unpriced_symbols=("XYZ",))
        lab_pos = [_pos("XYZ", qty=20, avg=10, est=True, sid="lab/g1/a1")]
        assert um.sod_equity_to_record(acct, lab_pos, 0.005) == 100_000.0

    @pytest.mark.parametrize("acct,positions", [
        (_acct(), [_pos("ZZZ", qty=60, avg=10, est=True)]),                  # 0.6% > 0.5%
        (_acct(), [_pos("ZZZ", qty=-1, est=True)]),                           # short
        (_acct(mark_is_estimated=True, unpriced_symbols=("ZZZ",)), []),       # unmeasurable
    ])
    def test_refuses(self, acct, positions):
        assert um.sod_equity_to_record(acct, positions, 0.005) is None

    def test_no_account(self):
        assert um.sod_equity_to_record(None, [], 0.005) is None


class TestRepricedGain:
    def test_gain_of_a_name_now_priced_above_cost(self):
        assert um.repriced_gain(("ZZZ",), [_pos("ZZZ", upl=40.0), _pos("AAA", upl=99.0)]) == 40.0

    def test_loss_and_still_unpriced_add_nothing(self):
        assert um.repriced_gain(("ZZZ", "YYY"), [_pos("ZZZ", upl=-40.0), _pos("YYY", est=True)]) == 0.0

    def test_unreadable_pnl_is_none(self):
        assert um.repriced_gain(("ZZZ",), [_pos("ZZZ", upl=float("nan"))]) is None

    def test_nothing_recorded_unpriced(self):
        assert um.repriced_gain((), [_pos("ZZZ", upl=float("nan"))]) == 0.0


class TestForRiskGate:
    def test_records_with_unpriced_symbols_within_limit(self, tmp_path):
        acct = _acct(mark_is_estimated=True, unpriced_value=300.0, unpriced_symbols=("FUNR",))
        got = sod.for_risk_gate(acct, [_pos("FUNR", qty=30, avg=10, est=True)], MORNING,
                                output_dir=tmp_path, max_fraction=0.005)
        assert got == 100_000.0
        doc = json.loads((tmp_path / sod.FILENAME).read_text())
        assert doc["equity"] == 100_000.0 and doc["unpriced_symbols"] == ["FUNR"]

    def test_fully_priced_records_an_empty_list(self, tmp_path):
        assert sod.for_risk_gate(_acct(), [_pos("AAA")], MORNING, output_dir=tmp_path,
                                 max_fraction=0.005) == 100_000.0
        assert json.loads((tmp_path / sod.FILENAME).read_text())["unpriced_symbols"] == []

    def test_over_limit_does_not_record_but_reads(self, tmp_path):
        over = [_pos("ZZZ", qty=600, avg=10, est=True)]  # 6% of equity
        assert sod.for_risk_gate(_acct(), over, MORNING, output_dir=tmp_path, max_fraction=0.005) is None
        assert not (tmp_path / sod.FILENAME).exists()
        sod.record_if_new_session(99_000.0, MORNING, output_dir=tmp_path)
        assert sod.for_risk_gate(_acct(), over, AFTERNOON, output_dir=tmp_path,
                                 max_fraction=0.005) == 99_000.0

    def test_record_false_only_reads(self, tmp_path):
        assert sod.for_risk_gate(_acct(), [], MORNING, output_dir=tmp_path, record=False,
                                 max_fraction=0.005) is None
        assert not (tmp_path / sod.FILENAME).exists()

    def test_synthetic_never_writes(self, tmp_path):
        assert sod.for_risk_gate(_acct(), [], MORNING, output_dir=tmp_path, synthetic=True,
                                 max_fraction=0.005) is None
        assert not (tmp_path / sod.FILENAME).exists()

    def test_gain_adjustment_for_a_name_unpriced_at_the_start(self, tmp_path):
        # 09:45: FUNR unpriced, recorded at cost inside E = 100,000.
        acct = _acct(mark_is_estimated=True, unpriced_value=300.0, unpriced_symbols=("FUNR",))
        sod.for_risk_gate(acct, [_pos("FUNR", qty=30, avg=10, est=True)], MORNING,
                          output_dir=tmp_path, max_fraction=0.005)
        # 14:00: FUNR priced at $15 (+$150 vs cost): treated as a pre-open gain.
        later = [_pos("FUNR", qty=30, avg=10, upl=150.0)]
        got = sod.for_risk_gate(_acct(equity=100_150.0), later, AFTERNOON, output_dir=tmp_path,
                                max_fraction=0.005)
        assert got == pytest.approx(100_150.0)
        # Below cost: no adjustment (the loss already counts against the day).
        lower = [_pos("FUNR", qty=30, avg=10, upl=-60.0)]
        assert sod.for_risk_gate(_acct(), lower, AFTERNOON, output_dir=tmp_path,
                                 max_fraction=0.005) == pytest.approx(100_000.0)

    def test_unreadable_pnl_of_a_repriced_name_is_missing(self, tmp_path):
        acct = _acct(mark_is_estimated=True, unpriced_value=300.0, unpriced_symbols=("FUNR",))
        sod.for_risk_gate(acct, [_pos("FUNR", qty=30, avg=10, est=True)], MORNING,
                          output_dir=tmp_path, max_fraction=0.005)
        bad = [_pos("FUNR", qty=30, avg=10, upl=float("nan"))]
        assert sod.for_risk_gate(_acct(), bad, AFTERNOON, output_dir=tmp_path,
                                 max_fraction=0.005) is None

    def test_old_format_file_behaves_as_before(self, tmp_path):
        # Written before 2026-11-30: no unpriced_symbols field -> no adjustment.
        (tmp_path / sod.FILENAME).write_text(json.dumps(
            {"session_date": "2026-11-30", "equity": 95_000.0, "recorded_at": MORNING.isoformat()}))
        assert sod.get_record(AFTERNOON, output_dir=tmp_path) == {
            "equity": 95_000.0, "unpriced_symbols": ()}
        got = sod.for_risk_gate(_acct(), [_pos("FUNR", upl=500.0)], AFTERNOON, output_dir=tmp_path,
                                max_fraction=0.005)
        assert got == 95_000.0

    @pytest.mark.parametrize("raw", ["FUNR", [1, 2], {"a": 1}])
    def test_unreadable_unpriced_symbols_reads_as_missing(self, tmp_path, raw):
        (tmp_path / sod.FILENAME).write_text(json.dumps(
            {"session_date": "2026-11-30", "equity": 95_000.0, "unpriced_symbols": raw}))
        assert sod.get_record(AFTERNOON, output_dir=tmp_path) is None
        assert sod.get(AFTERNOON, output_dir=tmp_path) is None

    def test_lab_ledger_uses_its_own_file(self, tmp_path):
        acct = _acct(mark_is_estimated=True, unpriced_value=200.0, unpriced_symbols=("XYZ",))
        got = sod.for_risk_gate(acct, [_pos("XYZ", qty=20, avg=10, est=True, sid="lab/g/a")], MORNING,
                                output_dir=tmp_path, ledger="lab", max_fraction=0.005)
        assert got == 100_000.0
        assert (tmp_path / sod.LEDGER_FILENAMES["lab"]).exists()
        assert not (tmp_path / sod.FILENAME).exists()

    def test_default_limit_is_the_setting(self, tmp_path, monkeypatch):
        from settings import settings

        monkeypatch.setattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.001)
        pos = [_pos("ZZZ", qty=30, avg=10, est=True)]  # 0.3% > 0.1%
        assert sod.for_risk_gate(_acct(), pos, MORNING, output_dir=tmp_path) is None
        monkeypatch.setattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.005)
        assert sod.for_risk_gate(_acct(), pos, MORNING, output_dir=tmp_path) == 100_000.0

    def test_unknown_ledger_raises(self, tmp_path):
        with pytest.raises(ValueError):
            sod.for_risk_gate(_acct(), [], MORNING, output_dir=tmp_path, ledger="nope")


# ---------------------------------------------------------------------------
# Paper store: AccountSnapshot unpriced fields
# ---------------------------------------------------------------------------


@pytest.fixture
def store():
    return PaperAccountStore(db_url="sqlite:///:memory:")


class TestPaperStoreUnpricedFields:
    def test_fields_from_the_same_marking(self, store):
        with patch.object(pas, "_fetch_stock_prices", return_value={"AAPL": 160.0}):
            store.apply_fill("b1", "AAPL", "buy", 10.0, 150.0)
            store.apply_fill("b2", "FUNR", "buy", 30.0, 10.0)
            store.apply_fill("b3", "CRAC", "buy", 4.0, 25.0, strategy_id="module/momentum")
            acct = store.get_account()
            acct2, positions = store.get_account_and_positions()
        for a in (acct, acct2):
            assert a.mark_is_estimated is True
            assert a.unpriced_symbols == ("CRAC", "FUNR")
            assert a.unpriced_value == pytest.approx(30 * 10.0 + 4 * 25.0)
            assert a.unpriced_has_short is False
        assert acct2.equity == pytest.approx(acct.equity)
        assert {p.symbol for p in positions if p.mark_is_estimated} == {"CRAC", "FUNR"}

    def test_fully_priced_reports_zero(self, store):
        with patch.object(pas, "_fetch_stock_prices", return_value={"AAPL": 160.0}):
            store.apply_fill("b1", "AAPL", "buy", 10.0, 150.0)
            acct = store.get_account()
            acct2, _ = store.get_account_and_positions()
        for a in (acct, acct2):
            assert a.mark_is_estimated is False
            assert a.unpriced_value == 0.0 and a.unpriced_symbols == () and a.unpriced_has_short is False

    def test_no_positions_reports_zero(self, store):
        acct = store.get_account()
        acct2, _ = store.get_account_and_positions()
        assert acct.unpriced_value == 0.0 and acct2.unpriced_value == 0.0
        assert not acct.mark_is_estimated and not acct2.mark_is_estimated

    def test_unpriced_short_is_flagged(self, store):
        with patch.object(pas, "_fetch_stock_prices", return_value={}):
            assert store.apply_fill("s1", "SPY", "sell", 2.0, 500.0, allow_short=True,
                                    strategy_id="macd-trend/MACD_LongShort")
            acct = store.get_account()
        assert acct.unpriced_has_short is True and acct.unpriced_symbols == ("SPY",)
        assert acct.unpriced_value == pytest.approx(1000.0)

    def test_non_finite_row_makes_value_unmeasurable(self, store):
        from types import SimpleNamespace

        rows = [SimpleNamespace(symbol="ZZZ", qty=float("nan"), avg_entry_price=10.0)]
        fields = pas._unpriced_exposure_fields(rows, {"ZZZ": 10.0}, ["ZZZ"])
        assert fields["unpriced_value"] is None and fields["unpriced_symbols"] == ("ZZZ",)

    def test_value_is_derived_from_the_call_not_the_attribute(self, store, monkeypatch):
        """Amendment 5: the unpriced list comes with the prices it describes.
        A stale/raced ``last_unpriced_symbols`` must not change the account."""
        with patch.object(pas, "_fetch_stock_prices", return_value={}):
            store.apply_fill("b1", "FUNR", "buy", 30.0, 10.0)
        real = PaperAccountStore._resolve_position_prices

        def racing(self, positions):
            prices = real(self, positions)
            self.last_unpriced_symbols = []  # another thread's call replaced it
            return prices

        monkeypatch.setattr(PaperAccountStore, "_resolve_position_prices", racing)
        with patch.object(pas, "_fetch_stock_prices", return_value={}):
            acct = store.get_account()
            acct2, positions = store.get_account_and_positions()
        for a in (acct, acct2):
            assert a.mark_is_estimated is True and a.unpriced_symbols == ("FUNR",)
            assert a.unpriced_value == pytest.approx(300.0)
        assert positions[0].mark_is_estimated is True

    def test_plain_dict_double_falls_back_to_the_attribute(self, store, monkeypatch):
        with patch.object(pas, "_fetch_stock_prices", return_value={}):
            store.apply_fill("b1", "FUNR", "buy", 30.0, 10.0)

        def no_mark(self, positions):
            self.last_unpriced_symbols = [p.symbol for p in positions]
            return {p.symbol.upper(): float(p.avg_entry_price) for p in positions}

        monkeypatch.setattr(PaperAccountStore, "_resolve_position_prices", no_mark)
        acct = store.get_account()
        assert acct.unpriced_symbols == ("FUNR",) and acct.unpriced_value == pytest.approx(300.0)
        assert math.isfinite(acct.equity)
