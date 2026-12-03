"""End to end: an automatic rule-study adoption changes what the paper
pipeline does, and ``rollback`` undoes it.

Chain under test, with nothing mocked between the links except the broker:

    frozen read (real ``rule_study_read`` code) -> ``run_study`` -> runtime-flags
    store -> the daemon's ``maybe_refresh_settings`` -> ``settings`` singleton ->
    ``main_orchestrator._execute_broker_orders`` (MockBroker).

``run_study`` also re-applies the value in its own process; the tests put the
singleton back to the control value afterwards, because the daemon is a
different process whose singleton only learns of the change at its next wake.
The runtime-flags store, OUTPUT_DIR and audit DB are per-test temp locations.
"""
from __future__ import annotations

import json

import pandas as pd
import pytest

import runtime_flags
import runtime_flags_writer as rfw
from desktop.daemon_runtime import OrchestratorDaemon
from execution import rule_study_promotion as rsp
from execution import rule_study_read as rr
from execution.broker_base import OrderSide
from execution.rule_studies import get_study
from settings import settings
from tests import test_rule_study_report as R
from tests.test_execute_broker_orders import _tagged_pos
from tests.test_paper_entry_rules import (
    PIPE,
    _entry_indicators,
    _flags,
    _orders,
    _row,
    _run,
    _stack,
    _stop_rows,
)

S2 = "s2_atr_stop"
S3 = "s3_entry_rules"
ATR = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
SECTOR = "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    # A rollback deletes the override and the daemon's refresh restores the
    # .env/default baseline; the reverted-behaviour checks assume that
    # baseline is the shipped 2.5 stop / sector cap 0 (off, since S3
    # amendment 8, 2026-11-25).
    from settings import Settings

    fresh = Settings()
    if (abs(float(fresh.PAPER_PIPELINE_ATR_STOP_MULTIPLE) - 2.5) > 1e-9
            or int(fresh.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR) != 0):
        pytest.skip("a local .env overrides the ATR stop or the sector cap baseline")
    out = tmp_path / "output"
    (out / "rule_studies").mkdir(parents=True)
    monkeypatch.setattr(settings, "OUTPUT_DIR", out)
    monkeypatch.setenv(runtime_flags.PATH_OVERRIDE_ENV_VAR, str(tmp_path / "runtime_flags.json"))
    dot_env = {
        ATR: 2.5, SECTOR: 0, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY": 0,
        "PAPER_PIPELINE_MAX_RUNUP_20D": 0.0, "PAPER_PIPELINE_SKIP_REGIME_GATES": True,
        "HMM_REGIME_GATE_MODE": "size_down", "ENTRY_DECISION_LOG_ENABLED": True,
        "MACRO_REGIME_GATE_ENABLED": False,
        "RULE_STUDY_AUTO_ADOPT_ENABLED": True,
    }
    for k, v in dot_env.items():
        monkeypatch.setattr(settings, k, v)
    # These values stand for "the .env": a process started now (the fresh
    # view, which since batch review 13 br017 also re-checks the rest of the
    # baseline after the slot is claimed) must see them too, not the field
    # defaults. The store is still applied on top by _fresh_view.
    monkeypatch.setattr(rsp, "_baseline_settings", lambda _s: fresh.model_copy(update=dot_env))
    monkeypatch.setattr(rfw, "_is_env_pinned", lambda key: False)
    # The frozen reads are dated R.TODAY (S2) and R.ENT_TODAY (S3); run "today"
    # on the later one so neither is future-dated nor past the 30-session expiry.
    monkeypatch.setattr(rsp, "_today_et", lambda: R.ENT_TODAY)
    # The fake S3 ledger's reads are built without the re-base instant
    # (R.ENT: rebased_at=None); register S3 the same way, or promotion would
    # rightly refuse them as frozen for another definition of the study.
    import dataclasses

    import execution.rule_studies as rs

    monkeypatch.setattr(rs, "RULE_STUDIES", tuple(
        dataclasses.replace(s, rebased_at=None) if s.study_id == S3 else s for s in rs.RULE_STUDIES))
    import alerting

    monkeypatch.setattr(alerting, "notify", lambda *a, **k: True)
    return tmp_path


def _freeze_settled(study_id):
    """A frozen read with no ADOPT arm: the study is settled, nothing to adopt."""
    p = settings.OUTPUT_DIR / "rule_studies" / f"{study_id}_read.json"
    st = get_study(study_id)
    ident = {"start_date": st.start_date.isoformat(), "arms": dict(st.arms), **rr.freeze_identity(st)}
    p.write_text(json.dumps({**ident, "study_id": study_id, "recommended_arm": None,
                             "results": {"B": {"verdict": "KEEP"}}}))


def _freeze_real_s2():
    legs = R._cohort(R.SMALL, 24)
    read = rr.freeze_or_load_read(R.SMALL, rr.build_report(R.SMALL, legs, R._real(legs), R.TODAY))
    assert read["recommended_arm"] == "B" and read["results"]["B"]["verdict"] == rr.VERDICT_ADOPT


