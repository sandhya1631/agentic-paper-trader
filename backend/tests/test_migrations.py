"""`alembic upgrade head` reproduces the current schema, from empty or from a
database the old create_all + ensure_* patches already built (#122).

These use their own disposable databases (never TEST_DATABASE_URL, which the rest
of the suite owns), created and dropped per test so they never interfere with each
other or with a parallel run.
"""

import asyncio
from pathlib import Path

import pytest
from alembic.command import upgrade
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

import app.db.models  # noqa: F401  (registers every table on Base.metadata)
from app.db.base import Base
from tests.conftest import TEST_DATABASE_URL

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_ADMIN_URL = make_url(TEST_DATABASE_URL).set(database="postgres")
_ALEMBIC_INI = str(_BACKEND_DIR / "alembic.ini")
_MIGRATIONS_DIR = str(_BACKEND_DIR / "migrations")


async def _create_database(name: str) -> None:
    engine = create_async_engine(_ADMIN_URL, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await engine.dispose()


async def _drop_database(name: str) -> None:
    engine = create_async_engine(_ADMIN_URL, isolation_level="AUTOCOMMIT")
    async with engine.connect() as conn:
        await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
    await engine.dispose()


def _database_url(name: str) -> str:
    return make_url(TEST_DATABASE_URL).set(database=name).render_as_string(hide_password=False)


def _run_alembic_upgrade_head(database_url: str) -> None:
    """alembic's Config/upgrade are sync and call asyncio.run() internally (env.py),
    so this must run off the current event loop — the caller offloads it to a thread.
    """
    config = Config(_ALEMBIC_INI)
    # Via attributes, not set_main_option: env.py checks this first and would
    # otherwise overwrite a plain set_main_option call with Settings.database_url.
    config.attributes["sqlalchemy.url"] = database_url
    config.set_main_option("script_location", _MIGRATIONS_DIR)
    upgrade(config, "head")


async def _introspect(database_url: str) -> dict[str, dict[str, str]]:
    engine = create_async_engine(database_url)
    async with engine.connect() as conn:

        def _inspect(sync_conn):
            inspector = inspect(sync_conn)
            return {
                table: {c["name"]: str(c["type"]) for c in inspector.get_columns(table)}
                for table in sorted(inspector.get_table_names())
                if table != "alembic_version"
            }

        result = await conn.run_sync(_inspect)
    await engine.dispose()
    return result


@pytest.mark.asyncio
async def test_upgrade_from_empty_matches_models():
    """alembic upgrade head on an empty database yields the same schema
    Base.metadata.create_all (today's models) would."""
    alembic_db = "agentic_paper_trader_test_alembic_fresh"
    reference_db = "agentic_paper_trader_test_alembic_reference"
    await _create_database(alembic_db)
    await _create_database(reference_db)
    try:
        await asyncio.to_thread(_run_alembic_upgrade_head, _database_url(alembic_db))

        reference_engine = create_async_engine(_database_url(reference_db))
        async with reference_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await reference_engine.dispose()

        via_alembic = await _introspect(_database_url(alembic_db))
        via_create_all = await _introspect(_database_url(reference_db))
        assert via_alembic == via_create_all
    finally:
        await _drop_database(alembic_db)
        await _drop_database(reference_db)


@pytest.mark.asyncio
async def test_upgrade_on_create_all_db():
    """alembic upgrade head applies cleanly on top of a database the old
    create_all (+ now-retired ensure_* patches) already built: no drift, no
    conflict, and the result matches a from-empty alembic run."""
    legacy_db = "agentic_paper_trader_test_alembic_legacy"
    fresh_db = "agentic_paper_trader_test_alembic_fresh2"
    await _create_database(legacy_db)
    await _create_database(fresh_db)
    try:
        legacy_engine = create_async_engine(_database_url(legacy_db))
        async with legacy_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await legacy_engine.dispose()

        await asyncio.to_thread(_run_alembic_upgrade_head, _database_url(legacy_db))
        await asyncio.to_thread(_run_alembic_upgrade_head, _database_url(fresh_db))

        via_legacy = await _introspect(_database_url(legacy_db))
        via_fresh = await _introspect(_database_url(fresh_db))
        assert via_legacy == via_fresh
    finally:
        await _drop_database(legacy_db)
        await _drop_database(fresh_db)
