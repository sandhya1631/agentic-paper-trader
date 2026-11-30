"""The broker gateway verifies the policy token's HMAC before anything else (#123).

A forged token, a genuine token for another order, or a stale one is refused with
PolicyTokenInvalidError: no broker_orders row, no kill-switch read, no broker call.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from test_cycle_recovery import _login, _park_approval, _run_gate, _seed_agent, _stored
from test_policies import make_ctx

from app.agent import router as agent_router
from app.broker.alpaca import AlpacaClient
from app.broker.gateway import (
    ApprovedOrderRequiredError,
    PolicyTokenInvalidError,
    submit_approved_order,
)
from app.core.constants import (
    POLICY_TOKEN_CLOCK_SKEW_SECONDS,
    POLICY_TOKEN_MAX_AGE_SECONDS,
    POLICY_VERSION,
)
from app.db.enums import CycleStatus, DecisionAction, OrderSide, OrderType, TimeInForce
from app.db.models import BrokerOrder
from app.risk.policies import evaluate_policies, policy_token_is_valid, sign_policy_token
from app.schemas import ApprovedOrder

NOW = datetime(2026, 11, 30, 15, 0, tzinfo=UTC)


def _order(
    *,
    token: str | None = None,
    evaluated_at: datetime | None = None,
    signed_for: tuple[str, str, int] = ("AAPL", "BUY", 10),
    decision_id: uuid.UUID | None = None,
) -> ApprovedOrder:
    """An AAPL BUY 10 order whose token is signed for ``signed_for`` (default: itself)."""
    evaluated_at = evaluated_at or datetime.now(UTC)
    if token is None:
        token = sign_policy_token(*signed_for, evaluated_at)
    return ApprovedOrder(
        decision_id=decision_id or uuid.uuid4(),
        policy_token=token,
        evaluated_at=evaluated_at,
        client_order_id=f"token-test-{uuid.uuid4().hex[:8]}",
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=10,
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.DAY,
    )


def _http() -> AsyncMock:
    """A mocked transport: any request would be recorded (and the tests assert none)."""
    http = AsyncMock(spec=httpx.AsyncClient)
    http.is_closed = False
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json.return_value = {
        "id": "alpaca-order-1",
        "client_order_id": "x",
        "symbol": "AAPL",
        "qty": "10",
        "filled_qty": "0",
        "side": "buy",
        "type": "market",
        "time_in_force": "day",
        "status": "accepted",
    }
    http.post = AsyncMock(return_value=response)
    http.get = AsyncMock(return_value=response)
    return http


# --- policy_token_is_valid ---------------------------------------------------------------


def _valid(token: str, **overrides) -> bool:
    fields = {
        "symbol": "AAPL",
        "action": "BUY",
        "quantity": 10,
        "evaluated_at": NOW,
        "now": NOW + timedelta(seconds=1),
    }
    fields.update(overrides)
    return policy_token_is_valid(token, **fields)


def test_a_genuine_token_is_valid():
    assert _valid(sign_policy_token("AAPL", "BUY", 10, NOW))


@pytest.mark.parametrize(
    "token",
    ["", "forged", "0" * 64, sign_policy_token("AAPL", "BUY", 10, NOW).upper()],
    ids=["empty", "short", "zeros", "case-changed"],
)
def test_a_forged_token_is_invalid(token):
    assert not _valid(token)


@pytest.mark.parametrize(
    "override",
    [
        {"symbol": "NVDA"},
        {"action": "SELL"},
        {"quantity": 11},
        {"evaluated_at": NOW + timedelta(microseconds=1)},
    ],
    ids=["symbol", "side", "quantity", "evaluated_at"],
)
def test_a_token_for_another_order_is_invalid(override):
    token = sign_policy_token("AAPL", "BUY", 10, NOW)

    now = override.get("evaluated_at", NOW) + timedelta(seconds=1)
    assert not _valid(token, **override, now=now)


def test_a_token_signed_with_another_secret_is_invalid(monkeypatch):
    from app.risk import policies

    real_settings = policies.get_settings()
    monkeypatch.setattr(
        policies, "get_settings", lambda: SimpleNamespace(jwt_secret="another-secret")
    )
    forged = sign_policy_token("AAPL", "BUY", 10, NOW)
    monkeypatch.setattr(policies, "get_settings", lambda: real_settings)

    assert not _valid(forged)


def test_the_token_expires_after_the_maximum_age():
    token = sign_policy_token("AAPL", "BUY", 10, NOW)
    limit = timedelta(seconds=POLICY_TOKEN_MAX_AGE_SECONDS)

    assert _valid(token, now=NOW + limit)
    assert not _valid(token, now=NOW + limit + timedelta(seconds=1))


def test_a_token_dated_in_the_future_is_invalid():
    token = sign_policy_token("AAPL", "BUY", 10, NOW)
    skew = timedelta(seconds=POLICY_TOKEN_CLOCK_SKEW_SECONDS)

    assert _valid(token, now=NOW - skew)
    assert not _valid(token, now=NOW - skew - timedelta(seconds=1))


def test_evaluate_policies_signs_the_same_message_as_before():
    """The token's format is unchanged: version|symbol|action|quantity|evaluated_at."""
    import hashlib
    import hmac

    from app.core.config import get_settings

    message = f"{POLICY_VERSION}|AAPL|BUY|10|{NOW.isoformat()}"
    expected = hmac.new(
        get_settings().jwt_secret.encode(), message.encode(), hashlib.sha256
    ).hexdigest()

    assert sign_policy_token("AAPL", DecisionAction.BUY, 10, NOW) == expected


