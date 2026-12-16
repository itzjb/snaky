"""쌓인 Discord 대화를 정해진 시각마다 주제별로 정리한다.

메시지 한 건에는 대화의 흐름이 없어 검색해도 뜻을 알 수 없다. 그래서 메시지는
보관만 하고, LLM이 채널별로 통째로 읽고 쓴 정리본만 색인하고 위키에 넣는다.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from snaky.config import DiscordSpace
from snaky.core.items import get_items, upsert_item
from snaky.core.llm import LLM, Effort
from snaky.core.tables import cursors, items
from snaky.core.types import Kind, Lane, SourceItem, SourceItemIn
from snaky.i18n import prompt_name, tr, tw
from snaky.progress import status
from snaky.search.indexer import Indexer
from snaky.wiki.episodes import DISCORD_QUIET, touch_episode
from snaky.wiki.ingest import prompt_environment

logger = logging.getLogger(__name__)

STATUS = "Discord"
DIGEST_EFFORT: Effort = "low"
# LLM에 한 번에 넣는 대화 길이. 짧은 날은 이만큼 모아서 한 번에 부른다
WINDOW_CHARS = 60_000
PACK_CHARS = 12_000
PREVIOUS_COUNT = 5
PREVIOUS_CHARS = 400
RETRY_WAIT = timedelta(minutes=30)
MAX_ATTEMPTS = 3
TICK_SECONDS = 30.0

_TRY_LOCK_SQL = "SELECT pg_try_advisory_lock(hashtext('snaky-digest:' || :space))"
_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('snaky-digest:' || :space))"


class DigestBusyError(RuntimeError):
    """다른 프로세스가 같은 space를 정리하고 있을 때."""


class Topic(BaseModel):
    title: str
    summary: str
    flow: list[str] = Field(default_factory=list)
    decisions: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    todos: list[str] = Field(default_factory=list)
    message_ids: list[int]


class Draft(BaseModel):
    topics: list[Topic]


@dataclass
class ChannelResult:
    channel: str
    messages: int = 0
    topics: int = 0
    error: str = ""


# ── 시각 ────────────────────────────────────────────────────────────────


def _slots(config: DiscordSpace, now: datetime) -> list[datetime]:
    """어제부터 내일까지의 정리 시각."""
    zone = ZoneInfo(config.timezone)
    today = now.astimezone(zone).date()
    return sorted(
        datetime.combine(today + timedelta(days=day), time.fromisoformat(at), zone)
        for day in (-1, 0, 1)
        for at in config.digest_times
    )


def last_slot(config: DiscordSpace, now: datetime) -> datetime:
    return [slot for slot in _slots(config, now) if slot <= now][-1]


def next_slot(config: DiscordSpace, now: datetime) -> datetime:
    return next(slot for slot in _slots(config, now) if slot > now)


# ── 나누기 ──────────────────────────────────────────────────────────────


def settled(messages: list[SourceItem], now: datetime, overdue: datetime) -> list[SourceItem]:
    """아직 이어지는 대화를 뺀다. 다만 `overdue` 전에 쓴 것은 더 미루지 않는다."""
    if not messages or now - messages[-1].created_at >= DISCORD_QUIET:
        return messages
    end = 0
    for index in range(len(messages) - 1, 0, -1):
        if messages[index].created_at - messages[index - 1].created_at >= DISCORD_QUIET:
            end = index
            break
    old = sum(message.created_at < overdue for message in messages)
    return messages[: max(end, old)]


def _size(messages: Iterable[SourceItem]) -> int:
    # 시각·이름·번호가 붙는 만큼 더한다
    return sum(len(message.content) + 40 for message in messages)


def _split_long(messages: list[SourceItem]) -> list[list[SourceItem]]:
    """너무 길면 되도록 조용했던 곳에서 나눈다."""
    windows: list[list[SourceItem]] = []
    current: list[SourceItem] = []
    for message in messages:
        if current and _size(current) + _size([message]) > WINDOW_CHARS:
            cut = next(
                (
                    index
                    for index in range(len(current) - 1, len(current) // 2, -1)
                    if current[index].created_at - current[index - 1].created_at >= DISCORD_QUIET
                ),
                len(current),
            )
            windows.append(current[:cut])
            current = current[cut:]
        current.append(message)
    if current:
        windows.append(current)
    return windows


def windows(messages: list[SourceItem], config: DiscordSpace) -> list[list[SourceItem]]:
    """첫 정리 시각을 하루의 시작으로 보고 날짜별로 나눈 뒤, 짧은 날은 합친다."""
    zone = ZoneInfo(config.timezone)
    start = min(time.fromisoformat(at) for at in config.digest_times)
    offset = timedelta(hours=start.hour, minutes=start.minute)
    days: dict[date, list[SourceItem]] = {}
    for message in messages:
        day = (message.created_at.astimezone(zone).replace(tzinfo=None) - offset).date()
        days.setdefault(day, []).append(message)
    packed: list[list[SourceItem]] = []
    for day_messages in days.values():
        if packed and _size(packed[-1]) + _size(day_messages) <= PACK_CHARS:
            packed[-1] = [*packed[-1], *day_messages]
        else:
            packed.append(day_messages)
    return [window for group in packed for window in _split_long(group)]


# ── 읽고 쓰기 ───────────────────────────────────────────────────────────


async def _pending(conn: AsyncConnection, space: str) -> dict[str, list[SourceItem]]:
    """아직 정리하지 않은 메시지를 채널별로 시간순으로 모은다. 봇과의 문답은 뺀다."""
    message = (
        items.c.space == space,
        items.c.source == "discord",
        items.c.kind == Kind.MESSAGE.value,
    )
    # 정리한 뒤에 고친 메시지를 새 메시지로 보지 않도록 모든 버전을 확인한다
    digested = select(items.c.external_id).where(*message, items.c.digested)
    latest = (
        select(items.c.id)
        .ext(distinct_on(items.c.external_id))
        .where(*message, items.c.external_id.not_in(digested))
        .order_by(items.c.external_id, items.c.version.desc())
        .subquery()
    )
    ids = (
        await conn.execute(
            select(items.c.id).where(
                items.c.id.in_(select(latest.c.id)),
                items.c.deleted.is_(False),
                items.c.ingest_excluded.is_(False),
            )
        )
    ).scalars()
    channels: dict[str, list[SourceItem]] = {}
    found = await get_items(conn, list(ids))
    for item in sorted(found, key=lambda entry: (entry.created_at, entry.id)):
        channels.setdefault(str(item.metadata.get("channel_id")), []).append(item)
    return channels


async def _previous(conn: AsyncConnection, space: str, channel_id: str) -> list[dict[str, str]]:
    rows = await conn.execute(
        select(items.c.title, items.c.content)
        .where(
            items.c.space == space,
            items.c.source == "discord",
            items.c.kind == Kind.DIGEST.value,
            items.c.metadata["channel_id"].astext == channel_id,
        )
        .order_by(items.c.created_at.desc(), items.c.id.desc())
        .limit(PREVIOUS_COUNT)
    )
    return [
        {"title": row.title or "", "content": row.content[:PREVIOUS_CHARS]} for row in rows
    ][::-1]


def _line(message: SourceItem, zone: ZoneInfo, ids: dict[str, int]) -> str:
    body = message.content.strip()
    attachments = message.metadata.get("attachments") or []
    if attachments:
        names = ", ".join(str(name) for name, _url in attachments)
        body = tw(f"{body} (첨부: {names})", f"{body} (attached: {names})").strip()
    at = message.created_at.astimezone(zone)
    target = ids.get(f"{message.metadata.get('channel_id')}/{message.metadata.get('reply_to')}")
    mark = tw(f" ({target}번에 답장)", f" (reply to {target})") if target is not None else ""
    return f"[{message.id}] {at:%Y-%m-%d %H:%M} {message.author}{mark}: {body}"


def _sections(messages: list[SourceItem], zone: ZoneInfo) -> list[dict[str, object]]:
    """스레드는 따로 모아야 본 채널의 말과 섞이지 않는다."""
    ids = {message.external_id: message.id for message in messages}
    threads: dict[object, list[str]] = {}
    for message in messages:
        threads.setdefault(message.metadata.get("thread_id"), []).append(
            _line(message, zone, ids)
        )
    return [
        {
            "name": tw("채널", "Channel")
            if thread is None
            else tw(
                f"스레드 {number}",
                f"Thread {number}",
            ),
            "lines": lines,
        }
        for number, (thread, lines) in enumerate(threads.items(), start=1)
    ]


def render_topic(topic: Topic) -> str:
    parts = [topic.summary.strip()]
    for name, lines in (
        (tw("흐름", "How it went"), topic.flow),
        (tw("결정", "Decisions"), topic.decisions),
        (tw("이유", "Reasons"), topic.reasons),
        (tw("남은 일", "To do"), topic.todos),
    ):
        kept = [f"- {line.strip()}" for line in lines if line.strip()]
        if kept:
            parts.append("\n".join([f"{name}:", *kept]))
    return "\n\n".join(parts)


def _to_item(
    space: str, topic: Topic, evidence: list[SourceItem], key: str, zone: ZoneInfo
) -> SourceItemIn:
    first, last = evidence[0], evidence[-1]
    channel = str(first.metadata.get("channel_name") or "")
    day = last.created_at.astimezone(zone)
    authors = dict.fromkeys(message.author for message in evidence if message.author)
    return SourceItemIn(
        space=space,
        source="discord",
        kind=Kind.DIGEST,
        external_id=key,
        url=first.url,
        author=", ".join(authors) or None,
        created_at=last.created_at,
        updated_at=last.created_at,
        title=f"{topic.title.strip()} (#{channel} {day:%Y-%m-%d})",
        content=render_topic(topic),
        metadata={
            "channel_id": first.metadata.get("channel_id"),
            "channel_name": channel,
            "thread_id": first.metadata.get("thread_id"),
            "message_ids": [message.id for message in evidence],
        },
    )


async def _digest_window(
    engine: AsyncEngine,
    llm: LLM,
    indexer: Indexer,
    space: str,
    config: DiscordSpace,
    channel_id: str,
    messages: list[SourceItem],
    now: datetime,
) -> int:
    """한 구간을 정리해 저장하고 주제 수를 준다. 실패하면 아무것도 바뀌지 않는다."""
    zone = ZoneInfo(config.timezone)
    async with engine.connect() as conn:
        previous = await _previous(conn, space, channel_id)
    prompt = (
        prompt_environment()
        .get_template(prompt_name("digest.j2"))
        .render(
            channel=messages[0].metadata.get("channel_name") or channel_id,
            previous=previous,
            sections=_sections(messages, zone),
        )
    )
    draft = await llm.chat_json(
        system="", user=prompt, schema=Draft, effort=DIGEST_EFFORT
    )

    by_id = {message.id: message for message in messages}
    saved: list[SourceItem] = []
    lane: Lane = "live" if now - messages[-1].created_at < timedelta(days=2) else "backfill"
    async with engine.begin() as conn:
        for number, topic in enumerate(draft.topics, start=1):
            wanted = set(topic.message_ids)
            evidence = [message for key, message in by_id.items() if key in wanted]
            if not evidence or not topic.title.strip() or not topic.summary.strip():
                continue  # 근거를 대지 못한 내용은 지어낸 것일 수 있다
            key = f"digest:{channel_id}:{messages[0].id}-{messages[-1].id}:{number}"
            item, _ = await upsert_item(conn, _to_item(space, topic, evidence, key, zone))
            await touch_episode(conn, item, lane, item.created_at, ready_now=True)
            saved.append(item)
        await conn.execute(update(items).where(items.c.id.in_(by_id)).values(digested=True))
    for item in saved:
        await indexer.index_item(item)
    return len(saved)


async def run_digest(
    engine: AsyncEngine,
    llm: LLM,
    indexer: Indexer,
    space: str,
    config: DiscordSpace,
    *,
    now: datetime | None = None,
    everything: bool = False,
) -> list[ChannelResult]:
    """쌓인 대화를 채널별로 정리한다. `everything`이면 이어지는 대화도 미루지 않는다.

    한 구간이 실패하면 그 채널은 거기서 멈추고, 남은 대화는 다음에 다시 한다.
    """
    now = now or datetime.now(UTC)
    async with engine.connect() as lock_conn:
        locked = await lock_conn.scalar(text(_TRY_LOCK_SQL), {"space": space})
        await lock_conn.commit()
        if not locked:
            raise DigestBusyError(
                tr(
                    "이미 Discord 대화를 정리하고 있습니다.",
                    "Discord messages are already being digested.",
                )
            )
        try:
            return await _run(engine, llm, indexer, space, config, now, everything)
        finally:
            status.clear(STATUS)
            await lock_conn.execute(text(_UNLOCK_SQL), {"space": space})
            await lock_conn.commit()


async def _run(
    engine: AsyncEngine,
    llm: LLM,
    indexer: Indexer,
    space: str,
    config: DiscordSpace,
    now: datetime,
    everything: bool,
) -> list[ChannelResult]:
    async with engine.connect() as conn:
        pending = await _pending(conn, space)
    overdue = last_slot(config, last_slot(config, now) - timedelta(seconds=1))
    work: list[tuple[str, ChannelResult, list[SourceItem]]] = []
    results: list[ChannelResult] = []
    for channel_id, messages in pending.items():
        ready = messages if everything else settled(messages, now, overdue)
        if not ready:
            continue
        result = ChannelResult(str(ready[-1].metadata.get("channel_name") or channel_id))
        results.append(result)
        work += [(channel_id, result, window) for window in windows(ready, config)]
    for done, (channel_id, result, window) in enumerate(work):
        if result.error:
            continue
        status.update(STATUS, tr("대화 정리하는 중", "digesting messages"), done, len(work))
        try:
            result.topics += await _digest_window(
                engine, llm, indexer, space, config, channel_id, window, now
            )
        except Exception as exc:  # noqa: BLE001 — 한 채널이 실패해도 나머지는 정리한다
            result.error = " ".join(str(exc).split())[:200] or type(exc).__name__
            # 대화 내용이 새지 않게 개수만 남긴다
            logger.warning(
                tr(
                    "#%s 메시지 %d건을 정리하지 못했습니다. 다음에 다시 합니다: %s",
                    "#%s: could not digest %d messages. Trying again later: %s",
                ),
                result.channel,
                len(window),
                result.error,
            )
        else:
            result.messages += len(window)
    return results


# ── 예약 ────────────────────────────────────────────────────────────────


async def _finished_slot(conn: AsyncConnection, space: str) -> datetime | None:
    value = await conn.scalar(
        select(cursors.c.value).where(
            cursors.c.space == space,
            cursors.c.source == "discord",
            cursors.c.scope == "digest",
        )
    )
    return datetime.fromisoformat(value) if value else None


async def _finish_slot(conn: AsyncConnection, space: str, slot: datetime) -> None:
    statement = pg_insert(cursors).values(
        space=space, source="discord", scope="digest", value=slot.isoformat()
    )
    await conn.execute(
        statement.on_conflict_do_update(
            index_elements=[cursors.c.space, cursors.c.source, cursors.c.scope],
            set_={"value": statement.excluded.value, "updated_at": func.now()},
        )
    )


@dataclass
class DigestSchedule:
    """space 하나의 정리 예약. 꺼져 있던 동안 지난 시각은 켜자마자 한 번에 처리한다."""

    engine: AsyncEngine
    llm: LLM
    indexer: Indexer
    space: str
    config: DiscordSpace
    attempts: int = 0
    retry_at: datetime | None = None

    async def tick(self, now: datetime) -> bool:
        """정리할 때가 됐으면 정리한다. 실제로 정리를 시도했으면 True."""
        slot = last_slot(self.config, now)
        async with self.engine.connect() as conn:
            finished = await _finished_slot(conn, self.space)
        if finished is not None and finished >= slot:
            return False
        if self.retry_at is not None and now < self.retry_at:
            return False
        failed = False
        try:
            results = await run_digest(
                self.engine, self.llm, self.indexer, self.space, self.config, now=now
            )
        except DigestBusyError:
            # `snaky digest`가 돌고 있다. 끝난 뒤 남은 것을 본다
            self.retry_at = now + timedelta(minutes=1)
            return True
        except Exception:
            logger.exception(
                tr(
                    "Discord 대화를 정리하다 오류가 났습니다",
                    "Something went wrong while digesting Discord messages",
                )
            )
            results, failed = [], True
        messages = sum(result.messages for result in results)
        if messages:
            logger.info(
                tr(
                    "Discord 메시지 %d건을 주제 %d개로 정리했습니다",
                    "Digested %d Discord messages into %d topics",
                ),
                messages,
                sum(result.topics for result in results),
                extra={"mark": "✓"},
            )
        failed = failed or any(result.error for result in results)
        self.attempts += 1
        if failed and self.attempts < MAX_ATTEMPTS:
            self.retry_at = now + RETRY_WAIT
            return True
        self.attempts, self.retry_at = 0, None
        async with self.engine.begin() as conn:
            await _finish_slot(conn, self.space, slot)
        return True


async def digest_loop(
    schedules: list[DigestSchedule],
    collected: asyncio.Event,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """꺼져 있던 동안의 메시지를 다 받은 뒤(`collected`)부터 예약대로 정리한다."""
    if not schedules:
        return
    await collected.wait()
    while True:
        for schedule in schedules:
            try:
                await schedule.tick(clock())
            except Exception:
                logger.exception(
                    tr(
                        "Discord 정리 예약을 확인하다 오류가 났습니다",
                        "Something went wrong with the Discord digest schedule",
                    )
                )
        upcoming = min(next_slot(s.config, clock()) for s in schedules)
        status.rest(
            STATUS,
            tr(
                f"연결됨 · 다음 정리 {upcoming:%H:%M}",
                f"connected · next digest {upcoming:%H:%M}",
            ),
        )
        # 컴퓨터가 잠들었다 깨도 늦지 않게 짧게 나눠 기다린다
        await asyncio.sleep(TICK_SECONDS)


__all__: list[str] = [
    "ChannelResult",
    "DigestBusyError",
    "DigestSchedule",
    "digest_loop",
    "run_digest",
]
