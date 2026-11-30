"""Agent Cycle Orchestrator Engine.

Orchestrates automated and manual agent cycles:
  1. Takes the agent's cycle lock (`agent_cycle_lock`, a Postgres advisory lock), so a
     manual run and a scheduled watchlist sweep (`run_watchlist_cycles`) for the same
     agent never run concurrently; then rejects the request if this agent already has
     a non-terminal cycle in progress (`CycleOverlapError`). A sweep holds the lock for
     all of its symbols and checks the status gate once, before any market-data or
     broker read, so a busy agent's tick makes no such calls and its own per-symbol
     cycles can coexist (e.g. several PENDING_APPROVAL in REQUIRED mode).
  2. Creates an `AgentCycle` record in PostgreSQL (`PENDING`).
  3. Collects OHLCV market bars for the watchlist and calculates indicators.
  4. Builds sanitized context via `build_agent_context`.
  5. Retrieves the versioned system prompt (`S-001`).
  6. Queries the LLM: the agent owner's own OpenAI/Claude key if connected, else the
     server's configuration (`get_llm_client`; #191, `app/accounts/llm_keys.py`).
  7. Validates the decision output via `validate_decision_proposal`.
  8. On JSON/schema validation error, attempts 1 self-repair prompt retry.
  9. If self-repair also fails, the cycle ends as FAILED (LLM_OUTPUT_INVALID); nothing is guessed.
  10. Persists complete cycle state (`snapshot_json`, prompt version/revision/text,
      `llm_raw_response`, `proposal_json`) to PostgreSQL and marks status `SUCCESS` or `FAILED`.
"""

import contextlib
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import BigInteger, bindparam, case, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified, set_committed_value

from app.accounts.llm_keys import EffectiveLLM, resolve_agent_llm
from app.agent.approval import (
    evaluate_and_submit_cycle_trade,
    expire_pending_approvals,
    persistable_policy_result,
    reconcile_uncertain_cycle,
)
from app.agent.context import build_agent_context
from app.agent.knowledge import retrieve_knowledge
from app.agent.live_context import UNSET, LiveAccountData, Unset, fetch_live_account_data
from app.agent.llm_options import (
    effective_llm_keep_alive_minutes,
    effective_llm_timeout_seconds,
)
from app.agent.prompt import build_custom_prompt, get_prompt_definition
from app.agent.tool_validation import ToolValidationError, validate_decision_proposal
from app.agent.watchlist import normalize_watchlist
from app.broker.gateway import TradingDisabledError
from app.broker.reconcile import reconcile_open_orders_for_agent
from app.core.config import get_settings
from app.core.constants import (
    ACTIVE_CYCLE_STATUSES,
    CUSTOM_STRATEGY_VERSION,
    CYCLE_INTERRUPTED,
    DEFAULT_STRATEGY_VERSION,
    DYNAMIC_STRATEGY_VERSION,
    EXECUTING_RECOVERY_MIN_AGE_SECONDS,
    LLM_UNAVAILABLE,
    ORPHANABLE_CYCLE_STATUSES,
    POLICY_VERSION,
)
from app.db.enums import (
    ApprovalMode,
    ApprovalStatus,
    CycleStatus,
    CycleTrigger,
    DecisionAction,
    PolicyDecisionType,
)
from app.db.models import AgentConfig, AgentCycle, CycleApproval, utcnow
from app.llm.base import LLMClient, LLMUnavailableError
from app.llm.factory import get_llm_client
from app.llm.ollama_client import OllamaClient
from app.market_data.alpaca_client import MarketDataCollector, create_market_data_collector
from app.schemas import DecisionProposal

logger = logging.getLogger(__name__)


def _estimate_prompt_tokens(prompt_text: str, context_json: str) -> int:
    return (len(context_json) + len(prompt_text) + 3) // 4


def _enforce_context_window(
    context: dict[str, Any],
    system_prompt: str,
    *,
    model_window_tokens: int,
) -> dict[str, Any]:
    """Trim the model payload to fit the configured context window.

    The orchestrator tracks token usage for observability, but the model input is
    still bounded by the provider's configured context window. If the payload is too
    large, we progressively reduce bar evidence while keeping the key decision
    metadata intact.
    """
    if model_window_tokens <= 0:
        return context

    def snapshot() -> tuple[int, str]:
        payload = json.dumps(context, separators=(",", ":"))
        return _estimate_prompt_tokens(system_prompt, payload), payload

    estimated_tokens, _ = snapshot()
    if estimated_tokens <= model_window_tokens:
        context["context_window_guard"] = {
            "model_window_tokens": model_window_tokens,
            "estimated_input_tokens": estimated_tokens,
            "remaining_tokens": max(model_window_tokens - estimated_tokens, 0),
            "truncated": False,
        }
        return context

    market = context.get("market", {})
    decision_target = context.get("decision_target")
    if decision_target and decision_target in market:
        context["market"] = {decision_target: market[decision_target]}
        context["watchlist"] = [decision_target]

    for symbol, symbol_context in list(market.items()):
        if decision_target and symbol != decision_target:
            continue
        if not isinstance(symbol_context, dict):
            continue
        recent_bars = symbol_context.get("recent_bars")
        if isinstance(recent_bars, list) and len(recent_bars) > 6:
            symbol_context["recent_bars"] = recent_bars[-6:]
        if isinstance(symbol_context.get("extended_indicators"), dict):
            indicators = symbol_context["extended_indicators"]
            allowed = {
                "rsi_14",
                "sma_20",
                "sma_50",
                "macd",
                "macd_signal",
                "macd_histogram",
            }
            for key in list(indicators):
                if key not in allowed:
                    indicators.pop(key, None)

    if len(context.get("watchlist", [])) > 3:
        context["watchlist"] = context["watchlist"][:3]

    # If the payload is still above the configured window, keep the target-only
    # market summary and lose the least critical non-decision metadata.
    estimated_tokens, _ = snapshot()
    if estimated_tokens > model_window_tokens:
        context.pop("knowledge", None)
        estimated_tokens, _ = snapshot()

    if estimated_tokens > model_window_tokens:
        context["market"] = {
            decision_target: context["market"].get(decision_target, {})
        } if decision_target else {}
        context["watchlist"] = [decision_target] if decision_target else []
        context["account"] = {
            "data_status": context.get("account", {}).get("data_status", "NOT_PROVIDED")
        }
        context["positions"] = []
        context["open_orders"] = []
        context["notes"] = (
            "Context truncated to fit the model window; default to HOLD on "
            "uncertainty."
        )

    estimated_tokens, payload = snapshot()
    context["context_window_guard"] = {
        "model_window_tokens": model_window_tokens,
        "estimated_input_tokens": estimated_tokens,
        "remaining_tokens": max(model_window_tokens - estimated_tokens, 0),
        "truncated": estimated_tokens > model_window_tokens,
        "payload_chars": len(payload),
    }
    return context


