"""Live per-cycle SNEQR inputs (``data/sneqr_live_quality_facts.py``) behind
``settings.SNEQR_LIVE_QUALITY_FACTS_ENABLED`` (default True since 2026-11-21).

Pins: flag off changes nothing; flag on fills ``accrual_ratio`` /
``gross_profitability`` from (mocked) SEC EDGAR facts with NaN where facts are
missing; strictly point-in-time by the SEC ``filed`` date (perturbation test
with a non-vacuity check); the 24 h companyfacts cache (hit, TTL expiry,
corrupt and malformed files, atomic writes, failures not cached); per-ticker
failure isolation; the per-cycle time budget; and the end-to-end path into
``SectorNeutralQualitySignal.pre_compute``. No network: ``get_cik`` and
``fetch_companyfacts`` are always patched.
"""

from __future__ import annotations

import copy
import json
import math
import struct
import sys
from datetime import date, datetime, timedelta
from unittest import mock

import pandas as pd
import pytest

from data import sneqr_live_quality_facts as live
from data import sneqr_quality_facts as sq
from dto_models import FundamentalDataDTO
from processing_engine import ProcessingEngine
from settings import settings

AS_OF = date(2023, 11, 1)  # after the Q3 2023 10-Q (filed 2023-10-25)


# ---------------------------------------------------------------------------
# Fixtures: a hand-worked companyfacts payload
# ---------------------------------------------------------------------------

def _pt(start, end, val, filed, form="10-Q"):
    p = {"end": end, "val": val, "filed": filed, "form": form}
    if start is not None:
        p["start"] = start
    return p


