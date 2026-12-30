"""Tests for ``pilots/rule_study_lab.py`` and the Rule Tests endpoints
(``GET /strategy/rule-studies/{id}/detail``, ``GET .../promotions``,
``POST .../promotions/{id}/rollback``).

The no-peeking rule is the one that matters: before a study's frozen read an
entry row carries only open/closed/lost counts, never which arm closed.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from api import pilots_api
from data import rule_shadow_store as rss
from data.rule_study_promotion_store import RuleStudyPromotion, RuleStudyPromotionStore
from execution import rule_studies as rs
from execution import rule_study_promotion as promo
from pilots import rule_study_lab as lab
from settings import settings

client = TestClient(pilots_api.app, client=("127.0.0.1", 54123))
_CMD = "cmd-tok"
_ENTRY_TS = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
_FORBIDDEN_KEYS = ("close_reason", "net_ret", "gross_ret", "exit_price", "last_price")


@pytest.fixture(autouse=True)
def _open_read_tier(monkeypatch):
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)


def _keys(obj, acc=None):
    acc = set() if acc is None else acc
    if isinstance(obj, dict):
        for k, v in obj.items():
            acc.add(k)
            _keys(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _keys(v, acc)
    return acc


def _seed_s2_entry():
    """One S2 entry: arm B closed by its stop, A and C still open."""
    store = rss.RuleShadowStore()
    legs = [{"study_id": "s2_atr_stop", "arm": arm, "symbol": "AAPL", "source_entry_ts": _ENTRY_TS,
             "source_entry_price": 100.0, "atr_multiple": mult}
            for arm, mult in (("A", 2.5), ("B", 2.0), ("C", 3.5))]
    assert store.open_legs(legs, opened_at=_ENTRY_TS) == 3
    df = store.read_frame(study_id="s2_atr_stop")
    leg_id = int(df.loc[df["arm"] == "B", "id"].iloc[0])
    assert store.close_leg(leg_id, exit_ts=_ENTRY_TS, exit_price=95.0, close_reason="stop_atr",
                           exit_cycle_id="c1", gross_ret=-0.05, net_ret=-0.051, holding_days=1.0)


# -- parse_amendments --------------------------------------------------------------

def test_parse_amendments_heading_with_date():
    out = lab.parse_amendments("# T\n\n## Amendment 2026-11-23 (cap)\ntext\n")
    assert out == [{"title": "Amendment 2026-11-23 (cap)", "date": "2026-11-23"}]


def test_parse_amendments_section_bullets_only_inside_section():
    text = (
        "## Rules\n- **2026-01-01, not an amendment.**\n\n"
        "## Amendments\n\n"
        "- **2026-11-24, amendment 3 (start moved).** body text\n"
        "- plain bullet ignored\n"
        "- **Amendment without a date.**\n\n"
        "## Later\n- **2026-12-01, outside again.**\n"
    )
    out = lab.parse_amendments(text)
    assert [a["date"] for a in out] == ["2026-11-24", None]
    assert out[0]["title"] == "2026-11-24, amendment 3 (start moved)"
    assert out[1]["title"] == "Amendment without a date"


def test_parse_amendments_empty_text():
    assert lab.parse_amendments("") == []


# -- compute_study_detail: arms ----------------------------------------------------

def test_unknown_study():
    out = lab.compute_study_detail("nope")
    assert out["error"] == "unknown_study" and out["arms"] == [] and out["entries"] is None


def test_s2_arm_rows():
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["error"] is None
    arms = {a["arm"]: a for a in out["arms"]}
    assert {k: v["atr_stop_multiple"] for k, v in arms.items()} == {"A": 2.5, "B": 2.0, "C": 3.5}
    assert arms["A"]["is_control"] and not arms["B"]["is_control"]
    assert arms["A"]["differs_by"] is None
    assert "ATR stop" in arms["B"]["differs_by"] and "ATR stop" in arms["C"]["differs_by"]
    assert arms["B"]["entry_rules"] is None


def test_s3_arm_rows_have_entry_rules():
    out = lab.compute_study_detail("s3_entry_rules")
    arms = {a["arm"]: a for a in out["arms"]}
    assert sorted(arms) == list("ABCDEFGH")
    assert all(a["entry_rules"] is not None for a in arms.values())
    assert "sector cap" in arms["B"]["differs_by"]
    assert arms["B"]["entry_rules"]["max_positions_per_sector"] == 2  # amendment 8: B puts the cap back
    assert arms["A"]["entry_rules"]["max_positions_per_sector"] is None  # the control has no caps
    assert arms["H"]["entry_rules"]["earnings_blackout_days"] == 5
    assert arms["A"]["entry_rules"]["earnings_blackout_days"] is None
    assert "earnings blackout days" in arms["H"]["differs_by"]


def test_detail_reads_amendments_from_doc():
    out = lab.compute_study_detail("s3_entry_rules")
    assert out["amendments_error"] is None and isinstance(out["amendments"], list)
    assert out["amendments"], "S3 doc has dated amendments"


# -- no peeking --------------------------------------------------------------------

def test_no_peeking_before_frozen(monkeypatch):
    _seed_s2_entry()
    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["per_arm_outcomes_visible"] is False and out["withheld_reason"]
    assert out["entries_error"] is None and len(out["entries"]) == 1
    row = out["entries"][0]
    assert row["symbol"] == "AAPL" and row["arms_with_leg"] == ["A", "B", "C"]
    # S2's arms are nested stops off one entry: {closed:1, open:2} would say B
    # stopped out -- an arm outcome -- so the counts are withheld too.
    assert row["counts"] is None
    assert row["per_arm"] is None
    assert out["withheld_fields"] == ["counts", "per_arm"]
    assert "which of an entry's legs" in out["withheld_reason"]
    keys = _keys(json.loads(json.dumps(out, default=str)))
    assert not keys & set(_FORBIDDEN_KEYS)
    blob = json.dumps(out, default=str)
    assert "stop_atr" not in blob


def test_frozen_shows_per_arm_status(monkeypatch):
    _seed_s2_entry()
    monkeypatch.setattr(lab, "_read_state", lambda sid: "frozen")
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["per_arm_outcomes_visible"] is True and out["withheld_reason"] is None
    assert out["entries"][0]["counts"] == {"open": 2, "closed": 1, "row_lost": 0}
    per_arm = out["entries"][0]["per_arm"]
    assert per_arm["B"]["status"] == "closed" and per_arm["B"]["close_reason"] == "stop_atr"
    assert per_arm["A"]["status"] == "open" and per_arm["C"]["status"] == "open"
    # prices and returns stay out even after the read
    assert not _keys(out) & {"net_ret", "gross_ret", "exit_price", "last_price"}


def test_shadow_store_unreadable(monkeypatch):
    def boom(self, *a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", boom)
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["entries"] is None and "db locked" in out["entries_error"]
    assert out["arms"], "arms still shown"


# -- compute_promotions ------------------------------------------------------------

def _seed_promotion(study_id, status, arm="B"):
    store = RuleStudyPromotionStore()
    store.ensure_table()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with store.Session() as s:
        s.add(RuleStudyPromotion(study_id=study_id, arm=arm, key="K", value_before="2.5",
                                 value_after="2.0", status=status, reason="r", actor="t",
                                 attempts=1, created_at=now, updated_at=now, status_since=now))
        s.commit()


def test_promotions_empty():
    out = lab.compute_promotions()
    assert out["rows"] == [] and out["adoptions"] == 0
    assert out["cumulative_false_adoption_bound"] == 0.0 and out["error"] is None


def test_promotions_bound_is_capped_at_one(monkeypatch):
    """br018: Σα over the adoptions never reports a probability above 1."""
    from types import SimpleNamespace

    from execution import rule_studies as _rs

    monkeypatch.setattr(_rs, "RULE_STUDIES", [
        SimpleNamespace(study_id="s2_atr_stop", one_sided_alpha=0.6),
        SimpleNamespace(study_id="s3_entry_rules", one_sided_alpha=0.6),
    ])
    _seed_promotion("s2_atr_stop", "applied")
    _seed_promotion("s3_entry_rules", "applied")
    out = lab.compute_promotions()
    assert out["adoptions"] == 2
    assert out["cumulative_false_adoption_bound"] == 1.0


def test_promotions_bound_counts_applied_and_rolled_back_not_refused(monkeypatch):
    monkeypatch.setattr(settings, "RULE_STUDY_AUTO_ADOPT_ENABLED", True)
    monkeypatch.setattr(settings, "GENERAL_SETTINGS_WRITES_ENABLED", False)
    _seed_promotion("s2_atr_stop", "applied")
    _seed_promotion("s3_entry_rules", "rolled_back", arm="D")
    out = lab.compute_promotions()
    assert out["adoptions"] == 2 and len(out["rows"]) == 2
    a3 = rs.get_study("s3_entry_rules").one_sided_alpha
    # Σα capped at 1 (batch review 13, br018), not the independence-only
    # 1 − Π(1 − α): the concurrent studies' samples are dependent.
    assert out["cumulative_false_adoption_bound"] == pytest.approx(0.025 + a3, abs=1e-12)
    assert out["cumulative_false_adoption_bound"] > 1 - (1 - 0.025) * (1 - a3)
    assert "Σα" in out["bound_note"]
    assert out["auto_adopt_enabled"] is True and out["rollback_writes_enabled"] is False
    assert all(r["value_before"] == 2.5 for r in out["rows"])  # JSON-decoded


def test_promotions_refused_row_does_not_count(monkeypatch):
    monkeypatch.setattr(settings, "RULE_STUDY_AUTO_ADOPT_ENABLED", False)
    _seed_promotion("s2_atr_stop", "refused")
    out = lab.compute_promotions()
    assert len(out["rows"]) == 1 and out["adoptions"] == 0
    assert out["cumulative_false_adoption_bound"] == 0.0
    assert out["auto_adopt_enabled"] is False


# -- endpoints ---------------------------------------------------------------------

def test_detail_endpoint_200_and_404():
    r = client.get("/strategy/rule-studies/s2_atr_stop/detail")
    assert r.status_code == 200 and r.json()["study_id"] == "s2_atr_stop"
    assert r.json()["error"] is None
    r = client.get("/strategy/rule-studies/nope/detail")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_study"


def test_promotions_endpoint_200():
    r = client.get("/strategy/rule-studies/promotions")
    assert r.status_code == 200
    body = r.json()
    assert body["rows"] == [] and body["adoptions"] == 0


def _post(body=None, token=_CMD, pid=7):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return client.post(f"/strategy/rule-studies/promotions/{pid}/rollback", json=body, headers=headers)


def test_rollback_forbidden_when_writes_disabled(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _CMD)
    monkeypatch.setattr(settings, "GENERAL_SETTINGS_WRITES_ENABLED", False)
    assert _post({}).status_code == 403


def test_rollback_command_token_unset_is_403(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", None)
    monkeypatch.setattr(settings, "GENERAL_SETTINGS_WRITES_ENABLED", True)
    assert _post({}).status_code == 403


def test_rollback_wrong_token_is_401(monkeypatch):
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _CMD)
    monkeypatch.setattr(settings, "GENERAL_SETTINGS_WRITES_ENABLED", True)
    assert _post({}, token="wrong").status_code == 401


def _fake_rollback(monkeypatch, *, wrote):
    calls = []

    def fake(pid, *, dry_run):
        calls.append((pid, dry_run))
        return promo.PromotionResult(study_id="s2_atr_stop", status="rolled_back" if wrote else "dry_run",
                                     reason="ok", promotion_id=pid, wrote=wrote, dry_run=dry_run)

    monkeypatch.setattr(promo, "rollback", fake)
    monkeypatch.setattr(settings, "FOLLOW_API_TOKEN", _CMD)
    monkeypatch.setattr(settings, "GENERAL_SETTINGS_WRITES_ENABLED", True)
    return calls


def test_rollback_bare_body_is_dry_run(monkeypatch):
    calls = _fake_rollback(monkeypatch, wrote=False)
    r = _post({})
    assert r.status_code == 200 and calls == [(7, True)]
    body = r.json()
    assert body["promotion_id"] == 7 and body["applies"] is None and body["wrote"] is False


def test_rollback_real_sets_applies(monkeypatch):
    calls = _fake_rollback(monkeypatch, wrote=True)
    r = _post({"dry_run": False})
    assert r.status_code == 200 and calls == [(7, False)]
    body = r.json()
    assert body["promotion_id"] == 7 and body["applies"] == "next_daemon_cycle" and body["wrote"] is True


def test_rollback_unexpected_failure_is_failed_not_500(monkeypatch):
    _fake_rollback(monkeypatch, wrote=False)

    def boom(pid, *, dry_run):
        raise RuntimeError("x")

    monkeypatch.setattr(promo, "rollback", boom)
    r = _post({"dry_run": False})
    assert r.status_code == 200 and r.json()["status"] == "failed" and r.json()["applies"] is None


# -- re-base (S3 amendment 8): legs before the study's start instant -------------------

def test_detail_drops_legs_before_start_even_after_frozen(monkeypatch):
    """Legs entered before ``starts_at`` ran the earlier arm definitions: they
    never show under the current arm letters, not even per-arm after the read."""
    _seed_s2_entry()  # entered 2026-11-24 15:00 UTC, arm B closed by stop_atr
    later = datetime(2026, 11, 24, 17, 0, tzinfo=timezone.utc)
    store = rss.RuleShadowStore()
    assert store.open_legs([{"study_id": "s2_atr_stop", "arm": "A", "symbol": "MSFT",
                             "source_entry_ts": later, "source_entry_price": 50.0,
                             "atr_multiple": 2.5}], opened_at=later) == 1
    cutoff = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(rs, "study_starts_at", lambda study: cutoff, raising=False)
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: cutoff, raising=False)
    monkeypatch.setattr(lab, "_read_state", lambda sid: "frozen")
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["starts_at"] == cutoff.isoformat() and out["rebased_at"] == cutoff.isoformat()
    assert [e["symbol"] for e in out["entries"]] == ["MSFT"]
    assert out["excluded_before_start"] == 3  # legs (shadow rows), not entries
    assert "stop_atr" not in json.dumps(out, default=str)


def test_detail_start_fields_without_rebase():
    _seed_s2_entry()  # entered after the S2 start: nothing excluded
    out = lab.compute_study_detail("s2_atr_stop")
    study = next(s for s in rs.RULE_STUDIES if s.study_id == "s2_atr_stop")
    from pilots.rule_studies import study_start

    rebased, starts = study_start(study)
    assert out["starts_at"] == starts.isoformat()
    assert out["rebased_at"] == (rebased.isoformat() if rebased else None)
    assert out["excluded_before_start"] == 0


def test_detail_start_filter_failure_hides_entries(monkeypatch):
    _seed_s2_entry()

    def _boom(df, study):
        raise RuntimeError("filter broke")

    monkeypatch.setattr(lab, "_legs_from_start", _boom)
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["entries"] is None and "filter broke" in out["entries_error"]
    assert out["excluded_before_start"] is None


# -- _legs_from_start fallback is the registry's predicate ------------------------------

def _frame(*, with_study_id=True):
    import pandas as pd

    rows = [
        {"study_id": "s2_atr_stop", "arm": "A", "source_entry_ts": "2026-11-24T10:00:00+00:00"},
        {"study_id": "s2_atr_stop", "arm": "B", "source_entry_ts": "2026-11-24T18:00:00+00:00"},
        {"study_id": "s2_atr_stop", "arm": "C", "source_entry_ts": "not-a-timestamp"},
        {"study_id": "other_study", "arm": "A", "source_entry_ts": "2026-11-24T10:00:00+00:00"},
    ]
    df = pd.DataFrame(rows)
    return df if with_study_id else df.drop(columns=["study_id"])


def _s2():
    return next(s for s in rs.RULE_STUDIES if s.study_id == "s2_atr_stop")


def test_legs_from_start_fallback_non_rebased_study_loses_nothing(monkeypatch):
    from execution import rule_study_read as rsr

    monkeypatch.setattr(rsr, "legs_from_start", None, raising=False)  # force the fallback
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: None, raising=False)
    # a late starts_at must NOT cut a study that was never re-based
    monkeypatch.setattr(rs, "study_starts_at",
                        lambda study: datetime(2030, 1, 1, tzinfo=timezone.utc), raising=False)
    df = _frame()
    assert len(lab._legs_from_start(df, _s2())) == len(df)


def test_legs_from_start_fallback_rebased_drops_only_pre_cutoff_own_legs(monkeypatch):
    from execution import rule_study_read as rsr

    monkeypatch.setattr(rsr, "legs_from_start", None, raising=False)
    cut = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: cut, raising=False)
    monkeypatch.setattr(rs, "study_starts_at", lambda study: cut, raising=False)
    kept = lab._legs_from_start(_frame(), _s2())
    # dropped: only s2's pre-cutoff leg; kept: post-cutoff, unparseable, other study's
    assert sorted(zip(kept["study_id"], kept["arm"])) == [
        ("other_study", "A"), ("s2_atr_stop", "B"), ("s2_atr_stop", "C")]
    # without a study_id column the cut applies to every row
    assert len(lab._legs_from_start(_frame(with_study_id=False), _s2())) == 2


def test_detail_excluded_before_start_zero_when_not_rebased(monkeypatch):
    from execution import rule_study_read as rsr

    monkeypatch.setattr(rsr, "legs_from_start", None, raising=False)
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: None, raising=False)
    monkeypatch.setattr(rs, "study_starts_at",
                        lambda study: datetime(2030, 1, 1, tzinfo=timezone.utc), raising=False)
    _seed_s2_entry()
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["excluded_before_start"] == 0 and len(out["entries"]) == 1


def test_arm_rows_earnings_blackout_arm_h():
    """S3 arm H (earnings blackout back on) shows its blackout days and a
    differs_by line; a profile without the field reads as off, never a value."""
    from types import SimpleNamespace

    from pilots.rule_study_lab import _arm_rows

    def prof(blackout=None, **kw):
        base = dict(max_new_entries_per_day=None, max_positions_per_sector=None, max_runup_20d=None,
                    regime_size_floor=0.25, regime_veto=False)
        base.update(kw)
        p = SimpleNamespace(**base)
        if blackout is not None:
            p.earnings_blackout_days = blackout
        return p

    study = SimpleNamespace(control_arm="A", arms={"A": 2.5, "G": 2.5, "H": 2.5},
                            entry_profiles={"A": prof(), "G": prof(max_new_entries_per_day=3), "H": prof(blackout=5)})
    rows = {r["arm"]: r for r in _arm_rows(study)}
    assert rows["A"]["entry_rules"]["earnings_blackout_days"] is None
    assert rows["H"]["entry_rules"]["earnings_blackout_days"] == 5
    assert rows["H"]["differs_by"] == "earnings blackout days 5 (control off)"
    assert "earnings" not in rows["G"]["differs_by"]
    zero = SimpleNamespace(control_arm="A", arms={"A": 2.5, "B": 2.5},
                           entry_profiles={"A": prof(), "B": prof(blackout=0)})
    assert {r["arm"]: r for r in _arm_rows(zero)}["B"]["differs_by"] is None


def test_detail_pushdown_filters_in_sql_and_counts_excluded_in_sql(monkeypatch):
    """With a pushdown-capable store, the detail reads only this study's legs
    from its start instant, and counts the pre-re-base legs with one SQL COUNT."""
    _seed_s2_entry()  # 3 legs entered 2026-11-24 15:00 UTC
    later = datetime(2026, 11, 24, 17, 0, tzinfo=timezone.utc)
    store = rss.RuleShadowStore()
    assert store.open_legs([{"study_id": "s2_atr_stop", "arm": "A", "symbol": "MSFT",
                             "source_entry_ts": later, "source_entry_price": 50.0,
                             "atr_multiple": 2.5}], opened_at=later) == 1
    cutoff = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(rs, "study_starts_at", lambda study: cutoff, raising=False)
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: cutoff, raising=False)
    orig = rss.RuleShadowStore.read_frame
    calls = []

    def pushdown(self, study_id=None, status=None, *, strict=False, since=None, study_ids=None):
        calls.append({"since": since, "study_ids": None if study_ids is None else list(study_ids)})
        df = orig(self, study_id, status, strict=strict)
        if study_ids is not None:
            df = df[df["study_id"].isin(list(study_ids))]
        if since is not None:
            t = pd.Timestamp(since)
            df = df[(df["opened_at"] >= t) | (df["source_entry_ts"] >= t)]
        return df.reset_index(drop=True)

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", pushdown)
    out = lab.compute_study_detail("s2_atr_stop")
    assert {"since": cutoff, "study_ids": ["s2_atr_stop"]} in calls
    assert [e["symbol"] for e in out["entries"]] == ["MSFT"]
    assert out["excluded_before_start"] == 3  # counted in SQL, not from the loaded frame


# -- compute_study_detail TTL cache ------------------------------------------------

@pytest.fixture()
def _fresh_detail_cache():
    lab.clear_cache()
    yield
    lab.clear_cache()


def _counting_detail(monkeypatch, payload):
    calls = []

    def fake(study_id):
        calls.append(study_id)
        return dict(payload, study_id=study_id, entries=[{"symbol": "AAPL"}])

    monkeypatch.setattr(lab, "_compute_study_detail", fake)
    return calls


def test_detail_cache_hit_within_ttl(monkeypatch, _fresh_detail_cache):
    calls = _counting_detail(monkeypatch, {"error": None, "entries_error": None, "amendments_error": None})
    first = lab.compute_study_detail("s2_atr_stop")
    first["entries"].append({"symbol": "MUTATED"})  # a caller's edit never reaches the cache
    second = lab.compute_study_detail("s2_atr_stop")
    assert calls == ["s2_atr_stop"]
    assert second["entries"] == [{"symbol": "AAPL"}]
    lab.compute_study_detail("s3_entry_rules")  # keyed by study_id
    assert calls == ["s2_atr_stop", "s3_entry_rules"]


def test_detail_cache_expires_after_ttl(monkeypatch, _fresh_detail_cache):
    calls = _counting_detail(monkeypatch, {"error": None, "entries_error": None, "amendments_error": None})
    monkeypatch.setattr(lab, "CACHE_TTL_SECONDS", -1.0)
    lab.compute_study_detail("s2_atr_stop")
    lab.compute_study_detail("s2_atr_stop")
    assert calls == ["s2_atr_stop", "s2_atr_stop"]


@pytest.mark.parametrize("field", ["error", "entries_error", "amendments_error"])
def test_detail_failure_not_cached(monkeypatch, _fresh_detail_cache, field):
    base = {"error": None, "entries_error": None, "amendments_error": None}
    calls = _counting_detail(monkeypatch, dict(base, **{field: "boom"}))
    lab.compute_study_detail("s2_atr_stop")
    lab.compute_study_detail("s2_atr_stop")
    assert calls == ["s2_atr_stop", "s2_atr_stop"]


def test_detail_raising_compute_is_error_shape_not_cached(monkeypatch, _fresh_detail_cache):
    calls = []

    def boom(study_id):
        calls.append(study_id)
        raise RuntimeError("kaboom")

    monkeypatch.setattr(lab, "_compute_study_detail", boom)
    out = lab.compute_study_detail("s2_atr_stop")
    assert "kaboom" in out["error"] and out["entries"] is None
    lab.compute_study_detail("s2_atr_stop")
    assert len(calls) == 2


def test_detail_clear_cache_forces_recompute(monkeypatch, _fresh_detail_cache):
    calls = _counting_detail(monkeypatch, {"error": None, "entries_error": None, "amendments_error": None})
    lab.compute_study_detail("s2_atr_stop")
    lab.clear_cache()
    lab.compute_study_detail("s2_atr_stop")
    assert calls == ["s2_atr_stop", "s2_atr_stop"]


def test_detail_cache_skips_shadow_reread_on_real_path(monkeypatch, _fresh_detail_cache):
    _seed_s2_entry()
    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    reads = []
    orig = rss.RuleShadowStore.read_frame

    def counting(self, *a, **k):
        reads.append(1)
        return orig(self, *a, **k)

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", counting)
    first = lab.compute_study_detail("s2_atr_stop")
    n = len(reads)
    assert n >= 1 and first["entries_error"] is None
    second = lab.compute_study_detail("s2_atr_stop")
    assert len(reads) == n and second["entries"] == first["entries"]


def _healthy_detail(monkeypatch):
    calls = []
    orig = lab._compute_study_detail

    def counting(sid):
        calls.append(sid)
        return orig(sid)

    monkeypatch.setattr(lab, "_compute_study_detail", counting)
    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    monkeypatch.setattr(lab, "_entries", lambda study, frozen: {
        "entries": [], "entries_error": None, "excluded_before_start": 0})
    return calls


def test_detail_healthy_is_cached_and_marker_stripped(monkeypatch, _fresh_detail_cache):
    calls = _healthy_detail(monkeypatch)
    out = lab.compute_study_detail("s2_atr_stop")
    assert out["starts_at"] is not None and "_degraded" not in out
    lab.compute_study_detail("s2_atr_stop")
    assert len(calls) == 1


@pytest.mark.parametrize("breakage", ["start_fields", "read_state_none", "read_state_unknown", "arm_rows"])
def test_detail_degraded_fallbacks_not_cached(monkeypatch, _fresh_detail_cache, breakage):
    """A start-fields / read-state / arm-rows fallback must not be pinned for 30 s."""
    import pilots.rule_studies as rs_mod

    calls = _healthy_detail(monkeypatch)

    def boom(*_a, **_k):
        raise RuntimeError("gone")

    if breakage == "start_fields":
        monkeypatch.setattr(rs_mod, "_start_fields", boom)
    elif breakage == "read_state_none":
        monkeypatch.setattr(lab, "_read_state", lambda sid: None)
    elif breakage == "read_state_unknown":
        monkeypatch.setattr(lab, "_read_state", lambda sid: "bogus_state")
    else:
        monkeypatch.setattr(lab, "_arm_rows", boom)
    first = lab.compute_study_detail("s2_atr_stop")
    assert "_degraded" not in first
    lab.compute_study_detail("s2_atr_stop")
    assert len(calls) == 2, "degraded payload was cached"


def test_detail_compute_lock_is_per_study(monkeypatch, _fresh_detail_cache):
    """A slow cold compute of study A must not block study B."""
    import threading

    a_started, release_a = threading.Event(), threading.Event()
    done_b = threading.Event()

    def fake(study_id):
        if study_id == "A":
            a_started.set()
            assert release_a.wait(5)
        return {"study_id": study_id, "error": None, "entries_error": None,
                "amendments_error": None}

    monkeypatch.setattr(lab, "_compute_study_detail", fake)
    ta = threading.Thread(target=lab.compute_study_detail, args=("A",))
    ta.start()
    assert a_started.wait(5)

    def run_b():
        lab.compute_study_detail("B")
        done_b.set()

    tb = threading.Thread(target=run_b)
    tb.start()
    try:
        assert done_b.wait(3), "study B blocked behind study A's compute"
    finally:
        release_a.set()
        ta.join(5)
        tb.join(5)


# -- queued studies (S4 / S6 / S5): resolved like the cards, never a 404 -----------------

_S4 = "s4_extended_hours_entries"
_S6 = "s6_sizing"
_QSTART = "2026-11-30"
_Q_ENTRY_TS = (datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc), datetime(2026, 12, 2, 13, 0, tzinfo=timezone.utc),
               datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc))
#: Arm-specific fields that would leak an S4 / S6 outcome (or weight) before the read.
_QUEUED_LEAK_KEYS = ("close_reason", "net_ret", "gross_ret", "exit_price", "last_price", "weight", "w_a", "w_b",
                     "kelly_target", "b_price", "deferral_status", "divergent", "source_entry_price",
                     "holding_days", "status_per_arm")


@pytest.fixture()
def _queued_out(monkeypatch, tmp_path):
    """OUTPUT_DIR in tmp (activation records live there) and fresh caches."""
    import pilots.rule_studies as prs

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    lab.clear_cache()
    prs.clear_cache()
    yield tmp_path
    lab.clear_cache()
    prs.clear_cache()


def _activate(study_id, controls=None):
    q = rs.get_queued(study_id)
    path = rs.activation_path(study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"study_id": study_id, "start_date": _QSTART, "activated_at": "2026-11-29T22:15:00+00:00",
           "definition_identity": rs.definition_identity(q.definition)}
    if controls is not None:
        rec["controls_in_force"] = controls
    path.write_text(json.dumps(rec))


def _leg(study_id, arm, ts, sym, weight=None):
    leg = {"study_id": study_id, "arm": arm, "symbol": sym, "source_entry_ts": ts, "source_entry_price": 100.0,
           "atr_multiple": 2.5}
    if weight is not None:
        leg["weight"] = weight
    return leg


def _close(store, study_id, arm, sym, reason="stop_atr"):
    df = store.read_frame(study_id=study_id)
    leg_id = int(df.loc[(df["arm"] == arm) & (df["symbol"] == sym), "id"].iloc[0])
    assert store.close_leg(leg_id, exit_ts=_Q_ENTRY_TS[-1], exit_price=95.0, close_reason=reason,
                           exit_cycle_id="c9", gross_ret=-0.05, net_ret=-0.051, holding_days=2.0)


def _seed_s4():
    """Three extended entries: OPEN1 (both legs open), CANC (A closed by its stop, B
    never opened: the open cancelled it), PEND (A open, B still pending)."""
    store = rss.RuleShadowStore()
    legs = [_leg(_S4, "A", _Q_ENTRY_TS[0], "OPEN1"), _leg(_S4, "B", _Q_ENTRY_TS[0], "OPEN1"),
            _leg(_S4, "A", _Q_ENTRY_TS[1], "CANC"), _leg(_S4, "A", _Q_ENTRY_TS[2], "PEND")]
    assert store.open_legs(legs, opened_at=_Q_ENTRY_TS[2]) == 4
    _close(store, _S4, "A", "CANC")


def _seed_s6():
    """Two entries, both legs the same shadow leg at different weights; DIV closed."""
    store = rss.RuleShadowStore()
    legs = [_leg(_S6, "A", _Q_ENTRY_TS[0], "DIV", weight=0.008), _leg(_S6, "B", _Q_ENTRY_TS[0], "DIV", weight=0.01),
            _leg(_S6, "A", _Q_ENTRY_TS[1], "SAME", weight=0.01), _leg(_S6, "B", _Q_ENTRY_TS[1], "SAME", weight=0.01)]
    assert store.open_legs(legs, opened_at=_Q_ENTRY_TS[1]) == 4
    _close(store, _S6, "A", "DIV", reason="signal_sell")
    _close(store, _S6, "B", "DIV", reason="signal_sell")


def _no_side_tables(monkeypatch):
    """The detail never reads the deferral / sizing tables (their rows are arm outcomes)."""
    def boom(self, *a, **k):
        raise AssertionError("the detail must not read the deferral / sizing tables")

    monkeypatch.setattr(rss.RuleShadowStore, "read_deferrals", boom)
    monkeypatch.setattr(rss.RuleShadowStore, "read_sizing", boom)


def test_activated_s4_detail_resolves_like_its_card(monkeypatch, _queued_out):
    _activate(_S4)
    _seed_s4()
    _no_side_tables(monkeypatch)
    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    out = lab.compute_study_detail(_S4)
    assert out["error"] is None
    assert (out["kind"], out["status"]) == ("deferral", "active")
    assert out["starts_at"] == "2026-11-30T05:00:00+00:00"
    assert out["queue_entry"]["state"] == "active" and out["queue_entry"]["start_date"] == _QSTART
    assert out["not_collecting_reason"] is None
    assert [e["symbol"] for e in out["entries"]] == ["OPEN1", "CANC", "PEND"]


def test_s4_pre_freeze_rows_withhold_legs_counts_and_status(monkeypatch, _queued_out):
    """B opens only when the BUY still stands: whether an entry has a B leg, or how
    many of its legs closed, says which deferral the open cancelled (and, with one
    leg, that A closed). Before the read an S4 row is its symbol and time only."""
    _activate(_S4)
    _seed_s4()
    _no_side_tables(monkeypatch)
    monkeypatch.setattr(lab, "_read_state", lambda sid: "read_point_reached_unfrozen")
    out = lab.compute_study_detail(_S4)
    assert out["per_arm_outcomes_visible"] is False and "cancelled" in out["withheld_reason"]
    assert out["withheld_fields"] == ["arms_with_leg", "counts", "per_arm"]
    for row in out["entries"]:
        assert set(row) == {"symbol", "entry_ts", "arms_with_leg", "counts", "per_arm"}
        assert row["arms_with_leg"] is None and row["counts"] is None and row["per_arm"] is None
    assert not _keys(out) & set(_QUEUED_LEAK_KEYS)
    blob = json.dumps(out, default=str)
    assert "stop_atr" not in blob and "95.0" not in blob


def test_s4_frozen_rows_show_per_arm_status(monkeypatch, _queued_out):
    _activate(_S4)
    _seed_s4()
    _no_side_tables(monkeypatch)
    monkeypatch.setattr(lab, "_read_state", lambda sid: "frozen")
    out = lab.compute_study_detail(_S4)
    assert out["per_arm_outcomes_visible"] is True and out["withheld_fields"] == []
    rows = {e["symbol"]: e for e in out["entries"]}
    assert rows["CANC"]["arms_with_leg"] == ["A"] and rows["CANC"]["per_arm"]["A"]["close_reason"] == "stop_atr"
    assert rows["OPEN1"]["counts"] == {"open": 2, "closed": 0, "row_lost": 0}
    assert not _keys(out) & {"net_ret", "gross_ret", "exit_price", "last_price", "weight", "source_entry_price"}


def test_activated_s6_pre_freeze_shows_counts_never_weights(monkeypatch, _queued_out):
    _activate(_S6, controls={"PAPER_PIPELINE_PROBE_WEIGHT": 0.01, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY": True})
    _seed_s6()
    _no_side_tables(monkeypatch)
    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    out = lab.compute_study_detail(_S6)
    assert out["error"] is None and (out["kind"], out["status"]) == ("sizing", "active")
    assert out["withheld_fields"] == ["per_arm"] and "weights" in out["withheld_reason"]
    rows = {e["symbol"]: e for e in out["entries"]}
    # Both arms are the same leg: the counts say nothing arm-specific.
    assert rows["DIV"]["counts"] == {"open": 0, "closed": 2, "row_lost": 0}
    assert rows["DIV"]["arms_with_leg"] == ["A", "B"] and rows["DIV"]["per_arm"] is None
    assert not _keys(out) & set(_QUEUED_LEAK_KEYS)
    blob = json.dumps(out, default=str)
    assert "0.008" not in blob and "signal_sell" not in blob


def test_activated_s4_real_read_state_comes_from_its_card(monkeypatch, _queued_out):
    """Unpatched: the read state is the activated study's own card (pilots/rule_studies.py)."""
    import pilots.rule_studies as prs

    _activate(_S4)
    _seed_s4()
    card = next(c for c in prs.compute_rule_studies()["studies"] if c["study_id"] == _S4)
    out = lab.compute_study_detail(_S4)
    assert out["error"] is None and card["read_state"] is not None
    assert out["read_state"] == card["read_state"] != "frozen"
    assert out["withheld_fields"] == ["arms_with_leg", "counts", "per_arm"]
    assert all(e["counts"] is None for e in out["entries"])


