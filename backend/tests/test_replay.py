import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import TestSessionLocal
from httpx import AsyncClient
from sqlalchemy import select

from app.agent import router as agent_router
from app.agent.replay import ReplaySample, evaluate_replay
from app.agent.router import run_replay
from app.db.enums import UserRole
from app.db.models import User
from app.market_data.alpaca_client import OHLCVBar
from app.schemas import ReplayRequest


async def _register_and_login(client: AsyncClient, email: str) -> str:
    password = "S3cure-Password!"
    await client.post("/auth/register", json={"email": email, "password": password})
    login = await client.post("/auth/login", json={"email": email, "password": password})
    return login.json()["access_token"]


def _replay_body() -> dict:
    return {
        "strategy_version": "S-001",
        "samples": [
            {
                "symbols": ["AAPL"],
                "bars_per_symbol": {"AAPL": [bar.model_dump() for bar in _bars()]},
            }
        ],
    }


def _bars(start: float = 100.0) -> list[OHLCVBar]:
    return [
        OHLCVBar(
            timestamp=datetime.now(timezone.utc).isoformat(),
            open=price,
            high=price + 1,
            low=price - 1,
            close=price,
            volume=1000,
        )
        for price in [start + index * 0.1 for index in range(50)]
    ]


@pytest.mark.asyncio
async def test_replay_reports_decisions_and_one_step_return():
    llm = MagicMock()
    llm.generate = AsyncMock(
        return_value=json.dumps(
            {
                "symbol": "AAPL",
                "action": "BUY",
                "quantity": 1,
                "reasoning": "Test fixture",
            }
        )
    )
    sample = ReplaySample(
        symbols=["AAPL"],
        bars_per_symbol={"AAPL": _bars()},
        account_info={"cash": "1000", "equity": "1000", "buying_power": "1000"},
        next_prices={"AAPL": 110.0},
    )

    metrics = await evaluate_replay(
        [sample],
        strategy_version="S-002",
        llm_factory=lambda: llm,
    )

    assert metrics.valid_decisions == 1
    assert metrics.invalid_decisions == 0
    assert metrics.action_counts == {"BUY": 1, "SELL": 0, "HOLD": 0}
    assert metrics.cumulative_return_pct > 0
    assert metrics.buy_and_hold_return_pct > 0


@pytest.mark.asyncio
async def test_replay_counts_invalid_outputs_without_failing():
    llm = MagicMock()
    llm.generate = AsyncMock(return_value="not json")
    sample = ReplaySample(symbols=["AAPL"], bars_per_symbol={"AAPL": _bars()})

    metrics = await evaluate_replay(
        [sample],
        strategy_version="S-001",
        llm_factory=lambda: llm,
    )

    assert metrics.valid_decisions == 0
    assert metrics.invalid_decisions == 1


@pytest.mark.asyncio
async def test_replay_endpoint_returns_metrics_without_creating_trades(monkeypatch):
    llm = MagicMock()
    llm.generate = AsyncMock(
        return_value=json.dumps(
            {
                "symbol": "AAPL",
                "action": "HOLD",
                "quantity": 0,
                "reasoning": "Replay fixture",
            }
        )
    )
    request = ReplayRequest(
        strategy_version="S-001",
        samples=[
            {
                "symbols": ["AAPL"],
                "bars_per_symbol": {"AAPL": [bar.model_dump() for bar in _bars()]},
            }
        ],
    )

    # The caller's own key, else the server's client (#191); either way this client.
    resolve = AsyncMock(return_value=SimpleNamespace(client=llm))
    monkeypatch.setattr(agent_router, "resolve_user_llm", resolve)
    user = MagicMock()

    response = await run_replay(request, current_user=user, db=MagicMock())

    assert resolve.await_args.args[1] is user.id

    assert response.samples == 1
    assert response.valid_decisions == 1
    assert response.action_counts == {"BUY": 0, "SELL": 0, "HOLD": 1}
    llm.generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_replay_rejects_viewer(client: AsyncClient):
    """#188: registration is open and each sample is a paid LLM call, so a VIEWER
    (the default role) must not be able to run a replay."""
    token = await _register_and_login(client, "replay-viewer@example.com")

    response = await client.post(
        "/agent/replay",
        headers={"Authorization": f"Bearer {token}"},
        json=_replay_body(),
    )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_replay_allows_operator(client: AsyncClient, monkeypatch):
    """#188: an OPERATOR can run a replay; the LLM is mocked so no key is needed."""
    token = await _register_and_login(client, "replay-operator@example.com")
    async with TestSessionLocal() as db:
        user = (
            await db.execute(select(User).where(User.email == "replay-operator@example.com"))
        ).scalar_one()
        user.role = UserRole.OPERATOR
        await db.commit()

    llm = MagicMock()
    llm.generate = AsyncMock(
        return_value=json.dumps(
            {"symbol": "AAPL", "action": "HOLD", "quantity": 0, "reasoning": "fixture"}
        )
    )
    monkeypatch.setattr(agent_router, "get_llm_client", lambda: llm)

    response = await client.post(
        "/agent/replay",
        headers={"Authorization": f"Bearer {token}"},
        json=_replay_body(),
    )

    assert response.status_code == 200
    assert response.json()["samples"] == 1
