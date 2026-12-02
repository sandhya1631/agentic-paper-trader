"""Idempotent data hygiene that runs at app startup, outside migrations (#122).

Everything here is a data patch, not a schema change — the schema is Alembic's job
(backend/migrations/). This module used to also hold `ensure_*` column/type patches
for databases predating a given model field; those are retired now that the
baseline migration (migrations/versions/20c674679624_baseline.py) covers them, the
same way for a brand-new database or one those patches already upgraded.
"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection


def _token_row_filter(column: str, jsonb_check: str) -> str:
    """A WHERE condition that casts ``column`` to jsonb only when it may hold the token.

    The text checks run first (a CASE fixes the evaluation order, which AND does not),
    so the usual row - no ``"policy_token"`` in its JSON text - is never parsed as
    jsonb, and a row holding the ``\\u0000`` escape (valid ``json`` that jsonb rejects)
    is skipped instead of aborting startup.
    """
    return (
        f"CASE WHEN strpos({column}::text, '\"policy_token\"') > 0 "
        f"AND strpos({column}::text, '\\u0000') = 0 "
        f"THEN {jsonb_check} ELSE false END"
    )


async def ensure_policy_token_scrubbed(conn: AsyncConnection) -> None:
    """Remove signed policy tokens that older code stored with policy decisions (#175).

    The token must exist only in memory between the policy engine and the broker
    gateway. Rows written before the fix kept it in a cycle's
    ``snapshot_json -> 'policy_evaluation'`` and an approval's ``policy_result_json``;
    a cycle's own ``policy_result_json`` is scrubbed too, for completeness. The key is
    removed whatever its value (a DENY stored ``null``). Runs at startup, in
    ``main.py``'s lifespan, so it must stay cheap and must not fail: only rows whose
    JSON text mentions ``"policy_token"`` are cast to ``jsonb`` (the columns are
    ``JSON``), and those holding a ``\\u0000`` escape are left as they are. SQL NULL,
    JSON ``null``, arrays and scalars are never changed. Idempotent: a scrubbed row no
    longer matches.
    """
    await conn.execute(
        text(
            "UPDATE agent_cycles "
            "SET snapshot_json = "
            "(snapshot_json::jsonb #- '{policy_evaluation,policy_token}')::json "
            "WHERE "
            + _token_row_filter(
                "snapshot_json",
                "snapshot_json::jsonb #> '{policy_evaluation,policy_token}' IS NOT NULL",
            )
        )
    )
    for table in ("agent_cycles", "cycle_approvals"):
        await conn.execute(
            text(
                f"UPDATE {table} "
                "SET policy_result_json = (policy_result_json::jsonb - 'policy_token')::json "
                "WHERE "
                + _token_row_filter(
                    "policy_result_json",
                    "policy_result_json::jsonb -> 'policy_token' IS NOT NULL",
                )
            )
        )


async def ensure_agent_config_custom_strategy(conn: AsyncConnection) -> None:
    """Add the optional custom strategy assignment to existing agent tables."""
    await conn.execute(
        text(
            "ALTER TABLE agent_configs "
            "ADD COLUMN IF NOT EXISTS custom_strategy_id UUID "
            "REFERENCES custom_strategies(id) ON DELETE RESTRICT"
        )
    )
