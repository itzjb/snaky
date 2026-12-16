"""위키 되돌리기: 임의 커밋으로 복원하고 이후 에피소드를 다시 대기열에 넣는다."""

from __future__ import annotations

import subprocess

from pydantic import BaseModel
from sqlalchemy import insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.core.tables import episodes, jobs, wiki_changes
from snaky.i18n import tr, tw
from snaky.search.indexer import Indexer
from snaky.wiki.repo import WikiRepo

_LOCK_SQL = "SELECT pg_advisory_lock(hashtext('snaky-ingest:' || :space))"
_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('snaky-ingest:' || :space))"


class RollbackResult(BaseModel):
    requeued: int
    head: str


def _ensure_commit(repo: WikiRepo, sha: str) -> None:
    try:
        result = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=repo.root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise ValueError(tr(f"알 수 없는 커밋: {sha}", f"Unknown commit: {sha}")) from exc
    if result.returncode != 0:
        raise ValueError(tr(f"알 수 없는 커밋: {sha}", f"Unknown commit: {sha}"))


async def rollback(
    engine: AsyncEngine,
    indexer: Indexer,
    repo: WikiRepo,
    space: str,
    sha: str,
) -> RollbackResult:
    """위키 저장소를 `sha` 시점으로 되돌리고 그 이후 ingest된 에피소드를 재대기열에 넣는다."""
    _ensure_commit(repo, sha)

    async with engine.connect() as lock_conn:
        await lock_conn.execute(text(_LOCK_SQL), {"space": space})
        await lock_conn.commit()
        try:
            return await _rollback(engine, indexer, repo, space, sha)
        finally:
            await lock_conn.execute(text(_UNLOCK_SQL), {"space": space})
            await lock_conn.commit()


async def _rollback(
    engine: AsyncEngine,
    indexer: Indexer,
    repo: WikiRepo,
    space: str,
    sha: str,
) -> RollbackResult:
    repo.reset_hard(sha)
    await indexer.reindex_wiki(space, repo)
    cutoff = repo.commit_time(sha)

    async with engine.begin() as conn:
        rows = (await conn.execute(select(wiki_changes.c.episode_id).distinct().where(
            wiki_changes.c.space == space,
            wiki_changes.c.ok.is_(True),
            wiki_changes.c.episode_id.is_not(None),
            wiki_changes.c.at > cutoff,
        ))).scalars().all()
        candidate_ids = sorted(int(episode_id) for episode_id in rows if episode_id is not None)

        requeued = 0
        if candidate_ids:
            episode_rows = (
                await conn.execute(
                    select(episodes.c.id, episodes.c.space, episodes.c.lane)
                    .where(episodes.c.id.in_(candidate_ids))
                    .order_by(episodes.c.id)
                )
            ).mappings().all()
            for row in episode_rows:
                episode_id = int(row["id"])
                await conn.execute(
                    update(episodes)
                    .where(episodes.c.id == episode_id)
                    .values(status="ready", attempts=0, last_error=None)
                )
                await conn.execute(
                    insert(jobs).values(
                        space=row["space"],
                        kind="ingest",
                        lane=row["lane"],
                        payload={"episode_id": episode_id},
                    )
                )
                requeued += 1

        await conn.execute(
            insert(wiki_changes).values(
                space=space,
                kind="rollback",
                commit=repo.head(),
                pages=repo.list_pages(),
                source_ids=[],
                episode_id=None,
                reason=tw(f"{sha[:7]}로 되돌리기", f"Roll back to {sha[:7]}"),
                ok=True,
            )
        )

    return RollbackResult(requeued=requeued, head=repo.head())
