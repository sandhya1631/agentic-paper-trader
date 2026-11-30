"""Orphan recovery leaves a young EXECUTING cycle alone (#211).

A run that lost its lock connection may still be in the policy re-check and broker submit,
so recovery only takes over an EXECUTING cycle once it has been EXECUTING for
EXECUTING_RECOVERY_MIN_AGE_SECONDS; until then the cycle keeps blocking its agent. Rows
without a status-change timestamp (saved before #211) count as old.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import TestSessionLocal
from sqlalchemy import select, update

from app.agent.orchestrator import CycleOverlapError, recover_orphaned_cycles, run_agent_cycle
from app.core.constants import CYCLE_INTERRUPTED, EXECUTING_RECOVERY_MIN_AGE_SECONDS
from app.db.enums import ApprovalMode, CycleStatus, CycleTrigger, UserRole
from app.db.models import AgentConfig, AgentCycle, PolicySet, TradingAccount, User

MIN_AGE = timedelta(seconds=EXECUTING_RECOVERY_MIN_AGE_SECONDS)


async def _agent() -> uuid.UUID:
    async with TestSessionLocal() as db:
        user = User(
            email=f"age-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="x",
            role=UserRole.OPERATOR,
        )
        db.add(user)
        await db.flush()
        account = TradingAccount(
            user_id=user.id,
            provider="ALPACA",
            encrypted_api_key="enc",
            encrypted_api_secret="enc",
            is_paper=True,
            is_connected=True,
        )
        policy_set = PolicySet(version=f"P-{uuid.uuid4().hex[:8]}", limits_json={}, is_active=True)
        db.add_all([account, policy_set])
        await db.flush()
        agent = AgentConfig(
            account_id=account.id,
            policy_set_id=policy_set.id,
            name="Age agent",
            watchlist=["AAPL"],
            strategy_version="S-001",
            approval_mode=ApprovalMode.AUTO,
            enabled=True,
            model_provider="ollama",
            model_name="llama3.1",
        )
        db.add(agent)
        await db.commit()
        return agent.id


async def _cycle(
    agent_id: uuid.UUID, status: CycleStatus, changed_ago: timedelta | None
) -> uuid.UUID:
    """A cycle whose status last changed ``changed_ago`` ago (None: a pre-#211 row)."""
    async with TestSessionLocal() as db:
        cycle = AgentCycle(
            agent_id=agent_id,
            trigger=CycleTrigger.MANUAL,
            status=status,
            snapshot_json={"execution_status": status.value},
        )
        if changed_ago is not None:
            cycle.status_changed_at = datetime.now(UTC) - changed_ago
        db.add(cycle)
        await db.commit()
        if changed_ago is None:  # a row saved before the column existed
            await db.execute(
                update(AgentCycle)
                .where(AgentCycle.id == cycle.id)
                .values(status_changed_at=None)
            )
            await db.commit()
        return cycle.id


async def _stored(cycle_id: uuid.UUID) -> AgentCycle:
    async with TestSessionLocal() as db:
        return (
            await db.execute(select(AgentCycle).where(AgentCycle.id == cycle_id))
        ).scalar_one()


async def _recover():
    async with TestSessionLocal() as db:
        return await recover_orphaned_cycles(db)


def _hold_llm() -> MagicMock:
    llm = MagicMock()
    llm.generate = AsyncMock(
        return_value='{"symbol": "AAPL", "action": "HOLD", "quantity": 0, "reasoning": "x"}'
    )
    return llm


def _collector() -> MagicMock:
    collector = MagicMock()
    collector.fetch_latest_bars = AsyncMock(return_value={"AAPL": []})
    return collector


# --- The timestamp -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_status_change_is_timestamped(db_session):
    agent_id = await _agent()
    async with TestSessionLocal() as db:
        cycle = AgentCycle(agent_id=agent_id, status=CycleStatus.PENDING)
        db.add(cycle)
        await db.commit()
        created = cycle.status_changed_at
        assert created is not None

        cycle.status = CycleStatus.EXECUTING
        await db.commit()
        executing = cycle.status_changed_at
        assert executing is not None and executing >= created

        # Writing other columns, or the same status again, keeps the timestamp.
        cycle.snapshot_json = {"execution_status": "EXECUTING"}
        cycle.status = CycleStatus.EXECUTING
        await db.commit()
        assert cycle.status_changed_at == executing

    assert (await _stored(cycle.id)).status_changed_at == executing


# --- Recovery -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_young_executing_cycle_is_left_alone_and_still_blocks(db_session, caplog):
    agent_id = await _agent()
    young = await _cycle(agent_id, CycleStatus.EXECUTING, timedelta(seconds=30))

    with caplog.at_level(logging.INFO, logger="app.agent.orchestrator"):
        assert await _recover() == []  # startup recovery
        async with TestSessionLocal() as db:  # the active-cycle gate
            with pytest.raises(CycleOverlapError, match=str(young)):
                await run_agent_cycle(agent_id, db, llm_client=_hold_llm(), collector=_collector())

    stored = await _stored(young)
    assert (stored.status, stored.failure_code) == (CycleStatus.EXECUTING, None)
    assert any(
        "may still be submitting" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_an_old_executing_cycle_is_recovered(db_session):
    agent_id = await _agent()
    old = await _cycle(agent_id, CycleStatus.EXECUTING, MIN_AGE + timedelta(seconds=5))

    assert await _recover() == [(old, CycleStatus.EXECUTING, CycleStatus.RECONCILING)]

    stored = await _stored(old)
    assert (stored.status, stored.failure_code) == (CycleStatus.RECONCILING, CYCLE_INTERRUPTED)
    assert stored.snapshot_json["execution_status"] == "RECONCILIATION_REQUIRED"


@pytest.mark.asyncio
async def test_the_minimum_age_is_the_boundary(db_session):
    agent_id = await _agent()
    just_under = await _cycle(agent_id, CycleStatus.EXECUTING, MIN_AGE - timedelta(seconds=5))

    assert await _recover() == []
    assert (await _stored(just_under)).status == CycleStatus.EXECUTING


@pytest.mark.asyncio
async def test_an_executing_cycle_without_a_timestamp_counts_as_old(db_session):
    agent_id = await _agent()
    legacy = await _cycle(agent_id, CycleStatus.EXECUTING, None)

    assert await _recover() == [(legacy, CycleStatus.EXECUTING, CycleStatus.RECONCILING)]


@pytest.mark.asyncio
async def test_the_gate_recovers_an_old_executing_cycle(db_session):
    """The gate's own recovery follows the same rule as startup's."""
    agent_id = await _agent()
    old = await _cycle(agent_id, CycleStatus.EXECUTING, MIN_AGE * 2)

    async with TestSessionLocal() as db:
        # The old cycle becomes RECONCILING; with no broker row it then fails as
        # ORDER_SUBMISSION_NOT_STARTED and the new run goes ahead.
        new_cycle = await run_agent_cycle(
            agent_id, db, llm_client=_hold_llm(), collector=_collector(), account_data=None
        )

    assert new_cycle.status == CycleStatus.HOLD
    stored = await _stored(old)
    assert (stored.status, stored.failure_code) == (
        CycleStatus.FAILED,
        "ORDER_SUBMISSION_NOT_STARTED",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [CycleStatus.PENDING, CycleStatus.COLLECTING, CycleStatus.REASONING, CycleStatus.VALIDATING],
)
async def test_other_in_flight_statuses_are_recovered_however_young(db_session, status):
    agent_id = await _agent()
    young = await _cycle(agent_id, status, timedelta(seconds=1))

    assert await _recover() == [(young, status, CycleStatus.FAILED)]
    assert (await _stored(young)).failure_code == CYCLE_INTERRUPTED


@pytest.mark.asyncio
async def test_a_young_executing_cycle_does_not_stop_its_siblings_recovery(db_session):
    agent_id = await _agent()
    young = await _cycle(agent_id, CycleStatus.EXECUTING, timedelta(seconds=10))
    orphan = await _cycle(agent_id, CycleStatus.REASONING, timedelta(minutes=1))

    assert await _recover() == [(orphan, CycleStatus.REASONING, CycleStatus.FAILED)]
    assert (await _stored(young)).status == CycleStatus.EXECUTING


def test_the_minimum_age_is_well_above_the_submit_paths_timeouts():
    # About ten Alpaca requests with 10 s timeouts each, plus the database.
    assert EXECUTING_RECOVERY_MIN_AGE_SECONDS >= 300
