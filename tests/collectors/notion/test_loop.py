"""Notion 폴링 수집·차이 저장·루프 테스트."""

from __future__ import annotations

import asyncio
import copy
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from notion_client import AsyncClient
from sqlalchemy import select

import snaky.collectors.notion.loop as loop_module
from snaky.collectors.notion.loop import SyncStats, notion_loop, sync_notion, walk_roots
from snaky.config import (
    EmbeddingConfig,
    EndpointConfig,
    McpConfig,
    NotionSpace,
    Settings,
    SpaceConfig,
)
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, cursors, episodes, items, jobs
from snaky.core.types import SourceItem
from snaky.search.indexer import Indexer

SPACE = "demo"
ROOT = "p1"
EDITED = "2026-12-12T05:30:00.000Z"
LATER = "2026-12-13T06:00:00.000Z"


class RecordingIndexer(Indexer):
    """색인 호출을 기록하는 테스트용 Indexer."""

    def __init__(self, db: Any) -> None:
        super().__init__(db.engine, FakeLLM(replies=lambda system, user: "{}", dim=DIM))
        self.indexed: list[int] = []

    async def index_item(self, item: SourceItem) -> None:
        self.indexed.append(item.id)
        await super().index_item(item)


class _FakeBlocksChildrenEndpoint:
    def __init__(self, fake: FakeNotion) -> None:
        self._fake = fake

    async def list(self, block_id: str, start_cursor: str | None = None) -> dict[str, Any]:
        self._fake.list_calls.append((block_id, start_cursor))
        return self._fake.paginate(
            self._fake.block_store.get(block_id, []),
            start_cursor,
            self._fake.block_page_size,
        )


class _FakePagesEndpoint:
    def __init__(self, fake: FakeNotion) -> None:
        self._fake = fake

    async def retrieve(self, page_id: str) -> dict[str, Any]:
        self._fake.page_calls.append(page_id)
        if page_id not in self._fake.page_store:
            raise KeyError(page_id)
        return copy.deepcopy(self._fake.page_store[page_id])


class _FakeDatabasesEndpoint:
    def __init__(self, fake: FakeNotion) -> None:
        self._fake = fake

    async def retrieve(self, database_id: str) -> dict[str, Any]:
        self._fake.database_calls.append(database_id)
        if database_id not in self._fake.database_sources:
            raise KeyError(database_id)
        return {
            "object": "database",
            "id": database_id,
            "data_sources": [
                {"id": source_id}
                for source_id in self._fake.database_sources[database_id]
            ],
        }


class _FakeDataSourcesEndpoint:
    def __init__(self, fake: FakeNotion) -> None:
        self._fake = fake

    async def query(self, data_source_id: str, start_cursor: str | None = None) -> dict[str, Any]:
        self._fake.query_calls.append((data_source_id, start_cursor))
        return self._fake.paginate(
            self._fake.query_results.get(data_source_id, []),
            start_cursor,
            self._fake.query_page_size,
        )


class FakeNotion:
    """notion_client.AsyncClient 와 같은 엔드포인트 구조를 가진 테스트용 대역."""

    def __init__(self, *, block_page_size: int = 100, query_page_size: int = 100) -> None:
        self.page_store: dict[str, dict[str, Any]] = {}
        self.block_store: dict[str, list[dict[str, Any]]] = {}
        self.database_sources: dict[str, list[str]] = {}
        self.query_results: dict[str, list[dict[str, Any]]] = {}
        self.page_calls: list[str] = []
        self.database_calls: list[str] = []
        self.list_calls: list[tuple[str, str | None]] = []
        self.query_calls: list[tuple[str, str | None]] = []
        self.block_page_size = block_page_size
        self.query_page_size = query_page_size
        self.search_total = 0
        self.search_calls = 0
        self.blocks = SimpleNamespace(children=_FakeBlocksChildrenEndpoint(self))
        self.pages = _FakePagesEndpoint(self)
        self.databases = _FakeDatabasesEndpoint(self)
        self.data_sources = _FakeDataSourcesEndpoint(self)

    async def search(self, **params: Any) -> dict[str, Any]:
        self.search_calls += 1
        return {"results": [{}] * self.search_total, "has_more": False, "next_cursor": None}

    @staticmethod
    def paginate(
        items: list[dict[str, Any]],
        start_cursor: str | None,
        size: int,
    ) -> dict[str, Any]:
        start = int(start_cursor) if start_cursor is not None else 0
        chunk = items[start : start + size]
        next_index = start + size
        has_more = next_index < len(items)
        return {
            "results": copy.deepcopy(chunk),
            "has_more": has_more,
            "next_cursor": str(next_index) if has_more else None,
        }


