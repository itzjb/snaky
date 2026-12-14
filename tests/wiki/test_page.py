"""page 모듈 테스트: 파싱·렌더·링크·각주 참조·이력 행."""

from __future__ import annotations

from datetime import date

import pytest

from snaky.wiki.page import (
    Page,
    PageMeta,
    footnote_refs,
    history_rows,
    parse_page,
    render_page,
    wiki_links,
)


def make_page(**overrides: object) -> Page:
    meta = PageMeta(
        title="메인 DB",
        type="decision",
        status="current",
        updated=date(2026, 12, 10),
        decided=date(2026, 12, 10),
        sources=[3301, 2980],
    )
    values: dict[str, object] = {
        "path": "decisions/main-db",
        "meta": meta,
        "body": (
            "# 메인 DB: PostgreSQL\n\n"
            "PostgreSQL 사용.[^s3301]\n\n"
            "## 현재 결정\n\n"
            "PostgreSQL 사용.[^s3301]\n\n"
            "## 이력\n"
            "| 날짜 | 결정 | 근거 |\n"
            "|---|---|---|\n"
            "| 2026-12-10 | SQLite → PostgreSQL | [^s3301] |\n"
        ),
    }
    values.update(overrides)
    return Page.model_validate(values)


def test_parse_render_roundtrip() -> None:
    page = make_page()

    text = render_page(page)

    assert text.startswith(
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-10\n"
        "decided: 2026-12-10\n"
        "sources: [s3301, s2980]\n"
        "---\n\n"
    )
    assert parse_page(page.path, text) == page


def test_render_omits_none_fields() -> None:
    page = make_page(
        path="topics/auth",
        meta=PageMeta(
            title="세션 인증",
            type="topic",
            updated=date(2026, 12, 10),
        ),
        body="# 세션 인증\n",
    )

    header = render_page(page).split("---", 2)[1]

    assert "status" not in header
    assert "decided" not in header
    assert "sources: []" in header


def test_parse_converts_sources_to_ints() -> None:
    text = (
        "---\n"
        "title: 세션 인증\n"
        "type: topic\n"
        "updated: 2026-12-10\n"
        "sources: [s1042, s2210]\n"
        "---\n\n"
        "본문.[^s1042]\n"
    )

    page = parse_page("topics/auth", text)

    assert page.meta.sources == [1042, 2210]
    assert page.body == "본문.[^s1042]"


def test_parse_defaults_missing_sources_to_empty() -> None:
    text = "---\ntitle: 세션 인증\ntype: topic\nupdated: 2026-12-10\n---\n\n본문.\n"

    assert parse_page("topics/auth", text).meta.sources == []


@pytest.mark.parametrize(
    "text",
    [
        "frontmatter 없는 본문.",
        "---\ntitle: 제목\ntype: topic\n---\n\nupdated 없음.\n",
        "---\ntitle: 제목\ntype: topic\nupdated: 2026-12-10\nsources: [x1]\n---\n\n본문.\n",
        "---\ntitle: 제목\ntype: unknown\nupdated: 2026-12-10\n---\n\n본문.\n",
    ],
)
def test_parse_invalid_page_raises(text: str) -> None:
    with pytest.raises(ValueError):
        parse_page("topics/auth", text)


def test_footnote_refs_ignores_definition_lines() -> None:
    body = (
        "본문.[^s1] 다른 본문.[^s2]\n\n"
        "[^s1]: GitHub PR #42 · 2026-11-20 · https://example.com/42\n"
        "[^s2]: Discord #backend · 2026-11-19 · https://discord.com/x\n"
    )

    assert footnote_refs(body) == {1, 2}


def test_footnote_refs_skips_definition_marker() -> None:
    body = "본문.[^s7]\n\n[^s7]: 정의\n"

    assert footnote_refs(body) == {7}


def test_wiki_links_strips_alias() -> None:
    body = "관련: [[decisions/auth-session]], [[topics/redis|Redis]]"

    assert wiki_links(body) == {"decisions/auth-session", "topics/redis"}


def test_history_rows_normalizes_table() -> None:
    body = (
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        "|  2026-12-10  |  SQLite   →   PostgreSQL  |  [^s3301]  |\n"
        "| 2026-12-03 | SQLite로 시작 | [^s2980] |\n"
    )

    assert history_rows(body) == [
        "| 2026-12-10 | SQLite → PostgreSQL | [^s3301] |",
        "| 2026-12-03 | SQLite로 시작 | [^s2980] |",
    ]


def test_history_rows_without_section_is_empty() -> None:
    body = "## 현재 결정\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"

    assert history_rows(body) == []


def test_history_rows_stops_at_next_heading() -> None:
    body = (
        "## 이력\n"
        "| 날짜 | 결정 |\n"
        "|---|---|\n"
        "| 2026-12-10 | PostgreSQL |\n"
        "## 이유\n"
        "| 날짜 | 결정 |\n"
        "|---|---|\n"
        "| 2026-12-09 | 무시 |\n"
    )

    assert history_rows(body) == ["| 2026-12-10 | PostgreSQL |"]
