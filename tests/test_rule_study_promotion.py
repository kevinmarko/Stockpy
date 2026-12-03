"""Stage 3: paper-only auto-adoption of rule-study winners
(``execution/rule_study_promotion.py``, ``data/rule_study_promotion_store.py``,
``scripts/rule_study_promotion.py``).

The runtime-flags store, OUTPUT_DIR and the audit DB are all per-test temp
locations (root conftest fixtures); frozen reads are fake files written here.

The module's fresh settings view is a new ``Settings()`` (the ``.env`` /
default baseline) plus the store on disk. Here that baseline is the fixture's
control values (``_BASELINE``, through the ``_baseline_settings`` seam), so
``set_env`` changes "the .env" and the process's singleton together, while a
bare ``monkeypatch.setattr(settings, ...)`` models a STALE singleton (a value
this process loaded that no fresh process would see).
"""
from __future__ import annotations

import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

import runtime_flags
import runtime_flags_writer as rfw
from execution import rule_study_promotion as rsp
from execution.rule_studies import (
    PAPER_REGIME_FLOOR_KEY,
    PAPER_REGIME_VETO_KEY,
    get_study,
    paper_regime_floor,
    pause_reason,
)
from settings import settings

S2 = "s2_atr_stop"
S3 = "s3_entry_rules"

DAILY = "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY"
SECTOR = "PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR"
RUNUP = "PAPER_PIPELINE_MAX_RUNUP_20D"
ATR = "PAPER_PIPELINE_ATR_STOP_MULTIPLE"
FLOOR = PAPER_REGIME_FLOOR_KEY
SKIP = "PAPER_PIPELINE_SKIP_REGIME_GATES"
VETO = PAPER_REGIME_VETO_KEY
FLAT = "PAPER_PIPELINE_FLAT_PROBE_SIZING"
PROBE = "PAPER_PIPELINE_PROBE_WEIGHT"
PFLOOR = "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY"
TRAIL = "PAPER_PIPELINE_TRAILING_STOP_ENABLED"
TSTOP = "PAPER_PIPELINE_TIME_STOP_SESSIONS"
HMM_FLOOR = "HMM_BEAR_MIN_SIZE_MULTIPLIER"

#: The real seam, read before any fixture patches it.
_REAL_BASELINE = rsp._baseline_settings
#: The fixture's ".env" baseline (a settings copy), see the module docstring.
_BASELINE: dict = {}


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def live_control(monkeypatch, tmp_path):
    """Live settings = both studies' control arms; temp OUTPUT_DIR; alerts captured."""
    out = tmp_path / "output"
    (out / "rule_studies").mkdir(parents=True)
    monkeypatch.setattr(settings, "OUTPUT_DIR", out)
    for k, v in {
        ATR: 2.5, DAILY: 0, SECTOR: 0, RUNUP: 0.0, FLOOR: 0.25, SKIP: True, VETO: False,
        "HMM_REGIME_GATE_MODE": "size_down", "ENTRY_DECISION_LOG_ENABLED": True,
        "RULE_STUDY_AUTO_ADOPT_ENABLED": True, "RUNTIME_FLAGS_REFRESH_ENABLED": True,
        "MACRO_REGIME_GATE_ENABLED": False,  # S3 baseline: the macro gate as deployed (off)
    }.items():
        monkeypatch.setattr(settings, k, v)
    _BASELINE["obj"] = settings.model_copy()
    monkeypatch.setattr(rsp, "_baseline_settings", lambda s: _BASELINE["obj"].model_copy())
    monkeypatch.setattr(rfw, "_is_env_pinned", lambda key: False)
    alerts = []
    import alerting

    monkeypatch.setattr(alerting, "notify", lambda title, message, priority="default": alerts.append((title, message, priority)) or True)
    yield alerts
    _BASELINE.clear()


def set_env(monkeypatch, key, value) -> None:
    """Change "the .env" value of ``key``: the fresh baseline AND this process."""
    monkeypatch.setattr(settings, key, value)
    _BASELINE["obj"] = _BASELINE["obj"].model_copy(update={key: value})


def other_process_store(**changes) -> None:
    """Another process edits the runtime-flags store file (this process's
    settings are NOT re-applied, as in production). A value of ``None``
    deletes the key."""
    p = runtime_flags.store_path()
    raw = json.loads(p.read_text()) if p.exists() else {"version": runtime_flags.SCHEMA_VERSION, "flags": {}}
    for k, v in changes.items():
        if v is None:
            raw["flags"].pop(k, None)
        else:
            raw["flags"][k] = {"value": v, "updated_by": "another-process", "updated_at": "2026-11-24T00:00:00Z"}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(raw))


def sessions_ago(n: int, today: date | None = None) -> date:
    """The date ``n`` ET sessions before ``today`` (the module's counting)."""
    from execution.rule_study_read import session_days

    today = today or rsp._today_et()
    d = today
    while len(session_days(d + timedelta(days=1), today + timedelta(days=1))) < n:
        d -= timedelta(days=1)
    return d


@pytest.fixture
def alerts(live_control):
    return live_control


def _rd(name: str) -> Path:
    return Path(settings.OUTPUT_DIR) / "rule_studies" / name


def _identity(study_id: str, sleeve: bool = False) -> dict:
    """What a real report embeds, so promotion's stale-read check
    (``rule_study_read._frozen_is_stale``) accepts the fixture: the registry
    study's ``start_date``, ``arms`` (shadow read only) and ``freeze_identity``."""
    from execution import rule_study_read as rr

    st = get_study(study_id)
    if st is None:
        return {}
    out = {"start_date": st.start_date.isoformat(), **rr.freeze_identity(st)}
    if not sleeve:
        out["arms"] = dict(st.arms)
    return out


def freeze(study_id: str, arm: str | None, verdicts: dict | None = None, **extra) -> Path:
    body = {
        **_identity(study_id),
        "study_id": study_id,
        "recommended_arm": arm,
        "results": {a: {"verdict": v} for a, v in (verdicts or ({arm: "ADOPT"} if arm else {})).items()},
        "today_et": rsp._today_et().isoformat(),
        **extra,
    }
    p = _rd(f"{study_id}_read.json")
    p.write_text(json.dumps(body))
    return p


def freeze_s2(arm, verdicts=None, **extra) -> Path:
    """S2's frozen read AND S3's (nothing to adopt): any ATR change would
    otherwise pause the still-collecting S3 and be deferred."""
    freeze(S3, None, {"B": "KEEP"})
    return freeze(S2, arm, verdicts, **extra)


def freeze_sleeve(study_id: str, arm: str, contradicts, status: str = "frozen", **entry) -> Path:
    p = _rd(f"{study_id}_sleeve_read.json")
    p.write_text(json.dumps({**_identity(study_id, sleeve=True), "study_id": study_id, "status": status,
                             "arms": {arm: {"sleeve_contradicts": contradicts, **entry}}}))
    return p


def seed_applied(st, **kw) -> int:
    """An applied row the way production makes one: claim the slot, finish it."""
    pid = st.claim_slot(token="seed", **kw)
    assert pid is not None and st.finish_applied(pid, token="seed")
    return pid


def _row_kw(study_id="x", key=ATR, **over) -> dict:
    kw = dict(study_id=study_id, arm="B", key=key, value_before="2.5", override_before=None,
              value_after="2.0", read_path="p", read_sha256=None, sleeve_read_sha256=None, actor="t")
    kw.update(over)
    return kw


def run(study_id: str, **kw) -> rsp.PromotionResult:
    return rsp.run_study(get_study(study_id), **kw)


def store_flags() -> dict:
    flags, err = runtime_flags.load_store()
    assert err is None
    return flags


def rows() -> list:
    return rsp.status_rows()


# ---------------------------------------------------------------------------
# Allowlist
# ---------------------------------------------------------------------------


class TestAllowlist:
    def test_exact_keys(self):
        assert rsp.ALLOWED_KEYS == frozenset({DAILY, SECTOR, RUNUP, ATR, FLOOR, VETO, FLAT, TRAIL, TSTOP})
        assert SKIP not in rsp.ALLOWED_KEYS  # re-enabling the gates is not what arm F measured

    def test_none_is_secret_bootstrap_or_real_money(self):
        from settings import Settings
        from settings_keysets import BOOTSTRAP_KEYS
        from shared import env_io

        real_money = ("PAPER_TRADING", "ADVISORY_ONLY", "ROBINHOOD_", "DAEMON_AGENTIC_QUEUE_MODE",
                      "NOTIONAL", "BROKER_BACKEND")
        for key in rsp.ALLOWED_KEYS:
            assert key in Settings.model_fields, key
            assert key not in env_io.SECRET_KEYS, key
            assert key not in BOOTSTRAP_KEYS, key
            assert key.startswith("PAPER_PIPELINE_"), key
            assert not any(tok in key for tok in real_money if tok != "PAPER_TRADING"), key
            assert key != "PAPER_TRADING" and key != "ADVISORY_ONLY"

    def test_registry_key_outside_allowlist_is_refused(self):
        st = dataclasses.replace(get_study(S2), control_setting="PAPER_TRADING", arms={"A": 2.5, "B": 2.0, "C": 3.5})
        change, why = rsp.derive_change(st, "B")
        assert change is None and "registry_arm_not_single_change" in why

    def test_verdict_constants_pinned_to_the_read_module(self):
        from execution import rule_study_read as r

        assert rsp.VERDICT_ADOPT == r.VERDICT_ADOPT
        assert rsp.SLEEVE_STATUS_FROZEN == r.SLEEVE_STATUS_FROZEN
        assert rsp.SLEEVE_NOT_RUN_SIZING_ONLY == r.SLEEVE_NOT_RUN_SIZING_ONLY


# ---------------------------------------------------------------------------
# Derivation of the one change
# ---------------------------------------------------------------------------


class TestDerive:
    @pytest.mark.parametrize("arm,key,value", [("B", ATR, 2.0), ("C", ATR, 3.5)])
    def test_s2_exit_arms(self, arm, key, value):
        ch, why = rsp.derive_change(get_study(S2), arm)
        assert why is None and (ch.key, ch.value, ch.control_value) == (key, value, 2.5)

    @pytest.mark.parametrize("arm,key,value,control", [
        ("B", SECTOR, 2, 0),
        ("C", RUNUP, 0.10, 0.0),
        ("D", FLOOR, 0.50, 0.25),
        ("E", FLOOR, 1.00, 0.25),
        ("F", VETO, True, False),
        ("G", DAILY, 3, 0),
    ])
    def test_s3_entry_arms(self, arm, key, value, control):
        ch, why = rsp.derive_change(get_study(S3), arm)
        assert why is None
        assert ch.key == key and ch.value == value and ch.control_value == control
        assert type(ch.value) is type(value)

    def test_control_arm_refused(self):
        assert rsp.derive_change(get_study(S3), "A")[0] is None
        assert rsp.derive_change(get_study(S2), "A")[0] is None

    def test_two_differing_keys_refused(self):
        st = get_study(S3)
        profiles = dict(st.entry_profiles)
        profiles["B"] = dataclasses.replace(profiles["B"], max_runup_20d=0.10)  # sector cap 2 AND run-up on
        two = dataclasses.replace(st, entry_profiles=profiles)
        change, why = rsp.derive_change(two, "B")
        assert change is None and why.startswith("registry_arm_not_single_change")
        # Reads frozen for `two` itself (its entry_profiles), else promotion
        # would skip them as stale before judging the arm.
        from execution import rule_study_read as rr

        profiles_id = rr.freeze_identity(two)["entry_profiles"]
        freeze(S3, "B", entry_profiles=profiles_id)
        sp = freeze_sleeve(S3, "B", False)
        sp.write_text(json.dumps({**json.loads(sp.read_text()), "entry_profiles": profiles_id}))
        res = rsp.run_study(two)
        assert res.status == "refused" and "registry_arm_not_single_change" in res.reason
        assert not res.wrote and store_flags() == {}

    def test_unknown_arm_refused(self):
        assert rsp.derive_change(get_study(S3), "Z")[0] is None


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------


