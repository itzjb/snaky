"""에피소드 묶기 규칙과 두 줄(실시간·일괄) 작업 큐.

이 모듈의 함수는 트랜잭션을 커밋하지 않는다. 호출자가 커밋한다.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from pydantic import BaseModel
from sqlalchemy import Integer, cast, func, insert, or_, select, text, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.core.tables import episodes, items, jobs
from snaky.core.types import Kind, Lane, SourceItem
from snaky.i18n import tr

DISCORD_QUIET = timedelta(minutes=10)
DISCORD_MAX = timedelta(minutes=20)

_GITHUB_PR = re.compile(r"(?P<repo>[^#@:]+)#pr(?P<n>\d+)")
_GITHUB_ISSUE = re.compile(r"(?P<repo>[^#@:]+)#issue(?P<n>\d+)")
_GITHUB_DISCUSSION = re.compile(r"(?P<repo>[^#@:]+)#disc(?P<n>\d+)")


class Job(BaseModel):
    """처리 대기열의 작업 하나. `episode_id`는 payload에서 읽는다."""

    id: int
    space: str
    kind: str
    lane: Lane
    episode_id: int


def discord_should_split(
    started_at: datetime,
    last_item_at: datetime,
    msg_at: datetime,
) -> bool:
    """새 메시지가 들어왔을 때 지금 열린 에피소드를 끊어야 하는지 판단한다."""
    return msg_at - last_item_at >= DISCORD_QUIET or msg_at - started_at >= DISCORD_MAX


def discord_is_due(
    started_at: datetime,
    last_item_at: datetime,
    now: datetime,
) -> bool:
    """열린 Discord 에피소드가 지금 마감되어야 하는지 판단한다."""
    return now - last_item_at >= DISCORD_QUIET or now - started_at >= DISCORD_MAX


def _github_key(item: SourceItem) -> str:
    external_id = item.parent_external_id or item.external_id

    match = _GITHUB_PR.fullmatch(external_id)
    if match:
        return f"github:pr:{match.group('repo')}#{match.group('n')}"

    match = _GITHUB_ISSUE.fullmatch(external_id)
    if match:
        return f"github:issue:{match.group('repo')}#{match.group('n')}"

    match = _GITHUB_DISCUSSION.fullmatch(external_id)
    if match:
        return f"github:disc:{match.group('repo')}#{match.group('n')}"

    if "@" in external_id:
        repo, _sha = external_id.split("@", 1)
        pr = item.metadata.get("pr")
        if pr is not None:
            return f"github:pr:{repo}#{pr}"
        return f"github:commits:{repo}:{item.created_at.date().isoformat()}"

    if ":" in external_id:
        repo, path = external_id.split(":", 1)
        return f"github:file:{repo}:{path}"

    raise ValueError(
        tr(
            f"알 수 없는 GitHub 원본 id 형식: {external_id!r}",
            f"Unknown GitHub source id: {external_id!r}",
        )
    )


def episode_key_for(item: SourceItem) -> str:
    """원본 항목이 속한 에피소드 키를 만든다."""
    if item.source == "github":
        return _github_key(item)

    if item.kind == Kind.DIGEST:
        return f"discord:{item.external_id}"

    if item.source == "discord":
        thread_id = item.metadata.get("thread_id")
        if thread_id is not None:
            return f"discord:{thread_id}"
        return f"discord:{item.metadata.get('channel_id')}"

    if item.source == "notion":
        return f"notion:{item.external_id}"

    raise ValueError(tr(f"알 수 없는 원본: {item.source!r}", f"Unknown source: {item.source!r}"))


def _with_item(item_ids: list[int], item_id: int) -> list[int]:
    merged = list(item_ids)
    if item_id not in merged:
        merged.append(item_id)
    return merged


async def _next_revision(conn: AsyncConnection, space: str, key: str) -> int:
    result = await conn.execute(
        select(func.coalesce(func.max(episodes.c.revision), 0)).where(
            episodes.c.space == space,
            episodes.c.key == key,
        )
    )
    return int(result.scalar_one()) + 1


async def _create_episode(
    conn: AsyncConnection,
    *,
    space: str,
    key: str,
    source: str,
    lane: Lane,
    episode_at: datetime,
    status: str,
    item_ids: list[int],
    final: bool,
) -> int:
    revision = await _next_revision(conn, space, key)
    result = await conn.execute(
        insert(episodes)
        .values(
            space=space,
            key=key,
            revision=revision,
            source=source,
            lane=lane,
            episode_at=episode_at,
            started_at=episode_at,
            last_item_at=episode_at,
            status=status,
            item_ids=item_ids,
            final=final,
        )
        .returning(episodes.c.id)
    )
    return int(result.scalar_one())


async def _enqueue(conn: AsyncConnection, *, space: str, lane: Lane, episode_id: int) -> None:
    await conn.execute(
        insert(jobs).values(
            space=space,
            kind="ingest",
            lane=lane,
            payload={"episode_id": episode_id},
        )
    )


async def _lock_open_episode(
    conn: AsyncConnection,
    space: str,
    key: str,
    statuses: tuple[str, ...],
) -> RowMapping | None:
    result = await conn.execute(
        select(episodes)
        .where(
            episodes.c.space == space,
            episodes.c.key == key,
            episodes.c.status.in_(statuses),
        )
        .order_by(episodes.c.revision.desc())
        .limit(1)
        .with_for_update()
    )
    return result.mappings().first()


async def touch_episode(
    conn: AsyncConnection,
    item: SourceItem,
    lane: Lane,
    episode_at: datetime,
    *,
    ready_now: bool,
    final: bool = False,
) -> int:
    """원본 항목을 에피소드에 붙이고 에피소드 id를 반환한다.

    커밋하지 않는다. 호출자가 커밋한다.
    """
    key = episode_key_for(item)

    if ready_now:
        found = await _lock_open_episode(conn, item.space, key, ("open", "ready"))
        if found is not None:
            await conn.execute(
                update(episodes)
                .where(episodes.c.id == found["id"])
                .values(
                    source=item.source,
                    episode_at=episode_at,
                    last_item_at=max(found["last_item_at"], episode_at),
                    item_ids=_with_item(found["item_ids"], item.id),
                    final=bool(found["final"]) or final,
                )
            )
            return int(found["id"])

        episode_id = await _create_episode(
            conn,
            space=item.space,
            key=key,
            source=item.source,
            lane=lane,
            episode_at=episode_at,
            status="ready",
            item_ids=[item.id],
            final=final,
        )
        await _enqueue(conn, space=item.space, lane=lane, episode_id=episode_id)
        return episode_id

    open_row = await _lock_open_episode(conn, item.space, key, ("open",))
    if open_row is not None:
        if not discord_should_split(
            open_row["started_at"],
            open_row["last_item_at"],
            episode_at,
        ):
            await conn.execute(
                update(episodes)
                .where(episodes.c.id == open_row["id"])
                .values(
                    source=item.source,
                    episode_at=episode_at,
                    last_item_at=max(open_row["last_item_at"], episode_at),
                    item_ids=_with_item(open_row["item_ids"], item.id),
                )
            )
            return int(open_row["id"])

        await conn.execute(
            update(episodes).where(episodes.c.id == open_row["id"]).values(status="ready")
        )
        await _enqueue(
            conn,
            space=open_row["space"],
            lane=open_row["lane"],
            episode_id=open_row["id"],
        )

    return await _create_episode(
        conn,
        space=item.space,
        key=key,
        source=item.source,
        lane=lane,
        episode_at=episode_at,
        status="open",
        item_ids=[item.id],
        final=final,
    )


async def promote_due(conn: AsyncConnection, now: datetime) -> int:
    """마감 시간이 된 열린 Discord 에피소드를 ready로 바꾸고 job을 추가한다.

    승격한 에피소드 개수를 반환한다. 커밋하지 않는다.
    """
    rows = (
        (await conn.execute(select(episodes).where(episodes.c.status == "open").with_for_update()))
        .mappings()
        .all()
    )

    promoted = 0
    for row in rows:
        if not discord_is_due(row["started_at"], row["last_item_at"], now):
            continue
        await conn.execute(
            update(episodes).where(episodes.c.id == row["id"]).values(status="ready")
        )
        await _enqueue(
            conn,
            space=row["space"],
            lane=row["lane"],
            episode_id=row["id"],
        )
        promoted += 1
    return promoted


async def claim_next_job(conn: AsyncConnection) -> Job | None:
    """대기 중인 job 하나를 잡아 running으로 바꾼다.

    live 줄을 먼저, 같은 줄에서는 에피소드 시각 오름차순으로 고른다.
    다른 워커가 잡은 행은 건너뛴다. 커밋하지 않는다.
    """
    payload_episode_id = cast(jobs.c.payload["episode_id"].astext, Integer)
    result = await conn.execute(
        select(jobs.c.id, jobs.c.space, jobs.c.kind, jobs.c.lane, jobs.c.payload)
        .select_from(jobs.join(episodes, episodes.c.id == payload_episode_id))
        .where(jobs.c.status == "queued", jobs.c.due_at <= func.now())
        .order_by(
            (jobs.c.lane == "live").desc(),
            episodes.c.episode_at,
            jobs.c.id,
        )
        .limit(1)
        .with_for_update(of=jobs, skip_locked=True)
    )
    row = result.mappings().first()
    if row is None:
        return None

    episode_id = int(row["payload"]["episode_id"])
    await conn.execute(update(jobs).where(jobs.c.id == row["id"]).values(status="running"))
    await conn.execute(update(episodes).where(episodes.c.id == episode_id).values(status="running"))
    return Job(
        id=row["id"],
        space=row["space"],
        kind=row["kind"],
        lane=row["lane"],
        episode_id=episode_id,
    )


async def claim_batch(
    conn: AsyncConnection, *, minimum: int, max_jobs: int, max_chars: int
) -> list[Job]:
    """밀린 job을 묶음으로 잡아 running으로 바꾼다. 묶을 만큼 없으면 빈 목록.

    실시간 job이 몇 건뿐이면 곧바로 하나씩 처리하도록 묶지 않는다. 한 번 실패한
    job과 아직 열린 PR도 하나씩 처리하는 쪽에 맡긴다. 커밋하지 않는다.
    """
    due = (jobs.c.status == "queued", jobs.c.due_at <= func.now())
    live = int(
        await conn.scalar(
            select(func.count()).select_from(jobs).where(*due, jobs.c.lane == "live")
        )
        or 0
    )
    if 0 < live < minimum:
        return []
    due = (*due, jobs.c.lane == ("live" if live else "backfill"))
    oldest = (
        select(jobs.c.space)
        .where(*due, jobs.c.attempts == 0)
        .order_by(jobs.c.id)
        .limit(1)
        .scalar_subquery()
    )
    size = (
        select(func.coalesce(func.sum(func.length(items.c.content)), 0))
        .where(items.c.id == func.any(episodes.c.item_ids))
        .scalar_subquery()
    )
    payload_episode_id = cast(jobs.c.payload["episode_id"].astext, Integer)
    rows = (
        (
            await conn.execute(
                select(
                    jobs.c.id,
                    jobs.c.space,
                    jobs.c.kind,
                    jobs.c.lane,
                    episodes.c.id.label("episode_id"),
                    size.label("size"),
                )
                .select_from(jobs.join(episodes, episodes.c.id == payload_episode_id))
                .where(
                    *due,
                    jobs.c.attempts == 0,
                    jobs.c.space == oldest,
                    or_(~episodes.c.key.startswith("github:pr:"), episodes.c.final.is_(True)),
                )
                .order_by(episodes.c.episode_at, jobs.c.id)
                .limit(max_jobs)
                .with_for_update(of=jobs, skip_locked=True)
            )
        )
        .mappings()
        .all()
    )
    batch: list[Job] = []
    total = 0
    for row in rows:
        total += int(row["size"])
        if batch and total > max_chars:
            break
        batch.append(Job.model_validate({key: row[key] for key in Job.model_fields}))
    if len(batch) < minimum:
        return []
    await conn.execute(
        update(jobs).where(jobs.c.id.in_([job.id for job in batch])).values(status="running")
    )
    await conn.execute(
        update(episodes)
        .where(episodes.c.id.in_([job.episode_id for job in batch]))
        .values(status="running")
    )
    return batch


async def release_jobs(conn: AsyncConnection, batch: list[Job], delay: timedelta) -> None:
    """처리하지 못한 묶음을 실패로 세지 않고 잠시 뒤로 미룬다. 커밋하지 않는다."""
    await conn.execute(
        update(jobs)
        .where(jobs.c.id.in_([job.id for job in batch]))
        .values(status="queued", due_at=func.now() + delay)
    )
    await conn.execute(
        update(episodes)
        .where(episodes.c.id.in_([job.episode_id for job in batch]))
        .values(status="ready")
    )


async def requeue_interrupted(conn: AsyncConnection) -> int:
    """처리하다 꺼져서 running으로 남은 job을 다시 대기로 돌린다. 커밋하지 않는다.

    처리 중인 워커는 space 잠금을 쥐고 있다. 잠금을 얻지 못한 space는 다른
    프로세스가 실제로 처리하고 있는 것이므로 건드리지 않는다.
    """
    spaces = (
        (await conn.execute(select(jobs.c.space).where(jobs.c.status == "running").distinct()))
        .scalars()
        .all()
    )
    count = 0
    for space in spaces:
        locked = await conn.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtext('snaky-ingest:' || :space))"),
            {"space": space},
        )
        if not locked.scalar_one():
            continue
        result = await conn.execute(
            update(jobs)
            .where(jobs.c.space == space, jobs.c.status == "running")
            .values(status="queued")
            .returning(jobs.c.payload)
        )
        episode_ids = [int(payload["episode_id"]) for payload in result.scalars()]
        await conn.execute(
            update(episodes)
            .where(episodes.c.id.in_(episode_ids), episodes.c.status == "running")
            .values(status="ready")
        )
        count += len(episode_ids)
    return count


async def finish_job(
    conn: AsyncConnection,
    job_id: int,
    ok: bool,
    error: str | None,
) -> None:
    """job과 에피소드의 처리 결과를 기록한다.

    실패하면 한 번까지 재시도하고, 두 번째 실패에서 에피소드도 실패로 둔다.
    커밋하지 않는다.
    """
    row = (
        (await conn.execute(select(jobs).where(jobs.c.id == job_id).with_for_update()))
        .mappings()
        .first()
    )
    if row is None:
        return

    episode_id = int(row["payload"]["episode_id"])

    if ok:
        await conn.execute(update(jobs).where(jobs.c.id == job_id).values(status="done"))
        await conn.execute(
            update(episodes).where(episodes.c.id == episode_id).values(status="done")
        )
        return

    attempts = int(row["attempts"]) + 1
    if attempts < 2:
        await conn.execute(
            update(jobs)
            .where(jobs.c.id == job_id)
            .values(status="queued", attempts=attempts, last_error=error)
        )
        await conn.execute(
            update(episodes).where(episodes.c.id == episode_id).values(status="ready")
        )
        return

    await conn.execute(
        update(jobs)
        .where(jobs.c.id == job_id)
        .values(status="failed", attempts=attempts, last_error=error)
    )
    await conn.execute(
        update(episodes)
        .where(episodes.c.id == episode_id)
        .values(status="failed", last_error=error)
    )
