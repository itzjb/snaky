"""근거 검사 기반 답변 생성과 Discord 답변 형식."""

from __future__ import annotations

import time
from typing import Any

import yaml
from jinja2 import Environment, PackageLoader
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.core.items import get_items
from snaky.core.llm import LLM
from snaky.core.properties import item_body
from snaky.core.types import SourceItem
from snaky.i18n import prompt_name, tw
from snaky.search.searcher import Searcher, SearchHit
from snaky.wiki.footnotes import source_label
from snaky.wiki.page import footnote_refs, parse_page
from snaky.wiki.repo import WikiRepo

SEARCH_LIMIT = 8
TOP_PAGE_COUNT = 3
NEAREST_COUNT = 2
_USER_MARKER = "<!-- user -->"

_ENV: Environment | None = None


class LLMAnswer(BaseModel):
    answer: str
    citations: list[int]
    confident: bool


class AnswerResult(BaseModel):
    known: bool
    text: str
    citations: list[SourceItem]
    nearest: list[SearchHit]
    timings: dict[str, float]


def _environment() -> Environment:
    global _ENV
    if _ENV is None:
        _ENV = Environment(
            loader=PackageLoader("snaky.serve", "prompts"),
            autoescape=False,
            keep_trailing_newline=True,
        )
    return _ENV


def _render_prompts(
    question: str,
    pages: list[dict[str, str]],
    items: list[dict[str, Any]],
    allowed_ids: list[int],
) -> tuple[str, str]:
    rendered = (
        _environment()
        .get_template(prompt_name("answer.j2"))
        .render(
            question=question,
            pages=pages,
            items=items,
            allowed_ids=allowed_ids,
        )
    )
    system, _, user = rendered.partition(_USER_MARKER)
    return system.strip(), user.strip()


def _prompt_item(item: SourceItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "label": source_label(item),
        "date": item.created_at.date().isoformat(),
        "author": item.author or "",
        "title": item.title or "",
        "content": item_body(item),
        "url": item.url,
    }


def _timings(started: float, search: float, llm: float) -> dict[str, float]:
    total = time.perf_counter() - started
    return {
        "search": search,
        "llm": llm,
        "other": max(0.0, total - search - llm),
    }


async def answer_question(
    engine: AsyncEngine,
    llm: LLM,
    searcher: Searcher,
    repo: WikiRepo,
    space: str,
    question: str,
) -> AnswerResult:
    """검색 결과로 답변을 만들고 인용이 입력 자료 안에 있는지 검사한다."""
    started = time.perf_counter()
    search_started = time.perf_counter()
    hits = await searcher.search(space, question, scope="all", limit=SEARCH_LIMIT)
    search_seconds = time.perf_counter() - search_started

    pages: list[dict[str, str]] = []
    allowed_ids: set[int] = set()
    page_hits = [hit for hit in hits if hit.kind == "page"][:TOP_PAGE_COUNT]
    for hit in page_hits:
        text = repo.read(hit.ref)
        if text is None:
            continue
        try:
            page = parse_page(hit.ref, text)
        except (ValueError, TypeError, yaml.YAMLError):
            continue
        allowed_ids |= footnote_refs(page.body)
        pages.append({"path": page.path, "title": page.meta.title, "body": page.body})

    item_ids = list(
        dict.fromkeys(
            int(hit.ref.removeprefix("s")) for hit in hits if hit.kind == "item"
        )
    )
    by_id: dict[int, SourceItem] = {}
    if item_ids:
        async with engine.connect() as conn:
            fetched = await get_items(conn, item_ids)
        by_id = {item.id: item for item in fetched}
    prompt_items = [by_id[item_id] for item_id in item_ids if item_id in by_id]
    allowed_ids |= {item.id for item in prompt_items}

    system, user = _render_prompts(
        question=question,
        pages=pages,
        items=[_prompt_item(item) for item in prompt_items],
        allowed_ids=sorted(allowed_ids),
    )
    llm_started = time.perf_counter()
    parsed = await llm.chat_json(system, user, LLMAnswer)
    llm_seconds = time.perf_counter() - llm_started

    cited_ids = list(dict.fromkeys(parsed.citations))
    known = (
        parsed.confident
        and bool(cited_ids)
        and all(cited_id in allowed_ids for cited_id in cited_ids)
    )
    if not known:
        return AnswerResult(
            known=False,
            text="",
            citations=[],
            nearest=hits[:NEAREST_COUNT],
            timings=_timings(started, search_seconds, llm_seconds),
        )

    missing = [cited_id for cited_id in cited_ids if cited_id not in by_id]
    if missing:
        async with engine.connect() as conn:
            extra = await get_items(conn, missing)
        for item in extra:
            by_id[item.id] = item

    return AnswerResult(
        known=True,
        text=parsed.answer,
        citations=[by_id[cited_id] for cited_id in cited_ids if cited_id in by_id],
        nearest=[],
        timings=_timings(started, search_seconds, llm_seconds),
    )


def _citation_line(index: int, item: SourceItem) -> str:
    day = item.created_at.strftime("%m/%d")
    return f"[{index}] {source_label(item)} {day} <{item.url}>"


def _nearest_label(hit: SearchHit) -> str:
    if hit.kind == "page":
        return hit.ref
    if hit.date is not None:
        return f"{hit.title} {hit.date:%m/%d}"
    return hit.title


def format_reply(result: AnswerResult, limit: int = 2000) -> str:
    """AnswerResult 를 Discord 메시지 한 건 형식으로 바꾼다."""
    if not result.known:
        lines = [
            tw(
                "이 질문에 대한 근거를 찾지 못했어요. 가장 가까운 자료:",
                "I found no evidence for this question. Closest records:",
            )
        ]
        if result.nearest:
            entries = [
                f"[{index}] {_nearest_label(hit)}"
                for index, hit in enumerate(result.nearest[:NEAREST_COUNT], 1)
            ]
            lines.append(" · ".join(entries))
        return "\n".join(lines)

    citation_lines = [
        _citation_line(index, item) for index, item in enumerate(result.citations, 1)
    ]
    footer = "\n\n" + "\n".join(citation_lines) if citation_lines else ""
    reply = result.text + footer
    if len(reply) <= limit:
        return reply

    budget = limit - len(footer) - 1
    if budget <= 0:
        return "…" + footer
    body = result.text[:budget].rstrip()
    return f"{body}…{footer}"


__all__: list[str] = [
    "AnswerResult",
    "LLMAnswer",
    "answer_question",
    "format_reply",
]