class CycleOverlapError(Exception):
    """Raised when the agent already has a non-terminal cycle in progress."""


def _agent_llm_client(agent: AgentConfig) -> LLMClient:
    """The server's LLM client for one of this agent's cycles (#203), used when the
    owner has no AI key of their own (#191, the `server_client` of `resolve_agent_llm`).

    For Ollama, a fresh client derived from the cached server-wide one, carrying the
    agent's effective request timeout and model keep-alive; both the first call and the
    self-repair call of the cycle use it. Other providers get the cached client as is:
    the OpenAI and Claude SDKs have their own request timeouts and retries, and
    keep-alive doesn't apply to them. Built per cycle (a sweep re-reads the agent for
    every symbol), so a Settings change applies to the next cycle.
    """
    client = get_llm_client()
    if isinstance(client, OllamaClient):
        settings = get_settings()
        return client.with_request_options(
            timeout_seconds=effective_llm_timeout_seconds(agent, settings),
            keep_alive_minutes=effective_llm_keep_alive_minutes(agent, settings),
        )
    return client


def _prompt_definition_for_agent(agent: AgentConfig, strategy_version: str):
    if strategy_version == CUSTOM_STRATEGY_VERSION:
        strategy = agent.custom_strategy
        if strategy is None or not strategy.is_active:
            raise ValueError("A custom strategy must be assigned and active")
        return build_custom_prompt(
            name=strategy.name,
            instructions=strategy.instructions,
            version=strategy.version,
        )
    return get_prompt_definition(strategy_version)


class AgentNotFoundError(ValueError):
    """The agent id doesn't exist. The only error the cycle route maps to 404 (#160)."""


async def _cycle_closed_elsewhere(db: AsyncSession, cycle: AgentCycle) -> bool:
    """Lock and reload a cycle; report whether another writer changed its status.

    The in-memory status is the one this run last committed. Anything else means the
    cycle was closed out by someone else, and this run must stop without acting: a
    `POST /cycles/{id}/cancel` (CANCELLED), or orphan recovery (FAILED/INTERRUPTED,
    #185) by a process that took the agent lock after this run lost it (e.g. its lock
    connection dropped).

    Takes the row's `SELECT ... FOR UPDATE` lock before reading its status, so this
    check is atomic with the status commit that follows it in the caller: a concurrent
    cancel or recovery either already committed (and is observed here) or blocks on the
    row lock until the caller's next commit releases it, after which it re-reads the
    fresh status. Without the lock, a change landing between this check and that commit
    would be silently overwritten (lost update).
    """
    expected = cycle.status
    await db.refresh(cycle, with_for_update=True)
    return cycle.status != expected


def _save_snapshot(cycle: AgentCycle, context: dict[str, Any]) -> None:
    """Persist the context as the cycle's snapshot (#186).

    ``snapshot_json`` is a plain JSON column, so SQLAlchemy can't see in-place changes:
    reassigning a dict it already committed is a no-op. Assign a copy AND flag it, so
    the write is saved even if a nested value was the only change.
    """
    cycle.snapshot_json = dict(context)
    flag_modified(cycle, "snapshot_json")


def _select_dynamic_strategy(
    context: dict[str, Any],
    *,
    model_window_tokens: int,
) -> tuple[str, str]:
    """Choose a registered prompt and explain the choice for cycle audit."""
    market = context.get("market", {})
    market_values = [item for item in market.values() if isinstance(item, dict)]
    quality_values = [
        item.get("data_quality", {}).get("quality_status") for item in market_values
    ]
    if not quality_values or all(value in {"NO_DATA", "DEGRADED"} for value in quality_values):
        return (
            "S-002",
            "Selected the concise safety-focused strategy because market evidence "
            "is missing or degraded.",
        )

    regimes = {item.get("regime") for item in market_values}
    relative_volumes = [
        float(item["relative_volume_20"])
        for item in market_values
        if item.get("relative_volume_20") is not None
    ]
    if "DOWNTREND" in regimes:
        return "S-007", "Selected the capital-preservation strategy because a downtrend is present."
    if "RANGE" in regimes and all(value == "VALID" for value in quality_values):
        return (
            "S-005",
            "Selected the mean-reversion strategy because the market regime is "
            "range-bound.",
        )
    if relative_volumes and max(relative_volumes) >= 1.5:
        return (
            "S-004",
            "Selected the breakout strategy because relative volume confirms "
            "unusual activity.",
        )
    if "UPTREND" in regimes:
        return "S-003", "Selected the trend-following strategy because an uptrend is present."

    estimated_s001_tokens = _estimate_prompt_tokens(
        get_prompt_definition("S-006").text,
        json.dumps(context, separators=(",", ":")),
    )
    if estimated_s001_tokens > int(model_window_tokens * 0.7):
        return (
            "S-002",
            "Selected the concise strategy because the full technical prompt "
            "would consume more than 70% of the model context window.",
        )
    return (
        "S-006",
        "Selected the momentum-continuation strategy because multiple signals "
        "are available.",
    )


_AGENT_LOCK_SQL = text("SELECT pg_try_advisory_xact_lock(:key)").bindparams(
    bindparam("key", type_=BigInteger)
)


