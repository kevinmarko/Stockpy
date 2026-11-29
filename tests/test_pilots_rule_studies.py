"""Tests for ``pilots/rule_studies.py::compute_rule_studies`` (``GET /strategy/rule-studies``).

Every read_state, the pause reason reaching the payload, null-not-zero, never
raising, and that a request never computes a result nor writes the frozen read.
"""
from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from data import rule_shadow_store as rss
from execution import rule_studies as rs
from execution import rule_study_read as rsr
from pilots import rule_studies as prs
from settings import settings
from tests.test_rule_study_report import SMALL, TODAY, _cohort, _real


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    prs.clear_cache()
    monkeypatch.setattr(rs, "RULE_STUDIES", (SMALL,))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 2.5)

    def never(*a, **k):
        raise AssertionError("a GET must never freeze or compute results")

    monkeypatch.setattr(rsr, "freeze_or_load_read", never)
    monkeypatch.setattr(rsr, "sign_flip_lower_bound", never)
    yield
    prs.clear_cache()


def _feed(monkeypatch, legs, real):
    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", lambda self, *a, **k: legs)
    monkeypatch.setattr(rsr, "_load_real_closes", lambda: real)


def _one(tmp_path, today=TODAY):
    out = prs.compute_rule_studies(today=today, output_dir=str(tmp_path))
    assert out["error"] is None and len(out["studies"]) == 1
    json.dumps(out, allow_nan=False)  # strict JSON: no NaN/inf anywhere
    return out["studies"][0]


def _ident(study=None):
    """The identity fields a CLI-frozen report embeds: start_date, arms and the
    registry's freeze_identity (rebased_at, entry_profiles), like a genuine file."""
    study = study or SMALL
    return {"start_date": study.start_date.isoformat(), "arms": dict(study.arms),
            **rsr.freeze_identity(study)}


def _write_frozen(tmp_path, text):
    p = tmp_path / "rule_studies" / f"{SMALL.study_id}_read.json"
    p.parent.mkdir(parents=True)
    p.write_text(text)
    return p


# -- read states ------------------------------------------------------------------

