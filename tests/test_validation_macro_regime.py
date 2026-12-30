"""
tests/test_validation_macro_regime.py

Tests for scripts.refresh_validations's macro_regime_pit adapter -- the
honest backtest for the Regime Navigator Pilot (pilots/catalog.py).

Fast, fully-offline unit tests (default suite) cover:
  * _asof_align's point-in-time alignment semantics
  * _reconstruct_macro_regime_series reusing the REAL dto_models.MacroEconomicDTO
    (not a re-implementation), including the documented v1 caveats (no HMM
    downgrade replay, degrade-to-None on missing series)
  * _build_macro_regime_adapter's diagnostic score formula fidelity against
    signals/macro_regime.py's exact point scale, the risk-parity/macro-scaled
    "MacroRegime_TrendGated" portfolio construction, and no-lookahead
    (.shift(1)) discipline

One @pytest.mark.network + FRED-key-gated integration test exercises the
adapter against real persisted FRED history end-to-end through
StrategyValidationHarness -- asserting only that the report is well-formed,
NEVER that deployable is True (CONSTRAINT #4: an honest proxy backtest is
not expected to clear the deployability bar on its own).
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from dto_models import MacroEconomicDTO
from settings import settings
from scripts.refresh_validations import (
    BAA_MIN_HISTORY_OBS,
    _asof_align,
    _asof_align_released,
    _baa_on_high_yield_scale,
    _build_macro_regime_adapter,
    _build_replay_macro_dtos,
    _reconstruct_macro_regime_series,
    _sahm_from_unrate,
    _unrate_release_dates,
)


@pytest.fixture(autouse=True)
def _liquid_dollar_volume(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every name trades $100M a day, so synthetic-price tests never open the bar
    store (the liquidity floor is tested in test_validation_liquidity_floor.py)."""
    if request.node.get_closest_marker("network"):
        return
    import scripts.refresh_validations as rv

    def _liquid(tickers, first_date, last_date, *, force=False):
        return pd.DataFrame(100e6, index=pd.bdate_range("1998-01-01", "2030-12-31"), columns=list(tickers))

    monkeypatch.setattr(rv, "_load_dollar_volume", _liquid)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _synthetic_macro_series(n_days: int = 1000, start: str = "2015-01-01"):
    idx = pd.bdate_range(start=start, periods=n_days)
    rng = np.random.RandomState(11)
    vix = pd.Series(15.0 + rng.normal(0, 3, n_days).cumsum() * 0.02, index=idx).clip(lower=9.0)
    t10y2y = pd.Series(0.5 + rng.normal(0, 0.03, n_days).cumsum() * 0.01, index=idx)
    oas = pd.Series(3.0 + rng.normal(0, 0.2, n_days).cumsum() * 0.02, index=idx).clip(lower=1.0)
    monthly_idx = pd.date_range(
        start=pd.Timestamp(start) - pd.DateOffset(years=1), end=idx[-1], freq="MS"
    )
    unrate = pd.Series(
        5.0 + rng.normal(0, 0.1, len(monthly_idx)).cumsum() * 0.05, index=monthly_idx
    ).clip(lower=3.0)
    return idx, vix, t10y2y, oas, unrate


def _synthetic_closes(tickers, idx, seed: int = 3) -> pd.DataFrame:
    rng = np.random.RandomState(seed)
    data = {}
    for t in tickers:
        rets = rng.normal(0.0003, 0.01, len(idx))
        data[t] = 100.0 * np.cumprod(1 + rets)
    return pd.DataFrame(data, index=idx)


# ---------------------------------------------------------------------------
# TestAsofAlign
# ---------------------------------------------------------------------------

