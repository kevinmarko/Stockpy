"""L10 (insider purchase and selling counts) coverage-only pass:
validation/lab_insider.py and scripts/lab_backtest.py --study l10 --coverage-only.

Synthetic exports and bars only: no network, no database for the export, no
return anywhere (docs/experiments/l10_insider.md)."""
from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import lab_backtest as bt
from tests.test_lab_backtest import N_NAMES, FakeHarness, _sha, env  # noqa: F401  (env is a fixture)
from validation import lab_insider as li

REPO = Path(__file__).resolve().parent.parent
NAN = float("nan")
COLUMNS = ("symbol", "year", "quarter", "acquired_transactions", "disposed_transactions", "acquired_disposed_ratio",
           "total_acquired", "total_disposed", "total_purchases", "total_sales", "source", "fetched_at", "cik")


def row(symbol, year, quarter, purchases, sales, source="fmp", fetched="2026-08-12T10:00:00+00:00"):
    return {"symbol": symbol, "year": float(year), "quarter": float(quarter), "total_purchases": purchases,
            "total_sales": sales, "source": source,
            "fetched_at": pd.Timestamp(fetched) if fetched else pd.NaT}


def frame(*rows):
    return pd.DataFrame(list(rows), columns=["symbol", "year", "quarter", "total_purchases", "total_sales",
                                             "source", "fetched_at"])


def write_csv(path: Path, rows) -> Path:
    lines = [",".join(COLUMNS)]
    for r in rows:
        cells = {c: "" for c in COLUMNS}
        cells.update({k: ("" if v is None else str(v)) for k, v in r.items()})
        lines.append(",".join(cells[c] for c in COLUMNS))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# 2016-05-16 is the first session on or after 2016-03-31 + 45 days (2016-05-15, a Sunday);
# 2016-08-15 is the first on or after 2016-06-30 + 45 days (2016-08-14, a Sunday).
T1, T2 = pd.Timestamp("2016-05-16"), pd.Timestamp("2016-08-15")


# ---------------------------------------------------------------------------
# Quarters, rebalance days
# ---------------------------------------------------------------------------

def test_usable_quarter_is_the_newest_with_end_plus_45_on_or_before_the_date():
    assert li.quarter_label(li.usable_quarter("2016-05-15")) == "2016Q1"  # 03-31 + 45d is exactly 05-15
    assert li.quarter_label(li.usable_quarter("2016-05-14")) == "2015Q4"
    assert li.quarter_label(li.usable_quarter("2016-08-14")) == "2016Q2"
    assert li.quarter_label(li.usable_quarter("2017-02-14")) == "2016Q4"  # 12-31 + 45d = 02-14
    assert li.quarter_label(li.usable_quarter("2017-02-13")) == "2016Q3"


def test_rebalance_days_are_the_first_session_on_or_after_quarter_end_plus_45():
    cal = pd.bdate_range("2016-01-01", "2016-12-30")
    days = li.rebalance_days(cal)
    assert [d.strftime("%Y-%m-%d") for d in days] == ["2016-02-15", "2016-05-16", "2016-08-15", "2016-11-14"]
    # 2016-02-14 (a Sunday) -> Monday; the final session never rebalances (no trade day after it).
    assert li.rebalance_days(pd.bdate_range("2016-01-01", "2016-05-16")) == [pd.Timestamp("2016-02-15")]
    assert li.rebalance_days(cal, start=pd.Timestamp("2016-06-01")) == [pd.Timestamp("2016-08-15"),
                                                                         pd.Timestamp("2016-11-14")]


# ---------------------------------------------------------------------------
# Export and hash
# ---------------------------------------------------------------------------