def test_collecting_shape_and_preregistered_block(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    s = _one(tmp_path)
    assert s["read_state"] == "collecting" and s["read_state_detail"] is None
    assert s["study_id"] == SMALL.study_id and s["status"] == "active" and s["doc_path"] == SMALL.doc_path
    pre = s["preregistered"]
    assert pre["arms"] == {"A": 2.5, "B": 2.0, "C": 3.5} and pre["control_arm"] == "A"
    assert pre["planned_entries"] == 24 and pre["min_divergent"] == 6 and pre["bootstrap_draws"] == 2000
    assert pre["control_setting"] == "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
    assert s["live_control_value"] == 2.5 and s["paused"] is False and s["pause_reason"] is None
    p = s["progress"]
    assert p["entries"] == 5 and p["legs_per_arm"]["A"]["closed"] == 5 and p["read_point"] is False
    assert p["divergent_pairs_in_cohort"] == {"B": 5, "C": 5}
    assert p["shadow_agreement"]["rate"] is None and p["shadow_agreement"]["comparable"] == 5
    assert s["frozen_read"] is None


def test_read_point_reached_unfrozen_shows_no_results(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    s = _one(tmp_path)
    assert s["read_state"] == "read_point_reached_unfrozen"
    assert "daily report freezes it" in s["read_state_detail"]
    assert s["progress"]["read_point"] is True and s["progress"]["shadow_agreement"]["rate"] == pytest.approx(1.0)
    blob = json.dumps(s)
    assert "mean_d" not in blob and "verdict" not in blob and "lower_bound" not in blob
    assert not (tmp_path / "rule_studies").exists()


def test_read_pending_when_agreement_unavailable_at_the_read_point(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, [])  # readable but nothing comparable
    s = _one(tmp_path)
    assert s["read_state"] == "read_pending"
    assert "shadow agreement unavailable" in s["read_state_detail"]
    assert s["progress"]["shadow_agreement"]["rate"] is None
    assert not (tmp_path / "rule_studies").exists()


def test_read_pending_at_the_hard_stop_with_no_legs(monkeypatch, tmp_path):
    _feed(monkeypatch, pd.DataFrame(columns=rss.FRAME_COLUMNS), [])
    s = _one(tmp_path, today=date(2027, 12, 1))
    assert s["read_state"] == "read_pending" and s["progress"]["read_point_reason"] == "hard stop reached"


def test_frozen_read_is_returned_verbatim_with_nan_nulled(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    _write_frozen(tmp_path, json.dumps({
        **_ident(), "study_id": SMALL.study_id, "today_et": "2026-12-20", "recommended_arm": "B",
        "results": {"B": {"verdict": "ADOPT", "mean_d": 0.01, "lower_bound": float("nan")}},
    }))
    s = _one(tmp_path)
    assert s["read_state"] == "frozen" and "2026-12-20" in s["read_state_detail"]
    fr = s["frozen_read"]
    assert fr["recommended_arm"] == "B" and fr["results"]["B"]["verdict"] == "ADOPT"
    assert fr["results"]["B"]["lower_bound"] is None  # NaN -> null, never 0
    assert s["progress"]["entries"] == 24  # current progress still shown


def test_frozen_wins_even_when_data_is_unavailable(monkeypatch, tmp_path):
    _feed(monkeypatch, pd.DataFrame(), None)
    _write_frozen(tmp_path, json.dumps({**_ident(), "study_id": SMALL.study_id, "today_et": "2026-12-20",
                                        "results": {"B": {"verdict": "KEEP"}}}))
    assert _one(tmp_path)["read_state"] == "frozen"


@pytest.mark.parametrize("body", [
    {"today_et": "2026-12-20", "results": {"B": {"verdict": "KEEP"}}},            # no study_id
    {"study_id": "some_other_study", "results": {"B": {"verdict": "KEEP"}}},     # wrong study
    {"study_id": "__SELF__", "results": {}},                                      # no arm results
    {"study_id": "__SELF__", "results": None},
])
def test_a_frozen_file_that_is_not_this_studys_read_is_unreadable(monkeypatch, tmp_path, body):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    if body.get("study_id") == "__SELF__":
        body = dict(body, study_id=SMALL.study_id, **_ident())
    _write_frozen(tmp_path, json.dumps(body))
    s = _one(tmp_path)
    assert s["read_state"] == "frozen_unreadable" and s["frozen_read"] is None


def test_agreement_counts_are_null_when_real_closes_are_unreadable(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, None)
    s = _one(tmp_path)
    assert s["read_state"] == "data_unavailable"
    ag = s["progress"]["shadow_agreement"]
    assert ag["rate"] is None
    for k in ("matches", "comparable", "excluded_non_rule_close", "pending_today"):
        assert ag[k] is None, k  # unmeasured, never 0
    assert s["progress"]["entries"] == 5  # the legs were readable


def test_card_carries_kind_defaulting_to_exit(monkeypatch, tmp_path):
    _feed(monkeypatch, pd.DataFrame(columns=rss.FRAME_COLUMNS), [])
    assert _one(tmp_path)["kind"] == "exit"


def test_jsonable_nulls_missing_and_unknown_values():
    assert prs._jsonable({"a": pd.NaT, "b": pd.NA, "c": object(), "d": float("inf")}) == {
        "a": None, "b": None, "c": None, "d": None}
    assert prs._jsonable({3, 1, 2}) == [1, 2, 3]


def test_frozen_unreadable_shows_the_error_and_no_results(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    p = _write_frozen(tmp_path, "{not json")
    s = _one(tmp_path)
    assert s["read_state"] == "frozen_unreadable" and str(p) in s["read_state_detail"]
    assert s["frozen_read"] is None
    assert p.read_text() == "{not json"  # never replaced


def test_data_unavailable_when_legs_unreadable_progress_is_null_not_zero(monkeypatch, tmp_path):
    def boom(self, *a, **k):
        assert k.get("strict") is True
        raise RuntimeError("database is locked")

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", boom)
    monkeypatch.setattr(rsr, "_load_real_closes", lambda: [])
    s = _one(tmp_path)
    assert s["read_state"] == "data_unavailable" and "database is locked" in s["read_state_detail"]
    p = s["progress"]
    for k in ("entries", "legs_per_arm", "divergent_pairs_in_cohort", "row_lost_share",
              "shadow_agreement", "read_point"):
        assert p[k] is None, k
    assert p["weeks_elapsed"] == pytest.approx(round((TODAY - SMALL.start_date).days / 7, 2))


def test_data_unavailable_when_real_closes_unreadable(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, None)
    s = _one(tmp_path)
    assert s["read_state"] == "data_unavailable"
    assert s["read_state_detail"] == "real main_pipeline closes unreadable"
    assert s["progress"]["entries"] == 24  # the legs were readable: real counts
    assert s["progress"]["shadow_agreement"]["rate"] is None
    assert not (tmp_path / "rule_studies").exists()


def test_store_constructor_failure_never_raises(monkeypatch, tmp_path):
    def boom(self, *a, **k):
        raise OSError("disk I/O error")

    monkeypatch.setattr(rss.RuleShadowStore, "__init__", boom)
    monkeypatch.setattr(rsr, "_load_real_closes", lambda: None)
    s = _one(tmp_path)
    assert s["read_state"] == "data_unavailable" and "disk I/O error" in s["read_state_detail"]


def test_top_level_failure_is_an_empty_list_with_error(monkeypatch, tmp_path):
    monkeypatch.setattr(rs, "RULE_STUDIES", None)  # not iterable
    _feed(monkeypatch, pd.DataFrame(), [])
    out = prs.compute_rule_studies(today=TODAY, output_dir=str(tmp_path))
    assert out["studies"] == [] and out["error"].startswith("rule studies unavailable:")


def test_one_study_failure_does_not_blank_the_others(monkeypatch, tmp_path):
    other = replace(SMALL, study_id="s9_other", title="other")
    monkeypatch.setattr(rs, "RULE_STUDIES", (SMALL, other))
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    real_card = prs._study_card

    def flaky(study, *a, **k):
        if study.study_id == "s9_other":
            raise RuntimeError("bad study")
        return real_card(study, *a, **k)

    monkeypatch.setattr(prs, "_study_card", flaky)
    out = prs.compute_rule_studies(today=TODAY, output_dir=str(tmp_path))
    states = {s["study_id"]: s["read_state"] for s in out["studies"]}
    assert states == {SMALL.study_id: "collecting", "s9_other": "data_unavailable"}
    assert out["error"] is None


# -- pause ------------------------------------------------------------------------

def test_pause_reason_when_live_setting_differs_from_arm_a(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", 3.0)
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    s = _one(tmp_path)
    assert s["paused"] is True and s["live_control_value"] == 3.0
    assert s["pause_reason"].startswith(rs.PAUSE_CONTROL_MISMATCH)
    assert s["pause_reason"] == rs.pause_reason(SMALL)


def test_pause_reason_when_live_setting_unreadable_and_value_null(monkeypatch, tmp_path):
    study = replace(SMALL, control_setting="NO_SUCH_SETTING_FOR_TESTS")
    monkeypatch.setattr(rs, "RULE_STUDIES", (study,))
    legs = _cohort(study, 5)
    _feed(monkeypatch, legs, _real(legs, study=study))
    s = _one(tmp_path)
    assert s["paused"] is True and s["pause_reason"] == rs.PAUSE_CONTROL_UNAVAILABLE
    assert s["live_control_value"] is None  # unreadable -> null, never 0


# -- GET never freezes; cache --------------------------------------------------------

def test_the_endpoint_never_creates_the_frozen_file(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from api import pilots_api

    out_dir = tmp_path / "output"
    out_dir.mkdir()
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(out_dir))
    monkeypatch.setattr(settings, "STATE_API_TOKEN", "", raising=False)
    study = replace(SMALL, start_date=date(2026, 1, 5))
    monkeypatch.setattr(rs, "RULE_STUDIES", (study,))
    legs = _cohort(study, 24)  # read point reached, agreement 100%: the CLI would freeze it
    _feed(monkeypatch, legs, _real(legs, study=study))
    r = TestClient(pilots_api.app, client=("127.0.0.1", 54123)).get("/strategy/rule-studies")
    assert r.status_code == 200
    s = r.json()["studies"][0]
    assert s["read_state"] == "read_point_reached_unfrozen"
    assert rsr.frozen_read_path(study).parent == out_dir / "rule_studies"
    assert not rsr.frozen_read_path(study).exists()
    assert list(out_dir.iterdir()) == []


def test_payload_is_cached_and_clear_cache_resets(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    first = _one(tmp_path)
    more = _cohort(SMALL, 8)
    _feed(monkeypatch, more, _real(more))
    assert _one(tmp_path)["progress"]["entries"] == first["progress"]["entries"] == 5
    prs.clear_cache()
    assert _one(tmp_path)["progress"]["entries"] == 8


def test_cached_payload_is_a_copy(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    _one(tmp_path)["progress"]["entries"] = 999
    assert _one(tmp_path)["progress"]["entries"] == 5


# -- entry studies (S3) -----------------------------------------------------------

# The real registry's S3 (the autouse fixture swaps RULE_STUDIES for SMALL).
_S3 = next(st for st in rs.RULE_STUDIES if st.study_id == "s3_entry_rules")

def _s3_only(monkeypatch, observed):
    s3 = _S3
    monkeypatch.setattr(rs, "RULE_STUDIES", (s3,))
    _feed(monkeypatch, pd.DataFrame(), [])
    monkeypatch.setattr(rsr, "_load_entry_decisions", lambda since: (pd.DataFrame(), None))
    monkeypatch.setattr(rss.RuleShadowStore, "observed_sessions", observed, raising=False)
    return s3


def test_entry_study_card_reads_its_observed_sessions(monkeypatch, tmp_path):
    """The API passes S3 its observed sessions (strict) and decisions, so the
    progress block is real, not 'observed sessions unavailable'."""
    seen = {}

    def observed(self, study_id, *, strict=False, since=None):
        seen["strict"] = strict
        seen["since"] = since
        return {"2026-11-25"}

    _s3_only(monkeypatch, observed)
    s = _one(tmp_path, today=date(2026, 11, 27))
    # A re-based study (S3 amendment 8) counts only runs at or after its cutoff.
    assert seen == {"strict": True, "since": rs.study_starts_at(_S3)}
    assert seen["since"] == _S3.rebased_at
    assert s["kind"] == "entry" and s["read_state"] == "collecting"
    assert s["frozen_read"] is None


def test_entry_study_card_unreadable_sessions_are_data_unavailable(monkeypatch, tmp_path):
    def observed(self, study_id, *, strict=False, since=None):
        raise RuntimeError("db locked")

    _s3_only(monkeypatch, observed)
    s = _one(tmp_path, today=date(2026, 11, 27))
    assert s["read_state"] == "data_unavailable" and "db locked" in s["read_state_detail"]


def test_entry_report_without_results_is_not_pending_for_want_of_them():
    """compute_results=False (the API path) at an entry read point: no results,
    and read_pending_reason does not blame the missing results."""
    s3 = _S3
    hard_stop_day = date.fromordinal(s3.start_date.toordinal() + 7 * s3.hard_stop_weeks + 1)
    rep = rsr.build_report(s3, pd.DataFrame(), [], hard_stop_day, pd.DataFrame(),
                           observed_sessions=set(), compute_results=False)
    assert rep["read_point"] is True and rep["results"] is None
    assert rep.get("results_computed") is False
    assert rsr.read_pending_reason(rep) != "no results computed"


def test_entry_study_card_shows_its_own_preregistration_and_session_progress(monkeypatch, tmp_path):
    _s3_only(monkeypatch, lambda self, study_id, *, strict=False, since=None: {"2026-11-25"})
    s = _one(tmp_path, today=date(2026, 11, 27))
    pre = s["preregistered"]
    assert pre["planned_days"] == 60 and pre["min_divergent_weeks"] == 8
    assert pre["benchmark_symbol"] == "SPY" and "planned_entries" not in pre
    prog = s["progress"]
    assert prog["sessions"] == 1 and prog["planned_days"] == 60
    assert prog["divergent_pairs_in_cohort"] is None


def test_entry_study_does_not_need_the_real_closes(monkeypatch, tmp_path):
    """S3's agreement is against the entry-decision log, so unreadable paper
    closes (S2's source) do not make its card unavailable."""
    _s3_only(monkeypatch, lambda self, study_id, *, strict=False, since=None: {"2026-11-25"})
    monkeypatch.setattr(rsr, "_load_real_closes", lambda: None)
    s = _one(tmp_path, today=date(2026, 11, 27))
    assert s["read_state"] == "collecting"


def test_frozen_entry_study_skips_the_decision_log_read(monkeypatch, tmp_path):
    _s3_only(monkeypatch, lambda self, study_id, *, strict=False, since=None: {"2026-11-25"})

    def no_read(since):
        raise AssertionError("the decision log is read for a frozen study")

    monkeypatch.setattr(rsr, "_load_entry_decisions", no_read)
    p = tmp_path / "rule_studies" / f"{_S3.study_id}_read.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({**_ident(_S3), "study_id": _S3.study_id, "today_et": "2026-11-27",
                             "results": {"B": {"verdict": "KEEP"}}}))
    s = _one(tmp_path, today=date(2026, 11, 27))
    assert s["read_state"] == "frozen"


def test_concurrent_misses_compute_once(monkeypatch, tmp_path):
    import threading

    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    calls = []
    real_compute = prs._compute
    gate = threading.Event()

    def slow(today, output_dir):
        calls.append(1)
        gate.wait(2)
        return real_compute(today, output_dir)

    monkeypatch.setattr(prs, "_compute", slow)
    threads = [threading.Thread(target=prs.compute_rule_studies,
                                kwargs=dict(today=TODAY, output_dir=str(tmp_path))) for _ in range(4)]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join(5)
    assert len(calls) == 1


# -- re-base (S3 amendment 8) -------------------------------------------------------

def test_preregistered_carries_start_fields_without_rebase(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    pre = _one(tmp_path)["preregistered"]
    rebased, starts = prs.study_start(SMALL)
    assert pre["starts_at"] == starts.isoformat()
    assert pre["rebased_at"] == (rebased.isoformat() if rebased else None)
    # 00:00 ET of start_date when the study was never re-based.
    if rebased is None:
        from zoneinfo import ZoneInfo
        assert starts.astimezone(ZoneInfo("America/New_York")).date() == SMALL.start_date
        assert starts.astimezone(ZoneInfo("America/New_York")).hour == 0


def test_preregistered_uses_the_registry_start_helpers(monkeypatch, tmp_path):
    cut = datetime(2026, 11, 25, 19, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(rs, "study_starts_at", lambda study: cut, raising=False)
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: cut, raising=False)
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    pre = _one(tmp_path)["preregistered"]
    assert pre["rebased_at"] == pre["starts_at"] == cut.isoformat()


def _frozen_with(tmp_path, **override):
    body = {**_ident(), "study_id": SMALL.study_id, "today_et": "2026-12-20",
            "results": {"B": {"verdict": "ADOPT"}}}
    body.update(override)
    return _write_frozen(tmp_path, json.dumps(body))


def test_frozen_read_with_matching_content_is_accepted(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    # JSON round-trip floats vs registry values compare numerically
    _frozen_with(tmp_path, arms={k: float(v) for k, v in SMALL.arms.items()})
    assert _one(tmp_path)["read_state"] == "frozen"


def test_frozen_read_with_a_different_start_date_is_unreadable(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    _frozen_with(tmp_path, start_date="2020-01-01")
    s = _one(tmp_path)
    assert s["read_state"] == "frozen_unreadable" and s["frozen_read"] is None
    assert "start_date" in s["read_state_detail"]


def test_frozen_read_with_different_arms_is_unreadable(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    _frozen_with(tmp_path, arms={"A": 2.5, "B": 2.0, "C": 9.9})
    s = _one(tmp_path)
    assert s["read_state"] == "frozen_unreadable" and s["frozen_read"] is None
    assert "arms" in s["read_state_detail"]


def test_frozen_read_missing_identity_fields_rule(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    _write_frozen(tmp_path, json.dumps({"study_id": SMALL.study_id, "today_et": "2026-12-20",
                                        "results": {"B": {"verdict": "ADOPT"}}}))
    # never re-based: arms cannot have changed, a legacy file without the keys reads
    assert _one(tmp_path)["read_state"] == "frozen"
    # re-based: a file that cannot prove its definitions fails closed
    prs.clear_cache()
    cut = datetime(2026, 11, 25, 19, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: cut, raising=False)
    monkeypatch.setattr(rs, "study_starts_at", lambda study: cut, raising=False)
    assert _one(tmp_path)["read_state"] == "frozen_unreadable"


def test_frozen_read_mtime_is_irrelevant(monkeypatch, tmp_path):
    """An old-arm read stays unreadable however fresh its mtime (copy/restore/touch),
    and a matching read stays frozen however old its mtime."""
    import os
    import time

    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    p = _frozen_with(tmp_path, arms={"A": 1.0, "B": 2.0, "C": 3.0})
    now = time.time()
    os.utime(p, (now + 86400, now + 86400))  # touched into the future
    assert _one(tmp_path)["read_state"] == "frozen_unreadable"
    prs.clear_cache()
    p.write_text(json.dumps({**_ident(), "study_id": SMALL.study_id, "today_et": "2026-12-20",
                             "results": {"B": {"verdict": "ADOPT"}}}))
    os.utime(p, (1, 1))  # epoch-old
    assert _one(tmp_path)["read_state"] == "frozen"


# -- read_frame pushdown (S3 amendment 8) -------------------------------------------

class _PushdownStore:
    """A store whose read_frame takes since= / study_ids= (records each call)."""

    def __init__(self, frames):
        self.frames, self.calls = frames, []

    def read_frame(self, study_id=None, status=None, *, strict=False, since=None, study_ids=None):
        self.calls.append({"strict": strict, "since": since,
                           "study_ids": None if study_ids is None else list(study_ids)})
        key = tuple(study_ids) if study_ids is not None else None
        return self.frames.get(key, pd.DataFrame(columns=["id", "study_id"]))


def test_read_study_legs_pushes_down_only_the_rebased_study(monkeypatch):
    plain, rebased_study = replace(SMALL, study_id="plain"), replace(SMALL, study_id="rebased")
    cut = datetime(2026, 11, 25, 20, 45, tzinfo=timezone.utc)
    real_start = prs.study_start
    monkeypatch.setattr(prs, "study_start",
                        lambda s: (cut, cut) if s.study_id == "rebased" else real_start(s))
    store = _PushdownStore({
        ("plain",): pd.DataFrame({"id": [1, 4], "study_id": ["plain", "plain"]}),
        ("rebased",): pd.DataFrame({"id": [3], "study_id": ["rebased"]}),
    })
    df = prs.read_study_legs(store, [plain, rebased_study], strict=True)
    assert store.calls == [
        {"strict": True, "since": cut, "study_ids": ["rebased"]},
        {"strict": True, "since": None, "study_ids": ["plain"]},
    ]
    assert df["id"].tolist() == [1, 3, 4]  # ordered by leg id, like read_frame


def test_read_study_legs_reads_whole_on_an_older_store():
    class _Old:
        def __init__(self):
            self.kw = None

        def read_frame(self, study_id=None, status=None, *, strict=False):
            self.kw = {"study_id": study_id, "strict": strict}
            return pd.DataFrame({"id": [7]})

    old = _Old()
    assert prs.read_study_legs(old, [SMALL], strict=True)["id"].tolist() == [7]
    assert old.kw == {"study_id": None, "strict": True}


def test_read_study_legs_strict_errors_propagate():
    class _Broken(_PushdownStore):
        def read_frame(self, *a, **k):
            raise RuntimeError("database is locked")

    with pytest.raises(RuntimeError):
        prs.read_study_legs(_Broken({}), [SMALL], strict=True)


def test_count_legs_before_start_counts_in_sql(monkeypatch, tmp_path):
    store = rss.RuleShadowStore(db_url=f"sqlite:///{tmp_path / 'legs.db'}")
    cut = datetime(2026, 11, 25, 20, 45, tzinfo=timezone.utc)
    early, late = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc), datetime(2026, 11, 25, 21, 0, tzinfo=timezone.utc)
    legs = [{"study_id": SMALL.study_id, "arm": arm, "symbol": sym, "source_entry_ts": ts,
             "source_entry_price": 10.0, "atr_multiple": 2.5}
            for sym, ts in (("AAA", early), ("BBB", early), ("CCC", late)) for arm in ("A", "B")]
    assert store.open_legs(legs, opened_at=late) == 6
    assert prs.count_legs_before_start(store, SMALL) == 0  # never re-based: nothing excluded
    monkeypatch.setattr(prs, "study_start", lambda s: (cut, cut))
    assert prs.count_legs_before_start(store, SMALL) == 4
    assert prs.count_legs_before_start(store, replace(SMALL, study_id="other")) == 0


def test_count_legs_before_start_is_none_when_unreadable(monkeypatch):
    cut = datetime(2026, 11, 25, 20, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(prs, "study_start", lambda s: (cut, cut))

    class _NoEngine:
        @property
        def engine(self):
            raise RuntimeError("no engine")

    assert prs.count_legs_before_start(_NoEngine(), SMALL) is None  # unavailable, never 0


def test_count_legs_before_start_missing_table_is_zero(monkeypatch, tmp_path):
    from sqlalchemy import create_engine

    cut = datetime(2026, 11, 25, 20, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(prs, "study_start", lambda s: (cut, cut))

    class _Empty:
        engine = create_engine(f"sqlite:///{tmp_path / 'empty.db'}")

    assert prs.count_legs_before_start(_Empty(), SMALL) == 0


# -- frozen identity: rebased_at and entry_profiles ---------------------------------

def test_frozen_read_with_a_different_rebased_at_is_unreadable(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    cut = datetime(2026, 11, 25, 20, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(rs, "study_rebased_at", lambda study: cut, raising=False)
    monkeypatch.setattr(rs, "study_starts_at", lambda study: cut, raising=False)
    _frozen_with(tmp_path, rebased_at=None)  # frozen before the re-base
    s = _one(tmp_path)
    assert s["read_state"] == "frozen_unreadable" and "rebased_at" in s["read_state_detail"]
    prs.clear_cache()
    _frozen_with_path = tmp_path / "rule_studies" / f"{SMALL.study_id}_read.json"
    body = json.loads(_frozen_with_path.read_text())
    body["rebased_at"] = cut.isoformat()
    _frozen_with_path.write_text(json.dumps(body))
    assert _one(tmp_path)["read_state"] == "frozen"


def test_frozen_read_with_rebased_at_on_a_never_rebased_study_is_unreadable(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    _frozen_with(tmp_path, rebased_at="2026-11-25T20:45:00+00:00")
    assert _one(tmp_path)["read_state"] == "frozen_unreadable"


def test_frozen_read_entry_profiles_compared_through_freeze_identity(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 24)
    _feed(monkeypatch, legs, _real(legs))
    want = {"A": {"earnings_blackout_days": 0}, "H": {"earnings_blackout_days": 5}}
    monkeypatch.setattr(rsr, "freeze_identity",
                        lambda study: {"rebased_at": None, "entry_profiles": want}, raising=False)
    _frozen_with(tmp_path, entry_profiles={"A": {"earnings_blackout_days": 0},
                                           "H": {"earnings_blackout_days": 3}})
    s = _one(tmp_path)
    assert s["read_state"] == "frozen_unreadable" and "entry profiles" in s["read_state_detail"]
    prs.clear_cache()
    _frozen_with_path = tmp_path / "rule_studies" / f"{SMALL.study_id}_read.json"
    body = json.loads(_frozen_with_path.read_text())
    body["entry_profiles"] = want
    _frozen_with_path.write_text(json.dumps(body))
    assert _one(tmp_path)["read_state"] == "frozen"
    prs.clear_cache()
    body.pop("entry_profiles")  # predates the key: not judged on it
    _frozen_with_path.write_text(json.dumps(body))
    assert _one(tmp_path)["read_state"] == "frozen"


def test_read_study_legs_keeps_numeric_dtype_across_an_all_none_frame(monkeypatch):
    import warnings

    a, b = replace(SMALL, study_id="a"), replace(SMALL, study_id="b")
    cut = datetime(2026, 11, 25, 20, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(prs, "study_start", lambda s: (cut, cut) if s.study_id == "b" else (None, cut))
    store = _PushdownStore({
        ("a",): pd.DataFrame({"id": [1], "study_id": ["a"], "net_ret": [0.02]}),
        ("b",): pd.DataFrame({"id": [2], "study_id": ["b"], "net_ret": pd.Series([None], dtype=object)}),
    })
    with warnings.catch_warnings():
        warnings.simplefilter("error", FutureWarning)
        df = prs.read_study_legs(store, [a, b])
    assert df["net_ret"].dtype.kind == "f" and df["net_ret"].isna().tolist() == [False, True]


# -- entry_rules_check: live paper entry rules vs the control arm (settings only) --

def _rules(card):
    return {r["rule"]: r for r in card["entry_rules_check"]}


def _s3_with_control(monkeypatch, profile):
    """S3 with a test-chosen control profile, so these tests don't pin the
    registry's current arm values (they are re-based by amendment)."""
    s3 = replace(_S3, entry_profiles={**dict(_S3.entry_profiles), _S3.control_arm: profile})
    _s3_only(monkeypatch, lambda self, study_id, *, strict=False: {"2026-11-25"})
    monkeypatch.setattr(rs, "RULE_STUDIES", (s3,))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", True)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_VETO_ENABLED", False)
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
    monkeypatch.setattr(settings, "PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER", 0.25)
    return s3


def test_entry_rules_check_no_caps_control_with_live_caps_off(monkeypatch, tmp_path):
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, None, None, 0.25, False))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 0)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 0)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_RUNUP_20D", 0.0)
    rows = _rules(_one(tmp_path, today=date(2026, 11, 27)))
    # earnings_blackout_days: S3 arm H's rule, added to the control profile by
    # amendment 8 (#1387) after this check was written; off in the control.
    assert set(rows) == {"max_new_entries_per_day", "max_positions_per_sector",
                         "max_runup_20d", "regime_size_floor", "regime_veto",
                         "earnings_blackout_days"}
    assert rows["earnings_blackout_days"]["label"] == "Earnings blackout"
    assert rows["earnings_blackout_days"]["matches"] is True
    sector = rows["max_positions_per_sector"]
    # 0 = off is reported as None (off), never as a cap of 0.
    assert sector == {"rule": "max_positions_per_sector", "label": "Sector cap",
                      "setting": "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR",
                      "live": None, "live_readable": True, "control": None, "matches": True}
    assert rows["regime_size_floor"]["live"] == 0.25 and rows["regime_size_floor"]["matches"] is True
    assert rows["regime_veto"]["live"] is False and rows["regime_veto"]["matches"] is True


def test_entry_rules_check_live_sector_cap_on_differs_from_no_caps_control(monkeypatch, tmp_path):
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, None, None, 0.25, False))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 0)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 2)
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_RUNUP_20D", 0.0)
    card = _one(tmp_path, today=date(2026, 11, 27))
    sector = _rules(card)["max_positions_per_sector"]
    assert sector["live"] == 2.0 and sector["control"] is None and sector["matches"] is False
    # The same comparison the pause check makes: the study is paused on it.
    assert card["paused"] is True and "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR" in card["pause_reason"]


def test_entry_rules_check_capped_control_matches_live_cap(monkeypatch, tmp_path):
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, 2, None, 0.25, False))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 2)
    sector = _rules(_one(tmp_path, today=date(2026, 11, 27)))["max_positions_per_sector"]
    assert sector["live"] == 2.0 and sector["control"] == 2.0 and sector["matches"] is True


def test_entry_rules_check_unreadable_live_value_is_not_a_value(monkeypatch, tmp_path):
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, None, None, 0.25, False))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", True)  # a bool is not a cap
    sector = _rules(_one(tmp_path, today=date(2026, 11, 27)))["max_positions_per_sector"]
    assert sector["live_readable"] is False and sector["live"] is None and sector["matches"] is None