class TestAsofAlign:
    def test_empty_series_degrades_to_all_nan(self) -> None:
        common_index = pd.bdate_range("2020-01-01", periods=10)
        result = _asof_align(pd.Series(dtype=float), common_index)
        assert len(result) == 10
        assert result.isna().all()

    def test_backward_fill_carries_last_known_value(self) -> None:
        common_index = pd.bdate_range("2020-01-01", periods=10)
        # Sparse series: one value on day 0, another on day 5.
        sparse = pd.Series(
            [1.0, 2.0], index=[common_index[0], common_index[5]]
        )
        result = _asof_align(sparse, common_index)
        assert result.iloc[0] == 1.0
        assert result.iloc[3] == 1.0  # carried forward, no future leakage
        assert result.iloc[5] == 2.0
        assert result.iloc[9] == 2.0

    def test_never_uses_future_value(self) -> None:
        """A date strictly before the series' first timestamp must be NaN,
        never backward-filled from a future value (CONSTRAINT #4)."""
        common_index = pd.bdate_range("2020-01-01", periods=5)
        late_series = pd.Series([9.0], index=[common_index[3]])
        result = _asof_align(late_series, common_index)
        assert result.iloc[0:3].isna().all()
        assert result.iloc[3] == 9.0
        assert result.iloc[4] == 9.0


# ---------------------------------------------------------------------------
# TestSahmPointInTime -- formula, publication lag and gap handling, pinned
# against real FRED data (UNRATE and SAHMCURRENT, copied as literals)
# ---------------------------------------------------------------------------

# FRED UNRATE, 2023-01 .. 2024-09 (reference month -> rate, %).
_UNRATE_2023_2024 = [
    3.5, 3.6, 3.5, 3.4, 3.6, 3.6, 3.5, 3.7, 3.7, 3.9, 3.7, 3.8,  # 2023
    3.7, 3.9, 3.9, 3.9, 3.9, 4.1, 4.2, 4.2, 4.1,                 # 2024-01..09
]
# FRED SAHMCURRENT for 2024-03 .. 2024-09 (the first months with a full
# 15-month window inside the slice above). 2024-07 = 0.50 is the real trigger
# the old unshifted formula missed (it gave 0.47).
_FRED_SAHM_2024_03_09 = [0.33, 0.40, 0.40, 0.43, 0.50, 0.57, 0.53]

# FRED UNRATE, 2024-06 .. 2025-12. October 2025 was never published (2025
# federal shutdown); HistoricalStore.get_macro omits a missing month rather
# than storing NaN, so the row is simply absent here.
_UNRATE_2024_2025_GAP = {
    "2024-06-01": 4.1, "2024-07-01": 4.2, "2024-08-01": 4.2, "2024-09-01": 4.1,
    "2024-10-01": 4.1, "2024-11-01": 4.2, "2024-12-01": 4.1, "2025-01-01": 4.0,
    "2025-02-01": 4.2, "2025-03-01": 4.2, "2025-04-01": 4.2, "2025-05-01": 4.3,
    "2025-06-01": 4.1, "2025-07-01": 4.3, "2025-08-01": 4.3, "2025-09-01": 4.4,
    "2025-11-01": 4.5, "2025-12-01": 4.4,
}


def _unrate_2023_2024() -> pd.Series:
    idx = pd.date_range("2023-01-01", periods=len(_UNRATE_2023_2024), freq="MS")
    return pd.Series(_UNRATE_2023_2024, index=idx)


def _unrate_gap() -> pd.Series:
    s = pd.Series(_UNRATE_2024_2025_GAP)
    s.index = pd.DatetimeIndex(s.index)
    return s