def paragraph(block_id: str, text: str) -> dict[str, Any]:
    return {
        "object": "block",
        "id": block_id,
        "type": "paragraph",
        "has_children": False,
        "paragraph": {"rich_text": [{"type": "text", "plain_text": text}]},
    }


def child_page_block(page_id: str, title: str) -> dict[str, Any]:
    return {
        "object": "block",
        "id": page_id,
        "type": "child_page",
        "child_page": {"title": title},
    }


def child_database_block(database_id: str, title: str) -> dict[str, Any]:
    return {
        "object": "block",
        "id": database_id,
        "type": "child_database",
        "child_database": {"title": title},
    }


def make_page(
    page_id: str,
    *,
    title: str = "결제 설계",
    edited: str = EDITED,
    created: str = "2026-12-10T01:00:00.000Z",
    parent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "object": "page",
        "id": page_id,
        "created_time": created,
        "last_edited_time": edited,
        "url": f"https://www.notion.so/{page_id.replace('-', '')}",
        "parent": parent or {"type": "workspace", "workspace": True},
        "created_by": {"object": "user", "id": "u0", "name": "Alice"},
        "last_edited_by": {"object": "user", "id": "u1", "name": "Bob"},
        "properties": {
            "Name": {
                "id": "title",
                "type": "title",
                "title": [{"plain_text": title}],
            }
        },
    }


async def run_sync(
    db: Any,
    fake: FakeNotion,
    *,
    cfg: NotionSpace | None = None,
    indexer: RecordingIndexer | None = None,
) -> tuple[SyncStats, RecordingIndexer]:
    used = indexer or RecordingIndexer(db)
    stats = await sync_notion(
        db,
        cast(AsyncClient, fake),
        used,
        SPACE,
        cfg or NotionSpace(roots=[ROOT]),
    )
    return stats, used


async def test_walk_roots_visits_nested_once() -> None:
    fake = FakeNotion(block_page_size=1)
    fake.page_store["p1"] = make_page("p1", title="루트")
    fake.page_store["p2"] = make_page("p2", title="자식")
    fake.page_store["p3"] = make_page("p3", title="DB 행")
    fake.database_sources["db1"] = ["ds1"]
    fake.query_results["ds1"] = [fake.page_store["p3"]]
    fake.block_store["p1"] = [
        paragraph("b1", "본문"),
        child_page_block("p2", "자식"),
        child_database_block("db1", "회의 DB"),
    ]
    fake.block_store["p2"] = [child_page_block("p1", "루트로 돌아감")]
    fake.block_store["p3"] = [child_database_block("db1", "DB 반복")]

    walked = [
        page["id"]
        async for page in walk_roots(cast(AsyncClient, fake), ["p1", "p1"])
    ]

    assert walked == ["p1", "p2", "p3"]
    assert fake.page_calls.count("p1") == 1
    assert fake.page_calls.count("p2") == 1
    assert fake.database_calls == ["db1"]
    assert [call[0] for call in fake.query_calls] == ["ds1"]