def test_entry_rules_check_regime_veto_block_mode_counts_as_veto(monkeypatch, tmp_path):
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, None, None, 0.25, False))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", False)
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block")
    veto = _rules(_one(tmp_path, today=date(2026, 11, 27)))["regime_veto"]
    assert veto["live"] is True and veto["control"] is False and veto["matches"] is False


def test_entry_rules_check_is_null_for_an_exit_study(monkeypatch, tmp_path):
    _feed(monkeypatch, pd.DataFrame(), [])
    assert _one(tmp_path)["entry_rules_check"] is None


def test_entry_rules_check_carries_no_outcome_fields(monkeypatch, tmp_path):
    """No peeking: the check is settings only, never a return, P&L or close."""
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, None, None, 0.25, False))
    for row in _one(tmp_path, today=date(2026, 11, 27))["entry_rules_check"]:
        assert set(row) == {"rule", "label", "setting", "live", "live_readable", "control", "matches"}


def test_entry_rules_check_veto_row_follows_pause_reason(monkeypatch, tmp_path):
    """A no-veto control also needs the regime gates skipped in size_down mode
    (pause_reason's rule): with the gates not skipped the row does not match."""
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, None, None, 0.25, False))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_SKIP_REGIME_GATES", False)
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "size_down")
    card = _one(tmp_path, today=date(2026, 11, 27))
    veto = _rules(card)["regime_veto"]
    assert veto["live"] is False and veto["control"] is False and veto["matches"] is False
    assert card["paused"] is True


