import logging
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from conftest import TestSessionLocal
from sqlalchemy.exc import IntegrityError

from app import main as main_module
from app.agent import scheduler
from app.agent.orchestrator import CycleOverlapError
from app.agent.router import (
    get_scheduler_logs,
    get_scheduler_status,
    start_agent_schedule,
    stop_agent_schedule,
)
from app.core.config import Settings
from app.db.enums import (
    BrokerOrderStatus,
    CycleStatus,
    CycleTrigger,
    OrderSide,
    UserRole,
)
from app.db.models import AgentConfig, AgentSchedule, BrokerOrder, PolicySet, TradingAccount, User
from app.risk.market_hours import MarketClock
from app.schemas import SchedulerTickStatus, ScheduleStartRequest


async def _seed_reconcile_agent(
    *, enabled: bool = True, role: UserRole = UserRole.OPERATOR
) -> uuid.UUID:
    async with TestSessionLocal() as db:
        user = User(
            email=f"reconcile-sweep-{uuid.uuid4().hex[:8]}@example.com",
            password_hash="x",
            role=role,
        )
        db.add(user)
        await db.flush()
        account = TradingAccount(
            user_id=user.id,
            provider="ALPACA",
            encrypted_api_key="enc_key",
            encrypted_api_secret="enc_secret",
            is_paper=True,
            is_connected=True,
        )
        db.add(account)
        await db.flush()
        policy_set = PolicySet(version=f"P-{uuid.uuid4()}", limits_json={}, is_active=True)
        db.add(policy_set)
        await db.flush()
        agent = AgentConfig(
            account_id=account.id,
            policy_set_id=policy_set.id,
            name="Reconcile Sweep Agent",
            watchlist=["AAPL"],
            strategy_version="S-001",
            enabled=enabled,
            model_provider="ollama",
            model_name="llama3.1",
        )
        db.add(agent)
        await db.commit()
        return agent.id


class _SessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *_):
        return None


def _make_session(agent_ids, roles=None):
    # The tick's agent query returns (agent id, owner role) rows (#176).
    roles = roles or [UserRole.OPERATOR] * len(agent_ids)
    rows = list(zip(agent_ids, roles, strict=True))
    result = SimpleNamespace(all=lambda: rows)
    return SimpleNamespace(
        execute=AsyncMock(return_value=result),
    )


def _open_market():
    return MarketClock(is_open=True)


@pytest.mark.asyncio
async def test_lifespan_starts_scheduler_before_yield_and_stops_it(monkeypatch):
    class AsyncContext:
        def __init__(self, value):
            self.value = value

        async def __aenter__(self):
            return self.value

        async def __aexit__(self, *_):
            return None

    connection = SimpleNamespace(run_sync=AsyncMock(), execute=AsyncMock())
    engine = SimpleNamespace(begin=lambda: AsyncContext(connection))
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: [])
            )
        )
    )
    scheduler_instance = SimpleNamespace(
        start=MagicMock(),
        shutdown=MagicMock(),
    )
    monkeypatch.setattr(main_module, "engine", engine)
    # Startup recovery (#185) has its own tests; this fake db can't run it.
    monkeypatch.setattr(main_module, "recover_orphaned_cycles", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        main_module,
        "ensure_agent_cycle_prompt_columns",
        AsyncMock(),
    )
    monkeypatch.setattr(
        main_module,
        "ensure_agent_cycle_policy_columns",
        AsyncMock(),
    )
    monkeypatch.setattr(
        main_module,
        "ensure_user_scheduler_column",
        AsyncMock(),
    )
    monkeypatch.setattr(
        main_module,
        "ensure_kill_switch_event_scope_columns",
        AsyncMock(),
    )
    scrub_policy_tokens = AsyncMock()
    monkeypatch.setattr(main_module, "ensure_policy_token_scrubbed", scrub_policy_tokens)
    monkeypatch.setattr(
        main_module,
        "AsyncSessionLocal",
        lambda: AsyncContext(db),
    )
    monkeypatch.setattr(
        main_module,
        "create_scheduler",
        MagicMock(return_value=scheduler_instance),
    )

    async with main_module.lifespan(main_module.app):
        assert main_module.app.state.scheduler is scheduler_instance
        scheduler_instance.start.assert_called_once()
        # Stored policy tokens from before #175 are scrubbed at startup.
        scrub_policy_tokens.assert_awaited_once_with(connection)

    scheduler_instance.shutdown.assert_called_once_with(wait=False)
    assert main_module.app.state.scheduler is None