class TestSahmPointInTime:
    def test_known_answer_matches_fred_sahmcurrent(self) -> None:
        """Values (re-keyed back to reference month) equal FRED SAHMCURRENT."""
        pit = _sahm_from_unrate(_unrate_2023_2024())
        ref_months = pd.date_range("2024-03-01", "2024-09-01", freq="MS")
        got = pit.reindex(_unrate_release_dates(ref_months))
        assert got.tolist() == pytest.approx(_FRED_SAHM_2024_03_09, abs=1e-9)
        # Nothing before the first full 15-month window is a real reading.
        early = pit.loc[: _unrate_release_dates(pd.DatetimeIndex(["2024-02-01"]))[0]]
        assert early.isna().all()

    def test_release_lag_month_end_of_following_month(self) -> None:
        """July 2024 (0.50) became public on 2024-08-02; the conservative rule
        makes it visible from 2024-08-31, never earlier. On 2024-08-30 the
        latest visible reading is still June 2024 (0.43)."""
        days = pd.date_range("2024-08-01", "2024-09-02", freq="D")
        daily = _asof_align(_sahm_from_unrate(_unrate_2023_2024()), days)
        assert daily.loc["2024-08-30"] == pytest.approx(0.43)
        assert daily.loc["2024-08-31"] == pytest.approx(0.50)
        assert daily.loc["2024-08-01"] == pytest.approx(0.43)

    def test_release_dates_rule_and_late_release_override(self) -> None:
        months = pd.DatetimeIndex(["2024-01-01", "2024-07-01", "2024-12-01", "2025-09-01"])
        assert list(_unrate_release_dates(months)) == [
            pd.Timestamp("2024-02-29"),
            pd.Timestamp("2024-08-31"),
            pd.Timestamp("2025-01-31"),
            pd.Timestamp("2025-11-20"),  # shutdown-delayed September 2025 report
        ]

    def test_perturbing_later_unrate_never_changes_earlier_values(self) -> None:
        """No lookahead: changing UNRATE for months after M leaves every daily
        Sahm value before M+1's release date bit-identical."""
        unrate = _unrate_2023_2024()
        days = pd.date_range("2024-01-01", "2024-12-31", freq="D")
        base = _asof_align(_sahm_from_unrate(unrate), days)

        cutoff_month = pd.Timestamp("2024-05-01")
        perturbed = unrate.copy()
        perturbed.loc[perturbed.index > cutoff_month] += 3.0
        pert = _asof_align(_sahm_from_unrate(perturbed), days)

        next_release = _unrate_release_dates(pd.DatetimeIndex(["2024-06-01"]))[0]
        before = days < next_release
        pd.testing.assert_series_equal(base[before], pert[before])
        # ...and the perturbation is visible once June is published.
        assert not base[~before].equals(pert[~before])

    def test_october_2025_gap_is_nan_not_stretched(self) -> None:
        """The missing October 2025 month makes every window containing it
        NaN; the as-of lookup must return NaN, not carry September forward
        or run a positional window across the gap."""
        days = pd.date_range("2025-09-01", "2026-02-28", freq="D")
        daily = _asof_align(_sahm_from_unrate(_unrate_gap()), days)
        assert daily.loc["2025-09-30"] == pytest.approx(0.13)   # August 2025
        assert daily.loc["2025-11-19"] == pytest.approx(0.13)   # Sept not out yet
        assert daily.loc["2025-11-20"] == pytest.approx(0.23)   # Sept 2025 = FRED 0.23
        assert daily.loc["2025-11-29"] == pytest.approx(0.23)
        assert daily.loc["2025-11-30":].isna().all()            # Oct.. windows

    def test_empty_unrate_gives_empty(self) -> None:
        assert _sahm_from_unrate(pd.Series(dtype=float)).empty
        assert _sahm_from_unrate(None).empty

    def test_regime_reconstruction_uses_lagged_sahm(self) -> None:
        """A calm market whose only stress is the Sahm rule: the kill switch
        fires the day July 2024 (0.50) becomes visible, not before."""
        days = pd.bdate_range("2024-08-01", "2024-09-06")
        flat = lambda v: pd.Series(v, index=days)  # noqa: E731
        regime_df = _reconstruct_macro_regime_series(
            days, flat(15.0), flat(1.0), flat(3.0), _unrate_2023_2024()
        )
        assert not regime_df.loc[:"2024-08-30", "kill_switch"].any()
        assert regime_df.loc["2024-09-02":, "kill_switch"].all()

    def test_regime_reconstruction_gap_degrades_to_none(self) -> None:
        days = pd.bdate_range("2025-11-03", "2025-12-31")
        # The daily series start a month earlier: with the FRED release lag
        # (audit w013) the first day reads the previous session's value.
        flat = lambda v: pd.Series(v, index=pd.bdate_range("2025-10-01", "2025-12-31"))  # noqa: E731
        regime_df = _reconstruct_macro_regime_series(
            days, flat(15.0), flat(1.0), flat(3.0), _unrate_gap()
        )
        assert regime_df.loc[:"2025-11-28", "market_regime"].notna().all()
        assert regime_df.loc["2025-12-01":, "market_regime"].isna().all()
        assert not regime_df.loc["2025-12-01":, "kill_switch"].any()


