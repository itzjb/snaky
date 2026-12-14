"""indexlog 모듈 테스트: 목차 생성·커밋 메시지·log 블록."""

from __future__ import annotations

from datetime import date, datetime

from snaky.wiki.indexlog import PageChange, build_index, commit_message, prepend_log
from snaky.wiki.page import PageMeta, PageType


def make_meta(title: str, page_type: PageType = "topic") -> PageMeta:
    return PageMeta(title=title, type=page_type, updated=date(2026, 12, 10))


def test_build_index_groups_by_folder() -> None:
    metas = {
        "overview": make_meta("프로젝트 개요", "overview"),
        "decisions/main-db": make_meta("메인 DB", "decision"),
        "topics/database": make_meta("데이터베이스"),
        "topics/backend": make_meta("백엔드"),
    }
    summaries = {
        "overview": "서비스 한눈에 보기",
        "decisions/main-db": "PostgreSQL을 쓴다",
        "topics/database": "스키마와 마이그레이션",
    }

    text = build_index(metas, summaries)

    assert text == (
        "# 목차\n"
        "\n"
        "- [[overview]] — 서비스 한눈에 보기\n"
        "\n"
        "## decisions\n"
        "\n"
        "- [[decisions/main-db]] — PostgreSQL을 쓴다\n"
        "\n"
        "## topics\n"
        "\n"
        "- [[topics/backend]] — 백엔드\n"
        "- [[topics/database]] — 스키마와 마이그레이션\n"
    )


def test_build_index_empty() -> None:
    assert build_index({}, {}) == "# 목차\n"


def test_build_index_falls_back_to_title() -> None:
    text = build_index({"overview": make_meta("프로젝트 개요", "overview")}, {})

    assert text == "# 목차\n\n- [[overview]] — 프로젝트 개요\n"


def test_commit_message_format() -> None:
    changes = [
        PageChange(
            path="decisions/main-db",
            reason="SQLite → PostgreSQL 변경 반영",
            source_ids=[3301],
        ),
        PageChange(
            path="topics/database",
            reason="마이그레이션 계획 추가",
            source_ids=[3301, 3305],
        ),
    ]

    message = commit_message("ingest", "Discord #backend 2026-12-10 대화", changes)

    assert message == (
        "ingest: Discord #backend 2026-12-10 대화\n"
        "\n"
        "- decisions/main-db.md: SQLite → PostgreSQL 변경 반영 (s3301)\n"
        "- topics/database.md: 마이그레이션 계획 추가 (s3301, s3305)"
    )


def test_commit_message_without_source_ids() -> None:
    changes = [PageChange(path="topics/database", reason="내용 추가", source_ids=[])]

    message = commit_message("ingest", "대화", changes)

    assert message == "ingest: 대화\n\n- topics/database.md: 내용 추가"


def test_prepend_log_newest_first() -> None:
    first = prepend_log(
        "# 변경 기록\n",
        datetime(2026, 12, 10, 14, 2),
        "ingest",
        "첫 번째 수집",
        [PageChange(path="topics/database", reason="내용 추가", source_ids=[3301])],
    )
    second = prepend_log(
        first,
        datetime(2026, 12, 10, 14, 10),
        "ingest",
        "두 번째 수집",
        [PageChange(path="decisions/main-db", reason="결정 반영", source_ids=[3301, 3305])],
    )

    assert second == (
        "# 변경 기록\n"
        "\n"
        "## 2026-12-10 14:10 · ingest · 두 번째 수집\n"
        "\n"
        "- decisions/main-db.md: 결정 반영 (s3301, s3305)\n"
        "\n"
        "## 2026-12-10 14:02 · ingest · 첫 번째 수집\n"
        "\n"
        "- topics/database.md: 내용 추가 (s3301)\n"
    )