@pytest.fixture
def scheduled_tick(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.values = {}

        def rpush(self, key, value):
            self.values.setdefault(key, []).append(value)

        def ltrim(self, key, _start, _end):
            self.values[key] = self.values[key][-100:]

        def expire(self, *_args):
            pass

        def lrange(self, key, start, end):
            values = self.values.get(key, [])
            return values[start:] if end == -1 else values[start:end + 1]

        def close(self):
            pass

    fake_redis = FakeRedis()
    monkeypatch.setattr(scheduler, "_new_redis_client", lambda: fake_redis)
    enabled_agent_ids = [uuid.uuid4(), uuid.uuid4()]
    query_session = _make_session(enabled_agent_ids)
    cycle_sessions = [
        SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    SimpleNamespace(scalar_one_or_none=lambda: agent_id),
                    SimpleNamespace(all=lambda: []),
                ]
            )
        )
        for agent_id in enabled_agent_ids
    ]
    sessions = iter([_SessionContext(None), query_session, *cycle_sessions])
    monkeypatch.setattr(
        scheduler,
        "AsyncSessionLocal",
        lambda: _SessionContext(next(sessions)),
    )
    monkeypatch.setattr(scheduler, "get_settings", lambda: Settings())
    monkeypatch.setattr(
        scheduler, "is_kill_switch_enabled", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(scheduler, "_fetch_market_clock", AsyncMock(return_value=_open_market()))
    # #215's reconciliation sweep is its own thing, tested on its own below; leave it
    # a no-op here so it doesn't need a session of its own in every other test's list.
    monkeypatch.setattr(scheduler, "_reconcile_all_open_orders", AsyncMock())
    run_cycle = AsyncMock()
    # The scheduled tick now evaluates the whole watchlist via run_watchlist_cycles
    # (one cycle per symbol); it is still invoked once per agent with the same args.
    monkeypatch.setattr(scheduler, "run_watchlist_cycles", run_cycle)
    return enabled_agent_ids, query_session, run_cycle


@pytest.mark.asyncio
async def test_scheduled_tick_runs_each_enabled_agent(scheduled_tick):
    agent_ids, query_session, run_cycle = scheduled_tick

    result = await scheduler.run_scheduled_cycles()

    assert result.status == "COMPLETED"
    assert result.enabled_agents == len(agent_ids)
    assert result.attempted_agents == len(agent_ids)
    assert result.successful_agents == len(agent_ids)
    assert run_cycle.await_count == len(agent_ids)
    assert [call.args[0] for call in run_cycle.await_args_list] == [
        agent_id for agent_id in agent_ids
    ]
    assert all(
        call.kwargs["trigger"] is CycleTrigger.SCHEDULED
        for call in run_cycle.await_args_list
    )
    assert "agent_configs.enabled IS true" in str(
        query_session.execute.await_args.args[0]
    )
    assert "users.scheduler_enabled IS true" in str(
        query_session.execute.await_args.args[0]
    )
    assert scheduler.get_tick_history(limit=1)[0] == result


@pytest.mark.asyncio
async def test_agent_schedule_does_not_run_for_paused_user(monkeypatch):
    query = None

    class SessionContext:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        async def execute(self, statement):
            nonlocal query
            query = statement
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    monkeypatch.setattr(scheduler, "AsyncSessionLocal", SessionContext)

    result = await scheduler.run_agent_schedule(uuid.uuid4())

    assert result is None
    assert query is not None
    assert "users.scheduler_enabled IS true" in str(query)


@pytest.mark.asyncio
async def test_scheduled_tick_history_records_market_closed_skip(scheduled_tick, monkeypatch):
    monkeypatch.setattr(
        scheduler,
        "_fetch_market_clock",
        AsyncMock(return_value=MarketClock(is_open=False)),
    )

    result = await scheduler.run_scheduled_cycles()

    assert result.status == "SKIPPED"
    assert scheduler.get_tick_history(limit=1)[0] == result


@pytest.mark.asyncio
async def test_scheduler_logs_returns_recent_global_and_owned_schedule_ticks(monkeypatch):
    schedule_id = uuid.uuid4()
    tick = SchedulerTickStatus(
        status="SKIPPED",
        reason="market_closed",
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        enabled_agents=1,
        attempted_agents=0,
        successful_agents=0,
        failed_agents=0,
        overlapping_agents=0,
    )
    monkeypatch.setattr(
        scheduler,
        "get_tick_history",
        lambda schedule_id=None, *, limit=50: [tick],
    )

    result = await get_scheduler_logs(
        limit=10,
        db=SimpleNamespace(
            execute=AsyncMock(
                return_value=SimpleNamespace(
                    scalars=lambda: SimpleNamespace(all=lambda: [schedule_id])
                )
            )
        ),
        current_user=SimpleNamespace(id=uuid.uuid4()),
    )

    assert len(result.logs) == 2
    assert result.logs[0].schedule_id is None
    assert result.logs[1].schedule_id == schedule_id
    assert all(entry.tick.reason == "market_closed" for entry in result.logs)


@pytest.mark.asyncio
async def test_scheduled_tick_skips_when_market_is_closed(scheduled_tick, monkeypatch):
    _, _, run_cycle = scheduled_tick
    monkeypatch.setattr(
        scheduler,
        "_fetch_market_clock",
        AsyncMock(return_value=MarketClock(is_open=False)),
    )

    result = await scheduler.run_scheduled_cycles()

    assert result.status == "SKIPPED"
    assert result.reason == "market_closed"
    run_cycle.assert_not_awaited()


@pytest.mark.asyncio
async def test_scheduled_tick_reconciles_broker_orders_even_when_market_is_closed(
    scheduled_tick, monkeypatch
):
    """#215: fills still get picked up on a market-closed tick, which never reaches
    the per-agent watchlist sweep that used to be reconciliation's only trigger."""
    monkeypatch.setattr(
        scheduler,
        "_fetch_market_clock",
        AsyncMock(return_value=MarketClock(is_open=False)),
    )
    reconcile = AsyncMock()
    monkeypatch.setattr(scheduler, "_reconcile_all_open_orders", reconcile)

    result = await scheduler.run_scheduled_cycles()

    assert result.status == "SKIPPED"
    assert result.reason == "market_closed"
    reconcile.assert_awaited_once()


@pytest.mark.asyncio
async def test_scheduled_tick_skips_when_kill_switch_is_enabled(
    scheduled_tick, monkeypatch, caplog
):
    _, _, run_cycle = scheduled_tick
    monkeypatch.setattr(
        scheduler, "is_kill_switch_enabled", AsyncMock(return_value=True)
    )

    with caplog.at_level(logging.WARNING):
        result = await scheduler.run_scheduled_cycles()

    assert result.status == "SKIPPED"
    assert result.reason == "kill_switch_enabled"
    run_cycle.assert_not_awaited()
    assert "kill switch is enabled" in caplog.text


@pytest.mark.asyncio
async def test_scheduled_tick_reconciles_broker_orders_even_when_kill_switch_is_enabled(
    scheduled_tick, monkeypatch
):
    """#215: fills still get picked up on a kill-switch tick, which never reaches the
    per-agent watchlist sweep that used to be reconciliation's only trigger."""
    monkeypatch.setattr(
        scheduler, "is_kill_switch_enabled", AsyncMock(return_value=True)
    )
    reconcile = AsyncMock()
    monkeypatch.setattr(scheduler, "_reconcile_all_open_orders", reconcile)

    result = await scheduler.run_scheduled_cycles()

    assert result.status == "SKIPPED"
    assert result.reason == "kill_switch_enabled"
    reconcile.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconcile_all_open_orders_only_touches_enabled_operator_owned_agents(
    db_session, monkeypatch
):
    """The sweep's own eligibility query (#215) must match who the scheduled tick
    would otherwise have run for, or it would reconcile agents that aren't live."""
    monkeypatch.setattr(scheduler, "AsyncSessionLocal", TestSessionLocal)
    eligible = await _seed_reconcile_agent()
    disabled = await _seed_reconcile_agent(enabled=False)
    viewer_owned = await _seed_reconcile_agent(role=UserRole.VIEWER)
    reconciled_ids: list[uuid.UUID] = []

    async def _record(_db, agent):
        reconciled_ids.append(agent.id)

    monkeypatch.setattr(scheduler, "reconcile_open_orders_for_agent", _record)

    await scheduler._reconcile_all_open_orders()

    assert eligible in reconciled_ids
    assert disabled not in reconciled_ids
    assert viewer_owned not in reconciled_ids


@pytest.mark.asyncio
async def test_scheduled_tick_skips_owners_who_are_not_operators(
    scheduled_tick, monkeypatch, caplog
):
    """#176: a demoted owner's schedule runs nothing, before any broker call."""
    agent_ids, query_session, run_cycle = scheduled_tick
    query_session.execute.return_value = SimpleNamespace(
        all=lambda: [(agent_ids[0], UserRole.VIEWER), (agent_ids[1], UserRole.AUDITOR)]
    )
    market_clock = AsyncMock(return_value=_open_market())
    monkeypatch.setattr(scheduler, "_fetch_market_clock", market_clock)

    with caplog.at_level(logging.WARNING):
        result = await scheduler.run_scheduled_cycles()

    assert result.status == "SKIPPED"
    assert result.reason == "owner_not_operator"
    assert result.enabled_agents == 2
    assert result.attempted_agents == 0
    run_cycle.assert_not_awaited()
    market_clock.assert_not_awaited()
    assert f"Scheduled cycle skipped for agent {agent_ids[0]}" in caplog.text
    assert scheduler.get_tick_history(limit=1)[0] == result


@pytest.mark.asyncio
async def test_scheduled_tick_runs_only_agents_with_operator_owners(
    scheduled_tick, monkeypatch, caplog
):
    agent_ids, _, run_cycle = scheduled_tick
    viewer_agent, operator_agent = agent_ids
    recheck = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(scalar_one_or_none=lambda: operator_agent)
        )
    )
    sessions = iter(
        [None, _make_session(agent_ids, [UserRole.VIEWER, UserRole.ADMIN]), recheck]
    )
    monkeypatch.setattr(
        scheduler, "AsyncSessionLocal", lambda: _SessionContext(next(sessions))
    )

    with caplog.at_level(logging.WARNING):
        result = await scheduler.run_scheduled_cycles()

    assert result.status == "COMPLETED"
    assert result.enabled_agents == 2
    assert result.attempted_agents == 1
    assert [call.args[0] for call in run_cycle.await_args_list] == [operator_agent]
    assert f"Scheduled cycle skipped for agent {viewer_agent}" in caplog.text
    # The pre-run re-check also requires an operator owner (a demotion mid-tick).
    assert "users.role IN" in str(recheck.execute.await_args.args[0])