def test_entry_rules_check_zero_control_reads_off(monkeypatch, tmp_path):
    _s3_with_control(monkeypatch, rs.EntryArmProfile(None, 0, None, 0.25, False))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 0)
    row = _rules(_one(tmp_path, today=date(2026, 11, 27)))["max_positions_per_sector"]
    assert row["control"] is None and row["matches"] is True


# -- sample size and ETA (backlog F1) ------------------------------------------------

from shared.study_sample_eta import ETA_FIELDS  # noqa: E402

# Words that would mean an outcome leaked into the progress block.
_EFFECT_WORDS = ("mean_d", "verdict", "lower_bound", "p_value", "pvalue", "net_ret", "recommended",
                 "difference", "results", "effect")


def _no_effect(block):
    blob = json.dumps(block).lower()
    for w in _EFFECT_WORDS:
        assert w not in blob.replace("no effect estimate", ""), w


def test_sample_eta_exit_study_shape_and_projection(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 10)  # two entries a week from 2026-11-24
    _feed(monkeypatch, legs, _real(legs))
    s = _one(tmp_path)
    eta = s["sample_eta"]
    assert eta["unit"] == "entries" and eta["planned_n_field"] == "planned_entries"
    assert eta["window_days"] == 28 and eta["min_entries"] == 5
    st = eta["study"]
    assert set(ETA_FIELDS) <= set(st)
    # planned n comes from the registration, never re-typed.
    assert st["planned_n"] == SMALL.planned_entries == s["preregistered"]["planned_entries"]
    assert st["n"] == s["progress"]["entries"] == 10
    assert st["progress"] == pytest.approx(10 / SMALL.planned_entries)
    assert st["window_entries"] == 6  # 12-08/09/15/16/22/23 in (12-02, 12-30]
    want = TODAY.toordinal() + math.ceil((SMALL.planned_entries - 10) / (6 / 28))
    assert st["eta_date"] == date.fromordinal(want).isoformat()
    assert st["hard_stop_date"] == date.fromordinal(SMALL.start_date.toordinal() + 7 * SMALL.hard_stop_weeks).isoformat()
    assert set(eta["arms"]) == set(SMALL.arm_ids)
    for arm, row in eta["arms"].items():
        assert row["is_control"] == (arm == SMALL.control_arm)
        assert row["n"] == 10 and row["planned_n"] == SMALL.planned_entries and row["eta_date"] == st["eta_date"]
    _no_effect(eta)


