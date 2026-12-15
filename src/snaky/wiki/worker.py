"""ingest 작업을 한 번에 하나씩 소비하는 루프와 정기 승격 루프."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.collectors.github.loop import github_loop
from snaky.collectors.notion.loop import notion_loop
from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.llm import LLMClient
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.wiki.episodes import claim_next_job, finish_job, promote_due
from snaky.wiki.ingest import IngestPipeline

logger = logging.getLogger(__name__)


class RunOutcome(Protocol):
    """에피소드 처리 결과의 최소 형태."""

    @property
    def ok(self) -> bool: ...

    @property
    def errors(self) -> list[str]: ...


class EpisodeRunner(Protocol):
    """worker가 소비하는 ingest 파이프라인의 최소 인터페이스."""

    async def run_episode(self, episode_id: int) -> RunOutcome: ...


async def consume_once(engine: AsyncEngine, runner: EpisodeRunner) -> bool:
    """대기 job 하나를 잡아 처리하고 결과를 기록한다.

    처리할 job이 없으면 False를 반환한다. 처리했으면 True.
    """
    async with engine.begin() as conn:
        job = await claim_next_job(conn)
    if job is None:
        return False

    try:
        outcome = await runner.run_episode(job.episode_id)
    except Exception as exc:  # 예기치 못한 오류도 job 실패로 기록하고 계속한다
        logger.exception(
            "에피소드 처리 중 예기치 못한 오류: job_id=%s episode_id=%s",
            job.id,
            job.episode_id,
        )
        ok = False
        error: str | None = repr(exc)
    else:
        ok = outcome.ok
        error = "; ".join(outcome.errors) or None

    async with engine.begin() as conn:
        await finish_job(conn, job.id, ok=ok, error=error)
    return True


async def consume_loop(
    engine: AsyncEngine,
    runner: EpisodeRunner,
    stop: asyncio.Event,
    idle_seconds: float = 5.0,
) -> None:
    """stop이 설정될 때까지 job을 하나씩 소비한다.

    대기 job이 없으면 idle_seconds 동안 stop을 기다린다.
    """
    while not stop.is_set():
        if await consume_once(engine, runner):
            continue
        try:
            await asyncio.wait_for(stop.wait(), timeout=idle_seconds)
        except TimeoutError:
            pass


async def promote_loop(
    engine: AsyncEngine,
    stop: asyncio.Event,
    every: float = 30.0,
) -> None:
    """stop이 설정될 때까지 every 초마다 마감된 에피소드를 승격한다."""
    while not stop.is_set():
        try:
            async with engine.begin() as conn:
                await promote_due(conn, datetime.now(UTC))
        except Exception:
            logger.exception("에피소드 승격 중 오류")
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except TimeoutError:
            pass


async def run_worker(settings: Settings, stop: asyncio.Event) -> None:
    """GitHub·Notion 수집·에피소드 승격·ingest 소비 루프를 함께 돌린다.

    stop 이 설정되면 모든 루프가 끝나고 사용한 LLM 클라이언트와 DB 엔진을
    정리한다.
    """
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    try:
        pipeline = IngestPipeline(
            engine,
            llm,
            Searcher(engine, llm),
            Indexer(engine, llm),
            settings.wiki_root,
        )
        await asyncio.gather(
            github_loop(settings, stop),
            notion_loop(settings, stop),
            promote_loop(engine, stop),
            consume_loop(engine, pipeline, stop),
        )
    finally:
        await llm.aclose()
        await engine.dispose()
