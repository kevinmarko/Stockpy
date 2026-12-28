"""Regressions from the December 2026 maths review: CPCV embargo placement,
point-in-time fundamentals availability, and EDGAR operating-margin revenue tags."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from data.edgar_fundamentals import compute_pit_ratios
from data.historical_store import HistoricalStore
from validation.pit_fundamentals import audit_fundamentals_snapshot, audit_from_historical_store
from validation.purged_cv import CombinatorialPurgedCV

# ── CPCV embargo ─────────────────────────────────────────────────────────────


def _splits(index, t1, n_splits=10, embargo_pct=0.05):
    X = pd.DataFrame({"f": np.zeros(len(index))}, index=index)
    cv = CombinatorialPurgedCV(n_splits=n_splits, n_test_splits=1, embargo_pct=embargo_pct)
    return {c[0]: tr for tr, _te, c in cv.split(X, t1=None if t1 is None else pd.Series(t1, index=index))}


def test_embargo_follows_the_end_of_the_test_labels():
    idx = pd.bdate_range("2020-01-01", periods=200)
    t1 = [idx[min(i + 10, 199)] for i in range(200)]
    train = _splits(idx, t1)[2]  # test rows 40..59, labels end at row 69
    assert not set(range(70, 80)) & set(train)
    assert 80 in train


def test_embargo_unchanged_when_labels_end_on_their_own_row():
    idx = pd.bdate_range("2020-01-01", periods=200)
    train = _splits(idx, list(idx))[2]
    assert sorted(set(range(200)) - set(train)) == list(range(40, 70))


def test_zero_embargo_and_last_block():
    idx = pd.bdate_range("2020-01-01", periods=200)
    t1 = [idx[min(i + 10, 199)] for i in range(200)]
    assert sorted(set(range(200)) - set(_splits(idx, t1, embargo_pct=0.0)[2])) == list(range(30, 70))
    assert list(_splits(idx, t1)[9]) == list(range(170))


def test_panel_embargo_covers_whole_dates_after_the_labelled_ones():
    dates = pd.bdate_range("2020-01-01", periods=50)
    idx = pd.MultiIndex.from_product([dates, list("ABCD")], names=["Date", "Ticker"])
    t1 = [dates[min(i // 4 + 3, 49)] for i in range(200)]
    train = _splits(idx, t1)[2]  # test rows 40..59 (dates 10..14); labels end on date 17
    # 10 rows end inside date 20 (rows 80..83), which is dropped whole.
    assert not set(range(72, 84)) & set(train)
    assert 84 in train


# ── Point-in-time fundamentals ───────────────────────────────────────────────


def _store_with(tmp_path, as_of, report_date, raw="{}"):
    from sqlalchemy import text

    store = HistoricalStore(db_path=str(tmp_path / "pit.db"))
    with store.engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO fundamentals_history (symbol, as_of, raw_json, report_date, source, fetched_at) "
            "VALUES ('AAA', :a, :r, :d, 't', :a)"), {"a": as_of, "r": raw, "d": report_date})
    return store


def test_period_end_alone_is_not_public_knowledge():
    r = audit_fundamentals_snapshot("AAA", "2024-04-01", {"mostRecentQuarter": "2024-03-31"})
    assert r.verdict == "UNVERIFIABLE" and not r.passed


def test_row_cached_after_the_decision_is_unverifiable(tmp_path):
    store = _store_with(tmp_path, "2024-05-10", "2024-03-31")
    assert audit_from_historical_store(store, "AAA", "2024-04-01").verdict == "UNVERIFIABLE"


@pytest.mark.parametrize("mode", [False, True])
def test_row_cached_by_the_decision_passes(tmp_path, mode):
    store = _store_with(tmp_path, "2024-04-01", "2024-03-31")
    assert audit_from_historical_store(store, "AAA", "2024-04-01", as_of=mode).verdict == "PASS"


def test_edgar_backfill_row_passes(tmp_path):
    store = HistoricalStore(db_path=str(tmp_path / "pit.db"))
    store.upsert_fundamentals_pit("AAA", {"pe_ratio": 9.0}, {}, report_date="2024-05-02", source="edgar")
    assert audit_from_historical_store(store, "AAA", "2024-06-01").verdict == "PASS"


@pytest.mark.parametrize("filed,verdict", [("2024-05-02", "PASS"), ("2024-07-01", "FAIL")])
def test_filing_date_in_payload_decides(tmp_path, filed, verdict):
    store = _store_with(tmp_path, "2024-08-01", "2024-03-31", raw='{"filingDate": "%s"}' % filed)
    assert audit_from_historical_store(store, "AAA", "2024-06-01").verdict == verdict


# ── EDGAR operating margin ───────────────────────────────────────────────────

_MODERN = "RevenueFromContractWithCustomerExcludingAssessedTax"


def _fy(year, val, filed=None):
    return {"start": f"{year}-01-01", "end": f"{year}-12-31", "val": val,
            "filed": filed or f"{year + 1}-02-15", "form": "10-K"}


def _facts(**concepts):
    return {"facts": {"us-gaap": {k: {"units": {"USD": v}} for k, v in concepts.items()}}}


def _margin(facts, report_date="2024-03-01"):
    return compute_pit_ratios(facts, report_date, 10.0, 100.0)["operating_margin"]


def test_margin_reads_the_current_revenue_tag():
    facts = _facts(OperatingIncomeLoss=[_fy(2023, 20.0)], **{_MODERN: [_fy(2023, 100.0)]})
    assert _margin(facts) == pytest.approx(0.2)


def test_stale_old_tag_does_not_hide_the_matching_year():
    facts = _facts(OperatingIncomeLoss=[_fy(2023, 20.0)], Revenues=[_fy(2017, 50.0)],
                   **{_MODERN: [_fy(2023, 100.0)]})
    assert _margin(facts) == pytest.approx(0.2)


def test_margin_is_nan_without_a_same_period_revenue():
    facts = _facts(OperatingIncomeLoss=[_fy(2023, 20.0)], **{_MODERN: [_fy(2022, 100.0)]})
    assert math.isnan(_margin(facts))


def test_revenue_filed_after_the_report_date_is_not_read():
    facts = _facts(OperatingIncomeLoss=[_fy(2023, 20.0)],
                   **{_MODERN: [_fy(2023, 100.0, filed="2024-06-01")]})
    assert math.isnan(_margin(facts))
