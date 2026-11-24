"""Stage 3: paper-only auto-adoption of rule-study winners
(``execution/rule_study_promotion.py``, ``data/rule_study_promotion_store.py``,
``scripts/rule_study_promotion.py``).

The runtime-flags store, OUTPUT_DIR and the audit DB are all per-test temp
locations (root conftest fixtures); frozen reads are fake files written here.
"""
from __future__ import annotations

import dataclasses
import json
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
        ATR: 2.5, DAILY: 0, SECTOR: 2, RUNUP: 0.0, FLOOR: 0.25, SKIP: True, VETO: False,
        "HMM_REGIME_GATE_MODE": "size_down", "ENTRY_DECISION_LOG_ENABLED": True,
        "RULE_STUDY_AUTO_ADOPT_ENABLED": True,
    }.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(rfw, "_is_env_pinned", lambda key: False)
    alerts = []
    import alerting

    monkeypatch.setattr(alerting, "notify", lambda title, message, priority="default": alerts.append((title, message, priority)) or True)
    return alerts


@pytest.fixture
def alerts(live_control):
    return live_control


def _rd(name: str) -> Path:
    return Path(settings.OUTPUT_DIR) / "rule_studies" / name


def freeze(study_id: str, arm: str | None, verdicts: dict | None = None, **extra) -> Path:
    body = {
        "study_id": study_id,
        "recommended_arm": arm,
        "results": {a: {"verdict": v} for a, v in (verdicts or ({arm: "ADOPT"} if arm else {})).items()},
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


def freeze_sleeve(study_id: str, arm: str, contradicts, status: str = "frozen") -> Path:
    p = _rd(f"{study_id}_sleeve_read.json")
    p.write_text(json.dumps({"study_id": study_id, "status": status, "arms": {arm: {"sleeve_contradicts": contradicts}}}))
    return p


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
        assert rsp.ALLOWED_KEYS == frozenset({DAILY, SECTOR, RUNUP, ATR, FLOOR, VETO})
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


# ---------------------------------------------------------------------------
# Derivation of the one change
# ---------------------------------------------------------------------------


class TestDerive:
    @pytest.mark.parametrize("arm,key,value", [("B", ATR, 2.0), ("C", ATR, 3.5)])
    def test_s2_exit_arms(self, arm, key, value):
        ch, why = rsp.derive_change(get_study(S2), arm)
        assert why is None and (ch.key, ch.value, ch.control_value) == (key, value, 2.5)

    @pytest.mark.parametrize("arm,key,value,control", [
        ("B", SECTOR, 0, 2),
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
        profiles["B"] = dataclasses.replace(profiles["B"], max_runup_20d=0.10)  # sector off AND run-up on
        two = dataclasses.replace(st, entry_profiles=profiles)
        change, why = rsp.derive_change(two, "B")
        assert change is None and why.startswith("registry_arm_not_single_change")
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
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

    @pytest.mark.parametrize("arm,key,value", [
        ("B", SECTOR, 0), ("C", RUNUP, 0.10), ("D", FLOOR, 0.50),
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

    def test_acts_on_recommended_arm_only(self):
        # Another arm is ADOPT too, but the pre-registered recommendation is D.
        freeze(S3, "D", {"B": "ADOPT", "D": "ADOPT"})
        freeze_sleeve(S3, "D", None)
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
        monkeypatch.setattr(settings, DAILY, live_off)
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
        rfw.write_override(SECTOR, 2, actor="test")  # an override equal to control
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        assert run(S3).status == "applied"
        (row,) = rows()
        assert json.loads(row["override_before"]) == 2 and json.loads(row["value_before"]) == 2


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

    @pytest.mark.parametrize("val", [None, False])
    def test_none_and_false_do_not_veto(self, val):
        freeze(S3, "D")
        freeze_sleeve(S3, "D", val)
        assert run(S3).status == "applied"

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
        assert res.status == "applied" and store_flags() == {SECTOR: 0, ATR: 3.5}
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
        assert rsp.control_keys(get_study(S2)) == {ATR}
        assert rsp.control_keys(get_study(S3)) == {
            ATR, DAILY, SECTOR, RUNUP, FLOOR, VETO, SKIP, "HMM_REGIME_GATE_MODE"}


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
        assert run(S3).status == "applied" and store_flags() == {SECTOR: 0}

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

        rfw.write_override(SECTOR, 2, actor="operator")
        monkeypatch.setattr(RuleStudyPromotionStore, "finish_applied", lambda self, *a, **k: False)
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        res = run(S3)
        assert res.status == "failed" and "the write was undone" in res.reason
        assert store_flags() == {SECTOR: 2}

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
        kw = dict(study_id="x", arm="B", key=ATR, value_before="2.5", override_before=None,
                  value_after="2.0", read_path="p", read_sha256=None, sleeve_read_sha256=None, actor="t")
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
        st = RuleStudyPromotionStore(db_url=url)
        kw = dict(study_id="x", arm="B", key=ATR, value_before="2.5", override_before=None,
                  value_after="2.0", read_path="p", read_sha256=None, sleeve_read_sha256=None, actor="t")
        assert st.claim_slot(token="a", **kw) is not None
        assert st.claim_slot(token="b", **kw) is None
        with eng.connect() as c:
            names = {r[0] for r in c.execute(text("SELECT name FROM sqlite_master WHERE type='index'"))}
        assert "uq_rule_study_promotion_slot" in names and "uq_rule_study_promotion_terminal" not in names


# ---------------------------------------------------------------------------
# Contract: real frozen reads from execution/rule_study_read.py
# ---------------------------------------------------------------------------


class TestRealFrozenReads:
    """The reads are built and frozen by the real ``rule_study_read`` code on
    the fake ledgers ``tests/test_rule_study_report.py`` uses, so a renamed or
    reshaped field in a frozen read breaks this test, not production."""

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
        assert (res.arm, res.key, res.value_after) == ("B", SECTOR, 0) and store_flags() == {SECTOR: 0}

        s2 = get_study(S2)
        legs = R._cohort(R.SMALL, 24)
        read = rr.freeze_or_load_read(R.SMALL, rr.build_report(R.SMALL, legs, R._real(legs), R.TODAY))
        assert read["frozen_read_path"] == str(rr.frozen_read_path(s2)) and read["recommended_arm"] == "B"
        res = run(S2)
        assert res.status == "applied", res.reason
        assert store_flags() == {SECTOR: 0, ATR: 2.0}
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
        rfw.write_override(SECTOR, 2, actor="test")
        freeze(S3, "B")
        freeze_sleeve(S3, "B", False)
        pid = run(S3).promotion_id
        assert store_flags() == {SECTOR: 0}
        res = rsp.rollback(pid)
        assert res.status == "rolled_back"
        assert store_flags() == {SECTOR: 2} and settings.PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR == 2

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
        pid = RuleStudyPromotionStore().save_applied(
            study_id=S2, arm="B", key=ATR, value_before="2.0", override_before="2.0",
            value_after="2.0", read_path="p", read_sha256=None, sleeve_read_sha256=None, actor="t")
        res = rsp.rollback(pid)
        assert res.status == "refused" and res.reason.startswith("noop_restore") and not res.wrote
        assert store_flags() == {ATR: 2.0} and rsp.status_rows()[0]["status"] == "applied"

    def test_rollback_floor_with_the_production_default_none(self, monkeypatch, alerts):
        # Production: the paper floor setting is None and the live floor is
        # the shared HMM_BEAR_MIN_SIZE_MULTIPLIER.
        monkeypatch.setattr(settings, FLOOR, None)
        monkeypatch.setattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", 0.25)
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

    def test_rollback_runup_without_an_override_says_where_it_landed(self):
        # The control came only from this process (no store override, field
        # default 0.10): deleting the override cannot restore 0, and the
        # result says so instead of claiming a clean undo.
        freeze(S3, "C")
        freeze_sleeve(S3, "C", False)
        pid = run(S3).promotion_id
        rb = rsp.rollback(pid)
        assert rb.status == "rolled_back" and store_flags() == {}
        assert "not the recorded value before the promotion 0.0" in rb.reason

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

        st = RuleStudyPromotionStore()
        pid = st.save_applied(study_id="x", arm="B", key="PAPER_TRADING", value_before="true",
                              override_before=None, value_after="false", read_path="p",
                              read_sha256=None, sleeve_read_sha256=None, actor="t")
        res = rsp.rollback(pid)
        assert res.status == "refused" and "key_not_allowlisted" in res.reason


# ---------------------------------------------------------------------------
# Store and isolation
# ---------------------------------------------------------------------------


class TestStore:
    def test_default_store_is_isolated_in_tests(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        assert "isolated_rule_study_promotion" in str(RuleStudyPromotionStore().engine.url)

    def test_one_terminal_row_per_study(self):
        from sqlalchemy.exc import IntegrityError

        from data.rule_study_promotion_store import RuleStudyPromotionStore

        st = RuleStudyPromotionStore()
        kw = dict(study_id="x", arm="B", key=ATR, value_before="2.5", override_before=None,
                  value_after="2.0", read_path="p", read_sha256=None, sleeve_read_sha256=None, actor="t")
        st.save_applied(**kw)
        with pytest.raises(IntegrityError):
            st.save_applied(**kw)

    def test_columns(self):
        freeze_s2("B")
        run(S2)
        assert set(rows()[0]) == {
            "id", "study_id", "arm", "key", "value_before", "override_before", "value_after",
            "read_path", "read_sha256", "sleeve_read_sha256", "status", "reason", "actor",
            "attempts", "created_at", "updated_at",
        }

    def test_reads_degrade_when_table_missing(self):
        from data.rule_study_promotion_store import RuleStudyPromotionStore

        st = RuleStudyPromotionStore()
        assert st.list_rows() == [] and st.get(1) is None and st.terminal_row("x") is None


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
