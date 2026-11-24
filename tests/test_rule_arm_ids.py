"""Rule-arm (A/B/C exit-rule study) strategy ids and their isolation from main_pipeline."""
from __future__ import annotations

import pytest

from execution.rule_arm_ids import (
    MAX_RULE_ARM_ID_LEN,
    RULE_ARM_PREFIX,
    experiment_arm_tag,
    is_rule_arm_strategy,
    parse_rule_arm_id,
    rule_arm_id,
)

SID = "rulearm/s2_atr_stop/B"


def test_round_trip():
    assert rule_arm_id("s2_atr_stop", "B") == SID
    assert SID.startswith(RULE_ARM_PREFIX)
    assert parse_rule_arm_id(SID) == ("s2_atr_stop", "B")
    assert is_rule_arm_strategy(SID)
    assert experiment_arm_tag("s2_atr_stop", "C") == "s2_atr_stop:C"


@pytest.mark.parametrize("study,arm", [
    ("S2", "B"), ("2s", "B"), ("", "B"), ("s2-x", "B"), ("s2", "b"), ("s2", "BB"),
    ("s2", ""), (None, "B"), ("s2", None), ("a" * 60, "B"),
])
def test_invalid_ids_raise(study, arm):
    with pytest.raises(ValueError):
        rule_arm_id(study, arm)
    if len(study or "") < 60:
        with pytest.raises(ValueError):
            experiment_arm_tag(study, arm)


def test_length_limit():
    study = "a" * (MAX_RULE_ARM_ID_LEN - len(RULE_ARM_PREFIX) - 2)
    assert len(rule_arm_id(study, "A")) == MAX_RULE_ARM_ID_LEN
    with pytest.raises(ValueError):
        rule_arm_id(study + "a", "A")


@pytest.mark.parametrize("sid", [
    None, "", "main_pipeline", "module/momentum", "rulearm/", "rulearm/s2", "rulearm/s2/",
    "rulearm/s2/b", "rulearm/s2/AB", "rulearm/S2/A", "rulearm/s2/A/x", 42,
])
def test_non_rule_arm_ids_parse_to_none(sid):
    assert parse_rule_arm_id(sid) is None
    assert not is_rule_arm_strategy(sid)


def test_is_paper_sleeve_strategy_covers_rule_arms():
    from execution.module_sleeve_ids import is_paper_sleeve_strategy

    assert is_paper_sleeve_strategy(SID)
    assert is_paper_sleeve_strategy("module/momentum")
    assert not is_paper_sleeve_strategy("main_pipeline")


def test_bridge_exclusion_reason_for_rule_arm():
    from data.paper_account_store import PaperAccountStore

    class _Pos:
        strategy_id = SID
        symbol = "AAA"

    reason = PaperAccountStore._bridge_exclusion_reason(_Pos())
    assert reason and "rule-arm" in reason and "Kelly" in reason


def test_rule_arm_trades_never_reach_the_transactions_ledger(monkeypatch):
    from data.paper_account_store import PaperAccountStore
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
    store = PaperAccountStore("sqlite:///:memory:")
    assert store.apply_fill(client_order_id="r1", symbol="AAA", side="buy", qty=2.0,
                            fill_price=50.0, strategy_id=SID)
    assert store.apply_fill(client_order_id="r2", symbol="AAA", side="sell", qty=2.0,
                            fill_price=55.0, strategy_id=SID)
    [trade] = store.get_full_closed_trades()
    assert trade["strategy_id"] == SID and trade.get("bridge_status") != "bridged"
    if store._transactions_store is not None:
        assert store._transactions_store.closed_trades_df().empty


def test_family_of_rule_arm():
    from pilots.paper_outcomes import family_of

    assert family_of(SID) == "rule_arm"
    assert family_of("main_pipeline") == "main_pipeline"
    assert family_of("module/momentum") == "module_sleeve"


def test_freeze_count_ignores_rule_arm_trades():
    from scripts.feature_freeze_status import pipeline_owned

    closed = [
        {"strategy_id": "main_pipeline", "symbol": "AAA", "trade_id": 1,
         "entry_ts": "2026-11-20T15:00:00"},
        {"strategy_id": SID, "symbol": "BBB", "trade_id": 2, "entry_ts": "2026-11-20T15:00:00"},
    ]
    counted, excluded = pipeline_owned(closed)
    assert [t["symbol"] for t in counted] == ["AAA"]
    assert excluded == []


def test_rule_arm_is_not_a_model_strategy():
    from execution.model_trade_policy import is_model_strategy

    assert not is_model_strategy(SID)
