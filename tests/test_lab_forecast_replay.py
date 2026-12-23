"""The F1/F2 replay runner (``scripts/lab_forecast_replay.py``): the date lock,
coverage-only, write-once, and the dividend-failure rule. Synthetic data only."""
from __future__ import annotations

import json
import sqlite3
from datetime import date

import numpy as np
import pandas as pd
import pytest

from scripts import lab_forecast_replay as rp
from validation import lab_forecast as lf

NAMES = ["AAA", "BBB", "CCC", "DDD"]
CONFIG = rp.ReplayConfig(data_start="2012-01-02", data_end="2016-12-30", first_year=2015, last_year=2016)
CALENDAR = pd.bdate_range(CONFIG.data_start, CONFIG.data_end)


class Bars:
    """An injected bar fetch that counts its calls."""

    def __init__(self):
        self.calls = 0

    def __call__(self, symbols, start, end, variant):
        self.calls += 1
        out = {}
        for i, s in enumerate(symbols):
            rng = np.random.default_rng(1000 + sum(map(ord, s)))
            days = CALENDAR[CALENDAR <= end]
            close = 100.0 * np.exp(np.cumsum(rng.standard_t(6, size=len(CALENDAR)) * 0.012))[: len(days)]
            out[s] = pd.DataFrame({"Close": close, "Volume": 1e6}, index=days)
        return out


def dividends(symbol, job=None):
    if symbol not in ("AAA", "BBB"):
        return []
    amount = 2.0 if symbol == "AAA" else 0.3
    return [{"date": str(d.date()), "dividend": amount} for d in CALENDAR[::63]]


@pytest.fixture
def args(tmp_path):
    db = tmp_path / "candidates.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE price_bars (symbol TEXT, date TEXT)")
        conn.executemany("INSERT INTO price_bars VALUES (?, '2016-01-04')", [(s,) for s in NAMES])
    return ["--db", str(db), "--output-dir", str(tmp_path / "out")]


def test_read_is_refused_before_its_date_and_nothing_is_loaded(args, capsys):
    bars = Bars()
    code = rp.main(["--read", *args], today=date(2027, 1, 14), fetch=bars, config=CONFIG)
    assert code == rp.EXIT_LOCKED and bars.calls == 0
    assert "2027-01-15" in capsys.readouterr().err


def test_the_registered_dates_are_the_defaults():
    cfg = rp.ReplayConfig()
    assert rp.READ_DATE == date(2027, 1, 15)
    assert (cfg.data_end, cfg.f1_first_origin, cfg.f2_first_origin) == ("2026-12-31", "2015-03-01", "2015-01-01")
    assert (cfg.first_year, cfg.last_year) == (2015, 2026)


def test_coverage_only_counts_without_fitting_or_writing(args, tmp_path, capsys, monkeypatch):
    def no_fit(*a, **k):
        raise AssertionError("coverage must not fit a model")

    monkeypatch.setattr(lf, "gjr_path", no_fit)
    code = rp.main(["--coverage-only", *args], today=date(2027, 1, 2), fetch=Bars(), config=CONFIG)
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["names"] == len(NAMES)
    assert out["name_origins"]["f1"] > 0 and out["name_origins"]["f2"] > 0
    assert not (tmp_path / "out" / "lab_studies").exists()


def test_a_read_is_written_once(args, tmp_path, monkeypatch):
    monkeypatch.setattr(lf, "MIN_GROUP_BANDS", 10)
    bars = Bars()
    code = rp.main(["--read", *args], today=rp.READ_DATE, fetch=bars, dividends_fetch=dividends, config=CONFIG)
    assert code == 0
    out = tmp_path / "out"
    f1 = json.loads(rp.frozen_path(out, "f1").read_text())
    f2 = json.loads(rp.frozen_path(out, "f2").read_text())
    main = f1["results"]["horizon_5"]
    assert main["n_origins"] > 50 and set(main["candidates"]) == {"har", "ewma", "blend"}
    assert f1["failed_names"] == {} and f1["fits"]["fits"] > 0
    bands = f2["results"]["horizon_10"]
    assert bands["n_rows"] > 100 and bands["D"] is not None
    assert {g for g, v in bands["groups"].items() if v["n"]} >= {"payer", "non_payer"}
    assert f2["results"]["horizon_30_exploratory"]["n_rows"] > 0

    before = rp.frozen_path(out, "f1").read_text()
    calls = bars.calls
    assert rp.main(["--read", *args], today=rp.READ_DATE, fetch=bars, config=CONFIG) == 0
    assert bars.calls == calls and rp.frozen_path(out, "f1").read_text() == before


def test_f2_is_not_frozen_on_a_failed_dividend_fetch(args, tmp_path, capsys):
    def flaky(symbol, job=None):
        return None if symbol == "CCC" else dividends(symbol)

    code = rp.main(["--read", *args], today=rp.READ_DATE, fetch=Bars(), dividends_fetch=flaky, config=CONFIG)
    out = tmp_path / "out"
    assert code == rp.EXIT_FAILED
    assert rp.frozen_path(out, "f1").exists() and not rp.frozen_path(out, "f2").exists()
    assert "CCC" in capsys.readouterr().err

    # Releasing the name lets F2 be read, and records it.
    code = rp.main(["--read", "--release-failed", "CCC", *args], today=rp.READ_DATE, fetch=Bars(),
                   dividends_fetch=flaky, config=CONFIG)
    assert code == 0
    assert json.loads(rp.frozen_path(out, "f2").read_text())["dividends"]["released"] == ["CCC"]
