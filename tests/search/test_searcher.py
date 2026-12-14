from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select

from snaky.core.items import mark_deleted, upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, chunks
from snaky.core.types import Kind, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher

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
        "title": None,
        "content": "hello",
    }
    values.update(overrides)
    return SourceItemIn.model_validate(values)


def make_llm() -> FakeLLM:
    return FakeLLM(replies=lambda system, user: "{}", dim=DIM)


async def stored_item(db, **overrides: object):
    item, _ = await upsert_item(db, make_item(**overrides))
    await db.commit()
    return item


async def test_short_korean_query_hits(db):
    item = await stored_item(db, external_id="pg", content="DB는 Postgres로")
    llm = make_llm()
    await Indexer(db.engine, llm).index_item(item)

    hits = await Searcher(db.engine, llm).search("demo", "DB")

    assert len(hits) >= 1
    assert hits[0].kind == "item"
    assert hits[0].ref == f"s{item.id}"


async def test_page_weighted_over_item_on_tie(db):
    item = await stored_item(db, external_id="tie-item", content="tie content")
    llm = make_llm()
    indexer = Indexer(db.engine, llm)
    await indexer.index_item(item)
    await indexer.index_page("demo", "topics/tie", "tie content")

    hits = await Searcher(db.engine, llm).search("demo", "tie content")

    assert [hit.kind for hit in hits] == ["page", "item"]
    assert hits[0].ref == "topics/tie"


async def test_scope_wiki_returns_only_pages(db):
    item = await stored_item(db, external_id="scope-item", content="shared source text")
    llm = make_llm()
    indexer = Indexer(db.engine, llm)
    await indexer.index_item(item)
    await indexer.index_page("demo", "topics/shared", "shared page text")

    hits = await Searcher(db.engine, llm).search("demo", "shared", scope="wiki")

    assert len(hits) == 1
    assert hits[0].kind == "page"
    assert hits[0].ref == "topics/shared"


async def test_reindex_item_replaces_old_chunks(db):
    first = await stored_item(db, external_id="m1", content="old alpha")
    llm = make_llm()
    indexer = Indexer(db.engine, llm)
    await indexer.index_item(first)
    second = await stored_item(db, external_id="m1", content="new beta")
    assert second.version == 2

    await indexer.index_item(second)

    rows = (
        await db.execute(
            select(chunks.c.owner_ref, chunks.c.text).where(chunks.c.owner_type == "item")
        )
    ).all()
    assert rows
    assert {row.owner_ref for row in rows} == {f"s{second.id}"}
    assert {row.text for row in rows} == {"new beta"}


async def test_page_hit_reads_frontmatter(db):
    page = (
        "---\n"
        "title: 세션 기반 인증\n"
        "type: topic\n"
        "updated: 2026-12-10\n"
        "sources: [s1]\n"
        "---\n\n"
        "# 세션 기반 인증\n\n"
        "로그인은 서버 세션을 쓴다.\n"
    )
    llm = make_llm()
    await Indexer(db.engine, llm).index_page("demo", "topics/auth", page)

    hits = await Searcher(db.engine, llm).search("demo", "세션")

    assert len(hits) == 1
    assert hits[0].title == "세션 기반 인증"
    assert hits[0].date is not None
    assert hits[0].date.isoformat() == "2026-12-10"
    assert hits[0].url is None


async def test_deleted_item_title_is_marked(db):
    item = await stored_item(db, external_id="gone", title="사라진 글", content="삭제될 내용")
    llm = make_llm()
    await Indexer(db.engine, llm).index_item(item)
    await mark_deleted(db, "demo", "discord", "gone")
    await db.commit()

    hits = await Searcher(db.engine, llm).search("demo", "삭제될")

    assert len(hits) == 1
    assert hits[0].kind == "item"
    assert hits[0].title == "사라진 글 (삭제됨)"
