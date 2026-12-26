"""Guard: no RiskContext builder lets an unbounded risk-increasing BUY through without a price.

Write-up: ``docs/known_issues/risk_gate_missing_price_asymmetry_2026_11.md``.

``PreTradeRiskGate.max_position_size_check`` treats the price two ways (pinned in ``TestGateAsymmetry``):

- **missing** from ``RiskContext.current_prices``: PASSES, "no market price — skipping";
- **NaN**: FAILS CLOSED for a risk-increasing BUY.

The operator decided on 2026-11-25 to pin the asymmetry rather than change the gate. Every production
builder was audited:

- the main paper path, the live MCP tool and the paper sleeves never hand the gate a risk-increasing BUY
  with a missing price;
- the one place that does is the real-money Robinhood queue. There a new-symbol BUY is deliberately
  unpriced and **notional-sized**: ``qty`` is null and ``target_notional`` is within the per-order cap. The
  share count comes from a live quote downstream, followed by Robinhood review and the operator's
  confirmation. ``TestRobinhoodQueueUnpricedBuyIsNotionalBounded`` pins both halves together.

``TestEveryRiskContextBuilderIsReviewed`` fails when a new production file builds a ``RiskContext``. The
person adding it must decide how that builder handles a BUY with no price, and record the decision in the
allowlist below.
"""
from __future__ import annotations

import ast
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

import pytest

from execution import queue_builder as qb
from execution.broker_base import AccountSnapshot, OrderIntent, OrderSide, PositionSnapshot
from execution.risk_gate import PreTradeRiskGate, RiskContext
from tests._repo_walk import iter_repo_files

REPO_ROOT = Path(__file__).resolve().parent.parent


def _intent(side: OrderSide, qty: float = 10.0, symbol: str = "AAPL") -> OrderIntent:
    return OrderIntent(strategy_id="main_pipeline", symbol=symbol, side=side, qty=qty)


def _ctx(prices: Dict[str, float], positions=None) -> RiskContext:
    return RiskContext(
        open_positions=positions or [],
        account=AccountSnapshot(equity=100_000.0, cash=100_000.0, buying_power=100_000.0),
        current_prices=prices,
    )


class TestGateAsymmetry:
    """Pins today's gate behaviour, so changing it is a deliberate, reviewed edit."""

    def test_missing_price_passes_a_buy(self):
        r = PreTradeRiskGate().max_position_size_check(_intent(OrderSide.BUY), _ctx({}))
        assert r.passed and "no market price" in r.reason

    def test_nan_price_fails_a_buy_closed(self):
        r = PreTradeRiskGate().max_position_size_check(
            _intent(OrderSide.BUY), _ctx({"AAPL": float("nan")}),
        )
        assert not r.passed and "not a finite number" in r.reason

    def test_finite_price_is_measured(self):
        gate = PreTradeRiskGate()
        # 10 shares at $100 = $1,000, far inside any default cap on $100k equity.
        assert gate.max_position_size_check(_intent(OrderSide.BUY), _ctx({"AAPL": 100.0})).passed
        # 10,000 shares at $100 = $1,000,000 > equity: blocked.
        big = gate.max_position_size_check(_intent(OrderSide.BUY, qty=10_000), _ctx({"AAPL": 100.0}))
        assert not big.passed

    def test_risk_reducing_sell_skips_regardless_of_price(self):
        held = [PositionSnapshot(symbol="AAPL", qty=10, avg_entry_price=90.0,
                                 market_value=1000.0, unrealized_pl=100.0)]
        for prices in ({}, {"AAPL": float("nan")}):
            r = PreTradeRiskGate().max_position_size_check(_intent(OrderSide.SELL), _ctx(prices, held))
            assert r.passed and "risk-reducing" in r.reason


@dataclass
class _Rec:
    symbol: str
    action: str
    conviction: float
    suggested_position_pct: float = 0.0
    strategy: str = "Momentum"
    rationale: str = "because"


@dataclass
class _Pos:
    symbol: str
    quantity: float
    average_cost: float
    current_price: float
    market_value: float
    unrealized_pl: float = 0.0


@dataclass
class _Snap:
    positions: Dict[str, _Pos]
    total_equity: float
    buying_power: float


@dataclass
class _RR:
    snapshot: _Snap
    recommendations: List[_Rec]


_RTH = datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc)  # a Tuesday, ~1pm ET