def _payload(scale: float = 1.0, extra_tags: bool = False) -> dict:
    """Net income, operating cash flow and gross profit as 10-K annual totals
    (FY2022, filed 2023-02-15) plus discrete 2023 quarters, Assets at two
    balance-sheet dates, and a LATER 10-K (FY2023, filed 2024-02-20) that a
    2023-11-01 as-of date must never see.

    As of 2023-11-01 (hand-worked, scale 1):
      net income: 2022 discrete Q1-Q3 20/25/25 + FY 100 -> Q4 30; 2023 Q1-Q3
        30/30/30 -> TTM to 2023-09-30 = 120. Cash flow is YTD-only in 10-Qs,
        so its twelve months are FY2022 = 80; the periods differ, so both fall
        back to the FY2022 annual totals: NI 100, CFO 80.
      Assets latest end = 1200 (2023-09-30).
      accrual_ratio = -((100 - 80) / 1200) = -1/60.
      gross profit TTM to 2023-09-30 = 110 + 110 + 120 + 120 = 460 ->
        gross_profitability = 460 / 1200.
    """
    s = scale
    ni = [
        _pt("2022-01-01", "2022-03-31", 20 * s, "2022-04-25"),
        _pt("2022-04-01", "2022-06-30", 25 * s, "2022-07-25"),
        _pt("2022-07-01", "2022-09-30", 25 * s, "2022-10-25"),
        _pt("2022-01-01", "2022-12-31", 100 * s, "2023-02-15", "10-K"),
        _pt("2023-01-01", "2023-03-31", 30 * s, "2023-04-25"),
        _pt("2023-04-01", "2023-06-30", 30 * s, "2023-07-25"),
        _pt("2023-07-01", "2023-09-30", 30 * s, "2023-10-25"),
        _pt("2023-01-01", "2023-12-31", 150 * s, "2024-02-20", "10-K"),
    ]
    cfo = [
        _pt("2022-01-01", "2022-03-31", 15 * s, "2022-04-25"),
        _pt("2022-01-01", "2022-06-30", 35 * s, "2022-07-25"),
        _pt("2022-01-01", "2022-09-30", 55 * s, "2022-10-25"),
        _pt("2022-01-01", "2022-12-31", 80 * s, "2023-02-15", "10-K"),
        _pt("2023-01-01", "2023-03-31", 20 * s, "2023-04-25"),
        _pt("2023-01-01", "2023-06-30", 45 * s, "2023-07-25"),
        _pt("2023-01-01", "2023-09-30", 70 * s, "2023-10-25"),
        _pt("2023-01-01", "2023-12-31", 95 * s, "2024-02-20", "10-K"),
    ]
    gp = [
        _pt("2022-01-01", "2022-03-31", 90 * s, "2022-04-25"),
        _pt("2022-04-01", "2022-06-30", 100 * s, "2022-07-25"),
        _pt("2022-07-01", "2022-09-30", 100 * s, "2022-10-25"),
        _pt("2022-01-01", "2022-12-31", 400 * s, "2023-02-15", "10-K"),
        _pt("2023-01-01", "2023-03-31", 110 * s, "2023-04-25"),
        _pt("2023-04-01", "2023-06-30", 120 * s, "2023-07-25"),
        _pt("2023-07-01", "2023-09-30", 120 * s, "2023-10-25"),
        _pt("2023-01-01", "2023-12-31", 500 * s, "2024-02-20", "10-K"),
    ]
    assets = [
        _pt(None, "2022-12-31", 1000.0, "2023-02-15", "10-K"),
        _pt(None, "2023-09-30", 1200.0, "2023-10-25"),
        _pt(None, "2023-12-31", 1500.0, "2024-02-20", "10-K"),
    ]
    us_gaap = {
        "NetIncomeLoss": {"units": {"USD": ni}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": cfo}},
        "GrossProfit": {"units": {"USD": gp}},
        "Assets": {"units": {"USD": assets}},
    }
    out = {"cik": 1, "entityName": "Test Co", "facts": {"us-gaap": us_gaap}}
    if extra_tags:
        us_gaap["Liabilities"] = {"units": {"USD": [_pt(None, "2023-09-30", 7.0, "2023-10-25")]}}
        out["facts"]["dei"] = {"EntityCommonStockSharesOutstanding": {
            "units": {"shares": [_pt(None, "2023-10-20", 10.0, "2023-10-25")]}}}
    return out


EXPECTED_ACCRUAL = -(100 - 80) / 1200
EXPECTED_GP = 460 / 1200


def _bits(x: float) -> bytes:
    """Exact IEEE-754 bytes, so NaN == NaN and 0.1+0.2 != 0.3 are both exact."""
    return struct.pack("<d", float(x))


def _row_bits(row: dict) -> tuple:
    return (_bits(row["accrual_ratio"]), _bits(row["gross_profitability"]))


@pytest.fixture
def edgar(monkeypatch):
    """Patch the two EDGAR calls. ``payloads`` maps ticker -> companyfacts
    (absent ticker -> no CIK); ``calls`` counts requests."""
    state = {"payloads": {}, "calls": {"cik": 0, "facts": 0}, "raise_for": set(), "not_found_ciks": set()}

    def _get_cik(ticker):
        state["calls"]["cik"] += 1
        if ticker in state["raise_for"]:
            raise RuntimeError(f"boom {ticker}")
        return f"{abs(hash(ticker)) % 10**10:010d}" if ticker in state["payloads"] else None

    by_cik = {}

    def _fetch(cik):
        state["calls"]["facts"] += 1
        if cik in state["not_found_ciks"]:
            return {}, True
        for t, p in state["payloads"].items():
            if f"{abs(hash(t)) % 10**10:010d}" == cik:
                return copy.deepcopy(p), False
        return by_cik.get(cik, {}), False

    monkeypatch.setattr("data.edgar_fundamentals.get_cik", _get_cik)
    monkeypatch.setattr("data.edgar_fundamentals.fetch_companyfacts_status", _fetch)
    # The filing-marker check (tests/test_edgar_no_refetch_cache.py pins it) is
    # "unavailable" here: entries carry no marker and follow the 24 h rule these
    # tests were written against, and nothing touches the network.
    monkeypatch.setattr("data.edgar_fundamentals.fetch_submissions", lambda cik: {})
    return state


def _fund_dto(ticker: str, sector: str = "Technology") -> FundamentalDataDTO:
    dto = FundamentalDataDTO(
        ticker=ticker, pe_ratio=20.0, pb_ratio=8.0, dividend_yield=0.02,
        book_value=12.0, eps_trailing=5.0, dividend_growth_rate=0.04,
        payout_ratio=0.2, sector=sector, company_name=f"{ticker} Inc.",
        market_cap=2_000_000_000.0, price=150.0, beta=1.1,
    )
    dto.raw_info = {"regularMarketPrice": 150.0, "sector": sector}
    return dto


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False)
    return ProcessingEngine()


# ---------------------------------------------------------------------------
# Flag off: today's behavior, untouched
# ---------------------------------------------------------------------------

PRE_CHANGE_KEYS = {
    "Symbol", "shortName", "Market Cap", "sector", "Price_Fund", "Graham Num",
    "Gordon Fair Value", "Quality Score", "Div Yield", "P/E", "Book Value",
    "Beta", "book_to_market", "earnings_yield", "quality_factor_score",
    "low_vol_score", "log_market_cap", "DPS", "Institutional Velocity", "DPH",
    "Leverage Distress Factor",
}


def test_flag_defaults_on():
    assert type(settings).model_fields["SNEQR_LIVE_QUALITY_FACTS_ENABLED"].default is True


