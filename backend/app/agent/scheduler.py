"""Periodic entry point for enabled agent cycles.

Each tick runs either on a Celery worker (``SCHEDULER_EXECUTOR=celery``, the default)
or inside the API process (``SCHEDULER_EXECUTOR=inline``, #184). Both paths call the
same ``run_scheduled_cycles`` / ``run_agent_schedule`` functions, so the kill-switch,
market-closed and owner-role skips and the per-agent cycle lock apply either way.
"""

import asyncio
import logging
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from redis import Redis
from sqlalchemy import select

from app.agent.orchestrator import CycleOverlapError, run_watchlist_cycles
from app.agent.tasks import run_agent_schedule_task, run_scheduled_cycles_task
from app.broker.alpaca import AlpacaClient
from app.broker.reconcile import reconcile_open_orders_for_agent
from app.celery_app import celery_app
from app.core.config import Settings, get_settings
from app.core.constants import OPERATOR_ROLES
from app.db.enums import CycleTrigger
from app.db.models import (
    AgentConfig,
    AgentSchedule,
    TradingAccount,
    User,
)
from app.db.session import AsyncSessionLocal
from app.risk.kill_switch import is_kill_switch_enabled
from app.risk.market_hours import MarketClock, check_market_open, fetch_market_clock_for
from app.schemas import SchedulerTickStatus

logger = logging.getLogger(__name__)
_last_tick_status: SchedulerTickStatus | None = None
_schedule_tick_statuses: dict[UUID, SchedulerTickStatus] = {}
_tick_history: dict[UUID | None, deque[SchedulerTickStatus]] = defaultdict(
    lambda: deque(maxlen=100)
)
# Last interval slot each job ran in, for inline mode in this process (#184).
_claimed_inline_slots: dict[str, int] = {}


def _redis_configured() -> bool:
    """Redis is required for Celery, but optional for the inline executor."""
    return bool(get_settings().redis_url)


def _tick_history_key(schedule_id: UUID | None) -> str:
    return f"agent-scheduler:tick-history:{schedule_id or 'global'}"


def _new_redis_client() -> Redis:
    return Redis.from_url(
        get_settings().redis_url,
        socket_connect_timeout=2,
        socket_timeout=2,
    )


def get_last_tick_status(schedule_id: UUID | None = None) -> SchedulerTickStatus | None:
    if not _redis_configured():
        return _local_last_tick_status(schedule_id)
    try:
        redis_client = _new_redis_client()
        try:
            values = redis_client.lrange(_tick_history_key(schedule_id), -1, -1)
        finally:
            redis_client.close()
        if isinstance(values, list) and values:
            return SchedulerTickStatus.model_validate_json(values[0])
    except Exception:
        logger.exception("Unable to read scheduler tick status from Redis")
    return _local_last_tick_status(schedule_id)


def _local_last_tick_status(schedule_id: UUID | None) -> SchedulerTickStatus | None:
    if schedule_id is not None:
        return _schedule_tick_statuses.get(schedule_id)
    return _last_tick_status


def get_tick_history(
    schedule_id: UUID | None = None, *, limit: int = 50
) -> list[SchedulerTickStatus]:
    """Return recent shared tick summaries, newest first."""
    if not _redis_configured():
        return list(_tick_history[schedule_id])[-limit:][::-1]
    try:
        redis_client = _new_redis_client()
        try:
            values = redis_client.lrange(_tick_history_key(schedule_id), -limit, -1)
        finally:
            redis_client.close()
        if isinstance(values, list) and values:
            return [
                SchedulerTickStatus.model_validate_json(value)
                for value in reversed(values)
            ]
    except Exception:
        logger.exception("Unable to read scheduler tick history from Redis")
    return list(_tick_history[schedule_id])[-limit:][::-1]


def _store_tick_status(
    schedule_id: UUID | None,
    tick: SchedulerTickStatus,
) -> None:
    if not _redis_configured():
        return
    redis_client = _new_redis_client()
    try:
        key = _tick_history_key(schedule_id)
        redis_client.rpush(key, tick.model_dump_json())
        redis_client.ltrim(key, -100, -1)
        redis_client.expire(key, 30 * 24 * 60 * 60)
    except Exception:
        logger.exception("Unable to persist scheduler tick status in Redis")
    finally:
        redis_client.close()


_RUNTIME_REDIS_PATTERNS = (
    "agent-scheduler:*",
    "celery-task-meta-*",
    "unacked",
    "unacked_index",
)


def _decode_redis_key(key: bytes | str) -> str:
    return key.decode() if isinstance(key, bytes) else key


