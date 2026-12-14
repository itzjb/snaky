"""repo 모듈 테스트: 초기화·읽기·쓰기·목록·git 커밋·되돌리기."""

from __future__ import annotations

import subprocess
from datetime import UTC, date, datetime
from importlib import resources
from pathlib import Path

from snaky.wiki.page import parse_page
from snaky.wiki.repo import WikiRepo


def git(root: Path, *args: str) -> str:
    """테스트에서 저장소 상태를 확인할 때 쓰는 git 호출."""
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout


def message_log(root: Path) -> list[str]:
    return git(root, "log", "--format=%s").splitlines()


def test_ensure_init_creates_files_and_commit(tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "space")
    today = date.today()

    repo.ensure_init()

    assert repo.read("index") == "# 목차\n"
    assert repo.read("log") == "# 변경 기록\n"
    schema = resources.files("snaky.wiki") / "templates" / "SCHEMA.md"
    assert repo.read("SCHEMA") == schema.read_text(encoding="utf-8")

    overview_text = repo.read("overview")
    assert overview_text is not None
    overview = parse_page("overview", overview_text)
    assert overview.meta.title == "프로젝트 개요"
    assert overview.meta.type == "overview"
    assert overview.meta.updated == today
    assert overview.body == ""

    assert len(repo.head()) == 40
    assert message_log(repo.root) == ["init: 위키 저장소 생성"]


def test_ensure_init_is_noop_when_git_exists(tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "space")
    repo.ensure_init()
    head = repo.head()
    repo.write("topics/a", "내용\n")

    repo.ensure_init()

    assert repo.head() == head
    assert repo.read("topics/a") == "내용\n"


def test_commit_returns_sha_and_log_order(tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "space")
    repo.ensure_init()

    repo.write("topics/a", "# A\n")
    first = repo.commit("ingest: 첫 번째")
    assert len(first) == 40
    assert first == repo.head()

    repo.write("topics/b", "# B\n")
    second = repo.commit("ingest: 두 번째")
    assert second != first
    assert second == repo.head()

    assert message_log(repo.root)[:3] == [
        "ingest: 두 번째",
        "ingest: 첫 번째",
        "init: 위키 저장소 생성",
    ]

    # 바뀐 것이 없으면 커밋하지 않고 현재 HEAD 를 돌려준다.
    assert repo.commit("ingest: 빈 커밋") == second
    assert message_log(repo.root)[0] == "ingest: 두 번째"


def test_read_write_and_list_pages(tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "space")
    repo.ensure_init()

    assert repo.read("decisions/main-db") is None

    text = "# 메인 DB\n\nPostgreSQL 사용.[^s3301]\n"
    repo.write("decisions/main-db", text)
    assert repo.read("decisions/main-db") == text

    repo.write("glossary", "# 용어\n")
    assert repo.list_pages() == ["decisions/main-db", "glossary", "overview"]


def test_reset_hard_restores_and_cleans(tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "space")
    repo.ensure_init()
    repo.write("topics/a", "원본\n")
    sha = repo.commit("ingest: 추가")

    repo.write("topics/a", "변경\n")
    repo.write("topics/new", "새 파일\n")
    repo.reset_hard(sha)

    assert repo.read("topics/a") == "원본\n"
    assert repo.read("topics/new") is None
    assert repo.head() == sha


def test_commit_time_is_timezone_aware(tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "space")
    repo.ensure_init()

    committed = repo.commit_time(repo.head())

    assert committed.tzinfo is not None
    now = datetime.now(UTC)
    assert abs((now - committed.astimezone(UTC)).total_seconds()) < 3600