def test_flag_off_output_unchanged_and_no_edgar_call(engine, edgar, monkeypatch):
    monkeypatch.setattr(settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", False)
    edgar["payloads"]["AAA"] = _payload()
    dtos = {"AAA": _fund_dto("AAA"), "BBB": _fund_dto("BBB")}
    out = engine.calculate_fundamental_metrics(dtos, as_of=AS_OF)

    # Same keys as before the change, and no EDGAR traffic or cache file.
    for row in out.values():
        assert set(row) == PRE_CHANGE_KEYS
    assert edgar["calls"] == {"cik": 0, "facts": 0}
    assert not live.cache_dir().exists()

    # Byte-identical to a run in which the new module cannot even be imported.
    monkeypatch.setitem(sys.modules, "data.sneqr_live_quality_facts", None)
    again = ProcessingEngine().calculate_fundamental_metrics(dtos, as_of=AS_OF)
    assert pd.DataFrame(out).to_json() == pd.DataFrame(again).to_json()


# ---------------------------------------------------------------------------
# Flag on: populated from EDGAR facts, NaN where missing
# ---------------------------------------------------------------------------

def test_flag_on_populates_columns_and_nan_where_missing(engine, edgar, monkeypatch):
    monkeypatch.setattr(settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", True)
    edgar["payloads"]["AAA"] = _payload()
    # A filer with Assets but no flow facts: both ratios NaN.
    edgar["payloads"]["NOFLOW"] = {"facts": {"us-gaap": {
        "Assets": {"units": {"USD": [_pt(None, "2023-09-30", 1200.0, "2023-10-25")]}}}}}
    dtos = {t: _fund_dto(t) for t in ("AAA", "NOFLOW", "NOCIK")}
    out = engine.calculate_fundamental_metrics(dtos, as_of=AS_OF)

    assert out["AAA"]["accrual_ratio"] == pytest.approx(EXPECTED_ACCRUAL)
    assert out["AAA"]["gross_profitability"] == pytest.approx(EXPECTED_GP)
    for t in ("NOFLOW", "NOCIK"):
        assert math.isnan(out[t]["accrual_ratio"])
        assert math.isnan(out[t]["gross_profitability"])
    # Everything else is unchanged by the flag.
    for row in out.values():
        assert set(row) == PRE_CHANGE_KEYS | {"accrual_ratio", "gross_profitability"}


def test_flag_on_whole_call_failure_leaves_nan_never_raises(engine, monkeypatch):
    monkeypatch.setattr(settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", True)

    def _boom(*a, **k):
        raise RuntimeError("cache dir exploded")

    monkeypatch.setattr(live, "live_sneqr_quality_inputs", _boom)
    out = engine.calculate_fundamental_metrics({"AAA": _fund_dto("AAA")}, as_of=AS_OF)
    assert math.isnan(out["AAA"]["accrual_ratio"])
    assert math.isnan(out["AAA"]["gross_profitability"])
    assert out["AAA"]["Symbol"] == "AAA"


def test_live_value_matches_backfill_frame_asof_row(edgar):
    """Same math as the offline backfill: the live as-of value equals the
    row the backfill's merge_asof would forward-fill to that date."""
    edgar["payloads"]["AAA"] = _payload()
    live_row = live.live_sneqr_quality_inputs(["AAA"], AS_OF)["AAA"]
    frame = sq.fetch_sneqr_quality_facts("AAA", since="2022-01-01")
    backfill_row = frame.loc[:pd.Timestamp(AS_OF)].iloc[-1]
    assert _bits(live_row["accrual_ratio"]) == _bits(backfill_row["accrual_ratio"])
    assert _bits(live_row["gross_profitability"]) == _bits(backfill_row["gross_profitability"])


def test_trimmed_payload_gives_identical_ratios():
    full = _payload(extra_tags=True)
    trimmed = live.trim_companyfacts(full)
    assert set(trimmed["facts"]["us-gaap"]) <= set(sq.SNEQR_US_GAAP_CONCEPTS)
    assert "dei" not in trimmed["facts"]
    for as_of in (date(2023, 3, 1), AS_OF, date(2024, 3, 1)):
        a = sq.sneqr_quality_ratios_asof(full, as_of)
        b = sq.sneqr_quality_ratios_asof(trimmed, as_of)
        assert _row_bits(a) == _row_bits(b)


# ---------------------------------------------------------------------------
# Lookahead: facts filed after the as-of date never change the output
# ---------------------------------------------------------------------------

def _perturb_after(payload: dict, cutoff: date, factor: float = 7.0) -> dict:
    """Multiply every value FILED after ``cutoff`` and add a brand-new later
    filing for every concept. Points filed on or before ``cutoff`` are left
    bit-identical."""
    p = copy.deepcopy(payload)
    n_mutated = 0
    for concept in p["facts"]["us-gaap"].values():
        for unit_arr in concept["units"].values():
            for point in unit_arr:
                if date.fromisoformat(point["filed"]) > cutoff:
                    point["val"] = point["val"] * factor
                    n_mutated += 1
            unit_arr.append(_pt("2024-01-01", "2024-03-31", 9999.0, "2024-04-30"))
            unit_arr.append(_pt(None, "2024-03-31", 9999.0, "2024-04-30"))
    assert n_mutated > 0, "fixture has no post-as-of filing to perturb"
    return p


def test_perturbing_facts_filed_after_as_of_is_bit_identical(engine, edgar, monkeypatch, tmp_path):
    """Through the full live path (ProcessingEngine -> cache -> ratios)."""
    monkeypatch.setattr(settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", True)
    base = _payload()
    perturbed = _perturb_after(base, AS_OF)

    # A fresh cache dir per run, so each run really reads its own payload.
    def run(payload, as_of, tag):
        monkeypatch.setattr(live, "_cache_dir_override", tmp_path / tag)
        edgar["payloads"]["AAA"] = payload
        return engine.calculate_fundamental_metrics(
            {"AAA": _fund_dto("AAA")}, as_of=as_of)["AAA"]

    a = run(base, AS_OF, "a")
    b = run(perturbed, AS_OF, "b")
    assert _row_bits(a) == _row_bits(b)
    assert math.isfinite(a["accrual_ratio"]) and math.isfinite(a["gross_profitability"])

    # Non-vacuity 1: the same perturbation IS visible once the as-of date
    # passes the perturbed filings -- so the test can detect a leak.
    later = date(2024, 5, 1)
    c = run(base, later, "c")
    d = run(perturbed, later, "d")
    assert _row_bits(c) != _row_bits(d)

    # Non-vacuity 2: changing a point filed BEFORE the cutoff does change the
    # output (the inputs are really read).
    early = copy.deepcopy(base)
    early["facts"]["us-gaap"]["Assets"]["units"]["USD"][1]["val"] = 2400.0  # filed 2023-10-25
    e = run(early, AS_OF, "e")
    assert _row_bits(e) != _row_bits(a)


def test_fact_filed_exactly_on_as_of_is_visible_day_after_is_not(edgar):
    """The PIT key is the SEC ``filed`` date, inclusive: a 10-Q filed on the
    as-of date counts, one filed the next day does not (even though its
    period END is long past)."""
    edgar["payloads"]["AAA"] = _payload()
    on_day = live.live_sneqr_quality_inputs(["AAA"], date(2023, 10, 25))["AAA"]
    day_before = live.live_sneqr_quality_inputs(["AAA"], date(2023, 10, 24))["AAA"]
    # Assets 1200 (filed 2023-10-25) vs 1000 (filed 2023-02-15).
    assert on_day["gross_profitability"] == pytest.approx(460 / 1200)
    # Day before: GP TTM to 2023-06-30 = 100 + 110 + 110 + 120 = 440, Assets 1000.
    assert day_before["gross_profitability"] == pytest.approx(440 / 1000)


# ---------------------------------------------------------------------------
# Cache: hit, TTL expiry, corrupt / malformed / future files, atomic writes
# ---------------------------------------------------------------------------

class _Clock:
    def __init__(self, t: float = 1_700_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_cache_hit_makes_no_edgar_request(edgar):
    edgar["payloads"]["AAA"] = _payload()
    clock = _Clock()
    first, src1 = live.load_companyfacts("AAA", now_fn=clock)
    assert src1 == "edgar" and edgar["calls"] == {"cik": 1, "facts": 1}
    clock.t += live.CACHE_TTL_SECONDS - 1
    second, src2 = live.load_companyfacts("AAA", now_fn=clock)
    assert src2 == "cache"
    assert edgar["calls"] == {"cik": 1, "facts": 1}  # not even a CIK lookup
    assert second == first
    # Only the SNEQR tags are stored.
    body = json.loads(live._cache_path("AAA").read_text())
    assert set(body["companyfacts"]["facts"]["us-gaap"]) <= set(sq.SNEQR_US_GAAP_CONCEPTS)


def test_cache_ttl_expiry_refetches(edgar):
    edgar["payloads"]["AAA"] = _payload()
    clock = _Clock()
    live.load_companyfacts("AAA", now_fn=clock)
    clock.t += live.CACHE_TTL_SECONDS + 1
    _, src = live.load_companyfacts("AAA", now_fn=clock)
    assert src == "edgar"
    assert edgar["calls"]["facts"] == 2
    # The refreshed entry is stamped with the new time and is a hit again.
    _, src = live.load_companyfacts("AAA", now_fn=clock)
    assert src == "cache"


@pytest.mark.parametrize("content", [
    "{not json",
    "",
    json.dumps([1, 2, 3]),
    json.dumps({"schema": 999, "fetched_at_epoch": 1.0, "companyfacts": {"facts": {}}}),
    json.dumps({"schema": 1, "companyfacts": {"facts": {}}}),  # no timestamp
    json.dumps({"schema": 1, "fetched_at_epoch": "NaN", "companyfacts": {"facts": {}}}),
    json.dumps({"schema": 1, "fetched_at_epoch": 1_700_000_000.0, "companyfacts": "x"}),
])
def test_corrupt_or_malformed_cache_refetches_and_heals(edgar, content):
    edgar["payloads"]["AAA"] = _payload()
    path = live._cache_path("AAA")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    clock = _Clock()
    facts, src = live.load_companyfacts("AAA", now_fn=clock)
    assert src == "edgar" and facts is not None
    # The bad file was replaced by a valid one.
    _, src = live.load_companyfacts("AAA", now_fn=clock)
    assert src == "cache"


def test_fresh_entry_from_the_previous_schema_is_a_miss(edgar):
    """A version-1 entry was trimmed before the ASC 606 revenue tag was kept,
    so it must be re-fetched even while it is younger than the TTL; serving it
    would leave revenue-minus-cost NaN for up to 24 h."""
    assert live.CACHE_SCHEMA_VERSION >= 2
    edgar["payloads"]["AAA"] = _payload()
    clock = _Clock()
    path = live._cache_path("AAA")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": 1, "fetched_at_epoch": clock(),
                                "companyfacts": {"facts": {"us-gaap": {}}}}))
    _, src = live.load_companyfacts("AAA", now_fn=clock)
    assert src == "edgar"


def test_trimmed_payload_keeps_the_asc606_revenue_tag():
    tag = "RevenueFromContractWithCustomerExcludingAssessedTax"
    full = {"facts": {"us-gaap": {tag: {"units": {"USD": []}},
                                  "CostsAndExpenses": {"units": {"USD": []}}}}}
    kept = live.trim_companyfacts(full)["facts"]["us-gaap"]
    assert tag in kept and "CostsAndExpenses" not in kept


def test_trimmed_payload_keeps_the_profitloss_tag():
    full = {"facts": {"us-gaap": {"ProfitLoss": {"units": {"USD": []}}}}}
    assert "ProfitLoss" in live.trim_companyfacts(full)["facts"]["us-gaap"]


def test_older_schema_entry_logs_info_not_a_malformed_warning(edgar, caplog):
    """A version bump re-fetches every entry once; that is expected, so it
    must not log one "malformed" WARNING per ticker."""
    edgar["payloads"]["AAA"] = _payload()
    clock = _Clock()
    path = live._cache_path("AAA")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema": live.CACHE_SCHEMA_VERSION - 1,
                                "fetched_at_epoch": clock(),
                                "companyfacts": {"facts": {"us-gaap": {}}}}))
    with caplog.at_level("INFO", logger=live.logger.name):
        _, src = live.load_companyfacts("AAA", now_fn=clock)
    assert src == "edgar"
    mine = [r for r in caplog.records if "AAA.json" in r.getMessage()]
    assert mine and all(r.levelname == "INFO" for r in mine)


