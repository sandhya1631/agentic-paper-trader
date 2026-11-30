"""Agent Router Endpoints (Story 2.3.2 / Issue #28).

Exposes HTTP endpoints for triggering manual agent cycles and querying cycle details.
"""

import asyncio
import hashlib
import hmac
import json
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.accounts.llm_keys import resolve_user_llm
from app.agent import orchestrator
from app.agent import scheduler as scheduler_service
from app.agent.approval import (
    evaluate_and_submit_cycle_trade,
    persistable_policy_result,
    policy_denied_comment,
)
from app.agent.llm_options import (
    effective_llm_keep_alive_minutes,
    effective_llm_timeout_seconds,
    stored_override,
)
from app.agent.orchestrator import AgentNotFoundError, CycleOverlapError, run_agent_cycle
from app.agent.prompt import STRATEGY_REGISTRY, get_prompt_definition
from app.agent.replay import ReplaySample, evaluate_replay
from app.agent.watchlist import normalize_watchlist
from app.audit import record_audit_event
from app.auth.dependencies import get_current_user, require_operator, require_roles
from app.broker.gateway import TradingDisabledError
from app.core.config import get_settings
from app.core.constants import (
    ACTIVE_CYCLE_STATUSES,
    AGENT_SCHEDULE_UPDATED,
    ALPACA_PROVIDER,
    CUSTOM_STRATEGY_VERSION,
    DEFAULT_STRATEGY_VERSION,
    DEFAULT_WATCHLIST,
    DYNAMIC_STRATEGY_VERSION,
    INTERRUPTIBLE_CYCLE_STATUSES,
    ORPHANABLE_CYCLE_STATUSES,
)
from app.db.enums import (
    ApprovalStatus,
    BrokerOrderStatus,
    CycleStatus,
    CycleTrigger,
    DecisionAction,
    PolicyDecisionType,
    UserRole,
)
from app.db.models import (
    AgentConfig,
    AgentCycle,
    AgentSchedule,
    BrokerOrder,
    CustomStrategy,
    CycleApproval,
    PolicySet,
    TradingAccount,
    User,
)
from app.db.session import get_db
from app.llm.base import LLMUnavailableError
from app.llm.factory import get_llm_client
from app.risk.kill_switch import (
    EnvironmentKillSwitchOverrideError,
    get_kill_switch_control,
    get_latest_activation_reason,
    list_kill_switch_events,
    set_kill_switch,
    set_user_scheduler_switch,
)
from app.schemas import (
    AgentConfigDetailRead,
    AgentConfigRead,
    AgentConfigUpdate,
    AgentScheduleRead,
    ApprovalAction,
    ApprovalRead,
    CustomStrategyCreate,
    CustomStrategyRead,
    CustomStrategyUpdate,
    CycleListRead,
    CycleRead,
    CycleTokenUsageRead,
    KillSwitchEventRead,
    KillSwitchRead,
    KillSwitchUpdate,
    PendingApprovalRead,
    ReplayMetricsRead,
    ReplayRequest,
    ScheduledCycleStatus,
    ScheduledOrderStatus,
    SchedulerLogsRead,
    SchedulerStatusRead,
    SchedulerTickLog,
    ScheduleStartRead,
    ScheduleStartRequest,
    StrategyRead,
    StrategyUpdate,
)

router = APIRouter(prefix="/agent", tags=["agent"])


