"""위키를 비우고 모아 둔 기록 전부로 다시 쓰게 한다."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import Integer, cast, delete, func, insert, literal, select, text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.core.tables import chunks, episodes, jobs, wiki_changes
from snaky.i18n import tr, tw
from snaky.wiki.repo import WikiRepo

_TRY_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('snaky-ingest:' || :space))"
_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('snaky-ingest:' || :space))"

# 아직 모으는 중인 기록(open)은 다 모이면 평소처럼 정리된다
_COLLECTED = episodes.c.status != "open"


class WikiBusyError(RuntimeError):
    """다른 프로세스가 이 위키를 쓰고 있을 때."""


@dataclass
class RebuildResult:
    requeued: int
    # 비우기 직전 커밋. 이전 위키는 여기에 남아 있다
    previous: str


async def count_records(engine: AsyncEngine, space: str) -> int:
    async with engine.connect() as conn:
        count = await conn.scalar(
            select(func.count())
            .select_from(episodes)
            .where(episodes.c.space == space, _COLLECTED)
        )
    return int(count or 0)


async def rebuild(engine: AsyncEngine, repo: WikiRepo, space: str) -> RebuildResult:
    """위키 페이지를 비우고 기록을 모두 대기열에 다시 넣는다. 쓰는 일은 서버가 한다."""
    async with engine.connect() as lock_conn:
        locked = await lock_conn.scalar(text(_TRY_LOCK_SQL), {"space": space})
        await lock_conn.commit()
        if not locked:
            raise WikiBusyError(
                tr(
                    "다른 snaky가 이 위키를 정리하고 있습니다. 먼저 끄세요.",
                    "Another snaky is writing this wiki. Stop it first.",
                )
            )
        try:
            return await _rebuild(engine, repo, space)
        finally:
            await lock_conn.execute(text(_UNLOCK_SQL), {"space": space})
            await lock_conn.commit()


async def _rebuild(engine: AsyncEngine, repo: WikiRepo, space: str) -> RebuildResult:
    repo.ensure_init()
    # 사용자가 고치고 커밋하지 않은 내용도 기록에 남긴 뒤 비운다
    previous = repo.commit(tw("wiki: 다시 만들기 전 상태", "wiki: state before rebuild"))
    repo.clear_pages()
    head = repo.commit(tw("wiki: 처음부터 다시 만들기", "wiki: rebuild from scratch"))
    try:
        requeued = await _requeue(engine, space, head)
    except BaseException:
        repo.reset_hard(previous)
        raise
    return RebuildResult(requeued=requeued, previous=previous)


async def _requeue(engine: AsyncEngine, space: str, head: str) -> int:
    targets = select(episodes.c.id).where(episodes.c.space == space, _COLLECTED)
    async with engine.begin() as conn:
        # 이미 기다리던 job이 남으면 같은 기록을 두 번 정리한다
        await conn.execute(
            delete(jobs).where(
                jobs.c.space == space,
                jobs.c.kind == "ingest",
                jobs.c.status != "done",
                cast(jobs.c.payload["episode_id"].astext, Integer).in_(targets),
            )
        )
        # 새로 들어온 기록을 먼저 정리하도록 backfill 줄에 세운다
        await conn.execute(
            insert(jobs).from_select(
                ["space", "kind", "lane", "payload"],
                select(
                    episodes.c.space,
                    literal("ingest"),
                    literal("backfill"),
                    cast(func.jsonb_build_object("episode_id", episodes.c.id), JSONB),
                )
                .where(episodes.c.space == space, _COLLECTED)
                .order_by(episodes.c.episode_at, episodes.c.id),
            )
        )
        result = await conn.execute(
            update(episodes)
            .where(episodes.c.space == space, _COLLECTED)
            .values(status="ready", attempts=0, last_error=None)
        )
        await conn.execute(
            delete(chunks).where(chunks.c.space == space, chunks.c.owner_type == "page")
        )
        await conn.execute(
            insert(wiki_changes).values(
                space=space,
                kind="rollback",
                commit=head,
                reason=tw("처음부터 다시 만들기", "Rebuild from scratch"),
                ok=True,
            )
        )
    return result.rowcount


__all__: list[str] = [
    "RebuildResult",
    "WikiBusyError",
    "count_records",
    "rebuild",
]
