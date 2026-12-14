from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.core.items import upsert_item
from snaky.core.tables import episodes, jobs
from snaky.core.types import Kind, SourceItem, SourceItemIn
from snaky.wiki.episodes import touch_episode
from snaky.wiki.worker import consume_loop, consume_once, promote_loop

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


@dataclass
class Outcome:
    ok: bool
    errors: list[str] = field(default_factory=list)


class FakeRunner:
    """run_episode만 흉내 내는 대역. handler가 예외를 던질 수 있다."""

    def __init__(self, handler: Callable[[int], Outcome] | None = None) -> None:
        self.calls: list[int] = []
        self._handler = handler or (lambda episode_id: Outcome(ok=True))

    async def run_episode(self, episode_id: int) -> Outcome:
        self.calls.append(episode_id)
        return self._handler(episode_id)


def make_item(**overrides: object) -> SourceItemIn:
    values: dict[str, object] = {
        "space": "demo",
        "source": "github",
        "kind": Kind.PR,
        "external_id": "acme/widgets#pr1",
        "url": "https://github.com/acme/widgets/pull/1",
        "author": "alice",
        "created_at": BASE,
        "updated_at": BASE,
        "content": "pr body",
        "metadata": {},
    }
    values.update(overrides)
    return SourceItemIn.model_validate(values)


async def store(db: AsyncConnection, **overrides: object) -> SourceItem:
    item, _ = await upsert_item(db, make_item(**overrides))
    return item


async def episode_row(db: AsyncConnection, episode_id: int) -> RowMapping:
    result = await db.execute(select(episodes).where(episodes.c.id == episode_id))
    return result.mappings().one()


async def job_row(db: AsyncConnection, job_id: int) -> RowMapping:
    result = await db.execute(select(jobs).where(jobs.c.id == job_id))
    return result.mappings().one()


async def latest_job_id(db: AsyncConnection) -> int:
    result = await db.execute(select(jobs.c.id).order_by(jobs.c.id.desc()).limit(1))
    return int(result.scalar_one())


async def ready_episode(db: AsyncConnection, **overrides: object) -> tuple[int, int]:
    """ready 상태 에피소드와 job을 하나 만든다."""
    item = await store(db, **overrides)
    episode_id = await touch_episode(db, item, "live", BASE, ready_now=True)
    await db.commit()
    return episode_id, await latest_job_id(db)


async def wait_for_status(
    db: AsyncConnection,
    episode_id: int,
    status: str,
    timeout: float = 5.0,
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if (await episode_row(db, episode_id))["status"] == status:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"에피소드 {episode_id}가 {status} 상태가 되지 않았다")


# --- consume_once ---


async def test_consume_once_success_marks_job_and_episode_done(db: AsyncConnection) -> None:
    episode_id, job_id = await ready_episode(db)
    runner = FakeRunner()

    processed = await consume_once(db.engine, runner)

    assert processed is True
    assert runner.calls == [episode_id]
    assert (await job_row(db, job_id))["status"] == "done"
    assert (await episode_row(db, episode_id))["status"] == "done"


async def test_consume_once_without_queued_job_returns_false(db: AsyncConnection) -> None:
    runner = FakeRunner()

    assert await consume_once(db.engine, runner) is False
    assert runner.calls == []


async def test_consume_once_failure_requeues_job_with_attempt(db: AsyncConnection) -> None:
    episode_id, job_id = await ready_episode(db)
    runner = FakeRunner(lambda episode_id: Outcome(ok=False, errors=["검사 탈락", "링크 오류"]))

    assert await consume_once(db.engine, runner) is True

    job = await job_row(db, job_id)
    assert job["status"] == "queued"
    assert job["attempts"] == 1
    assert job["last_error"] == "검사 탈락; 링크 오류"
    assert (await episode_row(db, episode_id))["status"] == "ready"