def test_sample_eta_few_entries_is_unavailable_not_a_date(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 3)
    _feed(monkeypatch, legs, _real(legs))
    st = _one(tmp_path, today=date(2026, 12, 2))["sample_eta"]["study"]
    assert st["n"] == 3 and st["eta_date"] is None
    assert "fewer than 5" in st["eta_unavailable_reason"]


def test_sample_eta_stalled_exit_study(monkeypatch, tmp_path):
    legs = _cohort(SMALL, 10)  # last entry 2026-12-23
    _feed(monkeypatch, legs, _real(legs))
    st = _one(tmp_path, today=date(2027, 2, 15))["sample_eta"]["study"]
    assert st["eta_date"] is None and st["eta_unavailable_reason"].startswith("stalled")


def test_sample_eta_is_null_counts_when_legs_unreadable(monkeypatch, tmp_path):
    def boom(self, *a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", boom)
    monkeypatch.setattr(rsr, "_load_real_closes", lambda: [])
    s = _one(tmp_path)
    st = s["sample_eta"]["study"]
    assert st["n"] is None and st["progress"] is None and st["eta_date"] is None
    assert st["planned_n"] == SMALL.planned_entries


def test_sample_eta_entry_study_projects_sessions(monkeypatch, tmp_path):
    sessions = {f"2026-12-{d:02d}" for d in (1, 2, 3, 4, 7, 8, 9, 10, 11)}
    _s3_only(monkeypatch, lambda self, study_id, *, strict=False, since=None: sessions)
    s = _one(tmp_path, today=date(2026, 12, 14))
    eta = s["sample_eta"]
    assert eta["unit"] == "sessions" and eta["planned_n_field"] == "planned_days"
    st = eta["study"]
    assert st["n"] == s["progress"]["sessions"] == 9 and st["planned_n"] == _S3.planned_days == 60
    assert st["eta_date"] is not None and st["window_entries"] == 9
    for arm, row in eta["arms"].items():
        assert row["planned_n"] is None and row["eta_date"] is None
        assert "every arm reads at the study's 60 planned observed sessions" in row["eta_unavailable_reason"]
    _no_effect(eta)


def test_no_effect_estimate_before_planned_n_even_at_the_read_point(monkeypatch, tmp_path):
    """README rule: progress only before the planned n. The ETA block counts
    units; it never carries a difference, bound, p-value or verdict, and the
    unfrozen card carries none anywhere."""
    for n in (5, 24):  # collecting, then read point reached but unfrozen
        prs.clear_cache()
        legs = _cohort(SMALL, n)
        _feed(monkeypatch, legs, _real(legs))
        s = _one(tmp_path)
        assert s["frozen_read"] is None
        _no_effect(s["sample_eta"])
        blob = json.dumps(s)
        assert "mean_d" not in blob and "verdict" not in blob and "lower_bound" not in blob
def test_progress_passes_the_guard_blocked_disclosure_through(monkeypatch, tmp_path):
    # F3: an exit study's progress block carries guard_blocked_per_arm.
    from tests.test_rule_study_report import _with_guard_blocks

    legs = _with_guard_blocks(_cohort(SMALL, 5), [("B", 2)])
    _feed(monkeypatch, legs, _real(legs))
    p = _one(tmp_path)["progress"]
    assert p["guard_blocked_per_arm"]["B"] == {"legs": 1, "cohort": 1, "cohort_pairs": 1}
    assert p["guard_blocked_per_arm"]["A"]["legs"] == 0


def test_unreadable_legs_null_the_guard_blocked_disclosure(monkeypatch, tmp_path):
    def boom(self, *a, **k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(rss.RuleShadowStore, "read_frame", boom)
    monkeypatch.setattr(rsr, "_load_real_closes", lambda: [])
    assert _one(tmp_path)["progress"]["guard_blocked_per_arm"] is None


# -- the queue (D1 PR 2): an activated queued study gets a card ---------------

def test_an_activated_queued_study_gets_a_card_with_its_activation_start(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    q = sorted(rs.STUDY_QUEUE, key=lambda x: x.position)
    defn = replace(SMALL, study_id=q[0].study_id, status=rs.STATUS_QUEUED, start_date=None)
    monkeypatch.setattr(rs, "STUDY_QUEUE", (replace(q[0], definition=defn),) + tuple(q[1:]))
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    out = prs.compute_rule_studies(today=TODAY, output_dir=str(tmp_path))
    assert [c["study_id"] for c in out["studies"]] == [SMALL.study_id]  # not active: no card
    prs.clear_cache()
    path = rs.activation_path(defn.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": defn.study_id, "start_date": "2026-12-01",
                                "definition_identity": rs.definition_identity(defn)}))
    out = prs.compute_rule_studies(today=TODAY, output_dir=str(tmp_path))
    cards = {c["study_id"]: c for c in out["studies"]}
    assert set(cards) == {SMALL.study_id, defn.study_id}
    assert cards[defn.study_id]["preregistered"]["start_date"] == "2026-12-01"
    assert not (tmp_path / "rule_studies" / f"{defn.study_id}_read.json").exists()


# -- the queue and the slots (D1 PR 3) ----------------------------------------------

def _queue_env(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "RULE_STUDY_QUEUE_AUTO_ACTIVATE_ENABLED", True)


def _qrows(block):
    return {r["study_id"]: r for r in block["queue"]}


def test_payload_carries_queue_and_slots(monkeypatch, tmp_path):
    _queue_env(monkeypatch, tmp_path)
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    out = prs.compute_rule_studies(today=TODAY, output_dir=str(tmp_path))
    assert out["queue_error"] is None
    assert [r["study_id"] for r in out["queue"]] == ["s4_extended_hours_entries", "s6_sizing", "s5_exit_rules"]
    assert [r["position"] for r in out["queue"]] == [1, 2, 3]
    s4, s6, s5 = (_qrows(out)[k] for k in ("s4_extended_hours_entries", "s6_sizing", "s5_exit_rules"))
    # One active study (SMALL) holds one of two slots and S4 is built (D2 PR 2): this pass would
    # activate it (the GET only plans; it never writes an activation record).
    assert s4["state"] == "due" and s4["reasons"] == []
    # S6 is built (D2 S6 PR 2): only the slot holds it.
    assert s6["reasons"] == ["waiting_for_slot"]
    # S5 is built too (D2 S5 PR 2): only the strict order holds it (S6 waits for the slot).
    assert s5["reasons"] == ["queued_behind:s6_sizing"]
    assert not rs.activation_path("s4_extended_hours_entries").exists()
    assert s5["waits_for"] == ["s2_atr_stop"] and s5["activated_at"] is None and s5["start_date"] is None
    assert out["slots"] == {"max": 2, "held": 1, "over_cap": False,
                            "holders": [{"study_id": SMALL.study_id, "why": "collecting (no_frozen_read)"}]}
    json.dumps(out, allow_nan=False)


def test_queue_waiting_for_slot_and_for_a_study_to_settle(monkeypatch, tmp_path):
    from tests.test_rule_study_queue import exit_definition, queue_with

    _queue_env(monkeypatch, tmp_path)
    other = replace(SMALL, study_id="s9_other", title="other")
    monkeypatch.setattr(rs, "RULE_STUDIES", (SMALL, other))  # both slots held
    queue_with(monkeypatch, exit_definition)
    s4 = _qrows(prs.queue_block())["s4_extended_hours_entries"]
    assert s4["state"] == "queued" and s4["reasons"] == ["waiting_for_slot"]
    assert prs.queue_block()["slots"]["held"] == 2

    monkeypatch.setattr(rs, "RULE_STUDIES", (SMALL,))
    queue_with(monkeypatch, exit_definition, waits={"s4_extended_hours_entries": (SMALL.study_id,)})
    s4 = _qrows(prs.queue_block())["s4_extended_hours_entries"]
    assert len(s4["reasons"]) == 1 and s4["reasons"][0].startswith(f"waiting_for:{SMALL.study_id} (")


def test_queue_shows_an_activation_record_and_its_slot(monkeypatch, tmp_path):
    from execution import rule_study_queue as rq
    from tests.test_rule_study_queue import NOW, exit_definition, queue_with

    _queue_env(monkeypatch, tmp_path)
    queue_with(monkeypatch, exit_definition)
    assert rq.activate_due(now=NOW, notifier=lambda *a, **k: None)["activated"] == ["s4_extended_hours_entries"]
    before = sorted(p.name for p in (tmp_path / "rule_studies").iterdir())
    block = prs.queue_block()
    s4 = _qrows(block)["s4_extended_hours_entries"]
    assert s4["state"] == "active" and s4["activated_at"].startswith("2027-05-07T22:15")
    assert s4["start_date"] == "2027-05-08"
    assert s4["controls_in_force"]["PAPER_PIPELINE_ATR_STOP_MULTIPLE"] == 2.5
    assert [h["study_id"] for h in block["slots"]["holders"]] == [SMALL.study_id, "s4_extended_hours_entries"]
    assert sorted(p.name for p in (tmp_path / "rule_studies").iterdir()) == before  # the GET wrote nothing


def test_queue_unreadable_activation_holds_a_slot(monkeypatch, tmp_path):
    from tests.test_rule_study_queue import exit_definition, queue_with

    _queue_env(monkeypatch, tmp_path)
    queue_with(monkeypatch, exit_definition)
    path = rs.activation_path("s4_extended_hours_entries")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken")
    block = prs.queue_block()
    s4 = _qrows(block)["s4_extended_hours_entries"]
    assert s4["state"] == rs.QSTATE_UNREADABLE and s4["reasons"]
    assert any(h["study_id"] == "s4_extended_hours_entries" and h["why"].startswith(rs.QSTATE_UNREADABLE)
               for h in block["slots"]["holders"])
    assert path.read_text() == "{broken"


def test_queue_failure_is_an_honest_unavailable_and_cards_stay(monkeypatch, tmp_path):
    from execution import rule_study_queue as rq

    _queue_env(monkeypatch, tmp_path)

    def boom(**_k):
        raise RuntimeError("queue files unreadable")

    monkeypatch.setattr(rq, "plan", boom)
    legs = _cohort(SMALL, 5)
    _feed(monkeypatch, legs, _real(legs))
    out = prs.compute_rule_studies(today=TODAY, output_dir=str(tmp_path))
    assert out["queue"] is None and out["slots"] is None
    assert "queue files unreadable" in out["queue_error"]
    assert len(out["studies"]) == 1 and out["error"] is None


def test_split_reason():
    assert prs._split_reason(None) == [] and prs._split_reason("") == []
    assert prs._split_reason("a; waiting_for:x (its read is not frozen (no_frozen_read)); b") == [
        "a", "waiting_for:x (its read is not frozen (no_frozen_read))", "b"]


def test_split_reason_only_splits_queued_codes():
    raw = "ValueError: bad json; line 3 (a; b)"
    # an activation_* state carries free text (maybe a raw exception): one item
    for st in ("activation_unreadable", "activation_stale", "activation_orphan"):
        assert prs._split_reason(raw, st) == [raw]
    # a queued row's joined codes still split
    assert prs._split_reason("queued_behind:s1; waiting_for_slot", "queued") == ["queued_behind:s1", "waiting_for_slot"]
    assert prs._split_reason("  ", "activation_stale") == []


# -- S4, the deferral kind (study automation D2 PR 2) ----------------------------------

def _s4_card(monkeypatch, tmp_path, n, *, boom=False, today=None):
    from tests import test_rule_study_read_s4 as s4t

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    q = rs.get_queued("s4_extended_hours_entries")
    path = rs.activation_path(q.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": q.study_id, "start_date": s4t.START.isoformat(),
                                "definition_identity": rs.definition_identity(q.definition)}))
    defs, legs = s4t._study(n, status=lambda i: ["opened", "deferred_cancelled", "a_exited_first"][i % 3])
    _feed(monkeypatch, legs, s4t._real(legs))
    seen = {}

    def read_deferrals(self, study_id=None, status=None, *, strict=False):
        seen["strict"] = strict
        if boom:
            raise RuntimeError("deferrals locked")
        return defs

    monkeypatch.setattr(rss.RuleShadowStore, "read_deferrals", read_deferrals)
    out = prs.compute_rule_studies(today=today or s4t.TODAY, output_dir=str(tmp_path))
    json.dumps(out, allow_nan=False)
    cards = {c["study_id"]: c for c in out["studies"]}
    return cards[q.study_id], seen