def test_queued_s6_is_an_honest_not_collecting_payload(monkeypatch, _queued_out):
    """Not activated (no record): 200-shaped, its registered arms, null entries."""
    out = lab.compute_study_detail(_S6)
    assert out["error"] is None
    assert (out["kind"], out["status"], out["read_state"]) == ("sizing", "queued", None)
    assert out["entries"] is None and out["entries_error"] is None and out["excluded_before_start"] is None
    assert out["starts_at"] is None and out["per_arm_outcomes_visible"] is False
    assert "not collecting" in out["not_collecting_reason"]
    # Cap 5 (2026-11-30): free slots, S6 built, nothing ahead holds it: due, no reason.
    assert out["queue_entry"]["state"] == "due" and out["queue_entry"]["position"] == 2
    assert out["queue_entry"]["reasons"] == []
    assert [a["label"] for a in out["arms"]] == ["Kelly weight", "flat paper probe"]
    assert out["amendments_error"] is None and isinstance(out["amendments"], list)
    assert not _keys(out) & set(_QUEUED_LEAK_KEYS)


_S5 = "s5_exit_rules"


def _seed_s5():
    """Two entries, three legs each. SAME: every arm open. DIV: C time-stopped
    first (closed), A and B still open: one closed and two open legs name a
    divergent pair (C left before A) before the read."""
    store = rss.RuleShadowStore()
    legs = [_leg(_S5, a, _Q_ENTRY_TS[0], "SAME") for a in "ABC"] + [_leg(_S5, a, _Q_ENTRY_TS[1], "DIV")
                                                                     for a in "ABC"]
    for leg in legs:
        leg["atr_multiple"] = 2.0
    assert store.open_legs(legs, opened_at=_Q_ENTRY_TS[1]) == 6
    _close(store, _S5, "C", "DIV", reason="time_stop")


