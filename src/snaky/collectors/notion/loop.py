"""Notion 페이지 폴링 수집 루프와 버전 차이 저장.

커서는 space마다 `last_edited` scope 하나를 쓴다. 커서가 없으면 `backfill`,
있으면 `live` 줄로 처리한다. 페이지 저장·에피소드 연결은 커밋한 뒤, 바뀐
항목만 색인하고 마지막에 커서를 갱신한다.
"""

from __future__ import annotations

import asyncio
import difflib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from notion_client import AsyncClient
from notion_client.errors import APIResponseError
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.collectors.notion.blocks import blocks_to_markdown
from snaky.collectors.notion.convert import SOURCE, page_to_item
from snaky.config import NotionSpace, Settings
from snaky.core.db import make_engine
from snaky.core.items import latest, upsert_item
from snaky.core.llm import LLMClient
from snaky.core.tables import cursors
from snaky.core.types import Lane, SourceItem, SourceItemIn
from snaky.i18n import tr
from snaky.progress import status
from snaky.search.indexer import Indexer
from snaky.wiki.episodes import touch_episode

POLL_SECONDS = 600
CURSOR_SCOPE = "last_edited"
DIFF_LIMIT = 4000
STATUS = "Notion"
# 이보다 많으면 세는 데만 오래 걸리므로 예상치를 포기한다
ESTIMATE_LIMIT = 2000

log = logging.getLogger(__name__)


class SyncStats(BaseModel):
    """space 한 번 동기화의 결과."""

    new_items: int = 0
    episodes_touched: int = 0


@dataclass
class _Progress:
    """한 번의 동기화에서 모은 결과."""

    new_items: int = 0
    episode_ids: set[int] = field(default_factory=set)
    changed: list[SourceItem] = field(default_factory=list)
    max_time: datetime | None = None

    def keep(self, when: datetime) -> None:
        if self.max_time is None or when > self.max_time:
            self.max_time = when


def _time(value: str | None) -> datetime | None:
    if value is None:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _cursor_value(conn: AsyncConnection, space: str) -> str | None:
    result = await conn.execute(
        select(cursors.c.value).where(
            cursors.c.space == space,
            cursors.c.source == SOURCE,
            cursors.c.scope == CURSOR_SCOPE,
        )
    )
    return result.scalar_one_or_none()


async def _lane_and_since(
    conn: AsyncConnection, space: str
) -> tuple[Lane, datetime | None]:
    value = await _cursor_value(conn, space)
    if value is None:
        return "backfill", None
    return "live", _time(value)


async def _set_cursor(conn: AsyncConnection, space: str, value: datetime) -> None:
    statement = pg_insert(cursors).values(
        space=space,
        source=SOURCE,
        scope=CURSOR_SCOPE,
        value=value.isoformat(),
    )
    statement = statement.on_conflict_do_update(
        index_elements=[cursors.c.space, cursors.c.source, cursors.c.scope],
        set_={"value": statement.excluded.value, "updated_at": func.now()},
    )
    await conn.execute(statement)


async def _list_blocks(client: AsyncClient, block_id: str) -> list[dict[str, Any]]:
    """블록 자식 목록을 페이지네이션 끝까지 모은다."""
    blocks: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"block_id": block_id}
        if cursor is not None:
            params["start_cursor"] = cursor
        response = await client.blocks.children.list(**params)
        blocks.extend(response.get("results") or [])
        if not response.get("has_more"):
            break
        cursor = response.get("next_cursor")
        if cursor is None:
            break
    return blocks


async def _fetch_blocks(client: AsyncClient, block_id: str) -> list[dict[str, Any]]:
    """자식 블록을 `children`에 중첩해 마크다운 변환에 넘길 블록 트리를 만든다."""
    blocks = await _list_blocks(client, block_id)
    for block in blocks:
        if block.get("type") in ("child_page", "child_database"):
            continue
        if block.get("has_children"):
            block["children"] = await _fetch_blocks(client, str(block["id"]))
    return blocks


async def _data_source_ids(client: AsyncClient, database_id: str) -> list[str]:
    database = await client.databases.retrieve(database_id=database_id)
    sources = database.get("data_sources")
    if not isinstance(sources, list):
        return []
    return [
        str(source["id"])
        for source in sources
        if isinstance(source, dict) and source.get("id") is not None
    ]


