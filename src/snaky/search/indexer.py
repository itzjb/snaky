from __future__ import annotations

from typing import Protocol

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.core.llm import LLM
from snaky.core.tables import chunks, items
from snaky.core.types import SourceItem
from snaky.search.chunking import chunk_text


class WikiPages(Protocol):
    """색인에 필요한 위키 저장소의 최소 인터페이스."""

    def list_pages(self) -> list[str]: ...

    def read(self, path: str) -> str | None: ...


class Indexer:
    """원본 항목과 위키 페이지를 청크·임베딩으로 색인한다."""

    def __init__(self, engine: AsyncEngine, llm: LLM) -> None:
        self._engine = engine
        self._llm = llm

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        return await self._llm.embed(texts)

    @staticmethod
    def _rows(
        space: str,
        owner_type: str,
        owner_ref: str,
        texts: list[str],
        embeddings: list[list[float]],
    ) -> list[dict[str, object]]:
        return [
            {
                "space": space,
                "owner_type": owner_type,
                "owner_ref": owner_ref,
                "ord": order,
                "text": text,
                "embedding": embedding,
            }
            for order, (text, embedding) in enumerate(zip(texts, embeddings, strict=True))
        ]

    async def index_item(self, item: SourceItem) -> None:
        """원본 항목의 청크를 같은 항목 모든 버전 기준으로 교체한다."""
        text = f"{item.title}\n\n{item.content}" if item.title else item.content
        texts = chunk_text(text)
        embeddings = await self._embed(texts)
        owner_ref = f"s{item.id}"

        async with self._engine.begin() as conn:
            versions = (
                await conn.execute(
                    select(items.c.id).where(
                        items.c.space == item.space,
                        items.c.source == item.source,
                        items.c.external_id == item.external_id,
                    )
                )
            ).scalars()
            version_refs = [f"s{version}" for version in versions]
            if version_refs:
                await conn.execute(
                    delete(chunks).where(
                        chunks.c.space == item.space,
                        chunks.c.owner_type == "item",
                        chunks.c.owner_ref.in_(version_refs),
                    )
                )
            rows = self._rows(item.space, "item", owner_ref, texts, embeddings)
            if rows:
                await conn.execute(insert(chunks), rows)

    async def index_page(self, space: str, path: str, text: str) -> None:
        """페이지 원문을 통째로 다시 색인한다."""
        texts = chunk_text(text)
        embeddings = await self._embed(texts)

        async with self._engine.begin() as conn:
            await conn.execute(
                delete(chunks).where(
                    chunks.c.space == space,
                    chunks.c.owner_type == "page",
                    chunks.c.owner_ref == path,
                )
            )
            rows = self._rows(space, "page", path, texts, embeddings)
            if rows:
                await conn.execute(insert(chunks), rows)

    async def delete_page(self, space: str, path: str) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(chunks).where(
                    chunks.c.space == space,
                    chunks.c.owner_type == "page",
                    chunks.c.owner_ref == path,
                )
            )

    async def reindex_wiki(self, space: str, repo: WikiPages) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                delete(chunks).where(
                    chunks.c.space == space,
                    chunks.c.owner_type == "page",
                )
            )
        for path in repo.list_pages():
            text = repo.read(path)
            if text is not None:
                await self.index_page(space, path, text)