class TestBuildReplayMacroDtos:
    """_build_signal_replay_adapter's per-date macro DTOs."""

    def test_same_sahm_as_regime_reconstruction(self) -> None:
        days = pd.bdate_range("2024-08-01", "2024-09-06")
        flat = lambda v: pd.Series(v, index=pd.bdate_range("2024-07-01", "2024-09-06"))  # noqa: E731
        unrate = _unrate_2023_2024()
        dtos = _build_replay_macro_dtos(days, flat(15.0), flat(1.0), flat(3.0), unrate)
        expected = _asof_align(_sahm_from_unrate(unrate), days)
        for d in days:
            assert dtos[d].sahm_rule_indicator == expected.loc[d]
            assert dtos[d].data_unavailable is False
        assert dtos[pd.Timestamp("2024-08-30")].killSwitch is False
        assert dtos[pd.Timestamp("2024-09-03")].killSwitch is True

    def test_missing_inputs_fail_closed_not_calm(self) -> None:
        """A date with a missing input (here the 2025-10 UNRATE gap) gets
        data_unavailable=True -> RECESSION + kill switch, and NaN for the
        missing reading -- never the old calm sahm=0.0 / VIX=15 placeholder."""
        days = pd.bdate_range("2025-11-03", "2025-12-31")
        flat = lambda v: pd.Series(v, index=days)  # noqa: E731
        dtos = _build_replay_macro_dtos(days, flat(15.0), flat(1.0), flat(3.0), _unrate_gap())

        known = dtos[pd.Timestamp("2025-11-20")]
        assert known.data_unavailable is False
        assert known.sahm_rule_indicator == pytest.approx(0.23)
        assert known.market_regime == "RISK ON"

        gap = dtos[pd.Timestamp("2025-12-01")]
        assert gap.data_unavailable is True
        assert np.isnan(gap.sahm_rule_indicator)
        assert gap.market_regime == "RECESSION"
        assert gap.killSwitch is True

    def test_baa_spread_fills_missing_hy_oas_like_the_pit_reconstruction(self) -> None:
        """Before local HY-OAS coverage the replay uses the Baa spread, as
        _reconstruct_macro_regime_series does, instead of failing every date
        closed; HY OAS still wins where present, and with neither the date
        fails closed."""
        days = pd.bdate_range("2024-08-01", "2024-08-15")
        flat = lambda v: pd.Series(v, index=pd.bdate_range("2024-07-01", "2024-08-15"))  # noqa: E731
        unrate = _unrate_2023_2024()
        hy_from_aug8 = pd.Series(4.0, index=days[days >= "2024-08-08"])
        calm_baa = pd.Series(2.0, index=pd.bdate_range("2020-01-02", "2024-08-15"))
        dtos = _build_replay_macro_dtos(
            days, flat(15.0), flat(1.0), hy_from_aug8, unrate, baa_spread=calm_baa
        )
        early, late = dtos[pd.Timestamp("2024-08-01")], dtos[pd.Timestamp("2024-08-12")]
        # A flat Baa has nothing below it: percentile 0, the calm end of the HY scale.
        assert early.data_unavailable is False and early.credit_spread == 3.0
        assert early.market_regime == "RISK ON"
        assert late.data_unavailable is False and late.credit_spread == 4.0

        no_credit = _build_replay_macro_dtos(
            days, flat(15.0), flat(1.0), pd.Series(dtype=float), unrate, baa_spread=None
        )
        assert all(d.data_unavailable for d in no_credit.values())

    def test_all_inputs_missing_fails_closed(self) -> None:
        days = pd.bdate_range("2020-01-01", periods=5)
        empty = pd.Series(dtype=float)
        dtos = _build_replay_macro_dtos(days, empty, empty, empty, empty)
        for d in days:
            assert dtos[d].data_unavailable is True
            assert np.isnan(dtos[d].vix) and np.isnan(dtos[d].sahm_rule_indicator)
            assert dtos[d].killSwitch is True