class TestApply:
    def test_s2_adopt_writes_exactly_one_key(self, alerts):
        freeze_s2("B", {"B": "ADOPT", "C": "KEEP"})
        res = run(S2)
        assert res.status == "applied" and res.wrote and res.key == ATR and res.value_after == 2.0
        assert store_flags() == {ATR: 2.0}
        assert settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == 2.0
        (row,) = rows()
        assert row["status"] == "applied" and row["key"] == ATR and row["arm"] == "B"
        assert json.loads(row["value_before"]) == 2.5 and json.loads(row["value_after"]) == 2.0
        assert row["override_before"] is None
        assert len(row["read_sha256"]) == 64 and row["sleeve_read_sha256"] is None
        assert row["actor"] == f"rule_study_promotion:{S2}:B"
        assert len(alerts) == 1 and "adopted" in alerts[0][0] and f"--rollback {row['id']}" in alerts[0][1]
        assert "docs/experiments/README.md's adoption ledger" in alerts[0][1]
        assert "next wake" in alerts[0][1] and "next wake" in row["reason"]
        assert "sleeve" not in row["reason"]  # an exit study has no sleeve check

    @pytest.mark.parametrize("arm,key,value", [
        ("B", SECTOR, 2), ("C", RUNUP, 0.10), ("D", FLOOR, 0.50),
        ("E", FLOOR, 1.00), ("F", VETO, True), ("G", DAILY, 3),
    ])
    def test_s3_every_arm_applies_its_one_key(self, arm, key, value):
        freeze(S3, arm)
        freeze_sleeve(S3, arm, False)
        res = run(S3)
        assert res.status == "applied", res.reason
        assert store_flags() == {key: value}
        assert rsp._live_value(key, settings) == value
        (row,) = rows()
        assert len(row["sleeve_read_sha256"]) == 64
        if key == FLOOR:
            assert paper_regime_floor(settings) == value

    def test_arm_h_is_report_only(self, alerts):
        # H (the earnings blackout) varies a key auto-adoption never writes:
        # an ADOPT on it is reported every run, nothing is written or recorded.
        assert "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS" not in rsp.ALLOWED_KEYS
        ch, why = rsp.derive_change(get_study(S3), "H")
        assert ch is None and why.startswith(rsp.MANUAL_ADOPTION_REASON)
        assert "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS" in why and "operator" in why
        freeze(S3, "H")
        freeze_sleeve(S3, "H", False)
        for _ in range(2):
            res = run(S3)
            assert res.status == rsp.S_MANUAL and res.reason.startswith(rsp.MANUAL_ADOPTION_REASON)
            assert not res.wrote
        assert store_flags() == {} and rows() == [] and alerts == []
        assert rsp._live_value("PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", settings) == 0

    def test_acts_on_recommended_arm_only(self):
        # Another arm is ADOPT too, but the pre-registered recommendation is D.
        freeze(S3, "D", {"B": "ADOPT", "D": "ADOPT"})
        freeze_sleeve(S3, "D", None, contradicts_reason="not_run_sizing_only", not_run="not_run_sizing_only")
        assert run(S3).arm == "D"
        assert store_flags() == {FLOOR: 0.50}

    def test_recommended_arm_must_itself_be_adopt(self):
        freeze(S3, "D", {"B": "ADOPT", "D": "KEEP"})
        freeze_sleeve(S3, "D", False)
        res = run(S3)
        assert res.status == "skipped" and "not_adopt" in res.reason
        assert store_flags() == {} and rows() == []

    @pytest.mark.parametrize("case", ["missing", "keep", "no_recommended", "unparseable", "wrong_study",
                                      "pending", "frozen_error", "not_object"])
    def test_non_actionable_reads_do_nothing(self, case, alerts):
        p = _rd(f"{S2}_read.json")
        if case == "keep":
            freeze_s2("B", {"B": "KEEP"})
        elif case == "no_recommended":
            freeze_s2(None, {"B": "KEEP"})
        elif case == "unparseable":
            p.write_text("{not json")
        elif case == "wrong_study":
            p.write_text(json.dumps({"study_id": S3, "recommended_arm": "B", "results": {"B": {"verdict": "ADOPT"}}}))
        elif case == "pending":
            freeze_s2("B", read_pending="agreement unavailable")
        elif case == "frozen_error":
            freeze_s2("B", frozen_read_error="x")
        elif case == "not_object":
            p.write_text("[1, 2]")
        res = run(S2)
        assert res.status == "skipped" and not res.wrote
        assert store_flags() == {} and rows() == [] and alerts == []

    def test_live_changed_refuses_with_alert(self, monkeypatch, alerts):
        monkeypatch.setattr(settings, ATR, 3.0)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "refused" and res.reason.startswith("live_changed")
        assert store_flags() == {}
        (row,) = rows()
        assert row["status"] == "refused"
        assert len(alerts) == 1 and "refused" in alerts[0][0]
        run(S2)  # same refusal again: row updated in place, no second alert
        assert len(rows()) == 1 and len(alerts) == 1

    @pytest.mark.parametrize("live_off", [0, None])
    def test_cap_live_zero_and_none_both_match_an_off_control(self, monkeypatch, live_off):
        # Control A's daily cap is "off"; a live 0 or None both match it (and arm G applies).
        set_env(monkeypatch, DAILY, live_off)
        freeze(S3, "G")
        freeze_sleeve(S3, "G", False)
        res = run(S3)
        assert res.status == "applied", res.reason
        assert res.value_before == 0 and store_flags() == {DAILY: 3}

    def test_idempotent_rerun(self, alerts):
        freeze_s2("C")
        assert run(S2).status == "applied"
        again = run(S2)
        assert again.status == "skipped" and again.reason.startswith("already_promoted")
        assert len(rows()) == 1 and len(alerts) == 1 and store_flags() == {ATR: 3.5}

    def test_env_pinned_refuses(self, monkeypatch, alerts):
        monkeypatch.setattr(rfw, "_is_env_pinned", lambda key: True)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "refused" and res.reason.startswith("env_pinned")
        assert store_flags() == {} and len(alerts) == 1

    def test_write_failure_recorded_and_alerted(self, monkeypatch, alerts):
        monkeypatch.setattr(rfw, "write_override", lambda *a, **k: rfw.WriteResult(
            key=ATR, ok=False, reason="boom", persisted=False, applies=rfw.APPLIES_REFUSED))
        freeze_s2("B")
        res = run(S2)
        assert res.status == "failed" and "write_failed: boom" in res.reason and not res.wrote
        (row,) = rows()
        assert row["status"] == "failed"
        assert len(alerts) == 1 and "FAILED" in alerts[0][0]

    def test_unpersisted_write_is_a_failure(self, monkeypatch):
        monkeypatch.setattr(rfw, "write_override", lambda *a, **k: rfw.WriteResult(
            key=ATR, ok=True, persisted=False, applies=rfw.APPLIES_IMMEDIATELY))
        freeze_s2("B")
        assert run(S2).status == "failed"

    def test_corrupt_flags_store_fails_closed(self, alerts):
        runtime_flags.store_path().parent.mkdir(parents=True, exist_ok=True)
        runtime_flags.store_path().write_text("{garbage")
        freeze_s2("B")
        res = run(S2)
        assert res.status == "failed" and "unreadable" in res.reason and not res.wrote
        assert settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == 2.5

    def test_failed_run_is_retried_and_can_then_apply(self, monkeypatch):
        real = rfw.write_override
        monkeypatch.setattr(rfw, "write_override", lambda *a, **k: rfw.WriteResult(
            key=ATR, ok=False, reason="boom", persisted=False))
        freeze_s2("B")
        assert run(S2).status == "failed"
        monkeypatch.setattr(rfw, "write_override", real)
        assert run(S2).status == "applied"
        assert len(rows()) == 1 and rows()[0]["status"] == "applied"

    def test_alert_failure_never_propagates(self, monkeypatch):
        import alerting

        def boom(*a, **k):
            raise RuntimeError("ntfy down")

        monkeypatch.setattr(alerting, "notify", boom)
        freeze_s2("B")
        assert run(S2).status == "applied"

    def test_never_raises(self, monkeypatch):
        monkeypatch.setattr(rsp, "_decide", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        res = run(S2)
        assert res.status == "failed" and res.reason.startswith("unexpected")
        assert rsp.run_all()[0].status == "failed"

    def test_override_before_recorded_when_store_had_one(self):
        rfw.write_override(SECTOR, 0, actor="test")  # an override equal to control
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        assert run(S3).status == "applied"
        (row,) = rows()
        assert json.loads(row["override_before"]) == 0 and json.loads(row["value_before"]) == 0


# ---------------------------------------------------------------------------
# Sleeve gate (entry studies)
# ---------------------------------------------------------------------------


class TestSleeve:
    def test_contradicts_true_vetoes(self, alerts):
        freeze(S3, "D")
        freeze_sleeve(S3, "D", True)
        res = run(S3)
        assert res.status == "refused" and "sleeve_contradicts" in res.reason
        assert store_flags() == {} and len(alerts) == 1

    def test_false_does_not_veto(self):
        freeze(S3, "D")
        freeze_sleeve(S3, "D", False)
        assert run(S3).status == "applied"

    def test_none_blocks(self):
        # F2: "could not decide" is not "agreed" (it used to apply).
        freeze(S3, "D")
        freeze_sleeve(S3, "D", None)
        res = run(S3)
        assert res.status == "refused" and res.reason.startswith("sleeve_undecided:")
        assert store_flags() == {}

    def test_no_sleeve_file_waits_and_retries(self):
        freeze(S3, "D")
        res = run(S3)
        assert res.status == "waiting_sleeve_read" and not res.wrote and store_flags() == {}
        freeze_sleeve(S3, "D", False)
        assert run(S3).status == "applied"
        assert len(rows()) == 1

    @pytest.mark.parametrize("bad", ["pending", "progress"])
    def test_unfrozen_sleeve_status_waits(self, bad):
        freeze(S3, "D")
        freeze_sleeve(S3, "D", False, status=bad)
        assert run(S3).status == "waiting_sleeve_read"

    def test_sleeve_without_the_arm_or_for_other_study_waits(self):
        freeze(S3, "D")
        freeze_sleeve(S3, "B", False)  # entry for a different arm only
        assert run(S3).status == "waiting_sleeve_read"
        _rd(f"{S3}_sleeve_read.json").write_text(json.dumps(
            {"study_id": S2, "status": "frozen", "arms": {"D": {"sleeve_contradicts": False}}}))
        assert run(S3).status == "waiting_sleeve_read"
        _rd(f"{S3}_sleeve_read.json").write_text("{bad")
        assert run(S3).status == "waiting_sleeve_read"

    def test_alert_once_after_five_waiting_runs(self, alerts):
        freeze(S3, "D")
        for i in range(1, 5):
            assert run(S3).attempts == i
        assert alerts == []
        run(S3)
        assert len(alerts) == 1 and "waiting" in alerts[0][0]
        run(S3)
        run(S3)
        assert len(alerts) == 1 and len(rows()) == 1

    def test_exit_study_needs_no_sleeve(self):
        freeze_s2("B")
        assert run(S2).status == "applied"


# ---------------------------------------------------------------------------
# Cross-study guard
# ---------------------------------------------------------------------------


class TestCrossStudy:
    def test_s2_deferred_while_s3_collecting_then_applies_after_s3_freezes(self, alerts):
        assert pause_reason(get_study(S3), settings) is None
        freeze(S2, "C")  # ATR is S3's control setting (its arms share the 2.5 stop)
        res = run(S2)
        assert res.status == "deferred" and res.reason.startswith(f"other_study_unsettled:{S3} (its read is not frozen")
        assert store_flags() == {} and settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == 2.5
        assert len(alerts) == 1 and "deferred" in alerts[0][0] and "wrote nothing" in alerts[0][1]
        assert run(S2).status == "deferred" and len(rows()) == 1
        assert len(alerts) == 1  # one alert, when it first became deferred
        freeze(S3, None, {"B": "KEEP"})  # S3 freezes its read (nothing to adopt)
        res = run(S2)
        assert res.status == "applied" and store_flags() == {ATR: 3.5}
        assert len(rows()) == 1 and rows()[0]["status"] == "applied"

    def test_deferred_even_while_the_other_study_is_paused(self, monkeypatch):
        # A temporary pause of S3 (here its decision log is off) must not let
        # S2 move S3's control setting and strand it.
        monkeypatch.setattr(settings, "ENTRY_DECISION_LOG_ENABLED", False)
        assert pause_reason(get_study(S3), settings) is not None
        freeze(S2, "C")
        res = run(S2)
        assert res.status == "deferred" and S3 in res.reason and store_flags() == {}

    @pytest.mark.parametrize("bad", ["pending", "unparseable"])
    def test_an_unusable_other_read_counts_as_not_frozen(self, bad):
        freeze(S2, "C")
        if bad == "pending":
            freeze(S3, "B", read_pending="agreement unavailable")
        else:
            _rd(f"{S3}_read.json").write_text("{x")
        assert run(S2).status == "deferred"

    def test_deferred_while_the_other_studys_own_promotion_is_pending(self, alerts):
        freeze(S2, "C")
        freeze(S3, "B")  # S3's read is frozen and ADOPT, but its sleeve read is not
        res = run(S2)
        assert res.status == "deferred" and "its own promotion is pending: wait" in res.reason
        freeze_sleeve(S3, "B", False)
        res = run(S2)  # S3 would now apply, and has not yet: still pending
        assert res.status == "deferred" and "pending: apply" in res.reason
        assert run(S3).status == "applied"  # S3's sector key is not one of S2's control settings
        res = run(S2)
        assert res.status == "applied" and store_flags() == {SECTOR: 2, ATR: 3.5}
        adopted = [a for a in alerts if "adopted" in a[0] and S2 in a[0]]
        assert len(adopted) == 1
        assert f"Combined with {S3}:B ({SECTOR}) — the combination was not measured" in adopted[0][1]

    @pytest.mark.parametrize("other", ["keep", "contradicted", "rolled_back"])
    def test_a_settled_other_study_does_not_defer(self, other):
        freeze(S2, "C")
        if other == "keep":
            freeze(S3, None, {"B": "KEEP"})
        elif other == "contradicted":
            freeze(S3, "B")
            freeze_sleeve(S3, "B", True)  # S3's own decision: refused
        else:
            freeze(S3, "B")
            freeze_sleeve(S3, "B", False)
            assert rsp.rollback(run(S3).promotion_id).status == "rolled_back"
        assert run(S2).status == "applied"

    def test_s3_change_does_not_defer_on_s2(self):
        # S3's keys are not S2's control setting: S2 still collecting is no obstacle.
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        assert run(S3).status == "applied"

    def test_control_keys(self):
        # S5's two adoption keys are every kind's control keys (D2 S5 PR 3):
        # an S5 adoption defers while any other study is unsettled.
        assert rsp.control_keys(get_study(S2)) == {ATR, TRAIL, TSTOP}
        assert rsp.control_keys(get_study(S3)) == {
            ATR, DAILY, SECTOR, RUNUP, FLOOR, VETO, SKIP, "HMM_REGIME_GATE_MODE",
            FLAT,  # S6's adoption key defers while S3 is unsettled (D2 S6 PR 2)
            TRAIL, TSTOP,
            "PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS",  # arm H (amendment 8): live must keep it off
            "HMM_RISK_OFF_BLOCK_THRESHOLD", "MACRO_REGIME_GATE_ENABLED", "MAX_POSITION_WEIGHT"}

    def test_every_baseline_setting_is_a_control_key(self):
        for st in rsp.RULE_STUDIES:
            assert set(st.baseline_settings) <= rsp.control_keys(st), st.study_id

    def test_a_change_to_a_baseline_setting_defers_while_s3_is_unsettled(self):
        # No study can write MAX_POSITION_WEIGHT today; the guard still covers
        # a future adoption that would move one of S3's registered baselines.
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        why = rsp._cross_study_block(get_study(S2), rsp.Change("MAX_POSITION_WEIGHT", 0.5, 1.0),
                                     RuleStudyPromotionStore(), settings)
        assert why is not None and why.startswith(S3)

    def test_no_two_studies_defer_on_each_other(self):
        # Mutual deferral would strand both: study X changes a key Y reads AND
        # Y changes a key X reads. Changeable keys come from the registry.
        def changeable(st):
            return {c.key for a in st.treatment_arms if (c := rsp.derive_change(st, a)[0]) is not None}

        studies = rsp.RULE_STUDIES
        for i, x in enumerate(studies):
            for y in studies[i + 1:]:
                x_blocks_on_y = changeable(x) & rsp.control_keys(y)
                y_blocks_on_x = changeable(y) & rsp.control_keys(x)
                assert not (x_blocks_on_y and y_blocks_on_x), (x.study_id, y.study_id, x_blocks_on_y, y_blocks_on_x)

    def test_deferred_while_the_other_studys_apply_is_in_flight(self):
        # S3 holds a young ``applying`` row (a run mid-apply): S3 is not
        # settled, so S2's ATR change (one of S3's control keys) must wait.
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        freeze(S2, "C")
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        assert RuleStudyPromotionStore().claim_slot(
            token="s3run", **_row_kw(S3, key=SECTOR, value_before="0", value_after="2")) is not None
        res = run(S2)
        assert res.status == "deferred" and "its own promotion is pending: busy" in res.reason
        assert store_flags() == {}


# ---------------------------------------------------------------------------
# Entry-study baseline (the rest of arm A must still hold)
# ---------------------------------------------------------------------------


class TestEntryBaseline:
    @pytest.mark.parametrize("key,value,detail", [
        (RUNUP, 0.10, RUNUP),
        ("ENTRY_DECISION_LOG_ENABLED", False, "entry_decision_log_off"),
        ("HMM_REGIME_GATE_MODE", "block", "HMM_REGIME_GATE_MODE"),
        (VETO, True, VETO),
        (SKIP, False, SKIP),
    ])
    def test_a_changed_baseline_refuses_with_one_alert(self, monkeypatch, alerts, key, value, detail):
        monkeypatch.setattr(settings, key, value)
        freeze(S3, "B")  # arm B changes the sector cap only
        freeze_sleeve(S3, "B", False)
        res = run(S3)
        assert res.status == "refused" and res.reason.startswith("baseline_changed:") and detail in res.reason
        assert store_flags() == {} and len(alerts) == 1 and "refused" in alerts[0][0]
        run(S3)
        assert len(alerts) == 1 and len(rows()) == 1

    def test_an_adopted_exit_rule_does_not_block_s3(self, monkeypatch):
        # S2 adopted ATR 2.0 first: S3's own exit-rule mismatch is not a baseline change.
        monkeypatch.setattr(settings, ATR, 2.0)
        assert pause_reason(get_study(S3), settings) is not None
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        assert run(S3).status == "applied" and store_flags() == {SECTOR: 2}

    def test_exit_studies_have_no_entry_baseline(self, monkeypatch):
        monkeypatch.setattr(settings, RUNUP, 0.10)
        freeze_s2("B")
        assert run(S2).status == "applied"


# ---------------------------------------------------------------------------
# Concurrency, the stale "before" value and crash recovery
# ---------------------------------------------------------------------------


class _Died(BaseException):
    """The process dying mid-run (escapes every ``except Exception``)."""


class TestConcurrencyAndRecovery:
    def _stale_view(self, monkeypatch):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        monkeypatch.setattr(RuleStudyPromotionStore, "terminal_row", lambda self, sid: None)
        monkeypatch.setattr(RuleStudyPromotionStore, "applying_row", lambda self, sid: None)

    def test_an_overlapping_run_with_stale_settings_cannot_write(self, monkeypatch, alerts):
        freeze_s2("B")
        first = run(S2)
        assert first.status == "applied" and store_flags() == {ATR: 2.0}
        # A second run that loaded its settings before the first wrote, and
        # decided before the first's audit row existed.
        monkeypatch.setattr(settings, ATR, 2.5)
        with monkeypatch.context() as m:
            self._stale_view(m)
            second = run(S2)
        assert second.status == "skipped" and second.reason.startswith("slot_taken") and not second.wrote
        assert store_flags() == {ATR: 2.0}
        (row,) = rows()
        assert row["status"] == "applied" and row["override_before"] is None
        assert json.loads(row["value_before"]) == 2.5
        assert rsp.rollback(row["id"]).status == "rolled_back" and store_flags() == {}

    def test_an_outside_store_change_after_startup_is_refused(self, monkeypatch, alerts):
        # The operator stored ATR 3.0 after this process loaded ATR 2.5.
        rfw.write_override(ATR, 3.0, actor="operator")
        monkeypatch.setattr(settings, ATR, 2.5)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "refused" and res.reason.startswith("live_changed") and not res.wrote
        assert store_flags() == {ATR: 3.0}
        (row,) = rows()
        assert row["status"] == "refused"
        assert len(alerts) == 1 and "refused" in alerts[0][0]
        assert "changed outside this promotion" in alerts[0][1] and "Nothing was changed" not in alerts[0][1]
        # The slot was given back: once the store is back at the control, it applies.
        rfw.write_override(ATR, 2.5, actor="operator")
        assert run(S2).status == "applied" and store_flags() == {ATR: 2.0}
        assert json.loads(rows()[0]["override_before"]) == 2.5

    def test_a_store_change_during_the_run_is_refused(self, monkeypatch):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        real = RuleStudyPromotionStore.claim_slot

        def claim_then_race(self, **kw):
            pid = real(self, **kw)
            rfw.write_override(ATR, 2.5, actor="another-writer")  # lands between the two reads
            return pid

        monkeypatch.setattr(RuleStudyPromotionStore, "claim_slot", claim_then_race)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "refused" and "changed during this run" in res.reason
        assert store_flags() == {ATR: 2.5} and rows()[0]["status"] == "refused"

    def test_audit_failure_after_the_write_undoes_it(self, monkeypatch, alerts):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        def boom(self, *a, **k):
            raise RuntimeError("db locked")

        real_finish = RuleStudyPromotionStore.finish_applied
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", boom)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "failed" and "the write was undone" in res.reason and not res.wrote
        assert store_flags() == {} and settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == 2.5
        (row,) = rows()
        assert row["status"] == "failed"
        assert len(alerts) == 1 and "FAILED" in alerts[0][0]
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", real_finish)
        assert run(S2).status == "applied" and len(rows()) == 1

    def test_audit_failure_after_the_write_restores_a_previous_override(self, monkeypatch):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        rfw.write_override(SECTOR, 0, actor="operator")
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", lambda self, *a, **k: False)
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        res = run(S3)
        assert res.status == "failed" and "the write was undone" in res.reason
        assert store_flags() == {SECTOR: 0}

    def test_a_failed_undo_is_reported_as_still_changed(self, monkeypatch, alerts):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", lambda self, *a, **k: False)
        monkeypatch.setattr(rfw, "delete_override", lambda *a, **k: rfw.WriteResult(
            key=ATR, ok=False, reason="disk full", persisted=False, applies=rfw.APPLIES_REFUSED))
        freeze_s2("B")
        res = run(S2)
        assert res.status == "failed" and res.wrote and "undoing the write FAILED" in res.reason
        assert store_flags() == {ATR: 2.0}
        assert alerts[-1][2] == "urgent" and "FAILED" in alerts[-1][0]

    def test_env_pinned_after_the_write_undoes_the_store_write(self, monkeypatch, alerts):
        real = rfw.write_override

        def pinned(key, value, **kw):
            real(key, value, **kw)  # persisted, but the shell export wins
            return rfw.WriteResult(key=key, ok=True, persisted=True, applies=rfw.APPLIES_ENV_PINNED)

        monkeypatch.setattr(rfw, "write_override", pinned)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "refused" and res.reason.startswith("env_pinned") and not res.wrote
        assert store_flags() == {} and rows()[0]["status"] == "refused"
        assert len(alerts) == 1 and "put back" in alerts[0][1]

    def test_a_crash_after_the_write_is_recovered_as_applied(self, monkeypatch, alerts):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        def die(self, *a, **k):
            raise _Died()

        real_finish = RuleStudyPromotionStore.finish_applied
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", die)
        freeze_s2("B")
        with pytest.raises(_Died):
            run(S2)
        assert store_flags() == {ATR: 2.0}
        (row,) = rows()
        assert row["status"] == "applying" and row["override_before"] is None
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", real_finish)
        # A run right after: the row may be a run in flight, left alone.
        busy = run(S2)
        assert busy.status == "skipped" and busy.reason.startswith("apply_in_flight")
        assert run(S2, dry_run=True).status == "skipped"
        monkeypatch.setattr(rsp, "RECOVERY_MIN_AGE_SECONDS", 0)
        assert run(S2, dry_run=True).status == "would_recover" and rows()[0]["status"] == "applying"
        res = run(S2)
        assert res.status == "applied" and res.reason.startswith("recovered_applied")
        (row,) = rows()
        assert row["status"] == "applied"
        assert any("adopted" in a[0] and "Recovered" in a[1] for a in alerts)
        assert run(S2).status == "skipped"  # done once
        assert rsp.rollback(row["id"]).status == "rolled_back" and store_flags() == {}

    def test_a_crash_before_the_write_is_retried(self, monkeypatch):
        real = rfw.write_override

        def die(*a, **k):
            raise _Died()

        monkeypatch.setattr(rfw, "write_override", die)
        freeze_s2("B")
        with pytest.raises(_Died):
            run(S2)
        assert store_flags() == {} and rows()[0]["status"] == "applying"
        monkeypatch.setattr(rfw, "write_override", real)
        monkeypatch.setattr(rsp, "RECOVERY_MIN_AGE_SECONDS", 0)
        res = run(S2)
        assert res.status == "applied" and res.wrote and store_flags() == {ATR: 2.0}
        (row,) = rows()
        assert row["status"] == "applied"

    def test_a_crash_then_an_outside_change_is_refused(self, monkeypatch, alerts):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        def die(self, *a, **k):
            raise _Died()

        real_finish = RuleStudyPromotionStore.finish_applied
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", die)
        freeze_s2("B")
        with pytest.raises(_Died):
            run(S2)
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", real_finish)
        rfw.write_override(ATR, 3.0, actor="operator")
        monkeypatch.setattr(rsp, "RECOVERY_MIN_AGE_SECONDS", 0)
        res = run(S2)
        assert res.status == "refused" and res.reason.startswith("interrupted_apply")
        assert store_flags() == {ATR: 3.0} and rows()[0]["status"] == "refused"
        body = alerts[-1][1]
        assert "may have written" in body and "wrote nothing" not in body and "Nothing was changed" not in body

    def test_claim_slot_is_exclusive(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        st = RuleStudyPromotionStore()
        kw = _row_kw()
        st.record_decision(study_id="x", status="deferred", reason="r")
        a = st.claim_slot(token="a", **kw)
        assert a is not None and st.claim_slot(token="b", **kw) is None
        assert st.finish_applied(a, token="b") is False  # only the claiming run may finish it
        assert st.finish_applied(a, token="a") is True
        assert st.claim_slot(token="c", **kw) is None  # applied holds the slot for good
        assert [r["status"] for r in st.list_rows()] == ["applied"]

    def test_an_old_table_gets_the_slot_index(self, tmp_path):
        from sqlalchemy import create_engine, text

        from data.rule_study_promotion_store import RuleStudyPromotionStore

        url = f"sqlite:///{tmp_path / 'old.db'}"
        eng = create_engine(url)
        with eng.begin() as c:  # the first release's table and index
            c.execute(text(
                "CREATE TABLE rule_study_promotions (id INTEGER PRIMARY KEY AUTOINCREMENT, study_id VARCHAR(64) "
                "NOT NULL, arm VARCHAR(8), key VARCHAR(96), value_before VARCHAR(64), override_before VARCHAR(64), "
                "value_after VARCHAR(64), read_path TEXT, read_sha256 VARCHAR(64), sleeve_read_sha256 VARCHAR(64), "
                "status VARCHAR(32) NOT NULL, reason TEXT, actor VARCHAR(160), attempts INTEGER NOT NULL, "
                "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"))
            c.execute(text("CREATE UNIQUE INDEX uq_rule_study_promotion_terminal ON rule_study_promotions "
                           "(study_id) WHERE status IN ('applied', 'rolled_back')"))
            # Wave 1's slot index (no 'expired') and an old open row.
            c.execute(text("CREATE UNIQUE INDEX uq_rule_study_promotion_slot ON rule_study_promotions "
                           "(study_id) WHERE status IN ('applying', 'applied', 'rolled_back')"))
            c.execute(text("INSERT INTO rule_study_promotions (study_id, status, reason, attempts, created_at, "
                           "updated_at) VALUES ('y', 'deferred', 'r', 3, '2026-11-01 00:00:00', "
                           "'2026-11-01 00:00:00')"))
        st = RuleStudyPromotionStore(db_url=url)
        assert st.claim_slot(token="a", **_row_kw()) is not None
        assert st.claim_slot(token="b", **_row_kw()) is None
        with eng.connect() as c:
            names = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type='index'"))}
            cols = {r[1] for r in c.execute(text("PRAGMA table_info(rule_study_promotions)"))}
        assert "uq_rule_study_promotion_slot_v2" in names
        assert "uq_rule_study_promotion_terminal" not in names and "uq_rule_study_promotion_slot" not in names
        assert {"status_since", "alerted_at", "alert_attempts"} <= cols
        # The old open row keeps working (the new columns start NULL) ...
        rec = st.record_decision(study_id="y", status="deferred", reason="r")
        assert rec["attempts"] == 4 and rec["status_since"] is not None and rec["alert_attempts"] == 0
        # ... and the new index covers 'expired'.
        assert st.mark_expired(study_id="y", reason="stale", arm="B", key=ATR, value_after="2.0",
                               read_path="p", read_sha256=None, sleeve_read_sha256=None, actor="t") is not None
        assert st.claim_slot(token="c", **_row_kw("y")) is None


# ---------------------------------------------------------------------------
# Contract: real frozen reads from execution/rule_study_read.py
# ---------------------------------------------------------------------------


class TestRealFrozenReads:
    """The reads are built and frozen by the real ``rule_study_read`` code on
    the fake ledgers ``tests/test_rule_study_report.py`` uses, so a renamed or
    reshaped field in a frozen read breaks this test, not production."""

    @pytest.fixture(autouse=True)
    def _today_is_the_entry_read_day(self, monkeypatch):
        # The fake ledgers' reads are dated 2026-12-30 (S2) and 2027-01-29
        # (S3, ENT_TODAY): "today" is the later one, both within 30 sessions.
        from tests import test_rule_study_report as R

        monkeypatch.setattr(rsp, "_today_et", lambda: R.ENT_TODAY)

    @pytest.fixture(autouse=True)
    def _registry_s3_is_the_reads_study(self, monkeypatch):
        # The fake S3 ledger is built without the re-base instant
        # (tests/test_rule_study_report.py: rebased_at=None), so its frozen
        # reads carry rebased_at=None. Register S3 the same way, or promotion
        # would rightly refuse those reads as frozen for another definition.
        import execution.rule_studies as rs

        monkeypatch.setattr(rs, "RULE_STUDIES", tuple(
            dataclasses.replace(s, rebased_at=None) if s.study_id == S3 else s for s in rs.RULE_STUDIES))

    def test_s3_then_s2_from_real_frozen_reads(self, alerts):
        from execution import rule_study_read as rr
        from tests import test_rule_study_report as R

        s3 = get_study(S3)
        shadow = rr.freeze_or_load_read(R.ENT, R._e_report(R._entry_legs()))
        assert shadow["frozen_read_path"] == str(rr.frozen_read_path(s3))
        assert shadow["recommended_arm"] == "B" and shadow["results"]["B"]["verdict"] == rr.VERDICT_ADOPT
        assert run(S3).status == "waiting_sleeve_read"  # no frozen sleeve read yet
        block = R._sleeve_read(R._sleeve_legs(R._winning_b()), shadow)
        sleeve = rr.freeze_or_load_sleeve_read(R.ENT, block)
        assert sleeve["status"] == rr.SLEEVE_STATUS_FROZEN and sleeve["frozen_read_path"] == str(rr.sleeve_read_path(s3))
        assert sleeve["arms"]["B"]["sleeve_contradicts"] is False
        res = run(S3)
        assert res.status == "applied", res.reason
        assert (res.arm, res.key, res.value_after) == ("B", SECTOR, 2) and store_flags() == {SECTOR: 2}
        assert "sleeve: agreed" in res.reason and "Sleeve: agreed" in alerts[-1][1]

        s2 = get_study(S2)
        legs = R._cohort(R.SMALL, 24)
        read = rr.freeze_or_load_read(R.SMALL, rr.build_report(R.SMALL, legs, R._real(legs), R.TODAY))
        assert read["frozen_read_path"] == str(rr.frozen_read_path(s2)) and read["recommended_arm"] == "B"
        res = run(S2)
        assert res.status == "applied", res.reason
        assert store_flags() == {SECTOR: 2, ATR: 2.0}
        assert f"Combined with {S3}:B ({SECTOR})" in alerts[-1][1]

    def test_a_real_contradicting_sleeve_read_vetoes(self, alerts):
        from execution import rule_study_read as rr
        from tests import test_rule_study_report as R

        shadow = rr.freeze_or_load_read(R.ENT, R._e_report(R._entry_legs()))
        # The sleeve book says B LOSES: the opposite sign of the shadow's edge.
        rr.freeze_or_load_sleeve_read(R.ENT, R._sleeve_read(R._sleeve_legs(R._winning_b(b_extra=-0.01)), shadow))
        res = run(S3)
        assert res.status == "refused" and "sleeve_contradicts" in res.reason and store_flags() == {}

    def test_a_real_read_before_its_read_point_freezes_nothing(self):
        from execution import rule_study_read as rr
        from tests import test_rule_study_report as R

        legs = R._cohort(R.SMALL, 10)  # short of the planned entries
        rr.freeze_or_load_read(R.SMALL, rr.build_report(R.SMALL, legs, R._real(legs), R.TODAY))
        assert run(S2).reason == "no_frozen_read"


# ---------------------------------------------------------------------------
# Kill flag and dry run
# ---------------------------------------------------------------------------


class TestKillFlagAndDryRun:
    def test_flag_off_decides_but_writes_nothing(self, monkeypatch, alerts):
        monkeypatch.setattr(settings, "RULE_STUDY_AUTO_ADOPT_ENABLED", False)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "disabled" and "apply" in res.reason and not res.wrote
        assert store_flags() == {} and rows() == [] and alerts == []
        assert res.key == ATR and res.value_after == 2.0

    def test_flag_off_reports_a_refusal_too(self, monkeypatch):
        monkeypatch.setattr(settings, "RULE_STUDY_AUTO_ADOPT_ENABLED", False)
        monkeypatch.setattr(settings, ATR, 3.0)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "disabled" and "live_changed" in res.reason and rows() == []

    def test_dry_run_writes_nothing(self, alerts):
        freeze_s2("B")
        res = run(S2, dry_run=True)
        assert res.status == "would_apply" and res.dry_run and not res.wrote
        assert store_flags() == {} and rows() == [] and alerts == []

    def test_dry_run_on_empty_state_says_no_frozen_read(self):
        out = rsp.run_all(dry_run=True)
        assert {r.study_id for r in out} == {S2, S3}
        assert all(r.status == "skipped" and r.reason == "no_frozen_read" for r in out)

    def test_run_all_skips_a_study_of_an_unsupported_kind(self, monkeypatch):
        odd = dataclasses.replace(get_study(S2), study_id="s9_odd", kind="deferred_entry")
        monkeypatch.setattr(rsp, "active_studies", lambda: (get_study(S2), odd))
        out = rsp.run_all(dry_run=True)
        assert [r.study_id for r in out] == [S2]

    def test_dry_run_reports_wait_and_defer(self):
        freeze(S3, "D")
        assert run(S3, dry_run=True).status == "waiting_sleeve_read"
        assert rows() == []


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------


class TestRollback:
    def test_rollback_deletes_override_when_there_was_none(self, alerts):
        freeze_s2("B")
        pid = run(S2).promotion_id
        assert store_flags() == {ATR: 2.0}
        res = rsp.rollback(pid)
        assert res.status == "rolled_back" and res.wrote
        assert store_flags() == {}
        assert rows()[0]["status"] == "rolled_back"
        assert len(alerts) == 2 and "rolled back" in alerts[1][0]

    def test_rollback_restores_previous_override(self):
        rfw.write_override(SECTOR, 0, actor="test")
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        pid = run(S3).promotion_id
        assert store_flags() == {SECTOR: 2}
        res = rsp.rollback(pid)
        assert res.status == "rolled_back"
        assert store_flags() == {SECTOR: 0} and settings.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR == 0

    def test_rollback_refused_after_outside_change(self, alerts):
        freeze_s2("B")
        pid = run(S2).promotion_id
        rfw.write_override(ATR, 3.1, actor="operator")  # someone else moved it
        res = rsp.rollback(pid)
        assert res.status == "refused" and "live_changed_since_apply" in res.reason and not res.wrote
        assert store_flags() == {ATR: 3.1} and rows()[0]["status"] == "applied"

    def test_rollback_reads_the_store_not_stale_process_settings(self, monkeypatch):
        # Another process changed the store after this one loaded its settings:
        # the in-memory value still says 2.0, the effective value is 3.1.
        freeze_s2("B")
        pid = run(S2).promotion_id
        rfw.write_override(ATR, 3.1, actor="operator")
        monkeypatch.setattr(settings, ATR, 2.0)
        res = rsp.rollback(pid)
        assert res.status == "refused" and "live_changed_since_apply" in res.reason
        assert store_flags() == {ATR: 3.1}

    def test_rollback_refuses_a_noop_restore(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        rfw.write_override(ATR, 2.0, actor="test")
        pid = seed_applied(RuleStudyPromotionStore(), **_row_kw(S2, value_before="2.0", override_before="2.0"))
        res = rsp.rollback(pid)
        assert res.status == "refused" and res.reason.startswith("noop_restore") and not res.wrote
        assert store_flags() == {ATR: 2.0} and rsp.status_rows()[0]["status"] == "applied"

    def test_rollback_floor_with_the_production_default_none(self, monkeypatch, alerts):
        # Production: the paper floor setting is None and the live floor is
        # the shared HMM_BEAR_MIN_SIZE_MULTIPLIER.
        set_env(monkeypatch, FLOOR, None)
        set_env(monkeypatch, HMM_FLOOR, 0.25)
        freeze(S3, "D")
        freeze_sleeve(S3, "D", False)
        res = run(S3)
        assert res.status == "applied" and res.value_before == 0.25
        assert store_flags() == {FLOOR: 0.50} and paper_regime_floor(settings) == 0.50
        (row,) = rows()
        assert row["override_before"] is None and json.loads(row["value_before"]) == 0.25
        assert settings.HMM_BEAR_MIN_SIZE_MULTIPLIER == 0.25  # the shared floor is never written
        rb = rsp.rollback(row["id"])
        assert rb.status == "rolled_back" and "not the recorded" not in rb.reason
        assert store_flags() == {}
        assert settings.PAPER_PIPELINE_REGIME_MIN_SIZE_MULTIPLIER is None
        assert paper_regime_floor(settings) == 0.25  # back to the shared floor

    def test_rollback_runup_restores_the_operators_off_override(self):
        # Live, the run-up cap is "off" through a runtime-flags override of 0
        # (the field default is 0.10): rollback must restore that 0.
        rfw.write_override(RUNUP, 0.0, actor="operator")
        freeze(S3, "C")
        freeze_sleeve(S3, "C", False)
        res = run(S3)
        assert res.status == "applied" and store_flags() == {RUNUP: 0.10}
        assert json.loads(rows()[0]["override_before"]) == 0.0
        assert rsp.rollback(res.promotion_id).status == "rolled_back"
        assert store_flags() == {RUNUP: 0.0} and settings.PAPER_PIPELINE_MAX_RUNUP_20D == 0.0

    def test_rollback_runup_without_an_override_says_where_it_landed(self, monkeypatch):
        # The control came from .env (no store override), and .env was edited
        # after the promotion: deleting the override cannot restore 0, and the
        # result says so instead of claiming a clean undo.
        freeze(S3, "C")
        freeze_sleeve(S3, "C", False)
        pid = run(S3).promotion_id
        set_env(monkeypatch, RUNUP, 0.05)
        monkeypatch.setattr(settings, RUNUP, 0.10)  # this process still holds the override
        rb = rsp.rollback(pid)
        assert rb.status == "rolled_back" and store_flags() == {}
        assert "not the recorded value before the promotion 0.0" in rb.reason and "0.05" in rb.reason

    def test_rollback_regime_veto(self):
        freeze(S3, "F")
        freeze_sleeve(S3, "F", False)
        res = run(S3)
        assert res.status == "applied" and store_flags() == {VETO: True}
        assert settings.PAPER_PIPELINE_REGIME_VETO_ENABLED is True
        assert rsp.rollback(res.promotion_id).status == "rolled_back"
        assert store_flags() == {} and settings.PAPER_PIPELINE_REGIME_VETO_ENABLED is False

    def test_rollback_does_not_rearm_the_study(self):
        freeze_s2("B")
        pid = run(S2).promotion_id
        rsp.rollback(pid)
        again = run(S2)
        assert again.status == "skipped" and again.reason.startswith("already_promoted")
        assert store_flags() == {}

    def test_rollback_refusals(self):
        assert rsp.rollback(999).reason == "not_found"
        freeze_s2("B")
        pid = run(S2).promotion_id
        rsp.rollback(pid)
        res = rsp.rollback(pid)  # already rolled back
        assert res.status == "refused" and res.reason.startswith("not_applied")

    def test_rollback_dry_run(self):
        freeze_s2("B")
        pid = run(S2).promotion_id
        res = rsp.rollback(pid, dry_run=True)
        assert res.status == "would_rollback" and store_flags() == {ATR: 2.0}
        assert rows()[0]["status"] == "applied"

    def test_rollback_refuses_a_non_allowlisted_row(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        pid = seed_applied(RuleStudyPromotionStore(),
                           **_row_kw(key="PAPER_TRADING", value_before="true", value_after="false"))
        res = rsp.rollback(pid)
        assert res.status == "refused" and "key_not_allowlisted" in res.reason


# ---------------------------------------------------------------------------
# Store and isolation
# ---------------------------------------------------------------------------


class TestStore:
    def test_default_store_is_isolated_in_tests(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        assert "isolated_rule_study_promotion" in str(RuleStudyPromotionStore().engine.url)

    def test_one_slot_row_per_study(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        st = RuleStudyPromotionStore()
        seed_applied(st, **_row_kw())
        assert st.claim_slot(token="again", **_row_kw()) is None
        assert not hasattr(st, "save_applied")  # no write path around the slot

    def test_columns(self):
        freeze_s2("B")
        run(S2)
        assert set(rows()[0]) == {
            "id", "study_id", "arm", "key", "value_before", "override_before", "value_after",
            "read_path", "read_sha256", "sleeve_read_sha256", "status", "reason", "actor",
            "attempts", "status_since", "alerted_at", "alert_attempts", "created_at", "updated_at",
        }

    def test_reads_degrade_when_table_missing(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        st = RuleStudyPromotionStore()
        assert st.list_rows() == [] and st.get(1) is None and st.terminal_row("x") is None
        assert st.applying_row("x") is None and st.open_row("x") is None

    @pytest.mark.parametrize("method", ["terminal_row", "applying_row"])
    def test_decision_reads_raise_on_a_db_error(self, monkeypatch, method):
        from sqlalchemy.exc import OperationalError

        from data.rule_study_promotion_store import PromotionStoreReadError, RuleStudyPromotionStore

        st = RuleStudyPromotionStore()
        st.record_decision(study_id="x", status="deferred", reason="r")  # the table exists

        def boom(*a, **k):
            raise OperationalError("SELECT", {}, Exception("database is locked"))

        monkeypatch.setattr(st, "Session", boom)
        with pytest.raises(PromotionStoreReadError):
            getattr(st, method)("x")
        assert st.open_row("x") is None and st.get(1) is None  # the others still degrade


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class TestCli:
    def _main(self, argv):
        from scripts import rule_study_promotion as cli

        return cli.main(argv)

    def test_dry_run_json_and_exit_zero(self, capsys):
        freeze_s2("B")
        assert self._main(["--dry-run", "--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        by = {r["study_id"]: r for r in out["results"]}
        assert by[S2]["status"] == "would_apply" and by[S3]["reason"] == "no_recommended_arm"  # freeze_s2 froze S3 as KEEP
        assert store_flags() == {} and rows() == []

    def test_manual_adoption_is_reported_not_an_error_or_adoption(self, capsys, alerts):
        # Arm H's ADOPT is report-only: the CLI prints it, exits 0 (never a
        # BAD status), and writes no setting, audit row or alert.
        assert rsp.S_MANUAL not in rsp.BAD_STATUSES
        freeze(S3, "H")
        freeze_sleeve(S3, "H", False)
        assert self._main(["--json"]) == 0
        out = json.loads(capsys.readouterr().out)
        by = {r["study_id"]: r for r in out["results"]}
        assert out["ok"] is True and by[S3]["status"] == rsp.S_MANUAL and by[S3]["arm"] == "H"
        assert store_flags() == {} and rows() == [] and alerts == []
        assert self._main([]) == 0
        assert "manual_adoption" in capsys.readouterr().out

    def test_default_run_status_and_rollback(self, capsys):
        freeze_s2("B")
        assert self._main([]) == 0
        assert store_flags() == {ATR: 2.0}
        capsys.readouterr()
        assert self._main(["--status"]) == 0
        assert "applied" in capsys.readouterr().out
        assert self._main(["--rollback", str(rows()[0]["id"])]) == 0
        assert store_flags() == {}

    def test_exit_two_on_refusal(self, monkeypatch):
        monkeypatch.setattr(settings, ATR, 3.0)
        freeze_s2("B")
        assert self._main([]) == 2
        assert self._main(["--rollback", "12345"]) == 2


# ---------------------------------------------------------------------------
# Review wave 2: recovery racing a slow run (W1)
# ---------------------------------------------------------------------------


class TestRecoveryRacingASlowRun:
    """A "crashed" ``applying`` row may belong to a run that is only slow.
    The recovery re-claims it under a new token; the slow run never undoes
    a write a recovery recorded, nor a store value that is no longer its own."""

    def _store(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        return RuleStudyPromotionStore()

    def test_a_recovery_during_the_slow_runs_write_leaves_one_applied_write(self, monkeypatch, alerts):
        real = rfw.write_override
        state = {"nested": False}

        def slow_write(key, value, **kw):
            if not state["nested"]:
                # The slow run is about to write; a later run treats its row as
                # crashed, finds live = control, retries and applies itself.
                state["nested"] = True
                monkeypatch.setattr(rsp, "RECOVERY_MIN_AGE_SECONDS", 0)
                other = run(S2)
                assert other.status == "applied" and other.wrote
                state["nested"] = False
            return real(key, value, **kw)  # ... and then the slow run's write lands

        monkeypatch.setattr(rfw, "write_override", slow_write)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "applied" and res.reason.startswith("recovered_by_other_run") and res.wrote
        assert store_flags() == {ATR: 2.0}  # never undone under the applied row
        (row,) = rows()
        assert row["status"] == "applied"
        assert sum("adopted" in a[0] for a in alerts) == 1 and not any("FAILED" in a[0] for a in alerts)

    def test_a_recovery_after_the_slow_runs_write_records_it_once(self, monkeypatch, alerts):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        real_finish = RuleStudyPromotionStore.finish_applied
        state = {"nested": False}

        def slow_finish(self, pid, **kw):
            if not state["nested"]:
                state["nested"] = True
                monkeypatch.setattr(rsp, "RECOVERY_MIN_AGE_SECONDS", 0)
                other = run(S2)  # recovers: live = the promoted value
                assert other.status == "applied" and other.reason.startswith("recovered_applied")
                state["nested"] = False
            return real_finish(self, pid, **kw)

        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", slow_finish)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "applied" and res.reason.startswith("recovered_by_other_run")
        assert store_flags() == {ATR: 2.0} and rows()[0]["status"] == "applied"
        assert sum("adopted" in a[0] for a in alerts) == 1

    def test_two_recoveries_cannot_both_act(self, monkeypatch):
        def die(*a, **k):
            raise _Died()

        real = rfw.write_override
        monkeypatch.setattr(rfw, "write_override", die)
        freeze_s2("B")
        with pytest.raises(_Died):
            run(S2)  # crashed before its write: the row is applying, the store empty
        monkeypatch.setattr(rfw, "write_override", real)
        monkeypatch.setattr(rsp, "RECOVERY_MIN_AGE_SECONDS", 0)
        store = self._store()
        stale = rsp._decide(get_study(S2), store, settings)
        assert stale.action == "recover"
        # Recovery #1 takes the row over and is mid-flight.
        (row,) = rows()
        from data.rule_study_promotion_store import claim_token

        assert store.reclaim(row["id"], old_token=claim_token(row), new_token="first-recovery")
        # Recovery #2 acted on the same (now stale) view of the row.
        res = rsp._recover(get_study(S2), store, stale, settings, None,
                           lambda status, reason, **kw: rsp.PromotionResult(S2, status, reason, **kw))
        assert res.status == "skipped" and res.reason.startswith("recovery_raced")
        (row,) = rows()
        assert row["status"] == "applying" and claim_token(row) == "first-recovery"  # untouched

    def test_a_recovery_in_progress_is_itself_in_flight(self, monkeypatch):
        # The re-claim restarts the row's age: a third run arriving while a
        # recovery works on an old row leaves it alone instead of recovering
        # it a second time.
        from sqlalchemy import text

        def die(*a, **k):
            raise _Died()

        real = rfw.write_override
        monkeypatch.setattr(rfw, "write_override", die)
        freeze_s2("B")
        with pytest.raises(_Died):
            run(S2)
        monkeypatch.setattr(rfw, "write_override", real)
        store = self._store()
        old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=rsp.RECOVERY_MIN_AGE_SECONDS * 2)
        with store.engine.begin() as c:
            c.execute(text("UPDATE rule_study_promotions SET updated_at = :t"), {"t": old})
        real_live, third = rsp._fresh_live, []

        def live_with_a_third_run(*a, **k):
            if not third:
                third.append(run(S2))
            return real_live(*a, **k)

        monkeypatch.setattr(rsp, "_fresh_live", live_with_a_third_run)
        res = run(S2)
        assert third[0].status == "skipped" and third[0].reason.startswith("apply_in_flight")
        assert res.status == "applied" and store_flags() == {ATR: 2.0}

    @pytest.mark.parametrize("other_value", [3.0, 2.0])
    def test_the_undo_never_touches_another_writers_value(self, monkeypatch, alerts, other_value):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        def finish_fails(self, *a, **k):
            # Another writer (even of the same value) changes the store first.
            rfw.write_override(ATR, other_value, actor="operator")
            return False

        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", finish_fails)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "failed" and "not undone" in res.reason and not res.wrote
        assert store_flags() == {ATR: other_value}
        assert rows()[0]["status"] == "failed"

    def test_a_run_whose_slot_was_reclaimed_before_its_write_writes_nothing(self, monkeypatch):
        from data.rule_study_promotion_store import claim_token

        real_view = rsp._fresh_view

        def view_then_reclaimed(*a, **k):
            out = real_view(*a, **k)
            row = self._store().applying_row(S2)
            assert self._store().reclaim(row["id"], old_token=claim_token(row), new_token="recovery")
            return out

        monkeypatch.setattr(rsp, "_fresh_view", view_then_reclaimed)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "skipped" and res.reason.startswith("slot_reclaimed") and not res.wrote
        assert store_flags() == {}

    def test_an_unreleasable_row_is_described_as_it_is(self, monkeypatch, alerts):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        real_finish = RuleStudyPromotionStore.finish_applied

        def settled_by_another_run(self, pid, status, reason, *, token=None):
            real_finish(self, pid, token=token)  # another run settled the row first
            return False

        monkeypatch.setattr(RuleStudyPromotionStore, "release", settled_by_another_run)
        monkeypatch.setattr(rfw, "write_override", lambda *a, **k: rfw.WriteResult(
            key=ATR, ok=False, reason="boom", persisted=False, applies=rfw.APPLIES_REFUSED))
        freeze_s2("B")
        res = run(S2)
        assert res.status == "failed" and "the audit row is now applied: another run settled it" in res.reason
        assert "later run recovers it" not in res.reason and "later run recovers it" not in alerts[-1][1]

    def test_a_token_less_applying_row_is_refused_not_recovered(self, monkeypatch, alerts):
        from sqlalchemy import text

        freeze_s2("B")
        store = self._store()
        pid = store.claim_slot(token="t", **_row_kw(S2))
        with store.engine.begin() as c:
            c.execute(text("UPDATE rule_study_promotions SET reason = 'applying' WHERE id = :i"), {"i": pid})
        monkeypatch.setattr(rsp, "RECOVERY_MIN_AGE_SECONDS", 0)
        res = run(S2)
        assert res.status == "refused" and "no claim token" in res.reason
        assert store_flags() == {} and store.get(pid)["status"] == "applying"


# ---------------------------------------------------------------------------
# Review wave 2: the fresh view sees another process's deletes (W2, W3)
# ---------------------------------------------------------------------------


class TestFreshView:
    def test_the_real_baseline_is_a_new_settings_not_the_singleton(self, monkeypatch):
        monkeypatch.setattr(settings, SECTOR, 7)  # a value only this process holds
        fresh = _REAL_BASELINE(settings)
        assert fresh is not settings and type(fresh) is type(settings)
        assert fresh.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR != 7

    def test_the_real_view_applies_the_store_on_disk_not_the_singleton(self, monkeypatch):
        monkeypatch.setattr(rsp, "_baseline_settings", _REAL_BASELINE)
        other_process_store(**{ATR: 3.25})
        monkeypatch.setattr(settings, SECTOR, 7)
        view = rsp._fresh_view(settings, None)
        assert view.PAPER_PIPELINE_ATR_STOP_MULTIPLE == 3.25 and view.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR != 7

    def test_an_override_deleted_by_another_process_is_seen_before_the_write(self, monkeypatch, alerts):
        # .env says sector cap 5; this process still holds an override of 0
        # (the control) that another process has since deleted from the store.
        set_env(monkeypatch, SECTOR, 5)
        monkeypatch.setattr(settings, SECTOR, 0)
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        res = run(S3)
        assert res.status == "refused" and res.reason.startswith("live_changed") and "=5" in res.reason
        assert not res.wrote and store_flags() == {}

    def test_rollback_sees_an_override_deleted_by_another_process(self):
        freeze_s2("B")
        pid = run(S2).promotion_id
        assert settings.PAPER_PIPELINE_ATR_STOP_MULTIPLE == 2.0
        other_process_store(**{ATR: None})  # someone removed it; this process still says 2.0
        res = rsp.rollback(pid)
        assert res.status == "refused" and "live_changed_since_apply" in res.reason and "2.5" in res.reason
        assert rows()[0]["status"] == "applied"

    def test_the_shared_floor_moved_by_another_process_is_caught_after_the_claim(self, monkeypatch, alerts):
        # The paper floor key has no override: its live value is the shared
        # HMM floor, which another process moved in the store. The override
        # comparison cannot see that; only the post-claim fresh value does.
        set_env(monkeypatch, FLOOR, None)
        set_env(monkeypatch, HMM_FLOOR, 0.25)
        other_process_store(**{HMM_FLOOR: 0.40})
        assert paper_regime_floor(settings) == 0.25  # this process is stale
        freeze(S3, "D")
        freeze_sleeve(S3, "D", None, contradicts_reason="not_run_sizing_only", not_run="not_run_sizing_only")
        res = run(S3)
        assert res.status == "refused" and res.reason.startswith("live_changed") and "0.4" in res.reason
        assert not res.wrote and FLOOR not in store_flags()
        assert rows()[0]["status"] == "refused"


# ---------------------------------------------------------------------------
# Review wave 2: an unreadable audit table (W4)
# ---------------------------------------------------------------------------


class TestUnreadableAuditTable:
    @pytest.mark.parametrize("method", ["terminal_row", "applying_row"])
    def test_an_applied_study_is_not_re_decided(self, monkeypatch, alerts, method):
        from data.rule_study_promotion_store import PromotionStoreReadError, RuleStudyPromotionStore

        freeze_s2("B")
        assert run(S2).status == "applied"
        n_alerts = len(alerts)

        def boom(self, sid):
            raise PromotionStoreReadError(f"{method} unreadable (OperationalError)")

        with monkeypatch.context() as m:
            m.setattr(RuleStudyPromotionStore, method, boom)
            res = run(S2)
        assert res.status == "failed" and res.reason.startswith("audit_store_unreadable")
        assert len(alerts) == n_alerts and len(rows()) == 1 and rows()[0]["status"] == "applied"
        assert store_flags() == {ATR: 2.0}

    def test_the_other_studys_unreadable_rows_are_not_a_deferral(self, monkeypatch, alerts):
        from data.rule_study_promotion_store import PromotionStoreReadError, RuleStudyPromotionStore

        real = RuleStudyPromotionStore.terminal_row

        def s3_unreadable(self, sid):
            if sid == S3:
                raise PromotionStoreReadError("terminal_row unreadable (OperationalError)")
            return real(self, sid)

        monkeypatch.setattr(RuleStudyPromotionStore, "terminal_row", s3_unreadable)
        freeze(S2, "C")
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        res = run(S2)
        assert res.status == "failed" and res.reason.startswith("audit_store_unreadable")
        assert rows() == [] and alerts == [] and store_flags() == {}

    def test_cli_exit_two(self, monkeypatch):
        from data.rule_study_promotion_store import PromotionStoreReadError, RuleStudyPromotionStore
        from scripts import rule_study_promotion as cli

        def boom(self, sid):
            raise PromotionStoreReadError("applying_row unreadable (OperationalError)")

        monkeypatch.setattr(RuleStudyPromotionStore, "applying_row", boom)
        freeze_s2("B")
        assert cli.main([]) == 2


# ---------------------------------------------------------------------------
# Review wave 2: a stale ADOPT read expires (W7)
# ---------------------------------------------------------------------------


class TestStaleReadExpiry:
    def test_a_read_older_than_the_limit_expires_once(self, alerts):
        freeze_s2("B", today_et=sessions_ago(rsp.PROMOTION_MAX_READ_AGE_SESSIONS + 1).isoformat())
        res = run(S2)
        assert res.status == "expired" and "stale read" in res.reason and "decide by hand" in res.reason
        assert not res.wrote and store_flags() == {}
        (row,) = rows()
        assert row["status"] == "expired" and row["arm"] == "B" and row["key"] == ATR
        assert len(alerts) == 1 and "expired" in alerts[0][0] and "decide by hand" in alerts[0][1]
        again = run(S2)
        assert again.status == "skipped" and again.reason.startswith("expired (row")
        assert len(alerts) == 1 and len(rows()) == 1
        rb = rsp.rollback(row["id"])
        assert rb.status == "refused" and "not_applied (status expired)" in rb.reason and store_flags() == {}

    def test_exactly_the_limit_still_applies(self):
        freeze_s2("B", today_et=sessions_ago(rsp.PROMOTION_MAX_READ_AGE_SESSIONS).isoformat())
        assert run(S2).status == "applied"

    def test_session_count_is_holiday_aware_or_weekdays(self, monkeypatch):
        # 2026-12-24 (Thu) -> 2026-12-28 (Mon): the 25th is an NYSE holiday.
        from execution.rule_study_read import session_days

        n = len(session_days(date(2026, 12, 25), date(2026, 12, 29)))
        assert n in (1, 2)  # 1 with the holiday calendar, 2 on the weekday fallback
        monkeypatch.setattr(rsp, "_today_et", lambda: date(2026, 12, 28))
        assert rsp._read_age_sessions({"today_et": "2026-12-24"}) == (n, "2026-12-24")

    @pytest.mark.parametrize("stuck", ["waiting", "deferred", "refused"])
    def test_a_stuck_retry_expires_instead_of_applying_later(self, monkeypatch, alerts, stuck):
        if stuck == "waiting":
            freeze(S3, "D")  # no sleeve read yet
            first, sid = run(S3), S3
        elif stuck == "deferred":
            freeze(S2, "C")  # S3 is still collecting
            first, sid = run(S2), S2
        else:
            monkeypatch.setattr(settings, ATR, 3.0)
            freeze_s2("B")
            first, sid = run(S2), S2
        assert first.status == {"waiting": "waiting_sleeve_read", "deferred": "deferred", "refused": "refused"}[stuck]
        # Over 30 sessions later, everything it waited on finally holds ...
        later = rsp._today_et() + timedelta(days=60)
        monkeypatch.setattr(rsp, "_today_et", lambda: later)
        if stuck == "waiting":
            freeze_sleeve(S3, "D", False)
        elif stuck == "deferred":
            freeze(S3, None, {"B": "KEEP"}, today_et=later.isoformat())
        else:
            monkeypatch.setattr(settings, ATR, 2.5)
        res = run(sid)
        # ... but the read is stale: the same row settles as expired.
        assert res.status == "expired" and res.promotion_id == first.promotion_id
        assert store_flags() == {} and run(sid).status == "skipped"

    @pytest.mark.parametrize("bad", [None, "not a date", "future"])
    def test_an_undatable_read_is_refused(self, alerts, bad):
        when = (rsp._today_et() + timedelta(days=3)).isoformat() if bad == "future" else bad
        freeze_s2("B", today_et=when)
        res = run(S2)
        assert res.status == "refused" and res.reason.startswith("read_date_unavailable") and store_flags() == {}

    def test_dry_run_reports_would_expire(self):
        freeze_s2("B", today_et=sessions_ago(40).isoformat())
        res = run(S2, dry_run=True)
        assert res.status == "would_expire" and rows() == []

    def test_an_expired_other_study_is_settled(self):
        freeze(S3, "B", today_et=sessions_ago(40).isoformat())
        freeze_sleeve(S3, "B", False)
        assert run(S3).status == "expired"
        freeze(S2, "C")
        assert run(S2).status == "applied"

    def test_cli_exit_two(self):
        from scripts import rule_study_promotion as cli

        freeze_s2("B", today_et=sessions_ago(40).isoformat())
        assert cli.main([]) == 2
        assert cli.main([]) == 0  # settled: later runs do nothing


# ---------------------------------------------------------------------------
# Review wave 2: the sleeve note (W8), stuck re-alerts (W9), timing (W10)
# ---------------------------------------------------------------------------


class TestAlertContents:
    @pytest.mark.parametrize("arm,contradicts,entry,note", [
        ("B", False, {}, "sleeve: agreed"),
        ("D", None, {"not_run": "not_run_sizing_only", "contradicts_reason": "not_run_sizing_only"},
         "no sleeve (sizing-only arm)"),
    ])
    def test_the_sleeve_check_is_in_the_reason_and_the_alert(self, alerts, arm, contradicts, entry, note):
        freeze(S3, arm)
        freeze_sleeve(S3, arm, contradicts, **entry)
        res = run(S3)
        assert res.status == "applied" and note in res.reason
        assert note in rows()[0]["reason"]
        assert (note[:1].upper() + note[1:]) in alerts[-1][1]

    def test_waiting_re_alerts_every_five_runs_with_the_elapsed_time(self, alerts):
        freeze(S3, "D")
        for _ in range(9):
            run(S3)
        assert len(alerts) == 1
        run(S3)  # the 10th waiting run
        assert len(alerts) == 2 and "waiting" in alerts[1][0]
        assert "10 runs" in alerts[1][1] and "0d 0h since" in alerts[1][1]

    def test_deferred_re_alerts_after_five_more_runs(self, alerts):
        freeze(S2, "C")
        run(S2)
        assert len(alerts) == 1 and "deferred" in alerts[0][0]
        for _ in range(4):
            run(S2)
        assert len(alerts) == 1
        run(S2)  # five runs after the first alert
        assert len(alerts) == 2 and "still deferred" in alerts[1][0] and "6 runs" in alerts[1][1]

    @pytest.mark.parametrize("status_case", ["waiting", "deferred"])
    def test_a_stuck_decision_re_alerts_after_seven_days(self, alerts, status_case):
        from sqlalchemy import text

        from data.rule_study_promotion_store import RuleStudyPromotionStore

        if status_case == "waiting":
            freeze(S3, "D")
            sid = S3
        else:
            freeze(S2, "C")
            sid = S2
        run(sid)
        n = len(alerts)
        week_ago = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=8)
        with RuleStudyPromotionStore().engine.begin() as c:
            c.execute(text("UPDATE rule_study_promotions SET status_since = :t, alerted_at = "
                           "CASE WHEN alerted_at IS NULL THEN NULL ELSE :t END"), {"t": week_ago})
        run(sid)
        assert len(alerts) == n + 1 and "8d 0h since" in alerts[-1][1]
        run(sid)
        assert len(alerts) == n + 1  # the clock restarted at that alert

    @pytest.mark.parametrize("refresh,expect", [(True, "next wake"), (False, "next restart")])
    def test_the_timing_note_follows_the_refresh_flag(self, monkeypatch, alerts, refresh, expect):
        monkeypatch.setattr(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", refresh)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "applied" and expect in res.reason and expect in alerts[-1][1]

    def test_a_write_not_live_in_this_process_says_so(self, monkeypatch, alerts):
        real = rfw.write_override

        def not_live(key, value, **kw):
            r = real(key, value, **kw)
            return dataclasses.replace(r, applies=rfw.APPLIES_NEXT_DAEMON_RESTART)

        monkeypatch.setattr(rfw, "write_override", not_live)
        freeze_s2("B")
        res = run(S2)
        assert res.status == "applied" and "not live in this process" in res.reason

    def test_the_rollback_alert_has_the_timing_and_the_ledger(self, alerts):
        freeze_s2("B")
        rsp.rollback(run(S2).promotion_id)
        assert "rolled back" in alerts[-1][0] and "next wake" in alerts[-1][1]
        assert "adoption ledger" in alerts[-1][1]


# ---------------------------------------------------------------------------
# F2 (execution sweep P8): an undecided sleeve read blocks auto-adoption
# ---------------------------------------------------------------------------


class TestSleeveUndecidedFailsClosed:
    """A frozen sleeve read that could not decide (``sleeve_contradicts`` not
    a bool) blocks auto-adoption; it used to apply with a "sleeve: not
    checked" note."""

    @pytest.mark.parametrize("arm,contradicts,entry,detail", [
        ("B", None, {"contradicts_reason": "sleeve runner coverage"}, "sleeve runner coverage"),
        ("C", None, {}, "no reason given"),
        ("B", "maybe", {"contradicts_reason": "x"}, "x"),  # not a bool: ambiguous
        # A sizing-only claim for an arm the registry says runs a sleeve.
        ("B", None, {"not_run": "not_run_sizing_only", "contradicts_reason": "not_run_sizing_only"},
         "not a sizing-only arm"),
    ])
    def test_undecided_sleeve_refuses_and_records_the_reason(self, alerts, arm, contradicts, entry, detail):
        freeze(S3, arm)
        freeze_sleeve(S3, arm, contradicts, **entry)
        res = run(S3)
        assert res.status == "refused" and res.reason.startswith("sleeve_undecided:")
        assert detail in res.reason and not res.wrote
        assert store_flags() == {}
        r = rows()
        assert len(r) == 1 and r[0]["status"] == "refused" and r[0]["reason"] == res.reason
        assert len(alerts) == 1 and "refused" in alerts[0][0]
        # Later runs stay refused and do not re-alert the same reason.
        assert run(S3).status == "refused" and len(alerts) == 1 and store_flags() == {}

    def test_undecided_sleeve_is_reported_in_a_dry_run(self):
        freeze(S3, "B")
        freeze_sleeve(S3, "B", None, contradicts_reason="capacity unknown: x")
        res = run(S3, dry_run=True)
        assert res.status == "refused" and res.reason.startswith("sleeve_undecided:") and rows() == []

    def test_registry_check_failure_is_undecided(self, monkeypatch):
        import execution.rule_arm_sleeves as ras

        def boom(_study):
            raise RuntimeError("registry unreadable")

        monkeypatch.setattr(ras, "sizing_only_arms", boom)
        freeze(S3, "D")
        freeze_sleeve(S3, "D", None, contradicts_reason="not_run_sizing_only", not_run="not_run_sizing_only")
        res = run(S3)
        assert res.status == "refused" and res.reason.startswith("sleeve_undecided:")
        assert store_flags() == {}


# ---------------------------------------------------------------------------
# S4: the deferral kind is report-only (study automation D2 PR 2)
# ---------------------------------------------------------------------------

S4 = "s4_extended_hours_entries"


def _activate_s4(start: str = "2026-12-01"):
    """A valid activation record for the registered S4 definition."""
    from execution import rule_studies as rs

    q = rs.get_queued(S4)
    p = rs.activation_path(S4)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"study_id": S4, "start_date": start,
                             "definition_identity": rs.definition_identity(q.definition)}))
    st = get_study(S4)
    assert st is not None and st.kind == "deferral"
    return st


class TestDeferralReportOnly:
    def test_derive_change_is_manual_adoption_only(self):
        st = _activate_s4()
        ch, why = rsp.derive_change(st, "B")
        assert ch is None and why.startswith(rsp.MANUAL_ADOPTION_REASON) and "operator" in why
        assert rsp.ALLOWED_KEYS == frozenset({DAILY, SECTOR, RUNUP, ATR, FLOOR, VETO, FLAT, TRAIL, TSTOP})

    def test_s4_adopt_is_manual_and_writes_nothing(self, alerts):
        _activate_s4()
        freeze(S4, "B")
        for _ in range(2):
            res = run(S4)
            assert res.status == rsp.S_MANUAL and res.reason.startswith(rsp.MANUAL_ADOPTION_REASON)
            assert not res.wrote and res.arm == "B" and res.key is None
        assert store_flags() == {} and rows() == [] and alerts == []
        assert rsp._live_value(ATR, settings) == 2.5
        by = {r.study_id: r for r in rsp.run_all()}
        assert by[S4].status == rsp.S_MANUAL  # run_all now runs the supported kind
        assert store_flags() == {} and rows() == []

    def test_s4_keep_or_no_frozen_read_is_a_plain_skip(self):
        _activate_s4()
        assert run(S4).status == rsp.S_SKIPPED  # collecting: no frozen read
        freeze(S4, None, {"B": "KEEP"})
        assert run(S4).status == rsp.S_SKIPPED

    def test_an_active_collecting_s4_does_not_defer_s2s_adopt(self):
        _activate_s4()  # collecting: its read is not frozen
        freeze_s2("B")
        res = run(S2)
        assert res.status == "applied", res.reason
        assert store_flags() == {ATR: 2.0}


# ---------------------------------------------------------------------------
# S6: the sizing kind writes PAPER_PIPELINE_FLAT_PROBE_SIZING (D2 S6 PR 2)
# ---------------------------------------------------------------------------

S6 = "s6_sizing"


def _activate_s6(start: str = "2026-12-01", probe=0.01, floor=True):
    """A valid activation record for the registered S6 definition, with the
    controls the queue records (``control_keys`` + ``record_settings``)."""
    from execution import rule_studies as rs

    q = rs.get_queued(S6)
    p = rs.activation_path(S6)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"study_id": S6, "start_date": start,
                             "definition_identity": rs.definition_identity(q.definition),
                             "controls_in_force": {PROBE: probe, PFLOOR: floor,
                                                   "ENTRY_DECISION_LOG_ENABLED": True, ATR: 2.5,
                                                   "KELLY_SAMPLE_START_DATE": None}}))
    st = get_study(S6)
    assert st is not None and st.kind == "sizing" and st.activation_controls[PROBE] == probe
    return st


@pytest.fixture
def s6_live(monkeypatch):
    set_env(monkeypatch, PROBE, 0.01)
    set_env(monkeypatch, PFLOOR, True)
    set_env(monkeypatch, FLAT, False)


class TestSizingAdoption:
    def test_the_key_is_allowlisted_paper_only_and_boolean(self):
        from settings import Settings
        from settings_keysets import DANGEROUS_KEYS, SAFETY_CRITICAL_KEY_REASONS
        from shared import env_io

        assert FLAT in rsp.ALLOWED_KEYS and FLAT in rsp._BOOL_KEYS
        assert Settings.model_fields[FLAT].default is False
        assert FLAT in env_io.ALLOWED_KEYS and FLAT not in env_io.SECRET_KEYS
        # Classified like the other promotion keys: typed confirmation in an editor.
        assert {FLAT, ATR, DAILY, VETO} <= DANGEROUS_KEYS and FLAT in SAFETY_CRITICAL_KEY_REASONS

    def test_derive_change_is_the_flat_sizing_switch(self):
        st = _activate_s6()
        assert rsp.derive_change(st, "B") == (rsp.Change(FLAT, True, False), None)
        assert rsp.derive_change(st, "A")[0] is None  # the control is never a change

    def test_control_keys_never_block_s2(self):
        st = _activate_s6()
        assert rsp.control_keys(st) == {PROBE, TRAIL, TSTOP}  # + S5's keys (D2 S5 PR 3)
        assert ATR not in rsp.control_keys(st) and FLAT in rsp.control_keys(get_study(S3))

    def test_s6_adoption_defers_while_s3_is_unsettled(self, s6_live, alerts):
        _activate_s6()
        freeze(S6, "B")
        res = run(S6)
        assert res.status == "deferred" and S3 in res.reason and not res.wrote
        assert store_flags() == {}

    def test_s6_adopts_once_s3_has_settled_and_rolls_back(self, s6_live, alerts):
        _activate_s6()
        freeze(S3, None, {"B": "KEEP"})
        freeze(S6, "B")
        res = run(S6)
        assert res.status == "applied", res.reason
        assert (res.key, res.value_before, res.value_after) == (FLAT, False, True) and res.wrote
        assert store_flags() == {FLAT: True}
        assert any("adopted" in t and FLAT in m for t, m, _p in alerts)
        assert run(S6).status == rsp.S_SKIPPED  # once per study
        back = rsp.rollback(res.promotion_id)
        assert back.status == "rolled_back" and store_flags() == {}

    @pytest.mark.parametrize("key,value,why", [(PROBE, 0.02, PROBE), (PFLOOR, False, PFLOOR)])
    def test_baseline_changed_when_the_probe_or_floor_moved(self, monkeypatch, s6_live, alerts, key, value, why):
        _activate_s6()
        freeze(S3, None, {"B": "KEEP"})
        freeze(S6, "B")
        set_env(monkeypatch, key, value)
        res = run(S6)
        assert res.status == "refused" and res.reason.startswith("baseline_changed:") and why in res.reason
        assert store_flags() == {}

    def test_baseline_refuses_when_the_activation_did_not_record_the_floor(self, s6_live):
        import dataclasses as dc

        st = dc.replace(_activate_s6(), activation_controls={PROBE: 0.01})
        assert "at activation unavailable" in rsp._baseline_reason(st, rsp.Change(FLAT, True, False), settings)

    def test_live_changed_when_flat_sizing_is_already_on(self, monkeypatch, s6_live, alerts):
        _activate_s6()
        freeze(S3, None, {"B": "KEEP"})
        freeze(S6, "B")
        set_env(monkeypatch, FLAT, True)
        res = run(S6)
        assert res.status == "refused" and res.reason.startswith("live_changed:")

    def test_an_active_collecting_s6_does_not_defer_s2s_adopt(self, s6_live):
        _activate_s6()  # collecting: its read is not frozen
        freeze_s2("B")
        res = run(S2)
        assert res.status == "applied", res.reason
        assert store_flags() == {ATR: 2.0}


# ---------------------------------------------------------------------------
# S5: the exit-rules kind writes its two paper-only keys (D2 S5 PR 3; PR 2's
# report-only stand-in is replaced)
# ---------------------------------------------------------------------------

S5 = "s5_exit_rules"


def _activate_s5(start: str = "2026-12-01", k_act=2.5):
    """A valid activation record for the registered S5 definition (k_act recorded)."""
    from execution import rule_studies as rs

    q = rs.get_queued(S5)
    p = rs.activation_path(S5)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"study_id": S5, "start_date": start,
                             "definition_identity": rs.definition_identity(q.definition),
                             "controls_in_force": {ATR: k_act}}))
    st = get_study(S5)
    assert st is not None and st.kind == "exit_rules" and dict(st.arms) == {"A": k_act, "B": k_act, "C": k_act}
    return st