def test_activated_s5_pre_freeze_rows_withhold_counts_and_status(monkeypatch, _queued_out):
    """B's trailing and C's time stop only ever close a leg at or before A's:
    an entry with some legs closed and some open is a divergent pair and says
    which way it went. Before the read an S5 row is its symbol, time and arms."""
    _activate(_S5, controls={"PAPER_PIPELINE_ATR_STOP_MULTIPLE": 2.0})
    _seed_s5()
    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    out = lab.compute_study_detail(_S5)
    assert out["error"] is None and (out["kind"], out["status"]) == ("exit_rules", "active")
    assert out["per_arm_outcomes_visible"] is False
    assert out["withheld_fields"] == ["counts", "per_arm"] and "diverged" in out["withheld_reason"]
    rows = {e["symbol"]: e for e in out["entries"]}
    assert rows["DIV"]["arms_with_leg"] == ["A", "B", "C"]
    assert rows["DIV"]["counts"] is None and rows["DIV"]["per_arm"] is None
    assert not _keys(out) & set(_QUEUED_LEAK_KEYS)
    blob = json.dumps(out, default=str)
    assert "time_stop" not in blob and "95.0" not in blob
    # The arms: labelled, every one at k_act (the multiple is real for this kind).
    arms = {a["arm"]: a for a in out["arms"]}
    assert {a: r["atr_stop_multiple"] for a, r in arms.items()} == {"A": 2.0, "B": 2.0, "C": 2.0}
    assert arms["C"]["label"] == "fixed ATR stop + 20-session time stop"
    assert arms["B"]["differs_by"] == "fixed ATR stop + trailing stop (control: fixed ATR stop)"
    assert "multiple_note" not in arms["A"]


