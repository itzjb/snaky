"""Discord 정리: 나누기, 근거 검사, 중복 방지, 실패 뒤 재시도, 예약."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select, text

from snaky.config import DiscordSpace
from snaky.core.items import get_items, upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.migrate import upgrade_database
from snaky.core.tables import DIM, chunks, episodes, items, jobs
from snaky.core.types import Kind, SourceItem, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.wiki import digest as digest_module
from snaky.wiki.digest import (
    DigestBusyError,
    DigestSchedule,
    digest_loop,
    last_slot,
    next_slot,
    run_digest,
    settled,
    windows,
)

KST = ZoneInfo("Asia/Seoul")
CONFIG = DiscordSpace(guild_id=1, channels=["일반", "서버"])
NOON = datetime(2026, 12, 15, 12, 0, tzinfo=KST)
THREE = datetime(2026, 12, 15, 15, 0, tzinfo=KST)
LINE_RE = re.compile(r"^\[(\d+)\]", re.MULTILINE)


async def say(
    db: Any,
    number: int,
    content: str,
    at: datetime = NOON,
    *,
    channel: str = "일반",
    thread: int | None = None,
    excluded: bool = False,
    reply_to: int | None = None,
) -> int:
    channel_id = {"일반": 10, "서버": 20}[channel]
    item, _ = await upsert_item(
        db,
        SourceItemIn(
            space="demo",
            source="discord",
            kind=Kind.MESSAGE,
            external_id=f"{channel_id}/{number}",
            url=f"https://discord.test/{number}",
            author="민수" if number % 2 else "지원",
            created_at=at,
            updated_at=at,
            parent_external_id=str(thread) if thread else None,
            content=content,
            metadata={
                "channel_id": channel_id,
                "channel_name": channel,
                "thread_id": thread,
                "reply_to": reply_to,
                "attachments": [],
            },
            ingest_excluded=excluded,
        ),
    )
    await db.commit()
    return item.id


def topic(ids: list[int], title: str = "워크숍 장소", **extra: Any) -> dict[str, Any]:
    return {"title": title, "summary": "산속 펜션으로 정했다.", "message_ids": ids, **extra}


def every_message(system: str, user: str) -> str:
    """대화에 나온 메시지를 모두 한 주제로 묶는다."""
    found = [int(number) for number in LINE_RE.findall(user)]
    return json.dumps({"topics": [topic(found, flow=["민수가 물었다", "지원이 답했다"])]})


def tools(db: Any, reply: Any = every_message) -> tuple[FakeLLM, Indexer]:
    llm = FakeLLM(reply, dim=DIM)
    return llm, Indexer(db.engine, llm)


async def digests(db: Any) -> list[Any]:
    rows = await db.execute(select(items).where(items.c.kind == "digest").order_by(items.c.id))
    found = list(rows.mappings())
    await db.rollback()
    return found


async def test_conversation_becomes_one_searchable_digest(db: Any) -> None:
    first = await say(db, 1, "이번 워크숍 장소 여기로 할까")
    second = await say(db, 2, "바다 쪽은 예약이 다 찼대", NOON + timedelta(minutes=1))
    third = await say(db, 3, "그걸로 ㄱㄱ", NOON + timedelta(minutes=2), reply_to=2)
    await say(db, 4, "@snaky 회의가 언제야?", excluded=True)
    llm, indexer = tools(db)

    results = await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)

    assert [(r.channel, r.messages, r.topics, r.error) for r in results] == [("일반", 3, 1, "")]
    prompt = llm.calls[0][1]
    assert f"[{third}] 2026-12-15 12:02 민수 ({second}번에 답장): 그걸로 ㄱㄱ" in prompt
    assert "회의가 언제야" not in prompt
    (saved,) = await digests(db)
    assert saved["title"] == "워크숍 장소 (#일반 2026-12-15)"
    assert saved["content"] == (
        "산속 펜션으로 정했다.\n\n흐름:\n- 민수가 물었다\n- 지원이 답했다"
    )
    assert saved["url"] == "https://discord.test/1"
    assert saved["metadata"]["message_ids"] == [first, second, third]
    owners = (await db.execute(select(chunks.c.owner_ref))).scalars().all()
    assert owners == [f"s{saved['id']}"], "메시지 한 건은 색인하지 않는다"
    queued = (await db.execute(select(episodes.c.item_ids, episodes.c.status))).all()
    assert queued == [([saved["id"]], "ready")]
    await db.rollback()
    hits = await Searcher(db.engine, llm).search("demo", "워크숍 장소", limit=5)
    assert [hit.title for hit in hits] == [saved["title"]]

    assert await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE) == []
    await say(db, 2, "고친 말", NOON + timedelta(minutes=1))
    assert await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE) == []


async def test_small_talk_and_unsupported_topics_are_dropped(db: Any) -> None:
    real = await say(db, 1, "배포는 금요일")
    llm, indexer = tools(
        db,
        lambda system, user: json.dumps(
            {"topics": [topic([999999], "지어낸 얘기"), topic([real, 999999], "배포 일정")]}
        ),
    )
    await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)
    (saved,) = await digests(db)
    assert saved["title"].startswith("배포 일정")
    assert saved["metadata"]["message_ids"] == [real]

    await say(db, 5, "ㅋㅋㅋ", NOON + timedelta(minutes=30))
    quiet, indexer = tools(db, lambda system, user: '{"topics": []}')
    (result,) = await run_digest(db.engine, quiet, indexer, "demo", CONFIG, now=THREE)
    assert (result.messages, result.topics) == (1, 0)
    assert "배포 일정" in quiet.calls[0][1], "최근 정리를 맥락으로 준다"
    assert await run_digest(db.engine, quiet, indexer, "demo", CONFIG, now=THREE) == []


async def test_failed_channel_is_kept_for_next_time(db: Any, caplog: Any) -> None:
    await say(db, 1, "비밀 이야기")
    await say(db, 2, "서버 얘기", channel="서버")

    def reply(system: str, user: str) -> str:
        return "JSON 아님" if "#일반" in user else every_message(system, user)

    llm, indexer = tools(db, reply)
    results = await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)
    assert {r.channel: bool(r.error) for r in results} == {"일반": True, "서버": False}
    assert "비밀" not in caplog.text

    llm, indexer = tools(db)
    (retried,) = await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)
    assert (retried.channel, retried.topics) == ("일반", 1)
    assert len(await digests(db)) == 2


async def test_threads_are_shown_apart_within_their_channel(db: Any) -> None:
    await say(db, 1, "본 채널")
    await say(db, 2, "스레드 말", thread=77)
    await say(db, 3, "본 채널 이어서", NOON + timedelta(minutes=1))
    llm, indexer = tools(db)

    await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)

    assert len(llm.calls) == 1
    talk = llm.calls[0][1].split("## 대화")[1]
    assert talk.index("본 채널 이어서") < talk.index("### 스레드") < talk.index("스레드 말")


async def test_second_run_is_refused_while_one_is_working(db: Any) -> None:
    llm, indexer = tools(db)
    async with db.engine.connect() as other:
        await other.execute(text("SELECT pg_advisory_lock(hashtext('snaky-digest:demo'))"))
        with pytest.raises(DigestBusyError):
            await run_digest(db.engine, llm, indexer, "demo", CONFIG)
        await other.execute(text("SELECT pg_advisory_unlock(hashtext('snaky-digest:demo'))"))


def at(*minutes: int, base: datetime = NOON, size: int = 10) -> list[SourceItem]:
    return [
        SourceItem(
            id=number,
            version=1,
            deleted=False,
            space="demo",
            source="discord",
            kind=Kind.MESSAGE,
            external_id=f"10/{number}",
            url="u",
            created_at=base + timedelta(minutes=minute),
            updated_at=base,
            content="가" * size,
        )
        for number, minute in enumerate(minutes, start=1)
    ]


def test_ongoing_talk_waits_for_next_time_but_only_once() -> None:
    early = NOON - timedelta(hours=12)
    talk = at(0, 5, 100, 105)

    def count(now_minute: int, overdue: datetime = early) -> int:
        return len(settled(talk, NOON + timedelta(minutes=now_minute), overdue))

    assert count(120) == 4, "끝난 대화는 모두"
    assert count(106) == 2, "이어지는 대화는 시작한 곳에서 끊는다"
    assert len(settled(at(0, 5, 9), NOON + timedelta(minutes=10), early)) == 0
    assert count(106, NOON + timedelta(minutes=103)) == 3, "전에 한 번 미룬 것은 더 미루지 않는다"


def test_windows_pack_quiet_days_and_split_long_ones() -> None:
    day = 24 * 60
    assert len(windows(at(0, day, 2 * day), CONFIG)) == 1
    assert len(windows(at(0, day, 2 * day, size=9000), CONFIG)) == 3
    # 오후 3시~새벽 3시는 자정을 넘어도 한 묶음이다
    evening = NOON.replace(hour=20)
    assert len(windows(at(0, 6 * 60, base=evening, size=9000), CONFIG)) == 1
    long_day = at(0, 1, 2, 60, 61, 62, 63, size=12_000)
    split = windows(long_day, CONFIG)
    assert [len(window) for window in split] == [3, 4]


def test_slots_follow_korean_time() -> None:
    now = datetime(2026, 12, 15, 17, 59, tzinfo=UTC)  # 한국은 16일 02:59
    assert last_slot(CONFIG, now) == datetime(2026, 12, 15, 15, 0, tzinfo=KST)
    assert next_slot(CONFIG, now) == datetime(2026, 12, 16, 3, 0, tzinfo=KST)


@pytest.mark.parametrize(
    "bad", [{"digest_times": ["25:00"]}, {"digest_times": []}, {"timezone": "서울"}]
)
def test_bad_schedule_is_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DiscordSpace.model_validate({"guild_id": 1, "channels": [], **bad})


async def test_schedule_runs_once_per_slot_and_catches_up(db: Any) -> None:
    await say(db, 1, "하나", NOON)
    llm, indexer = tools(db)
    schedule = DigestSchedule(db.engine, llm, indexer, "demo", CONFIG)

    assert await schedule.tick(THREE) is True
    assert await schedule.tick(THREE + timedelta(hours=1)) is False
    await say(db, 2, "둘", THREE + timedelta(hours=1))
    # 새벽 3시에 꺼져 있다가 8시에 켰다
    restarted = DigestSchedule(db.engine, llm, indexer, "demo", CONFIG)
    assert await restarted.tick(THREE + timedelta(hours=17)) is True
    assert len(await digests(db)) == 2


async def test_schedule_retries_after_failure_then_gives_up_until_next_slot(db: Any) -> None:
    await say(db, 1, "하나")
    llm, indexer = tools(db, lambda system, user: "JSON 아님")
    schedule = DigestSchedule(db.engine, llm, indexer, "demo", CONFIG)

    tried = [await schedule.tick(THREE + timedelta(minutes=10 * step)) for step in range(12)]

    assert [step for step, ran in enumerate(tried) if ran] == [0, 3, 6]
    schedule.llm, schedule.indexer = tools(db)
    assert await schedule.tick(THREE + timedelta(hours=12)) is True
    assert len(await digests(db)) == 1


async def test_loop_waits_until_missed_messages_arrive(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(digest_module, "TICK_SECONDS", 0.01)
    await say(db, 1, "하나")
    llm, indexer = tools(db)
    collected = asyncio.Event()
    schedule = DigestSchedule(db.engine, llm, indexer, "demo", CONFIG)
    task = asyncio.create_task(digest_loop([schedule], collected, lambda: THREE))
    try:
        await asyncio.sleep(0.05)
        assert llm.calls == []
        collected.set()
        async with asyncio.timeout(5):
            while not await digests(db):
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
    assert len(llm.calls) == 1


async def test_reindex_leaves_single_messages_out(db: Any) -> None:
    await say(db, 1, "하나")
    llm, indexer = tools(db)
    await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)
    (saved,) = await digests(db)

    assert await indexer.reindex({}, DIM) == (1, 0)

    assert (await db.execute(select(chunks.c.owner_ref))).scalars().all() == [f"s{saved['id']}"]


async def test_long_digest_keeps_title_on_every_chunk(db: Any) -> None:
    message = await say(db, 1, "하나")
    llm, indexer = tools(
        db,
        lambda system, user: json.dumps(
            {"topics": [topic([message], flow=["가" * 300 for _ in range(8)])]}
        ),
    )
    await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)

    texts = (await db.execute(select(chunks.c.text))).scalars().all()
    assert len(texts) > 1
    assert all(part.startswith("워크숍 장소 (#일반") and len(part) <= 1200 for part in texts)


async def test_upgrade_drops_single_message_index_but_keeps_messages(
    db: Any, migrated_schema: str
) -> None:
    message = await say(db, 1, "옛 방식으로 색인한 말")
    _, indexer = tools(db)
    (item,) = await get_items(db, [message])
    await indexer.index_item(item)
    await indexer.index_page("demo", "topics/a", "위키")
    await db.execute(
        text(
            "INSERT INTO episodes (space, key, revision, source, lane, episode_at, started_at,"
            " last_item_at, status, item_ids) VALUES"
            " ('demo', 'discord:10', 1, 'discord', 'live', now(), now(), now(), 'ready', '{1}'),"
            " ('demo', 'notion:1', 1, 'notion', 'live', now(), now(), now(), 'ready', '{2}')"
        )
    )
    await db.execute(
        text(
            "INSERT INTO jobs (space, kind, lane, payload) SELECT 'demo', 'ingest', 'live',"
            " jsonb_build_object('episode_id', id) FROM episodes"
        )
    )
    await db.execute(text("ALTER TABLE items DROP COLUMN digested"))
    await db.execute(text("UPDATE alembic_version SET version_num = '0003'"))
    await db.commit()

    url = db.engine.url.render_as_string(hide_password=False)
    await asyncio.to_thread(upgrade_database, url, migrated_schema)

    assert (await db.execute(select(chunks.c.owner_ref))).scalars().all() == ["topics/a"]
    assert (await db.execute(select(episodes.c.source))).scalars().all() == ["notion"]
    assert await db.scalar(select(func.count()).select_from(jobs)) == 1
    await db.commit()
    llm, indexer = tools(db)
    (result,) = await run_digest(db.engine, llm, indexer, "demo", CONFIG, now=THREE)
    assert result.messages == 1
