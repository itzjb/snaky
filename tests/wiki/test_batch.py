"""묶음 정리 테스트: 계획 검사, 동시 작성, 실패 분리, 작업 잡기."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import openai
import pytest
from sqlalchemy import func, select, update

from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, episodes, jobs, wiki_changes
from snaky.core.types import Kind, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.wiki import batch as batch_module
from snaky.wiki import worker
from snaky.wiki.batch import BatchPipeline, PagePlan, Plan, check_plan, drop_dead_links
from snaky.wiki.episodes import claim_batch, touch_episode
from snaky.wiki.repo import WikiRepo

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
PATH_RE = re.compile(r"위키 페이지 `(.+?)`")
Reply = Callable[[str, str], str]


async def add_records(db: Any, count: int, *, lane: Any = "backfill") -> list[int]:
    ids = []
    for number in range(count):
        item, _ = await upsert_item(
            db,
            SourceItemIn(
                space="demo",
                source="notion",
                kind=Kind.PAGE,
                external_id=f"{lane}-{number}",
                url=f"https://notion.test/{lane}-{number}",
                author="alice",
                created_at=BASE,
                updated_at=BASE,
                title=f"필드 {number}",
                content="",
                metadata={"properties": {"이름": f"필드 {number}", "타입": f"BIGINT-{number}"}},
            ),
        )
        await touch_episode(db, item, lane, BASE, ready_now=True)
        ids.append(item.id)
    await db.commit()
    return ids


def page(path: str, ids: list[int], extra: str = "", omitted: Any = ()) -> str:
    refs = "\n".join(f"- 사실[^s{item_id}]" for item_id in ids)
    content = (
        f"---\ntitle: {path}\ntype: topic\nupdated: 2026-12-15\nsources: []\n---\n\n"
        f"# {path}\n\n{refs}\n{extra}\n"
    )
    return json.dumps({"content": content, "summary": "요약", "omitted": list(omitted)})


def make(db: Any, tmp_path: Path, reply: Reply) -> tuple[BatchPipeline, FakeLLM]:
    llm = FakeLLM(reply, dim=DIM)
    pipeline = BatchPipeline(
        db.engine, llm, Searcher(db.engine, llm), Indexer(db.engine, llm), tmp_path
    )
    return pipeline, llm


async def job_states(db: Any) -> dict[tuple[str, int], int]:
    rows = await db.execute(
        select(jobs.c.status, jobs.c.attempts, func.count()).group_by(
            jobs.c.status, jobs.c.attempts
        )
    )
    return {(status, attempts): count for status, attempts, count in rows}


async def test_batch_writes_each_page_once_and_finishes_jobs(db: Any, tmp_path: Path) -> None:
    ids = await add_records(db, 6)

    def reply(system: str, user: str) -> str:
        match = PATH_RE.search(user)
        if match is None:
            assert "타입: BIGINT-3" in user, "본문이 없는 DB 행은 속성이라도 보여야 한다"
            return json.dumps(
                {
                    "pages": [
                        {"path": "topics/a", "brief": "앞", "source_ids": ids[:3]},
                        {"path": "topics/b", "brief": "뒤", "source_ids": ids[3:5]},
                    ],
                    "skipped": [{"source_ids": [ids[5]], "reason": "빈 항목"}],
                }
            )
        return page(match[1], ids[:3] if match[1] == "topics/a" else ids[3:5])

    pipeline, llm = make(db, tmp_path, reply)

    assert await worker.consume_batch(db.engine, pipeline) is True

    assert len(llm.calls) == 3
    assert await job_states(db) == {("done", 0): 6}
    repo = WikiRepo(tmp_path / "demo")
    assert repo.list_pages() == ["overview", "topics/a", "topics/b"]
    assert "https://notion.test/backfill-0" in (repo.read("topics/a") or "")
    assert "[[topics/b]] — 요약" in (repo.read("index") or "")
    rows = (await db.execute(select(wiki_changes))).mappings().all()
    assert len(rows) == 5
    assert len({row["commit"] for row in rows}) == 1
    assert {tuple(row["pages"]) for row in rows} == {("topics/a",), ("topics/b",)}


async def test_only_records_of_failed_page_are_retried_alone(db: Any, tmp_path: Path) -> None:
    ids = await add_records(db, 5)

    def reply(system: str, user: str) -> str:
        match = PATH_RE.search(user)
        if match is None:
            return json.dumps(
                {
                    "pages": [
                        {"path": "topics/good", "source_ids": ids[:3]},
                        {"path": "topics/bad", "source_ids": ids[3:]},
                    ]
                }
            )
        if match[1] == "topics/bad":
            return page(match[1], [999999])
        return page(match[1], ids[:3], extra="[[topics/bad|나쁜 쪽]] 참고")

    pipeline, _ = make(db, tmp_path, reply)

    await worker.consume_batch(db.engine, pipeline)

    assert await job_states(db) == {("done", 0): 3, ("queued", 1): 2}
    text = WikiRepo(tmp_path / "demo").read("topics/good") or ""
    assert "나쁜 쪽 참고" in text and "[[topics/bad" not in text


async def test_unassigned_record_is_asked_again_then_left_for_single_run(
    db: Any, tmp_path: Path
) -> None:
    ids = await add_records(db, 5)
    plans: list[str] = []

    def reply(system: str, user: str) -> str:
        match = PATH_RE.search(user)
        if match is None:
            plans.append(user)
            return json.dumps({"pages": [{"path": "topics/a", "source_ids": ids[:4]}]})
        return page(match[1], ids[:4])

    pipeline, _ = make(db, tmp_path, reply)

    await worker.consume_batch(db.engine, pipeline)

    assert len(plans) == 2
    assert f"skipped 에도 없는 원본: s{ids[4]}" in plans[1]
    assert await job_states(db) == {("done", 0): 4, ("queued", 1): 1}


async def test_uncited_record_keeps_its_reason(db: Any, tmp_path: Path) -> None:
    ids = await add_records(db, 5)
    calls = 0

    def reply(system: str, user: str) -> str:
        nonlocal calls
        if PATH_RE.search(user) is None:
            return json.dumps({"pages": [{"path": "topics/a", "source_ids": ids}]})
        calls += 1
        omitted = [{"source_id": ids[4], "reason": "중복"}] if calls == 2 else []
        return page("topics/a", ids[:4], omitted=omitted)

    pipeline, _ = make(db, tmp_path, reply)
    episode_ids = list((await db.execute(select(episodes.c.id))).scalars())

    result = await pipeline.run_batch("demo", episode_ids)

    assert calls == 2
    assert result.failed == {}
    assert result.omitted == {ids[4]: "중복"}


async def test_connection_failure_delays_without_counting_attempt(
    db: Any, tmp_path: Path
) -> None:
    await add_records(db, 5)

    def reply(system: str, user: str) -> str:
        raise ConnectionError("끊김")

    pipeline, _ = make(db, tmp_path, reply)

    assert await worker.consume_batch(db.engine, pipeline) is True
    assert await job_states(db) == {("queued", 0): 5}
    assert await worker.consume_batch(db.engine, pipeline) is False


@pytest.mark.parametrize("error", ["status", "connection"])
async def test_embedding_failure_does_not_rewrite_the_wiki(
    db: Any, tmp_path: Path, error: str
) -> None:
    ids = await add_records(db, 5)

    def reply(system: str, user: str) -> str:
        match = PATH_RE.search(user)
        if match is None:
            return json.dumps({"pages": [{"path": "topics/a", "source_ids": ids}]})
        return page(match[1], ids)

    pipeline, llm = make(db, tmp_path, reply)

    async def broken(texts: list[str]) -> list[list[float]]:
        request = httpx.Request("POST", "http://llm.test")
        if error == "connection":
            raise openai.APIConnectionError(request=request)
        response = httpx.Response(500, request=request)
        raise openai.InternalServerError("NaN", response=response, body=None)

    llm.embed = broken  # type: ignore[method-assign]

    assert await worker.consume_batch(db.engine, pipeline) is True

    assert await job_states(db) == {("done", 0): 5}
    assert len(llm.calls) == 2
    assert await worker.consume_batch(db.engine, pipeline) is False


async def test_unreadable_plan_falls_back_to_single_runs(db: Any, tmp_path: Path) -> None:
    await add_records(db, 5)
    pipeline, _ = make(db, tmp_path, lambda system, user: "JSON 아님")

    await worker.consume_batch(db.engine, pipeline)

    assert await job_states(db) == {("queued", 1): 5}
    assert await worker.consume_batch(db.engine, pipeline) is False


async def test_rate_limit_waits_and_retries(
    db: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(batch_module, "RATE_LIMIT_WAITS", (0.0, 0.0))
    pipeline, _ = make(db, tmp_path, lambda system, user: "{}")
    tries = 0

    async def request() -> str:
        nonlocal tries
        tries += 1
        if tries < 3:
            response = httpx.Response(429, request=httpx.Request("POST", "http://llm.test"))
            raise openai.RateLimitError("느리게", response=response, body=None)
        return "ok"

    assert await pipeline._call(request) == "ok"


@pytest.mark.parametrize(
    ("backfill", "live", "expected"), [(4, 0, 0), (5, 0, 5), (6, 2, 0), (6, 5, 5)]
)
async def test_claim_batch_size_and_lane(
    db: Any, backfill: int, live: int, expected: int
) -> None:
    await add_records(db, backfill)
    await add_records(db, live, lane="live")

    batch = await claim_batch(db, minimum=5, max_jobs=100, max_chars=1000)

    assert len(batch) == expected
    assert {job.lane for job in batch} <= {"live" if live else "backfill"}


async def test_claim_batch_skips_jobs_not_due(db: Any) -> None:
    await add_records(db, 5)
    await db.execute(update(jobs).values(due_at=func.now() + timedelta(minutes=1)))
    assert await claim_batch(db, minimum=5, max_jobs=100, max_chars=1000) == []


def test_check_plan_reports_crowded_and_bad_pages() -> None:
    plan = Plan(
        pages=[
            PagePlan(path="topics/big.md", source_ids=list(range(30))),
            PagePlan(path="../secret", source_ids=[1]),
        ]
    )
    errors = check_plan(plan, {*range(30), 99})
    assert any("s99" in error for error in errors)
    assert any("topics/big 에 원본이 30개" in error for error in errors)
    assert any("../secret" in error for error in errors)


def test_drop_dead_links_keeps_text() -> None:
    assert drop_dead_links("[[a]] [[b|비]] [[c]]", {"a"}) == "[[a]] 비 c"
