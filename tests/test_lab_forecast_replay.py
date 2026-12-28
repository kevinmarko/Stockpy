"""The F1/F2 replay runner (``scripts/lab_forecast_replay.py``): the date lock,
coverage-only, write-once, and the dividend-failure rule. Synthetic data only."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date

import numpy as np
import pandas as pd
import pytest

from scripts import lab_forecast_replay as rp
from tests._lab_fit_reuse import reuse_identical_fits
from validation import lab_forecast as lf

# One worker for the file, so the fits one test made are there for the next.
pytestmark = pytest.mark.xdist_group("lab_forecast_replay")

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
def args(tmp_path, monkeypatch):
    reuse_identical_fits(monkeypatch)
    db = tmp_path / "candidates.db"
    with closing(sqlite3.connect(db)) as conn, conn:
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

    code = rp.main(["--coverage-only", "--with-dividends", *args], today=date(2027, 1, 2), fetch=Bars(),
                   dividends_fetch=lambda s, job=None: None if s == "CCC" else dividends(s), config=CONFIG)
    got = json.loads(capsys.readouterr().out)["dividends"]
    assert code == 0 and got["failed_names"] == ["CCC"] and got["names_with_a_dividend"] == 2
    assert got["rows"] > 0 and got["unreadable_rows"] == 0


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
    assert f1["failed_names"] == {} and f1["fits"]["fits"] > f2["fits"]["fits"] > 0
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


def _read(args, **kwargs):
    kwargs.setdefault("fetch", Bars())
    kwargs.setdefault("dividends_fetch", dividends)
    return rp.main(["--read", *args], today=rp.READ_DATE, config=CONFIG, **kwargs)


def test_both_studies_use_the_candidate_list_of_the_first_read(args, tmp_path):
    def broken(symbol, job=None):
        return None

    assert _read(args, dividends_fetch=broken) == rp.EXIT_FAILED  # F1 frozen, F2 not
    with closing(sqlite3.connect(args[1])) as conn, conn:
        conn.execute("INSERT INTO price_bars VALUES ('EEE', '2016-01-04')")
    assert _read(args) == 0
    f1, f2 = (json.loads(rp.frozen_path(tmp_path / "out", s).read_text()) for s in ("f1", "f2"))
    assert f1["data"]["candidates"] == f2["data"]["candidates"] == len(NAMES)
    assert f1["data"]["universe_sha"] == f2["data"]["universe_sha"]


def test_a_failed_attempt_does_not_fix_the_stock_list(args, tmp_path, capsys):
    wrong = tmp_path / "wrong.txt"
    wrong.write_text("AAA\nBBB\n")
    listed = ["--candidates-file", str(wrong)]
    assert _read(["--study", "f2", *listed, *args], dividends_fetch=lambda s, job=None: None) == rp.EXIT_FAILED
    assert rp.pinned_candidates(tmp_path / "out") is None
    assert _read(["--study", "f1", *args]) == 0
    assert rp.pinned_candidates(tmp_path / "out")["candidates"] == NAMES
    assert _read(["--study", "f2", *listed, *args]) == rp.EXIT_FAILED
    assert "differs from the list" in capsys.readouterr().err


def test_a_run_whose_garch_fits_all_failed_is_not_frozen(args, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(lf, "fit_gjr", lambda returns: None)
    assert _read(args) == rp.EXIT_FAILED
    assert not any(rp.frozen_path(tmp_path / "out", s).exists() for s in ("f1", "f2"))
    assert "fell back" in capsys.readouterr().err


def test_unreadable_or_empty_dividends_stop_f2_only(args, tmp_path, capsys):
    out = tmp_path / "out"
    assert _read(args, dividends_fetch=lambda s, job=None: [{"date": "2015-01-05"}] * 5) == rp.EXIT_FAILED
    assert rp.frozen_path(out, "f1").exists() and not rp.frozen_path(out, "f2").exists()
    assert "could not be read" in capsys.readouterr().err
    cache = ["--dividends-cache", str(tmp_path / "other.pkl")]
    assert _read([*args, *cache], dividends_fetch=lambda s, job=None: []) == rp.EXIT_FAILED
    assert "dividend on file" in capsys.readouterr().err and not rp.frozen_path(out, "f2").exists()


def test_a_flat_name_is_unscored_not_failed(args, tmp_path):
    class Flat(Bars):
        def __call__(self, symbols, start, end, variant):
            out = super().__call__(symbols, start, end, variant)
            if "DDD" in out:
                out["DDD"]["Close"] = 50.0
            return out

    # One flat name of four also pushes the fallback share up; allow it here.
    with pytest.MonkeyPatch.context() as m:
        m.setattr(rp, "MAX_FALLBACK_SHARE", 1.0)
        assert _read(args, fetch=Flat()) == 0
    f1 = json.loads(rp.frozen_path(tmp_path / "out", "f1").read_text())
    assert f1["failed_names"] == {} and f1["unscored_names"] == ["DDD"]


def test_a_name_whose_dividends_loaded_cannot_be_released(args, tmp_path, capsys):
    assert _read(["--release-failed", "AAA", *args]) == 0
    assert "AAA" in capsys.readouterr().err
    f2 = json.loads(rp.frozen_path(tmp_path / "out", "f2").read_text())
    assert f2["dividends"]["released"] == []


def test_a_missing_exclusion_file_and_a_second_run_are_refused(args, tmp_path, capsys):
    import fcntl

    bars = Bars()
    assert _read(["--exclude-file", str(tmp_path / "typo.txt"), *args], fetch=bars) == rp.EXIT_FAILED
    lock = tmp_path / "out" / "lab_forecast_cache" / "read.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert _read(args, fetch=bars) == rp.EXIT_FAILED
    assert bars.calls == 0 and "another read is running" in capsys.readouterr().err


def test_only_origins_that_can_matter_are_refitted_and_the_scored_rows_are_unchanged():
    n = 1500
    dates = pd.bdate_range("2012-01-02", periods=n)
    closes = 100.0 * np.exp(np.cumsum(np.random.default_rng(5).standard_t(6, n) * 0.012))
    every = list(range(300, n - 5, 5))
    years = [2014, 2017]
    some = rp.needed_origins(every, dates, years)
    assert len(some) < len(every)
    rows = []
    for at in (every, some):
        table = lf.f1_symbol(closes, dates, at, 5, lf.gjr_origin_path(closes, dates, at))
        rows.append(table[table["date"].dt.year.isin(years)].reset_index(drop=True))
    pd.testing.assert_frame_equal(rows[0], rows[1], check_exact=True)
    assert rp.needed_origins(every, dates, [2030]) == []
