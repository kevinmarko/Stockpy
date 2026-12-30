import asyncio
import pytest
import json
from unittest.mock import patch, MagicMock, AsyncMock

from execution.broker_base import (
    AccountSnapshot,
    OrderIntent,
    OrderSide,
    OrderType,
    OrderStatus,
    OrderResult,
    PositionSnapshot,
)
from execution.live_trade_proposals_store import LiveTradeProposalStore
from data.robinhood_portfolio import AccountSnapshot as RHAccountSnapshot, PortfolioPosition
from settings import settings


@pytest.fixture
def anyio_backend():
    return "asyncio"


from broker_live_execution_mcp import (
    execute_live_trade,
    confirm_live_trade,
    cancel_order,
    get_live_positions,
    _rate_limiter,
)


@pytest.fixture(autouse=True)
def reset_state(tmp_path, monkeypatch):
    """Every test gets: (1) a fresh, isolated live_trade_proposals DB (a
    tmp_path-backed SQLite file -- NOT :memory:, since execute_live_trade /
    confirm_live_trade each construct their own LiveTradeProposalStore()
    instance and :memory: would give each construction its own empty DB);
    (2) a full rate-limiter bucket; (3) LIVE_TRADE_EXECUTION_ENABLED defaulted
    True so existing/new tests don't have to opt in individually -- the
    dedicated disabled-flag test below flips it back off."""
    db_url = f"sqlite:///{tmp_path / 'live_trade_proposals.db'}"
    monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    monkeypatch.setattr(settings, "LIVE_TRADE_EXECUTION_ENABLED", True)
    _rate_limiter.tokens = _rate_limiter.capacity
    yield


def _store() -> LiveTradeProposalStore:
    return LiveTradeProposalStore(db_url=settings.DATABASE_URL)


# ---------------------------------------------------------------------------
# execute_live_trade
# ---------------------------------------------------------------------------


def test_execute_live_trade_returns_token_and_creates_pending_proposal():
    result = execute_live_trade("AAPL", "buy", 10.0, "market")
    data = json.loads(result)
    assert data["status"] == "pending_confirmation"
    assert "confirmation_token" in data
    assert data["details"]["symbol"] == "AAPL"
    assert data["details"]["qty"] == 10.0
    assert "operator" in data["message"].lower() or "approve" in data["message"].lower()

    token = data["confirmation_token"]
    proposal = _store().get_by_token(token)
    assert proposal is not None
    assert proposal.status == "pending_approval"
    assert proposal.symbol == "AAPL"
    assert proposal.side == "buy"


def test_execute_live_trade_disabled_returns_honest_message_and_creates_no_proposal(monkeypatch):
    monkeypatch.setattr(settings, "LIVE_TRADE_EXECUTION_ENABLED", False)

    result = execute_live_trade("AAPL", "buy", 10.0, "market")
    data = json.loads(result)

    assert data["status"] == "error"
    assert "disabled" in data["message"].lower()
    assert "confirmation_token" not in data

    # No proposal of any kind was created.
    assert _store().get_pending(limit=10) == []


def test_execute_live_trade_never_calls_the_broker():
    """A happy-path execute_live_trade call creates a proposal and must never
    touch the broker -- it only proposes, it never executes."""
    mock_broker = AsyncMock()
    with patch("broker_live_execution_mcp._get_broker", return_value=mock_broker):
        result = execute_live_trade("AAPL", "buy", 10.0, "market")
        data = json.loads(result)

    assert data["status"] == "pending_confirmation"
    mock_broker.submit_order.assert_not_called()
    assert not mock_broker.method_calls


def test_execute_live_trade_sends_notification_best_effort():
    with patch("observability.alerts.send_alert") as mock_alert:
        result = execute_live_trade("AAPL", "buy", 10.0, "market")
    data = json.loads(result)
    assert data["status"] == "pending_confirmation"
    mock_alert.assert_called_once()
    args, _ = mock_alert.call_args
    assert args[0] == "WARNING"
    assert data["confirmation_token"] in args[1]