# ---------------------------------------------------------------------------
# TestBaaOnHighYieldScale -- credit stress before local HY OAS coverage
# ---------------------------------------------------------------------------

class TestBaaOnHighYieldScale:
    """The regime cut-offs are high-yield levels; Baa is ranked within its own
    past instead of being compared with them raw."""

    N = 1500
    IDX = pd.bdate_range("2010-01-04", periods=N)
    TAIL = IDX[-20:]

    def _baa(self, last: float) -> pd.Series:
        # A realistic calm range, 1.6 to 2.8, then the value under test.
        s = pd.Series(1.6 + 1.2 * np.random.RandomState(5).rand(self.N), index=self.IDX)
        s.loc[self.TAIL[0] - pd.offsets.BDay(1):] = last
        return s

    def _regimes(self, last: float, *, hy=None):
        flat = lambda v: pd.Series(v, index=self.IDX)  # noqa: E731
        unrate = pd.Series(5.0, index=pd.date_range("2008-01-01", self.IDX[-1], freq="MS"))
        args = (self.TAIL, flat(26.0), flat(1.0), pd.Series(dtype=float) if hy is None else flat(hy), unrate)
        pit = _reconstruct_macro_regime_series(*args, baa_spread=self._baa(last))["market_regime"]
        dtos = _build_replay_macro_dtos(*args, baa_spread=self._baa(last))
        replay = [dtos[d].market_regime for d in self.TAIL]
        assert replay == pit.tolist()  # both sites read the same credit input
        return set(replay)

    def test_a_stressed_baa_is_a_credit_event_not_risk_on(self) -> None:
        """Baa 3.3 is the widest in years; raw, it sits under the 4.5 cut-off."""
        assert self._regimes(3.3) == {"CREDIT EVENT"}
        assert self._regimes(3.3, hy=7.5) == {"CREDIT EVENT"}  # what high-yield says

    def test_middle_and_calm_baa(self) -> None:
        assert self._regimes(2.35) == {"NEUTRAL"}   # about the 62nd percentile
        assert self._regimes(1.7) == {"RISK ON"}

    def test_cut_offs_are_the_live_rules_and_strict(self) -> None:
        s = pd.Series(np.arange(1000.0), index=pd.bdate_range("2010-01-04", periods=1000))
        probe = {}
        for pct in (50.0, 50.2, 75.0, 75.2):
            probe[pct] = _baa_on_high_yield_scale(
                pd.concat([s, pd.Series([10.0 * pct - 0.5], index=[s.index[-1] + pd.offsets.BDay(1)])])
            ).iloc[-1]

        def regime(oas):
            return MacroEconomicDTO(yield_curve_10y_2y=1.0, high_yield_oas=oas, inflation_rate=2.0,
                                    sahm_rule_indicator=0.0, vix_value=15.0,
                                    hmm_risk_on_probability=None).market_regime

        assert [regime(probe[p]) for p in (50.0, 50.2, 75.0, 75.2)] == [
            "RISK ON", "NEUTRAL", "NEUTRAL", "CREDIT EVENT"]

    def test_too_little_history_is_unknown_not_calm(self) -> None:
        s = pd.Series(2.0, index=pd.bdate_range("2010-01-04", periods=BAA_MIN_HISTORY_OBS + 5))
        out = _baa_on_high_yield_scale(s)
        assert out.iloc[:BAA_MIN_HISTORY_OBS].isna().all()
        assert out.iloc[BAA_MIN_HISTORY_OBS:].notna().all()
        assert _baa_on_high_yield_scale(None).empty and _baa_on_high_yield_scale(pd.Series(dtype=float)).empty

    def test_later_values_never_change_earlier_ones(self) -> None:
        base = self._baa(2.0)
        pert = base.copy()
        pert.iloc[1200:] = 9.0
        a, b = _baa_on_high_yield_scale(base), _baa_on_high_yield_scale(pert)
        pd.testing.assert_series_equal(a.iloc[:1200], b.iloc[:1200])
        assert not a.iloc[1200:].equals(b.iloc[1200:])


