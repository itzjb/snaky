"""footnotes 모듈 테스트: 각주 채우기와 자료 위치 표기."""

from __future__ import annotations

from datetime import datetime

import pytest

from snaky.core.types import Kind, Source, SourceItem
from snaky.wiki.footnotes import fill_footnotes, source_label


def make_item(
    item_id: int = 1,
    *,
    source: Source = "github",
    kind: Kind = Kind.PR,
    external_id: str = "acme/web#pr42",
    url: str = "https://github.com/acme/web/pull/42",
    created_at: datetime = datetime(2026, 11, 20, 9, 0),
    deleted: bool = False,
    title: str | None = None,
    parent_external_id: str | None = None,
    metadata: dict | None = None,
) -> SourceItem:
    return SourceItem(
        space="proj",
        source=source,
        kind=kind,
        external_id=external_id,
        url=url,
        created_at=created_at,
        updated_at=created_at,
        parent_external_id=parent_external_id,
        title=title,
        content="원본 내용",
        metadata=metadata or {},
        id=item_id,
        version=1,
        deleted=deleted,
    )


def test_fill_footnotes_replaces_llm_urls() -> None:
    item = make_item(1)
    body = "본문.[^s1]\n\n[^s1]: http://fake"

    result = fill_footnotes(body, {1: item})

    assert "http://fake" not in result
    assert result.count("[^s1]:") == 1
    assert "[^s1]: GitHub PR #42 · 2026-11-20 · https://github.com/acme/web/pull/42" in result
    assert result.startswith("본문.[^s1]\n\n[^s1]:")


def test_fill_footnotes_removes_definition_lines_anywhere() -> None:
    item = make_item(1)
    body = "본문.[^s1]\n\n[^s1]: 지워질 정의\n\n## 이력\n[^s1]: 또 지워질 정의\n"

    result = fill_footnotes(body, {1: item})

    assert result.count("[^s1]:") == 1
    assert "지워질 정의" not in result


def test_deleted_source_marked() -> None:
    item = make_item(1, deleted=True)

    result = fill_footnotes("본문.[^s1]", {1: item})

    assert result.endswith("(원본 삭제됨)")
    assert "GitHub PR #42" in result


def test_fill_footnotes_skips_unknown_ids() -> None:
    result = fill_footnotes("본문.[^s99]", {})

    assert "[^s99]:" not in result
    assert "본문.[^s99]" in result


def test_fill_footnotes_defines_each_id_once_in_body_order() -> None:
    items = {
        2: make_item(2, external_id="acme/web#issue7", url="https://example.com/7"),
        1: make_item(1),
    }
    body = "첫째.[^s2] 둘째.[^s1] 다시.[^s2]"

    result = fill_footnotes(body, items)

    assert result.count("[^s2]:") == 1
    assert result.count("[^s1]:") == 1
    assert result.index("[^s2]:") < result.index("[^s1]:")


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (make_item(1), "GitHub PR #42"),
        (
            make_item(
                1,
                kind=Kind.COMMENT,
                external_id="acme/web#c991",
                parent_external_id="acme/web#pr42",
            ),
            "GitHub PR #42",
        ),
        (
            make_item(
                1,
                kind=Kind.REVIEW,
                external_id="acme/web#r5",
                parent_external_id="acme/web#pr42",
            ),
            "GitHub PR #42",
        ),
        (
            make_item(1, kind=Kind.ISSUE, external_id="acme/web#issue7"),
            "GitHub 이슈 #7",
        ),
        (
            make_item(
                1,
                kind=Kind.COMMENT,
                external_id="acme/web#c8",
                parent_external_id="acme/web#issue7",
            ),
            "GitHub 이슈 #7",
        ),
        (
            make_item(1, kind=Kind.DISCUSSION, external_id="acme/web#disc3"),
            "GitHub Discussion #3",
        ),
        (
            make_item(
                1,
                kind=Kind.COMMENT,
                external_id="acme/web#c4",
                parent_external_id="acme/web#disc3",
            ),
            "GitHub Discussion #3",
        ),
        (
            make_item(1, kind=Kind.COMMIT, external_id="acme/web@abc1234def"),
            "GitHub 커밋 abc1234",
        ),
        (
            make_item(
                1,
                kind=Kind.DOC_FILE,
                external_id="acme/web:docs/x.md",
                metadata={"path": "docs/x.md"},
            ),
            "GitHub 파일 docs/x.md",
        ),
        (
            make_item(
                1,
                kind=Kind.CODE_FILE,
                external_id="acme/web:src/app.py",
            ),
            "GitHub 파일 src/app.py",
        ),
    ],
)
def test_source_label_github(item: SourceItem, expected: str) -> None:
    assert source_label(item) == expected


def test_source_label_discord() -> None:
    item = make_item(
        1,
        source="discord",
        kind=Kind.MESSAGE,
        external_id="discord:chan-1:msg-9",
        metadata={"channel_name": "backend"},
    )

    assert source_label(item) == "Discord #backend"


def test_source_label_notion() -> None:
    item = make_item(
        1,
        source="notion",
        kind=Kind.PAGE,
        external_id="notion:page-9",
        title="배포 가이드",
    )

    assert source_label(item) == "Notion 배포 가이드"
