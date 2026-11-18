"""Dividend growth rate (DGR) is measured from comparable, current years only.

``FundamentalDataDTO._calculate_dividend_growth_rate`` is the only DGR source
behind the Gordon fair value and the dividend payback horizon. It compares
trailing-12-month dividend sums anchored at the last payment with the same
window N years earlier, using only windows holding a full year of payments at
the inferred frequency, and returns NaN for stale (suspended) payers
(CONSTRAINT #4). The calendar-year rule it replaced used a partial first year
as the base (a Q4 initiation gave ~41%, clamped to 15%) and kept reporting
growth for a payer that had stopped paying.

Also covers ``from_raw_dict``'s price selection: a NaN ``currentPrice`` (the
FMP path's missing-quote value) must fall through to a measured
``previousClose`` instead of winning an ``or`` chain because NaN is truthy.
"""
from __future__ import annotations

import math
from datetime import datetime

import pandas as pd
import pytest

from dto_models import FundamentalDataDTO

DGR = FundamentalDataDTO._calculate_dividend_growth_rate
AS_OF = datetime(2026, 11, 18)
QUARTERLY = (2, 5, 8, 11)


def _payer(start_year: int, end: datetime, *, months=QUARTERLY, base: float = 1.0,
           growth: float = 0.05, day: int = 15, tz: str | None = None,
           start: datetime | None = None) -> pd.Series:
    """Per-payment amounts raised by ``growth`` each calendar year."""
    dates, amounts = [], []
    for year in range(start_year, end.year + 1):
        for month in months:
            ts = pd.Timestamp(year, month, day)
            if ts <= pd.Timestamp(end) and (start is None or ts >= pd.Timestamp(start)):
                dates.append(ts)
                amounts.append(base * (1.0 + growth) ** (year - start_year))
    idx = pd.DatetimeIndex(dates)
    if tz:
        idx = idx.tz_localize(tz)
    return pd.Series(amounts, index=idx, dtype="float64")


class TestRegularHistories:
    def test_clean_quarterly_five_percent_grower(self):
        assert DGR({}, _payer(2015, AS_OF), as_of=AS_OF) == pytest.approx(0.05, abs=1e-9)

    def test_tz_aware_index_same_result(self):
        naive = DGR({}, _payer(2015, AS_OF), as_of=AS_OF)
        aware = DGR({}, _payer(2015, AS_OF, tz="America/New_York"), as_of=AS_OF)
        assert aware == pytest.approx(naive, abs=1e-12)

    def test_monthly_payer(self):
        s = _payer(2018, AS_OF, months=range(1, 13), growth=0.03)
        assert DGR({}, s, as_of=AS_OF) == pytest.approx(0.03, abs=1e-9)

    def test_semiannual_payer(self):
        s = _payer(2018, AS_OF, months=(4, 10), growth=0.06)
        assert DGR({}, s, as_of=AS_OF) == pytest.approx(0.06, abs=1e-9)

    def test_annual_payer(self):
        s = _payer(2018, AS_OF, months=(6,), growth=0.04)
        assert DGR({}, s, as_of=AS_OF) == pytest.approx(0.04, abs=1e-9)

    def test_date_drift_does_not_break_measurement(self):
        # Pay dates wander +-10 days year to year, as real ex-dates do.
        base = _payer(2015, AS_OF)
        jitter = [pd.Timedelta(days=((i * 7) % 21) - 10) for i in range(len(base))]
        s = pd.Series(base.to_numpy(), index=base.index + pd.TimedeltaIndex(jitter))
        s = s[s.index <= pd.Timestamp(AS_OF)]
        assert DGR({}, s, as_of=AS_OF) == pytest.approx(0.05, abs=1e-9)

    def test_dividend_cut_is_negative_and_clamped(self):
        cut = _payer(2015, AS_OF, growth=-0.5)
        assert DGR({}, cut, as_of=AS_OF) == pytest.approx(-0.20)
        hot = _payer(2015, AS_OF, growth=0.40)
        assert DGR({}, hot, as_of=AS_OF) == pytest.approx(0.15)


class TestPartialFirstYear:
    def test_q4_initiation_not_used_as_base(self):
        # Initiated Nov 2021: the calendar-year rule compared one 2021 payment
        # with four in 2025 (~41% -> clamped 15%). The 2021 window is
        # incomplete, so the base is the first full year: a true 5%.
        s = _payer(2021, AS_OF, start=datetime(2021, 11, 1))
        assert DGR({}, s, as_of=AS_OF) == pytest.approx(0.05, abs=1e-9)

    def test_partial_latest_window_is_nan(self):
        # Two clean years, then a frequency change to monthly 3 months ago:
        # the latest 12 months are not a comparable year.
        s = _payer(2019, datetime(2026, 8, 15))
        extra = pd.Series([1.4, 1.4], index=pd.to_datetime(["2026-09-15", "2026-10-15"]))
        assert math.isnan(DGR({}, pd.concat([s, extra]), as_of=AS_OF))


