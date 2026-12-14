"""GitHub 폴링 수집 루프와 레포 동기화 테스트."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from sqlalchemy import func, select

import snaky.collectors.github.loop as loop_module
from snaky.collectors.github.client import GitHubClient
from snaky.collectors.github.loop import SyncStats, github_loop, sync_repo
from snaky.config import (
    EmbeddingConfig,
    EndpointConfig,
    GitHubSpace,
    McpConfig,
    Settings,
    SpaceConfig,
)
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, cursors, episodes, items, jobs
from snaky.search.indexer import Indexer

FIXTURES = Path(__file__).parent / "fixtures"
SPACE = "demo"
REPO = "owner/repo"
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_indexer(db: Any) -> Indexer:
    llm = FakeLLM(replies=lambda system, user: "{}", dim=DIM)
    return Indexer(db.engine, llm)


class FakeGitHub:
    """GitHubClient 와 같은 메서드를 가진 테스트용 대역."""

    def __init__(self) -> None:
        self.pulls: list[dict[str, Any]] = []
        self.pull_parts: dict[int, tuple[list[Any], list[Any], list[Any], list[Any]]] = {}
        self.issues: list[dict[str, Any]] = []
        self.issue_comment_map: dict[int, list[dict[str, Any]]] = {}
        self.discussions: list[dict[str, Any]] = []
        self.commits: list[dict[str, Any]] = []
        self.tree_entries: list[tuple[str, str]] = []
        self.file_texts: dict[str, str | None] = {}
        self.file_text_calls: list[str] = []
        self.pull_sinces: list[datetime | None] = []
        self.issue_sinces: list[datetime | None] = []
        self.discussion_sinces: list[datetime | None] = []
        self.commit_sinces: list[datetime | None] = []

    async def list_pulls(
        self, repo: str, since: datetime | None
    ) -> AsyncIterator[dict[str, Any]]:
        self.pull_sinces.append(since)
        for pr in self.pulls:
            yield pr

    async def pull_details(
        self, repo: str, n: int
    ) -> tuple[list[Any], list[Any], list[Any], list[Any]]:
        return self.pull_parts.get(n, ([], [], [], []))

    async def list_issues(
        self, repo: str, since: datetime | None
    ) -> AsyncIterator[dict[str, Any]]:
        self.issue_sinces.append(since)
        for issue in self.issues:
            yield issue

    async def issue_comments(self, repo: str, n: int) -> list[dict[str, Any]]:
        return self.issue_comment_map.get(n, [])

    async def list_discussions(
        self, repo: str, since: datetime | None
    ) -> AsyncIterator[dict[str, Any]]:
        self.discussion_sinces.append(since)
        for node in self.discussions:
            yield node

    async def list_commits(
        self, repo: str, since: datetime | None
    ) -> AsyncIterator[dict[str, Any]]:
        self.commit_sinces.append(since)
        for commit in self.commits:
            yield commit

    async def tree(self, repo: str, ref: str) -> list[tuple[str, str]]:
        return list(self.tree_entries)

    async def file_text(self, repo: str, path: str, ref: str) -> str | None:
        self.file_text_calls.append(path)
        return self.file_texts.get(path)


def full_fake() -> FakeGitHub:
    fake = FakeGitHub()
    fake.pulls = [fixture("pr.json")]
    fake.pull_parts[42] = (
        fixture("pr_reviews.json"),
        fixture("pr_review_comments.json"),
        fixture("pr_comments.json"),
        fixture("pr_commits.json"),
    )
    fake.issues = [fixture("issues.json")[0]]
    fake.issue_comment_map[7] = fixture("issue_comments.json")
    fake.discussions = fixture("discussions.json")["data"]["repository"]["discussions"]["nodes"]
    fake.commits = fixture("pr_commits.json")
    fake.tree_entries = [("README.md", "sha-readme"), ("src/app.py", "sha-app")]
    fake.file_texts = {"README.md": "# repo", "src/app.py": "print('x')"}
    return fake


def pr_only_fake() -> FakeGitHub:
    fake = FakeGitHub()
    fake.pulls = [fixture("pr.json")]
    fake.pull_parts[42] = (
        fixture("pr_reviews.json"),
        fixture("pr_review_comments.json"),
        fixture("pr_comments.json"),
        fixture("pr_commits.json"),
    )
    return fake


async def run_sync(db: Any, fake: FakeGitHub, now: datetime = NOW) -> SyncStats:
    return await sync_repo(
        db, cast(GitHubClient, fake), make_indexer(db), SPACE, REPO, now
    )


async def episode_rows(db: Any) -> list[Any]:
    return (await db.execute(select(episodes).order_by(episodes.c.key))).mappings().all()


async def job_rows(db: Any) -> list[Any]:
    return (await db.execute(select(jobs))).mappings().all()


async def row_counts(db: Any) -> tuple[int, int, int]:
    counts = []
    for table in (items, episodes, jobs):
        result = await db.execute(select(func.count()).select_from(table))
        counts.append(result.scalar_one())
    return (counts[0], counts[1], counts[2])


async def test_first_sync_uses_backfill_lane(db: Any) -> None:
    fake = full_fake()

    stats = await run_sync(db, fake)

    rows = await episode_rows(db)
    jobs_rows = await job_rows(db)
    assert rows, "첫 동기화에서 에피소드가 만들어져야 한다"
    assert all(row["lane"] == "backfill" for row in rows)
    assert jobs_rows, "첫 동기화에서 job이 만들어져야 한다"
    assert all(row["lane"] == "backfill" for row in jobs_rows)
    assert stats.new_items > 0
    assert stats.episodes_touched == len(rows)
    assert fake.pull_sinces == [None]

    scopes = set((await db.execute(select(cursors.c.scope))).scalars().all())
    assert scopes == {
        f"{REPO}:pulls",
        f"{REPO}:issues",
        f"{REPO}:discussions",
        f"{REPO}:commits",
        f"{REPO}:tree",
    }


async def test_second_sync_without_changes_creates_nothing(db: Any) -> None:
    fake = full_fake()
    await run_sync(db, fake)
    before = await row_counts(db)
    file_text_calls = list(fake.file_text_calls)

    second = await run_sync(db, fake)

    assert await row_counts(db) == before
    assert second.new_items == 0
    assert second.episodes_touched == 0
    assert fake.file_text_calls == file_text_calls
    assert fake.pull_sinces[0] is None
    assert fake.pull_sinces[1] is not None

    rows = await episode_rows(db)
    jobs_rows = await job_rows(db)
    assert all(row["lane"] == "backfill" for row in rows)
    assert all(row["lane"] == "backfill" for row in jobs_rows)


async def test_empty_scope_switches_to_live(db: Any) -> None:
    fake = FakeGitHub()  # 첫 동기화에는 모든 scope가 비어 있다

    await run_sync(db, fake)

    cursor = (
        await db.execute(
            select(cursors.c.value).where(cursors.c.scope == f"{REPO}:discussions")
        )
    ).scalar_one_or_none()
    assert cursor == NOW.isoformat()

    node = fixture("discussions.json")["data"]["repository"]["discussions"]["nodes"][0]
    node["updatedAt"] = "2026-12-14T13:00:00Z"
    fake.discussions = [node]

    await run_sync(db, fake, now=datetime(2026, 12, 14, 14, 0, tzinfo=UTC))

    rows = await episode_rows(db)
    episode = next(row for row in rows if row["key"] == f"github:disc:{REPO}#5")
    assert episode["lane"] == "live"
    jobs_rows = await job_rows(db)
    assert len(jobs_rows) == 1
    assert jobs_rows[0]["lane"] == "live"

    assert fake.discussion_sinces[0] is None
    assert fake.discussion_sinces[1] is not None


async def test_merged_pr_episode_is_final_at_merge_time(db: Any) -> None:
    fake = pr_only_fake()

    await run_sync(db, fake)

    row = (
        await db.execute(
            select(episodes).where(episodes.c.key == f"github:pr:{REPO}#42")
        )
    ).mappings().one()
    assert row["lane"] == "backfill"
    assert row["final"] is True
    assert row["episode_at"] == datetime(2026, 12, 13, 10, tzinfo=UTC)
    # PR 본문·리뷰 2개·리뷰 댓글·일반 댓글·PR 커밋이 같은 에피소드에 묶인다.
    assert len(row["item_ids"]) == 6

    jobs_rows = await job_rows(db)
    assert len(jobs_rows) == 1
    assert jobs_rows[0]["lane"] == "backfill"
    assert jobs_rows[0]["payload"]["episode_id"] == row["id"]


def commit_payload(sha: str, when: str) -> dict[str, Any]:
    return {
        "sha": sha,
        "html_url": f"https://github.com/{REPO}/commit/{sha}",
        "author": {"login": "alice"},
        "commit": {
            "message": f"커밋 {sha}",
            "author": {"name": "Alice", "date": when},
            "committer": {"name": "Alice", "date": when},
        },
        "files": [{"filename": "src/a.py"}],
    }


async def test_orphan_commits_grouped_by_day(db: Any) -> None:
    fake = FakeGitHub()
    fake.commits = [
        commit_payload("s1", "2026-12-11T09:00:00Z"),
        commit_payload("s2", "2026-12-11T11:00:00Z"),
        commit_payload("s3", "2026-12-12T08:00:00Z"),
    ]

    await run_sync(db, fake)

    rows = await episode_rows(db)
    by_key = {row["key"]: row for row in rows}
    assert set(by_key) == {
        f"github:commits:{REPO}:2026-12-11",
        f"github:commits:{REPO}:2026-12-12",
    }

    day_one = by_key[f"github:commits:{REPO}:2026-12-11"]
    day_two = by_key[f"github:commits:{REPO}:2026-12-12"]
    assert day_one["lane"] == "backfill"
    assert day_one["final"] is False
    assert day_one["episode_at"].date() == date(2026, 12, 11)
    assert len(day_one["item_ids"]) == 2
    assert len(day_two["item_ids"]) == 1
    assert day_two["episode_at"].date() == date(2026, 12, 12)

    jobs_rows = await job_rows(db)
    assert len(jobs_rows) == 2
    assert all(row["lane"] == "backfill" for row in jobs_rows)


async def test_tree_skips_file_text_when_sha_is_unchanged(db: Any) -> None:
    fake = full_fake()
    await run_sync(db, fake)
    first_calls = list(fake.file_text_calls)
    assert first_calls == ["README.md", "src/app.py"]

    await run_sync(db, fake)

    assert fake.file_text_calls == first_calls
    versions = (
        await db.execute(
            select(items.c.version).where(items.c.external_id == f"{REPO}:README.md")
        )
    ).scalars().all()
    assert list(versions) == [1]


async def test_pr_commit_is_not_overwritten_by_commits_scope(db: Any) -> None:
    fake = full_fake()

    await run_sync(db, fake)

    rows = (
        await db.execute(
            select(items).where(
                items.c.external_id == f"{REPO}@abc123"
            )
        )
    ).mappings().all()
    assert len(rows) == 1
    assert rows[0]["metadata"]["pr"] == 42
    assert rows[0]["version"] == 1


async def test_github_loop_isolates_repo_errors_and_stops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        llm=EndpointConfig(base_url="http://llm.test/v1", model="chat"),
        embeddings=EmbeddingConfig(base_url="http://llm.test/v1", model="embed", dim=8),
        database_url=os.environ.get(
            "SNAKY_TEST_DATABASE_URL",
            "postgresql+psycopg://postgres:snaky@localhost:5433/postgres",
        ),
        wiki_root=Path("."),
        spaces={
            "demo": SpaceConfig(
                github=GitHubSpace(repos=["bad/repo", "good/repo"])
            )
        },
        mcp=McpConfig(host="0.0.0.0", port=8765, space="demo"),
    )
    stop = asyncio.Event()
    calls: list[str] = []

    async def fake_sync(
        conn: Any,
        client: Any,
        indexer: Any,
        space: str,
        repo: str,
        now: datetime,
    ) -> SyncStats:
        calls.append(repo)
        if repo == "bad/repo":
            raise RuntimeError("일부러 실패")
        stop.set()
        return SyncStats()

    monkeypatch.setattr(loop_module, "sync_repo", fake_sync)

    await asyncio.wait_for(github_loop(settings, stop), timeout=10)

    assert calls == ["bad/repo", "good/repo"]
    assert stop.is_set()
