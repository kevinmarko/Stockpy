"""Universe source 7: symbols with an open rule-study shadow leg
(pipeline/advisory_inputs.py::_rule_study_leg_symbols)."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from data.rule_shadow_store import RuleShadowStore
from pipeline import advisory_inputs as ai
from settings import settings

T0 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _quiet_other_sources(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WATCHLIST", raising=False)
    monkeypatch.setattr(ai, "discovery", lambda *a, **kw: {"candidates": []})
    monkeypatch.setattr(ai, "load_watchlist", lambda *a, **kw: ["MSFT"])
    monkeypatch.setattr(ai, "recently_closed_universe_symbols", lambda held: set())
    monkeypatch.setattr(ai, "_open_pipeline_paper_symbols", lambda: {"PAPR"})
    monkeypatch.setattr(ai, "_agentic_held_symbols", lambda: set())
    monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 25)


def _open(symbols, study_id="s2_atr_stop", day0=0):
    st = RuleShadowStore()  # conftest-isolated default DB
    legs = []
    for i, sym in enumerate(symbols):
        for arm, mult in (("A", 2.5), ("B", 2.0), ("C", 3.5)):
            legs.append({"study_id": study_id, "arm": arm, "symbol": sym,
                         "source_entry_ts": T0 + timedelta(days=day0 + i), "source_entry_price": 100.0,
                         "qty": 1.0, "atr_multiple": mult if study_id == "s2_atr_stop" else 2.5,
                         "entry_atr": 2.0, "atr_source": "entry_snapshot"})
    st.open_legs(legs, opened_at=T0)
    return st


def test_open_leg_symbols_join_the_universe():
    _open(["GONE", "PAPR"])
    build = ai.build_universe_detailed(None)
    assert {"GONE", "PAPR", "MSFT"} <= set(build.symbols)
    assert build.rule_study_legs == frozenset({"GONE", "PAPR"})
    assert build.pipeline_held == frozenset({"PAPR"})
    assert build.held == frozenset()
    # GONE is in the universe only for its leg (observe-only); PAPR has
    # another source (main_pipeline still holds it), so it stays tradeable.
    assert build.rule_study_observe_only == frozenset({"GONE"})


def test_a_leg_symbol_on_the_watchlist_is_not_observe_only():
    _open(["MSFT"])
    build = ai.build_universe_detailed(None)
    assert build.rule_study_legs == frozenset({"MSFT"})
    assert build.rule_study_observe_only == frozenset()


def test_closed_and_row_lost_legs_do_not_join():
    st = _open(["GONE", "LOST"])
    frame = st.read_frame()
    for leg_id in frame.loc[frame["symbol"] == "GONE", "id"]:
        st.close_leg(int(leg_id), exit_ts=T0, exit_price=99.0, close_reason="signal_sell",
                     exit_cycle_id="c", gross_ret=-0.01, net_ret=-0.011, holding_days=1.0)
    for leg_id in frame.loc[frame["symbol"] == "LOST", "id"]:
        st.mark_row_lost(int(leg_id), now=T0)
    build = ai.build_universe_detailed(None)
    assert build.rule_study_legs == frozenset()
    assert "GONE" not in build.symbols and "LOST" not in build.symbols


@pytest.mark.parametrize("enabled,cap", [(False, 25), (True, 0)])
def test_off_or_zero_cap_adds_nothing(monkeypatch, enabled, cap):
    _open(["GONE"])
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", enabled)
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", cap)
    build = ai.build_universe_detailed(None)
    assert build.rule_study_legs == frozenset() and "GONE" not in build.symbols


def test_cap_keeps_the_newest_entries(monkeypatch):
    _open(["OLD1", "OLD2", "NEW1", "NEW2"])
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 2)
    build = ai.build_universe_detailed(None)
    assert build.rule_study_legs == frozenset({"NEW1", "NEW2"})
    assert "OLD1" not in build.symbols


def test_cap_is_per_study_so_one_study_cannot_crowd_out_another(monkeypatch):
    # S3's arm-only legs are newer and many; S2's older legs keep their own slots.
    _open(["S2OLD1", "S2OLD2", "S2OLD3"], study_id="s2_atr_stop")
    _open([f"S3N{i}" for i in range(5)], study_id="s3_entry_rules", day0=10)
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 2)
    build = ai.build_universe_detailed(None)
    assert build.rule_study_observe_only == frozenset({"S2OLD2", "S2OLD3", "S3N3", "S3N4"})
    assert "S2OLD1" not in build.symbols and "S3N0" not in build.symbols


def test_a_symbol_in_both_studies_is_added_once(monkeypatch):
    _open(["BOTH", "S2ONLY"], study_id="s2_atr_stop")
    _open(["BOTH"], study_id="s3_entry_rules", day0=5)
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 1)
    build = ai.build_universe_detailed(None)
    # s2's newest is S2ONLY, s3's is BOTH: both studies keep one slot each.
    assert build.rule_study_observe_only == frozenset({"S2ONLY", "BOTH"})


def test_store_failure_is_an_empty_source_with_a_warning(monkeypatch, caplog):
    def boom(self, study_ids):
        raise RuntimeError("db locked")

    monkeypatch.setattr(RuleShadowStore, "open_leg_symbols_by_study", boom)
    with caplog.at_level(logging.WARNING, logger=ai.logger.name):
        build = ai.build_universe_detailed(None)
    assert build.rule_study_legs == frozenset()
    assert set(build.symbols) == {"MSFT", "PAPR"}
    assert any("rule-study shadow legs" in r.getMessage() for r in caplog.records)


def test_conftest_baseline_keeps_it_off():
    # The features-off baseline sets the cap to 0 for every other test.
    import conftest

    assert conftest._FEATURES_OFF_BASELINE_FOR_TESTS["RULE_STUDIES_ENABLED"] is False
    assert conftest._FEATURES_OFF_BASELINE_FOR_TESTS["RULE_STUDY_MAX_UNIVERSE_SYMBOLS"] == 0


# -- rule-arm paper sleeves (Stage 2): their held names keep a row ------------------

def test_rule_arm_sleeve_holdings_join_the_universe_observe_only(monkeypatch):
    from data.paper_account_store import PaperAccountStore

    def fake_entry_ts(self, ids):
        assert "rulearm/s3_entry_rules/B" in ids and "rulearm/s3_entry_rules/A" in ids
        return {("rulearm/s3_entry_rules/B", "SLVB"): datetime(2026, 11, 25, 15),
                ("rulearm/s3_entry_rules/A", "SLVA"): None,
                ("main_pipeline", "IGNORED"): datetime(2026, 11, 25, 15)}

    monkeypatch.setattr(PaperAccountStore, "open_position_entry_ts_by_strategy", fake_entry_ts)
    build = ai.build_universe_detailed(None)
    assert {"SLVB", "SLVA"} <= set(build.symbols)
    assert {"SLVB", "SLVA"} <= set(build.rule_study_observe_only)
    assert "IGNORED" not in build.symbols


def test_sleeve_read_failure_keeps_the_shadow_legs(monkeypatch, caplog):
    from data.paper_account_store import PaperAccountStore

    _open(["LEG1"], study_id="s3_entry_rules")

    def boom(self, ids):
        raise RuntimeError("db locked")

    monkeypatch.setattr(PaperAccountStore, "open_position_entry_ts_by_strategy", boom)
    with caplog.at_level(logging.WARNING):
        build = ai.build_universe_detailed(None)
    assert "LEG1" in build.symbols
    assert any("rule-arm sleeve" in r.getMessage() for r in caplog.records)


def test_sleeve_holdings_keep_a_row_with_the_shadow_off(monkeypatch):
    """Turning the shadow off never strands a real sleeve position without a row."""
    from data.paper_account_store import PaperAccountStore

    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", False)
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVES_ENABLED", True)
    monkeypatch.setattr(PaperAccountStore, "open_position_entry_ts_by_strategy",
                        lambda self, ids: {("rulearm/s3_entry_rules/B", "HELD"): datetime(2026, 11, 25, 15)})
    build = ai.build_universe_detailed(None)
    assert "HELD" in build.symbols and "HELD" in build.rule_study_observe_only


def test_sleeve_names_are_uncapped_and_do_not_crowd_out_legs(monkeypatch):
    """A held real position always gets its row (wave 2: the cap stranded the
    oldest sleeve names, the ones nearest their stop)."""
    from data.paper_account_store import PaperAccountStore

    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 1)
    _open(["LEG1"], study_id="s3_entry_rules")
    held = {("rulearm/s3_entry_rules/C", f"H{i}"): datetime(2026, 11, 20 + i % 5, 15) for i in range(6)}
    monkeypatch.setattr(PaperAccountStore, "open_position_entry_ts_by_strategy", lambda self, ids: held)
    build = ai.build_universe_detailed(None)
    assert {f"H{i}" for i in range(6)} | {"LEG1"} <= set(build.symbols)


@pytest.mark.parametrize("sleeves_on,cap", [(False, 25), (True, 0)])
def test_sleeve_names_keep_a_row_with_the_sleeves_off_or_a_zero_cap(monkeypatch, sleeves_on, cap):
    """With the sleeves off the runner still exits held positions, so they keep
    their rows; the legs' cap never applies to them."""
    from data.paper_account_store import PaperAccountStore

    monkeypatch.setattr(settings, "RULE_ARM_SLEEVES_ENABLED", sleeves_on)
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", cap)
    monkeypatch.setattr(PaperAccountStore, "open_position_entry_ts_by_strategy",
                        lambda self, ids: {("rulearm/s3_entry_rules/C", "HELD"): datetime(2026, 11, 20, 15)})
    build = ai.build_universe_detailed(None)
    assert "HELD" in build.symbols and "HELD" in build.rule_study_observe_only