def test_execute_live_trade_notification_failure_does_not_block_proposal_creation():
    with patch("observability.alerts.send_alert", side_effect=RuntimeError("webhook down")):
        result = execute_live_trade("AAPL", "buy", 10.0, "market")
    data = json.loads(result)
    assert data["status"] == "pending_confirmation"
    assert _store().get_by_token(data["confirmation_token"]) is not None


# ---------------------------------------------------------------------------
# confirm_live_trade -- LIVE_TRADE_EXECUTION_ENABLED is a genuine kill switch
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_confirm_live_trade_disabled_refuses_an_already_approved_proposal(monkeypatch):
    """The flag must be re-checked at confirm time, not just at proposal
    creation -- otherwise flipping it off after a proposal is already
    approved does nothing to stop it from executing."""
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    monkeypatch.setattr(settings, "LIVE_TRADE_EXECUTION_ENABLED", False)

    with patch("broker_live_execution_mcp.OrderManager") as mock_om_cls:
        result = await confirm_live_trade(token)

    data = json.loads(result)
    assert data["status"] == "error"
    assert "disabled" in data["message"].lower()
    mock_om_cls.assert_not_called()

    # The approved proposal is untouched -- still approved, not consumed.
    assert store.get_by_token(token).status == "approved"


# ---------------------------------------------------------------------------
# confirm_live_trade -- the double-submission race (claim_for_execution)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_confirm_live_trade_concurrent_calls_only_submit_once():
    """The core regression test for the double-submission race: two
    concurrent confirm_live_trade calls for the same approved proposal must
    result in exactly ONE broker submission, not two. Before
    claim_for_execution existed, both calls could read status=="approved"
    before either wrote back a change."""
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    mock_broker = AsyncMock()
    mock_broker.get_open_positions.return_value = []
    mock_broker.get_account.return_value = AccountSnapshot(equity=1_000_000.0, cash=1_000_000.0, buying_power=1_000_000.0)
    mock_broker.submit_order.return_value = OrderResult(
        client_order_id="", broker_order_id="mock-order-1", status=OrderStatus.ACCEPTED,
    )
    mock_quote = MagicMock()
    mock_quote.price = 150.0

    with patch("broker_live_execution_mcp._get_broker", return_value=mock_broker), \
         patch("data.market_data.get_provider") as mock_get_provider, \
         patch.object(settings, "RISK_GATE_ENFORCE_MARKET_HOURS", False):
        mock_get_provider.return_value.get_latest_quote.return_value = mock_quote

        results = await asyncio.gather(
            confirm_live_trade(token), confirm_live_trade(token)
        )

    datas = [json.loads(r) for r in results]
    statuses = sorted(d["status"] for d in datas)
    # Exactly one call succeeds; the other loses the claim race.
    assert statuses == ["error", "success"]
    mock_broker.submit_order.assert_awaited_once()
    assert store.get_by_token(token).status == "executed"


@pytest.mark.anyio
async def test_claim_race_loser_reports_honest_message_not_a_false_pending():
    """The losing side of the race must not report a misleading status --
    confirm this explicitly rather than only checking the aggregate outcome
    above."""
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)
    assert store.claim_for_execution(token) is True  # simulate another call winning first

    with patch("broker_live_execution_mcp.OrderManager") as mock_om_cls:
        result = await confirm_live_trade(token)

    data = json.loads(result)
    assert data["status"] == "error"
    assert "executing" in data["message"] or "not yet executable" in data["message"].lower()
    mock_om_cls.assert_not_called()


# ---------------------------------------------------------------------------
# confirm_live_trade -- status-gated enforcement
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_confirm_live_trade_pending_approval_is_not_executable():
    token = _store().create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")

    with patch("broker_live_execution_mcp.OrderManager") as mock_om_cls:
        result = await confirm_live_trade(token)

    data = json.loads(result)
    assert data["status"] == "error"
    assert "not yet executable" in data["message"].lower()
    assert "pending_approval" in data["message"]
    mock_om_cls.assert_not_called()

    # Status is untouched by the failed confirm attempt.
    assert _store().get_by_token(token).status == "pending_approval"


@pytest.mark.anyio
async def test_confirm_live_trade_rejected_is_not_executable():
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.reject_proposal(token)

    with patch("broker_live_execution_mcp.OrderManager") as mock_om_cls:
        result = await confirm_live_trade(token)

    data = json.loads(result)
    assert data["status"] == "error"
    assert "not yet executable" in data["message"].lower()
    assert "rejected" in data["message"]
    mock_om_cls.assert_not_called()


