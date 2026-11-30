"""Read-only dashboard routes (#226): portfolio history and the order history with sources."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, get_args

import httpx
import pytest
from conftest import TestSessionLocal
from httpx import AsyncClient
from sqlalchemy import select

from app.broker.alpaca import AlpacaClient
from app.broker.router import get_alpaca_client
from app.broker.schemas import OrderHistoryItem
from app.core.constants import (
    MANUAL_ORDER_SUBMITTED,
    ORDER_SOURCE_AGENT,
    ORDER_SOURCE_EXTERNAL,
    ORDER_SOURCE_MANUAL,
    PORTFOLIO_HISTORY_RANGES,
)
from app.db.enums import ApprovalMode, BrokerOrderStatus, OrderSide, UserRole
from app.db.models import (
    AgentConfig,
    AgentCycle,
    AuditEvent,
    BrokerOrder,
    PolicySet,
    TradingAccount,
    User,
)
from app.main import app


class RecordingAlpaca:
    """A mocked Alpaca transport that records every request and answers per path."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.get(request.url.path)
        if answer is None:
            return httpx.Response(404, json={"message": "not found"})
        if isinstance(answer, int):
            return httpx.Response(answer, json={"message": "boom"})
        return httpx.Response(200, json=answer)

    def client(self, key: str = "k", secret: str = "s") -> AlpacaClient:
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return AlpacaClient(api_key=key, api_secret=secret, client=http)


def _history_json(**overrides: Any) -> dict[str, Any]:
    body = {
        "timestamp": [1764000000, 1764086400, 1764172800, 1764259200, 1764345600],
        "equity": [0, 100000.0, None, 100250.5, 99900.25],
        "profit_loss": [0, 0, None, 250.5, -99.75],
        "profit_loss_pct": [0, 0, None, 0.002505, -0.0009975],
        "base_value": 100000.0,
        "timeframe": "1D",
    }
    body.update(overrides)
    return body


def _order_json(order_id: str, client_order_id: str, **overrides: Any) -> dict[str, Any]:
    body = {
        "id": order_id,
        "client_order_id": client_order_id,
        "symbol": "AAPL",
        "qty": "5",
        "filled_qty": "5",
        "filled_avg_price": "190.10",
        "side": "buy",
        "type": "market",
        "time_in_force": "day",
        "status": "filled",
        "submitted_at": "2026-11-20T15:00:00.000000Z",
        "filled_at": "2026-11-20T15:00:01.000000Z",
    }
    body.update(overrides)
    return body


# --- AlpacaClient.get_portfolio_history ------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("range_key", list(PORTFOLIO_HISTORY_RANGES))
async def test_each_range_asks_alpaca_for_its_period_and_timeframe(range_key):
    alpaca = RecordingAlpaca({"/v2/account/portfolio/history": _history_json()})

    await alpaca.client().get_portfolio_history(range_key)

    [request] = alpaca.requests
    period, timeframe = PORTFOLIO_HISTORY_RANGES[range_key]
    assert request.method == "GET"
    assert request.url.params["period"] == period
    assert request.url.params["timeframe"] == timeframe
    assert request.url.params["pnl_reset"] == "no_reset"
    assert request.url.params["intraday_reporting"] == "market_hours"


def test_the_ranges_are_the_dashboards_buttons_and_a_year_is_1A():
    assert list(PORTFOLIO_HISTORY_RANGES) == ["1D", "1W", "1M", "3M", "1Y"]
    assert PORTFOLIO_HISTORY_RANGES["1Y"] == ("1A", "1D")


@pytest.mark.asyncio
async def test_history_drops_empty_points_and_the_days_before_funding():
    alpaca = RecordingAlpaca({"/v2/account/portfolio/history": _history_json()})

    history = await alpaca.client().get_portfolio_history("1M")

    assert history.range == "1M"
    assert history.base_value == Decimal("100000.0")
    assert [p.equity for p in history.points] == [
        Decimal("100000.0"),
        Decimal("100250.5"),
        Decimal("99900.25"),
    ]
    assert history.points[0].timestamp == datetime.fromtimestamp(1764086400, tz=UTC)
    assert history.points[-1].profit_loss == Decimal("-99.75")