def inspect_runtime_state() -> dict[str, Any]:
    """Return Celery task state and application-owned Redis key names."""
    inspector = celery_app.control.inspect()
    redis_client = _new_redis_client()
    try:
        redis_keys: set[str] = set()
        for pattern in _RUNTIME_REDIS_PATTERNS:
            redis_keys.update(
                _decode_redis_key(key)
                for key in redis_client.scan_iter(match=pattern)
            )
        return {
            "workers": inspector.stats() or {},
            "active": inspector.active() or {},
            "reserved": inspector.reserved() or {},
            "scheduled": inspector.scheduled() or {},
            "redis_keys": sorted(redis_keys),
        }
    finally:
        redis_client.close()


def clear_runtime_state() -> dict[str, Any]:
    """Revoke Celery tasks, purge queued work, and delete application Redis keys."""
    inspector = celery_app.control.inspect()
    active = inspector.active() or {}
    reserved = inspector.reserved() or {}
    scheduled = inspector.scheduled() or {}
    task_ids = {
        task["id"]
        for task_list in [*active.values(), *reserved.values()]
        for task in task_list
        if isinstance(task, dict) and task.get("id")
    }
    task_ids.update(
        entry["request"]["id"]
        for task_list in scheduled.values()
        for entry in task_list
        if isinstance(entry, dict)
        and isinstance(entry.get("request"), dict)
        and entry["request"].get("id")
    )
    for task_id in task_ids:
        celery_app.control.revoke(task_id, terminate=True, signal="SIGTERM")

    purged_tasks = celery_app.control.purge() or 0
    redis_client = _new_redis_client()
    deleted_keys: set[str] = set()
    try:
        for pattern in _RUNTIME_REDIS_PATTERNS:
            keys = list(redis_client.scan_iter(match=pattern))
            if keys:
                redis_client.delete(*keys)
                deleted_keys.update(_decode_redis_key(key) for key in keys)
    finally:
        redis_client.close()

    return {
        "revoked_task_ids": sorted(task_ids),
        "purged_tasks": purged_tasks,
        "deleted_redis_keys": sorted(deleted_keys),
    }


async def _reconcile_all_open_orders() -> None:
    """Refresh broker_orders from Alpaca for every enabled, operator-owned agent (#215).

    Called from run_scheduled_cycles before its kill-switch and market-closed checks:
    reading isn't trading, so neither gate should hold up fills getting picked up, and
    this is the only way they get picked up at all while the kill switch is on or the
    market is closed (the watchlist sweep below never runs then). A failed sweep here
    is logged and never fails the tick.
    """
    try:
        async with AsyncSessionLocal() as db:
            agents_result = await db.execute(
                select(AgentConfig)
                .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
                .join(User, TradingAccount.user_id == User.id)
                .where(AgentConfig.enabled.is_(True), User.role.in_(OPERATOR_ROLES))
            )
            for agent in agents_result.scalars().all():
                await reconcile_open_orders_for_agent(db, agent)
    except Exception:
        logger.exception("Scheduled tick: broker order reconciliation sweep failed")


async def _fetch_market_clock(settings: Settings) -> MarketClock:
    if not settings.alpaca_api_key or not settings.alpaca_api_secret:
        raise ValueError("Alpaca API credentials are required to check market hours")

    async with AlpacaClient(
        api_key=settings.alpaca_api_key,
        api_secret=settings.alpaca_api_secret,
        base_url=settings.alpaca_paper_base_url,
    ) as alpaca:
        return await fetch_market_clock_for(alpaca)


