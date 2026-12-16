"""Discord 수집·답변 봇 프로세스."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass

import discord
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.collectors.discord.convert import (
    MessageLike,
    backfill_channel,
    channel_allowed,
    from_discord,
    store_message,
)
from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.items import mark_deleted
from snaky.core.llm import LLM, LLMClient
from snaky.i18n import tr, tw
from snaky.progress import status
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.serve.answer import AnswerResult, answer_question, format_reply
from snaky.wiki.digest import DigestSchedule, digest_loop
from snaky.wiki.repo import WikiRepo

_MENTION_RE = re.compile(r"<@!?\d+>")


@dataclass
class AppContext:
    settings: Settings
    space: str
    engine: AsyncEngine
    llm: LLM
    searcher: Searcher
    indexer: Indexer
    repo: WikiRepo


def _allowed_channels(context: AppContext) -> list[str]:
    space_config = context.settings.spaces.get(context.space)
    if space_config is None or space_config.discord is None:
        return []
    return space_config.discord.channels


def _is_allowed(context: AppContext, message: MessageLike) -> bool:
    return channel_allowed(
        message.channel_name, None, _allowed_channels(context)
    )


def _strip_mentions(content: str) -> str:
    return _MENTION_RE.sub("", content).strip()


async def handle_mention(
    app_ctx: AppContext,
    m: MessageLike,
    reply: Callable[[str], Awaitable[None]],
) -> AnswerResult:
    """멘션 질문을 저장하고 답변을 만들어 reply로 한 번 보낸다."""
    if _is_allowed(app_ctx, m):
        async with app_ctx.engine.connect() as conn:
            await store_message(conn, app_ctx.space, m)

    question = _strip_mentions(m.content)
    result = await answer_question(
        app_ctx.engine,
        app_ctx.llm,
        app_ctx.searcher,
        app_ctx.repo,
        app_ctx.space,
        question,
    )
    await reply(format_reply(result))
    return result


class SnakyDiscord(discord.Client):
    """Discord 메시지를 수집하고 멘션에 답하는 클라이언트."""

    def __init__(self, settings: Settings, contexts: dict[int, AppContext]) -> None:
        intents = discord.Intents.none()
        intents.guilds = True
        intents.messages = True
        intents.message_content = True
        super().__init__(intents=intents)
        self.settings = settings
        self.contexts = contexts
        # 꺼져 있던 동안의 메시지를 다 받았는지. 그 전에 정리하면 대화가 잘린다
        self.collected = asyncio.Event()

    @staticmethod
    async def _history(
        channel: discord.TextChannel | discord.Thread, bot_user_id: int
    ) -> AsyncIterator[MessageLike]:
        async for message in channel.history(limit=None, oldest_first=True):
            yield from_discord(message, bot_user_id)

    async def on_ready(self) -> None:
        if self.user is None:
            return
        if not self.collected.is_set():
            status.rest("Discord", tr("연결됨", "connected"))
        try:
            await self._backfill(self.user.id)
        finally:
            self.collected.set()

    async def _backfill(self, bot_user_id: int) -> None:
        for context in self.contexts.values():
            space_config = context.settings.spaces.get(context.space)
            if space_config is None or space_config.discord is None:
                continue
            discord_config = space_config.discord
            guild = self.get_guild(discord_config.guild_id)
            if guild is None:
                continue
            threads = await guild.active_threads()
            for channel in guild.text_channels:
                if channel.name not in discord_config.channels:
                    continue
                async with context.engine.connect() as conn:
                    await backfill_channel(
                        conn,
                        context.space,
                        self._history(channel, bot_user_id),
                        channel.id,
                    )
                    for thread in threads:
                        if thread.parent_id != channel.id:
                            continue
                        await backfill_channel(
                            conn,
                            context.space,
                            self._history(thread, bot_user_id),
                            thread.id,
                        )

    async def on_message(self, message: discord.Message) -> None:
        if self.user is None or message.author.id == self.user.id:
            return
        if message.guild is None:
            return
        context = self.contexts.get(message.guild.id)
        if context is None:
            return
        bot_user_id = self.user.id
        like = from_discord(message, bot_user_id)

        if not like.mentions_bot:
            if _is_allowed(context, like):
                async with context.engine.connect() as conn:
                    await store_message(conn, context.space, like)
            return

        await message.add_reaction("👀")
        question = _strip_mentions(like.content)
        thread = await message.create_thread(
            name=question[:100]
            or tw(
                "snaky 답변",
                "snaky answer",
            )
        )

        async def reply(text: str) -> None:
            sent = await thread.send(text)
            async with context.engine.connect() as conn:
                await store_message(
                    conn, context.space, from_discord(sent, bot_user_id)
                )

        await handle_mention(context, like, reply)

    async def on_raw_message_edit(
        self, payload: discord.RawMessageUpdateEvent
    ) -> None:
        if self.user is None:
            return
        guild_id = payload.guild_id
        if guild_id is None:
            return
        context = self.contexts.get(guild_id)
        if context is None:
            return
        channel = self.get_channel(payload.channel_id)
        if channel is None:
            channel = await self.fetch_channel(payload.channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return
        message = await channel.fetch_message(payload.message_id)
        like = from_discord(message, self.user.id)
        if not _is_allowed(context, like):
            return
        async with context.engine.connect() as conn:
            await store_message(conn, context.space, like)

    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        guild_id = payload.guild_id
        if guild_id is None:
            return
        context = self.contexts.get(guild_id)
        if context is None:
            return
        channel = self.get_channel(payload.channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(payload.channel_id)
            except discord.HTTPException:
                channel = None
        parent_id = (
            channel.parent_id if isinstance(channel, discord.Thread)
            else payload.channel_id
        )
        async with context.engine.connect() as conn:
            await mark_deleted(
                conn,
                context.space,
                "discord",
                f"{parent_id}/{payload.message_id}",
            )
            await conn.commit()


async def run_discord(settings: Settings, stop: asyncio.Event | None = None) -> None:
    """설정으로 Discord 봇 클라이언트를 만들어 실행한다.

    stop이 설정되면 클라이언트를 닫아 종료한다.
    """
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    contexts: dict[int, AppContext] = {}
    for space, space_config in settings.spaces.items():
        if space_config.discord is None:
            continue
        repo = WikiRepo(settings.wiki_root / space)
        contexts[space_config.discord.guild_id] = AppContext(
            settings=settings,
            space=space,
            engine=engine,
            llm=llm,
            searcher=Searcher(engine, llm),
            indexer=Indexer(engine, llm),
            repo=repo,
        )
    # 음성 채널은 쓰지 않으므로 음성 패키지가 없다는 경고를 끈다
    discord.VoiceClient.warn_nacl = False
    discord.VoiceClient.warn_dave = False
    client = SnakyDiscord(settings, contexts)
    digests = asyncio.create_task(
        digest_loop(
            [
                DigestSchedule(context.engine, context.llm, context.indexer, context.space, source)
                for context in contexts.values()
                if (source := settings.spaces[context.space].discord) is not None
            ],
            client.collected,
        )
    )
    watcher: asyncio.Task[None] | None = None
    if stop is not None:

        async def watch_stop() -> None:
            await stop.wait()
            await client.close()

        watcher = asyncio.create_task(watch_stop())
    try:
        await client.start(settings.discord_token)
    finally:
        digests.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await digests
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        if not client.is_closed():
            await client.close()
        await llm.aclose()
        await engine.dispose()


__all__: list[str] = [
    "AppContext",
    "SnakyDiscord",
    "handle_mention",
    "run_discord",
]