@pytest.mark.anyio
async def test_confirm_live_trade_expired_is_not_executable():
    from datetime import datetime, timedelta, timezone
    from execution.live_trade_proposals_store import LiveTradeProposal

    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    with store.Session() as session:
        row = session.query(LiveTradeProposal).filter_by(token=token).first()
        row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
        session.commit()

    with patch("broker_live_execution_mcp.OrderManager") as mock_om_cls:
        result = await confirm_live_trade(token)

    data = json.loads(result)
    assert data["status"] == "error"
    assert "not yet executable" in data["message"].lower()
    assert "expired" in data["message"]
    mock_om_cls.assert_not_called()


@pytest.mark.anyio
async def test_confirm_live_trade_unrecognized_token_error_shape():
    result = await confirm_live_trade("does-not-exist")
    data = json.loads(result)
    assert data["status"] == "error"
    assert "invalid or expired confirmation_token" in data["message"].lower()


# ---------------------------------------------------------------------------
# confirm_live_trade -- approved proposal actually executes
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_confirm_live_trade_approved_executes_and_marks_executed():
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    mock_om = AsyncMock()
    mock_om.submit_order_with_idempotency.return_value = OrderResult(
        client_order_id="client-123",
        status=OrderStatus.ACCEPTED,
        broker_order_id="broker-123",
    )

    with patch("broker_live_execution_mcp.OrderManager", return_value=mock_om), \
         patch("broker_live_execution_mcp._get_broker", return_value=AsyncMock()):
        result = await confirm_live_trade(token)
        data = json.loads(result)

    assert data["status"] == "success"
    assert data["broker_order_id"] == "broker-123"
    assert data["order_status"] == "accepted"

    assert mock_om.submit_order_with_idempotency.await_count == 1
    _, kwargs = mock_om.submit_order_with_idempotency.await_args
    assert kwargs.get("risk_context") is not None

    row = store.get_by_token(token)
    assert row.status == "executed"
    assert row.broker_order_id == "broker-123"


@pytest.mark.anyio
async def test_confirm_live_trade_approved_broker_error_marks_failed():
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    mock_om = AsyncMock()
    mock_om.submit_order_with_idempotency.return_value = OrderResult(
        client_order_id="client-123",
        broker_order_id=None,
        status=OrderStatus.ERROR,
        error_message="broker rejected the order",
    )

    with patch("broker_live_execution_mcp.OrderManager", return_value=mock_om), \
         patch("broker_live_execution_mcp._get_broker", return_value=AsyncMock()):
        result = await confirm_live_trade(token)
        data = json.loads(result)

    assert data["status"] == "error"
    assert data["message"] == "broker rejected the order"

    row = store.get_by_token(token)
    assert row.status == "failed"
    assert row.error_message == "broker rejected the order"


@pytest.mark.anyio
async def test_confirm_live_trade_duplicate_call_on_executed_proposal_is_idempotent():
    """A second confirm_live_trade call against an already-executed proposal
    must not re-submit to the broker -- its status is now 'executed', so the
    status-gate naturally routes it into the 'not yet executable' branch.
    This IS the idempotency guarantee for this new code path (distinct from
    OrderManager's own client_order_id dedup at the broker layer)."""
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    mock_om = AsyncMock()
    mock_om.submit_order_with_idempotency.return_value = OrderResult(
        client_order_id="client-123",
        status=OrderStatus.ACCEPTED,
        broker_order_id="broker-123",
    )

    with patch("broker_live_execution_mcp.OrderManager", return_value=mock_om), \
         patch("broker_live_execution_mcp._get_broker", return_value=AsyncMock()):
        first = json.loads(await confirm_live_trade(token))
        assert first["status"] == "success"
        assert mock_om.submit_order_with_idempotency.await_count == 1

        second = json.loads(await confirm_live_trade(token))

    assert second["status"] == "error"
    assert "not yet executable" in second["message"].lower()
    assert "executed" in second["message"]
    # The broker was never called a second time.
    assert mock_om.submit_order_with_idempotency.await_count == 1