def test_read_export_keeps_empty_cells_null_and_tickers_text(tmp_path):
    path = write_csv(tmp_path / "x.csv", [
        {"symbol": "NA", "year": 2016, "quarter": 1, "total_purchases": "", "total_sales": 4, "source": "fmp",
         "fetched_at": "2026-08-12T10:00:00+00:00"},
        {"symbol": "AAA", "year": 0, "quarter": 0, "source": "fmp-no-data", "fetched_at": "2026-09-01T00:00:00+00:00"},
    ])
    ex = li.read_export(path)
    assert list(ex["symbol"]) == ["NA", "AAA"]  # "NA" is a ticker, not a null
    assert np.isnan(ex.loc[0, "total_purchases"]) and ex.loc[0, "total_sales"] == 4  # NaN, never 0
    assert np.isnan(ex.loc[1, "total_sales"])
    assert li.export_summary(ex)["sentinel_rows"] == 1


def test_sha_check_refuses_a_mismatched_file_and_passes_the_right_one(tmp_path):
    path = write_csv(tmp_path / "x.csv", [{"symbol": "A", "year": 2016, "quarter": 1, "source": "fmp"}])
    good = hashlib.sha256(path.read_bytes()).hexdigest()
    assert li.verify_export(path, good) == good and li.verify_export(path, good.upper()) == good
    assert li.verify_export(path, None) == good  # no expectation: the computed hash is recorded
    with pytest.raises(li.ExportHashMismatch):
        li.verify_export(path, "0" * 64)


# ---------------------------------------------------------------------------
# Junk filter
# ---------------------------------------------------------------------------

def test_junk_filter_reasons_and_order():
    ex = frame(
        row("A", 2016, 1, 1, 1),                              # kept
        row("A", 0, 0, NAN, NAN, source="fmp-no-data"),       # sentinel: fails rule 1 first
        row("B", 2016, 1, 1, 1, source="yfinance"),           # rule 1
        row("B", 2016, 5, 1, 1),                              # rule 2
        row("B", 2016, 0, 1, 1),                              # rule 2
        row("C", 2003, 4, 1, 1),                              # rule 3
        row("C", 2031, 1, 1, 1),                              # rule 4 (future)
        row("C", 2016, 4, 1, 1),                              # rule 4: 2016Q4 is not usable on 2016-05-16
        row("D", 2031, 0, 1, 1),                              # rule 2 before rule 3/4
        row("D", 2003, 7, 1, 1, source="x"),                  # rule 1 before 2 and 3
        row("D", NAN, 1, 1, 1),                               # empty year fails rule 3, not 4
    )
    why = li.classify_rows(ex, T1)
    assert list(why) == ["", li.DROP_REASONS[0], li.DROP_REASONS[0], li.DROP_REASONS[1], li.DROP_REASONS[1],
                         li.DROP_REASONS[2], li.DROP_REASONS[3], li.DROP_REASONS[3], li.DROP_REASONS[1],
                         li.DROP_REASONS[0], li.DROP_REASONS[2]]
    assert li.DROP_REASONS == ("source_not_fmp", "quarter_not_1_to_4", "year_before_2004",
                               "quarter_end_plus_45_after_as_of")
    by = {r["year"]: r for r in li.drops_by_year(ex, why)}
    assert by[0]["source_not_fmp"] == 1 and by[2031]["quarter_end_plus_45_after_as_of"] == 1
    assert by[2016]["kept"] == 1 and by[2016]["rows"] == 5
    assert by["none"]["year_before_2004"] == 1
    # The same row is kept once its quarter is usable.
    assert li.classify_rows(ex.iloc[[7]], pd.Timestamp("2017-02-14")).iloc[0] == ""


def test_sentinel_is_not_a_real_row():
    ex = frame(row("S", 0, 0, NAN, NAN, source="fmp-no-data"), row("R", 2016, 1, 3, 0))
    rec = li.coverage_by_rebalance(ex, {T2: ["S", "R", "Z"]})[0]
    assert rec["universe"] == 3 and rec["with_real_row"] == 1 and rec["measured"] == 1


# ---------------------------------------------------------------------------
# Point in time
# ---------------------------------------------------------------------------