async def _query_data_source(
    client: AsyncClient,
    data_source_id: str,
    visited: set[str],
) -> AsyncIterator[dict[str, Any]]:
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"data_source_id": data_source_id}
        if cursor is not None:
            params["start_cursor"] = cursor
        response = await client.data_sources.query(**params)
        for page in response.get("results") or []:
            page_id = str(page.get("id", ""))
            if not page_id or page_id in visited:
                continue
            visited.add(page_id)
            yield page
            async for child in _walk_children(client, page_id, visited):
                yield child
        if not response.get("has_more"):
            break
        cursor = response.get("next_cursor")
        if cursor is None:
            break


async def _walk_database(
    client: AsyncClient,
    database_id: str,
    visited: set[str],
) -> AsyncIterator[dict[str, Any]]:
    for source_id in await _data_source_ids(client, database_id):
        async for page in _query_data_source(client, source_id, visited):
            yield page


async def _walk_children(
    client: AsyncClient,
    block_id: str,
    visited: set[str],
) -> AsyncIterator[dict[str, Any]]:
    for block in await _list_blocks(client, block_id):
        block_type = block.get("type")
        target_id = str(block.get("id", ""))
        if block_type == "child_page":
            if not target_id or target_id in visited:
                continue
            visited.add(target_id)
            page = await client.pages.retrieve(page_id=target_id)
            yield page
            async for child in _walk_children(client, target_id, visited):
                yield child
        elif block_type == "child_database":
            if not target_id or target_id in visited:
                continue
            visited.add(target_id)
            async for page in _walk_database(client, target_id, visited):
                yield page


async def _walk_root(
    client: AsyncClient,
    target_id: str,
    visited: set[str],
) -> AsyncIterator[dict[str, Any]]:
    if target_id in visited:
        return
    visited.add(target_id)
    try:
        page = await client.pages.retrieve(page_id=target_id)
    except (APIResponseError, KeyError):
        async for found in _walk_database(client, target_id, visited):
            yield found
        return
    yield page
    async for child in _walk_children(client, target_id, visited):
        yield child


async def walk_roots(
    client: AsyncClient,
    roots: list[str],
) -> AsyncIterator[dict[str, Any]]:
    """루트 페이지·DB 아래의 페이지와 DB 행을 재귀 순회한다."""
    visited: set[str] = set()
    for root in roots:
        async for page in _walk_root(client, root, visited):
            yield page


async def _estimate_pages(client: AsyncClient) -> int | None:
    """검색으로 전체 페이지 수를 어림한다. 루트 밖 페이지도 섞이므로 예상치로만 쓴다."""
    count = 0
    cursor: str | None = None
    try:
        while count < ESTIMATE_LIMIT:
            params: dict[str, Any] = {
                "filter": {"property": "object", "value": "page"},
                "page_size": 100,
            }
            if cursor is not None:
                params["start_cursor"] = cursor
            response = await client.search(**params)
            count += len(response.get("results") or [])
            cursor = response.get("next_cursor")
            if not response.get("has_more") or cursor is None:
                return count or None
    except Exception:
        log.debug(
            tr(
                "Notion 페이지 수를 어림하지 못했다",
                "Could not estimate the number of Notion pages",
            ),
            exc_info=True,
        )
    return None


