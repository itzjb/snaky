from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

Source = Literal["github", "discord", "notion"]
Lane = Literal["live", "backfill"]


class Kind(StrEnum):
    PR = "pr"
    ISSUE = "issue"
    DISCUSSION = "discussion"
    COMMENT = "comment"
    REVIEW = "review"
    COMMIT = "commit"
    DOC_FILE = "doc_file"
    CODE_FILE = "code_file"
    MESSAGE = "message"
    PAGE = "page"
    MEETING = "meeting"
    # Discord 대화를 주제별로 정리한 글
    DIGEST = "digest"


class SourceItemIn(BaseModel):
    space: str
    source: Source
    kind: Kind
    external_id: str
    url: str
    author: str | None = None
    created_at: datetime
    updated_at: datetime
    parent_external_id: str | None = None
    title: str | None = None
    content: str
    metadata: dict = Field(default_factory=dict)
    ingest_excluded: bool = False


class SourceItem(SourceItemIn):
    id: int
    version: int
    deleted: bool
