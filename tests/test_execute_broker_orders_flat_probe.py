"""Flat probe sizing on the paper path: ``PAPER_PIPELINE_FLAT_PROBE_SIZING``
(rule study S6's adoption key; study automation D2 S6 PR 2,
``.claude/study_automation_d2_s6_implementation_plan.md`` section 3, operator
answer 4).

Pinned here:
* default False: orders are byte-identical to the Kelly / probe sizing
  (same intents, sizes, target_qty, client_order_ids and sizing_source);
* on: every BUY the live path would size (Kelly > 0, or the probe applies) is
  sized at ``probe_weight_for_row(row, PAPER_PIPELINE_PROBE_WEIGHT)``, under
  the same guards (regime scaling, Dual Momentum / meta-label / vol
  withholds) and the probe's ``MAX_PORTFOLIO_GROSS`` budget; logged as
  ``sizing_source="flat_probe"`` on the decision row and entry snapshot;
* the probe unavailable for the cycle (setting 0, unknown closed-trade count,
  no equity) -> ``flat_probe_unavailable``, never the Kelly weight;
* the advisory path and the Robinhood queue never read the key (AST check)
  and build the same queue with it on or off.

Offline: the MockBroker stack of ``tests/test_execute_broker_orders.py``.
"""
from __future__ import annotations

import ast
import asyncio
import json
import pathlib

import pytest

from tests._repo_walk import iter_repo_files

import main_orchestrator
from data.entry_decision_store import EntryDecisionStore
from tests.test_execute_broker_orders import (
    MockBroker,
    _install_fmp_paper_stack,
    _make_ts_store,
    _probe_df,
    _probe_on,
)

KEY = "PAPER_PIPELINE_FLAT_PROBE_SIZING"
_REPO = pathlib.Path(__file__).resolve().parent.parent


def _flat(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(main_orchestrator.settings, KEY, on, raising=False)


def _run(df, **kw):
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False, **kw))


def _fields(intents):
    return [(i.strategy_id, i.symbol, i.side, i.qty, i.target_qty, i.order_type, i.priority, i.limit_price,
             i.time_in_force, i.dry_run, i.client_order_id,
             json.loads(i.decision_context["key_indicators_json"])["sizing_source"]
             if i.decision_context else None)
            for i in intents]


def _mixed_df():
    return _probe_df([
        {"Symbol": "KEL", "Action Signal": "BUY", "Price": 10.0, "Kelly Target": 0.03,
         "Kelly_Target_Post_Regime": 0.04},
        {"Symbol": "PRB", "Action Signal": "BUY", "Price": 20.0},
        {"Symbol": "HLF", "Action Signal": "BUY", "Price": 10.0, "Kelly Target": 0.02, "Regime_Multiplier": 0.5},
        {"Symbol": "NAN", "Action Signal": "BUY", "Price": 10.0, "Kelly Target": float("nan")},
        {"Symbol": "HLD", "Action Signal": "HOLD", "Price": 10.0, "Kelly Target": 0.05},
    ])


def _cycle(monkeypatch, *, flat, closed=0, weight=0.01):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, weight=weight, closed=closed)
    if flat is not None:
        _flat(monkeypatch, flat)
    _run(_mixed_df())
    return broker.submitted


def test_the_key_defaults_off():
    from settings import Settings

    assert Settings.model_fields[KEY].default is False
    assert "PAPER ONLY" in (Settings.model_fields[KEY].description or "")


@pytest.mark.parametrize("closed", [0, 40])
def test_off_is_identical_to_todays_sizing(monkeypatch, closed):
    with monkeypatch.context() as m:
        default = _cycle(m, flat=None, closed=closed)
    off = _cycle(monkeypatch, flat=False, closed=closed)
    assert _fields(off) == _fields(default)
    # Today's rules, spelled out: Kelly where positive, else the probe.
    got = {i.symbol: (i.qty, i.target_qty) for i in off}
    assert got["KEL"] == (pytest.approx(300.0), pytest.approx(400.0))  # 3% at $10; target from post-regime 4%
    assert got["PRB"][0] == pytest.approx(50.0)  # probe 1% at $20
    assert got["HLF"][0] == pytest.approx(200.0)  # Kelly 2% (the regime already priced into the Target)
    assert "NAN" not in got and "HLD" not in got
    src = {f[1]: f[-1] for f in _fields(off)}
    assert src == {"KEL": "kelly", "PRB": "probe_floor" if closed >= 30 else "probe", "HLF": "kelly"}