class TestStaleOrUnmeasurable:
    def test_suspended_payer_is_nan(self):
        s = _payer(2015, datetime(2023, 6, 30))
        assert math.isnan(DGR({}, s, as_of=AS_OF))

    def test_one_missed_quarter_is_still_measured_two_is_stale(self):
        # Last paid Aug 15: ~95 days ago, one quarter late-ish -> measured.
        s = _payer(2015, datetime(2026, 8, 31))
        assert DGR({}, s, as_of=AS_OF) == pytest.approx(0.05, abs=1e-9)
        # Last paid May 15: ~187 days > 1.5 quarters + 30 days -> stale.
        s = _payer(2015, datetime(2026, 5, 31))
        assert math.isnan(DGR({}, s, as_of=AS_OF))

    def test_too_short_history_is_nan(self):
        # Five quarterly payments: no complete window a year back.
        s = _payer(2025, AS_OF, start=datetime(2025, 11, 1))
        assert len(s) == 5
        assert math.isnan(DGR({}, s, as_of=AS_OF))

    def test_single_payment_is_nan(self):
        s = pd.Series([0.5], index=pd.to_datetime(["2026-10-01"]))
        assert math.isnan(DGR({}, s, as_of=AS_OF))

    def test_none_empty_and_non_series_are_nan(self):
        assert math.isnan(DGR({}, None, as_of=AS_OF))
        assert math.isnan(DGR({}, pd.Series(dtype="float64"), as_of=AS_OF))
        assert math.isnan(DGR({}, [1.0, 2.0], as_of=AS_OF))

    def test_nan_and_zero_amounts_ignored(self):
        s = _payer(2015, AS_OF)
        junk = pd.Series([float("nan"), 0.0], index=pd.to_datetime(["2026-03-01", "2026-04-01"]))
        assert DGR({}, pd.concat([s, junk]).sort_index(), as_of=AS_OF) == pytest.approx(
            0.05, abs=1e-9)


class TestLookaheadFree:
    def test_future_dated_entries_ignored(self):
        s = _payer(2015, AS_OF)
        future = pd.Series([99.0], index=pd.to_datetime(["2027-02-15"]))
        assert DGR({}, pd.concat([s, future]), as_of=AS_OF) == DGR({}, s, as_of=AS_OF)

    def test_perturbing_the_future_leaves_the_past_bit_identical(self):
        past_asof = datetime(2024, 1, 10)
        full = _payer(2015, AS_OF)
        mutated = full.copy()
        mutated[mutated.index > pd.Timestamp(past_asof)] *= 7.0
        assert DGR({}, full, as_of=past_asof) == DGR({}, mutated, as_of=past_asof)
        assert DGR({}, full, as_of=past_asof) == pytest.approx(0.05, abs=1e-9)

    def test_default_as_of_is_now(self):
        s = _payer(2015, datetime.now())
        assert DGR({}, s) == pytest.approx(0.05, abs=1e-9)


class TestFromRawDictPrice:
    def test_nan_current_price_falls_back_to_previous_close(self):
        dto = FundamentalDataDTO.from_raw_dict(
            "XYZ", {"currentPrice": float("nan"), "previousClose": 41.5})
        assert dto.price == 41.5

    def test_current_price_preferred_when_measured(self):
        dto = FundamentalDataDTO.from_raw_dict(
            "XYZ", {"currentPrice": 42.0, "previousClose": 41.5})
        assert dto.price == 42.0

    def test_both_missing_or_nan_is_not_reported(self):
        for info in ({}, {"currentPrice": float("nan"), "previousClose": float("nan")},
                     {"currentPrice": None, "previousClose": "N/A"}):
            assert math.isnan(FundamentalDataDTO.from_raw_dict("XYZ", info).price), info

    def test_non_positive_and_inf_prices_skipped(self):
        dto = FundamentalDataDTO.from_raw_dict(
            "XYZ", {"currentPrice": 0.0, "previousClose": float("inf")})
        assert math.isnan(dto.price)
        dto = FundamentalDataDTO.from_raw_dict(
            "XYZ", {"currentPrice": -3.0, "previousClose": 40.0})
        assert dto.price == 40.0

    def test_dividends_feed_measured_growth(self):
        divs = _payer(2015, datetime.now())
        dto = FundamentalDataDTO.from_raw_dict("XYZ", {"currentPrice": 50.0}, divs)
        assert dto.dividend_growth_rate == pytest.approx(0.05, abs=1e-9)