def test_future_dated_cache_entry_is_not_trusted(edgar):
    edgar["payloads"]["AAA"] = _payload()
    clock = _Clock()
    live.load_companyfacts("AAA", now_fn=clock)
    clock.t -= 3600  # clock moved back: the entry now looks like it is from the future
    _, src = live.load_companyfacts("AAA", now_fn=clock)
    assert src == "edgar"


def test_failed_fetch_is_not_cached_and_gives_nan(edgar):
    edgar["payloads"]["AAA"] = {}  # fetch_companyfacts' failure value
    out = live.live_sneqr_quality_inputs(["AAA"], AS_OF)
    assert math.isnan(out["AAA"]["accrual_ratio"])
    assert not live._cache_path("AAA").exists()
    # Next cycle retries.
    edgar["payloads"]["AAA"] = _payload()
    out = live.live_sneqr_quality_inputs(["AAA"], AS_OF)
    assert out["AAA"]["accrual_ratio"] == pytest.approx(EXPECTED_ACCRUAL)


def test_cache_unreadable_and_fetch_failing_is_nan_not_crash(edgar, monkeypatch):
    def _bad_read(path, now):
        raise OSError("disk gone")

    monkeypatch.setattr(live, "_read_cache", _bad_read)
    edgar["payloads"]["AAA"] = _payload()
    out = live.live_sneqr_quality_inputs(["AAA", "BBB"], AS_OF)
    assert math.isnan(out["AAA"]["accrual_ratio"]) and math.isnan(out["BBB"]["gross_profitability"])