def test_perturbing_a_row_usable_only_after_t_leaves_everything_up_to_t_identical():
    base = [row("A", 2015, 4, 2, 0), row("A", 2016, 1, 3, 0), row("B", 2016, 1, 0, 6),
            row("B", 2015, 4, 0, 1), row("A", 2016, 2, 1, 1)]  # 2016Q2 is usable from 2016-08-15 only
    uni = {T1: ["A", "B", "C"], T2: ["A", "B", "C"]}
    a = li.coverage_by_rebalance(frame(*base), uni)
    changed = [dict(r) for r in base]
    changed[-1].update(total_purchases=50.0, total_sales=0.0)             # a row dated after T1 + lag
    changed.append(row("C", 2016, 2, 9, 0))                              # a new symbol-quarter after T1
    changed.append(row("B", 2016, 2, 0, 99))
    b = li.coverage_by_rebalance(frame(*changed), uni)
    assert a[0] == b[0]                      # T1 unchanged
    assert a[1] != b[1]                      # T2 sees them
    # A row whose quarter end + 45 days is on T1 itself is usable at T1.
    c = li.coverage_by_rebalance(frame(row("A", 2016, 1, 2, 0)), {T1: ["A"]})[0]
    assert c["with_real_row"] == 1


# ---------------------------------------------------------------------------
# Sparsity
# ---------------------------------------------------------------------------

def test_a_missing_row_is_unmeasured_unless_a_real_row_is_in_the_previous_8_quarters():
    # Newest usable quarter at T2 is 2016Q2.
    ex = frame(
        row("OLD", 2013, 1, 1, 1),    # last real row 13 quarters back: no row for Q2 -> unmeasured
        row("NEAR", 2015, 1, 1, 1),   # 5 quarters back: no row for Q2 -> measured, no activity
        row("EDGE", 2014, 2, 1, 1),   # exactly Q-8: inside the 8-quarter window
        row("TOO_FAR", 2014, 1, 1, 1),  # Q-9: outside
        row("NOW", 2016, 2, 0, 0),    # a row of zeros is measured
        row("NULL", 2016, 2, NAN, 3),  # a NULL count is a row but unmeasured
    )
    rec = li.coverage_by_rebalance(ex, {T2: ["OLD", "NEAR", "EDGE", "TOO_FAR", "NOW", "NULL", "NEVER"]})[0]
    assert rec["with_real_row"] == 6          # NEVER has none
    assert rec["measured"] == 3               # NEAR, EDGE, NOW
    assert rec["no_row_measured_zero"] == 2 and rec["nan_count_unmeasured"] == 1
    assert rec["purchase"] == 0 and rec["net_buying"] == 0 and rec["abnormal_selling"] == 0
    # A missing row is not a zero: it can never count as a purchase or a flag, and the share's
    # denominator holds measured names only.
    y = li.coverage_by_year([{**rec, "year": 2016}])[0]
    assert y["purchase"] == 0 and y["measured"] == 3 and y["with_real_row"] == pytest.approx(6 / 7)


# ---------------------------------------------------------------------------
# Flags
# ---------------------------------------------------------------------------

def _flags(*rows, names=("A",), t=T2):
    return li.coverage_by_rebalance(frame(*rows), {t: list(names)})[0]


def test_net_buying_flag_definition():
    for p, s, flagged in [(2, 0, 1), (2, 1, 1), (2, 2, 0), (3, 3, 0), (1, 0, 0), (5, 4, 1), (0, 0, 0)]:
        assert _flags(row("A", 2016, 2, p, s))["net_buying"] == flagged, (p, s)
    # Only the newest usable quarter counts; an older quarter's buying does not.
    assert _flags(row("A", 2016, 1, 9, 0), row("A", 2016, 2, 0, 0))["net_buying"] == 0
    assert _flags(row("A", 2016, 2, 4, 0))["purchase"] == 1 and _flags(row("A", 2016, 2, 0, 4))["purchase"] == 0


