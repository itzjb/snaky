"""위키 페이지 형식: 파싱·렌더와 본문 요소 추출."""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

import frontmatter
from pydantic import BaseModel, Field, field_validator

from snaky.i18n import tw

PageType = Literal["topic", "decision", "person", "meeting", "overview"]
DecisionStatus = Literal["current", "superseded"]

_REF_RE = re.compile(r"\[\^s(\d+)\](?!:)")
_LINK_RE = re.compile(r"\[\[([^\[\]|]+)(?:\|[^\[\]]*)?\]\]")
_HISTORY_HEADING_RE = re.compile(r"^##\s+(?:이력|History)\s*$")
_HEADING_RE = re.compile(r"^#{1,6}\s")
_SEPARATOR_CELL_RE = re.compile(r":?-+:?")


def _source_ids(value: object) -> list[int]:
    """frontmatter 의 `s123` 표기를 정수 목록으로 바꾼다."""
    if value is None:
        return []
    raw_values = value if isinstance(value, list) else [value]
    ids: list[int] = []
    for raw in raw_values:
        if isinstance(raw, bool):
            raise TypeError(
                tw(
                    f"잘못된 sources 값이다: {raw!r}",
                    f"invalid sources value: {raw!r}",
                )
            )
        if isinstance(raw, int):
            ids.append(raw)
        elif isinstance(raw, str):
            text = raw.strip()
            if not text.startswith("s") or not text[1:].isdigit():
                raise ValueError(
                    tw(
                        f"잘못된 sources 값이다: {raw!r}",
                        f"invalid sources value: {raw!r}",
                    )
                )
            ids.append(int(text[1:]))
        else:
            raise TypeError(
                tw(
                    f"잘못된 sources 값이다: {raw!r}",
                    f"invalid sources value: {raw!r}",
                )
            )
    return ids


class PageMeta(BaseModel):
    title: str
    type: PageType
    status: DecisionStatus | None = None
    updated: date
    decided: date | None = None
    sources: list[int] = Field(default_factory=list)

    @field_validator("sources", mode="before")
    @classmethod
    def _coerce_sources(cls, value: object) -> list[int]:
        return _source_ids(value)


class Page(BaseModel):
    path: str
    meta: PageMeta
    body: str

    @field_validator("body", mode="before")
    @classmethod
    def _canonical_body(cls, value: object) -> str:
        # frontmatter 는 본문 앞뒤 공백을 제거하므로 Page 도 같은 기준을 쓴다.
        # 그래야 parse_page(render_page(page)) == page 가 항상 성립한다.
        if not isinstance(value, str):
            raise TypeError(
                tw(
                    f"본문이 문자열이 아니다: {value!r}",
                    f"the body is not text: {value!r}",
                )
            )
        return value.strip()


def parse_page(path: str, text: str) -> Page:
    """마크다운 텍스트를 Page 로 읽는다. 형식이 틀리면 ValueError 를 낸다."""
    post = frontmatter.loads(text)
    meta = PageMeta.model_validate(dict(post.metadata))
    return Page(path=path, meta=meta, body=post.content)


def render_page(page: Page) -> str:
    """Page 를 마크다운 텍스트로 쓴다. None 인 frontmatter 필드는 쓰지 않는다."""
    meta = page.meta
    front: dict[str, Any] = {"title": meta.title, "type": meta.type}
    if meta.status is not None:
        front["status"] = meta.status
    front["updated"] = meta.updated
    if meta.decided is not None:
        front["decided"] = meta.decided
    front["sources"] = [f"s{item_id}" for item_id in meta.sources]
    post = frontmatter.Post(page.body, **front)
    return frontmatter.dumps(post, sort_keys=False, allow_unicode=True, default_flow_style=None)


def footnote_refs(body: str) -> set[int]:
    """본문이 참조하는 각주 id. 정의 줄 `[^s123]:` 은 참조로 세지 않는다."""
    return {int(match.group(1)) for match in _REF_RE.finditer(body)}


def wiki_links(body: str) -> set[str]:
    """본문의 `[[경로]]` 링크 경로. `[[경로|표시]]` 는 경로만 쓴다."""
    return {match.group(1).strip() for match in _LINK_RE.finditer(body)}


def _split_cells(line: str) -> list[str]:
    text = line.strip().removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in text.split("|")]


def _is_separator(line: str) -> bool:
    cells = _split_cells(line)
    return bool(cells) and all(_SEPARATOR_CELL_RE.fullmatch(cell) for cell in cells)


def _normalize_row(line: str) -> str:
    cells = [" ".join(cell.split()) for cell in _split_cells(line)]
    return "| " + " | ".join(cells) + " |"


def history_rows(body: str) -> list[str]:
    """`## 이력` 섹션 표의 데이터 행을 정규화해 돌려준다."""
    rows: list[str] = []
    table: list[str] = []
    in_history = False

    def flush() -> None:
        if not table:
            return
        for line in table[1:]:  # 첫 줄은 헤더 행이다
            if not _is_separator(line):
                rows.append(_normalize_row(line))
        table.clear()

    for line in body.splitlines():
        stripped = line.strip()
        if _HISTORY_HEADING_RE.match(stripped):
            flush()
            in_history = True
        elif in_history and _HEADING_RE.match(stripped):
            flush()
            in_history = False
        elif in_history and stripped.startswith("|"):
            table.append(stripped)
        elif in_history:
            flush()

    flush()
    return rows