def test_s5_frozen_rows_show_per_arm_status(monkeypatch, _queued_out):
    _activate(_S5, controls={"PAPER_PIPELINE_ATR_STOP_MULTIPLE": 2.0})
    _seed_s5()
    monkeypatch.setattr(lab, "_read_state", lambda sid: "frozen")
    out = lab.compute_study_detail(_S5)
    assert out["per_arm_outcomes_visible"] is True and out["withheld_fields"] == []
    rows = {e["symbol"]: e for e in out["entries"]}
    assert rows["DIV"]["counts"] == {"open": 2, "closed": 1, "row_lost": 0}
    assert rows["DIV"]["per_arm"]["C"]["close_reason"] == "time_stop"


def test_queued_s5_arms_never_show_a_fixed_multiple(monkeypatch, _queued_out):
    """Before activation k_act is unknown: null, with a note naming the live
    value now (never the registration's nominal 2.5)."""
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 3.0)
    out = lab.compute_study_detail(_S5)
    assert out["error"] is None and (out["kind"], out["status"]) == ("exit_rules", "queued")
    assert out["entries"] is None and out["arms_unavailable_reason"] is None
    assert [a["label"] for a in out["arms"]] == ["fixed ATR stop", "fixed ATR stop + trailing stop",
                                                  "fixed ATR stop + 20-session time stop"]
    for a in out["arms"]:
        assert a["atr_stop_multiple"] is None
        assert a["multiple_note"] == "the live PAPER_PIPELINE_ATR_STOP_MULTIPLE at activation (now 3)"
    assert "2.5" not in json.dumps(out["arms"])
    assert out["queue_entry"]["state"] == "due" and out["queue_entry"]["reasons"] == []
    lab.clear_cache()
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0)
    out = lab.compute_study_detail(_S5)
    assert out["arms"][0]["multiple_note"].endswith("(now unavailable)")


