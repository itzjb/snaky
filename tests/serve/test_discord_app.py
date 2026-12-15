"""Discord 봇 멘션 처리 테스트."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import discord
import pytest
from sqlalchemy import select

from snaky.config import (
    DiscordSpace,
    EmbeddingConfig,
    EndpointConfig,
    McpConfig,
    Settings,
    SpaceConfig,
)
from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, items
from snaky.core.types import Kind, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.serve.answer import AnswerResult
from snaky.serve.discord_app import AppContext, SnakyDiscord, handle_mention, run_discord
from snaky.wiki.repo import WikiRepo

SPACE = "demo"
BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
BOT_ID = 777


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
    created_at: datetime = field(default_factory=lambda: BASE)
    edited_at: datetime | None = None
    reference_id: int | None = None
    attachments: list[tuple[str, str]] = field(default_factory=list)
    jump_url: str = "https://discord.com/channels/10/200/1"
    mentions_bot: bool = False


def make_settings(wiki_root: Path) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="http://localhost/v1", model="test"),
        embeddings=EmbeddingConfig(
            base_url="http://localhost/v1", model="test-embed", dim=DIM
        ),
        database_url="postgresql+psycopg://unused",
        wiki_root=wiki_root,
        spaces={
            SPACE: SpaceConfig(
                discord=DiscordSpace(guild_id=10, channels=["backend"])
            )
        },
        mcp=McpConfig(space=SPACE),
    )


async def _indexed_context(
    db: Any, tmp_path: Path
) -> tuple[AppContext, FakeLLM, int]:
    item, _ = await upsert_item(
        db,
        SourceItemIn(
            space=SPACE,
            source="discord",
            kind=Kind.MESSAGE,
            external_id="200/10",
            url="https://discord.com/channels/10/200/10",
            author="alice",
            created_at=BASE,
            updated_at=BASE,
            content="DB는 Postgres로 쓴다",
            metadata={"channel_name": "backend"},
        ),
    )
    await db.commit()
    llm = FakeLLM(
        replies=lambda system, user: (
            f'{{"answer": "Postgres를 쓴다.", "citations": [{item.id}], "confident": true}}'
        ),
        dim=DIM,
    )
    indexer = Indexer(db.engine, llm)
    await indexer.index_item(item)
    context = AppContext(
        settings=make_settings(tmp_path),
        space=SPACE,
        engine=db.engine,
        llm=llm,
        searcher=Searcher(db.engine, llm),
        indexer=indexer,
        repo=WikiRepo(tmp_path / SPACE),
    )
    return context, llm, item.id


async def test_handle_mention_stores_question_excluded_and_replies_once(db: Any, tmp_path: Path) -> None:
    context, llm, _ = await _indexed_context(db, tmp_path)
    message = FakeMessage(
        id=900,
        content=f"<@{BOT_ID}> DB 뭐 써?",
        mentions_bot=True,
        jump_url="https://discord.com/channels/10/200/900",
    )
    replies: list[str] = []

    async def reply(text: str) -> None:
        replies.append(text)

    result: AnswerResult = await handle_mention(context, message, reply)

    assert result.known is True
    assert len(replies) == 1
    assert "Postgres를 쓴다." in replies[0]
    question_prompt = llm.calls[-1][1].split("\n\n## 위키 페이지", 1)[0]
    assert f"<@{BOT_ID}>" not in question_prompt
    assert "DB 뭐 써?" in question_prompt

    stored = (
        (
            await db.execute(
                select(items).where(items.c.external_id == "200/900")
            )
        )
        .mappings()
        .all()
    )
    assert len(stored) == 1
    assert stored[0]["content"] == f"<@{BOT_ID}> DB 뭐 써?"
    assert stored[0]["ingest_excluded"] is True


async def test_mention_outside_allowed_channel_still_answers_but_not_stored(
    db: Any, tmp_path: Path
) -> None:
    context, _, _ = await _indexed_context(db, tmp_path)
    message = FakeMessage(
        id=901,
        channel_name="random",
        content=f"<@{BOT_ID}> DB 뭐 써?",
        mentions_bot=True,
        jump_url="https://discord.com/channels/10/200/901",
    )
    replies: list[str] = []

    async def reply(text: str) -> None:
        replies.append(text)

    result = await handle_mention(context, message, reply)

    assert result.known is True
    assert len(replies) == 1
    assert "Postgres를 쓴다." in replies[0]

    stored = (
        (
            await db.execute(
                select(items).where(items.c.external_id == "200/901")
            )
        )
        .mappings()
        .all()
    )
    assert stored == []


async def test_run_discord_does_not_warn_about_unused_voice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(discord.VoiceClient, "warn_nacl", True)
    monkeypatch.setattr(discord.VoiceClient, "warn_dave", True)
    started: list[str] = []

    async def start(_client: discord.Client, token: str) -> None:
        started.append(token)

    monkeypatch.setattr(SnakyDiscord, "start", start)
    settings = Settings(
        llm=EndpointConfig(base_url="https://llm.test/v1", model="llm"),
        embeddings=EmbeddingConfig(base_url="https://llm.test/v1", model="embed", dim=8),
        database_url="postgresql+psycopg://snaky:pw@127.0.0.1:1/snaky",
        wiki_root=tmp_path,
        spaces={},
        mcp=McpConfig(space="default"),
        discord_token="test-token",
    )

    await run_discord(settings)

    assert started == ["test-token"]
    assert "voice" not in caplog.text
