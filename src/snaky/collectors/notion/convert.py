"""Notion 페이지 응답을 원본 항목으로 변환한다."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from snaky.core.types import Kind, SourceItemIn

SOURCE = "notion"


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


def _person_name(value: Any) -> str | None:
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str):
            return name
        identifier = value.get("id")
        return identifier if isinstance(identifier, str) else None
    if isinstance(value, str):
        return value
    return None


def _simple(value: Any) -> Any:
    """중첩 응답 값을 JSON 직렬화 가능한 단순 값으로 바꾼다."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list):
        return [_simple(item) for item in value]
    if isinstance(value, dict):
        if isinstance(value.get("name"), str):
            return value["name"]
        if isinstance(value.get("plain_text"), str):
            return value["plain_text"]
        return {str(key): _simple(item) for key, item in value.items()}
    return str(value)


def _flatten_property(prop: dict[str, Any]) -> Any:
    prop_type = prop.get("type")
    value = prop.get(prop_type) if isinstance(prop_type, str) else None

    if prop_type in ("title", "rich_text"):
        return _plain_text(value)
    if prop_type in ("select", "status"):
        return value.get("name") if isinstance(value, dict) else None
    if prop_type == "multi_select":
        return [
            item.get("name")
            for item in value or []
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        ]
    if prop_type == "date":
        if not isinstance(value, dict):
            return None
        start = value.get("start")
        end = value.get("end")
        if end and end != start:
            return f"{start} ~ {end}"
        return start
    if prop_type == "checkbox":
        return bool(value)
    if prop_type == "number":
        return value
    if prop_type in ("url", "email", "phone_number"):
        return value
    if prop_type == "people":
        people_names: list[str] = []
        for person in value or []:
            name = _person_name(person)
            if name is not None:
                people_names.append(name)
        return people_names
    if prop_type in ("created_by", "last_edited_by"):
        return _person_name(value)
    if prop_type in ("created_time", "last_edited_time"):
        return value
    if prop_type == "relation":
        return [
            item.get("id")
            for item in value or []
            if isinstance(item, dict) and isinstance(item.get("id"), str)
        ]
    if prop_type == "files":
        names: list[str] = []
        for item in value or []:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if isinstance(name, str):
                names.append(name)
                continue
            file_url = item.get("external", {}).get("url") or item.get("file", {}).get("url")
            if isinstance(file_url, str):
                names.append(file_url)
        return names
    return _simple(value)


def _properties(page: dict[str, Any]) -> dict[str, Any]:
    properties = page.get("properties") or {}
    return {
        str(name): _flatten_property(prop)
        for name, prop in properties.items()
        if isinstance(prop, dict)
    }


def _title(page: dict[str, Any]) -> str:
    raw = page.get("properties") or {}
    for prop in raw.values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            return _plain_text(prop.get("title"))
    return ""


def _parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


def page_to_item(
    space: str,
    page: dict,
    markdown: str,
    meeting_dbs: set[str],
) -> SourceItemIn:
    """Notion 페이지 응답과 변환된 본문으로 SourceItemIn을 만든다."""
    flat = _properties(page)
    parent = page.get("parent") or {}
    database_id = parent.get("database_id") if isinstance(parent, dict) else None
    is_meeting = isinstance(database_id, str) and database_id in meeting_dbs

    edited_by = page.get("last_edited_by") or page.get("created_by") or {}
    author = _person_name(edited_by)

    return SourceItemIn(
        space=space,
        source=SOURCE,
        kind=Kind.MEETING if is_meeting else Kind.PAGE,
        external_id=str(page["id"]),
        url=str(page.get("url", "")),
        author=author,
        created_at=_parse_time(page["created_time"]),
        updated_at=_parse_time(page["last_edited_time"]),
        title=_title(page),
        content=markdown,
        metadata={"properties": flat},
    )