# --- The gateway ---------------------------------------------------------------------------


async def _broker_rows(db) -> int:
    return (await db.execute(select(func.count()).select_from(BrokerOrder))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"token": "f" * 64},
        {"signed_for": ("NVDA", "BUY", 10)},
        {"signed_for": ("AAPL", "SELL", 10)},
        {"signed_for": ("AAPL", "BUY", 1000)},
        {"evaluated_at": datetime.now(UTC) - timedelta(seconds=POLICY_TOKEN_MAX_AGE_SECONDS + 5)},
    ],
    ids=["forged", "other-symbol", "other-side", "other-quantity", "expired"],
)
async def test_the_gateway_refuses_the_token_with_no_row_and_no_broker_call(
    db_session, kwargs
):
    http = _http()
    client = AlpacaClient(api_key="k", api_secret="s", client=http)

    with pytest.raises(PolicyTokenInvalidError):
        await submit_approved_order(_order(**kwargs), client, db_session)

    http.post.assert_not_called()
    http.get.assert_not_called()
    assert await _broker_rows(db_session) == 0


@pytest.mark.asyncio
async def test_the_token_is_checked_before_the_database_or_the_kill_switch(monkeypatch):
    """A refused token never even reads the kill switch: the db double has no methods."""
    http = _http()
    client = AlpacaClient(api_key="k", api_secret="s", client=http)
    kill_switch = AsyncMock(return_value=True)
    monkeypatch.setattr("app.broker.gateway.is_kill_switch_enabled", kill_switch)

    with pytest.raises(PolicyTokenInvalidError):
        await submit_approved_order(_order(token="f" * 64), client, SimpleNamespace())

    kill_switch.assert_not_awaited()
    http.post.assert_not_called()


@pytest.mark.asyncio
async def test_an_absent_token_is_still_refused(db_session):
    http = _http()
    client = AlpacaClient(api_key="k", api_secret="s", client=http)
    order = _order()
    order.policy_token = ""

    with pytest.raises(ApprovedOrderRequiredError):
        await submit_approved_order(order, client, db_session)

    http.post.assert_not_called()


def test_a_refused_token_is_an_approved_order_error():
    """Callers that already handle ApprovedOrderRequiredError handle this too."""
    assert issubclass(PolicyTokenInvalidError, ApprovedOrderRequiredError)


def test_an_approved_order_needs_a_timezone_aware_evaluated_at():
    with pytest.raises(ValueError):
        _order(evaluated_at=datetime(2026, 11, 30, 15, 0))


@pytest.mark.asyncio
async def test_a_genuine_token_from_the_policy_engine_submits_exactly_once(db_session):
    from test_broker_gateway import _make_cycle

    cycle = await _make_cycle(db_session)
    decision = evaluate_policies(make_ctx(qty=10))
    assert decision.decision == "ALLOW", decision
    http = _http()
    client = AlpacaClient(api_key="k", api_secret="s", client=http)
    order = ApprovedOrder(
        decision_id=cycle.id,
        policy_token=decision.policy_token,
        evaluated_at=decision.evaluated_at,
        client_order_id=str(cycle.id),
        symbol="AAPL",
        side=OrderSide.BUY,
        quantity=decision.final_quantity,
        order_type=OrderType.MARKET,
        time_in_force=TimeInForce.DAY,
    )

    await submit_approved_order(order, client, db_session)

    http.post.assert_awaited_once()
    assert await _broker_rows(db_session) == 1


# --- A caller: the approve route ends the cycle cleanly --------------------------------


@pytest.mark.asyncio
async def test_an_approval_whose_token_is_refused_places_nothing_and_ends_cleanly(
    client: AsyncClient, monkeypatch
):
    """The gateway's refusal reaches the approve route's generic error branch
    (RECONCILING, 502); the next run's gate finds no broker row and fails the cycle
    ORDER_SUBMISSION_NOT_STARTED. Nothing was sent to the broker."""
    email = f"token-{uuid.uuid4().hex[:8]}@example.com"
    auth = await _login(client, email)
    agent_id = await _seed_agent(email=email)
    approval_id, cycle_id = await _park_approval(agent_id)
    http = _http()
    alpaca = AlpacaClient(api_key="k", api_secret="s", client=http)

    async def tampered_execution(db, agent, cycle, **_kwargs):
        # The policies passed, but the token that reaches the gateway was tampered with.
        await submit_approved_order(
            _order(token="f" * 64, decision_id=cycle.id), alpaca, db
        )

    monkeypatch.setattr(agent_router, "evaluate_and_submit_cycle_trade", tampered_execution)

    approve = await client.post(
        f"/agent/approvals/{approval_id}/approve", headers=auth, json={"comment": "ok"}
    )
    assert approve.status_code == 502, approve.text
    assert (await _stored(cycle_id)).status == CycleStatus.RECONCILING

    await _run_gate(agent_id)

    cycle = await _stored(cycle_id)
    assert (cycle.status, cycle.failure_code) == (
        CycleStatus.FAILED,
        "ORDER_SUBMISSION_NOT_STARTED",
    )
    http.post.assert_not_called()