def test_cache_write_is_atomic_and_leaves_no_temp_files(edgar, monkeypatch):
    edgar["payloads"]["AAA"] = _payload()
    live.load_companyfacts("AAA")
    files = sorted(p.name for p in live.cache_dir().iterdir())
    assert files == ["AAA.json"]

    # A failing os.replace leaves neither a partial target nor a temp file,
    # and the value is still returned this cycle.
    edgar["payloads"]["BBB"] = _payload()

    def _boom(src, dst):
        raise OSError("replace failed")

    monkeypatch.setattr(live.os, "replace", _boom)
    facts, src = live.load_companyfacts("BBB")
    assert src == "edgar" and facts is not None
    assert sorted(p.name for p in live.cache_dir().iterdir()) == ["AAA.json"]


def test_cache_dir_is_redirected_in_tests_and_defaults_under_local_data_root(monkeypatch):
    # The root conftest fixture points it at a temp dir...
    assert "isolated_sneqr_companyfacts_cache" in str(live.cache_dir())
    # ...and the production default lives under LOCAL_DATA_ROOT.
    monkeypatch.setattr(live, "_cache_dir_override", None)
    assert live.cache_dir() == settings.LOCAL_DATA_ROOT / "edgar_companyfacts_cache"


# ---------------------------------------------------------------------------
# Failure isolation and the per-cycle time budget
# ---------------------------------------------------------------------------

