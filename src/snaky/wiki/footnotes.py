"""각주 정의 채우기와 자료 위치 표기."""

from __future__ import annotations

import re

from snaky.core.types import Kind, SourceItem
from snaky.i18n import tr, tw

_REF_RE = re.compile(r"\[\^s(\d+)\](?!:)")
_DEF_LINE_RE = re.compile(r"^\s*\[\^s\d+\]:")
_MARKER_RE = re.compile(r"#(pr|issue|disc)(\d+)$")
_MARKER_PREFIX = {
    "pr": "GitHub PR",
    "disc": "GitHub Discussion",
}


def _marker_label(external_id: str) -> str | None:
    match = _MARKER_RE.search(external_id)
    if match is None:
        return None
    prefix = _MARKER_PREFIX.get(match.group(1)) or tw("GitHub 이슈", "GitHub issue")
    return f"{prefix} #{match.group(2)}"


def _github_label(item: SourceItem) -> str:
    if item.kind in (Kind.COMMENT, Kind.REVIEW):
        label = _marker_label(item.parent_external_id or item.external_id)
        if label is not None:
            return label
        raise ValueError(
            tr(
                f"부모 항목을 알 수 없다: {item.external_id}",
                f"Unknown parent item: {item.external_id}",
            )
        )

    if item.kind in (Kind.PR, Kind.ISSUE, Kind.DISCUSSION):
        label = _marker_label(item.external_id)
        if label is not None:
            return label
        raise ValueError(
            tr(
                f"GitHub 항목 번호를 알 수 없다: {item.external_id}",
                f"Unknown GitHub item number: {item.external_id}",
            )
        )

    if item.kind == Kind.COMMIT:
        sha = item.external_id.split("@", 1)[-1]
        return tw(f"GitHub 커밋 {sha[:7]}", f"GitHub commit {sha[:7]}")

    if item.kind in (Kind.DOC_FILE, Kind.CODE_FILE):
        path = item.metadata.get("path")
        if not path:
            path = (
                item.external_id.split(":", 1)[1] if ":" in item.external_id else item.external_id
            )
        return tw(f"GitHub 파일 {path}", f"GitHub file {path}")

    raise ValueError(
        tr(
            f"GitHub 자료 종류를 알 수 없다: {item.kind}",
            f"Unknown GitHub item kind: {item.kind}",
        )
    )


def source_label(item: SourceItem) -> str:
    """각주에 쓰는 자료 위치 표기를 만든다."""
    if item.source == "discord":
        channel = item.metadata.get("channel_name") or ""
        return f"Discord #{channel}".rstrip()
    if item.source == "notion":
        return f"Notion {item.title or ''}".rstrip()
    if item.source == "github":
        return _github_label(item)
    raise ValueError(tr(f"자료 출처를 알 수 없다: {item.source}", f"Unknown source: {item.source}"))


def _definition(item_id: int, item: SourceItem) -> str:
    day = item.created_at.date().isoformat()
    suffix = tw(" (원본 삭제됨)", " (source deleted)") if item.deleted else ""
    return f"[^s{item_id}]: {source_label(item)} · {day} · {item.url}{suffix}"


def fill_footnotes(body: str, items: dict[int, SourceItem]) -> str:
    """LLM 이 쓴 각주 정의 줄을 지우고 본문 참조 순서대로 실제 정의를 붙인다."""
    kept = [line for line in body.splitlines() if not _DEF_LINE_RE.match(line)]
    cleaned = "\n".join(kept).rstrip()

    definitions: list[str] = []
    seen: set[int] = set()
    for match in _REF_RE.finditer(cleaned):
        item_id = int(match.group(1))
        if item_id in seen:
            continue
        seen.add(item_id)
        item = items.get(item_id)
        if item is not None:
            definitions.append(_definition(item_id, item))

    if not definitions:
        return cleaned
    block = "\n".join(definitions)
    return f"{cleaned}\n\n{block}" if cleaned else block