@pytest.mark.asyncio
async def test_overlap_does_not_prevent_later_agent_cycle(scheduled_tick):
    agents, _, run_cycle = scheduled_tick
    run_cycle.side_effect = [
        CycleOverlapError("already running"),
        None,
    ]

    await scheduler.run_scheduled_cycles()

    assert run_cycle.await_count == len(agents)


@pytest.mark.asyncio
async def test_cycle_error_does_not_prevent_later_agent_cycle(scheduled_tick):
    agent_ids, _, run_cycle = scheduled_tick
    run_cycle.side_effect = [RuntimeError("cycle failed"), None]

    await scheduler.run_scheduled_cycles()

    assert run_cycle.await_count == len(agent_ids)


def test_scheduler_uses_configured_interval():
    scheduler_instance = scheduler.create_scheduler(Settings(scheduler_interval_minutes=15))

    job = scheduler_instance.get_job("scheduled-agent-cycles")

    assert job is not None
    assert job.trigger.interval.total_seconds() == 15 * 60
    assert job.func is scheduler.dispatch_scheduled_cycles
    assert job.args == (15,)


def test_agent_schedule_job_passes_interval_to_dispatcher():
    scheduler_instance = scheduler.create_scheduler(include_global_job=False)
    schedule_id = uuid.uuid4()

    scheduler.add_agent_schedule_job(scheduler_instance, schedule_id, 5)

    job = scheduler_instance.get_job(f"agent-schedule-{schedule_id}")
    assert job is not None
    assert job.func is scheduler.dispatch_agent_schedule
    assert job.args == (schedule_id, 5)