@pytest.mark.parametrize("closed", [0, 40])
def test_on_sizes_every_sizable_buy_at_the_probe(monkeypatch, closed):
    on = _cycle(monkeypatch, flat=True, closed=closed)
    got = {i.symbol: (i.qty, i.target_qty) for i in on}
    assert got["KEL"] == (pytest.approx(100.0), pytest.approx(100.0))  # 1% at $10, target = the probe
    assert got["PRB"][0] == pytest.approx(50.0)
    assert got["HLF"][0] == pytest.approx(50.0)  # probe x min(regime 0.5, 1) at $10
    assert "NAN" not in got and "HLD" not in got  # live never sizes them: neither does flat
    assert {f[1]: f[-1] for f in _fields(on)} == {"KEL": "flat_probe", "PRB": "flat_probe", "HLF": "flat_probe"}
    ctx = {i.symbol: i.decision_context for i in on}
    assert ctx["KEL"]["provenance_tag"] == "main_pipeline:flat_probe"
    assert json.loads(ctx["KEL"]["key_indicators_json"])["effective_weight"] == pytest.approx(0.01)


def test_on_past_cold_start_with_the_floor_off_sizes_only_kelly_buys(monkeypatch):
    # Live would size only the Kelly > 0 names (the probe is off): flat sizes
    # exactly those, at the probe.
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, closed=40)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_FLOOR_AFTER_KELLY", False, raising=False)
    _flat(monkeypatch, True)
    _run(_mixed_df())
    assert {i.symbol: i.qty for i in broker.submitted} == {"KEL": pytest.approx(100.0), "HLF": pytest.approx(50.0)}


def test_on_spends_the_probe_gross_budget(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, weight=0.05)
    monkeypatch.setattr(main_orchestrator.settings, "MAX_PORTFOLIO_GROSS", 0.12, raising=False)
    _flat(monkeypatch, True)
    df = _probe_df([{"Symbol": s, "Action Signal": "BUY", "Price": 10.0, "Kelly Target": 0.04}
                    for s in ("A", "B", "C")])
    _run(df)
    assert [o.symbol for o in broker.submitted] == ["A", "B"]  # 0.05 + 0.05; a third would exceed 0.12


@pytest.mark.parametrize("col,val", [("Regime_Multiplier", 0.0), ("Meta_Label_Composite", 0.0),
                                     ("GARCH_Vol", float("nan"))])
def test_on_keeps_the_probe_withholds_for_kelly_buys(monkeypatch, col, val):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch)
    _flat(monkeypatch, True)
    _run(_probe_df([{"Symbol": "KEL", "Action Signal": "BUY", "Price": 10.0, "Kelly Target": 0.03, col: val}]))
    assert broker.submitted == []  # never falls back to the Kelly weight


def test_on_with_the_probe_unavailable_skips_fail_closed(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    tel = _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    monkeypatch.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.01, raising=False)
    import data.paper_account_store as pas

    def _boom(self, sid):
        raise RuntimeError("db locked")

    monkeypatch.setattr(pas.PaperAccountStore, "count_closed_trades", _boom)
    _flat(monkeypatch, True)
    _run(_mixed_df())
    assert broker.submitted == []
    assert "UNAVAILABLE this cycle" in str(tel.info.call_args_list)


def test_on_with_probe_weight_zero_skips_every_buy(monkeypatch):
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch, weight=0.0)
    _flat(monkeypatch, True)
    _run(_mixed_df())
    assert broker.submitted == []