def test_queued_without_definition_has_no_fabricated_arms(_queued_out, monkeypatch):
    from tests.test_rule_study_queue import queue_with

    queue_with(monkeypatch, rs.STUDY_QUEUE[0].definition, rs.STUDY_QUEUE[1].definition)  # S5: None
    out = lab.compute_study_detail("s5_exit_rules")
    assert out["error"] is None and out["status"] == "queued" and out["kind"] is None
    assert out["arms"] == [] and "collection_not_built" in out["arms_unavailable_reason"]
    assert out["entries"] is None
    assert "collection_not_built" in out["queue_entry"]["reasons"]


def test_unusable_activation_record_is_not_collecting(_queued_out):
    path = rs.activation_path(_S4)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    out = lab.compute_study_detail(_S4)
    assert out["error"] is None and out["status"] == "queued" and out["entries"] is None
    assert out["queue_entry"]["state"] == rs.QSTATE_UNREADABLE
    assert "holds a slot and collects nothing" in out["not_collecting_reason"]


def test_queued_detail_falls_back_to_the_registry_resolver(monkeypatch, _queued_out):
    """Queue block unreadable: the state comes from rule_studies.resolve_queued, not cached."""
    import pilots.rule_studies as prs

    calls = []

    def gone():
        calls.append(1)
        return {"queue": None, "slots": None, "queue_error": "queue gone"}

    monkeypatch.setattr(prs, "queue_block", gone)
    out = lab.compute_study_detail(_S6)
    assert out["error"] is None and out["status"] == "queued"
    assert out["queue_entry"]["state"] == "queued" and out["queue_entry"]["queue_error"] == "queue gone"
    assert "_degraded" not in out
    lab.compute_study_detail(_S6)
    assert len(calls) == 2, "a fallback payload was cached"


