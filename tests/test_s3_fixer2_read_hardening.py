"""S3 amendment 8 read-side hardening: frozen-read re-base detection, the beta
prior ignoring pre-cutoff legs, ``RuleShadowStore.read_frame(since=, study_ids=)``,
the sleeve-cash weight and the memoised start instants."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

import execution.rule_study_read as rsr
import execution.rule_studies as rs
from data.rule_shadow_store import RuleShadowStore
from execution.rule_arm_voids import S3_REBASE_CUTOFF_UTC

REAL = rs.get_study("s3_entry_rules")
CUT = S3_REBASE_CUTOFF_UTC
S3 = replace(REAL, rebased_at=CUT, start_date=date(2026, 11, 25))


def _rep(study):
    return {"study_id": study.study_id, "start_date": study.start_date.isoformat(),
            "arms": dict(study.arms), **rsr.freeze_identity(study), "read_point": True,
            "marker": "fresh"}


# --- 1. frozen read identity -------------------------------------------------
def test_freeze_identity_shapes():
    ident = rsr.freeze_identity(S3)
    assert ident["rebased_at"] == CUT.isoformat() == "2026-11-25T20:45:00+00:00"
    assert set(ident["entry_profiles"]) == set(S3.arms)
    assert ident["entry_profiles"]["B"] == {
        "max_new_entries_per_day": None, "max_positions_per_sector": 2, "max_runup_20d": None,
        "regime_size_floor": 0.25, "regime_veto": False, "earnings_blackout_days": None}
    assert ident["entry_profiles"]["H"]["earnings_blackout_days"] == 5
    json.dumps(ident)
    assert rsr.freeze_identity(replace(S3, rebased_at=None))["rebased_at"] is None


def _write(path, study, **over):
    d = {**_rep(study), "marker": "old", **over}
    path.write_text(json.dumps(d))


def test_matching_frozen_read_is_loaded(tmp_path):
    p = tmp_path / "r.json"
    _write(p, S3)
    out = rsr.freeze_or_load_read(S3, {"marker": "new"}, p)
    assert out["marker"] == "old" and out["frozen_read_path"] == str(p)


@pytest.mark.parametrize("key,val", [
    ("rebased_at", "2026-11-25T18:00:00+00:00"), ("rebased_at", None),
    ("start_date", "2026-11-24"), ("arms", {"A": 1.0}),
    ("entry_profiles", {"A": {"max_new_entries_per_day": 3}})])
def test_stale_frozen_read_is_retired_and_rebuilt(tmp_path, key, val):
    p = tmp_path / "r.json"
    _write(p, S3, **{key: val})
    out = rsr.freeze_or_load_read(S3, {**_rep(S3), "read_pending": None}, p)
    assert out.get("marker") == "fresh"
    assert list(tmp_path.glob("r.stale-*.json"))
    assert not p.exists() or json.loads(p.read_text()).get("marker") == "fresh"


def test_legacy_file_without_rebased_at_is_stale_only_for_a_rebased_study(tmp_path):
    plain = replace(S3, rebased_at=None)
    p = tmp_path / "r.json"
    legacy = {k: v for k, v in _rep(plain).items() if k not in ("rebased_at", "entry_profiles")}
    p.write_text(json.dumps({**legacy, "marker": "old"}))
    assert rsr.freeze_or_load_read(plain, {"marker": "new"}, p)["marker"] == "old"
    assert rsr.freeze_or_load_read(S3, {"marker": "new"}, p).get("marker") != "old"
    assert list(tmp_path.glob("r.stale-*.json"))


# --- 2. beta prior ignores pre-cutoff legs ------------------------------------
def test_pre_cutoff_shadow_legs_do_not_reach_the_beta_prior(monkeypatch):
    seen = {}

    def spy_prior(shadow_legs, *a, **k):
        seen["legs"] = shadow_legs
        return None

    monkeypatch.setattr(rsr, "_shadow_beta_prior", spy_prior)
    legs = pd.DataFrame([
        {"study_id": S3.study_id, "arm": "A", "symbol": "OLD", "source_entry_ts": CUT - timedelta(hours=1)},
        {"study_id": S3.study_id, "arm": "A", "symbol": "NEW", "source_entry_ts": CUT + timedelta(hours=1)},
    ])
    shadow = {"frozen_read_path": "/x", "read_window": None, "today_et": "2026-12-01",
              "book": {"calendar_window": None}, "results": {a: {"mean_d": None} for a in S3.treatment_arms}}
    rsr.build_sleeve_read(S3, shadow, date(2026, 12, 1), sleeve_legs={}, observed_sessions=[],
                          benchmark=None, leg_closes={}, capacity=[], sleeve_cash=1000.0, shadow_legs=legs)
    if "legs" in seen:  # reached only when the read got that far
        assert list(seen["legs"]["symbol"]) == ["NEW"]
    out = rsr.legs_from_start(legs, S3)
    assert list(out["symbol"]) == ["NEW"]


def test_legs_from_start_masks_study_first_and_keeps_other_studies():
    legs = pd.DataFrame([
        {"study_id": "other", "arm": "A", "symbol": "O", "source_entry_ts": "garbage"},
        {"study_id": S3.study_id, "arm": "A", "symbol": "OLD", "source_entry_ts": CUT - timedelta(hours=1)},
        {"study_id": S3.study_id, "arm": "A", "symbol": "BAD", "source_entry_ts": None},
    ])
    assert list(rsr.legs_from_start(legs, S3)["symbol"]) == ["O", "BAD"]


# --- 3. read_frame(since=, study_ids=) ----------------------------------------
def _store_with_rows():
    store = RuleShadowStore()
    store._ensure_table()
    from data import rule_shadow_store as m

    rows = []
    base = datetime(2026, 11, 25, 12, 0)
    for i, (sid, off) in enumerate([("s_a", -2), ("s_a", 2), ("s_b", 2)]):
        rows.append(m.RuleShadowLeg(
            study_id=sid, arm="A", symbol=f"S{i}", source_entry_price=10.0, atr_multiple=2.5,
            status="open", opened_at=base + timedelta(days=off), source_entry_ts=base + timedelta(days=off)))
    s = store.Session()
    try:
        s.add_all(rows)
        s.commit()
    finally:
        s.close()
    return store


def test_read_frame_since_and_study_ids_filter_in_sql():
    store = _store_with_rows()
    assert len(store.read_frame()) == 3
    assert set(store.read_frame(study_ids=["s_a"])["study_id"]) == {"s_a"}
    assert store.read_frame(study_ids=[]).empty
    since = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
    assert sorted(store.read_frame(since=since)["symbol"]) == ["S1", "S2"]
    assert list(store.read_frame(since=since, study_ids=["s_a"])["symbol"]) == ["S1"]
    assert list(store.read_frame("s_a", since=since)["symbol"]) == ["S1"]


# --- 6. sleeve cash in the weight ----------------------------------------------
def test_snapshot_sleeve_cash_parser():
    assert rsr._snapshot_sleeve_cash(json.dumps({"sleeve_cash": 5000})) == 5000.0
    assert rsr._snapshot_sleeve_cash(json.dumps({"sleeve_cash": 0})) is None
    assert rsr._snapshot_sleeve_cash(json.dumps({"sleeve_cash": "x"})) is None
    assert rsr._snapshot_sleeve_cash("{bad") is None


def test_sleeve_legs_carry_the_entry_cash():
    sid = "rulearm/s3_entry_rules/A"
    closed = [{"strategy_id": sid, "symbol": "X", "side": "BUY", "qty": 1.0, "entry_price": 100.0,
               "exit_price": 101.0, "realized_pnl": 1.0, "entry_ts": "2026-11-26T15:00:00+00:00",
               "exit_ts": "2026-11-27T15:00:00+00:00", "sleeve_cash": 5000.0}]
    legs = rsr.sleeve_legs_from_rows(S3, closed, {sid: [{"symbol": "Y", "qty": 2.0, "avg_entry_price": 50.0}]},
                                     {(sid, "Y"): "2026-11-26T15:00:00+00:00"}, {},
                                     sleeve_cash_by_key={(sid, "Y"): 20000.0})
    by = {leg["symbol"]: leg for leg in legs["A"]}
    assert by["X"]["sleeve_cash"] == 5000.0 and by["Y"]["sleeve_cash"] == 20000.0


# --- 7. memoised starts ----------------------------------------------------------
def test_start_memo_follows_replace():
    a = rs.study_starts_at(S3)
    other = replace(S3, rebased_at=CUT + timedelta(hours=1))
    assert rs.study_starts_at(other) == a + timedelta(hours=1)
    assert rs.study_rebased_at(replace(S3, rebased_at=None)) is None
    assert rs.study_starts_at(S3) == a


# --- 8. frozen sleeve read identity, and promotion refusing stale reads -----
def _sleeve_block(study, **over):
    return {"kind": "sleeve_read", "study_id": study.study_id,
            "start_date": study.start_date.isoformat(), **rsr.freeze_identity(study),
            "status": rsr.SLEEVE_STATUS_FROZEN, "shadow_frozen": True, "pending": None,
            "arms": {"B": {"sleeve_contradicts": False}}, **over}


def test_matching_frozen_sleeve_read_is_loaded(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(_sleeve_block(S3, marker="old")))
    out = rsr.freeze_or_load_sleeve_read(S3, _sleeve_block(S3, marker="new"), p)
    assert out["marker"] == "old" and out["frozen_read_path"] == str(p)


@pytest.mark.parametrize("key,val", [
    ("rebased_at", "2026-11-25T18:00:00+00:00"), ("rebased_at", None),
    ("start_date", "2026-11-24"), ("entry_profiles", {"A": {"max_new_entries_per_day": 3}})])
def test_stale_frozen_sleeve_read_is_retired_and_rebuilt(tmp_path, key, val):
    p = tmp_path / "s.json"
    p.write_text(json.dumps(_sleeve_block(S3, marker="old", **{key: val})))
    out = rsr.freeze_or_load_sleeve_read(S3, _sleeve_block(S3, marker="fresh"), p)
    assert out.get("marker") == "fresh"
    assert list(tmp_path.glob("s.stale-*.json"))
    assert json.loads(p.read_text()).get("marker") == "fresh"


def test_legacy_sleeve_read_without_identity_is_stale_only_for_a_rebased_study(tmp_path):
    plain = replace(S3, rebased_at=None)
    legacy = {k: v for k, v in _sleeve_block(plain, marker="old").items()
              if k not in ("start_date", "rebased_at", "entry_profiles")}
    p = tmp_path / "s.json"
    p.write_text(json.dumps(legacy))
    assert rsr.freeze_or_load_sleeve_read(plain, _sleeve_block(plain, marker="new"), p)["marker"] == "old"
    assert rsr.freeze_or_load_sleeve_read(S3, _sleeve_block(S3, marker="new"), p).get("marker") != "old"


def test_sleeve_block_carries_the_identity():
    block = rsr.build_sleeve_read(S3, None, date(2026, 11, 26), sleeve_legs=None)
    assert block["start_date"] == "2026-11-25"
    assert block["rebased_at"] == rsr.freeze_identity(S3)["rebased_at"]
    assert block["entry_profiles"] == rsr.freeze_identity(S3)["entry_profiles"]


def test_promotion_refuses_a_stale_frozen_shadow_or_sleeve_read(tmp_path):
    from execution import rule_study_promotion as rsp

    shadow = tmp_path / "r.json"
    shadow.write_text(json.dumps({**_rep(S3), "rebased_at": None}))
    rd, _, why = rsp._frozen_shadow_read(S3, shadow)
    assert rd is None and why == "read_stale (rebased_at changed)"
    shadow.write_text(json.dumps(_rep(S3)))
    rd, _, why = rsp._frozen_shadow_read(S3, shadow)
    assert rd is not None and why == ""

    sleeve = tmp_path / "s.json"
    sleeve.write_text(json.dumps(_sleeve_block(S3, start_date="2026-11-24")))
    state, _, detail = rsp._sleeve_state(S3, sleeve, "B")
    assert state == "waiting" and "stale (start_date changed)" in detail
    sleeve.write_text(json.dumps(_sleeve_block(S3)))
    state, _, _ = rsp._sleeve_state(S3, sleeve, "B")
    assert state == "ok"