class TestRobinhoodQueueUnpricedBuyIsNotionalBounded:
    """The one builder that sends a risk-increasing BUY to the gate with no
    price. The skip is acceptable only because the intent is notional-sized
    and capped. If either half changes, this fails."""

    def test_unheld_buy_has_no_gate_price_and_is_notional_capped(self, monkeypatch):
        monkeypatch.setattr(qb, "_max_notional", lambda: 300.0)
        snap = _Snap({"NVDA": _Pos("NVDA", 10, 100.0, 120.0, 1200.0, 200.0)}, 10_000.0, 3000.0)

        # Half 1: the risk context carries no price for an unheld symbol, so
        # the position-size check skips it.
        ctx = qb._build_risk_context(snap, _RTH)
        assert "AAPL" not in ctx.current_prices
        assert ctx.current_prices.get("NVDA") == pytest.approx(120.0)  # held names are priced
        skip = PreTradeRiskGate().max_position_size_check(_intent(OrderSide.BUY), ctx)
        assert skip.passed and "no market price" in skip.reason

        # Half 2: the intent the queue emits is notional-sized and capped,
        # with no share count for anyone to act on blindly.
        rr = _RR(snap, [_Rec("AAPL", "BUY", 0.9, suggested_position_pct=0.05)])
        payload = qb.build_execution_queue(rr, mode="review", now=_RTH)
        intent = next(i for i in payload["intents"] if i["symbol"] == "AAPL")
        assert intent["side"] == "buy"
        assert intent["qty"] is None
        assert math.isfinite(intent["target_notional"])
        assert 0 < intent["target_notional"] <= 300.0  # 10,000 x 5% = 500, capped to 300


# Every production file that constructs RiskContext(...), with how it handles a
# risk-increasing BUY's price. Adding a file means reviewing that, here.
_REVIEWED_RISK_CONTEXT_BUILDERS = {
    "main_orchestrator.py":
        "paper pipeline: prices = to_numeric(final_df['Price']) for every symbol; an unpriced row is NaN, "
        "so the size check fails closed",
    "broker_live_execution_mcp.py":
        "live MCP confirm_live_trade: a failed quote is recorded as NaN (fails closed), never left out (#1471)",
    "execution/queue_builder.py":
        "Robinhood queue: unheld BUYs are deliberately unpriced and notional-sized/capped "
        "(TestRobinhoodQueueUnpricedBuyIsNotionalBounded)",
    "execution/forward_test_sleeves.py":
        "paper sleeve: a non-finite SPY price skips every plan before any order; missing only on exits",
    "execution/module_sleeves.py":
        "paper sleeve: an opening order needs a finite price before qty is computed; missing only on exits",
    "execution/rule_arm_sleeves.py":
        "paper sleeve: a non-finite quote is skipped before qty; missing only on exits",
    "execution/lab_sleeves.py":
        "paper-lab sleeve (lab ledger only): every order, buy or sell, needs a finite positive live "
        "quote before it is built (`skipped: no live quote`), so current_prices is never missing or NaN",
    "execution/agent_paper.py":
        "agent paper test (agent ledger only): a BUY with no finite live quote is skipped in both arms "
        "before its intent is built; an exit with no quote passes NaN",
    "execution/flatten_proposal.py":
        "flatten proposals emit SELLs only (risk-reducing: the size check skips)",
    "execution/regime_explainer.py":
        "macro-only probe of the regime checks (RiskContext(macro=...)); never submits an order",
}

# .claude / .gemini each nest a worktrees/ directory holding OTHER agents' full
# checkouts (possibly on other branches): scanning them reports their copies as
# unreviewed builders of this tree (#1490 hit it). Same list as
# scripts/measure_settings_census.py's _SKIP_DIRS for these two.
_EXCLUDED_DIRS = {".venv", "legacy", "tests", "node_modules", ".git", "webapp", ".claude", ".gemini"}


def _risk_context_builders(root: Path = REPO_ROOT) -> set:
    found = set()
    for path in iter_repo_files("*.py", root):
        rel = path.relative_to(root)
        if rel.parts[0] in _EXCLUDED_DIRS or rel.name == "Gravity AI Review Suite.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", None)
                if name == "RiskContext":
                    found.add(rel.as_posix())
                    break
    return found


class TestEveryRiskContextBuilderIsReviewed:
    @pytest.mark.repo_guard
    def test_no_unreviewed_builder(self):
        unreviewed = _risk_context_builders() - set(_REVIEWED_RISK_CONTEXT_BUILDERS)
        assert not unreviewed, (
            f"{sorted(unreviewed)} build a RiskContext. PreTradeRiskGate's position-size check PASSES a "
            "BUY whose price is missing and FAILS it on NaN: record a failed price as NaN, or bound the "
            "order another way, then add the file to _REVIEWED_RISK_CONTEXT_BUILDERS with the reason "
            "(docs/known_issues/risk_gate_missing_price_asymmetry_2026_11.md)."
        )

    @pytest.mark.repo_guard
    def test_no_stale_allowlist_entry(self):
        stale = set(_REVIEWED_RISK_CONTEXT_BUILDERS) - _risk_context_builders()
        assert not stale, f"{sorted(stale)} no longer build a RiskContext: remove or update the entry"


def test_scanner_skips_agent_worktrees(tmp_path):
    """A RiskContext builder inside .claude/worktrees (another agent's checkout)
    is not part of this tree and must not be reported; one in the tree is."""
    src = "from execution.risk_gate import RiskContext\nRiskContext()\n"
    (tmp_path / "execution").mkdir()
    (tmp_path / "execution" / "real_builder.py").write_text(src, encoding="utf-8")
    for nested in (".claude/worktrees/agent-x/execution", ".gemini/worktrees/agent-y/execution"):
        (tmp_path / nested).mkdir(parents=True)
        (tmp_path / nested / "copy_builder.py").write_text(src, encoding="utf-8")
    assert _risk_context_builders(tmp_path) == {"execution/real_builder.py"}