def test_abnormal_selling_flag_definition_with_the_symbols_own_median():
    hist = [row("A", 2014, q, 0, 2) for q in (3, 4)] + [row("A", 2015, q, 0, 2) for q in (1, 2, 3, 4)] \
        + [row("A", 2016, 1, 0, 2)]  # Q-8..Q-1 = 2014Q2..2016Q1: seven rows of 2 and one missing (0)
    # window = [0, 2, 2, 2, 2, 2, 2, 2]: median 2, three times 2 = 6
    assert _flags(*hist, row("A", 2016, 2, 0, 6))["abnormal_selling"] == 1
    assert _flags(*hist, row("A", 2016, 2, 0, 5))["abnormal_selling"] == 0     # below 3 x median
    assert _flags(*hist, row("A", 2016, 2, 1, 9))["abnormal_selling"] == 0     # a purchase
    assert _flags(*hist, row("A", 2016, 2, 0, 4))["abnormal_selling"] == 0     # under 5 sales
    assert _flags(*hist, row("A", 2016, 2, 0, 100))["abnormal_selling"] == 1
    # the own median ignores the quarter being flagged and any later quarter
    assert _flags(*hist, row("A", 2016, 2, 0, 6), row("A", 2016, 3, 0, 500))["abnormal_selling"] == 1


def test_abnormal_selling_counts_a_missing_quarter_as_no_activity_and_skips_a_null_count():
    # Four quarters of 10 and four missing: window [10 x4, 0 x4], median 5, three times 5 = 15.
    h = [row("A", 2015, q, 0, 10) for q in (1, 2, 3, 4)]
    assert _flags(*h, row("A", 2016, 2, 0, 14))["abnormal_selling"] == 0
    assert _flags(*h, row("A", 2016, 2, 0, 15))["abnormal_selling"] == 1
    # A row with a NULL sales count is left out of the median, not read as a zero:
    # window [0 x3, 10 x4] has median 10 (a zero would give [0 x4, 10 x4], median 5), so 30 is the line.
    h2 = h + [row("A", 2016, 1, 0, NAN)]
    assert _flags(*h2, row("A", 2016, 2, 0, 29))["abnormal_selling"] == 0
    assert _flags(*h2, row("A", 2016, 2, 0, 30))["abnormal_selling"] == 1
    # No history of its own (no real row in the previous 8 quarters): never flagged.
    assert _flags(row("A", 2016, 2, 0, 50))["abnormal_selling"] == 0
    assert _flags(row("A", 2012, 2, 0, 1), row("A", 2016, 2, 0, 50))["abnormal_selling"] == 0
    # A row of NULL counts for the quarter itself: unmeasured, so never flagged.
    assert _flags(*h, row("A", 2016, 2, 0, NAN))["abnormal_selling"] == 0


def test_br15_006_selling_baseline_needs_four_real_quarters():
    """One real quarter in Q-8..Q-1 passes the sparsity rule, but its baseline is the
    median of [x, 0 x7] = 0, so the flag degenerated to '5+ sales and no purchases'.
    It now needs at least 4 real quarters with a finite sales count (operator,
    2026-12-01, before any return was read)."""
    one = [row("A", 2015, 4, 0, 1)]
    assert _flags(*one, row("A", 2016, 2, 0, 5))["abnormal_selling"] == 0
    three = [row("A", 2015, q, 0, 1) for q in (2, 3, 4)]
    assert _flags(*three, row("A", 2016, 2, 0, 50))["abnormal_selling"] == 0
    # A NULL-count row does not count toward the four.
    three_and_null = three + [row("A", 2016, 1, 0, NAN)]
    assert _flags(*three_and_null, row("A", 2016, 2, 0, 50))["abnormal_selling"] == 0
    four = [row("A", 2015, q, 0, 1) for q in (1, 2, 3, 4)]  # window [1 x4, 0 x4]: median 0.5
    assert _flags(*four, row("A", 2016, 2, 0, 5))["abnormal_selling"] == 1
    # The name is still measured (net buying, purchase share) with a thin history.
    assert _flags(*one, row("A", 2016, 2, 3, 0))["net_buying"] == 1