def _finding_text(found: int, estimate: int | None) -> str:
    """예상치는 틀릴 수 있어, 다 찾기 전에는 99%를 넘기지 않는다."""
    if estimate is None or found > estimate:
        return tr(f"페이지 찾는 중… {found:,}개", f"finding pages… {found:,}")
    percent = min(99, found * 100 // estimate)
    return tr(
        f"페이지 찾는 중… {found:,} / 약 {estimate:,}개 ({percent}%)",
        f"finding pages… {found:,} / about {estimate:,} ({percent}%)",
    )


async def _find_changed(
    client: AsyncClient, roots: list[str], since: datetime | None
) -> list[tuple[dict[str, Any], datetime]]:
    """커서보다 새 페이지를 모은다. 첫 수집에서만 찾는 과정을 보여 준다."""
    first = since is None
    estimate = None
    if first and roots:
        status.update(STATUS, _finding_text(0, None))
        estimate = await _estimate_pages(client)
    changed: list[tuple[dict[str, Any], datetime]] = []
    found = 0
    async for page in walk_roots(client, roots):
        found += 1
        if first:
            status.update(STATUS, _finding_text(found, estimate))
        edited = _time(str(page["last_edited_time"]))
        if edited is not None and (since is None or edited > since):
            changed.append((page, edited))
    return changed


def _diff(previous: str, current: str) -> str:
    lines = difflib.unified_diff(
        previous.splitlines(),
        current.splitlines(),
        fromfile="previous",
        tofile="current",
        lineterm="",
    )
    return "\n".join(lines)[:DIFF_LIMIT]


async def _store_page(
    conn: AsyncConnection,
    item_in: SourceItemIn,
    progress: _Progress,
    lane: Lane,
) -> None:
    previous = await latest(conn, item_in.space, SOURCE, item_in.external_id)
    if previous is not None:
        if (
            previous.title == item_in.title
            and previous.content == item_in.content
            and previous.metadata.get("properties") == item_in.metadata.get("properties")
        ):
            return
        if previous.content != item_in.content:
            diff = _diff(previous.content, item_in.content)
            if diff:
                item_in.metadata["diff"] = diff

    item, changed = await upsert_item(conn, item_in)
    if not changed:
        return
    progress.new_items += 1
    progress.changed.append(item)
    progress.episode_ids.add(
        await touch_episode(conn, item, lane, item_in.updated_at, ready_now=True)
    )


async def sync_notion(
    conn: AsyncConnection,
    client: AsyncClient,
    indexer: Indexer,
    space: str,
    cfg: NotionSpace,
) -> SyncStats:
    """Notion 루트 아래에서 커서보다 새 페이지를 동기화한다."""
    lane, since = await _lane_and_since(conn, space)
    progress = _Progress()
    meeting_dbs = set(cfg.meeting_databases)
    now = datetime.now(UTC)

    if since is None:
        log.info(
            tr(
                "첫 수집을 시작합니다 (%s)",
                "Starting the first sync (%s)",
            ),
            space,
            extra={"mark": "↓"},
        )
    pages = await _find_changed(client, cfg.roots, since)
    for number, (page, edited) in enumerate(pages, start=1):
        status.update(STATUS, tr("읽는 중", "reading"), number - 1, len(pages))
        blocks = await _fetch_blocks(client, str(page["id"]))
        markdown = blocks_to_markdown(blocks)
        item_in = page_to_item(space, page, markdown, meeting_dbs)
        await _store_page(conn, item_in, progress, lane)
        progress.keep(edited)

    await conn.commit()
    for number, item in enumerate(progress.changed):
        status.update(STATUS, tr("색인 중", "indexing"), number, len(progress.changed))
        await indexer.index_item(item)

    cursor_at = progress.max_time
    if cursor_at is None and lane == "backfill":
        cursor_at = now
    if cursor_at is not None:
        await _set_cursor(conn, space, cursor_at)
        await conn.commit()

    return SyncStats(
        new_items=progress.new_items,
        episodes_touched=len(progress.episode_ids),
    )


def _interval_seconds(settings: Settings) -> float:
    values = [
        config.notion.poll_seconds
        for config in settings.spaces.values()
        if config.notion is not None
    ]
    return min(values) if values else POLL_SECONDS


async def notion_loop(settings: Settings, stop: asyncio.Event) -> None:
    """Notion 설정이 있는 space 를 주기적으로 동기화한다."""
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    indexer = Indexer(engine, llm)
    # 루트가 DB면 페이지로 먼저 조회했다가 실패하는 것이 정상이라, 요청 실패
    # 경고는 끄고 수집 전체가 실패했을 때만 아래에서 알린다.
    client = AsyncClient(
        auth=settings.notion_token,
        logger=logging.getLogger("notion_client"),
        log_level=logging.DEBUG if log.isEnabledFor(logging.DEBUG) else logging.ERROR,
    )
    interval = _interval_seconds(settings)

    try:
        while not stop.is_set():
            failed = False
            for space, config in settings.spaces.items():
                if config.notion is None:
                    continue
                conn = await engine.connect()
                try:
                    stats = await sync_notion(
                        conn, client, indexer, space, config.notion
                    )
                    if stats.new_items:
                        log.info(
                            tr("새로 받거나 바뀐 페이지 %d개 (%s)", "%d new or changed pages (%s)"),
                            stats.new_items,
                            space,
                            extra={"mark": "✓"},
                        )
                except Exception:
                    failed = True
                    await conn.rollback()
                    log.exception(
                        tr(
                            "수집 실패, %.0f초 뒤 다시 시도합니다 (%s)",
                            "Sync failed, retrying in %.0f seconds (%s)",
                        ),
                        interval,
                        space,
                    )
                finally:
                    status.clear(STATUS)
                    await conn.close()
            if failed:
                status.rest(
                    STATUS,
                    tr(
                        "실패, 잠시 뒤 다시 시도",
                        "failed, retrying soon",
                    ),
                    ok=False,
                )
            else:
                status.rest(STATUS, tr("최신 상태", "up to date"))

            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
            except TimeoutError:
                pass
    finally:
        await client.aclose()
        await llm.aclose()
        await engine.dispose()