def test_rate_limiter_blocks():
    # Consume all tokens
    for _ in range(5):
        assert _rate_limiter.consume() == True

    # 6th should fail
    assert _rate_limiter.consume() == False

    result = execute_live_trade("AAPL", "buy", 10.0)
    data = json.loads(result)
    assert data["status"] == "error"
    assert "Rate limit exceeded" in data["message"]


@pytest.mark.anyio
async def test_cancel_order():
    mock_broker = AsyncMock()
    mock_broker.cancel_order.return_value = True

    with patch("broker_live_execution_mcp._get_broker", return_value=mock_broker):
        result = await cancel_order("broker-123")
        data = json.loads(result)
        assert data["status"] == "success"


# ---------------------------------------------------------------------------
# get_live_positions() -- regression coverage for the dict-iteration bug.
#
# AccountSnapshot.positions is dict[symbol -> PortfolioPosition] (see
# data/robinhood_portfolio.py). The old code did `for p in positions:`,
# which iterates the dict's string KEYS, then called `.symbol`/`.qty` on
# those strings -- an immediate AttributeError on any account with real
# holdings. This fixture uses the REAL AccountSnapshot/PortfolioPosition
# dataclasses (not a MagicMock standing in for arbitrary attributes) so the
# test would have failed under the old code.
# ---------------------------------------------------------------------------

def _real_multi_position_snapshot() -> RHAccountSnapshot:
    from datetime import datetime, timezone

    positions = {
        "AAPL": PortfolioPosition(
            symbol="AAPL",
            quantity=10.0,
            average_cost=100.0,
            current_price=150.0,
            market_value=1500.0,
            unrealized_pl=500.0,
            unrealized_pl_pct=50.0,
            dividends_received=12.5,
            name="Apple Inc.",
        ),
        "MSFT": PortfolioPosition(
            symbol="MSFT",
            quantity=4.0,
            average_cost=300.0,
            current_price=320.0,
            market_value=1280.0,
            unrealized_pl=80.0,
            unrealized_pl_pct=6.67,
            dividends_received=3.0,
            name="Microsoft Corp.",
        ),
    }
    return RHAccountSnapshot(
        positions=positions,
        buying_power=5000.0,
        total_equity=12000.0,
        total_dividends=15.5,
        fetched_at=datetime.now(timezone.utc),
    )


def test_get_live_positions_multi_position_real_snapshot():
    """Would have raised AttributeError under the pre-fix `for p in positions:`
    dict-key iteration bug -- now returns correctly-mapped position rows."""
    snapshot = _real_multi_position_snapshot()

    with patch("data.historical_store.HistoricalStore") as mock_store:
        mock_store.return_value.latest_account_snapshot.return_value = snapshot

        result = get_live_positions()
        data = json.loads(result)

    assert data["status"] == "success"
    assert data["total_equity"] == 12000.0
    assert data["buying_power"] == 5000.0
    assert len(data["positions"]) == 2

    by_symbol = {p["symbol"]: p for p in data["positions"]}
    assert by_symbol["AAPL"]["quantity"] == 10.0
    assert by_symbol["AAPL"]["market_value"] == 1500.0
    assert by_symbol["AAPL"]["unrealized_pl"] == 500.0
    assert by_symbol["MSFT"]["quantity"] == 4.0


def test_get_live_positions_unpriced_holding_is_null_not_a_crash():
    """An unpriced Robinhood holding carries market_value / unrealized_pl =
    None (robinhood_portfolio.position_values). float(None) used to raise and
    fail the whole read; the priced holding must still come through and the
    unpriced one reports null, never a fabricated 0.0."""
    snapshot = _real_multi_position_snapshot()
    snapshot.positions["ZZZ"] = PortfolioPosition(
        symbol="ZZZ",
        quantity=5.0,
        average_cost=20.0,
        current_price=None,
        market_value=None,
        unrealized_pl=None,
        unrealized_pl_pct=None,
        dividends_received=0.0,
        name="Unpriced Co.",
    )
    with patch("data.historical_store.HistoricalStore") as mock_store:
        mock_store.return_value.latest_account_snapshot.return_value = snapshot
        data = json.loads(get_live_positions())

    assert data["status"] == "success"
    by_symbol = {p["symbol"]: p for p in data["positions"]}
    assert by_symbol["ZZZ"]["quantity"] == 5.0
    assert by_symbol["ZZZ"]["market_value"] is None
    assert by_symbol["ZZZ"]["unrealized_pl"] is None
    assert by_symbol["AAPL"]["market_value"] == 1500.0


