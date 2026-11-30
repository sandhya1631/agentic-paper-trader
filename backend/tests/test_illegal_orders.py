"""Consolidated illegal-order test suite (Story 3.3.3 / Issue #78).

For each of the seven illegal-order categories in the AC - allocation, cash,
market hours, stale data, duplicates, daily limits, kill switch - plus a symbol
outside the (normalized) watchlist (P-005, #179), this drives
the REAL production path: app.agent.approval.evaluate_and_submit_cycle_trade,
which (unlike test_cycle_approval.py / test_daily_limits_wiring.py) is allowed
to call the REAL app.broker.gateway.submit_approved_order here instead of
having it mocked away. The assertion of "zero broker calls" is made at the
RAW boundary - client.submit_order, the one call site in gateway.py that
would reach Alpaca - not at the higher submit_approved_order wrapper level.

A positive control (test_a_legal_order_does_reach_the_broker) proves the
harness isn't vacuously green: a clean proposal really does reach
client.submit_order.
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from alpaca_order_book import FakeOrderBook, make_order
from test_cycle_approval import _open_order, _trade_fixtures
from test_policies import failed_ids

from app.agent import approval
from app.broker import gateway as gateway_module
from app.core.config import Settings
from app.core.constants import ALPACA_ORDERS_PAGE_LIMIT
from app.db.enums import PolicyDecisionType


def _real_gateway_fixtures(
    monkeypatch, *, market_open: bool = True, kill_switch_at_gateway: bool = False
):
    """Like test_cycle_approval._trade_fixtures, but leaves the REAL
    submit_approved_order in place (never monkeypatched away) and gives it a
    db double capable enough to survive its own query + add/commit/refresh
    calls, plus a client.submit_order AsyncMock standing in for the one real
    network call the gateway would otherwise make.
    """
    db, agent, cycle, client = _trade_fixtures(monkeypatch, market_open=market_open)
    account = db.execute.return_value.scalar_one_or_none()

    # The real gateway calls db.execute a second time (get_order_by_client_id,
    # "has this client_order_id been submitted before?") - always "no" here,
    # a fresh cycle the first time through.
    results = iter([
        SimpleNamespace(scalar_one_or_none=lambda: account),  # TradingAccount lookup
        SimpleNamespace(scalar_one_or_none=lambda: None),      # get_order_by_client_id -> none yet
    ])

    async def execute(*_args, **_kwargs):
        try:
            return next(results)
        except StopIteration:
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    db.execute = execute
    db.add = lambda _row: None
    db.commit = AsyncMock()
    db.refresh = AsyncMock()

    client.submit_order = AsyncMock(
        return_value=SimpleNamespace(
            id="broker-order-id",
            filled_qty=Decimal("0"),
            average_fill_price=None,
            status="accepted",
        )
    )

    # The gateway's OWN kill-switch guard imports is_kill_switch_enabled
    # independently of approval.py's copy - patch it separately so the
    # kill-switch category can prove this second guard too.
    monkeypatch.setattr(
        gateway_module, "is_kill_switch_enabled", AsyncMock(return_value=kill_switch_at_gateway)
    )
    return db, agent, cycle, client


@pytest.mark.asyncio
async def test_a_legal_order_does_reach_the_broker(monkeypatch):
    """Positive control: a clean proposal really does call client.submit_order."""
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.ALLOW
    assert order is not None
    client.submit_order.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_watchlist", "symbol"),
    [
        pytest.param(["aapl", "AAPL", "nvda"], "MSFT", id="lowercase-and-duplicates"),
        pytest.param([" aapl ", "Nvda"], "SPY", id="whitespace-and-mixed-case"),
        pytest.param([], "AAPL", id="empty-watchlist-fails-closed"),
        pytest.param(["", "  "], "AAPL", id="blank-entries-only-fails-closed"),
    ],
)
async def test_symbol_outside_the_normalized_watchlist_blocks_the_broker_call(
    monkeypatch, stored_watchlist, symbol
):
    """P-005 (#179): the allowlist is the normalized stored watchlist. Normalizing
    must never widen it: a symbol outside it, or any symbol when it is empty, is
    still denied before the broker."""
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    agent.watchlist = stored_watchlist
    cycle.proposal_json["symbol"] = symbol

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-005" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_watchlist",
    [
        pytest.param(["aapl", "AAPL", "nvda"], id="lowercase-and-duplicates"),
        pytest.param(["aapl", "nvda"], id="lowercase-only"),
    ],
)
async def test_a_symbol_in_an_unnormalized_watchlist_does_reach_the_broker(
    monkeypatch, stored_watchlist
):
    """Positive control for the case above: with the watchlist stored un-normalized,
    a clean BUY AAPL passes P-005 and reaches client.submit_order once."""
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    agent.watchlist = stored_watchlist

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.ALLOW
    assert order is not None
    client.submit_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_over_allocation_blocks_the_broker_call(monkeypatch):
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    cycle.proposal_json["quantity"] = 2000  # far past 10% of equity

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-007" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_insufficient_cash_blocks_the_broker_call(monkeypatch):
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    client.get_account = AsyncMock(
        return_value=SimpleNamespace(
            equity=Decimal("100000"), cash=Decimal("1"), last_equity=Decimal("100000")
        )
    )

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-008" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_market_closed_blocks_the_broker_call(monkeypatch):
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch, market_open=False)

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-003" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_market_data_blocks_the_broker_call(monkeypatch):
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    stale_timestamp = "2020-01-01T00:00:00+00:00"
    client.get_market_snapshot = AsyncMock(
        return_value=SimpleNamespace(
            latest_close=Decimal("100"), timestamp=stale_timestamp,
            rsi_14=Decimal("35"), sma_20=Decimal("99"),
        )
    )

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-004" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_duplicate_open_order_blocks_the_broker_call(monkeypatch):
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    client.get_orders = AsyncMock(return_value=[_open_order("AAPL")])

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-010" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


def _book_with_an_old_open_order(recent_count: int, recent_status: str) -> FakeOrderBook:
    """An open AAPL order older than ``recent_count`` later MSFT orders (#177)."""
    now = datetime.now(UTC)
    recent = [
        make_order(
            f"recent-{i}", symbol="MSFT", status=recent_status,
            submitted_at=now - timedelta(seconds=i + 1),
        )
        for i in range(recent_count)
    ]
    old_open = make_order(
        "old-open-aapl", symbol="AAPL", status="accepted",
        submitted_at=now - timedelta(days=2),
    )
    return FakeOrderBook([*recent, old_open])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("recent_count", "recent_status"),
    [
        (50, "filled"),     # cut off by the old query: the 50 most recent orders, any status
        (1200, "accepted"),  # cut off by a single 500-order page of open orders
    ],
)
async def test_open_order_beyond_the_most_recent_orders_blocks_the_broker_call(
    monkeypatch, recent_count, recent_status
):
    """P-010 must see every open order, however many orders came after it."""
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    monkeypatch.setattr(  # keep P-012 out of it: only the open order should deny
        approval, "get_settings", lambda: Settings(_env_file=None, max_orders_per_day=5000)
    )
    book = _book_with_an_old_open_order(recent_count, recent_status)
    client.get_orders = book.get_orders
    old_window = await book.get_orders(status="all", limit=50)
    one_open_page = await book.get_orders(status="open", limit=ALPACA_ORDERS_PAGE_LIMIT)
    assert "AAPL" not in {order.symbol for order in old_window}
    if recent_status == "accepted":
        assert "AAPL" not in {order.symbol for order in one_open_page}

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert failed_ids(decision) == {"P-010"}
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_order_limit_blocks_the_broker_call(monkeypatch):
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    monkeypatch.setattr(
        approval, "get_settings", lambda: Settings(_env_file=None, max_orders_per_day=1)
    )
    filled_today = SimpleNamespace(
        symbol="MSFT", status="filled", submitted_at=datetime.now(UTC).isoformat(), id="order-1",
    )
    client.get_orders = AsyncMock(return_value=[filled_today])

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-012" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_loss_limit_blocks_the_broker_call(monkeypatch):
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    client.get_account = AsyncMock(
        return_value=SimpleNamespace(
            equity=Decimal("97000"), cash=Decimal("50000"), last_equity=Decimal("100000")
        )
    )

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-011" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_at_policy_layer_blocks_the_broker_call(monkeypatch):
    """P-002: the policy-level kill switch check (approval.py's copy)."""
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    monkeypatch.setattr(approval, "is_kill_switch_enabled", AsyncMock(return_value=True))

    decision, order = await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    assert decision.decision == PolicyDecisionType.DENY
    assert "P-002" in failed_ids(decision)
    assert order is None
    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_at_gateway_layer_blocks_the_broker_call(monkeypatch):
    """Defense in depth: even if P-002 somehow passed, the gateway's OWN
    independent kill-switch check (gateway.py's copy) still blocks it before
    client.submit_order is ever reached."""
    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch, kill_switch_at_gateway=True)

    from app.broker.gateway import TradingDisabledError

    with pytest.raises(TradingDisabledError):
        await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    client.submit_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param({"policy_token": "f" * 64}, id="forged-token"),
        pytest.param({"final_quantity": 1000}, id="quantity-changed-after-signing"),
        pytest.param(
            {"evaluated_at": datetime.now(UTC) - timedelta(minutes=5)}, id="stale-token"
        ),
    ],
)
async def test_a_tampered_policy_token_blocks_the_broker_call(monkeypatch, tamper):
    """#123: even if the policies ALLOW, the gateway recomputes the token's HMAC from the
    order it is about to send; a forged, mismatched or stale token never reaches it."""
    from app.broker.gateway import PolicyTokenInvalidError

    db, agent, cycle, client = _real_gateway_fixtures(monkeypatch)
    real_evaluate = approval.evaluate_policies

    def evaluate_then_tamper(ctx):
        return real_evaluate(ctx).model_copy(update=tamper)

    monkeypatch.setattr(approval, "evaluate_policies", evaluate_then_tamper)

    with pytest.raises(PolicyTokenInvalidError):
        await approval.evaluate_and_submit_cycle_trade(db, agent, cycle)

    client.submit_order.assert_not_awaited()
