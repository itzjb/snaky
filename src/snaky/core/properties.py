"""Notion DB 속성을 사람이 읽는 글로 바꾼다. 검색·답변·위키가 같은 글을 본다."""

from __future__ import annotations

import re
from typing import Any

from snaky.core.types import SourceItem
from snaky.i18n import tw

# 관계 속성은 상대 페이지의 id만 담고 있어 읽거나 찾을 때 도움이 되지 않는다
_ID_RE = re.compile(r"[0-9a-f]{8}-?(?:[0-9a-f]{4}-?){3}[0-9a-f]{12}", re.IGNORECASE)


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return tw("예", "yes") if value else tw("아니오", "no")
    if isinstance(value, list):
        return ", ".join(filter(None, map(_text, value)))
    if isinstance(value, dict):
        # 수식과 롤업은 {"type": "number", "number": 3} 모양이다
        inner = value.get(str(value.get("type")))
        if inner is not None:
            return _text(inner)
        if value.get("start"):
            return " ~ ".join(str(value[key]) for key in ("start", "end") if value.get(key))
        return ""
    text = "" if value is None else str(value).strip()
    return "" if _ID_RE.fullmatch(text) else text


def property_texts(item: SourceItem) -> dict[str, str]:
    """값이 있는 속성만 이름과 글로 준다. 제목과 같은 값은 뺀다."""
    properties = item.metadata.get("properties")
    if not isinstance(properties, dict):
        return {}
    texts = {str(name): _text(value) for name, value in properties.items()}
    return {name: text for name, text in texts.items() if text and text != item.title}


def item_body(item: SourceItem) -> str:
    """본문 앞에 속성을 붙인다. DB 행은 본문 없이 속성만 있는 경우가 많다."""
    lines = [f"- {name}: {text}" for name, text in property_texts(item).items()]
    return "\n\n".join(filter(None, ["\n".join(lines), item.content.strip()]))