# ---------------------------------------------------------------------------
# Years, omission, STOP
# ---------------------------------------------------------------------------

def _rec(year, nb, sl, measured=100, universe=500):
    return {"date": f"{year}-05-16", "year": year, "quarter": f"{year}Q1", "universe": universe,
            "with_real_row": 400, "measured": measured, "purchase": 30, "net_buying": nb,
            "abnormal_selling": sl, "no_row_measured_zero": 0, "nan_count_unmeasured": 0}


def test_year_table_pools_shares_and_takes_the_median_of_flagged_names():
    rows = [_rec(2016, 10, 1), _rec(2016, 30, 3), _rec(2016, 20, 2, measured=300)]
    y = li.coverage_by_year(rows)[0]
    assert y["rebalances"] == 3 and y["measured"] == 500
    assert y["purchase"] == pytest.approx(90 / 500) and y["net_buying"] == pytest.approx(60 / 500)
    assert y["net_buying_per_rebalance_median"] == 20 and y["abnormal_selling_per_rebalance_median"] == 2
    assert y["with_real_row"] == pytest.approx(0.8)
    assert li.coverage_by_year([_rec(2016, 1, 1, measured=0)])[0]["purchase"] is None  # no measured: unavailable


def test_omission_check_counts_missing_and_zero_quarters_inside_each_span():
    ex = frame(row("A", 2015, 1, 0, 0), row("A", 2015, 4, 2, 1),      # span 4 quarters: 2 present, 2 missing
               row("B", 2015, 1, 1, 1), row("B", 2015, 2, NAN, NAN),  # NULL counts
               row("C", 2015, 2, 0, 0))                              # one quarter: no span gap
    o = li.omission_check(ex, T2)
    assert o["symbols"] == 3 and o["in_span"] == 7 and o["present"] == 5 and o["missing"] == 2
    assert o["present_zero"] == 2 and o["present_nan_counts"] == 1
    assert o["missing_share"] == pytest.approx(2 / 7)
    assert {r["year"]: r["missing"] for r in o["by_year"]} == {2015: 2}


def test_stop_rule():
    ok = [_rec(y, 30, 25, measured=300) for y in range(2005, 2015) for _ in range(4)]
    s = li.stop_rule(ok, li.coverage_by_year(ok))
    assert not s["stop"] and s["usable_years"] == 10 and s["net_buying_median_per_quarter"] == 30
    assert not s["entry_flag_median_below_25"] and not s["exit_flag_median_below_25"]
    # fewer than 8 usable years
    few = [_rec(y, 30, 30, measured=300) for y in range(2005, 2012) for _ in range(4)]
    s = li.stop_rule(few, li.coverage_by_year(few))
    assert s["stop"] and s["usable_years"] == 7 and "fewer than 8 usable years" in s["reasons"][0]
    # a median under 25 net-buying names (a mean over 25 does not rescue it)
    low = [_rec(y, nb, 30, measured=300) for y in range(2005, 2015) for nb in (5, 5, 100, 5)]
    s = li.stop_rule(low, li.coverage_by_year(low))
    assert s["stop"] and s["entry_flag_median_below_25"] and s["net_buying_median_per_quarter"] == 5
    # exactly 25 is not under 25
    edge = [_rec(y, 25, 25, measured=300) for y in range(2005, 2015) for _ in range(4)]
    assert not li.stop_rule(edge, li.coverage_by_year(edge))["stop"]
    # the selling median is stated separately and is informational
    sell_low = [_rec(y, 30, 3, measured=300) for y in range(2005, 2015) for _ in range(4)]
    s = li.stop_rule(sell_low, li.coverage_by_year(sell_low))
    assert not s["stop"] and s["exit_flag_median_below_25"] and s["abnormal_selling_median_per_quarter"] == 3
    # a year with no measured name at one rebalance is not usable
    gap = [_rec(y, 30, 30, measured=300) for y in range(2005, 2015) for _ in range(4)]
    gap[0] = _rec(2005, 30, 30, measured=0)
    assert li.stop_rule(gap, li.coverage_by_year(gap))["usable_years"] == 9
    # no rebalances at all: stop, with the medians unavailable
    empty = li.stop_rule([], [])
    assert empty["stop"] and empty["net_buying_median_per_quarter"] is None


