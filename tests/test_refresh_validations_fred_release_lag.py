"""Audit group E, w013: the macro replays must not read a FRED value on its
own observation date.

VIXCLS, T10Y2Y, BAMLH0A0HYM2 and BAA10Y were as-of aligned on their
observation date, so the replayed regime / kill switch / signal-replay DTO for
day t used FRED's value for t, which FRED only publishes after t's close (a
one-day lookahead). Only UNRATE/Sahm had a release lag. Both builders in
``scripts/refresh_validations.py`` now shift each daily series by
``FRED_DAILY_RELEASE_LAG_SESSIONS`` before aligning.

Perturbation tests: mutate day t's value (the future, as of t's decision) and
assert the decision at t is bit-identical; then confirm the mutation does
reach t+1, so the test is not vacuous.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import scripts.refresh_validations as rv
from validation.pit_hmm_regime import DEFAULT_MACRO_LAG_SESSIONS

DAYS = pd.bdate_range("2024-08-01", "2024-09-30")
FULL = pd.bdate_range("2024-06-03", "2024-09-30")


def _unrate() -> pd.Series:
    # Flat 4.0% unemployment: Sahm 0.0, never triggers.
    months = pd.date_range("2022-01-01", "2024-09-01", freq="MS")
    return pd.Series(4.0, index=months)


def _calm():
    vix = pd.Series(15.0, index=FULL)
    yc = pd.Series(1.0, index=FULL)
    oas = pd.Series(3.0, index=FULL)
    # Years of history: a Baa value is ranked within its own past.
    baa = pd.Series(2.0, index=pd.bdate_range("2020-01-02", FULL[-1]))
    return vix, yc, oas, baa


def _mutate(series: pd.Series, day: pd.Timestamp, value: float) -> pd.Series:
    out = series.copy()
    out.loc[day] = value
    return out


PROBE = pd.Timestamp("2024-09-04")
NEXT = pd.Timestamp("2024-09-05")


def test_release_lag_matches_the_pit_hmm_replays_lag():
    assert rv.FRED_DAILY_RELEASE_LAG_SESSIONS == DEFAULT_MACRO_LAG_SESSIONS == 1


def test_aligned_value_on_t_is_the_previous_sessions_observation():
    s = pd.Series(np.arange(len(FULL), dtype=float), index=FULL)
    got = rv._asof_align_released(s, DAYS)
    for t in DAYS:
        prev = FULL[FULL.get_loc(t) - 1]
        assert got.loc[t] == s.loc[prev]
    # Over a weekend: Monday reads Friday's observation.
    assert got.loc[pd.Timestamp("2024-08-05")] == s.loc[pd.Timestamp("2024-08-02")]


def test_lag_zero_is_the_plain_asof_alignment():
    s = pd.Series(np.arange(len(FULL), dtype=float), index=FULL)
    pd.testing.assert_series_equal(rv._asof_align_released(s, DAYS, 0), rv._asof_align(s, DAYS))


def test_nothing_released_yet_is_nan_not_backfilled():
    s = pd.Series([20.0], index=[DAYS[0]])
    got = rv._asof_align_released(s, DAYS)
    assert np.isnan(got.iloc[0])
    assert got.iloc[1] == 20.0


@pytest.mark.parametrize("which", ["vix", "yc", "oas", "baa"])
def test_regime_on_t_ignores_a_mutation_of_t(which):
    vix, yc, oas, baa = _calm()
    inputs = {"vix": vix, "yc": yc, "oas": oas, "baa": baa}
    # Values that flip the classification if they were read: VIX 60 (crisis),
    # an inverted curve, a blown-out credit spread.
    stress = {"vix": 60.0, "yc": -2.0, "oas": 12.0, "baa": 12.0}
    if which == "baa":
        inputs["oas"] = pd.Series(dtype=float)  # Baa is read only without HY OAS
    if which == "yc":
        # An inverted curve changes the regime only with a wide credit
        # spread (CREDIT EVENT -> RECESSION).
        inputs["oas"] = pd.Series(7.0, index=FULL)
    base = rv._reconstruct_macro_regime_series(
        DAYS, inputs["vix"], inputs["yc"], inputs["oas"], _unrate(), baa_spread=inputs["baa"])
    mutated_inputs = dict(inputs)
    mutated_inputs[which] = _mutate(inputs[which], PROBE, stress[which])
    pert = rv._reconstruct_macro_regime_series(
        DAYS, mutated_inputs["vix"], mutated_inputs["yc"], mutated_inputs["oas"], _unrate(),
        baa_spread=mutated_inputs["baa"])

    # The past and the probe date itself are bit-identical...
    pd.testing.assert_frame_equal(base.loc[:PROBE], pert.loc[:PROBE])
    # ...and the mutation is visible from the next session (not vacuous).
    assert (base.loc[NEXT].tolist() != pert.loc[NEXT].tolist())


@pytest.mark.parametrize("which", ["vix", "yc", "oas"])
def test_signal_replay_dto_on_t_ignores_a_mutation_of_t(which):
    vix, yc, oas, baa = _calm()
    inputs = {"vix": vix, "yc": yc, "oas": oas}
    stress = {"vix": 60.0, "yc": -2.0, "oas": 12.0}
    base = rv._build_replay_macro_dtos(DAYS, inputs["vix"], inputs["yc"], inputs["oas"], _unrate(),
                                       baa_spread=baa)
    mutated = dict(inputs)
    mutated[which] = _mutate(inputs[which], PROBE, stress[which])
    pert = rv._build_replay_macro_dtos(DAYS, mutated["vix"], mutated["yc"], mutated["oas"], _unrate(),
                                       baa_spread=baa)

    def key(dto):
        return (dto.vix, dto.yield_curve, dto.credit_spread, dto.sahm_rule_indicator,
                dto.market_regime, dto.killSwitch, dto.data_unavailable)

    for t in DAYS[DAYS <= PROBE]:
        assert key(base[t]) == key(pert[t]), t
    assert key(base[NEXT]) != key(pert[NEXT])


def test_observation_dated_dtos_for_the_paper_rules_replay_read_day_t():
    """``release_lag_sessions=0`` (the paper-rules panel map, whose consumer
    lags by itself) still reads the observation date, so that replay's lag is
    applied once, not twice."""
    vix, yc, oas, baa = _calm()
    pert_vix = _mutate(vix, PROBE, 60.0)
    obs = rv._build_replay_macro_dtos(DAYS, pert_vix, yc, oas, _unrate(), baa_spread=baa,
                                      release_lag_sessions=0)
    assert obs[PROBE].vix == 60.0


def test_signal_replay_aggregator_reads_the_release_lagged_dtos():
    """The panel builds two maps; the aggregator loop must read the lagged
    one and the panel must keep the observation-dated one for the
    paper-rules replay (which lags it itself)."""
    import inspect
    import re

    src = inspect.getsource(rv._compute_signal_replay_panel)
    assert "macro_dto = signal_macro_dtos[dt]" in src
    assert not re.search(r"(?<!signal_)macro_dtos\[dt\]", src)
    assert "release_lag_sessions=0" in src