async def run_scheduled_cycles(
    *, agent_id_filter: UUID | None = None, schedule_id: UUID | None = None
) -> SchedulerTickStatus:
    """Run one scheduled tick and publish its summary for monitoring."""
    global _last_tick_status

    started_at = datetime.now(UTC)
    enabled_agents = 0
    attempted_agents = 0
    successful_agents = 0
    failed_agents = 0
    overlapping_agents = 0

    def finish(status: str, reason: str | None = None) -> SchedulerTickStatus:
        global _last_tick_status
        _last_tick_status = SchedulerTickStatus(
            status=status,
            reason=reason,
            started_at=started_at,
            completed_at=datetime.now(UTC),
            enabled_agents=enabled_agents,
            attempted_agents=attempted_agents,
            successful_agents=successful_agents,
            failed_agents=failed_agents,
            overlapping_agents=overlapping_agents,
        )
        if schedule_id is not None:
            _schedule_tick_statuses[schedule_id] = _last_tick_status
        _tick_history[schedule_id].append(_last_tick_status)
        _store_tick_status(schedule_id, _last_tick_status)
        logger.info(
            "Scheduled tick finished: schedule_id=%s status=%s reason=%s "
            "enabled_agents=%d attempted_agents=%d successful_agents=%d "
            "failed_agents=%d overlapping_agents=%d",
            schedule_id,
            status,
            reason,
            enabled_agents,
            attempted_agents,
            successful_agents,
            failed_agents,
            overlapping_agents,
        )
        return _last_tick_status

    settings = get_settings()
    try:
        async with AsyncSessionLocal() as db:
            kill_switch_enabled = await is_kill_switch_enabled(db)
    except Exception:
        logger.exception("Scheduled agent tick failed while checking kill switch")
        return finish("FAILED", "kill_switch_check_failed")

    await _reconcile_all_open_orders()

    if kill_switch_enabled:
        logger.warning("Scheduled agent tick skipped: kill switch is enabled")
        return finish("SKIPPED", "kill_switch_enabled")

    try:
        async with AsyncSessionLocal() as db:
            query = (
                select(AgentConfig.id, User.role)
                .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
                .join(User, TradingAccount.user_id == User.id)
                .where(
                    AgentConfig.enabled.is_(True),
                    User.scheduler_enabled.is_(True),
                )
            )
            if agent_id_filter is not None:
                query = query.where(AgentConfig.id == agent_id_filter)
            else:
                scheduled_agent_ids = select(AgentSchedule.agent_id).where(
                    AgentSchedule.enabled.is_(True)
                )
                query = query.where(AgentConfig.id.not_in(scheduled_agent_ids))
            result = await db.execute(query)
            agent_rows = result.all()
    except Exception:
        logger.exception("Scheduled agent tick failed while loading enabled agents")
        return finish("FAILED", "agent_query_failed")

    enabled_agents = len(agent_rows)
    if not agent_rows:
        return finish("SKIPPED", "no_enabled_agents")

    # Only OPERATOR/ADMIN owners may run cycles (#176): a demoted owner's schedule keeps
    # ticking, but the tick runs nothing for them (no market clock, LLM or broker call).
    agent_ids: list[UUID] = []
    for agent_id, owner_role in agent_rows:
        if owner_role in OPERATOR_ROLES:
            agent_ids.append(agent_id)
        else:
            logger.warning(
                "Scheduled cycle skipped for agent %s: owner role %s is not OPERATOR or ADMIN",
                agent_id,
                owner_role,
            )
    if not agent_ids:
        return finish("SKIPPED", "owner_not_operator")

    try:
        clock = await _fetch_market_clock(settings)
    except Exception:
        logger.exception("Scheduled agent tick skipped: market clock check failed")
        return finish("FAILED", "market_clock_check_failed")

    market_hours = check_market_open(clock)
    if not market_hours.allowed:
        logger.info("Scheduled agent tick skipped: %s", market_hours.reason)
        return finish("SKIPPED", "market_closed")

    for agent_id in agent_ids:
        try:
            async with AsyncSessionLocal() as db:
                enabled_result = await db.execute(
                    select(AgentConfig.id)
                    .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
                    .join(User, TradingAccount.user_id == User.id)
                    .where(
                        AgentConfig.id == agent_id,
                        AgentConfig.enabled.is_(True),
                        User.scheduler_enabled.is_(True),
                        User.role.in_(OPERATOR_ROLES),
                    )
                )
                if enabled_result.scalar_one_or_none() is None:
                    continue
                attempted_agents += 1
                # Evaluate the whole watchlist this tick (one cycle per symbol).
                # The sweep expires stale approvals and runs the active-cycle gate
                # itself (once, before any broker read), so scheduled ticks get it
                # for free.
                await run_watchlist_cycles(
                    agent_id,
                    db,
                    trigger=CycleTrigger.SCHEDULED,
                )
            successful_agents += 1
        except CycleOverlapError:
            overlapping_agents += 1
            logger.info(
                "Scheduled cycle skipped for agent %s: cycle already in progress",
                agent_id,
            )
        except Exception:
            failed_agents += 1
            logger.exception("Scheduled cycle failed for agent %s", agent_id)

    if failed_agents and successful_agents:
        return finish("PARTIAL", "some_agent_cycles_failed")
    if failed_agents:
        return finish("FAILED", "agent_cycle_failed")
    if overlapping_agents and not successful_agents:
        return finish("SKIPPED", "all_agents_already_running")
    if overlapping_agents:
        return finish("PARTIAL", "some_agents_already_running")
    return finish("COMPLETED")


async def run_agent_schedule(schedule_id: UUID) -> SchedulerTickStatus | None:
    """Run one tick for a persisted schedule, if the schedule remains active."""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(AgentSchedule.agent_id)
            .join(AgentConfig, AgentConfig.id == AgentSchedule.agent_id)
            .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
            .join(User, TradingAccount.user_id == User.id)
            .where(
                AgentSchedule.id == schedule_id,
                AgentSchedule.enabled.is_(True),
                AgentConfig.enabled.is_(True),
                User.scheduler_enabled.is_(True),
            )
        )
        agent_id = result.scalar_one_or_none()
    if agent_id is None:
        return None
    return await run_scheduled_cycles(
        agent_id_filter=agent_id,
        schedule_id=schedule_id,
    )


