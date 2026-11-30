"""A real concurrent schedule start uses the IntegrityError retry path (#220).

Deterministic, not timing-dependent: an ORM `init` listener on `AgentSchedule` fires
exactly when the route constructs its own new schedule row (after the route's own
SELECT found nothing, before its flush) and, from a genuinely separate connection in
its own thread, commits a competing row for the same (user_id, agent_id) right there -
so by the time the route's own flush runs, the conflict is already real and committed,
every time. This is what actually lets two simultaneous `POST /agent/scheduler/start`
requests collide; it caught a second, real bug beyond the one #220 opened with: the
retry branch's rollback expires `current_user`, and `set_user_scheduler_switch` reads
`user.id` right after, which needs a lazy-load `AsyncSession` can't do outside an
awaited call. `db.refresh(current_user)` after the rollback fixes it.
"""

import asyncio
import threading
import uuid

import asyncpg
import pytest
from conftest import TEST_DATABASE_URL, TestSessionLocal
from httpx import AsyncClient
from sqlalchemy import event, select
from sqlalchemy.engine import make_url
from test_schedule_audit import _login as _login_operator
from test_schedule_audit import _seed_agent, _start, fake_scheduler  # noqa: F401

from app.core.constants import AGENT_SCHEDULE_UPDATED
from app.db.models import AgentSchedule, AuditEvent

_ASYNCPG_DSN = make_url(TEST_DATABASE_URL).set(drivername="postgresql").render_as_string(
    hide_password=False
)


def _insert_competing_row_sync(user_id: uuid.UUID, agent_id: uuid.UUID, interval: int) -> None:
    """Commit a competing schedule row from a genuinely separate connection, blocking
    the calling thread until it's done. Run in its own OS thread (see the `init`
    listener below) so the route's own async session and this one never share
    anything - the only thing they share is the table."""

    async def _go() -> None:
        conn = await asyncpg.connect(_ASYNCPG_DSN)
        try:
            await conn.execute(
                "INSERT INTO agent_schedules "
                "(id, user_id, agent_id, interval_minutes, enabled, created_at, updated_at) "
                "VALUES ($1, $2, $3, $4, true, now(), now())",
                uuid.uuid4(),
                user_id,
                agent_id,
                interval,
            )
        finally:
            await conn.close()

    asyncio.run(_go())


class _RaceOnConstruct:
    """Fires exactly once, synchronously, inside `AgentSchedule.__init__` for this
    agent/user - after the route's own SELECT (which found nothing) and before its
    `db.add`/flush. Blocking the route's thread here (`thread.join()`) until the
    competing INSERT is committed is what makes the route's own flush deterministically
    lose the race, instead of leaving it to real timing.
    """

    def __init__(self, user_id: uuid.UUID, agent_id: uuid.UUID, competing_interval: int):
        self.user_id = user_id
        self.agent_id = agent_id
        self.competing_interval = competing_interval
        self.fired = False

    def __call__(self, target, args, kwargs) -> None:
        if self.fired:
            return
        if kwargs.get("agent_id") != self.agent_id or kwargs.get("user_id") != self.user_id:
            return
        self.fired = True
        thread = threading.Thread(
            target=_insert_competing_row_sync,
            args=(self.user_id, self.agent_id, self.competing_interval),
        )
        thread.start()
        thread.join()


async def _schedule_rows(agent_id: uuid.UUID) -> list[AgentSchedule]:
    async with TestSessionLocal() as db:
        result = await db.execute(select(AgentSchedule).where(AgentSchedule.agent_id == agent_id))
        return list(result.scalars().all())


async def _schedule_audit_count(agent_id: uuid.UUID) -> int:
    async with TestSessionLocal() as db:
        rows = (
            await db.execute(
                select(AuditEvent).where(AuditEvent.event_type == AGENT_SCHEDULE_UPDATED)
            )
        ).scalars().all()
    return sum(1 for row in rows if row.details.get("agent_id") == str(agent_id))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "competing_interval,expected_audit_rows",
    [
        pytest.param(10, 1, id="retry-changes-the-interval"),
        pytest.param(5, 0, id="retry-has-nothing-to-change"),
    ],
)
async def test_concurrent_schedule_start_retries_deterministically(
    client: AsyncClient,
    fake_scheduler,  # noqa: F811 - the imported fixture, used by name per pytest convention
    competing_interval: int,
    expected_audit_rows: int,
):
    auth, user_id = await _login_operator(client, f"schedule-race-{uuid.uuid4()}@example.com")
    agent_id = await _seed_agent(user_id)

    racer = _RaceOnConstruct(user_id, agent_id, competing_interval)
    event.listen(AgentSchedule, "init", racer)
    try:
        response = await _start(client, auth, agent_id, 5)
    finally:
        event.remove(AgentSchedule, "init", racer)

    assert racer.fired, "the race never actually triggered - test setup is broken"
    assert response.status_code == 201, response.text
    assert response.json()["schedule"]["interval_minutes"] == 5

    rows = await _schedule_rows(agent_id)
    assert len(rows) == 1
    assert rows[0].interval_minutes == 5
    assert rows[0].enabled is True
    assert await _schedule_audit_count(agent_id) == expected_audit_rows
