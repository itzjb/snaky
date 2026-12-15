"""Notion 블록 목록을 마크다운으로 변환한다."""

from __future__ import annotations

from typing import Any


def _plain_text(rich_text: list[dict[str, Any]] | None) -> str:
    parts: list[str] = []
    for item in rich_text or []:
        if not isinstance(item, dict):
            continue
        plain = item.get("plain_text")
        if isinstance(plain, str):
            parts.append(plain)
            continue
        text = item.get("text")
        if isinstance(text, dict) and isinstance(text.get("content"), str):
            parts.append(text["content"])
    return "".join(parts)


def _payload(block: dict[str, Any]) -> dict[str, Any]:
    payload = block.get(block.get("type", ""))
    return payload if isinstance(payload, dict) else {}


def _children(block: dict[str, Any]) -> list[dict[str, Any]]:
    children = block.get("children")
    return children if isinstance(children, list) else []


def _indent(text: str, depth: int) -> str:
    if depth == 0 or not text:
        return text
    prefix = "  " * depth
    return "\n".join(f"{prefix}{line}" if line else line for line in text.splitlines())


def _quote(text: str) -> str:
    return "\n".join(f"> {line}" for line in text.splitlines()) if text else ""


def _table_to_markdown(block: dict[str, Any]) -> str:
    payload = _payload(block)
    rows = [row for row in _children(block) if row.get("type") == "table_row"]
    has_header = bool(payload.get("has_column_header")) and bool(rows)
    lines: list[str] = []
    for index, row in enumerate(rows):
        cells = (row.get("table_row") or {}).get("cells") or []
        rendered = [_plain_text(cell) for cell in cells]
        lines.append("| " + " | ".join(rendered) + " |")
        if has_header and index == 0:
            lines.append("| " + " | ".join("---" for _ in rendered) + " |")
    return "\n".join(lines)


def _body(block: dict[str, Any]) -> str:
    block_type = block.get("type", "")
    payload = _payload(block)
    text = _plain_text(payload.get("rich_text"))

    if block_type == "paragraph":
        return text
    if block_type in ("heading_1", "heading_2", "heading_3"):
        level = int(block_type.rsplit("_", 1)[1])
        return f"{'#' * level} {text}" if text else ""
    if block_type == "bulleted_list_item":
        return f"- {text}"
    if block_type == "numbered_list_item":
        return f"1. {text}"
    if block_type == "to_do":
        mark = "x" if payload.get("checked") else " "
        return f"- [{mark}] {text}"
    if block_type == "toggle":
        return f"- {text}"
    if block_type == "quote":
        return _quote(text)
    if block_type == "callout":
        icon = payload.get("icon")
        emoji = icon.get("emoji", "") if isinstance(icon, dict) else ""
        content = f"{emoji} {text}".strip() if emoji else text
        return _quote(content)
    if block_type == "code":
        language = payload.get("language")
        lang = language if isinstance(language, str) and language != "plain text" else ""
        return f"```{lang}\n{text.rstrip(chr(10))}\n```"
    if block_type == "divider":
        return "---"
    if block_type == "child_page":
        title = payload.get("title") or ""
        page_id = str(block.get("id", "")).replace("-", "")
        return f"[{title}](https://www.notion.so/{page_id})"
    if block_type == "table":
        return _table_to_markdown(block)

    if "rich_text" in payload:
        return text
    if "rich_text" in block:
        return _plain_text(block["rich_text"])
    return ""


def _render_block(block: dict[str, Any], depth: int) -> str:
    if block.get("type") == "table":
        return _indent(_table_to_markdown(block), depth)

    body = _indent(_body(block), depth)
    children = _children(block)
    child_markdown = blocks_to_markdown(children, depth + 1) if children else ""
    if body and child_markdown:
        return f"{body}\n{child_markdown}"
    if child_markdown:
        return child_markdown
    return body


def blocks_to_markdown(blocks: list[dict], depth: int = 0) -> str:
    """Notion 블록 목록을 마크다운 문자열로 바꾼다.

    자식 블록은 depth를 올려 재귀 변환하므로 깊이만큼 들여쓰인다.
    """
    rendered = [
        text
        for block in blocks
        if isinstance(block, dict) and (text := _render_block(block, depth))
    ]
    return "\n".join(rendered)