_S4_OUTCOME_WORDS = ("mean_d", "p_value", "lower_bound", "verdict", "cancel", "exited", "dropped", "p5_")


def test_s4_card_progress_holds_only_the_registered_fields(monkeypatch, tmp_path):
    card, seen = _s4_card(monkeypatch, tmp_path, 30)
    assert seen["strict"] is True
    assert card["kind"] == "deferral" and card["read_state"] == "collecting" and card["frozen_read"] is None
    pr = card["progress"]
    assert pr["entries"] == 30 and pr["pending_b"] == 0 and pr["read_point"] is False
    assert pr["legs_per_arm"]["A"]["total"] == 30 and pr["legs_per_arm"]["B"]["total"] == 10
    assert pr["shadow_agreement"] is None and pr["divergent_pairs_in_cohort"] is None
    assert pr["row_lost_share"] is None
    pre = card["preregistered"]
    assert (pre["planned_entries"], pre["min_usable_pairs"], pre["min_effect"], pre["hard_stop_weeks"]) == (
        80, 40, 0.005, 40)
    blob = json.dumps(card)
    for w in _S4_OUTCOME_WORDS:
        assert w not in blob, w
    # B has no planned n of its own in the ETA block.
    assert card["sample_eta"]["arms"]["B"]["planned_n"] is None
    assert card["sample_eta"]["study"]["n"] == 30