# ---------------------------------------------------------------------------
# TestReconstructMacroRegimeSeries
# ---------------------------------------------------------------------------

class TestReconstructMacroRegimeSeries:
    def test_reuses_real_macro_economic_dto(self) -> None:
        """The reconstructed regime at a date must match calling the REAL
        MacroEconomicDTO directly with the same inputs -- proving this is a
        genuine reuse, not a parallel re-implementation."""
        idx, vix, t10y2y, oas, unrate = _synthetic_macro_series(n_days=600)
        regime_df = _reconstruct_macro_regime_series(idx, vix, t10y2y, oas, unrate)

        # Pick a date safely past the Sahm warm-up window.
        probe_date = idx[500]
        row = regime_df.loc[probe_date]
        assert row["market_regime"] is not None

        # Daily FRED series are read with the publication lag (audit w013).
        aligned_yc = _asof_align_released(t10y2y, idx).loc[probe_date]
        aligned_oas = _asof_align_released(oas, idx).loc[probe_date]
        # Explicit definition, written out here rather than calling the
        # helper: ma3 minus the min of ma3 over the PREVIOUS 12 months,
        # rounded to FRED's 2 decimals, and visible only from the end of the
        # month after the reference month (the release-date lag). The exact
        # values, lag and gap handling are pinned against real FRED data in
        # TestSahmPointInTime above.
        monthly = unrate.sort_index()
        ma3 = monthly.rolling(3).mean()
        sahm_by_month = (ma3 - ma3.shift(1).rolling(12).min()).round(2)
        sahm = pd.Series(
            sahm_by_month.to_numpy(),
            index=(monthly.index.to_period("M") + 1).to_timestamp(how="end").normalize(),
        )
        aligned_sahm = _asof_align(sahm, idx).loc[probe_date]
        assert not pd.isna(aligned_sahm)
        assert aligned_sahm == pytest.approx(
            _asof_align(_sahm_from_unrate(unrate), idx).loc[probe_date], abs=1e-12
        )
        aligned_vix = _asof_align_released(vix, idx).loc[probe_date]

        expected = MacroEconomicDTO(
            yield_curve_10y_2y=float(aligned_yc),
            high_yield_oas=float(aligned_oas),
            inflation_rate=2.0,
            sahm_rule_indicator=float(aligned_sahm),
            vix_value=float(aligned_vix),
            hmm_risk_on_probability=None,
        )
        assert row["market_regime"] == expected.market_regime
        assert row["kill_switch"] == expected.killSwitch

    def test_missing_series_degrades_to_none_not_fabricated(self) -> None:
        idx = pd.bdate_range("2020-01-01", periods=20)
        empty = pd.Series(dtype=float)
        regime_df = _reconstruct_macro_regime_series(idx, empty, empty, empty, empty)
        assert regime_df["market_regime"].isna().all()
        assert (regime_df["kill_switch"] == False).all()  # noqa: E712

    def test_recession_classification_from_known_inputs(self) -> None:
        """Deep yield-curve inversion + wide credit spread over the full
        window -> every date classifies RECESSION (mirrors
        dto_models.MacroEconomicDTO._rules_based_regime's own unit tests)."""
        idx = pd.bdate_range("2020-01-01", periods=30)
        vix = pd.Series(20.0, index=idx)
        t10y2y = pd.Series(-1.0, index=idx)
        oas = pd.Series(7.0, index=idx)
        # UNRATE flat -> Sahm ~= 0, so RECESSION here is driven by yc+oas, not Sahm.
        monthly_idx = pd.date_range("2018-01-01", "2020-02-01", freq="MS")
        unrate = pd.Series(4.0, index=monthly_idx)

        regime_df = _reconstruct_macro_regime_series(idx, vix, t10y2y, oas, unrate)
        known = regime_df["market_regime"].dropna()
        assert len(known) > 0
        assert (known == "RECESSION").all()

    def test_hmm_probability_never_passed(self) -> None:
        """v1 scope: hmm_risk_on_probability is always None, so a RISK ON
        classification is never downgraded to NEUTRAL by this adapter."""
        idx = pd.bdate_range("2020-01-01", periods=30)
        vix = pd.Series(12.0, index=idx)
        t10y2y = pd.Series(1.5, index=idx)  # steep, healthy curve
        oas = pd.Series(2.0, index=idx)  # tight spread
        monthly_idx = pd.date_range("2018-01-01", "2020-02-01", freq="MS")
        unrate = pd.Series(4.0, index=monthly_idx)

        regime_df = _reconstruct_macro_regime_series(idx, vix, t10y2y, oas, unrate)
        known = regime_df["market_regime"].dropna()
        assert len(known) > 0
        assert (known == "RISK ON").all()  # never downgraded to NEUTRAL


