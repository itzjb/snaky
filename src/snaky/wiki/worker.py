"""ingest 작업을 한 번에 하나씩 소비하는 루프와 정기 승격 루프."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from snaky.collectors.github.loop import github_loop
from snaky.collectors.notion.loop import notion_loop
from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.llm import LLMClient, LLMOutputError
from snaky.core.tables import jobs
from snaky.i18n import tr
from snaky.progress import status, ticking
from snaky.search.indexer import Indexer, index_loop
from snaky.search.searcher import Searcher
from snaky.wiki.batch import BatchPipeline, BatchResult
from snaky.wiki.episodes import (
    claim_batch,
    claim_next_job,
    finish_job,
    promote_due,
    release_jobs,
    requeue_interrupted,
)

logger = logging.getLogger(__name__)


def status_name() -> str:
    """진행 화면에서 이 작업을 가리키는 이름."""
    return tr("위키", "Wiki")


# 이만큼 밀리면 하나씩 하지 않고 묶어서 정리한다
BATCH_MIN = 5
BATCH_MAX = 100
# 편집장이 한 번에 읽을 본문 길이
BATCH_CHARS = 60_000
# 실패가 이어지면 기다리는 시간을 두 배씩 늘린다. 다시 할 때마다 LLM 비용이 든다
RETRY_DELAY = timedelta(minutes=1)
RETRY_DELAY_MAX = timedelta(minutes=30)


class RunOutcome(Protocol):
    """에피소드 처리 결과의 최소 형태."""

    @property
    def ok(self) -> bool: ...

    @property
    def errors(self) -> list[str]: ...


class EpisodeRunner(Protocol):
    """worker가 소비하는 ingest 파이프라인의 최소 인터페이스."""

    async def run_episode(self, episode_id: int) -> RunOutcome: ...


class BatchRunner(EpisodeRunner, Protocol):
    """밀린 기록을 묶어서도 처리할 수 있는 파이프라인."""

    async def run_batch(
        self, space: str, episode_ids: list[int], report: Callable[[str], None]
    ) -> BatchResult: ...


@dataclass
class _Pace:
    """이번 실행에서 기록 하나에 걸린 평균 시간으로 남은 시간을 어림한다."""

    handled: int = 0
    seconds: float = 0.0

    def text(self, waiting: int) -> str:
        parts = [tr("정리 중", "writing")]
        if waiting:
            parts.append(tr(f"{waiting:,}건 남음", f"{waiting:,} left"))
            if self.handled:
                minutes = round(self.seconds / self.handled * waiting / 60)
                parts.append(tr(f"약 {max(1, minutes):,}분", f"about {max(1, minutes):,} min"))
        return " · ".join(parts)


@dataclass
class _Retry:
    """묶음이 연달아 실패한 횟수로 다음 시도까지 기다릴 시간을 정한다."""

    failures: int = 0

    def next_delay(self) -> timedelta:
        delay = min(RETRY_DELAY * 2 ** min(self.failures, 10), RETRY_DELAY_MAX)
        self.failures += 1
        return delay


async def _waiting_jobs(conn: AsyncConnection) -> int:
    result = await conn.execute(
        select(func.count()).select_from(jobs).where(jobs.c.status == "queued")
    )
    return int(result.scalar_one())


async def consume_once(
    engine: AsyncEngine, runner: EpisodeRunner, pace: _Pace | None = None
) -> bool:
    """대기 job 하나를 잡아 처리하고 결과를 기록한다.

    처리할 job이 없으면 False를 반환한다. 처리했으면 True.
    """
    async with engine.begin() as conn:
        job = await claim_next_job(conn)
        waiting = await _waiting_jobs(conn) if job is not None else 0
    if job is None:
        return False

    # 정리하는 동안에도 할 일이 늘 수 있어 퍼센트 대신 남은 개수를 보여 준다
    pace = pace or _Pace()
    started = time.monotonic()
    try:
        async with ticking(status_name(), lambda: pace.text(waiting)):
            outcome = await runner.run_episode(job.episode_id)
    except Exception as exc:  # 예기치 못한 오류도 job 실패로 기록하고 계속한다
        logger.exception(
            tr(
                "기록 묶음 %d번을 정리하다 오류가 났습니다 (작업 %d)",
                "Something went wrong with record group %d (job %d)",
            ),
            job.episode_id,
            job.id,
        )
        ok = False
        error: str | None = repr(exc)
    else:
        ok = outcome.ok
        error = "; ".join(outcome.errors) or None
        if not ok:
            logger.warning(
                tr(
                    "기록 1건을 정리하지 못했습니다: %s",
                    "Could not process 1 record: %s",
                ),
                (error or "")[:200],
            )
    pace.handled += 1
    pace.seconds += time.monotonic() - started

    async with engine.begin() as conn:
        await finish_job(conn, job.id, ok=ok, error=error)
    return True


async def consume_batch(
    engine: AsyncEngine, runner: BatchRunner, retry: _Retry | None = None
) -> bool:
    """밀린 job을 묶어서 처리한다. 묶을 만큼 없으면 False를 반환한다."""
    async with engine.begin() as conn:
        batch = await claim_batch(
            conn, minimum=BATCH_MIN, max_jobs=BATCH_MAX, max_chars=BATCH_CHARS
        )
    if not batch:
        return False

    retry = retry or _Retry()
    stage = tr("준비 중", "starting")

    def report(text: str) -> None:
        nonlocal stage
        stage = text

    started = time.monotonic()
    try:
        async with ticking(status_name(), lambda: stage):
            result = await runner.run_batch(
                batch[0].space, [job.episode_id for job in batch], report
            )
    except LLMOutputError as exc:
        # 편집장이 계획을 내지 못했다. 같은 묶음을 또 시키지 말고 하나씩 처리하게 한다
        logger.warning(
            tr(
                "기록 %d건을 묶지 못해 하나씩 정리합니다: %s",
                "Could not process %d records together, so doing them one by one: %s",
            ),
            len(batch),
            exc,
        )
        result = BatchResult(failed={job.episode_id: str(exc) for job in batch})
    except Exception:
        delay = retry.next_delay()
        logger.exception(
            tr(
                "기록 %d건을 정리하지 못해 %d분 뒤 다시 시도합니다",
                "Could not process %d records, trying again in %d minutes",
            ),
            len(batch),
            delay.total_seconds() // 60,
        )
        async with engine.begin() as conn:
            await release_jobs(conn, batch, delay)
        return True
    retry.failures = 0

    async with engine.begin() as conn:
        for job in batch:
            error = result.failed.get(job.episode_id)
            await finish_job(conn, job.id, ok=error is None, error=error)
    logger.info(
        tr(
            "기록 %d건을 페이지 %d개로 정리했습니다 (%.0f초)",
            "Wrote %d records into %d pages (%.0f seconds)",
        ),
        len(batch) - len(result.failed),
        len(result.pages),
        time.monotonic() - started,
        extra={"mark": "✓"},
    )
    if result.failed:
        logger.warning(
            tr(
                "기록 %d건은 하나씩 다시 정리합니다",
                "%d records will be processed one by one",
            ),
            len(result.failed),
        )
    if result.omitted:
        logger.info(
            tr(
                "위키에 쓰지 않은 원본 %d건",
                "%d sources were not used in the wiki",
            ),
            len(result.omitted),
        )
        for item_id, reason in sorted(result.omitted.items()):
            logger.debug(tr("쓰지 않은 원본 s%d: %s", "Unused source s%d: %s"), item_id, reason)
    return True


async def consume_loop(
    engine: AsyncEngine,
    runner: EpisodeRunner | BatchRunner,
    stop: asyncio.Event,
    idle_seconds: float = 5.0,
) -> None:
    """stop이 설정될 때까지 job을 소비한다. 많이 밀렸으면 묶어서, 아니면 하나씩.

    대기 job이 없으면 idle_seconds 동안 stop을 기다린다.
    """
    pace = _Pace()
    retry = _Retry()
    while not stop.is_set():
        if isinstance(runner, BatchPipeline) and await consume_batch(engine, runner, retry):
            continue
        if await consume_once(engine, runner, pace):
            continue
        if pace.handled:
            logger.info(
                tr(
                    "밀린 기록 %d건을 처리했습니다",
                    "Processed %d queued records",
                ),
                pace.handled,
                extra={"mark": "✓"},
            )
            pace = _Pace()
        status.rest(status_name(), tr("새 기록을 기다리는 중", "waiting for new records"))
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
            logger.exception(
                tr(
                    "정리할 기록을 고르다 오류가 났습니다",
                    "Something went wrong while choosing records",
                )
            )
        try:
            await asyncio.wait_for(stop.wait(), timeout=every)
        except TimeoutError:
            pass


async def resume_interrupted(engine: AsyncEngine) -> None:
    """지난 실행이 처리하다 만 기록을 대기열로 되돌린다."""
    async with engine.begin() as conn:
        count = await requeue_interrupted(conn)
    if count:
        logger.info(
            tr(
                "지난번에 끊긴 기록 %d건을 다시 정리합니다",
                "Continuing %d records from the last run",
            ),
            count,
            extra={"mark": "↻"},
        )


async def run_worker(settings: Settings, stop: asyncio.Event) -> None:
    """GitHub·Notion 수집·에피소드 승격·ingest 소비·색인 보충 루프를 함께 돌린다.

    stop 이 설정되면 모든 루프가 끝나고 사용한 LLM 클라이언트와 DB 엔진을
    정리한다.
    """
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    try:
        await resume_interrupted(engine)
        indexer = Indexer(engine, llm)
        pipeline = BatchPipeline(
            engine,
            llm,
            Searcher(engine, llm),
            indexer,
            settings.wiki_root,
        )
        await asyncio.gather(
            github_loop(settings, stop),
            notion_loop(settings, stop),
            promote_loop(engine, stop),
            consume_loop(engine, pipeline, stop),
            index_loop(indexer, stop),
        )
    finally:
        await llm.aclose()
        await engine.dispose()