def test_decision_rows_log_flat_probe_and_the_unavailable_skip(monkeypatch):
    monkeypatch.setattr(main_orchestrator.settings, "ENTRY_DECISION_LOG_ENABLED", True, raising=False)
    broker = MockBroker(equity=100_000.0)
    _install_fmp_paper_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(), market_open=True)
    _probe_on(monkeypatch)
    _flat(monkeypatch, True)
    _run(_mixed_df(), may_persist=lambda: True, cycle_id="cyc-flat")
    rows = EntryDecisionStore().read_frame()
    kel = rows[rows["symbol"] == "KEL"].iloc[0]
    assert (kel["outcome"], kel["sizing_source"]) == ("taken", "flat_probe")
    assert kel["effective_weight"] == pytest.approx(0.01)
    assert kel["kelly_target"] == pytest.approx(0.03)  # the row's raw Kelly Target, unchanged

    with monkeypatch.context() as m:
        m.setattr(main_orchestrator.settings, "PAPER_PIPELINE_PROBE_WEIGHT", 0.0, raising=False)
        broker2 = MockBroker(equity=100_000.0)
        _install_fmp_paper_stack(m, broker=broker2, ts_store=_make_ts_store(), market_open=True)
        _run(_probe_df([{"Symbol": "ZZZ", "Action Signal": "BUY", "Price": 10.0, "Kelly Target": 0.03}]),
             may_persist=lambda: True, cycle_id="cyc-flat-2")
        assert broker2.submitted == []
    rows = EntryDecisionStore().read_frame()
    z = rows[rows["symbol"] == "ZZZ"].iloc[0]
    assert (z["outcome"], z["reason"]) == ("skipped", "flat_probe_unavailable")


def test_would_be_weight_follows_flat_sizing():
    row = {"Regime_Multiplier": 0.5, "GARCH_Vol": 0.25, "Meta_Label_Composite": 1.0,
           "DualMomentum_Signal": "disabled"}
    assert main_orchestrator._would_be_weight(row, 0.03, 0.01) == pytest.approx(0.03)
    assert main_orchestrator._would_be_weight(row, 0.03, 0.01, 0.01) == pytest.approx(0.005)
    assert main_orchestrator._would_be_weight(row, 0.0, 0.0, 0.01) is None  # live would not size it
    assert main_orchestrator._would_be_weight(row, 0.03, 0.01, 0.0) is None  # flat unavailable
    assert main_orchestrator._would_be_weight(row, float("nan"), 0.01, 0.01) is None


# -- the advisory path and the Robinhood queue never read it ----------------------------

#: The only modules that may name the key: the setting, the GUI allowlist and
#: keyset, the paper path and the promotion that writes it; the rule-study
#: registry, read and report name it in docstrings / the adoption note only.
_ALLOWED_READERS = {"settings.py", "settings_keysets.py", "shared/env_io.py", "main_orchestrator.py",
                    "execution/rule_study_promotion.py", "execution/rule_study_read.py",
                    "execution/rule_studies.py", "scripts/rule_study_report.py",
                    # Disclosure only: the paper-rules validation owner lists the key as
                    # not replayed (audit group D, w217); it never sizes anything.
                    "execution/validation_owner.py"}


@pytest.mark.repo_guard
def test_only_the_paper_path_and_its_writers_name_the_key():
    named = set()
    for path in iter_repo_files("*.py", _REPO):
        rel = path.relative_to(_REPO).as_posix()
        if rel.startswith(("tests/", "legacy/", ".venv/", "node_modules/")) or "/node_modules/" in rel:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if KEY in text:
            named.add(rel)
    assert named <= _ALLOWED_READERS, named - _ALLOWED_READERS
    for rel in ("execution/queue_builder.py", "engine/advisory.py", "sizing/position_sizer.py",
                "sizing/kelly.py", "strategy_engine.py"):
        tree = ast.parse((_REPO / rel).read_text(encoding="utf-8"))
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert KEY not in names, rel


def test_the_robinhood_queue_is_the_same_with_the_key_on(monkeypatch):
    from tests.test_queue_builder import _RTH, _Rec, _rr

    from execution import queue_builder as qb

    monkeypatch.setattr(qb, "_max_notional", lambda: 5000.0)
    rr = _rr([_Rec("AAPL", "BUY", 0.9, suggested_position_pct=4.0), _Rec("NVDA", "SELL", 0.9)])

    def _strip(p):
        p = dict(p)
        for k in ("generated_at", "built_at", "now"):
            p.pop(k, None)
        return json.dumps(p, sort_keys=True, default=str)

    with monkeypatch.context() as m:
        m.setattr(main_orchestrator.settings, KEY, False, raising=False)
        off = qb.build_execution_queue(rr, mode="review", now=_RTH, side_effects=False)
    monkeypatch.setattr(main_orchestrator.settings, KEY, True, raising=False)
    on = qb.build_execution_queue(rr, mode="review", now=_RTH, side_effects=False)
    assert _strip(on) == _strip(off)
    assert any(i.get("side") in ("buy", "BUY") for i in on["intents"])