def test_fetch_distribution_by_month():
    ex = frame(row("A", 2016, 1, 1, 1, fetched="2026-08-12T10:00:00+00:00"),
               row("A", 2016, 2, 1, 1, fetched="2026-08-30T10:00:00+00:00"),
               row("B", 2016, 1, 1, 1, fetched="2026-11-02T10:00:00+00:00", source="yfinance"),
               row("C", 2016, 1, 1, 1, fetched=""))
    d = {r["month"]: r for r in li.fetch_distribution(ex, li.classify_rows(ex, T2))}
    assert d["2026-08"] == {"month": "2026-08", "rows": 2, "kept": 2}
    assert d["2026-11"]["rows"] == 1 and d["2026-11"]["kept"] == 0
    assert d["unparseable"]["rows"] == 1


# ---------------------------------------------------------------------------
# The runner (synthetic bars, synthetic export)
# ---------------------------------------------------------------------------

NAMES = [f"S{i:02d}" for i in range(N_NAMES)]


def _export(tmp_path: Path) -> Path:
    rows = []
    for i, sym in enumerate(NAMES[:20]):
        for y in range(2014, 2018):
            for q in (1, 2, 3, 4):
                rows.append({"symbol": sym, "year": y, "quarter": q, "total_purchases": (i + q) % 4,
                             "total_sales": (i * q) % 7, "source": "fmp",
                             "fetched_at": f"2026-0{8 + (i % 2)}-12T10:00:00+00:00"})
    rows.append({"symbol": "S25", "year": 0, "quarter": 0, "source": "fmp-no-data",
                 "fetched_at": "2026-09-01T00:00:00+00:00"})
    rows.append({"symbol": "S21", "year": 2031, "quarter": 1, "total_purchases": 1, "total_sales": 1,
                 "source": "fmp", "fetched_at": "2026-09-01T00:00:00+00:00"})
    return write_csv(tmp_path / "insider_stats_export.csv", rows)


def _argv(env, export, *extra):  # noqa: F811
    return ["--study", "l10", "--coverage-only", "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]),
            "--insider-export", str(export), *extra]


def _tables(db):
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


