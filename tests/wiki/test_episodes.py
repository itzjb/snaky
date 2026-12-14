from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.core.items import upsert_item
from snaky.core.tables import episodes, jobs
from snaky.core.types import Kind, SourceItem, SourceItemIn
from snaky.wiki.episodes import (
    DISCORD_MAX,
    DISCORD_QUIET,
    claim_next_job,
    discord_is_due,
    discord_should_split,
    episode_key_for,
    finish_job,
    promote_due,
    touch_episode,
)

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def make_item(**overrides: object) -> SourceItemIn:
    values: dict[str, object] = {
        "space": "demo",
        "source": "discord",
        "kind": Kind.MESSAGE,
        "external_id": "m1",
        "url": "https://discord.com/channels/1/2/m1",
        "author": "alice",
        "created_at": BASE,
        "updated_at": BASE,
        "content": "hello",
        "metadata": {"channel_id": "c1"},
    }
    values.update(overrides)
    return SourceItemIn.model_validate(values)


def source_item(**overrides: object) -> SourceItem:
    values: dict[str, object] = {
        "id": 1,
        "space": "demo",
        "source": "github",
        "kind": Kind.PR,
        "external_id": "acme/widgets#pr42",
        "url": "https://github.com/acme/widgets/pull/42",
        "created_at": BASE,
        "updated_at": BASE,
        "content": "pr body",
        "metadata": {},
        "version": 1,
        "deleted": False,
    }
    values.update(overrides)
    return SourceItem.model_validate(values)


async def store(db: AsyncConnection, **overrides: object) -> SourceItem:
    item, _ = await upsert_item(db, make_item(**overrides))
    return item


async def episode_rows(db: AsyncConnection) -> list[RowMapping]:
    result = await db.execute(select(episodes).order_by(episodes.c.revision))
    return list(result.mappings())


async def episode_row(db: AsyncConnection, episode_id: int) -> RowMapping:
    result = await db.execute(select(episodes).where(episodes.c.id == episode_id))
    return result.mappings().one()


async def job_row(db: AsyncConnection, job_id: int) -> RowMapping:
    result = await db.execute(select(jobs).where(jobs.c.id == job_id))
    return result.mappings().one()


async def job_count(db: AsyncConnection) -> int:
    result = await db.execute(select(func.count()).select_from(jobs))
    return int(result.scalar_one())


# --- episode_key_for ---


def test_episode_key_for_github_ids() -> None:
    assert episode_key_for(source_item()) == "github:pr:acme/widgets#42"
    assert (
        episode_key_for(source_item(kind=Kind.ISSUE, external_id="acme/widgets#issue7"))
        == "github:issue:acme/widgets#7"
    )
    assert (
        episode_key_for(source_item(kind=Kind.DISCUSSION, external_id="acme/widgets#disc3"))
        == "github:disc:acme/widgets#3"
    )
    assert (
        episode_key_for(source_item(kind=Kind.DOC_FILE, external_id="acme/widgets:docs/guide.md"))
        == "github:file:acme/widgets:docs/guide.md"
    )
    assert (
        episode_key_for(
            source_item(
                kind=Kind.COMMENT,
                external_id="acme/widgets#pr42:comment:1",
                parent_external_id="acme/widgets#pr42",
            )
        )
        == "github:pr:acme/widgets#42"
    )


def test_episode_key_for_commits() -> None:
    assert (
        episode_key_for(source_item(kind=Kind.COMMIT, external_id="acme/widgets@abc123"))
        == "github:commits:acme/widgets:2026-12-14"
    )
    assert (
        episode_key_for(
            source_item(
                kind=Kind.COMMIT,
                external_id="acme/widgets@abc123",
                metadata={"pr": 42},
            )
        )
        == "github:pr:acme/widgets#42"
    )


def test_episode_key_for_discord_and_notion() -> None:
    assert (
        episode_key_for(
            source_item(
                source="discord",
                kind=Kind.MESSAGE,
                external_id="m1",
                metadata={"thread_id": "t1", "channel_id": "c1"},
            )
        )
        == "discord:t1"
    )
    assert (
        episode_key_for(
            source_item(
                source="discord",
                kind=Kind.MESSAGE,
                external_id="m1",
                metadata={"thread_id": None, "channel_id": "c1"},
            )
        )
        == "discord:c1"
    )
    assert (
        episode_key_for(
            source_item(
                source="discord",
                kind=Kind.MESSAGE,
                external_id="m1",
                metadata={"channel_id": "c1"},
            )
        )
        == "discord:c1"
    )
    assert (
        episode_key_for(source_item(source="notion", kind=Kind.PAGE, external_id="page-9"))
        == "notion:page-9"
    )


def test_episode_key_for_unknown_github_id_raises() -> None:
    with pytest.raises(ValueError):
        episode_key_for(source_item(external_id="not-a-known-id"))


# --- Discord 묶기 ---


async def test_discord_split_after_quiet_10m(db: AsyncConnection) -> None:
    first = await store(db, external_id="m1")
    await touch_episode(db, first, "live", BASE, ready_now=False)

    assert DISCORD_QUIET == timedelta(minutes=10)
    assert discord_should_split(BASE, BASE, BASE + timedelta(minutes=10)) is True
    assert discord_should_split(BASE, BASE, BASE + timedelta(minutes=9, seconds=59)) is False

    second_at = BASE + timedelta(minutes=10)
    second = await store(db, external_id="m2", created_at=second_at, updated_at=second_at)
    second_id = await touch_episode(db, second, "live", second_at, ready_now=False)

    rows = await episode_rows(db)
    assert [row["status"] for row in rows] == ["ready", "open"]
    assert rows[0]["item_ids"] == [first.id]
    assert rows[1]["id"] == second_id
    assert rows[1]["item_ids"] == [second.id]
    assert await job_count(db) == 1