@pytest.mark.asyncio
async def test_a_new_account_has_an_empty_history():
    alpaca = RecordingAlpaca(
        {"/v2/account/portfolio/history": _history_json(timestamp=[], equity=[])}
    )

    history = await alpaca.client().get_portfolio_history("1D")

    assert history.points == []


# --- The routes ---------------------------------------------------------------------------


async def _login(client: AsyncClient) -> tuple[dict[str, str], uuid.UUID]:
    email = f"dash-{uuid.uuid4()}@example.com"
    password = "Sup3rSecret!"
    await client.post("/auth/register", json={"email": email, "password": password})
    login = await client.post("/auth/login", json={"email": email, "password": password})
    async with TestSessionLocal() as db:
        user_id = (await db.execute(select(User.id).where(User.email == email))).scalar_one()
    return {"Authorization": f"Bearer {login.json()['access_token']}"}, user_id


def _use(alpaca: RecordingAlpaca) -> None:
    app.dependency_overrides[get_alpaca_client] = lambda: alpaca.client()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/api/v1/broker/portfolio/history", "/api/v1/broker/orders/history"]
)
async def test_the_dashboard_routes_require_a_login(client: AsyncClient, path):
    response = await client.get(path)
    assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_portfolio_history_route_returns_the_points(client: AsyncClient):
    headers, _ = await _login(client)
    alpaca = RecordingAlpaca({"/v2/account/portfolio/history": _history_json()})
    _use(alpaca)

    response = await client.get("/api/v1/broker/portfolio/history?range=3M", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["range"] == "3M"
    assert len(body["points"]) == 3
    assert Decimal(body["points"][1]["equity"]) == Decimal("100250.5")
    assert {r.method for r in alpaca.requests} == {"GET"}


@pytest.mark.asyncio
async def test_an_unknown_range_is_422_without_calling_alpaca(client: AsyncClient):
    headers, _ = await _login(client)
    alpaca = RecordingAlpaca({})
    _use(alpaca)

    response = await client.get("/api/v1/broker/portfolio/history?range=5Y", headers=headers)

    assert response.status_code == 422
    assert alpaca.requests == []


@pytest.mark.asyncio
async def test_an_alpaca_error_is_502_without_the_keys(client: AsyncClient):
    headers, _ = await _login(client)
    alpaca = RecordingAlpaca({"/v2/account/portfolio/history": 500, "/v2/orders": 500})
    key = "PKCANARYKEY1234567890"
    app.dependency_overrides[get_alpaca_client] = lambda: alpaca.client(key=key)

    for path in ("/api/v1/broker/portfolio/history", "/api/v1/broker/orders/history"):
        response = await client.get(path, headers=headers)
        assert response.status_code == 502
        assert key not in response.text


async def _agent_for(db, user_id: uuid.UUID) -> AgentConfig:
    account = TradingAccount(
        user_id=user_id,
        provider="ALPACA",
        encrypted_api_key="enc",
        encrypted_api_secret="enc",
        is_paper=True,
    )
    policy_set = PolicySet(version=f"P-{uuid.uuid4().hex[:8]}", limits_json={}, is_active=True)
    db.add_all([account, policy_set])
    await db.flush()
    agent = AgentConfig(
        account_id=account.id,
        policy_set_id=policy_set.id,
        name="Dashboard agent",
        watchlist=["AAPL"],
        strategy_version="S-001",
        approval_mode=ApprovalMode.AUTO,
        enabled=True,
        model_provider="ollama",
        model_name="llama3.1",
    )
    db.add(agent)
    await db.flush()
    return agent


async def _agent_order(db, agent: AgentConfig) -> AgentCycle:
    cycle = AgentCycle(agent_id=agent.id)
    db.add(cycle)
    await db.flush()
    db.add(
        BrokerOrder(
            decision_id=cycle.id,
            client_order_id=str(cycle.id),
            status=BrokerOrderStatus.SUBMITTED,
            symbol="AAPL",
            side=OrderSide.BUY,
            requested_quantity=5,
        )
    )
    return cycle


@pytest.mark.asyncio
async def test_order_history_marks_each_orders_source(client: AsyncClient):
    headers, user_id = await _login(client)
    async with TestSessionLocal() as db:
        mine = await _agent_order(db, await _agent_for(db, user_id))
        other_user = User(
            email=f"other-{uuid.uuid4()}@example.com", password_hash="h", role=UserRole.OPERATOR
        )
        db.add(other_user)
        await db.flush()
        theirs = await _agent_order(db, await _agent_for(db, other_user.id))
        # The manual ticket's audit row (#162) names the Alpaca order id.
        db.add(
            AuditEvent(
                actor_id=user_id,
                event_type=MANUAL_ORDER_SUBMITTED,
                entity_type="manual_order",
                details={"broker_order_id": "alpaca-manual", "outcome": "SUBMITTED"},
            )
        )
        # Someone else's manual order is not this user's.
        db.add(
            AuditEvent(
                actor_id=other_user.id,
                event_type=MANUAL_ORDER_SUBMITTED,
                entity_type="manual_order",
                details={"broker_order_id": "alpaca-other-manual"},
            )
        )
        await db.commit()
    orders = [
        _order_json("alpaca-agent", str(mine.id)),
        _order_json("alpaca-manual", "random-manual-id", side="sell"),
        _order_json("alpaca-theirs", str(theirs.id)),
        _order_json("alpaca-other-manual", "x"),
        _order_json("alpaca-external", "web-ui-order", status="canceled", filled_qty="0"),
    ]
    alpaca = RecordingAlpaca({"/v2/orders": orders})
    _use(alpaca)

    response = await client.get("/api/v1/broker/orders/history", headers=headers)

    assert response.status_code == 200
    by_id = {item["id"]: item for item in response.json()}
    assert by_id["alpaca-agent"]["source"] == ORDER_SOURCE_AGENT
    assert by_id["alpaca-agent"]["cycle_id"] == str(mine.id)
    assert by_id["alpaca-manual"]["source"] == ORDER_SOURCE_MANUAL
    assert by_id["alpaca-manual"]["cycle_id"] is None
    # Another user's cycle or manual order never resolves as this user's.
    assert by_id["alpaca-theirs"]["source"] == ORDER_SOURCE_EXTERNAL
    assert by_id["alpaca-theirs"]["cycle_id"] is None
    assert by_id["alpaca-other-manual"]["source"] == ORDER_SOURCE_EXTERNAL
    assert by_id["alpaca-external"]["source"] == ORDER_SOURCE_EXTERNAL
    assert Decimal(by_id["alpaca-agent"]["average_fill_price"]) == Decimal("190.10")


@pytest.mark.asyncio
async def test_order_history_reads_every_order_with_gets_only(client: AsyncClient):
    headers, _ = await _login(client)
    alpaca = RecordingAlpaca({"/v2/orders": [_order_json("a", "b")]})
    _use(alpaca)

    response = await client.get("/api/v1/broker/orders/history", headers=headers)

    assert response.status_code == 200
    [request] = alpaca.requests
    assert request.method == "GET"
    assert request.url.params["status"] == "all"
    assert request.url.params["direction"] == "desc"


@pytest.mark.asyncio
async def test_a_new_account_has_no_order_history(client: AsyncClient):
    headers, _ = await _login(client)
    _use(RecordingAlpaca({"/v2/orders": []}))

    response = await client.get("/api/v1/broker/orders/history", headers=headers)

    assert response.status_code == 200
    assert response.json() == []


def test_the_source_values_are_the_shared_constants():
    assert set(get_args(OrderHistoryItem.model_fields["source"].annotation)) == {
        ORDER_SOURCE_AGENT,
        ORDER_SOURCE_MANUAL,
        ORDER_SOURCE_EXTERNAL,
    }