# -- arm labels per kind ------------------------------------------------------------

def test_arm_labels_per_kind():
    s2 = {a["arm"]: a for a in lab._arm_rows(rs.get_study("s2_atr_stop"))}
    assert s2["B"]["atr_stop_multiple"] == 2.0 and s2["B"]["label"] is None
    assert s2["B"]["differs_by"] == "ATR stop 2.0× (control 2.5×)"
    s3 = {a["arm"]: a for a in lab._arm_rows(rs.get_study("s3_entry_rules"))}
    assert s3["B"]["entry_rules"]["max_positions_per_sector"] == 2 and s3["B"]["label"] is None
    s4 = {a["arm"]: a for a in lab._arm_rows(rs.get_queued(_S4).definition)}
    assert s4["A"]["label"] == "enter at the extended-hours fill"
    assert s4["B"]["label"] == "defer to the regular session"
    assert s4["B"]["differs_by"] == "defer to the regular session (control: enter at the extended-hours fill)"
    s6 = {a["arm"]: a for a in lab._arm_rows(rs.get_queued(_S6).definition)}
    assert (s6["A"]["label"], s6["B"]["label"]) == ("Kelly weight", "flat paper probe")
    assert s6["B"]["differs_by"] == "flat paper probe (control: Kelly weight)"
    for rows in (s4, s6):  # one shared exit rule, never shown as an arm's ATR multiple
        assert all(r["atr_stop_multiple"] is None and "ATR" not in (r["differs_by"] or "") for r in rows.values())
        assert rows["A"]["differs_by"] is None and rows["A"]["is_control"]