class TestExitRulesRegistered:
    def test_s5_keep_or_no_frozen_read_is_a_plain_skip(self):
        _activate_s5()
        assert run(S5).status == rsp.S_SKIPPED  # collecting: no frozen read
        freeze(S5, None, {"B": "KEEP", "C": "UNDERPOWERED"})
        assert run(S5).status == rsp.S_SKIPPED

    @pytest.mark.parametrize("arm,key,value", [("B", TRAIL, True), ("C", TSTOP, 20)])
    def test_the_registered_s5_adopt_applies_through_run_all(self, monkeypatch, alerts, arm, key, value):
        # The registered definition (STUDY_QUEUE[2], activated): run_all runs
        # it and writes its arm's one key (no longer manual_adoption, PR 2's
        # stand-in until these keys existed).
        set_env(monkeypatch, TRAIL, False)
        set_env(monkeypatch, TSTOP, 0)
        _activate_s5()
        freeze(S3, None, {"B": "KEEP"})
        freeze(S2, None, {"B": "KEEP", "C": "KEEP"})
        freeze(S5, arm, {"B": "ADOPT" if arm == "B" else "KEEP", "C": "ADOPT" if arm == "C" else "KEEP"})
        by = {r.study_id: r for r in rsp.run_all()}
        assert by[S5].status == "applied", by[S5].reason
        assert store_flags() == {key: value}


