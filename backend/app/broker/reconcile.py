"""Reconcile local BrokerOrder rows against Alpaca's truth (Story 1.3.2 / Issue #63).

If a submit times out or the process dies after persisting the PENDING_SUBMISSION
row but before (or during) the POST, the broker may or may not actually have the
order. Looking it up by client_order_id tells us which: found -> adopt the broker's
status; not found -> the POST never landed, so the gateway can safely (re)submit the
SAME client_order_id (Alpaca enforces client_order_id uniqueness on its side too).
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.accounts.credential_vault import get_decrypted_alpaca_credentials
from app.broker.alpaca import AlpacaClient
from app.core.config import get_settings
from app.core.constants import UNFINISHED_BROKER_ORDER_STATUSES
from app.db.enums import BrokerOrderStatus
from app.db.models import AgentConfig, AgentCycle, BrokerOrder, TradingAccount

logger = logging.getLogger(__name__)

_ALPACA_STATUS_MAP = {
    "new": BrokerOrderStatus.SUBMITTED,
    "pending_new": BrokerOrderStatus.SUBMITTED,
    "accepted": BrokerOrderStatus.ACCEPTED,
    "pending_cancel": BrokerOrderStatus.ACCEPTED,
    "done_for_day": BrokerOrderStatus.ACCEPTED,
    "partially_filled": BrokerOrderStatus.PARTIALLY_FILLED,
    "filled": BrokerOrderStatus.FILLED,
    "canceled": BrokerOrderStatus.CANCELED,
    "expired": BrokerOrderStatus.CANCELED,
    # We never request an order replacement, so a replaced order isn't ours to track
    # under its old client_order_id anymore - treat it as no longer live.
    "replaced": BrokerOrderStatus.CANCELED,
    "rejected": BrokerOrderStatus.REJECTED,
}


async def reconcile_order(
    db: AsyncSession, client: AlpacaClient, order: BrokerOrder
) -> BrokerOrder:
    """Refresh `order` from Alpaca's truth, looked up by its client_order_id.

    Leaves `order` in PENDING_SUBMISSION if Alpaca has no record of it — that is
    the caller's signal that it is safe to actually submit now.
    """
    alpaca_order = await client.get_order_by_client_order_id(order.client_order_id)

    if alpaca_order is None:
        return order

    order.broker_order_id = alpaca_order.id
    order.status = _ALPACA_STATUS_MAP.get(alpaca_order.status, BrokerOrderStatus.RECONCILING)
    order.filled_quantity = int(alpaca_order.filled_qty)
    order.average_fill_price = alpaca_order.average_fill_price
    await db.commit()
    await db.refresh(order)
    return order


async def reconcile_open_orders_for_agent(db: AsyncSession, agent: AgentConfig) -> None:
    """Refresh this agent's not-yet-finished orders from Alpaca (#215).

    Called from `run_scheduled_cycles` before its kill-switch and market-closed
    checks, for every enabled agent, and again at the start of each watchlist sweep
    (`_run_watchlist_cycles`) for whichever agents that tick actually runs — no
    separate job or endpoint needed, just two call sites for the one function.
    Manual single-symbol runs (`POST /agent/cycles/run`) don't call this. Read-only:
    it never submits or resubmits an order, runs with the order owner's own Alpaca
    keys, and keeps working while the kill switch is on or the market is closed. A
    row with nothing open costs no Alpaca call at all; an unreachable Alpaca leaves
    every row as it was.
    """
    open_result = await db.execute(
        select(BrokerOrder)
        .join(AgentCycle, BrokerOrder.decision_id == AgentCycle.id)
        .where(
            AgentCycle.agent_id == agent.id,
            BrokerOrder.status.in_(UNFINISHED_BROKER_ORDER_STATUSES),
        )
    )
    open_orders = open_result.scalars().all()
    if not open_orders:
        return

    account_result = await db.execute(
        select(TradingAccount).where(TradingAccount.id == agent.account_id)
    )
    account = account_result.scalar_one_or_none()
    if account is None or not account.is_connected or not account.is_paper:
        return

    try:
        api_key, api_secret = await get_decrypted_alpaca_credentials(db, account.user_id)
    except Exception:
        logger.exception("Fill reconciliation: could not decrypt Alpaca credentials")
        return

    settings = get_settings()
    try:
        async with AlpacaClient(
            api_key=api_key, api_secret=api_secret, base_url=settings.alpaca_paper_base_url
        ) as client:
            for order in open_orders:
                try:
                    await reconcile_order(db, client, order)
                except Exception:
                    logger.exception(
                        "Fill reconciliation failed for order %s; left unchanged",
                        order.client_order_id,
                    )
    except Exception:
        logger.exception("Fill reconciliation: could not reach Alpaca for agent %s", agent.id)