def test_labelled_kind_without_labels_is_null_never_guessed():
    import dataclasses

    bare = dataclasses.replace(rs.get_queued(_S4).definition, arm_labels={})
    rows = lab._arm_rows(bare)
    assert all(r["label"] is None and r["differs_by"] is None and r["atr_stop_multiple"] is None for r in rows)


def test_registry_rejects_arm_labels_for_unknown_arms():
    import dataclasses

    bad = dataclasses.replace(rs.get_study("s2_atr_stop"), arm_labels={"Z": "nope"})
    with pytest.raises(ValueError, match="arm_labels"):
        rs._validate_study(bad)


def test_arm_labels_are_not_part_of_the_identity():
    import dataclasses

    d = rs.get_queued(_S6).definition
    assert rs.definition_identity(d) == rs.definition_identity(dataclasses.replace(d, arm_labels={}))


# -- the endpoint -------------------------------------------------------------------

def test_detail_endpoint_activated_queued_study_is_200(monkeypatch, _queued_out):
    _activate(_S4)
    _seed_s4()
    monkeypatch.setattr(lab, "_read_state", lambda sid: "collecting")
    r = client.get(f"/strategy/rule-studies/{_S4}/detail")
    assert r.status_code == 200
    body = r.json()
    assert body["error"] is None and body["status"] == "active" and body["kind"] == "deferral"
    assert len(body["entries"]) == 3 and all(e["arms_with_leg"] is None for e in body["entries"])


