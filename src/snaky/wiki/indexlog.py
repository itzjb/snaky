"""위키 index.md 목차·log.md 블록·git 커밋 메시지 생성."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from snaky.i18n import tw
from snaky.wiki.page import PageMeta


class PageChange(BaseModel):
    """한 ingest 에서 바뀐 페이지 한 건."""

    path: str
    reason: str
    source_ids: list[int]


def _index_line(path: str, metas: dict[str, PageMeta], summaries: dict[str, str]) -> str:
    summary = summaries.get(path) or metas[path].title
    return f"- [[{path}]] — {summary}"


def build_index(metas: dict[str, PageMeta], summaries: dict[str, str]) -> str:
    """페이지 frontmatter 로 index.md 본문을 만든다. 최상위 페이지 → 폴더별 그룹."""
    if not metas:
        return tw("# 목차\n", "# Index\n")

    top_level = sorted(path for path in metas if "/" not in path)
    folders: dict[str, list[str]] = {}
    for path in metas:
        if "/" in path:
            folder, _, _ = path.partition("/")
            folders.setdefault(folder, []).append(path)

    sections: list[str] = []
    if top_level:
        sections.append("\n".join(_index_line(path, metas, summaries) for path in top_level))
    for folder in sorted(folders):
        lines = [_index_line(path, metas, summaries) for path in sorted(folders[folder])]
        sections.append(f"## {folder}\n\n" + "\n".join(lines))
    return tw("# 목차\n\n", "# Index\n\n") + "\n\n".join(sections) + "\n"


def _change_line(change: PageChange) -> str:
    line = f"- {change.path}.md: {change.reason}"
    if change.source_ids:
        ids = ", ".join(f"s{source_id}" for source_id in change.source_ids)
        line += f" ({ids})"
    return line


def commit_message(kind: str, title: str, changes: list[PageChange]) -> str:
    """스펙 06 형식의 커밋 메시지를 만든다. 끝에 개행을 붙이지 않는다."""
    lines = [f"{kind}: {title}"]
    if changes:
        lines.append("")
        lines.extend(_change_line(change) for change in changes)
    return "\n".join(lines)


def _log_block(at: datetime, kind: str, title: str, changes: list[PageChange]) -> str:
    block = f"## {at:%Y-%m-%d %H:%M} · {kind} · {title}"
    if changes:
        block += "\n\n" + "\n".join(_change_line(change) for change in changes)
    return block


def prepend_log(
    log_text: str, at: datetime, kind: str, title: str, changes: list[PageChange]
) -> str:
    """log.md 의 제목 줄 바로 아래(기존 항목 위)에 새 블록을 넣는다."""
    block = _log_block(at, kind, title, changes)
    lines = log_text.splitlines()
    if lines and lines[0].startswith("# "):
        heading = lines[0]
        body = "\n".join(lines[1:]).strip("\n")
        if body:
            return f"{heading}\n\n{block}\n\n{body}\n"
        return f"{heading}\n\n{block}\n"

    body = log_text.strip("\n")
    if body:
        return f"{block}\n\n{body}\n"
    return f"{block}\n"