async def test_unchanged_page_skipped_by_cursor(db: Any) -> None:
    fake = FakeNotion()
    fake.page_store[ROOT] = make_page(ROOT)
    fake.block_store[ROOT] = [paragraph("b1", "그대로인 본문")]
    indexer = RecordingIndexer(db)

    first, _ = await run_sync(db, fake, indexer=indexer)
    assert first.new_items == 1
    first_calls = len(fake.list_calls)
    first_indexed = list(indexer.indexed)

    second, _ = await run_sync(db, fake, indexer=indexer)

    assert second.new_items == 0
    assert second.episodes_touched == 0
    # 두 번째 동기화에서는 walk_root 의 자식 탐색 1회만 블록을 조회한다.
    assert len(fake.list_calls) - first_calls == 1
    assert indexer.indexed == first_indexed
    versions = (
        await db.execute(
            select(items.c.version).where(items.c.external_id == ROOT)
        )
    ).scalars().all()
    assert list(versions) == [1]


async def test_first_sync_reports_estimate_then_percent_and_later_stays_quiet(
    db: Any, monkeypatch: Any
) -> None:
    fake = FakeNotion()
    for page_id in ("p1", "p2"):
        fake.page_store[page_id] = make_page(page_id)
    fake.block_store["p1"] = [child_page_block("p2", "자식")]
    fake.search_total = 4
    shown: list[str] = []

    def update(name: str, text: str, done: int | None = None, total: int = 0) -> None:
        shown.append(text if done is None else f"{text} {done}/{total}")

    monkeypatch.setattr(loop_module.status, "update", update)

    await run_sync(db, fake)

    assert "페이지 찾는 중… 1 / 약 4개 (25%)" in shown
    assert "페이지 찾는 중… 2 / 약 4개 (50%)" in shown
    assert "읽는 중 1/2" in shown
    assert "색인 중 1/2" in shown

    shown.clear()
    fake.search_calls = 0
    await run_sync(db, fake)
    assert shown == []
    assert fake.search_calls == 0


def test_finding_text_never_claims_to_be_done() -> None:
    assert "(99%)" in loop_module._finding_text(10, 10)
    assert loop_module._finding_text(11, 10) == "페이지 찾는 중… 11개"
    assert loop_module._finding_text(3, None) == "페이지 찾는 중… 3개"


async def test_changed_page_stores_diff(db: Any) -> None:
    fake = FakeNotion()
    fake.page_store[ROOT] = make_page(ROOT)
    fake.block_store[ROOT] = [paragraph("b1", "old line")]

    await run_sync(db, fake)
    first = (
        await db.execute(select(items).where(items.c.external_id == ROOT))
    ).mappings().one()
    assert "diff" not in first["metadata"]

    fake.page_store[ROOT] = make_page(ROOT, edited=LATER)
    fake.block_store[ROOT] = [paragraph("b2", "new line")]

    stats, _ = await run_sync(db, fake)

    assert stats.new_items == 1
    rows = (
        (
            await db.execute(
                select(items)
                .where(items.c.external_id == ROOT)
                .order_by(items.c.version)
            )
        )
        .mappings()
        .all()
    )
    assert [row["version"] for row in rows] == [1, 2]
    diff = rows[1]["metadata"]["diff"]
    assert "-old line" in diff
    assert "+new line" in diff
    assert len(diff) <= 4000


async def test_first_sync_stores_item_episode_cursor_and_index(db: Any) -> None:
    fake = FakeNotion()
    fake.page_store[ROOT] = make_page(ROOT)
    fake.block_store[ROOT] = [paragraph("b1", "첫 문단입니다.")]
    indexer = RecordingIndexer(db)

    stats, _ = await run_sync(db, fake, indexer=indexer)

    rows = (await db.execute(select(items))).mappings().all()
    assert len(rows) == 1
    item = rows[0]
    assert item["source"] == "notion"
    assert item["kind"] == "page"
    assert item["external_id"] == ROOT
    assert item["title"] == "결제 설계"
    assert item["content"] == "첫 문단입니다."
    assert item["metadata"]["properties"]["Name"] == "결제 설계"
    assert "diff" not in item["metadata"]
    assert stats.new_items == 1
    assert stats.episodes_touched == 1

    episode_rows = (await db.execute(select(episodes))).mappings().all()
    assert len(episode_rows) == 1
    episode = episode_rows[0]
    assert episode["key"] == f"notion:{ROOT}"
    assert episode["lane"] == "backfill"
    assert episode["status"] == "ready"
    assert episode["episode_at"] == datetime(2026, 12, 12, 5, 30, tzinfo=UTC)
    assert episode["item_ids"] == [item["id"]]

    job_rows = (await db.execute(select(jobs))).mappings().all()
    assert len(job_rows) == 1
    assert job_rows[0]["lane"] == "backfill"
    assert job_rows[0]["payload"]["episode_id"] == episode["id"]

    cursor_rows = (await db.execute(select(cursors))).mappings().all()
    assert len(cursor_rows) == 1
    cursor = cursor_rows[0]
    assert cursor["source"] == "notion"
    assert cursor["scope"] == "last_edited"
    assert datetime.fromisoformat(cursor["value"]) == datetime(
        2026, 12, 12, 5, 30, tzinfo=UTC
    )
    assert indexer.indexed == [item["id"]]