def test_detail_endpoint_queued_study_is_200_not_404(_queued_out):
    r = client.get(f"/strategy/rule-studies/{_S6}/detail")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "queued" and body["entries"] is None and body["queue_entry"]["state"] == "due"
    r = client.get("/strategy/rule-studies/s5_exit_rules/detail")
    assert r.status_code == 200 and r.json()["status"] == "queued"


def test_detail_endpoint_unknown_id_is_still_404(_queued_out):
    r = client.get("/strategy/rule-studies/s9_not_registered/detail")
    assert r.status_code == 404 and r.json()["detail"]["error"] == "unknown_study"


def test_iso_sends_naive_store_times_as_utc():
    """The rule-study tables hold naive UTC. Sent without an offset the Rule
    Tests screen showed an entry at 10:31 ET as 3:31 PM."""
    assert lab._iso(datetime(2026, 12, 30, 15, 31, 0)) == "2026-12-30T15:31:00+00:00"
    assert lab._iso(pd.Timestamp("2026-12-30 15:31:00")) == "2026-12-30T15:31:00+00:00"
    aware = datetime(2026, 12, 30, 15, 31, 0, tzinfo=timezone.utc)
    assert lab._iso(aware) == "2026-12-30T15:31:00+00:00"
    assert lab._iso(None) is None and lab._iso(pd.NaT) is None
