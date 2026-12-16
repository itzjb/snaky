"""GitHub 폴링 수집 루프와 레포 단위 동기화.

scope(`pulls`, `issues`, `discussions`, `commits`, `tree`)마다 커서를 따로 둔다.
커서가 없으면 `backfill`, 있으면 `live` 줄로 처리한다. scope 하나의 저장·에피소드
연결·커서 갱신은 한 트랜잭션으로 커밋한 뒤, 그 scope 에서 바뀐 항목만 색인한다.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.collectors.github.client import GitHubClient
from snaky.collectors.github.convert import (
    SOURCE,
    commit_to_item,
    discussion_to_items,
    file_to_item,
    issue_to_items,
    pr_to_items,
)
from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.items import latest, upsert_item
from snaky.core.llm import LLMClient
from snaky.core.tables import cursors
from snaky.core.types import Lane, SourceItem, SourceItemIn
from snaky.i18n import tr
from snaky.progress import status
from snaky.search.indexer import Indexer
from snaky.wiki.episodes import touch_episode

POLL_SECONDS = 300
STATUS = "GitHub"

log = logging.getLogger(__name__)


class SyncStats(BaseModel):
    """레포 한 번 동기화의 결과."""

    new_items: int = 0
    episodes_touched: int = 0


@dataclass
class _Progress:
    """scope 하나를 처리하며 모은 결과."""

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


def _required_time(value: str) -> datetime:
    parsed = _time(value)
    if parsed is None:
        raise ValueError(tr("시각 값이 없다", "missing time value"))
    return parsed


async def _cursor_value(conn: AsyncConnection, space: str, scope: str) -> str | None:
    result = await conn.execute(
        select(cursors.c.value).where(
            cursors.c.space == space,
            cursors.c.source == SOURCE,
            cursors.c.scope == scope,
        )
    )
    return result.scalar_one_or_none()


async def _lane_and_since(
    conn: AsyncConnection, space: str, scope: str
) -> tuple[Lane, datetime | None]:
    value = await _cursor_value(conn, space, scope)
    if value is None:
        return "backfill", None
    return "live", _time(value)


async def _set_cursor(
    conn: AsyncConnection, space: str, scope: str, value: datetime
) -> None:
    statement = pg_insert(cursors).values(
        space=space,
        source=SOURCE,
        scope=scope,
        value=value.isoformat(),
    )
    statement = statement.on_conflict_do_update(
        index_elements=[cursors.c.space, cursors.c.source, cursors.c.scope],
        set_={"value": statement.excluded.value, "updated_at": func.now()},
    )
    await conn.execute(statement)


async def _store(
    conn: AsyncConnection,
    item_in: SourceItemIn,
    progress: _Progress,
    lane: Lane,
    episode_at: datetime,
    final: bool,
) -> None:
    """항목을 저장하고, 바뀌었을 때만 에피소드에 붙인다."""
    item, changed = await upsert_item(conn, item_in)
    if not changed:
        return
    progress.new_items += 1
    progress.changed.append(item)
    progress.episode_ids.add(
        await touch_episode(conn, item, lane, episode_at, ready_now=True, final=final)
    )


def _short(repo: str) -> str:
    return repo.rpartition("/")[2]


async def _sync_pulls(
    conn: AsyncConnection,
    client: GitHubClient,
    space: str,
    repo: str,
    lane: Lane,
    since: datetime | None,
) -> _Progress:
    progress = _Progress()
    seen = 0
    async for pr in client.list_pulls(repo, since):
        number = int(pr["number"])
        seen += 1
        status.update(STATUS, tr(f"{_short(repo)} PR {seen:,}개", f"{_short(repo)} PRs {seen:,}"))
        reviews, review_comments, comments, commits = await client.pull_details(repo, number)
        merged_at = _time(pr.get("merged_at"))
        closed_at = _time(pr.get("closed_at"))
        final = merged_at is not None or closed_at is not None
        episode_at = merged_at or closed_at or _required_time(pr["updated_at"])
        for item_in in pr_to_items(
            space, repo, pr, reviews, review_comments, comments, commits
        ):
            await _store(conn, item_in, progress, lane, episode_at, final)
        progress.keep(_required_time(pr["updated_at"]))
    return progress


async def _sync_issues(
    conn: AsyncConnection,
    client: GitHubClient,
    space: str,
    repo: str,
    lane: Lane,
    since: datetime | None,
) -> _Progress:
    progress = _Progress()
    seen = 0
    async for issue in client.list_issues(repo, since):
        number = int(issue["number"])
        seen += 1
        status.update(
            STATUS,
            tr(
                f"{_short(repo)} 이슈 {seen:,}개",
                f"{_short(repo)} issues {seen:,}",
            ),
        )
        comments = await client.issue_comments(repo, number)
        closed_at = _time(issue.get("closed_at"))
        final = closed_at is not None
        episode_at = closed_at or _required_time(issue["updated_at"])
        for item_in in issue_to_items(space, repo, issue, comments):
            await _store(conn, item_in, progress, lane, episode_at, final)
        progress.keep(_required_time(issue["updated_at"]))
    return progress


async def _sync_discussions(
    conn: AsyncConnection,
    client: GitHubClient,
    space: str,
    repo: str,
    lane: Lane,
    since: datetime | None,
) -> _Progress:
    progress = _Progress()
    async for node in client.list_discussions(repo, since):
        episode_at = _required_time(node["updatedAt"])
        for item_in in discussion_to_items(space, repo, node):
            await _store(conn, item_in, progress, lane, episode_at, final=False)
        progress.keep(episode_at)
    return progress


async def _sync_commits(
    conn: AsyncConnection,
    client: GitHubClient,
    space: str,
    repo: str,
    lane: Lane,
    since: datetime | None,
) -> _Progress:
    progress = _Progress()
    async for commit in client.list_commits(repo, since):
        item_in = commit_to_item(space, repo, commit, None)
        commit_data = commit.get("commit") or {}
        committer_date = (commit_data.get("committer") or {}).get("date")
        author_date = (commit_data.get("author") or {}).get("date")
        commit_at = _time(committer_date) or _time(author_date) or item_in.created_at
        progress.keep(commit_at)

        # PR 단계에서 metadata.pr 로 저장한 커밋을 덮어쓰지 않는다.
        if await latest(conn, space, SOURCE, item_in.external_id) is not None:
            continue
        await _store(conn, item_in, progress, lane, commit_at, final=False)
    return progress


async def _sync_tree(
    conn: AsyncConnection,
    client: GitHubClient,
    space: str,
    repo: str,
    lane: Lane,
    now: datetime,
) -> _Progress:
    progress = _Progress()
    entries = await client.tree(repo, "HEAD")
    for number, (path, sha) in enumerate(entries):
        current = await latest(conn, space, SOURCE, f"{repo}:{path}")
        if current is not None and current.metadata.get("sha") == sha:
            continue
        status.update(
            STATUS,
            tr(
                f"{_short(repo)} 파일",
                f"{_short(repo)} files",
            ),
            number,
            len(entries),
        )
        text = await client.file_text(repo, path, "HEAD")
        if text is None:
            continue
        item_in = file_to_item(space, repo, path, sha, text, "HEAD")
        await _store(conn, item_in, progress, lane, now, final=False)
    return progress


async def _commit_and_index(
    conn: AsyncConnection,
    indexer: Indexer,
    space: str,
    scope: str,
    progress: _Progress,
    cursor_at: datetime | None,
) -> None:
    if cursor_at is not None:
        await _set_cursor(conn, space, scope, cursor_at)
    await conn.commit()
    for number, item in enumerate(progress.changed):
        status.update(STATUS, tr("색인 중", "indexing"), number, len(progress.changed))
        await indexer.index_item(item)


def _scope_cursor(progress: _Progress, lane: Lane, now: datetime) -> datetime | None:
    """scope 커서로 쓸 시각을 고른다.

    본 항목이 있으면 그중 가장 큰 시각. 없더라도 기존 커서가 없던(backfill)
    scope라면 `now`를 기록해 다음 동기화부터 live로 넘긴다. 커서가 있던
    scope는 그대로 둔다.
    """
    if progress.max_time is not None:
        return progress.max_time
    if lane == "backfill":
        return now
    return None


async def sync_repo(
    conn: AsyncConnection,
    client: GitHubClient,
    indexer: Indexer,
    space: str,
    repo: str,
    now: datetime,
) -> SyncStats:
    """레포 하나를 다섯 scope 순서로 동기화한다."""
    new_items = 0
    episode_ids: set[int] = set()

    scope = f"{repo}:pulls"
    lane, since = await _lane_and_since(conn, space, scope)
    if lane == "backfill":
        log.info(
            tr(
                "%s 첫 수집을 시작합니다 (%s)",
                "%s: starting the first sync (%s)",
            ),
            repo,
            space,
            extra={"mark": "↓"},
        )
    progress = await _sync_pulls(conn, client, space, repo, lane, since)
    await _commit_and_index(
        conn, indexer, space, scope, progress, _scope_cursor(progress, lane, now)
    )
    new_items += progress.new_items
    episode_ids |= progress.episode_ids

    scope = f"{repo}:issues"
    lane, since = await _lane_and_since(conn, space, scope)
    progress = await _sync_issues(conn, client, space, repo, lane, since)
    await _commit_and_index(
        conn, indexer, space, scope, progress, _scope_cursor(progress, lane, now)
    )
    new_items += progress.new_items
    episode_ids |= progress.episode_ids

    scope = f"{repo}:discussions"
    lane, since = await _lane_and_since(conn, space, scope)
    progress = await _sync_discussions(conn, client, space, repo, lane, since)
    await _commit_and_index(
        conn, indexer, space, scope, progress, _scope_cursor(progress, lane, now)
    )
    new_items += progress.new_items
    episode_ids |= progress.episode_ids

    scope = f"{repo}:commits"
    lane, since = await _lane_and_since(conn, space, scope)
    progress = await _sync_commits(conn, client, space, repo, lane, since)
    await _commit_and_index(
        conn, indexer, space, scope, progress, _scope_cursor(progress, lane, now)
    )
    new_items += progress.new_items
    episode_ids |= progress.episode_ids

    scope = f"{repo}:tree"
    lane, _since = await _lane_and_since(conn, space, scope)
    progress = await _sync_tree(conn, client, space, repo, lane, now)
    await _commit_and_index(conn, indexer, space, scope, progress, now)
    new_items += progress.new_items
    episode_ids |= progress.episode_ids

    return SyncStats(new_items=new_items, episodes_touched=len(episode_ids))


async def github_loop(settings: Settings, stop: asyncio.Event) -> None:
    """GitHub 설정이 있는 space 의 레포를 주기적으로 동기화한다."""
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    indexer = Indexer(engine, llm)
    client = GitHubClient(settings.github_token)

    try:
        while not stop.is_set():
            failed = False
            for space, config in settings.spaces.items():
                if config.github is None:
                    continue
                for repo in config.github.repos:
                    conn = await engine.connect()
                    try:
                        stats = await sync_repo(
                            conn, client, indexer, space, repo, datetime.now(UTC)
                        )
                        if stats.new_items:
                            log.info(
                                tr(
                                    "%s 새로 받거나 바뀐 항목 %d개 (%s)",
                                    "%s: %d new or changed items (%s)",
                                ),
                                repo,
                                stats.new_items,
                                space,
                                extra={"mark": "✓"},
                            )
                    except Exception:
                        failed = True
                        await conn.rollback()
                        log.exception(
                            tr(
                                "%s 수집 실패, %d초 뒤 다시 시도합니다 (%s)",
                                "%s: sync failed, retrying in %d seconds (%s)",
                            ),
                            repo,
                            POLL_SECONDS,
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
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                pass
    finally:
        await client.aclose()
        await llm.aclose()
        await engine.dispose()