def test_s4_card_at_the_read_point_computes_nothing(monkeypatch, tmp_path):
    card, _seen = _s4_card(monkeypatch, tmp_path, 80)
    assert card["read_state"] == "read_point_reached_unfrozen" and card["frozen_read"] is None
    assert card["progress"]["read_point"] is True and card["progress"]["shadow_agreement"] is None
    blob = json.dumps(card)
    for w in _S4_OUTCOME_WORDS:
        assert w not in blob, w
    assert not (tmp_path / "rule_studies" / "s4_extended_hours_entries_read.json").exists()


def test_s4_card_unreadable_deferrals_are_data_unavailable(monkeypatch, tmp_path):
    card, _seen = _s4_card(monkeypatch, tmp_path, 30, boom=True)
    assert card["read_state"] == "data_unavailable" and "deferrals locked" in card["read_state_detail"]
    assert card["progress"]["entries"] is None and card["progress"]["pending_b"] is None


def test_s4_frozen_read_needs_its_deferral_identity(monkeypatch, tmp_path):
    from tests import test_rule_study_read_s4 as s4t

    st = s4t.S4  # the registered definition, started 2026-11-30 (the record below)
    body = {"study_id": st.study_id, "start_date": st.start_date.isoformat(), "arms": dict(st.arms),
            **rsr.freeze_identity(st), "today_et": "2027-05-03", "results": {"B": {"verdict": "KEEP"}},
            "recommended_arm": None}
    p = tmp_path / "rule_studies" / f"{st.study_id}_read.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(body))
    card, _ = _s4_card(monkeypatch, tmp_path, 80)
    assert card["read_state"] == "frozen" and card["frozen_read"]["results"]["B"]["verdict"] == "KEEP"
    prs.clear_cache()
    p.write_text(json.dumps(dict(body, min_effect=0.01)))
    card, _ = _s4_card(monkeypatch, tmp_path, 80)
    assert card["read_state"] == "frozen_unreadable" and "min_effect" in card["read_state_detail"]



# -- S6, the sizing kind (study automation D2 S6 PR 2) ----------------------------------

def _s6_card(monkeypatch, tmp_path, n, *, boom=False, today=None, divergent=lambda i: i % 2 == 0):
    from tests import test_rule_study_read_s6 as s6t

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    q = rs.get_queued("s6_sizing")
    path = rs.activation_path(q.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": q.study_id, "start_date": s6t.START.isoformat(),
                                "definition_identity": rs.definition_identity(q.definition),
                                "controls_in_force": {"PAPER_PIPELINE_PROBE_WEIGHT": 0.01,
                                                      "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY": True}}))
    sizing, legs = s6t._study(n, divergent=divergent)
    _feed(monkeypatch, legs, s6t._real(legs))
    seen = {}

    def read_sizing(self, study_id=None, *, strict=False):
        seen["strict"] = strict
        if boom:
            raise RuntimeError("sizing locked")
        return sizing

    monkeypatch.setattr(rss.RuleShadowStore, "read_sizing", read_sizing)
    out = prs.compute_rule_studies(today=today or s6t.TODAY, output_dir=str(tmp_path))
    json.dumps(out, allow_nan=False)
    cards = {c["study_id"]: c for c in out["studies"]}
    return cards[q.study_id], seen


_S6_OUTCOME_WORDS = ("mean_d", "p_value", "lower_bound", "verdict", "dropped", "p5_", "sum_w", "dollars",
                     "mismatch", "exploratory")


def test_s6_card_progress_holds_only_the_registered_fields(monkeypatch, tmp_path):
    card, seen = _s6_card(monkeypatch, tmp_path, 40)
    assert seen["strict"] is True
    assert card["kind"] == "sizing" and card["read_state"] == "collecting" and card["frozen_read"] is None
    pr = card["progress"]
    assert pr["entries"] == 40 and pr["divergent_pairs_in_cohort"] == {"B": 20} and pr["read_point"] is False
    assert pr["legs_per_arm"]["A"]["total"] == 40 and pr["legs_per_arm"]["B"]["total"] == 40
    assert pr["shadow_agreement"] is None and pr["row_lost_share"] is None
    assert set(pr) == {"entries", "legs_per_arm", "divergent_pairs_in_cohort", "weeks_elapsed", "row_lost_share",
                       "shadow_agreement", "read_point", "read_point_reason", "hard_stop"}
    pre = card["preregistered"]
    assert (pre["planned_entries"], pre["min_divergent"], pre["hard_stop_weeks"]) == (100, 25, 26)
    assert (pre["reference_equity"], pre["max_weight_ratio"]) == (100_000.0, 1.25)
    blob = json.dumps(card)
    for w in _S6_OUTCOME_WORDS:
        assert w not in blob, w
    assert card["sample_eta"]["study"]["n"] == 40