def _s5(k_act=2.5):
    """The registered S5 (``STUDY_QUEUE[2].definition``) as activated with k_act."""
    return _activate_s5(k_act=k_act)


def freeze_s5(st, arm, verdicts=None) -> Path:
    from execution import rule_study_read as rr

    body = {"start_date": st.start_date.isoformat(), **rr.freeze_identity(st), "arms": dict(st.arms),
            "study_id": S5, "recommended_arm": arm,
            "results": {a: {"verdict": v} for a, v in (verdicts or {arm: "ADOPT"}).items()},
            "today_et": rsp._today_et().isoformat()}
    p = _rd(f"{S5}_read.json")
    p.write_text(json.dumps(body))
    return p


def _settle_s2_s3():
    """S2 and S3 frozen with nothing to adopt: both settled (S5 queues behind
    S2 anyway), so neither defers an S5 adoption."""
    freeze(S3, None, {"B": "KEEP"})
    freeze(S2, None, {"B": "KEEP", "C": "KEEP"})


@pytest.fixture
def s5_live(monkeypatch):
    set_env(monkeypatch, TRAIL, False)
    set_env(monkeypatch, TSTOP, 0)


class TestExitRulesAdoption:
    def test_the_keys_are_allowlisted_paper_only_and_typed(self):
        from settings import Settings
        from settings_keysets import DANGEROUS_KEYS, SAFETY_CRITICAL_KEY_REASONS
        from shared import env_io

        assert {TRAIL, TSTOP} <= rsp.ALLOWED_KEYS and len(rsp.ALLOWED_KEYS) == 9
        assert TRAIL in rsp._BOOL_KEYS and TSTOP in rsp._INT_CAP_KEYS
        assert Settings.model_fields[TRAIL].default is False and Settings.model_fields[TSTOP].default == 0
        for k in (TRAIL, TSTOP):
            assert k in env_io.ALLOWED_KEYS and k not in env_io.SECRET_KEYS
            assert k in DANGEROUS_KEYS and k in SAFETY_CRITICAL_KEY_REASONS
        with pytest.raises(Exception):
            Settings.__pydantic_validator__.validate_assignment(settings.model_copy(), TSTOP, -1)

    def test_derive_change_per_arm(self):
        st = _s5()
        assert rsp.derive_change(st, "B") == (rsp.Change(TRAIL, True, False), None)
        assert rsp.derive_change(st, "C") == (rsp.Change(TSTOP, 20, 0), None)
        assert rsp.derive_change(st, "A")[0] is None  # the control is never a change

    def test_derive_change_refuses_an_arm_with_two_rules(self):
        from execution.rule_studies import ExitArmProfile

        # The registry's validation refuses such a definition at import; this
        # forces one past it to pin derive_change's own single-change check.
        bad = _s5()
        object.__setattr__(bad, "exit_profiles", {**bad.exit_profiles, "B": ExitArmProfile(True, 20)})
        ch, why = rsp.derive_change(bad, "B")
        assert ch is None and why.startswith("registry_arm_not_single_change: 2 differing keys")

    def test_control_keys_of_s5_and_every_kind(self):
        # 2026-11-30: S5 lists only its two adoption keys; the ATR multiple stays its pause
        # input but no longer blocks S2's adoption (TestRuleStudiesRunConcurrently).
        assert rsp.control_keys(_s5()) == {TRAIL, TSTOP}
        for st in rsp.RULE_STUDIES:
            assert {TRAIL, TSTOP} <= rsp.control_keys(st), st.study_id

    @pytest.mark.parametrize("arm,key,value", [("B", TRAIL, True), ("C", TSTOP, 20)])
    def test_adopt_applies_its_one_key(self, s5_live, alerts, arm, key, value):
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, arm)
        res = rsp.run_study(st)
        assert res.status == "applied" and res.wrote, res.reason
        assert (res.key, res.value_before, res.value_after) == (key, False if key == TRAIL else 0, value)
        assert store_flags() == {key: value}
        (title, msg, prio), = alerts
        assert f"arm {arm} adopted" in title and prio == "high" and "First cycle" in msg

    def test_the_trailing_alert_says_no_position_closes_on_its_first_cycle(self, s5_live, alerts):
        from data.paper_account_store import PaperAccountStore

        PaperAccountStore()  # the paper ledger exists (no exit-state row): marks at entry
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, "B")
        assert rsp.run_study(st).status == "applied"
        assert "no position closes on the trailing stop alone" in alerts[0][1]

    def test_the_time_stop_alert_lists_the_positions_its_first_cycle_closes(self, s5_live, alerts):
        from data.paper_account_store import PaperAccountStore, PaperPosition
        from db_config import session_scope

        today = rsp._today_et()
        old = datetime.combine(today - timedelta(days=60), datetime.min.time()).replace(hour=15)
        new = datetime.combine(today - timedelta(days=3), datetime.min.time()).replace(hour=15)
        store = PaperAccountStore()
        with session_scope(store.Session) as s:
            s.add(PaperPosition(symbol="OLDY", strategy_id="main_pipeline", qty=1, avg_entry_price=10, entry_ts=old))
            s.add(PaperPosition(symbol="NEWY", strategy_id="main_pipeline", qty=1, avg_entry_price=10, entry_ts=new))
            s.add(PaperPosition(symbol="LEGY", strategy_id="main_pipeline", qty=1, avg_entry_price=10, entry_ts=None))
            s.add(PaperPosition(symbol="SLVE", strategy_id="module/x", qty=1, avg_entry_price=10, entry_ts=old))
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, "C")
        assert rsp.run_study(st).status == "applied"
        msg = alerts[0][1]
        assert "1 open main_pipeline paper position(s) past their 20-session due date" in msg
        assert "OLDY (due " in msg and "NEWY" not in msg and "SLVE" not in msg
        assert "Never time-stopped (no recorded entry time): LEGY" in msg

    def test_the_trailing_alert_names_positions_with_a_stored_mark_above_entry(self):
        """Batch review #12, F4: exit-state rows survive from a period when the
        time-stop key was on (the mark is raised while either key is on), so a
        position's first trailing level can be off a raised mark, not entry."""
        from data.paper_account_store import PaperAccountStore, PaperPosition
        from db_config import session_scope

        ts = datetime(2026, 11, 2, 15, 0)
        store = PaperAccountStore()
        with session_scope(store.Session) as s:
            s.add(PaperPosition(symbol="HIGH", strategy_id="main_pipeline", qty=1, avg_entry_price=10, entry_ts=ts))
            s.add(PaperPosition(symbol="FLAT", strategy_id="main_pipeline", qty=1, avg_entry_price=10, entry_ts=ts))
            s.add(PaperPosition(symbol="SLVE", strategy_id="module/x", qty=1, avg_entry_price=10, entry_ts=ts))
        store.seed_exit_state("main_pipeline", [
            {"symbol": "HIGH", "entry_ts": ts, "high_water_price": 10.0},
            {"symbol": "FLAT", "entry_ts": ts, "high_water_price": 10.0}])
        store.raise_high_water("main_pipeline", [("HIGH", ts, 14.0)])
        store.seed_exit_state("module/x", [{"symbol": "SLVE", "entry_ts": ts, "high_water_price": 10.0}])
        store.raise_high_water("module/x", [("SLVE", ts, 14.0)])
        note = rsp._first_cycle_note(_s5(), TRAIL, True)
        assert "no position closes on the trailing stop alone" not in note
        assert "1 open main_pipeline paper position(s) already have a stored mark above their entry" in note
        assert "HIGH" in note and "FLAT" not in note and "SLVE" not in note

    def test_the_trailing_alert_keeps_its_sentence_when_no_mark_is_above_entry(self):
        from data.paper_account_store import PaperAccountStore, PaperPosition
        from db_config import session_scope

        ts = datetime(2026, 11, 2, 15, 0)
        store = PaperAccountStore()
        with session_scope(store.Session) as s:
            s.add(PaperPosition(symbol="FLAT", strategy_id="main_pipeline", qty=1, avg_entry_price=10, entry_ts=ts))
        store.seed_exit_state("main_pipeline", [{"symbol": "FLAT", "entry_ts": ts, "high_water_price": 10.0}])
        assert "no position closes on the trailing stop alone" in rsp._first_cycle_note(_s5(), TRAIL, True)

    def test_the_trailing_alert_says_so_when_the_exit_state_is_unreadable(self, monkeypatch):
        import data.paper_account_store as pas

        def _boom(*a, **k):
            raise RuntimeError("db locked")

        monkeypatch.setattr(pas.PaperAccountStore, "exit_state", _boom)
        note = rsp._first_cycle_note(_s5(), TRAIL, True)
        assert "could not be read (RuntimeError)" in note and "no position closes" not in note

    def test_first_cycle_note_never_raises(self, monkeypatch):
        import data.paper_account_store as pas

        def _boom(*a, **k):
            raise RuntimeError("db locked")

        monkeypatch.setattr(pas.PaperAccountStore, "open_position_entry_ts_by_strategy", _boom)
        note = rsp._first_cycle_note(_s5(), TSTOP, 20)
        assert "could not be read (RuntimeError)" in note
        assert rsp._first_cycle_note(get_study(S2), ATR, 2.0) == ""

    @pytest.mark.parametrize("arm", ["B", "C"])
    def test_baseline_changed_when_the_multiple_moved_from_k_act(self, monkeypatch, s5_live, alerts, arm):
        st = _s5(k_act=2.5)
        _settle_s2_s3()
        freeze_s5(st, arm)
        set_env(monkeypatch, ATR, 3.0)
        res = rsp.run_study(st)
        assert res.status == "refused" and res.reason.startswith("baseline_changed:") and ATR in res.reason
        assert store_flags() == {}

    @pytest.mark.parametrize("arm,other,value", [("B", TSTOP, 20), ("C", TRAIL, True)])
    def test_baseline_changed_when_the_other_key_is_on(self, monkeypatch, s5_live, alerts, arm, other, value):
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, arm)
        set_env(monkeypatch, other, value)
        res = rsp.run_study(st)
        assert res.status == "refused" and "B and C combined was not tested" in res.reason
        assert store_flags() == {}

    @pytest.mark.parametrize("arm", ["B", "C"])
    def test_baseline_rechecked_on_the_fresh_view_after_the_slot(self, monkeypatch, s5_live, alerts, arm):
        """Batch review 13 (br017): an overlapping run applied S2 (ATR 2.5 ->
        3.5) after this run decided S5 on its stale settings (still 2.5). The
        post-claim fresh view sees 3.5 != k_act: refused baseline_changed,
        the S5 key is never written (no trailing stop at an unmeasured
        multiple)."""
        st = _s5(k_act=2.5)
        _settle_s2_s3()
        freeze_s5(st, arm)
        real_view = rsp._fresh_view
        moved = {"done": False}

        def view_after_s2_applied(*a, **k):
            if not moved["done"]:
                moved["done"] = True
                other_process_store(**{ATR: 3.5})
            return real_view(*a, **k)

        monkeypatch.setattr(rsp, "_fresh_view", view_after_s2_applied)
        res = rsp.run_study(st)
        assert res.status == "refused" and res.reason.startswith("baseline_changed:"), res.reason
        assert ATR in res.reason and not res.wrote
        assert store_flags() == {ATR: 3.5}  # only the other run's write; no S5 key

    def test_baseline_refuses_without_k_act(self, s5_live):
        st = dataclasses.replace(_s5(), activation_controls={})
        why = rsp._baseline_reason(st, rsp.Change(TRAIL, True, False), settings)
        assert why == f"{ATR} at activation unavailable"

    @pytest.mark.parametrize("arm,key,value", [("B", TRAIL, True), ("C", TSTOP, 15)])
    def test_live_changed_when_its_key_is_already_set(self, monkeypatch, s5_live, alerts, arm, key, value):
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, arm)
        set_env(monkeypatch, key, value)
        res = rsp.run_study(st)
        assert res.status == "refused" and res.reason.startswith("live_changed:")

    def test_defers_while_s4_is_unsettled(self, s5_live, alerts):
        _activate_s4()  # collecting: its read is not frozen
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, "B")
        res = rsp.run_study(st)
        assert res.status == "deferred" and "s4_extended_hours_entries" in res.reason
        assert store_flags() == {}

    def test_defers_while_s6_is_unsettled(self, s5_live, s6_live, alerts):
        _activate_s6()
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, "C")
        res = rsp.run_study(st)
        assert res.status == "deferred" and S6 in res.reason
        assert store_flags() == {}

    def test_defers_while_s3_collects(self, s5_live, alerts):
        st = _s5()
        freeze(S2, None, {"B": "KEEP", "C": "KEEP"})  # S3 still collecting
        freeze_s5(st, "B")
        res = rsp.run_study(st)
        assert res.status == "deferred" and S3 in res.reason

    @pytest.mark.parametrize("arm,key", [("B", TRAIL), ("C", TSTOP)])
    def test_rollback_restores_the_control(self, s5_live, alerts, arm, key):
        st = _s5()
        _settle_s2_s3()
        freeze_s5(st, arm)
        pid = rsp.run_study(st).promotion_id
        res = rsp.rollback(pid)
        assert res.status == "rolled_back" and res.wrote and store_flags() == {}

    def test_s2_and_s5_never_both_wait_on_each_other(self):
        # Since 2026-11-30 S5 runs beside S2 (no waits_for) and lists only the exit-rule keys, so S2's
        # adoption never defers on S5: the mutual S2<->S5 deferral is gone (TestRuleStudiesRunConcurrently).
        from execution import rule_studies as rs

        assert rs.get_queued(S5).waits_for == ()
        assert ATR not in rsp.control_keys(_s5()) and TRAIL in rsp.control_keys(get_study(S2))


