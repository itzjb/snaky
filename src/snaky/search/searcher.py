from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from datetime import date
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from snaky.core.llm import EMBED_ERRORS, LLM
from snaky.core.tables import chunks, items
from snaky.i18n import tr, tw

logger = logging.getLogger(__name__)

Scope = Literal["wiki", "sources", "all"]
OwnerKey = tuple[str, str]

RRF_K = 60
PAGE_WEIGHT = 1.5
LIST_LIMIT = 50
SNIPPET_CHARS = 200

_TITLE_RE = re.compile(r"^title:\s*(.+?)\s*$", re.MULTILINE)
_UPDATED_RE = re.compile(r"^updated:\s*(\d{4}-\d{2}-\d{2})\s*$", re.MULTILINE)


class SearchHit(BaseModel):
    kind: Literal["page", "item"]
    ref: str
    title: str
    snippet: str
    date: date | None
    url: str | None
    score: float


def _owner_types(scope: Scope) -> tuple[str, ...]:
    if scope == "wiki":
        return ("page",)
    if scope == "sources":
        return ("item",)
    return ("page", "item")


def _like_pattern(token: str) -> str:
    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _snippet(text: str, query: str, title: str, width: int = SNIPPET_CHARS) -> str:
    # 조각 앞에 붙인 제목은 따로 보여 주므로, 본문에서 질문과 맞는 곳을 찾는다
    text = text.removeprefix(title[:200].strip()).lstrip() or text
    lowered = text.lower()
    positions = [lowered.find(token.lower()) for token in query.split()]
    found = [position for position in positions if position >= 0]
    if not found:
        return text[:width]
    position = min(found)
    start = max(0, position - width // 2)
    return text[start : start + width]


def _first_line(content: str, limit: int = 60) -> str:
    lines = content.splitlines()
    return lines[0][:limit] if lines else ""


def _frontmatter(text: str) -> str:
    if not text.startswith("---"):
        return ""
    end = text.find("\n---", 3)
    return text[3:end] if end != -1 else ""


def page_metadata(text: str, path: str) -> tuple[str, date | None]:
    frontmatter = _frontmatter(text)
    title_match = _TITLE_RE.search(frontmatter)
    title = title_match.group(1).strip().strip("\"'") if title_match else path
    updated_match = _UPDATED_RE.search(frontmatter)
    updated: date | None = None
    if updated_match is not None:
        try:
            updated = date.fromisoformat(updated_match.group(1))
        except ValueError:
            updated = None
    return title or path, updated


class Searcher:
    """trigram 키워드 검색과 벡터 의미 검색을 RRF로 합친다."""

    def __init__(self, engine: AsyncEngine, llm: LLM) -> None:
        self._engine = engine
        self._llm = llm

    async def _keyword_rows(
        self,
        conn: AsyncConnection,
        space: str,
        query: str,
        owner_types: tuple[str, ...],
    ) -> list[RowMapping]:
        base = select(
            chunks.c.id,
            chunks.c.owner_type,
            chunks.c.owner_ref,
            chunks.c.text,
        ).where(
            chunks.c.space == space,
            chunks.c.owner_type.in_(owner_types),
        )
        similarity = func.word_similarity(query, chunks.c.text)
        result = await conn.execute(
            base.where(similarity > 0).order_by(similarity.desc(), chunks.c.id).limit(LIST_LIMIT)
        )
        rows = list(result.mappings())

        short_tokens = [token for token in query.split() if len(token) < 3]
        if short_tokens:
            conditions = [
                chunks.c.text.ilike(_like_pattern(token), escape="\\") for token in short_tokens
            ]
            extra = await conn.execute(base.where(or_(*conditions)).order_by(chunks.c.id))
            seen = {row["id"] for row in rows}
            rows.extend(row for row in extra.mappings() if row["id"] not in seen)
        return rows

    async def _semantic_rows(
        self,
        conn: AsyncConnection,
        space: str,
        query: str,
        owner_types: tuple[str, ...],
    ) -> list[RowMapping]:
        try:
            vectors = await self._llm.embed([query])
        except EMBED_ERRORS as exc:
            logger.warning(
                tr(
                    "질문을 임베딩하지 못해 낱말로만 찾습니다: %s",
                    "Could not embed the question, searching by keyword only: %s",
                ),
                str(exc)[:200],
            )
            return []
        distance = chunks.c.embedding.cosine_distance(vectors[0])
        result = await conn.execute(
            select(
                chunks.c.id,
                chunks.c.owner_type,
                chunks.c.owner_ref,
                chunks.c.text,
            )
            .where(
                chunks.c.space == space,
                chunks.c.owner_type.in_(owner_types),
                chunks.c.embedding.is_not(None),
            )
            .order_by(distance)
            .limit(LIST_LIMIT)
        )
        return list(result.mappings())

    @staticmethod
    def _rank(
        rows: Sequence[RowMapping],
    ) -> tuple[dict[OwnerKey, float], dict[OwnerKey, str]]:
        scores: dict[OwnerKey, float] = {}
        texts: dict[OwnerKey, str] = {}
        seen: set[OwnerKey] = set()
        for rank, row in enumerate(rows, 1):
            key = (row["owner_type"], row["owner_ref"])
            if key in seen:
                continue
            seen.add(key)
            weight = PAGE_WEIGHT if key[0] == "page" else 1.0
            scores[key] = weight / (RRF_K + rank)
            texts[key] = row["text"]
        return scores, texts

    async def _item_hits(
        self,
        conn: AsyncConnection,
        keys: Sequence[OwnerKey],
        snippets: dict[OwnerKey, str],
        query: str,
        scores: dict[OwnerKey, float],
    ) -> dict[OwnerKey, SearchHit]:
        refs = [ref for kind, ref in keys if kind == "item"]
        if not refs:
            return {}
        ids = [int(ref[1:]) for ref in refs]
        rows = await conn.execute(select(items).where(items.c.id.in_(ids)))
        found = {f"s{row['id']}": row for row in rows.mappings()}

        hits: dict[OwnerKey, SearchHit] = {}
        for ref in refs:
            row = found.get(ref)
            if row is None:
                continue
            title = row["title"] or _first_line(row["content"])
            if row["deleted"]:
                title = tw(f"{title} (삭제됨)", f"{title} (deleted)")
            hits[("item", ref)] = SearchHit(
                kind="item",
                ref=ref,
                title=title,
                snippet=_snippet(snippets.get(("item", ref), ""), query, row["title"] or ""),
                date=row["created_at"].date(),
                url=row["url"],
                score=scores[("item", ref)],
            )
        return hits

    async def _page_hits(
        self,
        conn: AsyncConnection,
        space: str,
        keys: Sequence[OwnerKey],
        snippets: dict[OwnerKey, str],
        query: str,
        scores: dict[OwnerKey, float],
    ) -> dict[OwnerKey, SearchHit]:
        refs = [ref for kind, ref in keys if kind == "page"]
        if not refs:
            return {}
        rows = await conn.execute(
            select(chunks.c.owner_ref, chunks.c.text).where(
                chunks.c.space == space,
                chunks.c.owner_type == "page",
                chunks.c.owner_ref.in_(refs),
                chunks.c.ord == 0,
            )
        )
        heads = {row["owner_ref"]: row["text"] for row in rows.mappings()}

        hits: dict[OwnerKey, SearchHit] = {}
        for ref in refs:
            title, updated = page_metadata(heads.get(ref, ""), ref)
            hits[("page", ref)] = SearchHit(
                kind="page",
                ref=ref,
                title=title,
                snippet=_snippet(snippets.get(("page", ref), ""), query, title),
                date=updated,
                url=None,
                score=scores[("page", ref)],
            )
        return hits

    async def search(
        self,
        space: str,
        query: str,
        scope: Scope = "all",
        limit: int = 10,
    ) -> list[SearchHit]:
        owner_types = _owner_types(scope)
        async with self._engine.connect() as conn:
            keyword_rows = await self._keyword_rows(conn, space, query, owner_types)
            semantic_rows = await self._semantic_rows(conn, space, query, owner_types)

            scores: dict[OwnerKey, float] = {}
            snippets: dict[OwnerKey, str] = {}
            for rows in (keyword_rows, semantic_rows):
                list_scores, list_texts = self._rank(rows)
                for key, value in list_scores.items():
                    scores[key] = scores.get(key, 0.0) + value
                for key, text in list_texts.items():
                    snippets.setdefault(key, text)

            ranked = sorted(
                scores.items(),
                key=lambda item: (-item[1], item[0][0], item[0][1]),
            )[:limit]
            keys = [key for key, _ in ranked]

            hits: dict[OwnerKey, SearchHit] = {}
            hits.update(await self._item_hits(conn, keys, snippets, query, scores))
            hits.update(await self._page_hits(conn, space, keys, snippets, query, scores))

        return [hits[key] for key in keys if key in hits]


__all__: list[str] = ["SearchHit", "Searcher"]
