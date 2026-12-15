"""위키 되돌리기 테스트: 파일 복원·재색인·이후 에피소드 재대기열."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, select

from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, chunks, episodes, jobs, wiki_changes
from snaky.search.indexer import Indexer
from snaky.wiki.repo import WikiRepo
from snaky.wiki.rollback import rollback

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)

SQLITE_PAGE = (
    "---\n"
    "title: 메인 DB\n"
    "type: decision\n"
    "status: current\n"
    "updated: 2026-12-03\n"
    "decided: 2026-12-03\n"
    "sources: [s1]\n"
    "---\n\n"
    "# 메인 DB: SQLite\n\n"
    "## 현재 결정\n"
    "SQLite 사용.[^s1]\n\n"
    "## 이유\n"
    "단순함.[^s1]\n\n"
    "## 이력\n"
    "| 날짜 | 결정 | 근거 |\n"
    "|---|---|---|\n"
    "| 2026-12-03 | SQLite로 시작 | [^s1] |\n"
)

POSTGRES_PAGE = (
    "---\n"
    "title: 메인 DB\n"
    "type: decision\n"
    "status: current\n"
    "updated: 2026-12-14\n"
    "decided: 2026-12-14\n"
    "sources: [s1, s2]\n"
    "---\n\n"
    "# 메인 DB: PostgreSQL\n\n"
    "## 현재 결정\n"
    "PostgreSQL 사용.[^s2]\n\n"
    "## 이유\n"
    "동시 쓰기 문제.[^s2]\n\n"
    "## 이력\n"
    "| 날짜 | 결정 | 근거 |\n"
    "|---|---|---|\n"
    "| 2026-12-14 | SQLite → PostgreSQL | [^s2] |\n"
    "| 2026-12-03 | SQLite로 시작 | [^s1] |\n"
)


async def insert_episode(
    db,
    *,
    key: str,
    status: str = "done",
    lane: str = "live",
    attempts: int = 1,
    last_error: str | None = None,
) -> int:
    result = await db.execute(
        insert(episodes)
        .values(
            space="demo",
            key=key,
            revision=1,
            source="discord",
            lane=lane,
            episode_at=BASE,
            started_at=BASE,
            last_item_at=BASE,
            status=status,
            item_ids=[1],
            attempts=attempts,
            last_error=last_error,
        )
        .returning(episodes.c.id)
    )
    return int(result.scalar_one())


async def insert_job(db, episode_id: int, *, lane: str = "live", status: str = "done") -> None:
    await db.execute(
        insert(jobs).values(
            space="demo",
            kind="ingest",
            lane=lane,
            payload={"episode_id": episode_id},
            status=status,
        )
    )


async def insert_change(
    db,
    *,
    at: datetime,
    episode_id: int | None,
    commit: str | None,
    ok: bool = True,
    reason: str = "변경",
) -> None:
    await db.execute(
        insert(wiki_changes).values(
            space="demo",
            at=at,
            commit=commit,
            kind="ingest",
            episode_id=episode_id,
            pages=["decisions/main-db"],
            source_ids=[1],
            reason=reason,
            ok=ok,
        )
    )


async def test_rollback_restores_files_and_requeues_later_episodes(
    db, tmp_path: Path
) -> None:
    repo = WikiRepo(tmp_path / "demo")
    repo.ensure_init()
    repo.write("decisions/main-db", SQLITE_PAGE)
    sha1 = repo.commit("ingest: SQLite 결정")
    repo.write("decisions/main-db", POSTGRES_PAGE)
    sha2 = repo.commit("ingest: PostgreSQL 결정")
    cutoff = repo.commit_time(sha1)

    ep1 = await insert_episode(db, key="discord:1", status="done")
    ep2 = await insert_episode(
        db,
        key="discord:2",
        status="done",
        lane="backfill",
        attempts=2,
        last_error="이전 오류",
    )
    ep4 = await insert_episode(db, key="discord:4", status="failed")
    await insert_job(db, ep1)
    await insert_job(db, ep2, lane="backfill")

    await insert_change(
        db, at=cutoff - timedelta(minutes=1), episode_id=ep1, commit=sha1, reason="SQLite 결정"
    )
    await insert_change(
        db,
        at=cutoff + timedelta(minutes=1),
        episode_id=ep2,
        commit=sha2,
        reason="PostgreSQL 결정",
    )
    # 같은 에피소드의 실패 이력과 중복 성공 이력은 job을 하나로 합친다.
    await insert_change(
        db, at=cutoff + timedelta(minutes=2), episode_id=ep2, commit=sha2, reason="재시도"
    )
    await insert_change(
        db, at=cutoff + timedelta(minutes=1), episode_id=ep4, commit=sha2, ok=False
    )
    # episodes에 없는 에피소드 id는 건너뛴다.
    await insert_change(db, at=cutoff + timedelta(minutes=1), episode_id=9999, commit=sha2)

    await db.execute(
        insert(chunks),
        [
            {
                "space": "demo",
                "owner_type": "page",
                "owner_ref": "decisions/main-db",
                "ord": 0,
                "text": POSTGRES_PAGE,
                "embedding": [0.1] * DIM,
            },
            {
                "space": "demo",
                "owner_type": "page",
                "owner_ref": "topics/ghost",
                "ord": 0,
                "text": "유령 페이지",
                "embedding": [0.1] * DIM,
            },
            {
                "space": "demo",
                "owner_type": "item",
                "owner_ref": "s1",
                "ord": 0,
                "text": "원본 항목 청크",
                "embedding": [0.1] * DIM,
            },
        ],
    )
    await db.commit()

    llm = FakeLLM(replies=[], dim=DIM)
    indexer = Indexer(db.engine, llm)

    result = await rollback(db.engine, indexer, repo, "demo", sha1)

    assert result.requeued == 1
    assert result.head == sha1
    assert repo.head() == sha1
    assert repo.list_pages() == ["decisions/main-db", "overview"]
    assert repo.read("decisions/main-db") == SQLITE_PAGE

    episode_rows = {
        int(row["id"]): row
        for row in (await db.execute(select(episodes))).mappings().all()
    }
    assert episode_rows[ep2]["status"] == "ready"
    assert episode_rows[ep2]["attempts"] == 0
    assert episode_rows[ep2]["last_error"] is None
    assert episode_rows[ep1]["status"] == "done"
    assert episode_rows[ep1]["attempts"] == 1
    assert episode_rows[ep4]["status"] == "failed"

    job_rows = (await db.execute(select(jobs))).mappings().all()
    queued = [row for row in job_rows if row["status"] == "queued"]
    assert len(queued) == 1
    assert queued[0]["space"] == "demo"
    assert queued[0]["kind"] == "ingest"
    assert queued[0]["lane"] == "backfill"
    assert queued[0]["payload"] == {"episode_id": ep2}
    assert len(job_rows) == 3

    change_rows = (
        (
            await db.execute(
                select(wiki_changes).where(wiki_changes.c.kind == "rollback")
            )
        )
        .mappings()
        .all()
    )
    assert len(change_rows) == 1
    rollback_row = change_rows[0]
    assert rollback_row["space"] == "demo"
    assert rollback_row["commit"] == sha1
    assert rollback_row["pages"] == ["decisions/main-db", "overview"]
    assert rollback_row["source_ids"] == []
    assert rollback_row["episode_id"] is None
    assert rollback_row["reason"] == f"{sha1[:7]}로 되돌리기"
    assert rollback_row["ok"] is True

    chunk_rows = (
        (
            await db.execute(
                select(chunks).where(chunks.c.space == "demo")
            )
        )
        .mappings()
        .all()
    )
    page_chunks = [row for row in chunk_rows if row["owner_type"] == "page"]
    assert {row["owner_ref"] for row in page_chunks} == {"decisions/main-db", "overview"}
    page_texts = "\n".join(row["text"] for row in page_chunks)
    assert "SQLite" in page_texts
    assert "PostgreSQL" not in page_texts
    assert "유령 페이지" not in page_texts
    assert any(
        row["owner_type"] == "item" and row["owner_ref"] == "s1" for row in chunk_rows
    )


async def test_rollback_unknown_sha_fails_without_changes(db, tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "demo")
    repo.ensure_init()
    repo.write("decisions/main-db", SQLITE_PAGE)
    head = repo.commit("ingest: SQLite 결정")

    ep = await insert_episode(db, key="discord:1")
    await insert_job(db, ep)
    await insert_change(
        db, at=BASE, episode_id=ep, commit=head, reason="SQLite 결정"
    )
    await db.commit()

    async def snapshot() -> tuple[list[dict], list[dict], list[dict]]:
        return (
            [dict(row) for row in (await db.execute(select(episodes))).mappings().all()],
            [dict(row) for row in (await db.execute(select(jobs))).mappings().all()],
            [
                dict(row)
                for row in (await db.execute(select(wiki_changes))).mappings().all()
            ],
        )

    before = await snapshot()
    indexer = Indexer(db.engine, FakeLLM(replies=[], dim=DIM))

    with pytest.raises(ValueError):
        await rollback(db.engine, indexer, repo, "demo", "deadbeefdeadbeef")

    assert repo.head() == head
    assert repo.read("decisions/main-db") == SQLITE_PAGE
    assert await snapshot() == before
