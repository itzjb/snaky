from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Protocol

from openai import APIStatusError
from sqlalchemy import delete, insert, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from snaky.core.items import get_items
from snaky.core.llm import EMBED_ERRORS, LLM, LLMOutputError
from snaky.core.properties import item_body
from snaky.core.tables import chunks, items
from snaky.core.types import Kind, SourceItem
from snaky.i18n import tr
from snaky.search.chunking import CHUNK_CHARS, chunk_text
from snaky.search.searcher import page_metadata

logger = logging.getLogger(__name__)

FILL_BATCH = 32
PROBE_TEXT = "snaky"
READ_BATCH = 500
TITLE_CHARS = 200
# pgvector의 hnsw 색인이 받는 가장 긴 벡터
MAX_DIM = 2000
VECTOR_INDEX = "ix_chunks_embedding_hnsw"


def _refused(exc: Exception) -> bool:
    """서버가 글을 받았지만 벡터를 내지 못했는지. 끊김·한도 초과는 아니다."""
    if isinstance(exc, APIStatusError):
        return exc.status_code in (400, 413, 500)
    return isinstance(exc, LLMOutputError)


def _reason(exc: Exception) -> str:
    return " ".join(str(exc).split())[:200] or type(exc).__name__


async def stored_dim(conn: AsyncConnection) -> int:
    """DB의 벡터 열이 받는 길이."""
    return int(
        await conn.scalar(
            text(
                "SELECT atttypmod FROM pg_attribute"
                " WHERE attrelid = 'chunks'::regclass AND attname = 'embedding'"
            )
        )
        or 0
    )


def _titled(title: str, body: str) -> list[str]:
    """조각마다 제목을 붙인다. 없으면 뒤쪽 조각은 어느 회사·주제 얘기인지 알 수 없다."""
    title = title.strip()[:TITLE_CHARS]
    if not title:
        return chunk_text(body)
    parts = chunk_text(body, CHUNK_CHARS - len(title) - 2)
    return [f"{title}\n\n{part}" for part in parts] or [title]


def _item_texts(item: SourceItem) -> list[str]:
    return _titled(item.title or "", item_body(item))


def _page_texts(path: str, text: str) -> list[str]:
    # 첫 조각은 제목이 든 머리말로 시작하고, 검색이 거기서 제목과 날짜를 읽는다
    title, _updated = page_metadata(text, path)
    first, *rest = _titled(title, text) or [""]
    head = first.removeprefix(f"{title.strip()[:TITLE_CHARS]}\n\n")
    return [head, *rest] if text.strip() else []


class WikiPages(Protocol):
    """색인에 필요한 위키 저장소의 최소 인터페이스."""

    def list_pages(self) -> list[str]: ...

    def read(self, path: str) -> str | None: ...