def add_agent_schedule_job(
    scheduler: AsyncIOScheduler,
    schedule_id: UUID,
    interval_minutes: int,
) -> None:
    scheduler.add_job(
        dispatch_agent_schedule,
        trigger="interval",
        minutes=interval_minutes,
        args=[schedule_id, interval_minutes],
        id=f"agent-schedule-{schedule_id}",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )


def _dispatch_once(
    job_id: str,
    interval_minutes: int,
    enqueue: Callable[..., object],
    *args: object,
) -> bool:
    """Enqueue a scheduled task once per interval across API instances."""
    interval_seconds = interval_minutes * 60
    slot = int(time.time() // interval_seconds)
    key = f"agent-scheduler:{job_id}:{slot}"
    redis_client = _new_redis_client()
    try:
        acquired = redis_client.set(
            key,
            "queued",
            nx=True,
            ex=interval_seconds * 2,
        )
    finally:
        redis_client.close()
    if not acquired:
        logger.info("Skipping duplicate scheduler dispatch for %s", job_id)
        return False
    try:
        enqueue(*args)
    except Exception:
        redis_client = _new_redis_client()
        try:
            redis_client.delete(key)
        finally:
            redis_client.close()
        raise
    return True


def _claim_inline_slot(job_id: str, interval_minutes: int) -> bool:
    """Claim this interval slot for an inline tick; False if it already ran.

    The in-process record catches a duplicate in this API instance. With Redis it
    also takes the shared ``SET NX`` key, so a second instance would skip too. If
    Redis is configured but down, the tick still runs (one Render instance).
    """
    interval_seconds = interval_minutes * 60
    slot = int(time.time() // interval_seconds)
    if _claimed_inline_slots.get(job_id) == slot:
        logger.info("Skipping duplicate inline scheduler dispatch for %s", job_id)
        return False
    if _redis_configured():
        key = f"agent-scheduler:{job_id}:{slot}"
        try:
            redis_client = _new_redis_client()
            try:
                acquired = redis_client.set(key, "running", nx=True, ex=interval_seconds * 2)
            finally:
                redis_client.close()
        except Exception:
            logger.warning(
                "Redis unavailable for scheduler dedup of %s; running the tick anyway",
                job_id,
                exc_info=True,
            )
        else:
            if not acquired:
                logger.info("Skipping duplicate inline scheduler dispatch for %s", job_id)
                _claimed_inline_slots[job_id] = slot
                return False
    _claimed_inline_slots[job_id] = slot
    return True


async def _run_inline_once(
    job_id: str,
    interval_minutes: int,
    run: Callable[[], Awaitable[object]],
) -> bool:
    """Run one tick inside the API process, once per interval slot."""
    if not await asyncio.to_thread(_claim_inline_slot, job_id, interval_minutes):
        return False
    try:
        await run()
    except Exception:
        # The tick functions record their own failures; this only guards the
        # APScheduler job so one bad tick never stops later ones.
        logger.exception("Inline scheduled tick failed for %s", job_id)
    return True


def _inline_executor() -> bool:
    return get_settings().scheduler_executor == "inline"


async def dispatch_agent_schedule(schedule_id: UUID, interval_minutes: int) -> None:
    """Run one persisted schedule's tick, on a Celery worker or inline."""
    job_id = f"schedule-{schedule_id}"
    if _inline_executor():
        await _run_inline_once(
            job_id, interval_minutes, lambda: run_agent_schedule(schedule_id)
        )
        return
    await asyncio.to_thread(
        _dispatch_once,
        job_id,
        interval_minutes,
        run_agent_schedule_task.delay,
        str(schedule_id),
    )


async def dispatch_scheduled_cycles(interval_minutes: int) -> None:
    """Run a global scheduled tick, on a Celery worker or inline."""
    if _inline_executor():
        await _run_inline_once("global", interval_minutes, run_scheduled_cycles)
        return
    await asyncio.to_thread(
        _dispatch_once,
        "global",
        interval_minutes,
        run_scheduled_cycles_task.delay,
    )


def create_scheduler(
    settings: Settings | None = None, *, include_global_job: bool = True
) -> AsyncIOScheduler:
    """Create an interval scheduler; application lifespan owns its start/stop."""
    settings = settings or get_settings()
    scheduler = AsyncIOScheduler()
    if include_global_job:
        scheduler.add_job(
            dispatch_scheduled_cycles,
            trigger="interval",
            minutes=settings.scheduler_interval_minutes,
            args=[settings.scheduler_interval_minutes],
            id="scheduled-agent-cycles",
            max_instances=1,
            coalesce=True,
        )
    return scheduler