# ---------------------------------------------------------------------------
# TestBuildMacroRegimeAdapter
# ---------------------------------------------------------------------------

def _patched_adapter_call(closes, vix, t10y2y, oas, unrate, baa=None):
    if baa is None:
        baa = pd.Series(dtype=float)
    mock_store = MagicMock()
    mock_store.get_macro.side_effect = lambda series_id, **kw: {
        "VIXCLS": vix, "T10Y2Y": t10y2y, "BAMLH0A0HYM2": oas, "BAA10Y": baa, "UNRATE": unrate,
    }[series_id]
    with patch("data.historical_store.HistoricalStore", return_value=mock_store):
        return _build_macro_regime_adapter(closes)


class TestBuildMacroRegimeAdapter:
    _TICKERS = ["AAPL", "JNJ", "XOM", "JPM"]

    def test_returns_three_items_and_variants(self) -> None:
        idx, vix, t10y2y, oas, unrate = _synthetic_macro_series(n_days=800)
        closes = _synthetic_closes(self._TICKERS, idx)

        X, y, pre = _patched_adapter_call(closes, vix, t10y2y, oas, unrate)

        assert not X.empty and not y.empty
        assert "MacroRegime_Composite" in X.columns
        assert set(pre.keys()) == {"MacroRegime_TrendGated"}
        for k, v in pre.items():
            assert v.index.equals(y.index), f"{k} index mismatch"

    def test_macro_regime_composite_reflects_point_scale(self) -> None:
        """X["MacroRegime_Composite"] must reproduce
        signals/macro_regime.py's base point scale (RECESSION -15,
        CREDIT EVENT -25, RISK ON +10, killSwitch -5), normalized by /45.0 --
        with no sector adjustment (removed: it no longer drives any traded
        return series, only this diagnostic column)."""
        idx = pd.bdate_range("2015-01-01", periods=500)
        vix = pd.Series(12.0, index=idx)
        t10y2y = pd.Series(1.5, index=idx)
        oas = pd.Series(7.0, index=idx)  # wide spread -> CREDIT EVENT throughout
        monthly_idx = pd.date_range("2014-01-01", idx[-1], freq="MS")
        unrate = pd.Series(4.0, index=monthly_idx)
        closes = _synthetic_closes(self._TICKERS, idx)

        X, _, _ = _patched_adapter_call(closes, vix, t10y2y, oas, unrate)
        known = X["MacroRegime_Composite"].loc[idx[400]:]  # past Sahm warm-up
        assert len(known) > 0
        assert (known - (-25.0 / 45.0)).abs().max() < 1e-9

    def test_no_lookahead_shift1(self) -> None:
        idx, vix, t10y2y, oas, unrate = _synthetic_macro_series(n_days=700)
        closes = _synthetic_closes(self._TICKERS, idx)
        cutoff = idx[600]

        _, _, pre_orig = _patched_adapter_call(closes, vix, t10y2y, oas, unrate)
        val_orig = pre_orig["MacroRegime_TrendGated"].loc[cutoff]

        perturbed = closes.copy()
        perturbed.loc[perturbed.index > cutoff] *= 5.0
        _, _, pre_pert = _patched_adapter_call(perturbed, vix, t10y2y, oas, unrate)
        assert val_orig == pytest.approx(pre_pert["MacroRegime_TrendGated"].loc[cutoff])

    def test_unknown_regime_dates_excluded_never_fabricated(self) -> None:
        """A date range where every macro input is missing (e.g. before the
        earliest persisted history) must contribute zero score/exposure, not
        a fabricated neutral guess."""
        idx = pd.bdate_range("2015-01-01", periods=50)
        empty = pd.Series(dtype=float)
        closes = _synthetic_closes(self._TICKERS, idx)

        X, y, pre = _patched_adapter_call(closes, empty, empty, empty, empty)
        assert X["MacroRegime_Composite"].fillna(0.0).eq(0.0).all()
        for v in pre.values():
            assert (v == 0.0).all()