async def test_meeting_database_page_has_meeting_kind(db: Any) -> None:
    fake = FakeNotion()
    page = make_page(
        "m1",
        title="주간 회의 2026-12-14",
        edited="2026-12-14T02:00:00.000Z",
        parent={"type": "database_id", "database_id": "db-meeting-1"},
    )
    fake.page_store["m1"] = page
    fake.block_store["m1"] = [paragraph("b1", "회의 내용")]
    fake.database_sources["db-meeting-1"] = ["ds1"]
    fake.query_results["ds1"] = [page]
    cfg = NotionSpace(
        roots=["db-meeting-1"],
        meeting_databases=["db-meeting-1"],
    )

    stats, _ = await run_sync(db, fake, cfg=cfg)

    assert stats.new_items == 1
    row = (await db.execute(select(items))).mappings().one()
    assert row["kind"] == "meeting"
    assert row["external_id"] == "m1"


async def test_lane_is_live_when_cursor_exists(db: Any) -> None:
    fake = FakeNotion()
    await run_sync(db, fake, cfg=NotionSpace(roots=[]))

    fake.page_store[ROOT] = make_page(ROOT, edited="2099-01-01T00:00:00.000Z")
    fake.block_store[ROOT] = [paragraph("b1", "live 본문")]

    stats, _ = await run_sync(db, fake)

    assert stats.new_items == 1
    episode = (await db.execute(select(episodes))).mappings().one()
    assert episode["lane"] == "live"
    job = (await db.execute(select(jobs))).mappings().one()
    assert job["lane"] == "live"


async def test_notion_loop_isolates_space_errors_and_stops(
    monkeypatch: Any,
) -> None:
    settings = Settings(
        llm=EndpointConfig(base_url="http://llm.test/v1", model="chat"),
        embeddings=EmbeddingConfig(base_url="http://llm.test/v1", model="embed", dim=8),
        database_url=os.environ.get(
            "SNAKY_TEST_DATABASE_URL",
            "postgresql+psycopg://postgres:snaky@localhost:5433/postgres",
        ),
        wiki_root=Path("."),
        spaces={
            "demo": SpaceConfig(notion=NotionSpace(roots=["bad-root"])),
            "other": SpaceConfig(notion=NotionSpace(roots=["good-root"])),
        },
        mcp=McpConfig(host="0.0.0.0", port=8765, space="demo"),
    )
    stop = asyncio.Event()
    calls: list[tuple[str, list[str]]] = []

    async def fake_sync(
        conn: Any,
        client: Any,
        indexer: Any,
        space: str,
        cfg: NotionSpace,
    ) -> SyncStats:
        calls.append((space, list(cfg.roots)))
        if space == "demo":
            raise RuntimeError("일부러 실패")
        stop.set()
        return SyncStats(new_items=1, episodes_touched=1)

    monkeypatch.setattr(loop_module, "sync_notion", fake_sync)

    await asyncio.wait_for(notion_loop(settings, stop), timeout=10)

    assert [space for space, _roots in calls] == ["demo", "other"]
    assert calls[1][1] == ["good-root"]
    assert stop.is_set()