@pytest.fixture()
def no_returns(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the L10 coverage pass must not compute a return or a book")

    from validation import lab_books, lab_price_books, lab_quality

    for mod in (lab_books, lab_price_books, lab_quality):
        monkeypatch.setattr(mod, "simulate_book", boom)
    for name in ("compare", "gate_book", "equal_weight_book", "run_l1", "run_l3", "run_price_study",
                 "run_lottery_study"):
        monkeypatch.setattr(bt, name, boom)


def test_runner_end_to_end_prints_the_tables_and_the_stop_verdict(env, tmp_path, capsys, no_returns):  # noqa: F811
    export = _export(tmp_path)
    sha = hashlib.sha256(export.read_bytes()).hexdigest()
    before, tables = _sha(env["db"]), _tables(env["db"])
    code = bt.main(_argv(env, export, "--insider-export-sha256", sha), fetch=env["fetch"], harness_cls=FakeHarness)
    out = capsys.readouterr().out
    assert code == 2  # 30 names is short of the 500-name universe
    assert "insider-count coverage (no returns computed)" in out and "matched the expected hash" in out
    assert "Junk-filter drops by row year" in out and "Fetch dates (fetched_at by month)" in out
    assert "FMP omits quarters with no transactions:" in out and "STOP: YES" in out  # 10 or fewer years, 30 names
    assert "Primary" not in out and "Gate" not in out and not FakeHarness.instances
    assert _sha(env["db"]) == before and _tables(env["db"]) == tables and "insider_stats" not in _tables(env["db"])
    assert not (env["out"] / "lab_studies").exists()


def test_runner_json_report_shape_and_counts(env, tmp_path, capsys):  # noqa: F811
    export = _export(tmp_path)
    sha = hashlib.sha256(export.read_bytes()).hexdigest()
    code = bt.main(_argv(env, export, "--json", "--insider-export-sha256", sha), fetch=env["fetch"])
    rep = json.loads(capsys.readouterr().out)
    assert code == 2 and rep["coverage_only"] is True and rep["study"] == "l10_insider"
    assert rep["data"]["start"] == "2004-01-01"
    assert rep["insider_export"]["sha256"] == hashlib.sha256(export.read_bytes()).hexdigest()
    assert rep["insider_export"]["sha256_verified"] is True  # br15-007: the hash is required
    assert rep["insider_export"]["sentinel_rows"] == 1
    assert rep["drops_total"]["source_not_fmp"] == 1 and rep["drops_total"]["quarter_end_plus_45_after_as_of"] == 1
    assert rep["kept_rows"] == 20 * 16
    years = {r["year"]: r for r in rep["insider_coverage"]}
    assert set(years) >= {2015, 2016, 2017} and years[2016]["with_real_row"] > 0
    assert rep["stop"]["stop"] is True and rep["stop"]["usable_years"] < 8
    assert all(r["measured"] <= r["with_real_row"] <= r["universe"] for r in rep["insider_by_rebalance"])
    assert "primary_read" not in rep and "gate" not in rep and "arms" not in rep


def test_runner_refuses_a_mismatched_hash_before_anything_is_fetched(env, tmp_path, capsys):  # noqa: F811
    export = _export(tmp_path)
    code = bt.main(_argv(env, export, "--insider-export-sha256", "0" * 64), fetch=env["fetch"])
    err = capsys.readouterr().err
    assert code == 1 and "expected 0000" in err and "nothing read" in err
    assert not env["fetch"].calls and not (env["out"] / "lab_studies").exists()


def test_br15_007_runner_refuses_an_export_without_its_expected_hash(env, tmp_path, capsys):  # noqa: F811
    export = _export(tmp_path)
    code = bt.main(_argv(env, export), fetch=env["fetch"])
    err = capsys.readouterr().err
    assert code == 1 and "--insider-export-sha256" in err
    assert not env["fetch"].calls and not (env["out"] / "lab_studies").exists()


def test_runner_argument_rules(env, tmp_path, capsys):  # noqa: F811
    export = _export(tmp_path)
    base = ["--study", "l10", "--db", str(env["db"]), "--exclude-file", str(env["exclude"]),
            "--output-dir", str(env["out"])]
    assert bt.main([*base, "--insider-export", str(export)], fetch=env["fetch"]) == 1   # no --coverage-only
    assert "only --coverage-only runs" in capsys.readouterr().err
    assert bt.main([*base, "--coverage-only"], fetch=env["fetch"]) == 1                 # no export
    assert "--insider-export" in capsys.readouterr().err
    assert bt.main([*base, "--coverage-only", "--freeze", "--insider-export", str(export)], fetch=env["fetch"]) == 1
    assert bt.main(["--study", "l1", "--insider-export", str(export), "--db", str(env["db"])],
                   fetch=env["fetch"]) == 1                                              # export is l10-only
    assert bt.main([*base, "--coverage-only", "--insider-export", str(tmp_path / "missing.csv")],
                   fetch=env["fetch"]) == 1
    assert not env["fetch"].calls


def test_l10_is_registered_without_touching_the_l7_l8_sets():
    assert bt.STUDY_FILES["l10"] == "l10_insider" and "l10" in bt.COVERAGE_STUDIES
    # The scheduler's sets are unchanged by L10: it is not coverage-only-gated there. (Lab plan PR 4
    # emptied COVERAGE_ONLY_STUDIES when it built L7's and L8's books.)
    assert "l10" not in bt.COVERAGE_ONLY_STUDIES and set(bt.COVERAGE_ONLY_STUDIES) == set()
    from execution import lab_registry

    assert any(s.group == "l10_insider" for s in lab_registry.LAB_STUDIES)


# ---------------------------------------------------------------------------
# No returns: source-level guards
# ---------------------------------------------------------------------------

FORBIDDEN_CALLS = {"compare", "gate_book", "simulate_book", "equal_weight_book", "equal_weight_guard_input",
                   "run_l1", "run_l3", "run_price_study", "run_lottery_study", "lab_gate_verdict", "pct_change",
                   "price_universe", "l1_universe", "trailing_vol", "guard_report"}


def _called_names(node: ast.AST) -> set:
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return out


def _function(tree: ast.Module, name: str) -> ast.FunctionDef:
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)