class Indexer:
    """원본 항목과 위키 페이지를 청크·임베딩으로 색인한다."""

    def __init__(self, engine: AsyncEngine, llm: LLM) -> None:
        self._engine = engine
        self._llm = llm
        # 서버가 거절한 청크. 다시 켜면 비워지므로 Ollama를 고친 뒤 한 번 더 시도한다
        self._skipped: set[int] = set()

    async def _split_embed(self, texts: list[str]) -> list[list[float] | Exception]:
        """한 청크 때문에 나머지까지 실패하지 않게, 거절당하면 반씩 나눠 보낸다."""
        try:
            return list(await self._llm.embed(texts))
        except EMBED_ERRORS as exc:
            if not _refused(exc):
                raise
            if len(texts) == 1:
                return [exc]
        middle = len(texts) // 2
        return [
            *await self._split_embed(texts[:middle]),
            *await self._split_embed(texts[middle:]),
        ]

    async def _try_embed(self, texts: list[str]) -> list[list[float] | Exception]:
        """청크마다 벡터나 거절 이유를 준다. 서버 자체가 고장이면 예외를 낸다."""
        if not texts:
            return []
        results = await self._split_embed(texts)
        if all(isinstance(result, Exception) for result in results):
            # 글이 문제인지 서버가 문제인지 평범한 글로 가린다
            await self._llm.embed([PROBE_TEXT])
        return results

    async def _embed(self, texts: list[str]) -> list[list[float] | None]:
        """실패한 자리는 None으로 둔다. `fill_missing`이 나중에 채우고 로그를 남긴다."""
        try:
            results = await self._try_embed(texts)
        except EMBED_ERRORS:
            return [None] * len(texts)
        return [None if isinstance(result, Exception) else result for result in results]

    @staticmethod
    def _rows(
        space: str,
        owner_type: str,
        owner_ref: str,
        texts: list[str],
        embeddings: list[list[float] | None],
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
        texts = _item_texts(item)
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
        texts = _page_texts(path, text)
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

    async def reindex(
        self,
        wikis: Mapping[str, WikiPages],
        dim: int,
        report: Callable[[int, int], None] = lambda done, total: None,
    ) -> tuple[int, int]:
        """색인을 모두 새로 만들고 (전체 청크 수, 임베딩하지 못한 수)를 준다.

        중간에 멈춰도 낱말 검색은 되고, 남은 임베딩은 서버가 이어서 채운다.
        """
        if dim > MAX_DIM:
            raise ValueError(
                tr(
                    f"벡터 길이 {dim}은 쓸 수 없습니다. {MAX_DIM} 이하인 임베딩 모델을 고르세요.",
                    f"Vectors of length {dim} are not supported. Choose an embedding model with {MAX_DIM} or fewer.",
                )
            )
        # 지우기 전에 서버와 벡터 길이를 확인한다
        await self._llm.embed([PROBE_TEXT])
        total = await self._rechunk(wikis, dim)
        self._skipped.clear()
        done = 0
        report(done, total)
        while handled := await self.fill_missing():
            done += handled
            report(done, total)
        return total, len(self._skipped)

    async def _rechunk(self, wikis: Mapping[str, WikiPages], dim: int) -> int:
        """한 트랜잭션에서 청크를 새로 나눠 넣는다. 실패하면 이전 색인이 그대로 남는다."""
        total = 0
        async with self._engine.begin() as conn:
            await conn.execute(text("TRUNCATE chunks"))
            if await stored_dim(conn) != dim:
                await conn.execute(text(f"DROP INDEX IF EXISTS {VECTOR_INDEX}"))
                await conn.execute(
                    text(f"ALTER TABLE chunks ALTER COLUMN embedding TYPE vector({int(dim)})")
                )
                await conn.execute(
                    text(
                        f"CREATE INDEX {VECTOR_INDEX} ON chunks"
                        " USING hnsw (embedding vector_cosine_ops)"
                    )
                )
            versions = await conn.execute(
                select(items.c.space, items.c.source, items.c.external_id, items.c.id)
                # Discord 메시지는 흐름이 없어 정리본만 색인한다
                .where(or_(items.c.source != "discord", items.c.kind != Kind.MESSAGE.value))
                .order_by(items.c.version)
            )
            # 같은 항목은 뒤에 오는 새 버전이 덮어쓴다
            ids = sorted({tuple(key): item_id for *key, item_id in versions}.values())
            for start in range(0, len(ids), READ_BATCH):
                rows: list[dict[str, object]] = []
                for item in await get_items(conn, ids[start : start + READ_BATCH]):
                    texts = _item_texts(item)
                    rows += self._rows(
                        item.space, "item", f"s{item.id}", texts, [None] * len(texts)
                    )
                if rows:
                    await conn.execute(insert(chunks), rows)
                total += len(rows)
            for space, repo in wikis.items():
                rows = []
                for path in repo.list_pages():
                    texts = _page_texts(path, repo.read(path) or "")
                    rows += self._rows(space, "page", path, texts, [None] * len(texts))
                if rows:
                    await conn.execute(insert(chunks), rows)
                total += len(rows)
        return total

    async def fill_missing(self) -> int:
        """임베딩이 빈 청크를 한 묶음 채우고 처리한 수를 준다. 남은 게 없으면 0."""
        async with self._engine.connect() as conn:
            result = await conn.execute(
                select(
                    chunks.c.id,
                    chunks.c.owner_type,
                    chunks.c.owner_ref,
                    chunks.c.ord,
                    chunks.c.text,
                )
                .where(chunks.c.embedding.is_(None), chunks.c.id.not_in(self._skipped))
                .order_by(chunks.c.id)
                .limit(FILL_BATCH)
            )
            rows = result.mappings().all()
        if not rows:
            return 0

        results = await self._try_embed([row["text"] for row in rows])
        async with self._engine.begin() as conn:
            for row, vector in zip(rows, results, strict=True):
                if not isinstance(vector, Exception):
                    await conn.execute(
                        update(chunks).where(chunks.c.id == row["id"]).values(embedding=vector)
                    )
                    continue
                self._skipped.add(row["id"])
                owner = tr(f"위키 페이지 {row['owner_ref']}", f"Wiki page {row['owner_ref']}")
                if row["owner_type"] == "item":
                    source = await conn.scalar(
                        select(items.c.source).where(items.c.id == int(row["owner_ref"][1:]))
                    )
                    owner = tr(
                        f"{source} 원본 {row['owner_ref']}",
                        f"{source} source {row['owner_ref']}",
                    )
                # 회의 내용이 로그로 새지 않게 본문은 찍지 않는다
                logger.warning(
                    tr(
                        "%s의 %d번째 부분(%d자)은 임베딩하지 못해 낱말 검색에만 나옵니다: %s",
                        "%s, part %d (%d characters): could not embed it, so it only shows up in keyword search: %s",
                    ),
                    owner,
                    row["ord"] + 1,
                    len(row["text"]),
                    _reason(vector),
                )
        return len(rows)


async def index_loop(indexer: Indexer, stop: asyncio.Event, every: float = 60.0) -> None:
    """stop이 설정될 때까지 미뤄 둔 색인을 채운다."""
    delayed = False
    while not stop.is_set():
        try:
            if await indexer.fill_missing():
                continue
            if delayed:
                logger.info(
                    tr(
                        "미뤄 둔 검색 색인을 마쳤습니다",
                        "Finished the delayed search index",
                    ),
                    extra={"mark": "✓"},
                )
            delayed = False
        except EMBED_ERRORS as exc:
            if not delayed:
                logger.warning(
                    tr(
                        "임베딩 서버에 문제가 있어 검색 색인을 미룹니다: %s",
                        "The embedding server has a problem, so indexing is delayed: %s",
                    ),
                    _reason(exc),
                )
            delayed = True
        except Exception:
            logger.exception(
                tr(
                    "검색 색인을 채우다 오류가 났습니다",
                    "Something went wrong while filling the search index",
                )
            )
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except TimeoutError:
            pass
