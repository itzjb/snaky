"""Notion 페이지 → SourceItemIn 변환 테스트."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from snaky.collectors.notion.convert import page_to_item
from snaky.core.types import Kind, SourceItemIn

FIXTURES = Path(__file__).parent / "fixtures"
SPACE = "demo"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_meeting_database_sets_kind() -> None:
    meeting_page = fixture("meeting_page.json")
    regular_page = fixture("page.json")

    meeting = page_to_item(SPACE, meeting_page, "# 주간 회의", {"db-meeting-1"})
    other_db = page_to_item(SPACE, meeting_page, "# 주간 회의", {"db-other"})
    regular = page_to_item(SPACE, regular_page, "# 결제 설계", {"db-meeting-1"})

    assert meeting.kind is Kind.MEETING
    assert other_db.kind is Kind.PAGE
    assert regular.kind is Kind.PAGE


def test_page_to_item_maps_fields_and_flattens_properties() -> None:
    page = fixture("page.json")
    markdown = "# 결제 설계\n\n첫 문단입니다."
    item = page_to_item(SPACE, page, markdown, set())

    assert isinstance(item, SourceItemIn)
    assert item.space == SPACE
    assert item.source == "notion"
    assert item.kind is Kind.PAGE
    assert item.external_id == "1111aaaa-2222-3333-4444-555566667777"
    assert item.url == page["url"]
    assert item.title == "결제 설계"
    assert item.author == "Bob"
    assert item.created_at == datetime(2026, 12, 10, 1, 0, tzinfo=UTC)
    assert item.updated_at == datetime(2026, 12, 12, 5, 30, tzinfo=UTC)
    assert item.content == markdown
    assert item.parent_external_id is None
    assert item.metadata["properties"] == {
        "Name": "결제 설계",
        "Summary": "요약 본문",
        "Status": "In progress",
        "Priority": "High",
        "Tags": ["backend", "payment"],
        "Due": "2026-12-20",
        "Done": True,
        "Estimate": 3.5,
        "Spec": "https://example.com/spec",
        "Contact": "alice@example.com",
        "Owners": ["Bob", "Carol"],
    }


def test_meeting_page_uses_db_title_property() -> None:
    item = page_to_item(SPACE, fixture("meeting_page.json"), "", {"db-meeting-1"})

    assert item.title == "주간 회의 2026-12-14"
    assert item.metadata["properties"] == {"회의명": "주간 회의 2026-12-14"}
    assert item.author == "Bob"
