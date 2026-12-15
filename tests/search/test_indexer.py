"""임베딩이 실패해도 저장은 끝나고 색인만 미뤄지는지 확인한다."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import httpx
import openai
import pytest
from sqlalchemy import select

from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, chunks
from snaky.core.types import Kind, SourceItemIn
from snaky.search.indexer import Indexer, index_loop, stored_dim
from snaky.search.searcher import Searcher

NAN = "failed to encode response: json: unsupported value: NaN"


class FlakyLLM(FakeLLM):
    """`독`이 든 글은 Ollama처럼 500으로 거절하고, down이면 연결이 끊긴다."""

    def __init__(self) -> None:
        super().__init__(replies=[], dim=DIM)
        self.down = False
        self.broken = False
        self.requests = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.requests += 1
        request = httpx.Request("POST", "http://llm.test/v1/embeddings")
        if self.down:
            raise openai.APIConnectionError(request=request)
        if self.broken or any("독" in text for text in texts):
            raise openai.InternalServerError(
                NAN, response=httpx.Response(500, request=request), body=None
            )
        return await super().embed(texts)


def page_text(*words: str) -> str:
    return "\n\n".join(f"{word} " + "가" * 1100 for word in words)


async def filled(db: Any) -> list[bool]:
    rows = await db.execute(
        select(chunks.c.embedding.is_not(None)).order_by(chunks.c.owner_ref, chunks.c.ord)
    )
    found = list(rows.scalars())
    await db.rollback()
    return found


async def test_one_bad_chunk_leaves_the_rest_searchable(
    db: Any, caplog: pytest.LogCaptureFixture
) -> None:
    llm = FlakyLLM()
    indexer = Indexer(db.engine, llm)

    await indexer.index_page("demo", "topics/a", page_text("하나", "독약", "셋", "넷"))

    states = await filled(db)
    assert states.count(False) >= 1 and states.count(True) >= 2
    hits = await Searcher(db.engine, llm).search("demo", "셋", scope="wiki", limit=5)
    assert [hit.ref for hit in hits] == ["topics/a"]

    with caplog.at_level(logging.WARNING):
        assert await indexer.fill_missing() == states.count(False)
    assert "위키 페이지 topics/a의 2번째 부분" in caplog.text
    assert "NaN" in caplog.text
    assert "가가가" not in caplog.text
    assert await indexer.fill_missing() == 0, "거절된 청크를 계속 다시 보내지 않는다"


async def test_bad_chunk_is_found_by_keyword(db: Any) -> None:
    llm = FlakyLLM()
    await Indexer(db.engine, llm).index_page("demo", "topics/a", "독약 보관 규칙")

    hits = await Searcher(db.engine, llm).search("demo", "보관", scope="wiki", limit=5)

    assert [hit.ref for hit in hits] == ["topics/a"]


@pytest.mark.parametrize("fault", ["down", "broken"])
async def test_server_fault_is_retried_until_it_recovers(
    db: Any, caplog: pytest.LogCaptureFixture, fault: str
) -> None:
    llm = FlakyLLM()
    setattr(llm, fault, True)
    indexer = Indexer(db.engine, llm)
    await indexer.index_page("demo", "topics/a", page_text("하나", "둘"))
    assert not any(await filled(db))

    stop = asyncio.Event()
    with caplog.at_level(logging.INFO):
        task = asyncio.create_task(index_loop(indexer, stop, every=0.01))
        before = llm.requests
        while llm.requests < before + 8:
            await asyncio.sleep(0.01)
        setattr(llm, fault, False)
        async with asyncio.timeout(5):
            while not all(await filled(db)):
                await asyncio.sleep(0.01)
            while "마쳤습니다" not in caplog.text:
                await asyncio.sleep(0.01)
        stop.set()
        await task

    assert caplog.text.count("색인을 미룹니다") == 1
    assert "번째 부분" not in caplog.text


async def test_search_falls_back_to_keywords_when_embedding_is_down(db: Any) -> None:
    llm = FlakyLLM()
    await Indexer(db.engine, llm).index_page("demo", "topics/a", "배포 일정 정리")
    llm.down = True

    hits = await Searcher(db.engine, llm).search("demo", "배포 일정", scope="wiki", limit=5)

    assert [hit.ref for hit in hits] == ["topics/a"]


class Pages:
    def list_pages(self) -> list[str]:
        return ["topics/a"]

    def read(self, path: str) -> str | None:
        return "위키 본문"


async def add_item(db: Any, content: str) -> int:
    now = datetime(2026, 12, 15, tzinfo=UTC)
    item, _ = await upsert_item(
        db,
        SourceItemIn(
            space="demo",
            source="notion",
            kind=Kind.PAGE,
            external_id="page-1",
            url="https://notion.test/1",
            author="alice",
            created_at=now,
            updated_at=now,
            title="제목",
            content=content,
        ),
    )
    await db.commit()
    return item.id


async def test_reindex_replaces_everything_with_latest_versions(db: Any) -> None:
    await add_item(db, "옛 내용")
    latest = await add_item(db, "새 내용")
    llm = FlakyLLM()
    indexer = Indexer(db.engine, llm)
    await indexer.index_page("demo", "topics/gone", "지워진 페이지")
    seen: list[tuple[int, int]] = []

    result = await indexer.reindex({"demo": Pages()}, DIM, lambda *step: seen.append(step))

    assert result == (2, 0)
    assert seen == [(0, 2), (2, 2)]
    rows = await db.execute(select(chunks.c.owner_ref, chunks.c.text).order_by(chunks.c.id))
    assert rows.all() == [(f"s{latest}", "제목\n\n새 내용"), ("topics/a", "위키 본문")]
    assert await filled(db) == [True, True]


async def test_reindex_keeps_old_index_when_server_is_down(db: Any) -> None:
    llm = FlakyLLM()
    indexer = Indexer(db.engine, llm)
    await indexer.index_page("demo", "topics/old", "기존 색인")
    llm.down = True

    with pytest.raises(openai.APIConnectionError):
        await indexer.reindex({"demo": Pages()}, DIM)

    assert await filled(db) == [True]


async def test_reindex_changes_vector_length(db: Any) -> None:
    async def size() -> int:
        found = await stored_dim(db)
        await db.rollback()
        return found

    other = FakeLLM(replies=[], dim=8)
    chunks.c.embedding.type.dim = 8  # pyright: ignore[reportAttributeAccessIssue]
    try:
        assert await Indexer(db.engine, other).reindex({"demo": Pages()}, 8) == (1, 0)
        assert await size() == 8
        hits = await Searcher(db.engine, other).search("demo", "본문", limit=5)
        assert [hit.ref for hit in hits] == ["topics/a"]
    finally:
        chunks.c.embedding.type.dim = DIM  # pyright: ignore[reportAttributeAccessIssue]
        await Indexer(db.engine, FlakyLLM()).reindex({}, DIM)
    assert await size() == DIM

    with pytest.raises(ValueError, match="2000"):
        await Indexer(db.engine, other).reindex({}, 2560)


async def test_every_chunk_carries_the_title(db: Any) -> None:
    body = "\n\n".join(f"{name} " + "가" * 900 for name in ("개요", "문제", "도입비용"))
    await add_item(db, body)
    llm = FakeLLM(replies=[], dim=DIM)

    class Long(Pages):
        def read(self, path: str) -> str | None:
            return f"---\ntitle: 별솔 분석\nupdated: 2026-12-15\n---\n\n{body}"

    await Indexer(db.engine, llm).reindex({"demo": Long()}, DIM)

    rows = await db.execute(
        select(chunks.c.owner_type, chunks.c.text).order_by(chunks.c.owner_type, chunks.c.ord)
    )
    texts: dict[str, list[str]] = {}
    for kind, text in rows:
        assert len(text) <= 1200
        texts.setdefault(kind, []).append(text)
    await db.rollback()
    assert len(texts["item"]) > 2 and len(texts["page"]) > 2
    assert all(text.startswith("제목\n\n") for text in texts["item"])
    assert texts["page"][0].startswith("---\ntitle: 별솔 분석")
    assert all(text.startswith("별솔 분석\n\n") for text in texts["page"][1:])

    hits = await Searcher(db.engine, llm).search("demo", "별솔 분석 도입비용", "wiki", limit=1)
    assert (hits[0].title, str(hits[0].date)) == ("별솔 분석", "2026-12-15")
    assert "도입비용" in hits[0].snippet
