"""Notion 속성이 검색과 답변에 쓰이는지 확인한다."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.properties import item_body, property_texts
from snaky.core.tables import DIM, chunks
from snaky.core.types import Kind, SourceItem, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.serve.answer import _prompt_item

NOW = datetime(2026, 12, 15, tzinfo=UTC)
PROPERTIES = {
    "이름": "별솔",
    "담당자": ["민수", "지원"],
    "상태": "답변 완료",
    "보냄": True,
    "점수": {"type": "number", "number": 0},
    "기간": {"type": "date", "date": {"start": "2026-12-01", "end": "2026-12-03"}},
    "분야": {"type": "array", "array": [{"type": "select", "select": "MES"}]},
    "관련 회사": ["33333333-3333-3333-3333-333333333333"],
    "메모": "",
    "마감": None,
}


def row(content: str = "", **metadata: Any) -> SourceItemIn:
    return SourceItemIn(
        space="demo",
        source="notion",
        kind=Kind.PAGE,
        external_id="p1",
        url="https://notion.test/p1",
        created_at=NOW,
        updated_at=NOW,
        title="별솔",
        content=content,
        metadata=metadata,
    )


def stored(item: SourceItemIn) -> SourceItem:
    return SourceItem(**item.model_dump(), id=1, version=1, deleted=False)


def test_properties_read_like_text_without_ids_or_blanks() -> None:
    assert property_texts(stored(row(properties=PROPERTIES))) == {
        "담당자": "민수, 지원",
        "상태": "답변 완료",
        "보냄": "예",
        "점수": "0",
        "기간": "2026-12-01 ~ 2026-12-03",
        "분야": "MES",
    }


def test_body_is_unchanged_without_properties() -> None:
    assert item_body(stored(row("본문"))) == "본문"
    assert item_body(stored(row("본문", properties={"상태": "완료"}))) == "- 상태: 완료\n\n본문"


async def test_row_is_found_and_answered_by_property(db: Any) -> None:
    item, _ = await upsert_item(db, row(properties=PROPERTIES))
    await db.commit()
    llm = FakeLLM([], dim=DIM)
    indexer = Indexer(db.engine, llm)
    await indexer.index_item(item)

    hits = await Searcher(db.engine, llm).search("demo", "담당자 민수", limit=5)
    assert "담당자: 민수" in hits[0].snippet
    assert "상태: 답변 완료" in _prompt_item(item)["content"]

    before = (await db.execute(select(chunks.c.text))).scalars().all()
    await db.rollback()
    await indexer.reindex({}, DIM)
    assert (await db.execute(select(chunks.c.text))).scalars().all() == before