# ---------------------------------------------------------------------------
# TestMacroRegimePitIntegration -- real FRED + real harness (opt-in)
# ---------------------------------------------------------------------------

class TestMacroRegimePitIntegration:
    pytestmark = [
        pytest.mark.network,
        pytest.mark.skipif(not settings.FRED_API_KEY, reason="requires FRED_API_KEY"),
    ]

    def test_macro_regime_pit_runs_end_to_end(self, tmp_path) -> None:
        """Real FRED history + real yfinance prices through the real harness.
        Only asserts the report is well-formed -- NEVER that deployable is
        True (CONSTRAINT #4: an honest proxy backtest earns its own gate)."""
        from execution.cost_model import TieredCostModel
        from validation.harness import StrategyValidationHarness
        from scripts.refresh_validations import _download_closes, _make_strategy_fn
        # Imported BEFORE the patch context below so this binds the real class,
        # not the mock -- `from data.historical_store import HistoricalStore`
        # executed *inside* `with patch("data.historical_store.HistoricalStore")`
        # would import the patched (mock) name instead, silently turning every
        # get_macro() call into a MagicMock stand-in (len()==0 by default) and
        # making the regime reconstruction see empty series everywhere -- not
        # a real "no FRED data" case, just this import-order footgun.
        from data.historical_store import HistoricalStore as _RealStore

        tickers = ["AAPL", "JNJ", "XOM", "JPM", "KO"]
        closes = _download_closes(tickers, "2015-01-01", "2023-12-31")
        assert len(closes) > 300

        with patch("data.historical_store.HistoricalStore") as mock_cls:
            real_store = _RealStore(db_path=str(tmp_path / "macro_pit.db"))
            mock_cls.return_value = real_store
            X, y, precomputed = _build_macro_regime_adapter(closes)

        assert not X.empty and not y.empty
        assert precomputed

        strategy_fn = _make_strategy_fn(precomputed, turnover=0.03)
        harness = StrategyValidationHarness(
            strategy_fn=strategy_fn,
            universe_fn=lambda: tickers,
            cost_model=TieredCostModel(),
        )
        report = harness.run(
            start_date="2015-01-01", end_date="2023-12-31",
            X=X, y=y, strategy_name="macro_regime_pit",
        )
        summary = report.to_summary_dict()
        assert isinstance(summary["deployable"], bool)
        assert np.isfinite(summary["sharpe"])
        assert np.isfinite(summary["max_drawdown"])
