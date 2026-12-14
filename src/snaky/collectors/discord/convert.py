"""Discord 메시지 변환과 저장·과거 채우기.

실시간 이벤트와 재시작 후 과거 채우기가 같은 저장 함수를 쓰므로 같은 메시지는
새 버전을 만들지 않는다. 저장은 원본·에피소드·커서를 먼저 커밋한 뒤, 바뀐
항목만 색인한다.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import discord
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.core.items import upsert_item
from snaky.core.tables import cursors
from snaky.core.types import Kind, Lane, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.wiki.episodes import touch_episode

SOURCE = "discord"


class MessageLike(Protocol):
    """저장·변환에 필요한 Discord 메시지 필드."""

    id: int
    channel_id: int
    channel_name: str
    thread_id: int | None
    guild_id: int | None
    author_name: str
    author_is_bot: bool
    content: str
    created_at: datetime
    edited_at: datetime | None
    reference_id: int | None
    attachments: list[tuple[str, str]]
    jump_url: str
    mentions_bot: bool


@dataclass
class _DiscordMessage:
    id: int
    channel_id: int
    channel_name: str
    thread_id: int | None
    guild_id: int | None
    author_name: str
    author_is_bot: bool
    content: str
    created_at: datetime
    edited_at: datetime | None
    reference_id: int | None
    attachments: list[tuple[str, str]]
    jump_url: str
    mentions_bot: bool


def from_discord(msg: discord.Message, bot_user_id: int) -> MessageLike:
    """discord.py 메시지를 MessageLike 로 바꾼다.

    스레드 메시지는 channel_id·channel_name 을 부모 채널 값으로 두고
    thread_id 에 스레드 id를 넣는다.
    """
    channel = msg.channel
    if isinstance(channel, discord.Thread):
        thread_id: int | None = channel.id
        parent = channel.parent
        channel_id = parent.id if parent is not None else channel.parent_id
        channel_name = parent.name if parent is not None else channel.name
    else:
        thread_id = None
        channel_id = channel.id
        raw_name = getattr(channel, "name", None)
        channel_name = raw_name if isinstance(raw_name, str) else str(channel_id)

    reference = msg.reference
    reference_id = reference.message_id if reference is not None else None
    mentions_bot = any(user.id == bot_user_id for user in msg.mentions) or (
        bot_user_id in msg.raw_mentions
    )
    guild = msg.guild
    author = msg.author
    return _DiscordMessage(
        id=msg.id,
        channel_id=channel_id,
        channel_name=channel_name,
        thread_id=thread_id,
        guild_id=guild.id if guild is not None else None,
        author_name=author.display_name,
        author_is_bot=author.bot,
        content=msg.content,
        created_at=msg.created_at,
        edited_at=msg.edited_at,
        reference_id=reference_id,
        attachments=[
            (attachment.filename, attachment.url) for attachment in msg.attachments
        ],
        jump_url=msg.jump_url,
        mentions_bot=mentions_bot,
    )


def message_to_item(space: str, m: MessageLike) -> SourceItemIn:
    return SourceItemIn(
        space=space,
        source=SOURCE,
        kind=Kind.MESSAGE,
        external_id=f"{m.channel_id}/{m.id}",
        parent_external_id=str(m.thread_id) if m.thread_id is not None else None,
        url=m.jump_url,
        author=m.author_name,
        created_at=m.created_at,
        updated_at=m.edited_at or m.created_at,
        content=m.content,
        metadata={
            "channel_id": m.channel_id,
            "channel_name": m.channel_name,
            "thread_id": m.thread_id,
            "reply_to": m.reference_id,
            "attachments": m.attachments,
        },
        ingest_excluded=m.author_is_bot or m.mentions_bot,
    )


def channel_allowed(
    channel_name: str,
    parent_channel_name: str | None,
    allow: list[str],
) -> bool:
    """허용 목록에 든 채널인지 판단한다. 스레드는 부모 채널 이름으로 본다."""
    name = parent_channel_name if parent_channel_name is not None else channel_name
    return name in allow


def _storable(item: SourceItemIn) -> SourceItemIn:
    """JSONB 왕복 뒤에도 비교가 같도록 첨부 목록을 JSON 배열 형태로 맞춘다."""
    attachments = item.metadata.get("attachments")
    if not attachments:
        return item
    metadata = dict(item.metadata)
    metadata["attachments"] = [list(pair) for pair in attachments]
    return item.model_copy(update={"metadata": metadata})


async def _store(
    conn: AsyncConnection,
    indexer: Indexer,
    space: str,
    m: MessageLike,
    lane: Lane,
) -> bool:
    item, changed = await upsert_item(conn, _storable(message_to_item(space, m)))
    if changed:
        await touch_episode(conn, item, lane, m.created_at, ready_now=False)
    await conn.commit()
    if changed:
        await indexer.index_item(item)
    return changed


async def store_message(
    conn: AsyncConnection,
    indexer: Indexer,
    space: str,
    m: MessageLike,
    lane: Lane,
) -> None:
    await _store(conn, indexer, space, m, lane)


async def _read_cursor(conn: AsyncConnection, space: str, scope: str) -> str | None:
    result = await conn.execute(
        select(cursors.c.value).where(
            cursors.c.space == space,
            cursors.c.source == SOURCE,
            cursors.c.scope == scope,
        )
    )
    return result.scalar_one_or_none()


async def _write_cursor(
    conn: AsyncConnection,
    space: str,
    scope: str,
    value: str,
) -> None:
    statement = pg_insert(cursors).values(
        space=space,
        source=SOURCE,
        scope=scope,
        value=value,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[cursors.c.space, cursors.c.source, cursors.c.scope],
        set_={"value": statement.excluded.value, "updated_at": func.now()},
    )
    await conn.execute(statement)


async def backfill_channel(
    conn: AsyncConnection,
    indexer: Indexer,
    space: str,
    history: AsyncIterator[MessageLike],
    channel_id: int,
) -> int:
    """채널 기록을 커서 다음 메시지부터 시간순으로 저장한다.

    반환값은 새로 저장된 메시지 수다.
    """
    scope = f"channel:{channel_id}"
    cursor_value = await _read_cursor(conn, space, scope)
    cursor_id = int(cursor_value) if cursor_value is not None else None

    messages = [message async for message in history]
    fresh = [
        message
        for message in messages
        if cursor_id is None or int(message.id) > cursor_id
    ]
    fresh.sort(key=lambda message: (message.created_at, int(message.id)))

    saved = 0
    max_id = cursor_id
    for message in fresh:
        if await _store(conn, indexer, space, message, "backfill"):
            saved += 1
        message_id = int(message.id)
        if max_id is None or message_id > max_id:
            max_id = message_id

    if max_id is not None and max_id != cursor_id:
        await _write_cursor(conn, space, scope, str(max_id))
        await conn.commit()
    return saved