@router.get(
    "/strategies",
    response_model=list[StrategyRead],
    summary="List registered strategy prompts",
)
async def list_strategies(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[StrategyRead]:
    """Return strategy versions available for agent selection."""
    strategies = [
        StrategyRead(
            version=version,
            revision=definition.revision,
            name=definition.name,
            summary=definition.summary,
        )
        for version, definition in STRATEGY_REGISTRY.items()
    ]
    strategies.append(
        StrategyRead(
            version=DYNAMIC_STRATEGY_VERSION,
            revision="runtime",
            name="Dynamic (auto-selected)",
            summary=(
                "Each cycle picks a strategy automatically from data quality, "
                "market regime, and relative volume."
            ),
            selectable_mode="DYNAMIC",
        )
    )
    custom_result = await db.execute(
        select(CustomStrategy)
        .where(CustomStrategy.user_id == current_user.id, CustomStrategy.is_active.is_(True))
        .order_by(CustomStrategy.created_at, CustomStrategy.id)
    )
    strategies.extend(
        StrategyRead(
            version=f"{CUSTOM_STRATEGY_VERSION}:{strategy.id}",
            revision=f"custom-1.0.0+v{strategy.version}",
            name=strategy.name,
            summary="User-defined strategy",
            selectable_mode="CUSTOM",
            custom_strategy_id=strategy.id,
        )
        for strategy in custom_result.scalars()
    )
    return strategies


@router.get(
    "/custom-strategies",
    response_model=list[CustomStrategyRead],
    summary="List the caller's custom strategies",
)
async def list_custom_strategies(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[CustomStrategyRead]:
    result = await db.execute(
        select(CustomStrategy)
        .where(CustomStrategy.user_id == current_user.id)
        .order_by(CustomStrategy.created_at, CustomStrategy.id)
    )
    return [CustomStrategyRead.model_validate(item) for item in result.scalars()]


@router.post(
    "/custom-strategies",
    response_model=CustomStrategyRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create a custom strategy",
)
async def create_custom_strategy(
    body: CustomStrategyCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> CustomStrategyRead:
    strategy = CustomStrategy(
        user_id=current_user.id,
        name=body.name.strip(),
        instructions=body.instructions.strip(),
    )
    db.add(strategy)
    await db.commit()
    await db.refresh(strategy)
    return CustomStrategyRead.model_validate(strategy)


@router.put(
    "/custom-strategies/{strategy_id}",
    response_model=CustomStrategyRead,
    summary="Create a new version of a custom strategy",
)
async def update_custom_strategy(
    strategy_id: uuid.UUID,
    body: CustomStrategyUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> CustomStrategyRead:
    result = await db.execute(
        select(CustomStrategy).where(
            CustomStrategy.id == strategy_id,
            CustomStrategy.user_id == current_user.id,
        )
    )
    strategy = result.scalar_one_or_none()
    if strategy is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Strategy not found")
    if body.name is None and body.instructions is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one strategy field must be provided",
        )
    if body.name is not None:
        strategy.name = body.name.strip()
    if body.instructions is not None:
        strategy.instructions = body.instructions.strip()
    strategy.version += 1
    record_audit_event(
        db,
        event_type="CUSTOM_STRATEGY_UPDATED",
        entity_type="custom_strategy",
        entity_id=strategy.id,
        actor_id=current_user.id,
        details={"version": strategy.version},
    )
    await db.commit()
    await db.refresh(strategy)
    return CustomStrategyRead.model_validate(strategy)


@router.put(
    "/{agent_id}/strategy",
    response_model=AgentConfigDetailRead,
    summary="Select an agent strategy prompt",
)
async def update_agent_strategy(
    agent_id: uuid.UUID,
    body: StrategyUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> AgentConfigRead:
    """Update an owned agent's strategy when it has no active cycle."""
    custom_strategy = None
    custom_version = body.strategy_version.startswith(f"{CUSTOM_STRATEGY_VERSION}:")
    if body.strategy_version == CUSTOM_STRATEGY_VERSION or custom_version:
        custom_strategy_id = body.custom_strategy_id
        if custom_strategy_id is None and custom_version:
            try:
                custom_strategy_id = uuid.UUID(
                    body.strategy_version.split(":", maxsplit=1)[1]
                )
            except (IndexError, ValueError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Invalid custom strategy selection",
                ) from exc
        if custom_strategy_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="custom_strategy_id is required for a custom strategy",
            )
        custom_result = await db.execute(
            select(CustomStrategy).where(
                CustomStrategy.id == custom_strategy_id,
                CustomStrategy.user_id == current_user.id,
                CustomStrategy.is_active.is_(True),
            )
        )
        custom_strategy = custom_result.scalar_one_or_none()
        if custom_strategy is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Custom strategy not found"
            )
    elif body.strategy_version != DYNAMIC_STRATEGY_VERSION:
        try:
            get_prompt_definition(body.strategy_version)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

    result = await db.execute(
        select(AgentConfig)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .where(
            AgentConfig.id == agent_id,
            TradingAccount.user_id == current_user.id,
        )
    )
    agent = result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    # Any one active cycle is enough: a REQUIRED sweep can park several
    # PENDING_APPROVAL cycles, and scalar_one_or_none() would raise on them (#209).
    active_result = await db.execute(
        select(AgentCycle.id)
        .where(
            AgentCycle.agent_id == agent.id,
            AgentCycle.status.in_(ACTIVE_CYCLE_STATUSES),
        )
        .limit(1)
    )
    if active_result.scalars().first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot change strategy while the agent has an active cycle.",
        )

    previous_strategy_version = agent.strategy_version
    previous_custom_strategy_id = agent.custom_strategy_id
    selected_strategy_version = (
        CUSTOM_STRATEGY_VERSION if custom_strategy is not None else body.strategy_version
    )
    agent.strategy_version = selected_strategy_version
    agent.custom_strategy_id = custom_strategy.id if custom_strategy else None
    agent.version += 1
    if (
        previous_strategy_version != selected_strategy_version
        or (
            custom_strategy is not None
            and previous_custom_strategy_id != custom_strategy.id
        )
    ):
        record_audit_event(
            db,
            event_type="AGENT_STRATEGY_UPDATED",
            entity_type="agent_config",
            entity_id=agent.id,
            actor_id=current_user.id,
            details={
                "changes": {
                    "strategy_version": {
                        "from": previous_strategy_version,
                        "to": selected_strategy_version,
                    }
                }
            },
        )
    await db.commit()
    await db.refresh(agent)
    return _agent_config_detail(agent)


@router.get(
    "/kill-switch",
    response_model=KillSwitchRead,
    summary="Get global trading kill-switch state (admin only)",
)
async def get_kill_switch(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> KillSwitchRead:
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admin role required")
    settings = get_settings()
    control = await get_kill_switch_control(db)
    enabled = settings.kill_switch_enabled or bool(control and control.kill_switch_enabled)
    return KillSwitchRead(
        enabled=enabled,
        enforced_by_environment=settings.kill_switch_enabled,
        updated_at=control.updated_at if control else None,
        updated_by=control.updated_by if control else None,
        reason=await get_latest_activation_reason(db) if enabled else None,
    )


@router.get(
    "/kill-switch/events",
    response_model=list[KillSwitchEventRead],
    summary="Audit trail of kill-switch changes, newest first (admin only)",
)
async def list_kill_switch_audit(
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[KillSwitchEventRead]:
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admin role required")
    events = await list_kill_switch_events(db, limit)

    # Denormalize emails for the UI (#169) in one extra query, rather than making
    # it resolve actor_id/target_user_id itself. None for a user who no longer
    # exists (both columns are ON DELETE SET NULL).
    user_ids = {e.actor_id for e in events if e.actor_id} | {
        e.target_user_id for e in events if e.target_user_id
    }
    emails_by_id: dict[uuid.UUID, str] = {}
    if user_ids:
        rows = await db.execute(select(User.id, User.email).where(User.id.in_(user_ids)))
        emails_by_id = {row.id: row.email for row in rows}

    return [
        KillSwitchEventRead(
            id=event.id,
            occurred_at=event.occurred_at,
            actor_id=event.actor_id,
            previous_enabled=event.previous_enabled,
            new_enabled=event.new_enabled,
            outcome=event.outcome,
            reason=event.reason,
            scope=event.scope,
            target_user_id=event.target_user_id,
            actor_email=emails_by_id.get(event.actor_id) if event.actor_id else None,
            target_user_email=(
                emails_by_id.get(event.target_user_id) if event.target_user_id else None
            ),
        )
        for event in events
    ]


@router.put(
    "/kill-switch",
    response_model=KillSwitchRead,
    summary="Enable or disable the global trading kill switch (admin only)",
)
async def update_kill_switch(
    body: KillSwitchUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> KillSwitchRead:
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admin role required")
    try:
        control = await set_kill_switch(
            db,
            enabled=body.enabled,
            actor_id=current_user.id,
            reason=body.reason,
        )
    except EnvironmentKillSwitchOverrideError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    settings = get_settings()
    return KillSwitchRead(
        enabled=settings.kill_switch_enabled or control.kill_switch_enabled,
        enforced_by_environment=settings.kill_switch_enabled,
        updated_at=control.updated_at,
        updated_by=control.updated_by,
        reason=body.reason if body.enabled else None,
    )


_NO_AGENT_DETAIL = "No agent configured yet. Trigger a cycle to create your default agent."
# 409 when an approval can't take the agent's cycle lock (#185); the UI matches
# "agent is busy running a cycle".
APPROVAL_AGENT_BUSY_DETAIL = (
    "The agent is busy running a cycle, so nothing was sent and the approval is still "
    "pending. Retry when the current cycle or watchlist sweep finishes."
)


def _agent_config_not_found(agent_id: uuid.UUID | None) -> HTTPException:
    """404 for GET/PATCH /agent/config. A named agent_id that the caller doesn't own (or
    that doesn't exist) is "Agent not found", which reveals nothing about other users'
    agents; without an agent_id the caller simply has no agent yet."""
    detail = "Agent not found" if agent_id is not None else _NO_AGENT_DETAIL
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


async def _get_owned_agent(
    db: AsyncSession,
    user_id: uuid.UUID,
    agent_id: uuid.UUID | None = None,
    *,
    for_update: bool = False,
) -> AgentConfig | None:
    """Return the caller's agent (a specific one when agent_id is given), else None.

    Ownership runs AgentConfig -> TradingAccount.user_id. The deterministic order means
    the agent GET/PATCH /agent/config edits is the same agent POST /agent/cycles/run runs.
    """
    stmt = (
        select(AgentConfig)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .where(TradingAccount.user_id == user_id)
    )
    if agent_id is not None:
        stmt = stmt.where(AgentConfig.id == agent_id)
    stmt = stmt.order_by(AgentConfig.created_at, AgentConfig.id).limit(1)
    if for_update:
        stmt = stmt.with_for_update(of=AgentConfig)
    return (await db.execute(stmt)).scalar_one_or_none()


def _agent_config_detail(agent: AgentConfig) -> AgentConfigDetailRead:
    """The GET/PATCH /agent/config response, with the watchlist normalized (#179).

    A stored list may predate the PATCH validation (e.g. `["aapl", "AAPL"]` from an
    earlier SQL edit). Returning the canonical list the cycles actually use (trimmed,
    upper-case, de-duplicated) keeps the Settings card from loading with unsaved
    changes; the stored row itself is left as it is.
    """
    settings = get_settings()
    detail = AgentConfigDetailRead.model_validate(
        {
            **AgentConfigRead.model_validate(agent).model_dump(),
            "watchlist": normalize_watchlist(agent.watchlist),
            "llm_timeout_seconds": effective_llm_timeout_seconds(agent, settings),
            "llm_keep_alive_minutes": effective_llm_keep_alive_minutes(agent, settings),
            "llm_timeout_default_seconds": settings.ollama_timeout_seconds,
            "llm_keep_alive_default_minutes": settings.ollama_keep_alive_minutes,
        }
    )
    return detail


@router.get(
    "/config",
    response_model=AgentConfigDetailRead,
    summary="Get the caller's agent configuration",
)
async def get_agent_config(
    agent_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AgentConfigDetailRead:
    """Return the caller's agent config. Never provisions an agent (404 when none)."""
    agent = await _get_owned_agent(db, current_user.id, agent_id)
    if agent is None:
        raise _agent_config_not_found(agent_id)
    return _agent_config_detail(agent)


@router.patch(
    "/config",
    response_model=AgentConfigDetailRead,
    summary="Update the caller's agent watchlist, approval mode or Ollama options (operator)",
)
async def update_agent_config(
    body: AgentConfigUpdate,
    agent_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> AgentConfigDetailRead:
    """Apply the changed fields and audit them in the same commit.

    Only the watchlist, approval mode and the Ollama timeout / keep-alive (#203) are
    editable (the body forbids every other field). OPERATOR/ADMIN only: switching to
    AUTO removes human review, which a VIEWER (who cannot approve trades) must not be
    able to do. The next cycle reads the new
    values; risk policies still gate every order.
    """
    agent = await _get_owned_agent(db, current_user.id, agent_id, for_update=True)
    if agent is None:
        raise _agent_config_not_found(agent_id)

    changes: dict[str, dict[str, Any]] = {}
    current_watchlist = list(agent.watchlist or [])
    if body.watchlist is not None and body.watchlist != current_watchlist:
        changes["watchlist"] = {"from": current_watchlist, "to": list(body.watchlist)}
        # Assign a NEW list: the JSON column is not mutation-tracked.
        agent.watchlist = list(body.watchlist)
    if body.approval_mode is not None and body.approval_mode != agent.approval_mode:
        changes["approval_mode"] = {
            "from": agent.approval_mode.value,
            "to": body.approval_mode.value,
        }
        agent.approval_mode = body.approval_mode
    # #203: the Ollama timeout / keep-alive. A value equal to the server default is stored
    # as NULL ("follow the default"), so a later env change reaches this agent again; that
    # also clears an override that happens to equal a new default. Only an EFFECTIVE change
    # is audited (old -> new), like the other fields.
    settings = get_settings()
    if body.llm_timeout_seconds is not None:
        old_timeout = effective_llm_timeout_seconds(agent, settings)
        if body.llm_timeout_seconds != old_timeout:
            changes["llm_timeout_seconds"] = {"from": old_timeout, "to": body.llm_timeout_seconds}
        agent.llm_timeout_seconds = stored_override(
            body.llm_timeout_seconds, settings.ollama_timeout_seconds
        )
    if body.llm_keep_alive_minutes is not None:
        old_keep_alive = effective_llm_keep_alive_minutes(agent, settings)
        if body.llm_keep_alive_minutes != old_keep_alive:
            changes["llm_keep_alive_minutes"] = {
                "from": old_keep_alive,
                "to": body.llm_keep_alive_minutes,
            }
        agent.llm_keep_alive_minutes = stored_override(
            body.llm_keep_alive_minutes, settings.ollama_keep_alive_minutes
        )

    if changes:
        agent.version += 1
        record_audit_event(
            db,
            event_type="AGENT_CONFIG_UPDATED",
            entity_type="agent_config",
            entity_id=agent.id,
            actor_id=current_user.id,
            details={"changes": changes},
        )
    if changes or db.is_modified(agent):
        await db.commit()
        await db.refresh(agent)
    return _agent_config_detail(agent)


@router.post(
    "/cycles/run", response_model=CycleRead, summary="Trigger manual agent cycle (operator)"
)
async def trigger_manual_cycle(
    agent_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> Any:
    """Manually trigger one execution cycle for an agent.

    Auto-creates a default agent if none exists. OPERATOR/ADMIN only (#176): a cycle can
    trade, and the role dependency rejects a VIEWER before any provisioning, LLM or
    broker call.
    """
    if agent_id is None:
        agent = await _get_owned_agent(db, current_user.id)
        if not agent:
            # Auto-provision default TradingAccount, PolicySet, and AgentConfig for instant testing
            acc_stmt = select(TradingAccount).where(TradingAccount.user_id == current_user.id)
            acc_res = await db.execute(acc_stmt)
            account = acc_res.scalar_one_or_none()
            if not account:
                account = TradingAccount(
                    user_id=current_user.id,
                    provider=ALPACA_PROVIDER,
                    encrypted_api_key="demo_encrypted_key",
                    encrypted_api_secret="demo_encrypted_secret",
                    is_paper=True,
                    is_connected=True,
                )
                db.add(account)
                await db.flush()

            pol_stmt = select(PolicySet).where(PolicySet.is_active).limit(1)
            pol_res = await db.execute(pol_stmt)
            policy_set = pol_res.scalar_one_or_none()
            if not policy_set:
                policy_set = PolicySet(version="P-DEFAULT", limits_json={}, is_active=True)
                db.add(policy_set)
                await db.flush()

            from app.db.enums import ApprovalMode
            agent = AgentConfig(
                account_id=account.id,
                policy_set_id=policy_set.id,
                name="Default Momentum Agent",
                watchlist=list(DEFAULT_WATCHLIST),
                strategy_version=DEFAULT_STRATEGY_VERSION,
                cadence_minutes=15,
                approval_mode=ApprovalMode.REQUIRED,
                enabled=True,
                model_provider="ollama",
                model_name="llama3.1",
            )
            db.add(agent)
            await db.commit()
            await db.refresh(agent)

        target_agent_id = agent.id
    else:
        agent = await _get_owned_agent(db, current_user.id, agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail="Agent not found")
        target_agent_id = agent.id

    try:
        cycle = await run_agent_cycle(
            target_agent_id, db, trigger=CycleTrigger.MANUAL
        )
        return cycle
    except LLMUnavailableError as exc:
        # Misconfigured or unreachable LLM (#160): the cycle is recorded FAILED with
        # LLM_UNAVAILABLE; tell the operator so instead of a 404 or a generic 500.
        # Caught here on purpose, not left to main.py's app-wide handler: the
        # `except Exception` below would otherwise turn it into a 500.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=exc.detail
        ) from exc
    except AgentNotFoundError as exc:
        # Only a missing agent is a 404; any other error inside the cycle is not "not
        # found" (#160) and falls through to the generic 500 below.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from exc
    except CycleOverlapError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Agent cycle failed: {exc}",
        ) from exc


@router.post(
    "/replay",
    response_model=ReplayMetricsRead,
    summary="Evaluate a strategy against historical samples without trading",
)
async def run_replay(
    body: ReplayRequest,
    current_user: User = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> ReplayMetricsRead:
    """Run offline strategy evaluation on the caller's own AI key, else the server's LLM.

    The submitted bars are evaluated in memory. This endpoint never creates
    cycles, reads broker state, submits orders, or changes portfolio state.
    An unavailable LLM (no key with the server fallback off, building the client or any
    generate call) answers 503 through the app-wide LLMUnavailableError handler in
    main.py (#160, #191).

    OPERATOR/ADMIN only (#188): registration is open and each sample is a paid LLM
    call, so a VIEWER must not be able to run one.
    """
    llm_client = (
        await resolve_user_llm(db, current_user.id, server_client=get_llm_client)
    ).client
    try:
        samples = [
            ReplaySample(
                symbols=sample.symbols,
                bars_per_symbol=sample.bars_per_symbol,
                account_info=sample.account_info,
                positions=sample.positions,
                open_orders=sample.open_orders,
                market_open=sample.market_open,
                next_prices=sample.next_prices,
            )
            for sample in body.samples
        ]
        metrics = await evaluate_replay(
            samples,
            strategy_version=body.strategy_version,
            llm_factory=lambda: llm_client,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    return ReplayMetricsRead.model_validate(metrics)


@router.get(
    "/cycles",
    response_model=CycleListRead,
    summary="List agent cycles for the current user (paginated, newest first)",
)
async def list_agent_cycles(
    limit: int = 20,
    offset: int = 0,
    started_after: datetime | None = None,
    started_before: datetime | None = None,
    action: DecisionAction | None = None,
    status_filter: CycleStatus | None = Query(default=None, alias="status"),
    policy_decision: PolicyDecisionType | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CycleListRead:
    """Return the authenticated user's agent cycles, newest first, paginated.

    Shared read surface for the dashboard cycle-history (#79), decision timeline
    (#81), and audit history (#82). Covers both MANUAL and SCHEDULED cycles and is
    ownership-scoped: a user only ever sees cycles belonging to their own agents.

    Every filter is optional and they AND together. ``action`` matches the LLM's
    proposed action (``proposal_json.action``); ``policy_decision`` matches the
    cycle's overall, first-class outcome (ALLOW/DENY/RESIZE/NOT_EVALUATED) rather
    than any single policy's result, which would need a slower, unindexed JSON
    search over ``policy_result_json.evaluations`` (#82's noted follow-up).
    """
    if not 1 <= limit <= 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")
    if offset < 0:
        raise HTTPException(status_code=422, detail="offset must be >= 0")
    if started_after is not None and started_before is not None and started_after > started_before:
        raise HTTPException(
            status_code=422, detail="started_after must not be after started_before"
        )

    owned_cycles = (
        select(AgentCycle)
        .join(AgentConfig, AgentCycle.agent_id == AgentConfig.id)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .where(TradingAccount.user_id == current_user.id)
    )
    if started_after is not None:
        owned_cycles = owned_cycles.where(AgentCycle.started_at >= started_after)
    if started_before is not None:
        owned_cycles = owned_cycles.where(AgentCycle.started_at <= started_before)
    if action is not None:
        # proposal_json is a plain JSON column (not JSONB), so comparing it to a
        # string needs the explicit as_string() cast - Postgres has no json = text
        # operator (confirmed: raises UndefinedFunctionError without this).
        owned_cycles = owned_cycles.where(
            AgentCycle.proposal_json["action"].as_string() == action.value
        )
    if status_filter is not None:
        owned_cycles = owned_cycles.where(AgentCycle.status == status_filter)
    if policy_decision is not None:
        owned_cycles = owned_cycles.where(AgentCycle.policy_decision == policy_decision.value)

    total = await db.scalar(
        select(func.count()).select_from(owned_cycles.subquery())
    ) or 0

    result = await db.execute(
        owned_cycles.options(selectinload(AgentCycle.approval))
        # Secondary sort by id keeps pagination deterministic when two cycles
        # share a started_at, so pages never overlap or skip a row.
        .order_by(AgentCycle.started_at.desc(), AgentCycle.id.desc())
        .limit(limit)
        .offset(offset)
    )
    cycles = result.scalars().all()

    next_offset = offset + limit if offset + limit < total else None
    return CycleListRead(
        items=[CycleRead.model_validate(cycle) for cycle in cycles],
        total=total,
        limit=limit,
        offset=offset,
        next_offset=next_offset,
    )


@router.get("/cycles/{cycle_id}", response_model=CycleRead, summary="Retrieve agent cycle status")
async def get_cycle_status(
    cycle_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Any:
    """Retrieve details and proposal status of a specific agent cycle."""
    stmt = (
        select(AgentCycle)
        .join(AgentConfig, AgentCycle.agent_id == AgentConfig.id)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .options(selectinload(AgentCycle.approval))
        .where(
            AgentCycle.id == cycle_id,
            TradingAccount.user_id == current_user.id,
        )
    )
    res = await db.execute(stmt)
    cycle = res.scalar_one_or_none()
    if not cycle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"AgentCycle '{cycle_id}' not found.",
        )
    return cycle


@router.post(
    "/cycles/{cycle_id}/cancel",
    response_model=CycleRead,
    summary="Cancel an active manual agent cycle",
)
async def cancel_manual_cycle(
    cycle_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CycleRead:
    """Cancel an owned manual cycle before it can validate or execute a trade."""
    stmt = (
        select(AgentCycle)
        .join(AgentConfig, AgentCycle.agent_id == AgentConfig.id)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .options(selectinload(AgentCycle.approval))
        .where(
            AgentCycle.id == cycle_id,
            TradingAccount.user_id == current_user.id,
        )
        # Locks only the AgentCycle row, matching the orchestrator's own
        # `_cycle_closed_elsewhere` row lock: whichever of the two commits first
        # wins, and the other blocks and then re-reads the fresh status - no
        # lost update of a cancellation racing an in-flight cycle phase.
        .with_for_update(of=AgentCycle)
    )
    result = await db.execute(stmt)
    cycle = result.scalar_one_or_none()
    if cycle is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"AgentCycle '{cycle_id}' not found.",
        )
    if cycle.trigger != CycleTrigger.MANUAL:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only manually triggered cycles can be cancelled.",
        )
    if cycle.status not in INTERRUPTIBLE_CYCLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cycle cannot be cancelled from status {cycle.status}.",
        )

    cycle.status = CycleStatus.CANCELLED
    cycle.failure_code = "MANUAL_CYCLE_CANCELLED"
    cycle.failure_message = "Cancelled by the authenticated user."
    cycle.completed_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(cycle)
    return CycleRead.model_validate(cycle)


@router.get(
    "/cycles/{cycle_id}/token-usage",
    response_model=CycleTokenUsageRead,
    summary="Retrieve cycle token usage and remaining context capacity",
)
async def get_cycle_token_usage(
    cycle_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CycleTokenUsageRead:
    """Return persisted model-context measurements for an owned cycle."""
    stmt = (
        select(AgentCycle)
        .join(AgentConfig, AgentCycle.agent_id == AgentConfig.id)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .where(
            AgentCycle.id == cycle_id,
            TradingAccount.user_id == current_user.id,
        )
    )
    result = await db.execute(stmt)
    cycle = result.scalar_one_or_none()
    if cycle is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"AgentCycle '{cycle_id}' not found.",
        )

    snapshot = cycle.snapshot_json or {}
    observability = snapshot.get("observability")
    if not isinstance(observability, dict):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Token usage is not available until the cycle builds model context.",
        )

    try:
        return CycleTokenUsageRead(
            cycle_id=cycle.id,
            estimated_input_tokens=observability["estimated_input_tokens"],
            model_window_tokens=observability["model_window_tokens"],
            remaining_context_tokens=observability["remaining_context_tokens"],
            context_over_limit=observability["context_over_limit"],
            context_truncated=observability.get("context_truncated", False),
            context_chars=observability["context_chars"],
            system_prompt_chars=observability["system_prompt_chars"],
            symbols=observability["symbols"],
            bars_used=observability["bars_used"],
            account_data_status=observability["account_data_status"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Cycle token usage data is malformed.",
        ) from exc


def _job_id(schedule_id: uuid.UUID) -> str:
    return f"agent-schedule-{schedule_id}"


def _schedule_read(
    schedule: AgentSchedule,
    scheduler_instance,
    *,
    user_enabled: bool = True,
) -> AgentScheduleRead:
    job = (
        scheduler_instance.get_job(_job_id(schedule.id))
        if scheduler_instance is not None
        else None
    )
    return AgentScheduleRead(
        id=schedule.id,
        agent_id=schedule.agent_id,
        interval_minutes=schedule.interval_minutes,
        enabled=schedule.enabled and user_enabled,
        next_run_time=job.next_run_time if job else None,
        last_tick=scheduler_service.get_last_tick_status(schedule.id),
    )


async def _load_owned_approval(db: AsyncSession, user_id: uuid.UUID, approval_id):
    result = await db.execute(
        select(CycleApproval, AgentCycle, AgentConfig)
        .join(AgentCycle, CycleApproval.cycle_id == AgentCycle.id)
        .join(AgentConfig, AgentCycle.agent_id == AgentConfig.id)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .where(
            CycleApproval.id == approval_id,
            TradingAccount.user_id == user_id,
        )
        .with_for_update()
    )
    return result.one_or_none()


@router.get(
    "/approvals/pending",
    response_model=list[PendingApprovalRead],
    summary="List pending cycle trade approvals",
)
async def list_pending_approvals(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[PendingApprovalRead]:
    result = await db.execute(
        select(CycleApproval, AgentCycle.proposal_json)
        .join(AgentCycle, CycleApproval.cycle_id == AgentCycle.id)
        .join(AgentConfig, AgentCycle.agent_id == AgentConfig.id)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .where(
            TradingAccount.user_id == current_user.id,
            CycleApproval.status == ApprovalStatus.PENDING,
        )
        .order_by(CycleApproval.requested_at.asc())
    )
    return [
        PendingApprovalRead(
            approval=ApprovalRead.model_validate(approval),
            proposal=proposal,
        )
        for approval, proposal in result.all()
        if proposal is not None
    ]


@router.post(
    "/approvals/{approval_id}/approve",
    response_model=CycleRead,
    summary="Approve and execute a policy-checked paper order",
)
async def approve_cycle_trade(
    approval_id: uuid.UUID,
    body: ApprovalAction,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> CycleRead:
    row = await _load_owned_approval(db, current_user.id, approval_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    approval, cycle, agent = row
    if approval.status != ApprovalStatus.PENDING:
        raise HTTPException(status_code=409, detail="Approval is no longer pending")

    now = datetime.now(UTC)
    expires_at = approval.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= now:
        approval.status = ApprovalStatus.EXPIRED
        approval.acted_at = now
        cycle.status = CycleStatus.REJECTED
        cycle.failure_code = "APPROVAL_EXPIRED"
        cycle.completed_at = now
        cycle.snapshot_json = {
            **(cycle.snapshot_json or {}),
            "execution_status": "APPROVAL_EXPIRED",
        }
        await db.commit()
        raise HTTPException(status_code=409, detail="Approval has expired")

    if cycle.proposal_json is None:
        raise HTTPException(status_code=409, detail="Cycle has no proposal to approve")
    proposal_hash = hashlib.sha256(
        json.dumps(cycle.proposal_json, sort_keys=True).encode()
    ).hexdigest()
    if not hmac.compare_digest(approval.proposal_hash, proposal_hash):
        raise HTTPException(status_code=409, detail="Cycle proposal no longer matches approval")

    # Execute under the agent's cycle lock (#185), like every other writer of an
    # in-flight status. Orphan recovery treats an EXECUTING cycle whose agent lock is
    # free as abandoned, so an unlocked approval could have its live submission flipped
    # to RECONCILING (and a new cycle started beside it). The lock also serializes an
    # approval with the agent's own cycles and sweeps, so they never submit orders for
    # the same account concurrently. If a cycle or sweep holds it, nothing has changed
    # yet (the approval stays PENDING) and the operator retries.
    try:
        async with orchestrator.agent_cycle_lock(db, agent.id):
            return await _execute_approved_trade(
                db, approval, cycle, agent, body, current_user, now
            )
    except CycleOverlapError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=APPROVAL_AGENT_BUSY_DETAIL,
        ) from exc


async def _execute_approved_trade(
    db: AsyncSession,
    approval: CycleApproval,
    cycle: AgentCycle,
    agent: AgentConfig,
    body: ApprovalAction,
    current_user: User,
    now: datetime,
) -> Any:
    """Mark the approval APPROVED, then run the binding evaluation and submit.

    The caller holds the agent's cycle lock for the whole call.
    """
    approval.status = ApprovalStatus.APPROVED
    approval.actor_id = current_user.id
    approval.acted_at = now
    approval.comment = body.comment
    cycle.status = CycleStatus.EXECUTING
    await db.commit()
    try:
        policy_decision, broker_order = await evaluate_and_submit_cycle_trade(
            db,
            agent,
            cycle,
        )
    except TradingDisabledError as exc:
        approval.status = ApprovalStatus.REJECTED
        approval.comment = "Execution blocked by the global kill switch"
        cycle.status = CycleStatus.REJECTED
        cycle.failure_code = "KILL_SWITCH_ENABLED"
        cycle.failure_message = str(exc)
        cycle.completed_at = datetime.now(UTC)
        cycle.snapshot_json = {
            **(cycle.snapshot_json or {}),
            "execution_status": "KILL_SWITCH_ENABLED",
        }
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail="Order execution is blocked by the global kill switch",
        ) from exc
    except Exception as exc:
        approval.status = ApprovalStatus.APPROVED
        approval.actor_id = current_user.id
        approval.acted_at = now
        approval.comment = body.comment or "Execution result uncertain; reconciliation required"
        cycle.status = CycleStatus.RECONCILING
        cycle.failure_code = "ORDER_EXECUTION_UNCERTAIN"
        cycle.failure_message = str(exc)
        cycle.snapshot_json = {
            **(cycle.snapshot_json or {}),
            "execution_status": "RECONCILIATION_REQUIRED",
        }
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Order execution could not be confirmed; reconcile before retrying",
        ) from exc

    approval.policy_version = policy_decision.policy_version
    # The signed policy token is never stored or returned; only the gateway receives it,
    # in memory (#175).
    approval.policy_result_json = persistable_policy_result(policy_decision)
    approval.acted_at = now
    approval.actor_id = current_user.id
    approval.comment = body.comment
    cycle.completed_at = now
    snapshot = dict(cycle.snapshot_json or {})
    snapshot["policy_evaluation"] = persistable_policy_result(policy_decision)
    # Record the fresh binding decision as the cycle's queryable policy result (#121),
    # overwriting the earlier pending-approval preview. The signed token is excluded.
    cycle.policy_decision = policy_decision.decision
    cycle.policy_result_json = persistable_policy_result(policy_decision)
    if broker_order is None:
        approval.status = ApprovalStatus.REJECTED
        # #221: body.comment can be up to the column's own limit, so appending the
        # note unconditionally can overflow it; policy_denied_comment shortens the
        # operator's text instead of the note.
        approval.comment = policy_denied_comment(body.comment)
        cycle.status = CycleStatus.REJECTED
        cycle.failure_code = "POLICY_DENIED"
        snapshot["execution_status"] = "POLICY_DENIED"
    elif broker_order.status == BrokerOrderStatus.REJECTED:
        approval.status = ApprovalStatus.APPROVED
        cycle.status = CycleStatus.REJECTED
        cycle.failure_code = "BROKER_REJECTED"
        cycle.failure_message = broker_order.rejection_reason
        snapshot["execution_status"] = "ORDER_REJECTED"
    else:
        approval.status = ApprovalStatus.APPROVED
        cycle.status = CycleStatus.COMPLETED
        snapshot["execution_status"] = "ORDER_SUBMITTED"
    cycle.snapshot_json = snapshot
    await db.commit()
    await db.refresh(cycle)
    cycle.approval = approval
    return cycle


@router.post(
    "/approvals/{approval_id}/reject",
    response_model=CycleRead,
    summary="Reject a pending cycle trade approval",
)
async def reject_cycle_trade(
    approval_id: uuid.UUID,
    body: ApprovalAction,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> CycleRead:
    row = await _load_owned_approval(db, current_user.id, approval_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    approval, cycle, _agent = row
    if approval.status != ApprovalStatus.PENDING:
        raise HTTPException(status_code=409, detail="Approval is no longer pending")

    now = datetime.now(UTC)
    approval.status = ApprovalStatus.REJECTED
    approval.acted_at = now
    approval.actor_id = current_user.id
    approval.comment = body.comment
    cycle.status = CycleStatus.REJECTED
    cycle.completed_at = now
    cycle.snapshot_json = {
        **(cycle.snapshot_json or {}),
        "execution_status": "HUMAN_REJECTED",
    }
    await db.commit()
    await db.refresh(cycle)
    cycle.approval = approval
    return cycle


def _schedule_state(schedule: AgentSchedule | None) -> dict[str, Any]:
    """The audited fields of a schedule; all None before it exists (#216)."""
    if schedule is None:
        return {"interval_minutes": None, "enabled": None}
    return {"interval_minutes": schedule.interval_minutes, "enabled": schedule.enabled}


def _record_schedule_change(
    db: AsyncSession,
    *,
    schedule: AgentSchedule,
    before: dict[str, Any],
    actor_id: uuid.UUID,
    agent_id: uuid.UUID,
) -> None:
    """Stage one AGENT_SCHEDULE_UPDATED row if this start changed the schedule (#216).

    Same shape as AGENT_CONFIG_UPDATED: only the fields that changed, from -> to. The
    caller commits it with the schedule change, so a rolled-back start leaves no row.
    """
    after = _schedule_state(schedule)
    changes = {
        field: {"from": before[field], "to": after[field]}
        for field in after
        if before[field] != after[field]
    }
    if not changes:
        return
    record_audit_event(
        db,
        event_type=AGENT_SCHEDULE_UPDATED,
        entity_type="agent_schedule",
        entity_id=schedule.id,
        actor_id=actor_id,
        details={"agent_id": str(agent_id), "changes": changes},
    )


@router.post(
    "/scheduler/start",
    response_model=ScheduleStartRead,
    status_code=status.HTTP_201_CREATED,
    summary="Start a recurring schedule and resume scheduling for this user (operator)",
)
async def start_agent_schedule(
    body: ScheduleStartRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_operator),
) -> ScheduleStartRead:
    """Persist one schedule, resume this user, and restore all their enabled schedules.

    OPERATOR/ADMIN only (#176). Stopping stays open to the owner, since pausing only
    reduces risk; scheduled ticks skip owners who are no longer OPERATOR/ADMIN.
    """
    scheduler_instance = getattr(request.app.state, "scheduler", None)
    if scheduler_instance is None or not scheduler_instance.running:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scheduler service is not running",
        )

    agent_result = await db.execute(
        select(AgentConfig)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .where(
            AgentConfig.id == body.agent_id,
            TradingAccount.user_id == current_user.id,
        )
    )
    agent = agent_result.scalar_one_or_none()
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent.enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Enable this agent before scheduling cycles",
        )

    # Plain ids: the audit row needs actor_id/agent_id before any commit, and the
    # retry path's rollback (#220) expires every object in the session, so re-reading
    # a live attribute afterward needs an implicit lazy-load AsyncSession can't do
    # outside an awaited call (the same reason set_user_scheduler_switch reads its
    # own previous value by query).
    actor_id, agent_id = current_user.id, agent.id

    existing_result = await db.execute(
        select(AgentSchedule).where(
            AgentSchedule.user_id == actor_id,
            AgentSchedule.agent_id == agent_id,
        )
    )
    schedule = existing_result.scalar_one_or_none()
    before = _schedule_state(schedule)
    if schedule is None:
        schedule = AgentSchedule(
            # Set here, not at flush, so the audit row can name the new schedule.
            id=uuid.uuid4(),
            user_id=actor_id,
            agent_id=agent_id,
            interval_minutes=body.interval_minutes,
            enabled=True,
        )
        db.add(schedule)
    else:
        schedule.interval_minutes = body.interval_minutes
        schedule.enabled = True
    try:
        # Flush explicitly, before set_user_scheduler_switch's own SELECT (#220): that
        # SELECT would otherwise autoflush this same pending INSERT itself, raising the
        # unique violation there instead of here — one level deeper in the call stack,
        # but still inside this same try/except either way. Flushing here first just
        # keeps the point of failure next to the row that can conflict.
        await db.flush()
        await set_user_scheduler_switch(db, user=current_user, scheduler_enabled=True)
        _record_schedule_change(
            db, schedule=schedule, before=before, actor_id=actor_id, agent_id=agent_id
        )
        await db.commit()
    except IntegrityError:
        # The rollback also drops the audit row staged above; the one below replaces it.
        await db.rollback()
        # The rollback expired current_user too; reload it inside an awaited call before
        # set_user_scheduler_switch reads user.id (#220).
        await db.refresh(current_user)
        existing_result = await db.execute(
            select(AgentSchedule).where(
                AgentSchedule.user_id == actor_id,
                AgentSchedule.agent_id == agent_id,
            )
        )
        schedule = existing_result.scalar_one_or_none()
        if schedule is None:
            raise
        before = _schedule_state(schedule)
        schedule.interval_minutes = body.interval_minutes
        schedule.enabled = True
        await set_user_scheduler_switch(db, user=current_user, scheduler_enabled=True)
        _record_schedule_change(
            db, schedule=schedule, before=before, actor_id=actor_id, agent_id=agent_id
        )
        await db.commit()
    await db.refresh(schedule)
    schedules_result = await db.execute(
        select(AgentSchedule).where(
            AgentSchedule.user_id == actor_id,
            AgentSchedule.enabled.is_(True),
        )
    )
    for active_schedule in schedules_result.scalars().all():
        scheduler_service.add_agent_schedule_job(
            scheduler_instance,
            active_schedule.id,
            active_schedule.interval_minutes,
        )
    return ScheduleStartRead(
        schedule=_schedule_read(schedule, scheduler_instance),
        status_url="/agent/scheduler/status",
    )


@router.post(
    "/scheduler/{schedule_id}/stop",
    response_model=AgentScheduleRead,
    summary="Pause scheduled processing for this user",
)
async def stop_agent_schedule(
    schedule_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> AgentScheduleRead:
    """Pause all scheduled cycles for the owning user; in-flight cycles may finish.

    Open to any owner, VIEWER included (#176): pausing only reduces risk.
    """
    result = await db.execute(
        select(AgentSchedule).where(
            AgentSchedule.id == schedule_id,
            AgentSchedule.user_id == current_user.id,
        )
    )
    schedule = result.scalar_one_or_none()
    if schedule is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    await set_user_scheduler_switch(db, user=current_user, scheduler_enabled=False)
    await db.commit()
    await db.refresh(schedule)

    scheduler_instance = getattr(request.app.state, "scheduler", None)
    if scheduler_instance is not None:
        schedules_result = await db.execute(
            select(AgentSchedule.id).where(
                AgentSchedule.user_id == current_user.id,
            )
        )
        for owned_schedule_id in schedules_result.scalars().all():
            job_id = _job_id(owned_schedule_id)
            if scheduler_instance.get_job(job_id) is not None:
                scheduler_instance.remove_job(job_id)
    return _schedule_read(
        schedule,
        scheduler_instance,
        user_enabled=current_user.scheduler_enabled,
    )


@router.get(
    "/scheduler/status",
    response_model=SchedulerStatusRead,
    summary="Check scheduler and recent scheduled cycle status",
)
async def get_scheduler_status(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SchedulerStatusRead:
    """Report this user's scheduler state and recent scheduled cycles and orders."""
    settings = get_settings()
    scheduler_instance = getattr(request.app.state, "scheduler", None)
    job = (
        scheduler_instance.get_job("scheduled-agent-cycles")
        if scheduler_instance is not None
        else None
    )
    schedules_result = await db.execute(
        select(AgentSchedule)
        .where(AgentSchedule.user_id == current_user.id)
        .order_by(AgentSchedule.created_at.desc())
    )
    schedules = schedules_result.scalars().all()

    cycles_result = await db.execute(
        select(AgentCycle)
        .join(AgentConfig, AgentCycle.agent_id == AgentConfig.id)
        .join(TradingAccount, AgentConfig.account_id == TradingAccount.id)
        .options(selectinload(AgentCycle.approval))
        .where(
            TradingAccount.user_id == current_user.id,
            AgentCycle.trigger == CycleTrigger.SCHEDULED,
        )
        .order_by(AgentCycle.started_at.desc())
        .limit(10)
    )
    cycles = cycles_result.scalars().all()
    cycle_ids = [cycle.id for cycle in cycles]

    orders_by_cycle: dict[uuid.UUID, list[ScheduledOrderStatus]] = defaultdict(list)
    if cycle_ids:
        orders_result = await db.execute(
            select(BrokerOrder)
            .where(BrokerOrder.decision_id.in_(cycle_ids))
            .order_by(BrokerOrder.created_at.desc())
        )
        for order in orders_result.scalars().all():
            orders_by_cycle[order.decision_id].append(
                ScheduledOrderStatus(
                    id=order.id,
                    status=order.status,
                    symbol=order.symbol,
                    side=order.side,
                    requested_quantity=order.requested_quantity,
                    filled_quantity=order.filled_quantity,
                    average_fill_price=order.average_fill_price,
                )
            )

    recent_cycles = []
    for cycle in cycles:
        orders = orders_by_cycle[cycle.id]
        if not orders:
            if cycle.status in ORPHANABLE_CYCLE_STATUSES:
                execution_status = "RUNNING"
            elif (
                cycle.approval is not None
                and cycle.approval.status == ApprovalStatus.PENDING
            ):
                execution_status = "PENDING_APPROVAL"
            elif cycle.snapshot_json and cycle.snapshot_json.get("execution_status"):
                execution_status = cycle.snapshot_json["execution_status"]
            elif cycle.status == CycleStatus.REJECTED:
                execution_status = "REJECTED"
            else:
                execution_status = "NO_ORDER"
        elif all(order.status.value == "FILLED" for order in orders):
            execution_status = "FILLED"
        elif any(order.status.value == "PARTIALLY_FILLED" for order in orders):
            execution_status = "PARTIALLY_FILLED"
        elif all(order.status.value == "REJECTED" for order in orders):
            execution_status = "REJECTED"
        else:
            execution_status = "ORDER_EXISTS"
        recent_cycles.append(
            ScheduledCycleStatus(
                cycle_id=cycle.id,
                agent_id=cycle.agent_id,
                status=cycle.status,
                started_at=cycle.started_at,
                completed_at=cycle.completed_at,
                proposal=cycle.proposal_json,
                execution_status=execution_status,
                approval=(
                    ApprovalRead.model_validate(cycle.approval)
                    if cycle.approval is not None
                    else None
                ),
                orders=orders,
            )
        )

    return SchedulerStatusRead(
        enabled=current_user.scheduler_enabled
        and (settings.scheduler_enabled or any(schedule.enabled for schedule in schedules)),
        running=bool(
            scheduler_instance
            and scheduler_instance.running
            and current_user.scheduler_enabled
            and (
                settings.scheduler_enabled
                or any(schedule.enabled for schedule in schedules)
            )
        ),
        interval_minutes=settings.scheduler_interval_minutes,
        next_run_time=job.next_run_time if job else None,
        last_tick=scheduler_service.get_last_tick_status(),
        schedules=[
            _schedule_read(
                schedule,
                scheduler_instance,
                user_enabled=current_user.scheduler_enabled,
            )
            for schedule in schedules
        ],
        recent_cycles=recent_cycles,
        trade_execution_note=(
            "REQUIRED proposals wait for POST /agent/approvals/{approval_id}/approve; "
            "OBSERVE_ONLY proposals never submit orders; AUTO proposals are re-checked "
            "against live risk policies before paper-order submission."
        ),
    )


@router.get(
    "/scheduler/runtime",
    summary="Inspect Celery workers, tasks, and application Redis keys",
)
async def get_scheduler_runtime(
    _current_user: User = Depends(require_roles(UserRole.ADMIN)),
) -> dict[str, Any]:
    """Inspect local scheduler runtime state without exposing Redis values."""
    return await asyncio.to_thread(scheduler_service.inspect_runtime_state)


@router.post(
    "/scheduler/runtime/clear",
    summary="Clear Celery tasks and application scheduler Redis state",
)
async def clear_scheduler_runtime(
    _current_user: User = Depends(require_roles(UserRole.ADMIN)),
) -> dict[str, Any]:
    """Revoke active tasks, purge queued tasks, and delete app-owned Redis keys."""
    return await asyncio.to_thread(scheduler_service.clear_runtime_state)


@router.get(
    "/scheduler/logs",
    response_model=SchedulerLogsRead,
    summary="View recent scheduler interval results",
)
async def get_scheduler_logs(
    schedule_id: uuid.UUID | None = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SchedulerLogsRead:
    """Return recent tick summaries, including intervals skipped before a cycle."""
    if not 1 <= limit <= 100:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 100")

    schedule_ids: Sequence[uuid.UUID]
    if schedule_id is not None:
        schedule_result = await db.execute(
            select(AgentSchedule.id).where(
                AgentSchedule.id == schedule_id,
                AgentSchedule.user_id == current_user.id,
            )
        )
        if schedule_result.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Schedule not found")
        schedule_ids = [schedule_id]
    else:
        schedules_result = await db.execute(
            select(AgentSchedule.id).where(AgentSchedule.user_id == current_user.id)
        )
        schedule_ids = schedules_result.scalars().all()

    logs = [
        SchedulerTickLog(schedule_id=None, tick=tick)
        for tick in scheduler_service.get_tick_history(limit=limit)
    ]
    for owned_schedule_id in schedule_ids:
        logs.extend(
            SchedulerTickLog(schedule_id=owned_schedule_id, tick=tick)
            for tick in scheduler_service.get_tick_history(
                owned_schedule_id, limit=limit
            )
        )
    logs.sort(key=lambda log: log.tick.started_at, reverse=True)
    return SchedulerLogsRead(logs=logs[:limit])