async def test_discord_split_after_20m_continuous(db: AsyncConnection) -> None:
    items = []
    ids = []
    for minute in range(0, 21, 5):
        at = BASE + timedelta(minutes=minute)
        item = await store(db, external_id=f"m{minute}", created_at=at, updated_at=at)
        items.append(item)
        ids.append(await touch_episode(db, item, "live", at, ready_now=False))

    assert DISCORD_MAX == timedelta(minutes=20)
    assert discord_is_due(BASE, BASE + timedelta(minutes=15), BASE + timedelta(minutes=20))

    rows = await episode_rows(db)
    assert len(rows) == 2
    assert rows[0]["status"] == "ready"
    assert rows[0]["started_at"] == BASE
    assert len(rows[0]["item_ids"]) == 4
    assert rows[1]["status"] == "open"
    assert rows[1]["id"] == ids[-1]
    assert rows[1]["started_at"] == BASE + timedelta(minutes=20)
    assert rows[1]["item_ids"] == [items[-1].id]


async def test_promote_due_marks_quiet_discord_episode_ready(db: AsyncConnection) -> None:
    item = await store(db, external_id="m1")
    episode_id = await touch_episode(db, item, "live", BASE, ready_now=False)

    assert await promote_due(db, BASE + timedelta(minutes=5)) == 0
    assert await job_count(db) == 0

    assert await promote_due(db, BASE + timedelta(minutes=10)) == 1
    episode = await episode_row(db, episode_id)
    assert episode["status"] == "ready"
    job = await claim_next_job(db)
    assert job is not None
    assert job.episode_id == episode_id

    assert await promote_due(db, BASE + timedelta(minutes=30)) == 0


# --- 작업 큐 ---


async def test_live_lane_claimed_before_backfill(db: AsyncConnection) -> None:
    backfill = await store(
        db,
        source="github",
        kind=Kind.PR,
        external_id="acme/widgets#pr1",
        metadata={},
    )
    backfill_id = await touch_episode(db, backfill, "backfill", BASE, ready_now=True)

    live_at = BASE + timedelta(minutes=5)
    live = await store(
        db,
        source="github",
        kind=Kind.PR,
        external_id="acme/widgets#pr2",
        created_at=live_at,
        updated_at=live_at,
        metadata={},
    )
    live_id = await touch_episode(db, live, "live", live_at, ready_now=True)

    first = await claim_next_job(db)
    assert first is not None
    assert first.lane == "live"
    assert first.episode_id == live_id

    second = await claim_next_job(db)
    assert second is not None
    assert second.lane == "backfill"
    assert second.episode_id == backfill_id

    assert await claim_next_job(db) is None


async def test_same_lane_ordered_by_episode_at(db: AsyncConnection) -> None:
    later_at = BASE + timedelta(minutes=5)
    later = await store(
        db,
        source="github",
        kind=Kind.PR,
        external_id="acme/widgets#pr2",
        created_at=later_at,
        updated_at=later_at,
        metadata={},
    )
    later_id = await touch_episode(db, later, "live", later_at, ready_now=True)

    earlier = await store(
        db,
        source="github",
        kind=Kind.PR,
        external_id="acme/widgets#pr1",
        metadata={},
    )
    earlier_id = await touch_episode(db, earlier, "live", BASE, ready_now=True)

    first = await claim_next_job(db)
    assert first is not None
    assert first.episode_id == earlier_id

    second = await claim_next_job(db)
    assert second is not None
    assert second.episode_id == later_id

    assert await claim_next_job(db) is None


async def test_failed_job_retried_once_then_failed(db: AsyncConnection) -> None:
    item = await store(
        db,
        source="github",
        kind=Kind.PR,
        external_id="acme/widgets#pr1",
        metadata={},
    )
    episode_id = await touch_episode(db, item, "live", BASE, ready_now=True)

    job = await claim_next_job(db)
    assert job is not None
    await finish_job(db, job.id, ok=False, error="first failure")

    failed_once = await job_row(db, job.id)
    assert failed_once["status"] == "queued"
    assert failed_once["attempts"] == 1
    assert failed_once["last_error"] == "first failure"
    assert (await episode_row(db, episode_id))["status"] == "ready"

    retried = await claim_next_job(db)
    assert retried is not None
    assert retried.id == job.id

    await finish_job(db, job.id, ok=False, error="second failure")

    failed_twice = await job_row(db, job.id)
    assert failed_twice["status"] == "failed"
    assert failed_twice["attempts"] == 2
    assert failed_twice["last_error"] == "second failure"

    episode = await episode_row(db, episode_id)
    assert episode["status"] == "failed"
    assert episode["last_error"] == "second failure"

    assert await claim_next_job(db) is None


async def test_pr_updates_merge_into_pending_revision(db: AsyncConnection) -> None:
    first = await store(
        db,
        source="github",
        kind=Kind.PR,
        external_id="acme/widgets#pr7",
        content="v1",
        metadata={},
    )
    episode_id = await touch_episode(db, first, "live", BASE, ready_now=True)

    updated_at = BASE + timedelta(minutes=1)
    updated, changed = await upsert_item(
        db,
        make_item(
            source="github",
            kind=Kind.PR,
            external_id="acme/widgets#pr7",
            content="v2",
            updated_at=updated_at,
            metadata={},
        ),
    )
    assert changed is True

    same_id = await touch_episode(db, updated, "live", updated_at, ready_now=True, final=True)
    assert same_id == episode_id

    rows = await episode_rows(db)
    assert len(rows) == 1
    assert rows[0]["item_ids"] == [first.id, updated.id]
    assert rows[0]["episode_at"] == updated_at
    assert rows[0]["final"] is True
    assert await job_count(db) == 1
