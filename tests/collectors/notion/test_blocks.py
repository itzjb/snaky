"""Notion 블록 → 마크다운 변환 테스트."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from snaky.collectors.notion.blocks import blocks_to_markdown

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> list[dict[str, Any]]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_headings_lists_code_to_markdown() -> None:
    markdown = blocks_to_markdown(fixture("blocks.json"))
    lines = markdown.splitlines()

    assert lines[0] == "첫 문단입니다."
    assert "# 회의록" in lines
    assert "## 안건" in lines
    assert "### 세부 사항" in lines
    assert "- 항목 하나" in lines
    assert "1. 첫째" in lines
    assert "1. 둘째" in lines
    assert "- [x] 완료 항목" in lines
    assert "- [ ] 미완료 항목" in lines
    assert "> 인용 문장" in lines
    assert "> 💡 중요한 안내" in lines
    assert "```python\nprint('hi')\nprint('bye')\n```" in markdown
    assert "---" in lines
    child_page_url = "https://www.notion.so/b14"
    assert f"[설계 노트]({child_page_url})" in lines


def test_table_renders_markdown_rows() -> None:
    markdown = blocks_to_markdown(fixture("blocks.json"))
    lines = markdown.splitlines()

    header_index = lines.index("| 이름 | 역할 |")
    assert lines[header_index + 1] == "| --- | --- |"
    assert lines[header_index + 2] == "| alice | 백엔드 |"


def test_nested_toggle_children_indented() -> None:
    markdown = blocks_to_markdown(fixture("toggle.json"))

    assert markdown.splitlines() == [
        "- 토글 제목",
        "  - 자식 항목",
        "    손자 문단",
    ]


def test_unknown_block_with_text_kept() -> None:
    blocks = [
        {
            "id": "u1",
            "type": "unsupported_widget",
            "unsupported_widget": {
                "rich_text": [{"plain_text": "알 수 없는 블록 본문"}]
            },
        },
        {
            "id": "u2",
            "type": "image",
            "image": {"type": "external", "external": {"url": "https://e/a.png"}},
        },
    ]
    markdown = blocks_to_markdown(blocks)

    assert markdown == "알 수 없는 블록 본문"
    assert "알 수 없는 블록 본문" in blocks_to_markdown(fixture("blocks.json"))
