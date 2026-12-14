from __future__ import annotations

from datetime import UTC, datetime

from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM
from snaky.core.types import Kind, SourceItem, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher, SearchHit
from snaky.serve.answer import AnswerResult, answer_question, format_reply
from snaky.wiki.repo import WikiRepo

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
        "content": "DB는 Postgres로 쓴다",
        "metadata": {"channel_name": "backend"},
    }
    values.update(overrides)
    return SourceItemIn.model_validate(values)


async def test_citation_outside_context_becomes_unknown(db, tmp_path):
    item, _ = await upsert_item(db, make_item())
    await db.commit()
    llm = FakeLLM(
        replies=lambda system, user: (
            '{"answer": "지어낸 답", "citations": ['
            f"{item.id + 1000}"
            '], "confident": true}'
        ),
        dim=DIM,
    )
    await Indexer(db.engine, llm).index_item(item)

    result = await answer_question(
        db.engine,
        llm,
        Searcher(db.engine, llm),
        WikiRepo(tmp_path / "demo"),
        "demo",
        "DB 뭐 써?",
    )

    assert result.known is False
    assert result.text == ""
    assert result.citations == []
    assert len(result.nearest) <= 2


async def test_unknown_reply_lists_nearest_two():
    nearest = [
        SearchHit(
            kind="page",
            ref="decisions/main-db",
            title="메인 DB 결정",
            snippet="",
            date=datetime(2026, 12, 3).date(),
            url=None,
            score=0.02,
        ),
        SearchHit(
            kind="item",
            ref="s3301",
            title="Discord #backend",
            snippet="",
            date=datetime(2026, 12, 3).date(),
            url="https://discord.com/channels/1/2/3",
            score=0.01,
        ),
        SearchHit(
            kind="page",
            ref="topics/other",
            title="다른 페이지",
            snippet="",
            date=None,
            url=None,
            score=0.005,
        ),
    ]
    result = AnswerResult(
        known=False,
        text="",
        citations=[],
        nearest=nearest[:2],
        timings={"search": 0.0, "llm": 0.0, "other": 0.0},
    )

    reply = format_reply(result)

    assert reply == (
        "이 질문에 대한 근거를 찾지 못했어요. 가장 가까운 자료:\n"
        "[1] decisions/main-db · [2] Discord #backend 12/03"
    )


async def test_reply_fits_discord_limit():
    item = SourceItem(
        id=1,
        version=1,
        deleted=False,
        space="demo",
        source="discord",
        kind=Kind.MESSAGE,
        external_id="m1",
        url="https://discord.com/channels/1/2/m1",
        author="alice",
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
        updated_at=datetime(2026, 12, 10, tzinfo=UTC),
        content="원본",
        metadata={"channel_name": "backend"},
    )
    result = AnswerResult(
        known=True,
        text="가" * 5000,
        citations=[item],
        nearest=[],
        timings={"search": 0.0, "llm": 0.0, "other": 0.0},
    )

    reply = format_reply(result)

    citation_line = "[1] Discord #backend 12/10 <https://discord.com/channels/1/2/m1>"
    assert len(reply) <= 2000
    assert citation_line in reply
    assert "…" in reply
    assert reply.endswith(f"\n\n{citation_line}")


async def test_timings_recorded(db, tmp_path):
    item, _ = await upsert_item(db, make_item())
    await db.commit()
    llm = FakeLLM(
        replies=lambda system, user: (
            f'{{"answer": "Postgres를 쓴다.", "citations": [{item.id}], "confident": true}}'
        ),
        dim=DIM,
    )
    await Indexer(db.engine, llm).index_item(item)

    result = await answer_question(
        db.engine,
        llm,
        Searcher(db.engine, llm),
        WikiRepo(tmp_path / "demo"),
        "demo",
        "DB 뭐 써?",
    )

    assert result.known is True
    assert result.text == "Postgres를 쓴다."
    assert [citation.id for citation in result.citations] == [item.id]
    assert set(result.timings) == {"search", "llm", "other"}
    assert all(value >= 0.0 for value in result.timings.values())
    system, user = llm.calls[-1]
    assert "JSON" in system
    assert "DB 뭐 써?" in user
    assert str(item.id) in user
