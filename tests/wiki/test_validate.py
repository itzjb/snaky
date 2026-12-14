"""validate 모듈 테스트: frontmatter·폴더·섹션·각주·링크·이력 검사."""

from __future__ import annotations

from snaky.wiki.validate import validate_page

TOPIC = """---
title: 세션 인증
type: topic
updated: 2026-12-10
sources: [s1]
---

# 세션 인증

서버 세션.[^s1]
"""

DECISION = """---
title: 메인 DB
type: decision
status: current
updated: 2026-12-10
decided: 2026-12-10
sources: [s3301, s2980]
---

# 메인 DB: PostgreSQL

## 현재 결정

PostgreSQL 사용.[^s3301]

## 이력
| 날짜 | 결정 | 근거 |
|---|---|---|
| 2026-12-10 | PostgreSQL | [^s3301] |
| 2026-12-03 | SQLite로 시작 | [^s2980] |
"""


def test_valid_page_passes() -> None:
    assert validate_page(TOPIC, "topics/auth", {1}, set(), None) == []


def test_missing_frontmatter_returns_error_not_exception() -> None:
    errors = validate_page("frontmatter 없는 본문.", "topics/auth", set(), set(), None)

    assert len(errors) == 1
    assert "frontmatter" in errors[0]


def test_missing_required_field_returns_error() -> None:
    text = "---\ntitle: 제목\ntype: topic\n---\n\n본문.\n"

    errors = validate_page(text, "topics/auth", set(), set(), None)

    assert len(errors) == 1
    assert "frontmatter" in errors[0]


def test_type_must_match_folder() -> None:
    errors = validate_page(TOPIC, "decisions/auth", {1}, set(), None)

    assert any("type" in error for error in errors)
    assert validate_page(TOPIC, "topics/auth", {1}, set(), None) == []


def test_overview_path_must_have_overview_type() -> None:
    assert validate_page(TOPIC, "overview", {1}, set(), None)

    overview = TOPIC.replace("type: topic", "type: overview")
    assert validate_page(overview, "overview", {1}, set(), None) == []


def test_unmapped_folder_skips_type_check() -> None:
    assert validate_page(TOPIC, "glossary", {1}, set(), None) == []


def test_decision_requires_sections() -> None:
    text = DECISION.replace("## 현재 결정", "## 결정 내용").replace("## 이력", "## 기록")

    errors = validate_page(text, "decisions/main-db", {3301, 2980}, set(), None)

    assert any("현재 결정" in error for error in errors)
    assert any("이력" in error for error in errors)


def test_decision_requires_status() -> None:
    text = DECISION.replace("status: current\n", "")

    errors = validate_page(text, "decisions/main-db", {3301, 2980}, set(), None)

    assert any("status" in error for error in errors)


def test_unknown_footnote_id_fails() -> None:
    errors = validate_page(TOPIC, "topics/auth", {2}, set(), None)

    assert any("s1" in error for error in errors)


def test_broken_wiki_link_fails() -> None:
    text = TOPIC + "\n관련: [[topics/redis]]\n"

    errors = validate_page(text, "topics/auth", {1}, {"topics/other"}, None)

    assert any("topics/redis" in error for error in errors)
    assert validate_page(text, "topics/auth", {1}, {"topics/redis"}, None) == []


def test_history_rows_must_be_preserved() -> None:
    old_text = DECISION
    new_text = DECISION.replace("| 2026-12-03 | SQLite로 시작 | [^s2980] |\n", "")

    errors = validate_page(new_text, "decisions/main-db", {3301, 2980}, set(), old_text)

    assert any("이력" in error for error in errors)


def test_history_may_gain_rows() -> None:
    old_text = DECISION
    new_text = DECISION.rstrip("\n") + "\n| 2026-12-11 | 튜닝 추가 | [^s3301] |\n"

    assert validate_page(new_text, "decisions/main-db", {3301, 2980}, set(), old_text) == []
