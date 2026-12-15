"""위키 다시 만들기: 비우기, 중복 없는 대기열, 실패하면 되돌리기."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text, update

from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, chunks, episodes, jobs
from snaky.search.indexer import Indexer
from snaky.wiki import rebuild as rebuild_module
from snaky.wiki import worker
from snaky.wiki.rebuild import WikiBusyError, count_records, rebuild
from snaky.wiki.repo import WikiRepo

from .test_batch import PATH_RE, add_records, job_states, make, page


def old_wiki(tmp_path: Path) -> WikiRepo:
    repo = WikiRepo(tmp_path / "demo")
    repo.ensure_init()
    repo.write("SCHEMA", "우리 팀 규칙")
    repo.write("topics/deep/old", "옛 페이지")
    repo.commit("ingest: 옛 페이지")
    return repo


async def test_rebuild_empties_wiki_and_queues_every_record_once(
    db: Any, tmp_path: Path
) -> None:
    ids = await add_records(db, 6)
    repo = old_wiki(tmp_path)
    await Indexer(db.engine, FakeLLM([], dim=DIM)).index_page("demo", "topics/deep/old", "옛 글")
    # 끝난 것, 실패한 것, 하다 만 것, 기다리던 것, 아직 모으는 것
    for number, state in enumerate(("done", "failed", "running"), start=1):
        await db.execute(update(jobs).where(jobs.c.id == number).values(status=state, attempts=2))
        await db.execute(update(episodes).where(episodes.c.id == number).values(status=state))
    await db.execute(update(episodes).where(episodes.c.id == 6).values(status="open"))
    await db.commit()
    assert await count_records(db.engine, "demo") == 5
    await db.rollback()

    result = await rebuild(db.engine, repo, "demo")

    assert result.requeued == 5
    assert repo.list_pages() == ["overview"]
    assert not (repo.root / "topics").exists()
    assert repo.read("SCHEMA") == "우리 팀 규칙"
    assert "옛 페이지" in repo._git("show", f"{result.previous}:topics/deep/old.md")
    queued = await db.execute(
        select(jobs.c.payload).where(jobs.c.status == "queued").order_by(jobs.c.id)
    )
    found = [row["episode_id"] for row in queued.scalars()]
    assert sorted(found) == [1, 2, 3, 4, 5, 6], "모으는 중이던 6번의 job은 건드리지 않는다"
    assert (await db.execute(select(chunks.c.id))).all() == []
    await db.rollback()

    def reply(system: str, user: str) -> str:
        match = PATH_RE.search(user)
        if match is None:
            return json.dumps({"pages": [{"path": "topics/new", "source_ids": ids}]})
        return page(match[1], ids)

    pipeline, _ = make(db, tmp_path, reply)
    assert await worker.consume_batch(db.engine, pipeline) is True
    assert repo.list_pages() == ["overview", "topics/new"]
    assert set(await job_states(db)) == {("done", 2), ("done", 0)}


async def test_rebuild_restores_wiki_when_db_fails(
    db: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await add_records(db, 2)
    repo = old_wiki(tmp_path)

    async def broken(*_args: object) -> int:
        raise RuntimeError("DB 끊김")

    monkeypatch.setattr(rebuild_module, "_requeue", broken)
    with pytest.raises(RuntimeError, match="DB 끊김"):
        await rebuild(db.engine, repo, "demo")

    assert repo.list_pages() == ["overview", "topics/deep/old"]


async def test_rebuild_refuses_while_worker_writes(db: Any, tmp_path: Path) -> None:
    await add_records(db, 2)
    repo = old_wiki(tmp_path)
    async with db.engine.connect() as other:
        await other.execute(text("SELECT pg_advisory_lock(hashtext('snaky-ingest:demo'))"))
        with pytest.raises(WikiBusyError):
            await rebuild(db.engine, repo, "demo")
        await other.execute(text("SELECT pg_advisory_unlock(hashtext('snaky-ingest:demo'))"))

    assert "topics/deep/old" in repo.list_pages()