def test_scheduler_dispatch_deduplicates_interval_across_instances(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.keys = set()
            self.closed = False

        def set(self, key, value, *, nx, ex):
            assert nx is True
            assert ex == 600
            if key in self.keys:
                return None
            self.keys.add(key)
            return True

        def close(self):
            self.closed = True

    redis_client = FakeRedis()
    monkeypatch.setattr(scheduler, "_new_redis_client", lambda: redis_client)
    monkeypatch.setattr(scheduler.time, "time", lambda: 1_800)
    enqueue = MagicMock()

    first = scheduler._dispatch_once("global", 5, enqueue, "arg")
    duplicate = scheduler._dispatch_once("global", 5, enqueue, "arg")

    assert first is True
    assert duplicate is False
    assert enqueue.call_count == 1
    assert next(iter(redis_client.keys)) == "agent-scheduler:global:6"
    assert redis_client.closed is True


def test_scheduler_dispatch_releases_deduplication_key_on_enqueue_error(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.deleted = []

        def set(self, *_args, **_kwargs):
            return True

        def delete(self, key):
            self.deleted.append(key)

        def close(self):
            pass

    redis_client = FakeRedis()
    monkeypatch.setattr(scheduler, "_new_redis_client", lambda: redis_client)
    monkeypatch.setattr(scheduler.time, "time", lambda: 1_800)
    enqueue = MagicMock(side_effect=RuntimeError("broker unavailable"))

    with pytest.raises(RuntimeError, match="broker unavailable"):
        scheduler._dispatch_once("global", 5, enqueue)

    assert redis_client.deleted == ["agent-scheduler:global:6"]


def test_clear_runtime_state_revokes_tasks_and_deletes_app_keys(monkeypatch):
    class FakeRedis:
        def __init__(self):
            self.deleted = []

        def scan_iter(self, *, match):
            keys = {
                "agent-scheduler:tick-history:global",
                "celery-task-meta-result",
                "unacked",
            }
            return iter(key.encode() for key in keys if match.rstrip("*") in key)

        def delete(self, *keys):
            self.deleted.extend(keys)

        def close(self):
            pass

    inspector = SimpleNamespace(
        active=lambda: {"worker": [{"id": "active-task"}]},
        reserved=lambda: {"worker": [{"id": "reserved-task"}]},
        scheduled=lambda: {
            "worker": [{"request": {"id": "scheduled-task"}}]
        },
    )
    control = SimpleNamespace(
        inspect=lambda: inspector,
        revoke=MagicMock(),
        purge=MagicMock(return_value=4),
    )
    monkeypatch.setattr(
        scheduler,
        "celery_app",
        SimpleNamespace(control=control),
    )
    redis_client = FakeRedis()
    monkeypatch.setattr(scheduler, "_new_redis_client", lambda: redis_client)

    result = scheduler.clear_runtime_state()

    assert result["purged_tasks"] == 4
    assert result["revoked_task_ids"] == [
        "active-task",
        "reserved-task",
        "scheduled-task",
    ]
    assert len(result["deleted_redis_keys"]) == 3
    assert control.revoke.call_count == 3


def test_scheduler_tick_history_is_shared_through_redis(monkeypatch):
    class FakeRedis:
        values = {}

        def rpush(self, key, value):
            self.values.setdefault(key, []).append(value)

        def ltrim(self, key, _start, _end):
            self.values[key] = self.values[key][-100:]

        def expire(self, _key, seconds):
            assert seconds == 30 * 24 * 60 * 60

        def lrange(self, key, start, end):
            values = self.values.get(key, [])
            return values[start:] if end == -1 else values[start:end + 1]

        def close(self):
            pass

    redis_client = FakeRedis()
    monkeypatch.setattr(scheduler, "_new_redis_client", lambda: redis_client)
    monkeypatch.setattr(scheduler, "get_settings", lambda: Settings())
    tick = SchedulerTickStatus(
        status="COMPLETED",
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        enabled_agents=1,
        attempted_agents=1,
        successful_agents=1,
        failed_agents=0,
        overlapping_agents=0,
    )

    scheduler._store_tick_status(None, tick)

    assert scheduler.get_last_tick_status() == tick
    assert scheduler.get_tick_history(limit=1) == [tick]


@pytest.mark.asyncio
async def test_start_schedule_persists_interval_and_registers_job():
    schedule_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent = SimpleNamespace(id=uuid.uuid4(), enabled=True)
    scheduler_instance = SimpleNamespace(
        running=True,
        add_job=MagicMock(),
        get_job=lambda _: None,
    )
    schedule_job = SimpleNamespace(id=schedule_id, interval_minutes=5)
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(scheduler=scheduler_instance))
    )

    def assign_schedule_id(schedule):
        schedule.id = schedule_id

    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: agent),
                SimpleNamespace(scalar_one_or_none=lambda: None),
                SimpleNamespace(
                    scalars=lambda: SimpleNamespace(all=lambda: [schedule_job])
                ),
            ]
        ),
        scalar=AsyncMock(return_value=False),
        add=MagicMock(),
        flush=AsyncMock(),
        commit=AsyncMock(),
        refresh=AsyncMock(side_effect=assign_schedule_id),
    )
    user = SimpleNamespace(id=user_id, scheduler_enabled=False)
    result = await start_agent_schedule(
        ScheduleStartRequest(agent_id=agent.id, interval_minutes=5),
        request=request,
        db=db,
        current_user=user,
    )

    assert result.schedule.id == schedule_id
    assert result.schedule.interval_minutes == 5
    assert result.schedule.enabled is True
    assert user.scheduler_enabled is True
    scheduler_instance.add_job.assert_called_once()
    assert scheduler_instance.add_job.call_args.kwargs["minutes"] == 5
    assert scheduler_instance.add_job.call_count == 1