class TestExitRuleKeyPause:
    def _live(self, **kw):
        from types import SimpleNamespace

        base = dict(PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5, PAPER_PIPELINE_PROBE_WEIGHT=0.01,
                    ENTRY_DECISION_LOG_ENABLED=True, PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY=True,
                    PAPER_PIPELINE_TRAILING_STOP_ENABLED=False, PAPER_PIPELINE_TIME_STOP_SESSIONS=0)
        base.update(kw)
        return SimpleNamespace(**base)

    def test_s5_pauses_while_either_key_is_on(self):
        st = _s5()
        assert pause_reason(st, self._live()) is None
        assert pause_reason(st, self._live(PAPER_PIPELINE_TRAILING_STOP_ENABLED=True)) == f"exit_rule_key_on:{TRAIL}"
        assert pause_reason(st, self._live(PAPER_PIPELINE_TIME_STOP_SESSIONS=20)) == f"exit_rule_key_on:{TSTOP}"
        # Unreadable as its type: paused (fail closed).
        assert pause_reason(st, self._live(PAPER_PIPELINE_TRAILING_STOP_ENABLED="yes")).startswith("exit_rule_key_on")
        assert pause_reason(st, self._live(PAPER_PIPELINE_TIME_STOP_SESSIONS=None)).startswith("exit_rule_key_on")

    def test_the_generic_compare_comes_first(self):
        st = _s5(k_act=2.5)
        why = pause_reason(st, self._live(PAPER_PIPELINE_ATR_STOP_MULTIPLE=3.0,
                                          PAPER_PIPELINE_TRAILING_STOP_ENABLED=True))
        assert why.startswith("control_setting_changed")

    def test_no_other_study_pauses_on_the_keys(self):
        # Operator N1 (2026-11-29): adoption deferral only; a hand-set key while
        # S2, S3, S4 or S6 collects is unguarded (RUNBOOK §3.31).
        from execution import rule_studies as rs

        on = self._live(PAPER_PIPELINE_TRAILING_STOP_ENABLED=True, PAPER_PIPELINE_TIME_STOP_SESSIONS=20)
        off = self._live()
        others = [get_study(S2), rs.STUDY_QUEUE[0].definition,
                  dataclasses.replace(rs.STUDY_QUEUE[1].definition, activation_controls={PROBE: 0.01})]
        for st in others:
            assert pause_reason(st, on) == pause_reason(st, off), st.study_id