def test_one_ticker_raising_does_not_abort_the_others(edgar, monkeypatch):
    for t in ("AAA", "BAD", "CCC"):
        edgar["payloads"][t] = _payload()
    edgar["raise_for"].add("BAD")
    out = live.live_sneqr_quality_inputs(["AAA", "BAD", "CCC"], AS_OF)
    assert math.isnan(out["BAD"]["accrual_ratio"]) and math.isnan(out["BAD"]["gross_profitability"])
    for t in ("AAA", "CCC"):
        assert out[t]["accrual_ratio"] == pytest.approx(EXPECTED_ACCRUAL)

    # An exception inside the ratio math is contained the same way.
    real = live.sneqr_quality_ratios_asof

    def _flaky(facts, as_of, **kwargs):
        if facts.get("entityName") == "Broken":
            raise ZeroDivisionError("bad facts")
        return real(facts, as_of, **kwargs)

    monkeypatch.setattr(live, "sneqr_quality_ratios_asof", _flaky)
    broken = _payload()
    broken["entityName"] = "Broken"
    edgar["payloads"]["DDD"] = broken
    out = live.live_sneqr_quality_inputs(["DDD", "EEE_NOCIK", "AAA"], AS_OF)
    assert math.isnan(out["DDD"]["accrual_ratio"])
    assert math.isnan(out["EEE_NOCIK"]["accrual_ratio"])
    assert out["AAA"]["gross_profitability"] == pytest.approx(EXPECTED_GP)