@pytest.mark.asyncio
async def test_start_schedule_recovers_from_concurrent_insert():
    schedule_id = uuid.uuid4()
    user_id = uuid.uuid4()
    agent = SimpleNamespace(id=uuid.uuid4(), enabled=True)
    winner_schedule = AgentSchedule(
        id=schedule_id,
        user_id=user_id,
        agent_id=agent.id,
        interval_minutes=10,
        enabled=True,
    )
    scheduler_instance = SimpleNamespace(
        running=True,
        add_job=MagicMock(),
        get_job=lambda _: None,
    )
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(scheduler=scheduler_instance))
    )
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                SimpleNamespace(scalar_one_or_none=lambda: agent),
                SimpleNamespace(scalar_one_or_none=lambda: None),
                SimpleNamespace(scalar_one_or_none=lambda: winner_schedule),
                SimpleNamespace(
                    scalars=lambda: SimpleNamespace(all=lambda: [winner_schedule])
                ),
            ]
        ),
        scalar=AsyncMock(return_value=False),
        add=MagicMock(),
        # #220: the unique violation now surfaces on the route's own explicit flush
        # (right before set_user_scheduler_switch's SELECT would otherwise autoflush
        # that same pending insert), not at commit().
        flush=AsyncMock(side_effect=[IntegrityError("duplicate schedule", {}, Exception())]),
        commit=AsyncMock(),
        rollback=AsyncMock(),
        refresh=AsyncMock(),
    )

    result = await start_agent_schedule(
        ScheduleStartRequest(agent_id=agent.id, interval_minutes=5),
        request=request,
        db=db,
        current_user=SimpleNamespace(id=user_id, scheduler_enabled=False),
    )

    assert result.schedule.id == schedule_id
    assert result.schedule.interval_minutes == 5
    assert winner_schedule.enabled is True
    db.rollback.assert_awaited_once()
    assert db.flush.await_count == 1
    assert db.commit.await_count == 1
    scheduler_instance.add_job.assert_called_once()