def test_run_l10_coverage_does_not_call_the_return_compare_or_book_functions():
    tree = ast.parse((REPO / "scripts" / "lab_backtest.py").read_text(encoding="utf-8"))
    for fn in ("run_l10_coverage", "l10_universe", "insider_coverage_lines"):
        called = _called_names(_function(tree, fn))
        assert not (called & FORBIDDEN_CALLS), (fn, called & FORBIDDEN_CALLS)
    # the dollar-volume universe is the only price-derived thing it builds
    assert "pit_universe" in _called_names(_function(tree, "l10_universe"))
    # the CLI branch reaches L10 only through those two functions
    main_l10 = [n for n in ast.walk(_function(tree, "main"))
                if isinstance(n, ast.If) and "l10" in ast.dump(n.test)]
    assert main_l10


def test_lab_insider_imports_no_price_return_or_database_code_and_reads_only_the_two_counts():
    src = (REPO / "validation" / "lab_insider.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    imported = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imported |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            imported.add((n.module or "").split(".")[0])
    assert not imported & {"sqlite3", "sqlalchemy", "data", "settings", "db_config", "validation", "scripts",
                           "execution", "requests", "yfinance"}, imported
    assert not _called_names(tree) & {"pct_change", "connect", "read_sql", "read_sql_query", "create_engine"}
    # every export column the code indexes by name is one of the five it may read
    cols = {n.slice.value for n in ast.walk(tree) if isinstance(n, ast.Subscript)
            and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str)}
    banned = {"acquired_disposed_ratio", "total_acquired", "total_disposed", "acquired_transactions",
              "disposed_transactions"}
    assert not cols & banned


def test_the_study_file_notes_that_the_three_matching_measures_were_fixed_before_any_return():
    text = (REPO / "docs" / "experiments" / "l10_insider.md").read_text(encoding="utf-8")
    assert "- 2026-12-01 (coverage pass" in text and "before any return" in text


def test_usable_year_needs_half_the_universe_measured_at_every_rebalance():
    # 10 years, but every rebalance measures only 100 of 500 names: no usable year.
    thin = [_rec(y, 30, 30, measured=100) for y in range(2005, 2015) for _ in range(4)]
    s = li.stop_rule(thin, li.coverage_by_year(thin))
    assert s["stop"] and s["usable_years"] == 0 and s["min_measured_share"] == 0.5
    # one thin rebalance makes its whole year unusable
    mixed = [_rec(y, 30, 30, measured=300) for y in range(2005, 2015) for _ in range(4)]
    mixed[0] = _rec(2005, 30, 30, measured=249)
    s = li.stop_rule(mixed, li.coverage_by_year(mixed))
    assert s["usable_years"] == 9 and 2005 not in s["usable_year_list"]
    # exactly half counts
    edge = [_rec(y, 30, 30, measured=250) for y in range(2005, 2015) for _ in range(4)]
    assert li.stop_rule(edge, li.coverage_by_year(edge))["usable_years"] == 10