def test_get_live_positions_empty_snapshot():
    snapshot = RHAccountSnapshot(
        positions={},
        buying_power=1000.0,
        total_equity=1000.0,
        total_dividends=0.0,
        fetched_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    with patch("data.historical_store.HistoricalStore") as mock_store:
        mock_store.return_value.latest_account_snapshot.return_value = snapshot
        result = get_live_positions()
        data = json.loads(result)

    assert data["status"] == "success"
    assert data["positions"] == []
    assert data["total_equity"] == 1000.0


def test_get_live_positions_no_snapshot():
    with patch("data.historical_store.HistoricalStore") as mock_store:
        mock_store.return_value.latest_account_snapshot.return_value = None
        result = get_live_positions()
        data = json.loads(result)

    assert data["status"] == "error"


# ---------------------------------------------------------------------------
# confirm_live_trade() -- regression coverage for the silently-skipped
# pre-trade risk gate. Uses the REAL OrderManager + REAL PreTradeRiskGate
# (neither is mocked here) against a mocked broker, so the only thing under
# test is whether a genuine RiskContext reaches the gate. A position whose
# notional exceeds account equity trips `max_position_size_check` under the
# gate's default settings (MAX_POSITION_WEIGHT=1.0, i.e. 100% of equity) --
# before this fix, no RiskContext was ever built or passed, so this same
# order would have silently gone through to broker.submit_order.
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_confirm_live_trade_blocked_by_real_risk_gate():
    store = _store()
    token = store.create_proposal(symbol="AAPL", side="buy", qty=100.0, order_type="market")
    store.approve_proposal(token)

    mock_broker = AsyncMock()
    mock_broker.get_open_positions.return_value = []
    mock_broker.get_account.return_value = AccountSnapshot(
        equity=1000.0, cash=1000.0, buying_power=1000.0
    )
    # submit_order must NEVER be reached -- the risk gate should block first.
    mock_broker.submit_order = AsyncMock(
        side_effect=AssertionError("broker.submit_order should not have been called")
    )

    mock_quote = MagicMock()
    mock_quote.price = 500.0  # 100 shares * $500 = $50,000 notional >> $1,000 equity

    with patch("broker_live_execution_mcp._get_broker", return_value=mock_broker), \
         patch("data.market_data.get_provider") as mock_get_provider:
        mock_get_provider.return_value.get_latest_quote.return_value = mock_quote

        result = await confirm_live_trade(token)
        data = json.loads(result)

    assert data["status"] == "error"
    assert "PRE-TRADE GATE" in data["message"]
    assert "max_position_size" in data["message"]
    mock_broker.submit_order.assert_not_awaited()

    row = store.get_by_token(token)
    assert row.status == "failed"


@pytest.mark.anyio
async def test_confirm_live_trade_passes_real_risk_gate_when_within_limits():
    """Sanity counterpart to the blocked test above -- a small, well within
    limits order still executes once a genuine RiskContext is threaded
    through (proves the fix doesn't just fail closed for everything)."""
    store = _store()
    token = store.create_proposal(symbol="AAPL", side="buy", qty=1.0, order_type="market")
    store.approve_proposal(token)

    mock_broker = AsyncMock()
    mock_broker.get_open_positions.return_value = []
    mock_broker.get_account.return_value = AccountSnapshot(
        equity=1_000_000.0, cash=1_000_000.0, buying_power=1_000_000.0
    )
    mock_broker.submit_order.return_value = OrderResult(
        client_order_id="",
        broker_order_id="mock-order-1",
        status=OrderStatus.ACCEPTED,
    )

    mock_quote = MagicMock()
    mock_quote.price = 150.0

    # market_hours_check runs regardless of wall-clock time in CI; disable
    # enforcement for this test so it isn't flaky depending on when the
    # suite happens to run (irrelevant to what this test is verifying).
    with patch("broker_live_execution_mcp._get_broker", return_value=mock_broker), \
         patch("data.market_data.get_provider") as mock_get_provider, \
         patch.object(settings, "RISK_GATE_ENFORCE_MARKET_HOURS", False):
        mock_get_provider.return_value.get_latest_quote.return_value = mock_quote

        result = await confirm_live_trade(token)
        data = json.loads(result)

    assert data["status"] == "success"
    assert data["broker_order_id"] == "mock-order-1"
    mock_broker.submit_order.assert_awaited_once()


# ---------------------------------------------------------------------------
# _get_broker() -- confirms broker_live_execution_mcp.py's _get_broker()
# delegates to execution.broker_selection.resolve_broker_backend() (the single
# source of truth shared with main_orchestrator.py::_execute_broker_orders).
# Alpaca was removed 2026-09-30: going live has NO automated broker, so
# _get_broker() raises and the MCP tools return a JSON error instead of
# silently routing a "live" trade onto the paper ledger.
# ---------------------------------------------------------------------------

def test_get_broker_raises_when_going_live():
    from broker_live_execution_mcp import _get_broker
    from settings import settings as _settings

    with patch.object(_settings, "ADVISORY_ONLY", False), \
         patch.object(_settings, "PAPER_TRADING", False), \
         patch("observability.alerts.send_alert") as mock_alert, \
         patch("diagnostics_and_visuals.telemetry.error") as mock_err, \
         patch("execution.fmp_paper_broker.FMPPaperBroker") as mock_fmp_cls:
        with pytest.raises(RuntimeError, match="Robinhood"):
            _get_broker()

    mock_alert.assert_called_once()
    mock_err.assert_called_once()
    mock_fmp_cls.assert_not_called()


@pytest.mark.anyio
async def test_confirm_live_trade_going_live_returns_json_error_and_submits_nothing():
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    with patch.object(settings, "ADVISORY_ONLY", False), \
         patch.object(settings, "PAPER_TRADING", False), \
         patch("observability.alerts.send_alert"), \
         patch("diagnostics_and_visuals.telemetry.error"), \
         patch("execution.fmp_paper_broker.FMPPaperBroker") as mock_fmp_cls, \
         patch("broker_live_execution_mcp.OrderManager") as mock_om_cls:
        result = await confirm_live_trade(token)

    data = json.loads(result)
    assert data["status"] == "error"
    assert "Robinhood" in data["message"]
    mock_fmp_cls.assert_not_called()
    mock_om_cls.assert_not_called()
    # The claim is closed out, never left "executing".
    after = store.get_by_token(token)
    assert after.status == "failed"
    assert "Robinhood" in after.error_message


def test_get_broker_uses_fmp_paper_when_not_going_live():
    """Sanity check: the guard only engages when genuinely going live --
    BROKER_BACKEND='fmp_paper' in paper/advisory mode still constructs
    FMPPaperBroker exactly as before."""
    from broker_live_execution_mcp import _get_broker
    from settings import settings as _settings
    from execution.fmp_paper_broker import FMPPaperBroker

    with patch.object(_settings, "BROKER_BACKEND", "fmp_paper"), \
         patch.object(_settings, "ADVISORY_ONLY", True), \
         patch.object(_settings, "PAPER_TRADING", True):
        broker = _get_broker()

    assert isinstance(broker, FMPPaperBroker)


def test_get_live_positions_unknown_account_totals_are_null_not_a_crash():
    """total_equity / buying_power are None when the account figure is unknown
    (CONSTRAINT #4). float(None) used to raise and fail the whole read; both the
    empty-positions and populated branches must report JSON null."""
    for positions in ({}, _real_multi_position_snapshot().positions):
        snapshot = RHAccountSnapshot(
            positions=positions,
            buying_power=None,
            total_equity=None,
            total_dividends=None,
            fetched_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        )
        with patch("data.historical_store.HistoricalStore") as mock_store:
            mock_store.return_value.latest_account_snapshot.return_value = snapshot
            data = json.loads(get_live_positions())

        assert data["status"] == "success"
        assert data["total_equity"] is None
        assert data["buying_power"] is None


# ---------------------------------------------------------------------------
# Unpriced paper marks (execution/unpriced_marks.py, 2026-11-30): the
# start-of-day equity is recorded from a book with a small unpriced holding.
# ---------------------------------------------------------------------------

@pytest.mark.anyio
@pytest.mark.parametrize("unpriced_value,recorded", [(300.0, True), (60_000.0, False)])
async def test_confirm_live_trade_start_of_day_with_an_unpriced_holding(
        tmp_path, monkeypatch, unpriced_value, recorded):
    from execution import start_of_day_equity as sod

    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path, raising=False)
    monkeypatch.setattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.005, raising=False)
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=1.0, order_type="market")
    store.approve_proposal(token)

    held = PositionSnapshot(symbol="FUNR", qty=unpriced_value / 10.0, avg_entry_price=10.0,
                            market_value=unpriced_value, unrealized_pl=0.0,
                            strategy_id="main_pipeline", mark_is_estimated=True)
    mock_broker = AsyncMock()
    mock_broker.get_open_positions.return_value = [held]
    mock_broker.get_account.return_value = AccountSnapshot(
        equity=1_000_000.0, cash=1_000_000.0 - unpriced_value, buying_power=1_000_000.0,
        mark_is_estimated=True, unpriced_value=unpriced_value, unpriced_symbols=("FUNR",))
    mock_om = AsyncMock()
    mock_om.submit_order_with_idempotency.return_value = OrderResult(
        client_order_id="c", status=OrderStatus.ACCEPTED, broker_order_id="b")
    mock_quote = MagicMock()
    mock_quote.price = 150.0
    with patch("broker_live_execution_mcp.OrderManager", return_value=mock_om), \
         patch("broker_live_execution_mcp._get_broker", return_value=mock_broker), \
         patch("data.market_data.get_provider") as mock_get_provider:
        mock_get_provider.return_value.get_latest_quote.return_value = mock_quote
        await confirm_live_trade(token)

    _, kwargs = mock_om.submit_order_with_idempotency.await_args
    sod_value = kwargs["risk_context"].start_of_day_equity
    path = tmp_path / sod.FILENAME
    if recorded:
        assert sod_value == pytest.approx(1_000_000.0)
        assert json.loads(path.read_text())["unpriced_symbols"] == ["FUNR"]
    else:
        assert sod_value is None and not path.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("status", [OrderStatus.REJECTED, OrderStatus.CANCELED])