@pytest.mark.asyncio
async def test_stop_schedule_pauses_all_schedules_for_user():
    schedule = AgentSchedule(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        interval_minutes=5,
        enabled=True,
    )
    other_schedule_id = uuid.uuid4()
    scheduler_instance = SimpleNamespace(
        get_job=lambda _: SimpleNamespace(
            id="scheduled-job",
            next_run_time=None,
        ),
        remove_job=MagicMock(),
    )
    user = SimpleNamespace(id=schedule.user_id, scheduler_enabled=True)
    result = await stop_agent_schedule(
        schedule.id,
        request=SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(scheduler=scheduler_instance))
        ),
        db=SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    SimpleNamespace(scalar_one_or_none=lambda: schedule),
                    SimpleNamespace(
                        scalars=lambda: SimpleNamespace(
                            all=lambda: [schedule.id, other_schedule_id]
                        )
                    ),
                ]
            ),
            scalar=AsyncMock(return_value=True),
            add=MagicMock(),
            commit=AsyncMock(),
            refresh=AsyncMock(),
        ),
        current_user=user,
    )

    assert user.scheduler_enabled is False
    assert schedule.enabled is True
    assert result.enabled is False
    assert scheduler_instance.remove_job.call_count == 2


@pytest.mark.asyncio
async def test_scheduler_status_reports_scheduler_and_order_status():
    user_id = uuid.uuid4()
    cycle_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    schedule_id = uuid.uuid4()
    next_run_time = datetime.now(UTC)
    schedule = AgentSchedule(
        id=schedule_id,
        user_id=user_id,
        agent_id=agent_id,
        interval_minutes=5,
        enabled=True,
    )
    cycle = SimpleNamespace(
        id=cycle_id,
        agent_id=agent_id,
        status=CycleStatus.COMPLETED,
        started_at=next_run_time,
        completed_at=next_run_time,
        proposal_json={"action": "BUY", "symbol": "AAPL", "quantity": 1},
        approval=None,
        snapshot_json={},
    )
    order = BrokerOrder(
        id=uuid.uuid4(),
        decision_id=cycle_id,
        client_order_id="test-order-123",
        status=BrokerOrderStatus.FILLED,
        symbol="AAPL",
        side=OrderSide.BUY,
        requested_quantity=1,
        filled_quantity=1,
        average_fill_price=100,
    )
    result = await get_scheduler_status(
        request=SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    scheduler=SimpleNamespace(
                        running=True,
                        get_job=lambda _: SimpleNamespace(next_run_time=next_run_time),
                    )
                )
            )
        ),
        db=SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    SimpleNamespace(
                        scalars=lambda: SimpleNamespace(all=lambda: [schedule])
                    ),
                    SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [cycle])),
                    SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [order])),
                ]
            )
        ),
        current_user=SimpleNamespace(id=user_id, scheduler_enabled=True),
    )

    assert result.running is True
    assert result.next_run_time == next_run_time
    assert result.recent_cycles[0].cycle_id == cycle_id
    assert result.recent_cycles[0].execution_status == "FILLED"
    assert result.recent_cycles[0].orders[0].status == BrokerOrderStatus.FILLED
    assert "paper-order submission" in result.trade_execution_note