def _agent_lock_key(agent_id: uuid.UUID) -> int:
    """A signed 64-bit advisory-lock key for the agent, identical in every process."""
    digest = hashlib.blake2b(b"agent-cycle:" + agent_id.bytes, digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


@contextlib.asynccontextmanager
async def agent_cycle_lock(db: AsyncSession, agent_id: uuid.UUID) -> AsyncIterator[None]:
    """Hold this agent's cycle lock for the block, or raise CycleOverlapError at once.

    Serializes a manual run (API process) and a scheduled sweep (Celery worker) for
    the same agent, so two concurrent cycles can never both submit an order. The
    Postgres advisory lock lives in its own transaction on a dedicated connection that
    stays open for the whole block: a lock taken on ``db`` itself would be released
    by the cycle's first commit. Every exit path ends that transaction, so the lock
    cannot leak. A release error (e.g. the connection dropped mid-run, which already
    released the lock server-side) is logged, not raised, so a cycle that finished is
    never reported as failed.
    """
    engine = db.bind
    if not isinstance(engine, AsyncEngine):
        raise RuntimeError("agent_cycle_lock requires a session bound to an AsyncEngine")
    async with engine.connect() as conn:
        lock_txn = await conn.begin()
        try:
            if not await conn.scalar(_AGENT_LOCK_SQL, {"key": _agent_lock_key(agent_id)}):
                raise CycleOverlapError(f"Agent '{agent_id}' already has a cycle in progress")
            yield
        finally:
            try:
                await lock_txn.rollback()  # ends the lock's transaction, releasing the lock
            except Exception:
                logger.warning(
                    "Agent %s: cycle-lock connection was lost before release",
                    agent_id,
                    exc_info=True,
                )


async def _recover_orphaned_agent_cycles(
    db: AsyncSession, agent_id: uuid.UUID
) -> list[tuple[uuid.UUID, CycleStatus, CycleStatus]]:
    """Close out this agent's orphaned in-flight cycles (#185). Caller MUST hold its lock.

    Every writer of an in-flight status (``ORPHANABLE_CYCLE_STATUSES``) holds the
    agent's cycle lock while the cycle is in it: ``_run_agent_cycle`` under
    ``run_agent_cycle``/``run_watchlist_cycles``, and an approval's execution. So while
    the caller holds that lock, such a cycle belongs to a process that died (e.g. a
    redeploy mid-cycle) and nothing will ever finish it:

    - ``EXECUTING`` -> ``RECONCILING``: an order may already exist at Alpaca
      (``client_order_id`` = cycle id), so it is never resubmitted; the active-cycle
      gate reconciles it against the broker. Only once the cycle has been ``EXECUTING``
      for ``EXECUTING_RECOVERY_MIN_AGE_SECONDS`` (#211): a run that lost its lock
      connection may still be submitting, so a younger one is left alone and keeps
      blocking the agent. A cycle without ``status_changed_at`` counts as old.
    - ``PENDING``/``COLLECTING``/``REASONING``/``VALIDATING`` -> ``FAILED`` with
      ``failure_code = INTERRUPTED``; nothing was submitted from these states. If the
      run is in fact still alive without its lock, its next phase check
      (``_cycle_closed_elsewhere``) sees the change and it stops without acting.

    ``PENDING_APPROVAL``, ``RECONCILING`` and terminal statuses (``CANCELLED`` among
    them) are never touched. Rows are read with ``FOR UPDATE SKIP LOCKED``: a row another
    transaction holds (a live run between a phase check and its commit, or a cancel in
    progress) belongs to a live process and is skipped, never waited for and then
    flipped. Returns ``(cycle_id, old_status, new_status)``.
    """
    result = await db.execute(
        select(AgentCycle)
        .where(AgentCycle.agent_id == agent_id, AgentCycle.status.in_(ORPHANABLE_CYCLE_STATUSES))
        .with_for_update(of=AgentCycle, skip_locked=True)
        .execution_options(populate_existing=True)
    )
    orphans = list(result.scalars().all())
    recovered: list[tuple[uuid.UUID, CycleStatus, CycleStatus]] = []
    now = utcnow()
    for cycle in orphans:
        old_status = cycle.status
        if old_status == CycleStatus.EXECUTING and _executing_too_recently(cycle, now):
            # WARNING, not INFO: rare, and the only hint in the API log for why a manual
            # run gets 409 "agent busy" (INFO is hidden under uvicorn's default log config).
            logger.warning(
                "Recovery left cycle %s of agent %s alone: EXECUTING for less than %d s, "
                "so its run may still be submitting (#211)",
                cycle.id,
                agent_id,
                EXECUTING_RECOVERY_MIN_AGE_SECONDS,
            )
            continue
        cycle.failure_code = CYCLE_INTERRUPTED
        if old_status == CycleStatus.EXECUTING:
            cycle.status = CycleStatus.RECONCILING
            cycle.failure_message = (
                "Interrupted while executing (the process stopped); "
                "reconciling with the broker before the agent runs again."
            )
            cycle.snapshot_json = {
                **(cycle.snapshot_json or {}),
                "execution_status": "RECONCILIATION_REQUIRED",
            }
        else:
            cycle.status = CycleStatus.FAILED
            cycle.failure_message = (
                f"Interrupted in {old_status.value} (the process stopped); nothing was "
                "submitted."
            )
            cycle.completed_at = utcnow()
        recovered.append((cycle.id, old_status, cycle.status))
    if not orphans:
        return recovered  # the empty FOR UPDATE locked no rows
    await db.commit()  # saves the transitions and releases the row locks
    for cycle_id, old_status, new_status in recovered:
        logger.warning(
            "Recovered orphaned cycle %s of agent %s: %s -> %s",
            cycle_id,
            agent_id,
            old_status.value,
            new_status.value,
        )
    return recovered


def _executing_too_recently(cycle: AgentCycle, now: datetime) -> bool:
    """True while an EXECUTING cycle is younger than the recovery minimum (#211)."""
    changed_at = cycle.status_changed_at
    if changed_at is None:  # saved before status_changed_at existed: treat as old
        return False
    return (now - changed_at).total_seconds() < EXECUTING_RECOVERY_MIN_AGE_SECONDS


async def recover_orphaned_cycles(
    db: AsyncSession,
) -> list[tuple[uuid.UUID, CycleStatus, CycleStatus]]:
    """Startup recovery (#185): close out cycles orphaned by a process that died.

    For each agent with a cycle in an in-flight status, take the agent's cycle lock
    without waiting (``agent_cycle_lock``: a dedicated connection). A held lock means
    another live process (an old instance during a deploy, a Celery worker) is running
    that agent's cycle or approval, so its cycles are left untouched and logged; the
    active-cycle gate recovers them later if that process dies too. Errors are logged
    per agent, never raised, so recovery can't block startup. Idempotent.
    """
    agent_ids = list(
        (
            await db.execute(
                select(AgentCycle.agent_id).where(AgentCycle.status.in_(ORPHANABLE_CYCLE_STATUSES)).distinct()
            )
        )
        .scalars()
        .all()
    )
    await db.commit()  # end the read transaction before taking any agent lock
    recovered: list[tuple[uuid.UUID, CycleStatus, CycleStatus]] = []
    for agent_id in agent_ids:
        try:
            async with agent_cycle_lock(db, agent_id):
                recovered.extend(await _recover_orphaned_agent_cycles(db, agent_id))
        except CycleOverlapError:
            logger.info(
                "Cycle recovery skipped agent %s: its cycle lock is held by a live process",
                agent_id,
            )
        except Exception:
            logger.exception("Cycle recovery failed for agent %s", agent_id)
            try:
                await db.rollback()
            except Exception:  # a dead connection must not stop the other agents
                logger.warning("Rollback after a failed recovery also failed", exc_info=True)
    return recovered


async def _enforce_no_active_cycle(db: AsyncSession, agent: AgentConfig) -> None:
    """The active-cycle gate: raise CycleOverlapError if the agent is already busy.

    Expires stale approvals first, so a forgotten PENDING_APPROVAL cycle doesn't block
    a fresh attempt forever, then looks for a non-terminal cycle. The caller holds the
    agent's cycle lock, so an in-flight one (PENDING...EXECUTING) was orphaned by a
    process that died (#185): it is closed out, and a stuck agent heals on its next
    tick or manual run. A RECONCILING cycle is reconciled against the broker once; if
    that resolves it, the agent is free.
    Shared by both entry points: a manual cycle runs it inside ``_run_agent_cycle``,
    and a watchlist sweep runs it once before its bar prefetch and live-account read,
    so a busy agent's tick makes no market-data or account calls (#178).
    """
    await expire_pending_approvals(db, agent.id)
    # In-flight cycles first, then RECONCILING, so a parked PENDING_APPROVAL row can
    # never hide an orphan or an uncertain order from `.first()`.
    active_stmt = (
        select(AgentCycle)
        .where(
            AgentCycle.agent_id == agent.id,
            AgentCycle.status.in_(ACTIVE_CYCLE_STATUSES),
        )
        .order_by(
            case(
                (AgentCycle.status.in_(ORPHANABLE_CYCLE_STATUSES), 0),
                (AgentCycle.status == CycleStatus.RECONCILING, 1),
                else_=2,
            )
        )
        .execution_options(populate_existing=True)
    )
    active_cycle = (await db.execute(active_stmt)).scalars().first()
    if active_cycle is not None and active_cycle.status in ORPHANABLE_CYCLE_STATUSES:
        # The caller holds the agent lock, so in-flight cycles are orphaned (#185):
        # close out all of them, then look again (an EXECUTING one is now RECONCILING).
        await _recover_orphaned_agent_cycles(db, agent.id)
        active_cycle = (await db.execute(active_stmt)).scalars().first()
    while active_cycle is not None and active_cycle.status == CycleStatus.RECONCILING:
        try:
            resolved = await reconcile_uncertain_cycle(db, agent, active_cycle)
        except Exception:
            logger.exception(
                "Could not reconcile uncertain cycle %s; keeping it active",
                active_cycle.id,
            )
            resolved = False
        if not resolved:
            break
        # Look again: another cycle (e.g. a parked approval) may still be active.
        active_cycle = (await db.execute(active_stmt)).scalars().first()
    if active_cycle is not None:
        raise CycleOverlapError(
            f"Agent '{agent.id}' already has an active cycle "
            f"'{active_cycle.id}' (status={active_cycle.status})"
        )


async def run_agent_cycle(
    agent_id: uuid.UUID,
    db: AsyncSession,
    *,
    trigger: CycleTrigger = CycleTrigger.MANUAL,
    llm_client: LLMClient | None = None,
    collector: MarketDataCollector | None = None,
    target_symbol: str | None = None,
    bars_per_symbol: dict[str, list[Any]] | None = None,
    enforce_no_overlap: bool = True,
    account_data: LiveAccountData | None | Unset = UNSET,
) -> AgentCycle:
    """Run one decision cycle while holding the agent's cycle lock.

    Raises CycleOverlapError at once if another cycle or sweep for this agent holds
    the lock. See ``_run_agent_cycle`` for the parameters.
    """
    async with agent_cycle_lock(db, agent_id):
        return await _run_agent_cycle(
            agent_id,
            db,
            trigger=trigger,
            llm_client=llm_client,
            collector=collector,
            target_symbol=target_symbol,
            bars_per_symbol=bars_per_symbol,
            enforce_no_overlap=enforce_no_overlap,
            account_data=account_data,
        )


async def _run_agent_cycle(
    agent_id: uuid.UUID,
    db: AsyncSession,
    *,
    trigger: CycleTrigger = CycleTrigger.MANUAL,
    llm_client: LLMClient | None = None,
    collector: MarketDataCollector | None = None,
    target_symbol: str | None = None,
    bars_per_symbol: dict[str, list[Any]] | None = None,
    enforce_no_overlap: bool = True,
    account_data: LiveAccountData | None | Unset = UNSET,
) -> AgentCycle:
    """Execute a single end-to-end agent decision cycle (caller holds the agent lock).

    When ``target_symbol`` is given, the decision is scoped to that symbol: the
    prompt is told to decide for it, and a proposal naming any other symbol is
    coerced to HOLD (never act on a symbol this cycle did not evaluate). When
    ``bars_per_symbol`` is supplied those bars are used instead of fetching, so a
    watchlist sweep fetches once. ``enforce_no_overlap`` runs the active-cycle
    gate; a sweep runs that gate itself, once, before its broker reads, and skips it
    for every symbol, so one tick can produce a cycle per symbol without each
    blocking the next.
    ``account_data`` is the live paper account shown to the model; when omitted it is
    fetched here, and a sweep passes it in so the broker is read once per tick.
    ``None`` means "could not be read" and the context says UNAVAILABLE (never defaults).
    """
    # 1. Fetch AgentConfig. populate_existing re-reads the committed row even when the
    # session already holds this agent (a sweep reuses one session), so a config change
    # (PATCH /agent/config) applies to every later cycle, including the rest of a sweep.
    stmt = (
        select(AgentConfig)
        .where(AgentConfig.id == agent_id)
        .options(selectinload(AgentConfig.custom_strategy))
        .execution_options(populate_existing=True)
    )
    res = await db.execute(stmt)
    agent = res.scalar_one_or_none()
    if not agent:
        raise AgentNotFoundError(f"AgentConfig with id '{agent_id}' not found")

    # 2. Gate: reject if this agent already has an active cycle (no overlap).
    # A watchlist sweep runs this gate itself, once, before it reads the broker, and
    # passes enforce_no_overlap=False for every symbol, so sequential per-symbol
    # cycles in one tick don't block each other.
    if enforce_no_overlap:
        await _enforce_no_active_cycle(db, agent)

    # 3. Create AgentCycle record (PENDING)
    initial_strategy = (
        DEFAULT_STRATEGY_VERSION
        if agent.strategy_version == DYNAMIC_STRATEGY_VERSION
        else agent.strategy_version
    )
    prompt_definition = _prompt_definition_for_agent(agent, initial_strategy)
    cycle = AgentCycle(
        agent_id=agent.id,
        trigger=trigger,
        status=CycleStatus.PENDING,
        started_at=utcnow(),
        correlation_id=uuid.uuid4(),
        prompt_version=initial_strategy,
        prompt_revision=prompt_definition.revision,
    )
    db.add(cycle)
    await db.commit()
    await db.refresh(cycle)

    # Filled in as the cycle progresses, so a failure can still save its evidence.
    context: dict[str, Any] | None = None
    system_prompt: str | None = None
    raw_response: str | None = None
    try:
        cycle.status = CycleStatus.COLLECTING
        await db.commit()

        # The agent owner's own AI key, else the server's LLM (#191). Resolved first, so
        # with no key and LLM_SERVER_KEY_FALLBACK off the cycle fails (LLM_UNAVAILABLE)
        # before any LLM call (and, for a manual cycle, before any market-data or broker
        # read; a sweep has already read both once). Built per cycle, never shared. The
        # server fallback still carries this agent's Ollama timeout / keep-alive (#203).
        llm_used: EffectiveLLM | None = None
        if llm_client is None:
            owner_llm = await resolve_agent_llm(
                db, agent, server_client=lambda: _agent_llm_client(agent)
            )
            llm_client, llm_used = owner_llm.client, owner_llm.effective

        # 4. Collect Market Data (reuse caller-provided bars for a watchlist sweep)
        symbols = normalize_watchlist(agent.watchlist)
        if bars_per_symbol is None:
            if collector is None:
                try:
                    collector = create_market_data_collector()
                except ValueError:
                    collector = None

            bars_per_symbol = {}
            if collector:
                try:
                    settings = get_settings()
                    bars_per_symbol = await collector.fetch_latest_bars(
                        symbols,
                        limit=settings.default_bar_limit,
                        lookback_days=30,
                        validate=False,
                    )
                except Exception as exc:
                    logger.warning("Failed to fetch market bars for cycle: %s", exc)

        # 5. Build Context & Get Versioned Prompt
        # Real account, positions, open orders and market status for the model.
        live = (
            await fetch_live_account_data(db, agent)
            if isinstance(account_data, Unset)
            else account_data
        )
        context = build_agent_context(
            symbols=symbols,
            bars_per_symbol=bars_per_symbol,
            account_info=live.account if live else None,
            positions=live.positions if live else None,
            open_orders=live.open_orders if live else None,
            market_open=live.market_open if live else None,
            strategy_version=agent.strategy_version,
            account_data_status="LIVE" if live else "UNAVAILABLE",
            max_data_age_seconds=get_settings().max_market_data_age_minutes * 60,
        )
        context["versions"] = {
            "strategy": agent.strategy_version,
            "policy": POLICY_VERSION,
        }
        # Scope this cycle to one symbol (watchlist sweep); the prompt decides for it.
        if target_symbol is not None:
            context["decision_target"] = target_symbol

        settings = get_settings()
        # The provider this cycle actually uses (a user's key overrides LLM_PROVIDER).
        llm_provider = llm_used.provider if llm_used else settings.llm_provider.lower()
        model_window_tokens = settings.ollama_num_ctx if llm_provider == "ollama" else 128000
        selected_strategy = agent.strategy_version
        selection_reason = "User selected this fixed strategy."
        if agent.strategy_version == DYNAMIC_STRATEGY_VERSION:
            selected_strategy, selection_reason = _select_dynamic_strategy(
                context,
                model_window_tokens=model_window_tokens,
            )
        prompt_definition = _prompt_definition_for_agent(agent, selected_strategy)
        system_prompt = prompt_definition.text
        context["strategy_selection"] = {
            "mode": "DYNAMIC" if agent.strategy_version == DYNAMIC_STRATEGY_VERSION else "FIXED",
            "selected_strategy": selected_strategy,
            "reason": selection_reason,
        }
        context["strategy_version"] = selected_strategy
        context["versions"]["strategy"] = selected_strategy
        context["knowledge"] = retrieve_knowledge(
            strategy_version=selected_strategy,
            market=context.get("market", {}),
        )
        cycle.prompt_version = selected_strategy
        cycle.prompt_revision = prompt_definition.revision
        context = _enforce_context_window(
            context,
            system_prompt,
            model_window_tokens=model_window_tokens,
        )
        prompt_input = json.dumps(context, separators=(",", ":"))
        market_context = context.get("market", {})
        bars_used = sum(
            int(symbol_context.get("bar_count", 0))
            for symbol_context in market_context.values()
        )
        context_chars = len(prompt_input)
        system_chars = len(system_prompt)
        estimated_tokens = (context_chars + system_chars + 3) // 4
        context["observability"] = {
            "context_chars": context_chars,
            "system_prompt_chars": system_chars,
            "estimated_input_tokens": estimated_tokens,
            "model_window_tokens": model_window_tokens,
            "remaining_context_tokens": max(model_window_tokens - estimated_tokens, 0),
            "context_over_limit": estimated_tokens > model_window_tokens,
            "symbols": len(symbols),
            "bars_used": bars_used,
            "account_data_status": context["account"]["data_status"],
            "context_truncated": bool(
                context.get("context_window_guard", {}).get("truncated")
            ),
        }
        if llm_used is not None:
            # What this cycle ran on (#191): provider, model and whose key, never the key.
            context["observability"]["llm_provider"] = llm_used.provider
            context["observability"]["llm_model"] = llm_used.model
            context["observability"]["llm_key_source"] = llm_used.key_source
        logger.info(
            "Prepared agent context for cycle %s: %s chars, ~%s tokens, %s bars, model window=%s",
            cycle.id,
            context_chars + system_chars,
            context["observability"]["estimated_input_tokens"],
            bars_used,
            model_window_tokens,
        )

        if await _cycle_closed_elsewhere(db, cycle):
            set_committed_value(cycle, "approval", None)
            return cycle

        # 6. Execute LLM Call
        cycle.status = CycleStatus.REASONING
        await db.commit()
        if isinstance(llm_client, OllamaClient):
            # Record the request options this cycle used (#203): they vary per agent and
            # can change between cycles. Not part of the model's input (already built).
            context["observability"]["llm_timeout_seconds"] = llm_client.timeout_seconds
            context["observability"]["llm_keep_alive_minutes"] = llm_client.keep_alive_minutes

        raw_response = await llm_client.generate(prompt_input, system=system_prompt)

        if await _cycle_closed_elsewhere(db, cycle):
            set_committed_value(cycle, "approval", None)
            return cycle

        # 7. Validate Output with 1-Retry Self-Repair
        cycle.status = CycleStatus.VALIDATING
        await db.commit()
        if await _cycle_closed_elsewhere(db, cycle):
            set_committed_value(cycle, "approval", None)
            return cycle
        proposal: DecisionProposal
        try:
            proposal = validate_decision_proposal(raw_response)
        except ToolValidationError as first_err:
            logger.warning(
                "Initial LLM response failed schema validation: %s. Attempting self-repair retry.",
                first_err,
            )
            repair_prompt = (
                f"Your previous response failed JSON validation: {first_err}.\n"
                f"Please return ONLY a single valid JSON object matching the required schema.\n"
                f"Previous Context:\n{prompt_input}"
            )
            first_response = raw_response
            try:
                repaired_response = await llm_client.generate(repair_prompt, system=system_prompt)
                raw_response = repaired_response
                if await _cycle_closed_elsewhere(db, cycle):
                    set_committed_value(cycle, "approval", None)
                    return cycle
                proposal = validate_decision_proposal(repaired_response)
            except ToolValidationError as repair_err:
                # Exactly one repair attempt is allowed. If it also fails, the cycle ENDS:
                # no proposal, no guessed symbol or quantity, and the broker is never reached.
                logger.error(
                    "Self-repair retry also failed schema validation: %s. Ending cycle.",
                    repair_err,
                )
                cycle.status = CycleStatus.FAILED
                cycle.failure_code = "LLM_OUTPUT_INVALID"
                cycle.failure_message = str(repair_err)
                _save_snapshot(cycle, context)
                cycle.prompt_version = agent.strategy_version
                cycle.prompt_revision = prompt_definition.revision
                cycle.prompt_text = system_prompt
                cycle.llm_raw_response = (
                    f"FIRST RESPONSE:\n{first_response}\n\nREPAIR RESPONSE:\n{repaired_response}"
                )
                cycle.completed_at = utcnow()
                await db.commit()
                await db.refresh(cycle)
                set_committed_value(cycle, "approval", None)
                return cycle

        if await _cycle_closed_elsewhere(db, cycle):
            set_committed_value(cycle, "approval", None)
            return cycle

        # 8. Persist Cycle Success & Snapshot State
        _save_snapshot(cycle, context)
        cycle.prompt_version = agent.strategy_version
        cycle.prompt_revision = prompt_definition.revision
        cycle.prompt_text = system_prompt
        cycle.llm_raw_response = raw_response
        # Scope guard: never act on a symbol this cycle did not target. If the
        # model answered for a different ticker, record a HOLD for the target.
        if target_symbol is not None and proposal.symbol != target_symbol:
            logger.warning(
                "Cycle %s targeted %s but the model proposed %s; coercing to HOLD.",
                cycle.id,
                target_symbol,
                proposal.symbol,
            )
            proposal = DecisionProposal(
                symbol=target_symbol,
                action=DecisionAction.HOLD,
                quantity=0,
                reasoning=(
                    f"Model proposed {proposal.symbol}, but this cycle evaluates "
                    f"{target_symbol}; holding. Original reasoning: {proposal.reasoning}"
                ),
            )
        cycle.proposal_json = proposal.model_dump(mode="json")
        pending_approval = None

        if proposal.action == DecisionAction.HOLD:
            cycle.status = CycleStatus.HOLD
            cycle.completed_at = utcnow()
            # No order is ever proposed, so policies are intentionally not run (#121).
            cycle.policy_decision = PolicyDecisionType.NOT_EVALUATED
            context["execution_status"] = "NO_TRADE_PROPOSED"
        elif agent.approval_mode == ApprovalMode.OBSERVE_ONLY:
            cycle.status = CycleStatus.COMPLETED
            cycle.completed_at = utcnow()
            cycle.policy_decision = PolicyDecisionType.NOT_EVALUATED
            context["execution_status"] = "OBSERVE_ONLY"
        elif agent.approval_mode == ApprovalMode.REQUIRED:
            proposal_hash = hashlib.sha256(
                json.dumps(cycle.proposal_json, sort_keys=True).encode()
            ).hexdigest()
            # Dry-run the policies so the operator can SEE the evidence next to the
            # proposal (Issue #76). Nothing is submitted, the signed policy token is not
            # stored, and the binding re-check still runs again on approval (Issue #77).
            policy_preview = None
            try:
                # Read-only: no autoflush, so the half-built cycle is not saved early.
                with db.no_autoflush:
                    policy_preview, _ = await evaluate_and_submit_cycle_trade(
                        db, agent, cycle, submit=False
                    )
            except Exception:
                logger.warning(
                    "Could not preview policies for cycle %s; parking without them",
                    cycle.id,
                    exc_info=True,
                )
            # Persist the preview as the cycle's queryable policy record (#121). This is
            # the same read-only dry run shown on the approval; the binding re-check still
            # runs again at approval time, so this never weakens the execution gate.
            if policy_preview is not None:
                cycle.policy_decision = policy_preview.decision
                cycle.policy_result_json = persistable_policy_result(policy_preview)
            else:
                cycle.policy_decision = PolicyDecisionType.NOT_EVALUATED
            approval = CycleApproval(
                cycle_id=cycle.id,
                status=ApprovalStatus.PENDING,
                proposal_hash=proposal_hash,
                expires_at=utcnow() + timedelta(minutes=get_settings().approval_expiry_minutes),
                policy_version=policy_preview.policy_version if policy_preview else None,
                policy_result_json=(
                    persistable_policy_result(policy_preview) if policy_preview else None
                ),
            )
            db.add(approval)
            pending_approval = approval
            cycle.approval = approval
            cycle.status = CycleStatus.PENDING_APPROVAL
            context["execution_status"] = "PENDING_APPROVAL"
        else:
            cycle.status = CycleStatus.EXECUTING
            context["execution_status"] = "EXECUTING"
            # snapshot_json is a plain JSON column: every write below assigns a new dict,
            # because mutating the committed one in place is never detected (#186).
            _save_snapshot(cycle, context)
            await db.commit()
            try:
                policy_decision, broker_order = await evaluate_and_submit_cycle_trade(
                    db,
                    agent,
                    cycle,
                )
            except TradingDisabledError as exc:
                cycle.status = CycleStatus.REJECTED
                cycle.failure_code = "KILL_SWITCH_ENABLED"
                cycle.failure_message = str(exc)
                cycle.completed_at = utcnow()
                cycle.policy_decision = PolicyDecisionType.NOT_EVALUATED
                context["execution_status"] = "KILL_SWITCH_ENABLED"
                _save_snapshot(cycle, context)
                await db.commit()
                await db.refresh(cycle)
                set_committed_value(cycle, "approval", None)
                return cycle
            except Exception as exc:
                logger.exception("Automatic paper-order execution needs reconciliation")
                cycle.status = CycleStatus.RECONCILING
                cycle.failure_code = "ORDER_EXECUTION_UNCERTAIN"
                cycle.failure_message = str(exc)
                cycle.completed_at = utcnow()
                cycle.policy_decision = PolicyDecisionType.NOT_EVALUATED
                context["execution_status"] = "RECONCILIATION_REQUIRED"
                _save_snapshot(cycle, context)
                await db.commit()
                await db.refresh(cycle)
                set_committed_value(cycle, "approval", None)
                return cycle
            # The signed policy token stays in memory only; it is never stored (#175).
            context["policy_evaluation"] = persistable_policy_result(policy_decision)
            # Persist the same decision the execution gate just produced (#121) - this is
            # a read-only copy for audit/query, not a second evaluation.
            cycle.policy_decision = policy_decision.decision
            cycle.policy_result_json = persistable_policy_result(policy_decision)
            if broker_order is None:
                cycle.status = CycleStatus.REJECTED
                cycle.failure_code = "POLICY_DENIED"
                context["execution_status"] = "POLICY_DENIED"
            elif broker_order.status.value == "REJECTED":
                cycle.status = CycleStatus.REJECTED
                cycle.failure_code = "BROKER_REJECTED"
                cycle.failure_message = broker_order.rejection_reason
                context["execution_status"] = "ORDER_REJECTED"
            else:
                cycle.status = CycleStatus.COMPLETED
                context["execution_status"] = "ORDER_SUBMITTED"
            cycle.completed_at = utcnow()

        _save_snapshot(cycle, context)
        await db.commit()
        await db.refresh(cycle)
        if pending_approval is not None:
            await db.refresh(pending_approval)
        set_committed_value(cycle, "approval", pending_approval)
        return cycle

    except LLMUnavailableError as exc:
        # Client construction (missing key/SDK, unknown provider) or either generate call
        # (first try or self-repair) failed (#160). The message is already sanitized: no
        # key, URL or provider body. Recorded distinctly from UNEXPECTED_ERROR so the
        # audit trail can tell an LLM outage from a bug; the route maps it to 503.
        logger.warning("Agent cycle %s: LLM unavailable: %s", cycle.id, exc)
        if await _cycle_closed_elsewhere(db, cycle):
            # A cancel (or orphan recovery, #185) closed it while the call hung: keep
            # that record.
            set_committed_value(cycle, "approval", None)
            return cycle
        cycle.status = CycleStatus.FAILED
        cycle.completed_at = utcnow()
        cycle.failure_code = LLM_UNAVAILABLE
        cycle.failure_message = str(exc)
        # Keep what the cycle had already built, as the other failure paths do: the
        # context it sent, the prompt, and a first (invalid) answer if the repair failed.
        if context is not None:
            _save_snapshot(cycle, context)
        if system_prompt is not None:
            cycle.prompt_text = system_prompt
        if raw_response is not None:
            cycle.llm_raw_response = raw_response
        await db.commit()
        await db.refresh(cycle)
        raise
    except Exception as exc:
        logger.error("Agent cycle failed unexpectedly: %s", exc, exc_info=True)
        # A cancel, or recovery by a process that took the lock this run lost, may have
        # closed the cycle already (#185): keep that record instead of overwriting it, and
        # return it (a sweep then sees INTERRUPTED and stops).
        current = (
            await db.execute(
                select(AgentCycle.status, AgentCycle.failure_code)
                .where(AgentCycle.id == cycle.id)
                .with_for_update()
            )
        ).one()
        if current.status == CycleStatus.CANCELLED or current.failure_code == CYCLE_INTERRUPTED:
            await db.refresh(cycle)
            await db.commit()
            set_committed_value(cycle, "approval", None)
            return cycle
        cycle.status = CycleStatus.FAILED
        cycle.completed_at = utcnow()
        cycle.failure_code = "UNEXPECTED_ERROR"
        cycle.failure_message = str(exc)
        await db.commit()
        await db.refresh(cycle)
        raise


async def run_watchlist_cycles(
    agent_id: uuid.UUID,
    db: AsyncSession,
    *,
    trigger: CycleTrigger = CycleTrigger.SCHEDULED,
    llm_client: LLMClient | None = None,
    collector: MarketDataCollector | None = None,
) -> list[AgentCycle]:
    """Run a watchlist sweep while holding the agent's cycle lock for all of it.

    Raises CycleOverlapError at once if another cycle or sweep for this agent holds
    the lock. See ``_run_watchlist_cycles`` for the sweep itself.
    """
    async with agent_cycle_lock(db, agent_id):
        return await _run_watchlist_cycles(
            agent_id, db, trigger=trigger, llm_client=llm_client, collector=collector
        )


async def _run_watchlist_cycles(
    agent_id: uuid.UUID,
    db: AsyncSession,
    *,
    trigger: CycleTrigger = CycleTrigger.SCHEDULED,
    llm_client: LLMClient | None = None,
    collector: MarketDataCollector | None = None,
) -> list[AgentCycle]:
    """Run one decision cycle per watchlist symbol in a single tick (caller holds the lock).

    This is what makes the agent evaluate its whole watchlist instead of a single
    (historically AAPL-anchored) symbol. Market bars are fetched once for the
    watchlist and reused across the per-symbol cycles. The active-cycle gate runs
    once, before the bar prefetch and the live-account read; if the agent already has
    a cycle in progress, CycleOverlapError propagates and no symbols run, without a
    single market-data or broker call (#178). The per-symbol cycles skip the gate, so
    an approval one symbol parks never blocks the next. A failing symbol is logged (its
    cycle is persisted as FAILED) and the sweep continues; if every symbol fails, the
    last error is re-raised so the scheduler counts the agent as failed.
    """
    agent_res = await db.execute(select(AgentConfig).where(AgentConfig.id == agent_id))
    agent = agent_res.scalar_one_or_none()
    if agent is None:
        raise AgentNotFoundError(f"AgentConfig with id '{agent_id}' not found")

    # Fill reconciliation's chosen trigger (#215): the start of every watchlist sweep,
    # scheduled or manual, so broker_orders stays in step with Alpaca with no separate
    # job. Read-only and never raises; a failed refresh must not fail the tick.
    await reconcile_open_orders_for_agent(db, agent)

    # Canonical, de-duplicated symbols (the same helper the per-symbol cycle uses), so
    # the scope guard compares one consistent form and one sweep never evaluates (or
    # orders) the same symbol twice.
    symbols = normalize_watchlist(agent.watchlist)
    if not symbols:
        return []

    # Gate once per sweep, before any market-data or broker read: a busy agent (e.g.
    # parked in PENDING_APPROVAL) raises CycleOverlapError here and costs no calls.
    await _enforce_no_active_cycle(db, agent)

    # Fetch bars once for the whole watchlist; per-symbol cycles reuse them.
    bars_per_symbol: dict[str, list[Any]] = {}
    if collector is None:
        try:
            collector = create_market_data_collector()
        except ValueError:
            collector = None
    if collector:
        try:
            settings = get_settings()
            bars_per_symbol = await collector.fetch_latest_bars(
                symbols,
                limit=settings.default_bar_limit,
                lookback_days=30,
                validate=False,
            )
        except Exception as exc:
            logger.warning("Watchlist sweep: bar prefetch failed: %s", exc)
            bars_per_symbol = {}

    # Read the live account once per tick; every per-symbol cycle reuses it.
    live_account_data = await fetch_live_account_data(db, agent)

    cycles: list[AgentCycle] = []
    last_error: Exception | None = None
    for symbol in symbols:
        try:
            cycle = await _run_agent_cycle(
                agent_id,
                db,
                trigger=trigger,
                llm_client=llm_client,
                collector=collector,
                target_symbol=symbol,
                bars_per_symbol=bars_per_symbol,
                account_data=live_account_data,
                # The sweep already ran the gate; the symbols are sequential and must
                # not block on an approval/execution an earlier symbol left active.
                enforce_no_overlap=False,
            )
            cycles.append(cycle)
            if cycle.failure_code == CYCLE_INTERRUPTED:
                # Only another process's recovery sets INTERRUPTED: it took the agent
                # lock, so this sweep lost it (e.g. its lock connection dropped) and must
                # not run more symbols beside that process (#185).
                logger.warning(
                    "Watchlist sweep for agent %s stopped: cycle %s was recovered by "
                    "another process, so this sweep no longer holds the agent lock",
                    agent_id,
                    cycle.id,
                )
                break
        except Exception as exc:
            # One symbol's transient failure (e.g. LLM timeout) must not drop the
            # rest of the watchlist for this tick.
            logger.exception("Watchlist sweep: cycle failed for %s; continuing", symbol)
            last_error = exc
    if last_error is not None and not cycles:
        # Every symbol failed (e.g. the LLM is unreachable): surface it so the scheduler
        # reports the tick as FAILED instead of a misleading all-OK sweep.
        raise last_error
    return cycles