async def test_confirm_live_trade_non_accepted_status_marks_failed_not_executed(status):
    """sw224 (docs/known_issues/sweep_safety_gate_fixes_2026_11.md): only
    PENDING / ACCEPTED / PARTIALLY_FILLED / FILLED count as success. A
    REJECTED or CANCELED result used to fall through to mark_executed and a
    "success" reply."""
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    mock_om = AsyncMock()
    mock_om.submit_order_with_idempotency.return_value = OrderResult(
        client_order_id="client-123",
        broker_order_id="broker-123",
        status=status,
        error_message=None,
    )

    with patch("broker_live_execution_mcp.OrderManager", return_value=mock_om), \
         patch("broker_live_execution_mcp._get_broker", return_value=AsyncMock()):
        data = json.loads(await confirm_live_trade(token))

    assert data["status"] == "error"
    assert data["order_status"] == status.value
    assert status.value in data["message"]
    row = store.get_by_token(token)
    assert row.status == "failed"
    assert row.status != "executed"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "status",
    [OrderStatus.PENDING, OrderStatus.ACCEPTED, OrderStatus.PARTIALLY_FILLED, OrderStatus.FILLED],
)
async def test_confirm_live_trade_accepted_statuses_mark_executed(status):
    store = _store()
    token = store.create_proposal(symbol="MSFT", side="buy", qty=5.0, order_type="market")
    store.approve_proposal(token)

    mock_om = AsyncMock()
    mock_om.submit_order_with_idempotency.return_value = OrderResult(
        client_order_id="client-123", broker_order_id="broker-9", status=status,
    )
    with patch("broker_live_execution_mcp.OrderManager", return_value=mock_om), \
         patch("broker_live_execution_mcp._get_broker", return_value=AsyncMock()):
        data = json.loads(await confirm_live_trade(token))

    assert data["status"] == "success"
    assert store.get_by_token(token).status == "executed"