@pytest.mark.asyncio
async def test_scheduler_status_reports_when_proposal_has_no_order(monkeypatch):
    cycle = SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        status=CycleStatus.COMPLETED,
        started_at=datetime.now(UTC),
        completed_at=datetime.now(UTC),
        proposal_json={"action": "BUY", "symbol": "AAPL", "quantity": 1},
        approval=None,
        snapshot_json={},
    )
    monkeypatch.setattr(
        "app.agent.router.get_settings",
        lambda: Settings(scheduler_enabled=False),
    )
    result = await get_scheduler_status(
        request=SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(scheduler=None))),
        db=SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])),
                    SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [cycle])),
                    SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])),
                ]
            )
        ),
        current_user=SimpleNamespace(id=uuid.uuid4(), scheduler_enabled=True),
    )

    assert result.enabled is False
    assert result.running is False
    assert result.recent_cycles[0].execution_status == "NO_ORDER"
    assert result.recent_cycles[0].orders == []


@pytest.mark.asyncio
async def test_scheduler_status_reports_user_pause_for_all_schedules():
    schedule = AgentSchedule(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        interval_minutes=5,
        enabled=True,
    )
    result = await get_scheduler_status(
        request=SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(
                    scheduler=SimpleNamespace(
                        running=True,
                        get_job=lambda _: SimpleNamespace(next_run_time=None),
                    )
                )
            )
        ),
        db=SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [schedule])),
                    SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])),
                ]
            )
        ),
        current_user=SimpleNamespace(
            id=schedule.user_id,
            scheduler_enabled=False,
        ),
    )

    assert result.enabled is False
    assert result.running is False
    assert result.schedules[0].enabled is False
