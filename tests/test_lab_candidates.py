"""Tests for validation/lab_candidates.py and scripts/lab_candidate_compare.py. Synthetic bars only."""
from __future__ import annotations

import json
from datetime import date

import numpy as np
import pandas as pd
import pytest

from scripts import lab_candidate_compare as cmp
from scripts.build_lab_universe import UniverseRule
from validation import lab_books as lb
from validation import lab_candidates as lc

RULE = UniverseRule(size=50, window=60, min_coverage=0.9)


class NoCost:
    def calculate_cost(self, side, shares, price, **_):
        return {"total_bps": 0.0}


def _row(sym, ending="trading", ended=None, listed=2010):
    return lc.DatedCandidate(sym, sym, listed, ending, date.fromisoformat(ended) if ended else None)


def _data(cal, names, last=None):
    """Flat $20 prices; ``last[name]`` is the final real bar, zero-volume padding after it."""
    close = pd.DataFrame(20.0, index=cal, columns=names)
    vol = pd.DataFrame(1e6, index=cal, columns=names)
    for s, d in (last or {}).items():
        vol.loc[vol.index > pd.Timestamp(d), s] = 0.0
    return {"adj_close": close.copy(), "raw_close": close.copy(), "raw_volume": vol, "end": "x"}


CAL = pd.bdate_range("2015-06-01", "2017-06-30")


def _universe(data, signals):
    return lb.pit_universe(data["raw_close"], data["raw_volume"], CAL, signals, rule=RULE)[0]


def test_committed_list_parses_and_covers_departures_from_2016_only():
    rows, sha = lc.read_dated_candidates()
    assert len(sha) == 64 and len(rows) > 150
    assert all(r.ended is None or r.ended >= date(2016, 1, 1) for r in rows)
    failed = {r.symbol for r in rows if r.ending == lc.FAILED}
    assert {"SIVB", "FRC", "DNR", "BBBY"} <= failed
    # Another company or already followed under a new name: never listed as its old self.
    assert not {"AA", "ACT", "ALTR", "UA"} & {r.symbol for r in rows}


@pytest.mark.parametrize("line", [
    "A,x,2010,trading,2016-02-01", "A,x,2010,failed,", "A,x,2010,merged,2016-02-01", ",x,2010,trading,",
    "A,x,2010,trading,\nA,x,2010,trading,"])
def test_a_bad_row_refuses_the_whole_list(tmp_path, line):
    p = tmp_path / "c.csv"
    p.write_text(f"# c\nsymbol,company,first_listed,ending,ended\n{line}\n")
    with pytest.raises(ValueError):
        lc.read_dated_candidates(p)


def test_a_failure_costs_the_holder_everything_once_and_a_takeover_nothing():
    data = _data(CAL, ["SPY", "BUST", "SOLD"], {"BUST": "2016-05-10", "SOLD": "2016-05-10"})
    out, rep = lc.apply_dated_candidates(
        data, [_row("BUST", "failed", "2016-05-12"), _row("SOLD", "taken_over", "2016-05-12")], CAL, rule=RULE)
    assert rep["used"]["BUST"]["booked_loss_on"] == "2016-05-11"
    assert "booked_loss_on" not in rep["used"]["SOLD"]
    fill = pd.Timestamp("2016-05-02")
    book = lb.simulate_book("b", out["adj_close"], {fill: {"BUST": 0.25, "SOLD": 0.25, "SPY": 0.5}}, NoCost())
    r = book.gross_returns.dropna()
    assert r.loc["2016-05-11"] == pytest.approx(-0.25)
    assert r.drop(pd.Timestamp("2016-05-11")).abs().max() == 0.0


def test_the_loss_day_is_never_visible_to_the_universe_or_buyable():
    data = _data(CAL, ["SPY", "BUST"], {"BUST": "2016-05-10"})
    out, _ = lc.apply_dated_candidates(data, [_row("BUST", "failed", "2016-05-10")], CAL, rule=RULE)
    assert out["raw_close"]["BUST"].loc["2016-05-11":].isna().all()
    book = lb.simulate_book("b", out["adj_close"], {pd.Timestamp("2016-05-11"): {"BUST": 0.5, "SPY": 0.5}}, NoCost())
    assert book.unfillable == 1


def test_a_reused_ticker_is_rejected_not_trimmed():
    data = _data(CAL, ["SPY", "BBBY", "OLD"], {"OLD": "2016-01-05"})
    out, rep = lc.apply_dated_candidates(
        data, [_row("BBBY", "failed", "2016-05-10"), _row("OLD", "taken_over", "2016-05-10"), _row("NONE")],
        CAL, rule=RULE)
    assert set(rep["rejected"]) == {"BBBY", "OLD"} and rep["no_bars"] == ["NONE"]
    assert rep["counts"] == {"used": 0, "rejected": 2, "no_bars": 1}
    assert list(out["adj_close"].columns) == ["SPY"]


def test_a_name_marked_trading_whose_bars_stopped_is_rejected():
    data = _data(CAL, ["SPY", "GONE"], {"GONE": "2016-05-10"})
    _, rep = lc.apply_dated_candidates(data, [_row("GONE")], CAL, rule=RULE)
    assert "still trading" in rep["rejected"]["GONE"]


