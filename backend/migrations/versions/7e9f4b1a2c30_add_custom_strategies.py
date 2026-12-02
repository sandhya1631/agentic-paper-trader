"""Add user-owned custom strategies.

Revision ID: 7e9f4b1a2c30
Revises: 20c674679624
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "7e9f4b1a2c30"
down_revision: Union[str, Sequence[str], None] = "20c674679624"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "custom_strategies" not in existing_tables:
        op.create_table(
            "custom_strategies",
            sa.Column("user_id", sa.Uuid(), nullable=False),
            sa.Column("name", sa.String(length=80), nullable=False),
            sa.Column("instructions", sa.Text(), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("is_active", sa.Boolean(), nullable=False),
            sa.Column("id", sa.Uuid(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )

    existing_tables.add("custom_strategies")
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("custom_strategies")}
    if "ix_custom_strategies_user_id" not in indexes:
        op.create_index(
            "ix_custom_strategies_user_id",
            "custom_strategies",
            ["user_id"],
            unique=False,
        )

    if "agent_configs" in existing_tables:
        columns = {column["name"] for column in sa.inspect(bind).get_columns("agent_configs")}
        if "custom_strategy_id" not in columns:
            op.add_column(
                "agent_configs",
                sa.Column("custom_strategy_id", sa.Uuid(), nullable=True),
            )

        indexes = {index["name"] for index in sa.inspect(bind).get_indexes("agent_configs")}
        if "ix_agent_configs_custom_strategy_id" not in indexes:
            op.create_index(
                "ix_agent_configs_custom_strategy_id",
                "agent_configs",
                ["custom_strategy_id"],
                unique=False,
            )

        foreign_keys = sa.inspect(bind).get_foreign_keys("agent_configs")
        has_custom_strategy_fk = any(
            foreign_key["constrained_columns"] == ["custom_strategy_id"]
            and foreign_key["referred_table"] == "custom_strategies"
            for foreign_key in foreign_keys
        )
        if not has_custom_strategy_fk:
            op.create_foreign_key(
                None,
                "agent_configs",
                "custom_strategies",
                ["custom_strategy_id"],
                ["id"],
                ondelete="RESTRICT",
            )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "agent_configs" in existing_tables:
        foreign_keys = inspector.get_foreign_keys("agent_configs")
        for foreign_key in foreign_keys:
            if (
                foreign_key["constrained_columns"] == ["custom_strategy_id"]
                and foreign_key["referred_table"] == "custom_strategies"
            ):
                op.drop_constraint(
                    foreign_key["name"],
                    "agent_configs",
                    type_="foreignkey",
                )

        columns = {column["name"] for column in sa.inspect(bind).get_columns("agent_configs")}
        if "custom_strategy_id" in columns:
            indexes = {index["name"] for index in sa.inspect(bind).get_indexes("agent_configs")}
            if "ix_agent_configs_custom_strategy_id" in indexes:
                op.drop_index(
                    "ix_agent_configs_custom_strategy_id",
                    table_name="agent_configs",
                )
            op.drop_column("agent_configs", "custom_strategy_id")

    if "custom_strategies" in existing_tables:
        indexes = {index["name"] for index in sa.inspect(bind).get_indexes("custom_strategies")}
        if "ix_custom_strategies_user_id" in indexes:
            op.drop_index("ix_custom_strategies_user_id", table_name="custom_strategies")
        op.drop_table("custom_strategies")
