"""Discord 메시지 변환·허용 채널·저장·과거 채우기 테스트."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import discord
from sqlalchemy import func, select

from snaky.collectors.discord.convert import (
    backfill_channel,
    channel_allowed,
    from_discord,
    message_to_item,
    store_message,
)
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, chunks, cursors, episodes, items
from snaky.core.types import Kind, SourceItem
from snaky.search.indexer import Indexer

SPACE = "demo"
BASE_TIME = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


@dataclass
class FakeMessage:
    """MessageLike 과 같은 필드를 가진 테스트용 메시지."""

    id: int = 1
    channel_id: int = 200
    channel_name: str = "backend"
    thread_id: int | None = None
    guild_id: int | None = 10
    author_name: str = "alice"
    author_is_bot: bool = False
    content: str = "안녕"
    created_at: datetime = field(default_factory=lambda: BASE_TIME)
    edited_at: datetime | None = None
    reference_id: int | None = None
    attachments: list[tuple[str, str]] = field(default_factory=list)
    jump_url: str = "https://discord.com/channels/10/200/1"
    mentions_bot: bool = False


def make_indexer(db: Any) -> Indexer:
    llm = FakeLLM(replies=lambda system, user: "{}", dim=DIM)
    return Indexer(db.engine, llm)


class RecordingIndexer(Indexer):
    """색인 호출을 기록하는 테스트용 Indexer."""

    def __init__(self, db: Any) -> None:
        super().__init__(
            db.engine, FakeLLM(replies=lambda system, user: "{}", dim=DIM)
        )
        self.indexed: list[int] = []

    async def index_item(self, item: SourceItem) -> None:
        self.indexed.append(item.id)
        await super().index_item(item)


async def aiter_messages(messages: list[FakeMessage]) -> AsyncIterator[FakeMessage]:
    for message in messages:
        yield message


def test_bot_and_mention_messages_excluded_from_ingest() -> None:
    bot = message_to_item(SPACE, FakeMessage(author_is_bot=True))
    mention = message_to_item(SPACE, FakeMessage(mentions_bot=True))
    normal = message_to_item(SPACE, FakeMessage())

    assert bot.ingest_excluded is True
    assert mention.ingest_excluded is True
    assert normal.ingest_excluded is False


def test_thread_allowed_by_parent_channel() -> None:
    allow = ["backend", "frontend"]

    assert channel_allowed("my-thread", "backend", allow) is True
    assert channel_allowed("my-thread", "random", allow) is False
    assert channel_allowed("backend", None, allow) is True
    assert channel_allowed("random", None, allow) is False
    assert channel_allowed("backend", None, []) is False


def test_message_to_item_preserves_metadata_and_attachments() -> None:
    msg = FakeMessage(
        reference_id=7,
        attachments=[("notes.txt", "https://cdn.example/notes.txt")],
    )
    item = message_to_item(SPACE, msg)

    assert item.space == SPACE
    assert item.source == "discord"
    assert item.kind is Kind.MESSAGE
    assert item.external_id == "200/1"
    assert item.url == msg.jump_url
    assert item.author == "alice"
    assert item.created_at == BASE_TIME
    assert item.updated_at == BASE_TIME
    assert item.parent_external_id is None
    assert item.content == "안녕"
    assert item.metadata == {
        "channel_id": 200,
        "channel_name": "backend",
        "thread_id": None,
        "reply_to": 7,
        "attachments": [("notes.txt", "https://cdn.example/notes.txt")],
    }


def test_thread_message_links_parent_and_thread_metadata() -> None:
    msg = FakeMessage(
        channel_id=200,
        channel_name="backend",
        thread_id=300,
        reference_id=7,
    )
    item = message_to_item(SPACE, msg)

    assert item.external_id == "200/1"
    assert item.parent_external_id == "300"
    assert item.metadata["channel_id"] == 200
    assert item.metadata["channel_name"] == "backend"
    assert item.metadata["thread_id"] == 300
    assert item.metadata["reply_to"] == 7


def test_from_discord_maps_regular_channel_and_thread() -> None:
    created = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    reference = SimpleNamespace(message_id=99)
    regular_raw = SimpleNamespace(
        id=1,
        channel=SimpleNamespace(id=200, name="backend"),
        guild=SimpleNamespace(id=10),
        author=SimpleNamespace(display_name="alice", bot=False),
        content="일반 메시지",
        created_at=created,
        edited_at=None,
        reference=reference,
        attachments=[SimpleNamespace(filename="a.png", url="https://cdn.example/a.png")],
        jump_url="https://discord.com/channels/10/200/1",
        mentions=[],
        raw_mentions=[],
    )

    regular = from_discord(cast(discord.Message, regular_raw), bot_user_id=777)

    assert regular.id == 1
    assert regular.channel_id == 200
    assert regular.channel_name == "backend"
    assert regular.thread_id is None
    assert regular.guild_id == 10
    assert regular.author_name == "alice"
    assert regular.author_is_bot is False
    assert regular.content == "일반 메시지"
    assert regular.created_at == created
    assert regular.edited_at is None
    assert regular.reference_id == 99
    assert regular.attachments == [("a.png", "https://cdn.example/a.png")]
    assert regular.mentions_bot is False

    thread = Mock(spec=discord.Thread)
    thread.id = 300
    thread.name = "스레드"
    thread.parent_id = 200
    thread.parent = SimpleNamespace(id=200, name="backend")
    thread_raw = SimpleNamespace(
        id=2,
        channel=thread,
        guild=SimpleNamespace(id=10),
        author=SimpleNamespace(display_name="bob", bot=False),
        content="<@777> 질문",
        created_at=created,
        edited_at=created + timedelta(minutes=1),
        reference=None,
        attachments=[],
        jump_url="https://discord.com/channels/10/300/2",
        mentions=[SimpleNamespace(id=777)],
        raw_mentions=[777],
    )

    threaded = from_discord(cast(discord.Message, thread_raw), bot_user_id=777)

    assert threaded.id == 2
    assert threaded.channel_id == 200
    assert threaded.channel_name == "backend"
    assert threaded.thread_id == 300
    assert threaded.mentions_bot is True
    assert threaded.edited_at == created + timedelta(minutes=1)


async def test_backfill_resumes_after_cursor(db: Any) -> None:
    indexer = make_indexer(db)
    first = [
        FakeMessage(
            id=103,
            content="셋",
            created_at=BASE_TIME + timedelta(minutes=2),
            jump_url="https://discord.com/channels/10/200/103",
        ),
        FakeMessage(
            id=101,
            content="하나",
            created_at=BASE_TIME,
            jump_url="https://discord.com/channels/10/200/101",
        ),
        FakeMessage(
            id=102,
            content="둘",
            created_at=BASE_TIME + timedelta(minutes=1),
            jump_url="https://discord.com/channels/10/200/102",
        ),
    ]

    saved = await backfill_channel(db, indexer, SPACE, aiter_messages(first), 200)

    assert saved == 3
    cursor = (
        await db.execute(
            select(cursors.c.value).where(
                cursors.c.source == "discord",
                cursors.c.scope == "channel:200",
            )
        )
    ).scalar_one()
    assert cursor == "103"
    rows = (
        await db.execute(
            select(items.c.external_id, items.c.version, items.c.created_at).order_by(
                items.c.id
            )
        )
    ).mappings().all()
    assert [row["external_id"] for row in rows] == ["200/101", "200/102", "200/103"]
    assert [row["created_at"] for row in rows] == [
        BASE_TIME,
        BASE_TIME + timedelta(minutes=1),
        BASE_TIME + timedelta(minutes=2),
    ]
    assert all(row["version"] == 1 for row in rows)

    second = [
        FakeMessage(
            id=104,
            content="넷",
            created_at=BASE_TIME + timedelta(minutes=3),
            jump_url="https://discord.com/channels/10/200/104",
        ),
        *first,
    ]
    saved_again = await backfill_channel(db, indexer, SPACE, aiter_messages(second), 200)

    assert saved_again == 1
    cursor = (
        await db.execute(
            select(cursors.c.value).where(
                cursors.c.source == "discord",
                cursors.c.scope == "channel:200",
            )
        )
    ).scalar_one()
    assert cursor == "104"
    rows = (
        await db.execute(
            select(items.c.external_id, items.c.version).order_by(items.c.id)
        )
    ).mappings().all()
    assert [row["external_id"] for row in rows] == [
        "200/101",
        "200/102",
        "200/103",
        "200/104",
    ]
    assert all(row["version"] == 1 for row in rows)

    episode_rows = (await db.execute(select(episodes))).mappings().all()
    assert len(episode_rows) == 1
    assert episode_rows[0]["key"] == "discord:200"
    assert episode_rows[0]["lane"] == "backfill"
    assert len(episode_rows[0]["item_ids"]) == 4


async def test_edit_creates_new_version(db: Any) -> None:
    indexer = make_indexer(db)
    edited_at = BASE_TIME + timedelta(minutes=5)
    original = FakeMessage(id=301, content="처음")
    await store_message(db, indexer, SPACE, original, "live")
    await store_message(db, indexer, SPACE, original, "live")

    edited = FakeMessage(id=301, content="고침", edited_at=edited_at)
    await store_message(db, indexer, SPACE, edited, "live")
    await store_message(db, indexer, SPACE, edited, "live")

    versions = (
        await db.execute(
            select(items).where(items.c.external_id == "200/301").order_by(items.c.version)
        )
    ).mappings().all()
    assert [row["version"] for row in versions] == [1, 2]
    assert [row["content"] for row in versions] == ["처음", "고침"]
    assert versions[0]["updated_at"] == BASE_TIME
    assert versions[1]["updated_at"] == edited_at

    episode_rows = (await db.execute(select(episodes))).mappings().all()
    assert len(episode_rows) == 1
    assert episode_rows[0]["key"] == "discord:200"
    assert episode_rows[0]["lane"] == "live"
    assert episode_rows[0]["status"] == "open"
    assert episode_rows[0]["item_ids"] == [versions[0]["id"], versions[1]["id"]]


async def test_attachment_message_resave_keeps_single_version_and_chunk(db: Any) -> None:
    indexer = RecordingIndexer(db)
    attachment = ("notes.txt", "https://cdn.example/notes.txt?ex=1&is=2")
    msg = FakeMessage(id=401, content="첨부 메시지", attachments=[attachment])

    await store_message(db, indexer, SPACE, msg, "live")
    await store_message(db, indexer, SPACE, msg, "live")

    rows = (
        await db.execute(select(items).where(items.c.external_id == "200/401"))
    ).mappings().all()
    assert len(rows) == 1
    assert rows[0]["version"] == 1
    assert rows[0]["metadata"]["attachments"] == [["notes.txt", attachment[1]]]
    item_id = rows[0]["id"]

    chunk_count = (
        await db.execute(
            select(func.count())
            .select_from(chunks)
            .where(
                chunks.c.space == SPACE,
                chunks.c.owner_type == "item",
                chunks.c.owner_ref == f"s{item_id}",
            )
        )
    ).scalar_one()
    assert chunk_count == 1
    assert indexer.indexed == [item_id]