# ---------------------------------------------------------------------------
# 2026-11-30: S2..S6 run concurrently (MAX_ACTIVE_STUDIES 5, S5 no longer waits for S2)
# ---------------------------------------------------------------------------


def _active_all():
    _activate_s4()
    _activate_s6()
    return _activate_s5()


class TestRuleStudiesRunConcurrently:
    def test_s2_adopt_is_not_deferred_by_a_collecting_s5_and_pauses_it(self, alerts):
        # Old code: S5 listed the ATR multiple, so S2 deferred "other_study_unsettled:s5_exit_rules".
        st5 = _s5()
        freeze_s2("C")  # S3 settled; S5 collecting
        res = run(S2)
        assert res.status == "applied", res.reason
        assert store_flags() == {ATR: 3.5}
        live = settings.model_copy(update={ATR: 3.5})
        assert pause_reason(st5, live).startswith("control_setting_changed")

    def test_both_adopt_s2_applies_and_s5_is_refused_not_deferred(self, monkeypatch, s5_live, alerts):
        # Old code: both deferred, each naming the other as pending, on every run.
        st5 = _s5()
        freeze_s2("C")
        freeze_s5(st5, "B")
        by = {r.study_id: r for r in rsp.run_all()}
        assert by[S2].status == "applied", by[S2].reason
        assert by[S5].status == "refused" and by[S5].reason.startswith("baseline_changed"), by[S5].reason
        assert store_flags() == {ATR: 3.5}  # only the multiple; no trailing stop at an unmeasured multiple
        again = {r.study_id: r for r in rsp.run_all()}
        assert all(r.status != "deferred" for r in again.values())

    def test_s5_adopt_defers_naming_s2_while_s2_collects(self, s5_live, alerts):
        st5 = _s5()
        freeze(S3, None, {"B": "KEEP"})
        freeze_s5(st5, "B")
        res = rsp.run_study(st5)
        assert res.status == "deferred" and S2 in res.reason and store_flags() == {}

    def test_s5_adopt_defers_naming_s2_while_s2s_adopt_waits_behind_s3(self, s5_live, alerts):
        st5 = _s5()
        freeze(S2, "C")  # S3 still collecting: S2's own promotion is pending
        freeze_s5(st5, "B")
        res = rsp.run_study(st5)
        assert res.status == "deferred" and S2 in res.reason and store_flags() == {}

    def test_s5_adopt_applies_after_s2_keep_with_the_rest_settled(self, s5_live, alerts):
        st5 = _s5()
        _settle_s2_s3()  # S2 KEEP, S3 KEEP; S4 and S6 not activated
        freeze_s5(st5, "B")
        res = rsp.run_study(st5)
        assert res.status == "applied", res.reason
        assert store_flags() == {TRAIL: True}

    def test_s2_adopt_still_defers_while_s3_is_unsettled_and_never_for_s4_or_s6(self, s5_live, alerts):
        _active_all()  # S4, S6, S5 all collecting
        freeze(S2, "C")  # S3 still collecting
        res = run(S2)
        assert res.status == "deferred" and S3 in res.reason
        assert S4 not in res.reason and S6 not in res.reason and S5 not in res.reason
        freeze(S3, None, {"B": "KEEP"})
        res = run(S2)  # S4, S6 and S5 are collecting but none lists the multiple
        assert res.status == "applied", res.reason

    def test_the_adoption_block_graph_has_no_cycle(self):
        # X -> Y when X's adoption key is one of Y's control_keys (X defers while Y is unsettled).
        _active_all()
        from execution.rule_studies import active_studies

        studies = {st.study_id: st for st in active_studies()}
        assert {S2, S3, S4, S5, S6} <= set(studies)
        edges = {sid: set() for sid in studies}
        for sid, st in studies.items():
            keys = set()
            for arm in st.arms:
                ch, _why = rsp.derive_change(st, arm)
                if ch is not None:
                    keys.add(ch.key)
            for oid, other in studies.items():
                if oid != sid and keys & set(rsp.control_keys(other)):
                    edges[sid].add(oid)

        def has_cycle(node, stack):
            if node in stack:
                return True
            return any(has_cycle(n, stack | {node}) for n in edges[node])

        assert not any(has_cycle(n, frozenset()) for n in edges), edges
        assert S5 not in edges[S2] and S2 in edges[S5]

    def test_the_adopted_alert_names_the_study_it_pauses(self, alerts):
        _s5()
        freeze_s2("C")
        assert run(S2).status == "applied"
        msg = alerts[-1][1]
        assert f"Pauses {S5} (control_setting_changed" in msg and "no new legs; reads at its hard stop" in msg

    def test_the_adopted_alert_names_no_pause_when_nothing_is_paused(self, alerts):
        freeze_s2("C")  # no S5 activated
        assert run(S2).status == "applied"
        assert "Pauses" not in alerts[-1][1]

    def test_the_pause_note_is_fail_soft(self, monkeypatch, alerts):
        _s5()
        freeze_s2("C")

        def _boom(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(rsp, "pause_reason", _boom)
        assert run(S2).status == "applied"
        assert alerts and "Pauses" not in alerts[-1][1]
