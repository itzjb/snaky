"""위키 페이지 검사: frontmatter·폴더·섹션·각주·링크·이력."""

from __future__ import annotations

import re

import yaml

from snaky.i18n import tw
from snaky.wiki.page import (
    Page,
    footnote_refs,
    history_rows,
    parse_page,
    wiki_links,
)

_FOLDER_TYPES = {
    "decisions": "decision",
    "topics": "topic",
    "people": "person",
    "meetings": "meeting",
}
_CURRENT_DECISION_RE = re.compile(r"^##\s+(?:현재 결정|Current decision)\s*$", re.MULTILINE)
_HISTORY_RE = re.compile(r"^##\s+(?:이력|History)\s*$", re.MULTILINE)


def _normalize_path(path: str) -> str:
    normalized = path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    normalized = normalized.removesuffix(".md")
    return normalized


def _expected_type(path: str) -> str | None:
    normalized = _normalize_path(path)
    if "/" in normalized:
        folder = normalized.split("/", 1)[0]
        return _FOLDER_TYPES.get(folder)
    if normalized == "overview":
        return "overview"
    return None


def _decision_errors(page: Page) -> list[str]:
    errors: list[str] = []
    if page.meta.status is None:
        errors.append(tw("decision 페이지에 status가 없다", "the decision page has no status"))
    if not _CURRENT_DECISION_RE.search(page.body):
        errors.append(
            tw(
                "decision 페이지에 '## 현재 결정' 섹션이 없다",
                "the decision page has no '## Current decision' section",
            )
        )
    if not _HISTORY_RE.search(page.body):
        errors.append(
            tw(
                "decision 페이지에 '## 이력' 섹션이 없다",
                "the decision page has no '## History' section",
            )
        )
    return errors


def validate_page(
    page_text: str,
    path: str,
    known_ids: set[int],
    existing_paths: set[str],
    old_text: str | None,
) -> list[str]:
    """페이지를 검사해 오류 문자열 목록을 돌려준다. 빈 목록이면 통과다."""
    try:
        page = parse_page(path, page_text)
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        return [tw(f"frontmatter 검사 실패: {exc}", f"frontmatter check failed: {exc}")]

    errors: list[str] = []

    expected_type = _expected_type(path)
    if expected_type is not None and page.meta.type != expected_type:
        errors.append(
            tw(
                f"type이 폴더와 맞지 않는다: {page.meta.type} (기대: {expected_type})",
                f"type does not match the folder: {page.meta.type} (expected: {expected_type})",
            )
        )

    if page.meta.type == "decision":
        errors.extend(_decision_errors(page))

    for item_id in sorted(footnote_refs(page.body) - known_ids):
        errors.append(
            tw(
                f"원본에 없는 각주 참조다: s{item_id}",
                f"footnote points to a missing source: s{item_id}",
            )
        )

    for link in sorted(wiki_links(page.body) - existing_paths):
        errors.append(
            tw(
                f"없는 위키 링크다: [[{link}]]",
                f"link to a missing wiki page: [[{link}]]",
            )
        )

    if old_text is not None:
        new_rows = set(history_rows(page.body))
        for row in dict.fromkeys(history_rows(old_text)):
            if row not in new_rows:
                errors.append(tw(f"이력 줄이 사라졌다: {row}", f"a history row disappeared: {row}"))

    return errors