def test_one_ticker_raising_inside_processing_engine_keeps_the_rest(engine, edgar, monkeypatch):
    monkeypatch.setattr(settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", True)
    for t in ("AAA", "BAD"):
        edgar["payloads"][t] = _payload()
    edgar["raise_for"].add("BAD")
    out = engine.calculate_fundamental_metrics({t: _fund_dto(t) for t in ("AAA", "BAD")}, as_of=AS_OF)
    assert out["AAA"]["accrual_ratio"] == pytest.approx(EXPECTED_ACCRUAL)
    assert math.isnan(out["BAD"]["accrual_ratio"])


def test_spent_budget_serves_cache_hits_but_fetches_nothing(edgar):
    edgar["payloads"]["AAA"] = _payload()
    edgar["payloads"]["BBB"] = _payload()
    live.load_companyfacts("AAA")  # warm AAA only
    calls_before = dict(edgar["calls"])
    out = live.live_sneqr_quality_inputs(["AAA", "BBB"], AS_OF, deadline=0.0)  # already past
    assert out["AAA"]["accrual_ratio"] == pytest.approx(EXPECTED_ACCRUAL)
    assert math.isnan(out["BBB"]["accrual_ratio"])
    assert edgar["calls"] == calls_before


def test_live_as_of_date_is_us_eastern():
    # 2023-11-02 02:00 UTC is still 2023-11-01 in New York.
    assert live.live_as_of_date(datetime(2023, 11, 2, 2, 0)) == date(2023, 11, 1)


# ---------------------------------------------------------------------------
# End to end: the live columns make SNEQR rank instead of staying inert
# ---------------------------------------------------------------------------

def test_end_to_end_flag_on_sneqr_ranks_the_universe(engine, edgar, monkeypatch):
    from signals.sector_quality_rank import SectorNeutralQualitySignal
    from tests.test_sector_quality_rank import _make_context

    tickers = [f"T{i}" for i in range(6)]
    for i, t in enumerate(tickers):
        # Only gross profit differs (x1.0 .. x1.5), so the expected order is
        # unambiguous: accruals are identical, gross profitability rises with i.
        payload = _payload()
        for point in payload["facts"]["us-gaap"]["GrossProfit"]["units"]["USD"]:
            point["val"] *= 1.0 + 0.1 * i
        edgar["payloads"][t] = payload
    dtos = {t: _fund_dto(t) for t in tickers}

    def ranks_for(flag: bool) -> dict:
        monkeypatch.setattr(settings, "SNEQR_LIVE_QUALITY_FACTS_ENABLED", flag)
        fund = engine.calculate_fundamental_metrics(dtos, as_of=AS_OF)
        df = engine.compile_dashboard({}, fund, {})
        ctx = _make_context()
        SectorNeutralQualitySignal().pre_compute(df, ctx)
        return dict(ctx.sector_quality_ranks or {})

    assert ranks_for(False) == {}
    ranks = ranks_for(True)
    assert set(ranks) == set(tickers)
    ordered = [ranks[t] for t in tickers]
    assert ordered == sorted(ordered) and ordered[0] == 0.0 and ordered[-1] == 1.0


# ---------------------------------------------------------------------------
# Live staleness cap (LIVE_MAX_FACT_AGE_DAYS)
# ---------------------------------------------------------------------------
# In _payload() the newest facts any later as-of date can see are the FY2023
# 10-K (filed 2024-02-20): flows ending 2023-12-31 and Assets at 2023-12-31.

_LAST_PERIOD_END = date(2023, 12, 31)


def test_live_cap_constant_is_about_eighteen_months():
    assert live.LIVE_MAX_FACT_AGE_DAYS == 548


def test_stale_facts_give_nan_live_but_uncapped_math_is_unchanged(edgar):
    """A filer silent for ~20 months: the live path reports NaN (no stale
    ranking), while the shared math with no cap (backfill/harness) still
    returns the FY2023 ratios, so the offline paths are untouched."""
    edgar["payloads"]["AAA"] = _payload()
    as_of = date(2025, 9, 1)  # 610 days after the last period end
    row = live.live_sneqr_quality_inputs(["AAA"], as_of)["AAA"]
    assert math.isnan(row["accrual_ratio"])
    assert math.isnan(row["gross_profitability"])

    uncapped = sq.sneqr_quality_ratios_asof(_payload(), as_of)
    # FY2023 annual: NI 150, CFO 95, GP 500, Assets 1500.
    assert uncapped["accrual_ratio"] == pytest.approx(-(150 - 95) / 1500)
    assert uncapped["gross_profitability"] == pytest.approx(500 / 1500)


def test_cap_boundary_is_inclusive_of_the_last_allowed_day():
    payload = _payload()
    cap = live.LIVE_MAX_FACT_AGE_DAYS
    on_edge = _LAST_PERIOD_END + timedelta(days=cap)
    past_edge = on_edge + timedelta(days=1)
    inside = sq.sneqr_quality_ratios_asof(payload, on_edge, max_period_age_days=cap)
    outside = sq.sneqr_quality_ratios_asof(payload, past_edge, max_period_age_days=cap)
    assert inside["accrual_ratio"] == pytest.approx(-(150 - 95) / 1500)
    assert inside["gross_profitability"] == pytest.approx(500 / 1500)
    assert math.isnan(outside["accrual_ratio"])
    assert math.isnan(outside["gross_profitability"])


def test_stale_assets_alone_blank_both_ratios():
    """Fresh flows but an Assets instant past the cap: both ratios divide by
    Assets, so both are NaN rather than scaled by an old balance sheet."""
    payload = _payload()
    as_of = date(2024, 3, 1)
    # Keep only the oldest Assets point (2022-12-31, 426 days before as_of).
    payload["facts"]["us-gaap"]["Assets"]["units"]["USD"] = [
        _pt(None, "2022-12-31", 1000.0, "2023-02-15", "10-K")]
    capped = sq.sneqr_quality_ratios_asof(payload, as_of, max_period_age_days=365)
    assert math.isnan(capped["accrual_ratio"])
    assert math.isnan(capped["gross_profitability"])
    uncapped = sq.sneqr_quality_ratios_asof(payload, as_of)
    assert math.isfinite(uncapped["accrual_ratio"])
    assert math.isfinite(uncapped["gross_profitability"])


def _ifrs_payload():
    def pt(start, end, val, filed="2023-03-10", form="20-F"):
        p = {"end": end, "val": val, "filed": filed, "form": form}
        if start:
            p["start"] = start
        return p
    usd = lambda pts: {"units": {"USD": pts}}  # noqa: E731
    return {"cik": 1, "entityName": "IFRS Co", "facts": {
        "dei": {"EntityCommonStockSharesOutstanding": usd([])},
        "ifrs-full": {
            "ProfitLoss": usd([pt("2022-01-01", "2022-12-31", 100)]),
            "CashFlowsFromUsedInOperatingActivities": usd([pt("2022-01-01", "2022-12-31", 80)]),
            "Assets": usd([pt(None, "2022-12-31", 1000)]),
            "Revenue": usd([pt("2022-01-01", "2022-12-31", 900)]),
            "OtherComprehensiveIncome": usd([pt("2022-01-01", "2022-12-31", 5)]),
        },
    }}


def test_trimmed_ifrs_payload_keeps_ifrs_tags_and_gives_identical_ratios():
    """SHEL shape: an ifrs-full filer's trimmed cache entry must keep the
    IFRS tags (schema 4) and give the same ratios as the full payload."""
    full = _ifrs_payload()
    trimmed = live.trim_companyfacts(full)
    assert set(trimmed["facts"]["ifrs-full"]) == {
        "ProfitLoss", "CashFlowsFromUsedInOperatingActivities", "Assets", "Revenue"}
    assert "dei" not in trimmed["facts"]
    as_of = date(2023, 6, 1)
    a = sq.sneqr_quality_ratios_asof(full, as_of)
    b = sq.sneqr_quality_ratios_asof(trimmed, as_of)
    assert a["accrual_ratio"] == pytest.approx(-(100 - 80) / 1000)
    assert _row_bits(a) == _row_bits(b)


def test_cache_schema_is_5_for_the_filing_marker():
    # A schema-3 entry was trimmed to us-gaap only (no ifrs-full facts) and a
    # schema-4 entry stores no filing marker: both must re-fetch. 5 keeps the
    # IFRS tags (4) and adds the marker the no-refetch check keys on.
    assert live.CACHE_SCHEMA_VERSION == 5
    assert "ifrs-full" in live.SNEQR_CONCEPTS_BY_NAMESPACE


# ---------------------------------------------------------------------------
# SEC companyfacts 404: negative cache (docs/known_issues/log_hygiene_kelly_edgar_entryprice_2026_12.md)
# ---------------------------------------------------------------------------


@pytest.fixture
def http(monkeypatch):
    """Real ``fetch_companyfacts_status`` over a patched ``_http_get``:
    ``mode`` is 404, 503 or "ok"; ``calls`` counts companyfacts requests."""
    import urllib.error

    from data import edgar_fundamentals as ef

    state = {"mode": 404, "calls": 0}

    def _http_get(url):
        state["calls"] += 1
        if state["mode"] == "ok":
            return json.dumps(_payload()).encode("utf-8")
        raise urllib.error.HTTPError(url, state["mode"], "err", {}, None)

    monkeypatch.setattr(ef, "_http_get", _http_get)
    monkeypatch.setattr(ef, "get_cik", lambda t: "0001103838")
    monkeypatch.setattr(ef, "fetch_submissions", lambda cik: {})
    return state


def test_404_is_negative_cached_and_not_re_requested(http):
    clock = _Clock()
    first, src1 = live.load_companyfacts("IBN", now_fn=clock)
    clock.t += 3600 * 24
    second, src2 = live.load_companyfacts("IBN", now_fn=clock)
    assert first is None and second is None
    assert src1 == src2 == "unavailable: no XBRL companyfacts (404)"
    assert http["calls"] == 1
    # Values stay NaN, never a placeholder.
    out = live.live_sneqr_quality_inputs(["IBN"], AS_OF, now_fn=clock)
    assert math.isnan(out["IBN"]["accrual_ratio"]) and math.isnan(out["IBN"]["gross_profitability"])
    assert http["calls"] == 1


def test_404_negative_entry_never_serves_as_facts(http):
    live.load_companyfacts("IBN", now_fn=_Clock())
    path = live._cache_path("IBN")
    assert json.loads(path.read_text())["not_found"] is True
    assert live._read_cache(path, _Clock()()) is None


def test_503_is_retried_every_call_and_nothing_cached(http):
    http["mode"] = 503
    clock = _Clock()
    for _ in range(3):
        facts, src = live.load_companyfacts("IBN", now_fn=clock)
        assert facts is None and src == "unavailable: EDGAR companyfacts fetch failed"
    assert http["calls"] == 3
    assert not live._cache_path("IBN").exists()


def test_negative_entry_older_than_30_days_refetches(http):
    clock = _Clock()
    live.load_companyfacts("IBN", now_fn=clock)
    assert http["calls"] == 1
    clock.t += live.NOT_FOUND_TTL_SECONDS - 1
    live.load_companyfacts("IBN", now_fn=clock)
    assert http["calls"] == 1  # still honored
    clock.t += 2
    http["mode"] = "ok"
    facts, src = live.load_companyfacts("IBN", now_fn=clock)
    assert src == "edgar" and facts is not None
    assert http["calls"] == 2
    assert "not_found" not in json.loads(live._cache_path("IBN").read_text())