def _freeze_real_s3():
    shadow = rr.freeze_or_load_read(R.ENT, R._e_report(R._entry_legs()))
    assert shadow["recommended_arm"] == "B"
    sleeve = rr.freeze_or_load_sleeve_read(R.ENT, R._sleeve_read(R._sleeve_legs(R._winning_b()), shadow))
    assert sleeve["arms"]["B"]["sleeve_contradicts"] is False


def _store():
    flags, err = runtime_flags.load_store()
    assert err is None
    return flags


class Daemon:
    """The daemon's real refresh, run on demand against the tmp store."""

    def __init__(self):
        self.d = OrchestratorDaemon()

    def wake(self):
        self.d.maybe_refresh_settings()


def _stop_orders(monkeypatch):
    """Position entered at 100, ATR 4, price 91: stops at multiple 2.0 (92), not 2.5 (90)."""
    _flags(monkeypatch, atr=settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE)
    _entry_indicators(monkeypatch, dict(STP=None))
    broker, _ = _stack(monkeypatch, positions=[_tagged_pos("STP", 12.0, PIPE)])
    _run(_stop_rows(91.0))
    return _orders(broker)


def _tech_buy_symbols(monkeypatch):
    _flags(monkeypatch, sector=settings.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR)
    rows = [_row(f"T{i}", "BUY", 0.04 - 0.01 * i, 10.0, "Tech") for i in (1, 2, 3)]
    broker, _ = _stack(monkeypatch)
    _run(pd.DataFrame(rows))
    return [o.symbol for o in broker.submitted]


def test_s2_adoption_tightens_the_stop_after_the_daemon_refresh(monkeypatch):
    _freeze_settled(S3)
    _freeze_real_s2()
    daemon = Daemon()
    res = rsp.run_study(get_study(S2))
    assert (res.status, res.key, res.value_after) == ("applied", ATR, 2.0), res.reason
    assert _store() == {ATR: 2.0}

    monkeypatch.setattr(settings, ATR, 2.5)  # this process has not refreshed yet
    assert _stop_orders(monkeypatch) == []

    daemon.wake()
    assert settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == pytest.approx(2.0, abs=1e-9)
    assert _stop_orders(monkeypatch) == [("STP", OrderSide.SELL, 12.0)]


def test_s3_sector_cap_2_skips_a_third_same_sector_buy(monkeypatch):
    _freeze_settled(S2)
    _freeze_real_s3()
    daemon = Daemon()
    res = rsp.run_study(get_study(S3))
    assert (res.status, res.key, res.value_after) == ("applied", SECTOR, 2), res.reason
    assert _store() == {SECTOR: 2}

    monkeypatch.setattr(settings, SECTOR, 0)  # this process has not refreshed yet
    assert _tech_buy_symbols(monkeypatch) == ["T1", "T2", "T3"]

    daemon.wake()
    assert settings.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR == 2
    assert _tech_buy_symbols(monkeypatch) == ["T1", "T2"]  # T3 skipped by the cap of 2


def test_rollback_reverts_the_stop_after_the_next_refresh(monkeypatch):
    _freeze_settled(S3)
    _freeze_real_s2()
    daemon = Daemon()
    pid = rsp.run_study(get_study(S2)).promotion_id
    monkeypatch.setattr(settings, ATR, 2.5)
    daemon.wake()
    assert _stop_orders(monkeypatch) == [("STP", OrderSide.SELL, 12.0)]

    res = rsp.rollback(pid)
    assert res.status == "rolled_back", res.reason
    assert ATR not in _store()
    monkeypatch.setattr(settings, ATR, 2.0)  # a different process: still on the adopted value
    daemon.wake()
    assert settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == pytest.approx(2.5, abs=1e-9)
    assert _stop_orders(monkeypatch) == []


def test_rollback_reverts_the_sector_cap_after_the_next_refresh(monkeypatch):
    _freeze_settled(S2)
    _freeze_real_s3()
    daemon = Daemon()
    pid = rsp.run_study(get_study(S3)).promotion_id
    monkeypatch.setattr(settings, SECTOR, 0)
    daemon.wake()
    assert _tech_buy_symbols(monkeypatch) == ["T1", "T2"]

    assert rsp.rollback(pid).status == "rolled_back"
    assert SECTOR not in _store()
    monkeypatch.setattr(settings, SECTOR, 2)
    daemon.wake()
    assert settings.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR == 0
    assert _tech_buy_symbols(monkeypatch) == ["T1", "T2", "T3"]


def test_kill_flag_off_writes_nothing_and_behaviour_is_unchanged(monkeypatch):
    monkeypatch.setattr(settings, "RULE_STUDY_AUTO_ADOPT_ENABLED", False)
    _freeze_settled(S3)
    _freeze_real_s2()
    daemon = Daemon()
    res = rsp.run_study(get_study(S2))
    assert res.status == "disabled" and (res.key, res.value_after) == (ATR, 2.0)
    assert _store() == {}

    daemon.wake()
    assert settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == pytest.approx(2.5, abs=1e-9)
    assert _stop_orders(monkeypatch) == []