def test_s6_card_at_the_read_point_computes_nothing(monkeypatch, tmp_path):
    card, _seen = _s6_card(monkeypatch, tmp_path, 100)
    assert card["read_state"] == "read_point_reached_unfrozen" and card["frozen_read"] is None
    assert card["progress"]["read_point"] is True and card["progress"]["shadow_agreement"] is None
    blob = json.dumps(card)
    for w in _S6_OUTCOME_WORDS:
        assert w not in blob, w
    assert not (tmp_path / "rule_studies" / "s6_sizing_read.json").exists()


def test_s6_card_unreadable_sizing_rows_are_data_unavailable(monkeypatch, tmp_path):
    card, _seen = _s6_card(monkeypatch, tmp_path, 30, boom=True)
    assert card["read_state"] == "data_unavailable" and "sizing locked" in card["read_state_detail"]
    assert card["progress"]["entries"] is None and card["progress"]["divergent_pairs_in_cohort"] is None


def test_s6_frozen_read_needs_its_sizing_identity(monkeypatch, tmp_path):
    from tests import test_rule_study_read_s6 as s6t

    st = s6t.S6
    body = {"study_id": st.study_id, "start_date": st.start_date.isoformat(), "arms": dict(st.arms),
            **rsr.freeze_identity(st), "today_et": "2027-05-03", "results": {"B": {"verdict": "KEEP"}},
            "recommended_arm": None}
    p = tmp_path / "rule_studies" / f"{st.study_id}_read.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(body))
    card, _ = _s6_card(monkeypatch, tmp_path, 100)
    assert card["read_state"] == "frozen" and card["frozen_read"]["results"]["B"]["verdict"] == "KEEP"
    prs.clear_cache()
    p.write_text(json.dumps(dict(body, reference_equity=50_000.0)))
    card, _ = _s6_card(monkeypatch, tmp_path, 100)
    assert card["read_state"] == "frozen_unreadable" and "reference_equity" in card["read_state_detail"]


# -- S5, the exit-rules kind (study automation D2 S5 PR 2) ------------------------------

def _s5_card(monkeypatch, tmp_path, n, *, k_act=2.0, today=None, real="mirror", live=None, **legs_kw):
    from tests import test_rule_study_read_s5 as s5t

    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "PAPER_PIPELINE_ATR_STOP_MULTIPLE", k_act if live is None else live)
    q = rs.get_queued("s5_exit_rules")
    path = rs.activation_path(q.study_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study_id": q.study_id, "start_date": s5t.START.isoformat(),
                                "definition_identity": rs.definition_identity(q.definition),
                                "controls_in_force": {"PAPER_PIPELINE_ATR_STOP_MULTIPLE": k_act}}))
    study = s5t.resolved(k_act)
    legs = s5t._legs(range(n), study=study, **legs_kw)
    _feed(monkeypatch, legs, s5t._real(legs) if real == "mirror" else real)
    out = prs.compute_rule_studies(today=today or s5t.TODAY, output_dir=str(tmp_path))
    json.dumps(out, allow_nan=False)
    cards = {c["study_id"]: c for c in out["studies"]}
    return cards[q.study_id]


_S5_OUTCOME_WORDS = ("mean_d", "p_value", "lower_bound", "verdict", "dropped", "p5_", "exploratory",
                     "stop_trailing", "time_stops", "high_water", "close_reason", "net_ret", "exit_price")


def test_s5_card_progress_is_the_exit_block_plus_the_hard_stop_and_k_act(monkeypatch, tmp_path):
    card = _s5_card(monkeypatch, tmp_path, 40)
    assert card["kind"] == "exit_rules" and card["read_state"] == "collecting" and card["frozen_read"] is None
    pr = card["progress"]
    assert set(pr) == {"entries", "legs_per_arm", "divergent_pairs_in_cohort", "guard_blocked_per_arm",
                       "weeks_elapsed", "row_lost_share", "shadow_agreement", "read_point", "read_point_reason",
                       "hard_stop", "activation_multiple"}
    assert pr["entries"] == 40 and pr["divergent_pairs_in_cohort"] == {"B": 40, "C": 40}
    assert pr["activation_multiple"] == 2.0 and pr["hard_stop"] is False and pr["read_point"] is False
    assert pr["shadow_agreement"]["rate"] == 1.0
    pre = card["preregistered"]
    assert pre["arms"] == {"A": 2.0, "B": 2.0, "C": 2.0} and pre["activation_multiple"] == 2.0
    assert pre["multiple_at_activation"] is True
    assert pre["exit_profiles"]["C"] == {"trailing": False, "time_stop_sessions": 20}
    assert (pre["planned_entries"], pre["min_divergent"], pre["hard_stop_weeks"]) == (120, 25, 30)
    assert card["live_control_value"] == 2.0 and card["paused"] is False
    blob = json.dumps(card)
    for w in _S5_OUTCOME_WORDS:
        assert w not in blob, w
    assert card["sample_eta"]["study"]["n"] == 40 and card["sample_eta"]["study"]["planned_n"] == 120


def test_s5_card_pauses_on_a_change_from_the_value_at_activation(monkeypatch, tmp_path):
    card = _s5_card(monkeypatch, tmp_path, 10, k_act=2.0, live=2.5)
    assert card["paused"] is True and card["pause_reason"].startswith("control_setting_changed")
    assert card["live_control_value"] == 2.5 and card["progress"]["activation_multiple"] == 2.0


def test_s5_card_at_the_read_point_computes_nothing(monkeypatch, tmp_path):
    card = _s5_card(monkeypatch, tmp_path, 120)
    assert card["read_state"] == "read_point_reached_unfrozen" and card["frozen_read"] is None
    assert card["progress"]["read_point"] is True
    for w in _S5_OUTCOME_WORDS:
        assert w not in json.dumps(card), w
    assert not (tmp_path / "rule_studies" / "s5_exit_rules_read.json").exists()


def test_s5_card_pending_while_a_powered_arm_lacks_the_agreement(monkeypatch, tmp_path):
    from tests import test_rule_study_read_s5 as s5t

    card = _s5_card(monkeypatch, tmp_path, 120, real=[], today=s5t.LATE)
    assert card["read_state"] == "read_pending" and "shadow agreement unavailable" in card["read_state_detail"]
    prs.clear_cache()
    # Every arm short of its pairs at the hard stop: UNDERPOWERED freezes from the counts.
    card = _s5_card(monkeypatch, tmp_path, 40, real=[], today=s5t.LATE)
    assert card["read_state"] == "read_point_reached_unfrozen"


def test_s5_frozen_read_needs_its_exit_rules_identity(monkeypatch, tmp_path):
    from tests import test_rule_study_read_s5 as s5t

    st = s5t.resolved(2.0)
    body = {"study_id": st.study_id, "start_date": st.start_date.isoformat(), "arms": dict(st.arms),
            **rsr.freeze_identity(st), "today_et": "2027-11-08", "results": {"B": {"verdict": "KEEP"},
                                                                            "C": {"verdict": "KEEP"}},
            "recommended_arm": None}
    p = tmp_path / "rule_studies" / f"{st.study_id}_read.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(body))
    card = _s5_card(monkeypatch, tmp_path, 120)
    assert card["read_state"] == "frozen" and card["frozen_read"]["results"]["B"]["verdict"] == "KEEP"
    for key, bad in (("activation_multiple", 2.5), ("multiple_at_activation", False),
                     ("exit_profiles", {"A": {}, "B": {}, "C": {}})):
        prs.clear_cache()
        p.write_text(json.dumps(dict(body, **{key: bad})))
        card = _s5_card(monkeypatch, tmp_path, 120)
        assert card["read_state"] == "frozen_unreadable" and key in card["read_state_detail"]