async def test_consume_once_exception_requeues_job_with_repr(db: AsyncConnection) -> None:
    _episode_id, job_id = await ready_episode(db)

    def explode(_episode_id: int) -> Outcome:
        raise RuntimeError("boom")

    runner = FakeRunner(explode)

    assert await consume_once(db.engine, runner) is True

    job = await job_row(db, job_id)
    assert job["status"] == "queued"
    assert job["attempts"] == 1
    assert job["last_error"] == "RuntimeError('boom')"


async def test_consume_once_twice_fails_job(db: AsyncConnection) -> None:
    episode_id, job_id = await ready_episode(db)
    runner = FakeRunner(lambda episode_id: Outcome(ok=False, errors=["실패"]))

    await consume_once(db.engine, runner)
    await consume_once(db.engine, runner)

    job = await job_row(db, job_id)
    assert job["status"] == "failed"
    assert job["attempts"] == 2
    episode = await episode_row(db, episode_id)
    assert episode["status"] == "failed"
    assert episode["last_error"] == "실패"


async def test_consume_once_takes_live_job_before_backfill(db: AsyncConnection) -> None:
    backfill = await store(db, external_id="acme/widgets#pr1")
    backfill_id = await touch_episode(db, backfill, "backfill", BASE, ready_now=True)

    live_at = BASE + timedelta(minutes=5)
    live = await store(db, external_id="acme/widgets#pr2", created_at=live_at, updated_at=live_at)
    live_id = await touch_episode(db, live, "live", live_at, ready_now=True)
    await db.commit()

    runner = FakeRunner()

    assert await consume_once(db.engine, runner) is True
    assert await consume_once(db.engine, runner) is True
    assert runner.calls == [live_id, backfill_id]


# --- consume_loop ---


async def test_consume_loop_returns_immediately_when_stop_is_set(db: AsyncConnection) -> None:
    stop = asyncio.Event()
    stop.set()
    runner = FakeRunner()

    await asyncio.wait_for(consume_loop(db.engine, runner, stop, idle_seconds=0.01), timeout=2)

    assert runner.calls == []


async def test_consume_loop_processes_jobs_until_stop(db: AsyncConnection) -> None:
    first_id, _ = await ready_episode(db, external_id="acme/widgets#pr1")
    second_at = BASE + timedelta(minutes=1)
    second_id, _ = await ready_episode(
        db,
        external_id="acme/widgets#pr2",
        created_at=second_at,
        updated_at=second_at,
    )

    stop = asyncio.Event()
    processed: list[int] = []

    def handler(episode_id: int) -> Outcome:
        processed.append(episode_id)
        if len(processed) == 2:
            stop.set()
        return Outcome(ok=True)

    await asyncio.wait_for(
        consume_loop(db.engine, FakeRunner(handler), stop, idle_seconds=0.01), timeout=5
    )

    assert processed == [first_id, second_id]


# --- promote_loop ---


async def test_promote_loop_returns_immediately_when_stop_is_set(db: AsyncConnection) -> None:
    stop = asyncio.Event()
    stop.set()

    await asyncio.wait_for(promote_loop(db.engine, stop, every=0.01), timeout=2)


async def test_promote_loop_marks_quiet_discord_episode_ready(db: AsyncConnection) -> None:
    past = datetime.now(UTC) - timedelta(hours=1)
    item = await store(
        db,
        source="discord",
        kind=Kind.MESSAGE,
        external_id="m1",
        created_at=past,
        updated_at=past,
        content="hello",
        metadata={"channel_id": "c1"},
    )
    episode_id = await touch_episode(db, item, "live", past, ready_now=False)
    await db.commit()
    assert (await episode_row(db, episode_id))["status"] == "open"

    stop = asyncio.Event()
    task = asyncio.create_task(promote_loop(db.engine, stop, every=0.01))
    try:
        await wait_for_status(db, episode_id, "ready")
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=2)

    assert await latest_job_id(db) > 0