def test_a_name_joins_only_from_the_january_it_was_first_listed():
    data = _data(CAL, ["SPY", "LATE", "EARLY"])
    out, rep = lc.apply_dated_candidates(data, [_row("LATE", listed=2017), _row("EARLY")], CAL, rule=RULE)
    eligible = pd.Timestamp(rep["used"]["LATE"]["eligible_from"])
    assert eligible == pd.Timestamp("2017-01-10")
    before = CAL[CAL < eligible][-1]
    u = _universe(out, [pd.Timestamp("2016-06-30"), before, eligible])
    assert "EARLY" in u[pd.Timestamp("2016-06-30")]
    assert "LATE" not in u[before] and "LATE" in u[eligible]


def test_bars_after_a_day_never_change_the_universe_on_that_day():
    data = _data(CAL, ["SPY", "BUST", "OK"], {"BUST": "2016-05-10"})
    rows = [_row("BUST", "failed", "2016-05-10"), _row("OK")]
    sig = [pd.Timestamp("2016-03-31"), pd.Timestamp("2016-04-29")]
    base = _universe(lc.apply_dated_candidates(data, rows, CAL, rule=RULE)[0], sig)
    hit = {k: (v.copy() if isinstance(v, pd.DataFrame) else v) for k, v in data.items()}
    rng = np.random.default_rng(0)
    for k in ("adj_close", "raw_close"):
        f = hit[k]
        f.loc["2016-05-02":] *= rng.uniform(0.1, 3.0, f.loc["2016-05-02":].shape)
    out = lc.apply_dated_candidates(hit, rows, CAL, rule=RULE)[0]
    assert _universe(out, sig) == base
    pd.testing.assert_frame_equal(out["adj_close"].loc[:"2016-04-29"], data["adj_close"].loc[:"2016-04-29"])


def test_current_names_and_the_input_are_never_touched():
    data = _data(CAL, ["SPY", "HAVE", "BUST"], {"HAVE": "2016-05-10", "BUST": "2016-05-10"})
    want = {k: data[k].copy() for k in ("adj_close", "raw_close", "raw_volume")}
    out, rep = lc.apply_dated_candidates(
        data, [_row("HAVE", "failed", "2016-05-10"), _row("BUST", "failed", "2016-05-10")], CAL, rule=RULE,
        already_followed=["have"])
    assert set(rep["used"]) == {"BUST"}
    for k, f in want.items():
        pd.testing.assert_frame_equal(data[k], f)
        pd.testing.assert_series_equal(out[k]["HAVE"], f["HAVE"])


def test_compare_measures_the_flattery_of_leaving_a_failure_out():
    data = _data(CAL, ["SPY", "A", "B", "C", "BUST"], {"BUST": "2016-05-10"})
    rep = cmp.compare(data, ["A", "B", "C"], [_row("BUST", "failed", "2016-05-10")], {"SPY"}, None, NoCost(), RULE)
    assert rep["current_mean_annual"] == pytest.approx(0.0)
    days = rep["fuller"]["days"]
    assert rep["flattery_mean_annual"] == pytest.approx(0.25 * 252 / days)
    assert rep["flattery_by_year"]["2016"] > 0 and rep["flattery_by_year"]["2017"] == pytest.approx(0.0)


def test_main_measures_once_and_writes_the_seed_list(tmp_path, monkeypatch, capsys):
    names = tmp_path / "s.txt"
    assert cmp.main(["--write-symbols", str(names)]) == 0
    assert "SIVB" in names.read_text().split()
    done = tmp_path / "lab_candidates" / "equal_weight_compare.json"
    done.parent.mkdir()
    done.write_text(json.dumps({"kept": 1}))
    monkeypatch.setattr(cmp, "read_bars", lambda *a, **k: pytest.fail("re-ran a finished measurement"))
    assert cmp.main(["--output-dir", str(tmp_path)]) == 0
    assert json.loads(done.read_text()) == {"kept": 1}


def test_names_only_checks_the_list_without_computing_or_writing_a_return(tmp_path, monkeypatch, capsys):
    rows = [_row("BUST", "failed", "2016-05-10"), _row("REUSED", "taken_over", "2016-05-10")]
    data = _data(CAL, ["SPY", "BUST", "REUSED"], {"BUST": "2016-05-10"})
    monkeypatch.setattr(cmp.lab_candidates, "read_dated_candidates", lambda p: (rows, "0" * 64))
    monkeypatch.setattr(cmp, "read_bars", lambda symbols, *a: data)
    monkeypatch.setattr(cmp, "compare", lambda *a, **k: pytest.fail("computed a return"))
    assert cmp.main(["--names-only", "--output-dir", str(tmp_path)]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert set(rep["used"]) == {"BUST"} and set(rep["rejected"]) == {"REUSED"}
    assert list(tmp_path.iterdir()) == []


def test_no_registered_study_reads_the_dated_list():
    from pathlib import Path

    root = Path(lc.__file__).resolve().parent.parent
    for rel in ("scripts/lab_backtest.py", "scripts/lab_scheduler.py", "scripts/lab_sleeve_build.py",
                "scripts/lab_forecast_replay.py", "validation/lab_vol_shadow.py"):
        assert "lab_candidates." not in (root / rel).read_text(encoding="utf-8").replace("lab_candidates.txt", ""), rel
