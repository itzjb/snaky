from __future__ import annotations

import os

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    ARRAY,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB


def embedding_dim() -> int:
    """마이그레이션 시점의 임베딩 차원을 환경 변수에서 읽는다."""
    raw = os.environ.get("SNAKY_EMBEDDINGS__DIM")
    return int(raw) if raw else 1024


DIM = embedding_dim()

metadata = MetaData()

items = Table(
    "items",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("space", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("external_id", Text, nullable=False),
    Column("url", Text, nullable=False),
    Column("author", Text),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    Column("parent_external_id", Text),
    Column("title", Text),
    Column("content", Text, nullable=False),
    Column("metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("ingest_excluded", Boolean, nullable=False, server_default=text("false")),
    Column("version", Integer, nullable=False),
    Column("deleted", Boolean, nullable=False, server_default=text("false")),
    # Discord 메시지가 정리본에 들어갔는지. 다른 원본에서는 쓰지 않는다
    Column("digested", Boolean, nullable=False, server_default=text("false")),
    Column("fetched_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("space", "source", "external_id", "version", name="uq_items_version"),
)
Index(
    "ix_items_lookup",
    items.c.space,
    items.c.source,
    items.c.external_id,
    items.c.version.desc(),
)

chunks = Table(
    "chunks",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("space", Text, nullable=False),
    Column("owner_type", Text, nullable=False),
    Column("owner_ref", Text, nullable=False),
    Column("ord", Integer, nullable=False),
    Column("text", Text, nullable=False),
    # 비어 있으면 아직 임베딩하지 못한 청크다. 낱말 검색에는 나온다
    Column("embedding", Vector(DIM)),
    CheckConstraint("owner_type IN ('item', 'page')", name="ck_chunks_owner_type"),
)
Index(
    "ix_chunks_text_trgm",
    chunks.c.text,
    postgresql_using="gin",
    postgresql_ops={"text": "gin_trgm_ops"},
)
Index(
    "ix_chunks_embedding_hnsw",
    chunks.c.embedding,
    postgresql_using="hnsw",
    postgresql_ops={"embedding": "vector_cosine_ops"},
)

cursors = Table(
    "cursors",
    metadata,
    Column("space", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("scope", Text, nullable=False),
    Column("value", Text, nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    PrimaryKeyConstraint("space", "source", "scope"),
)

episodes = Table(
    "episodes",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("space", Text, nullable=False),
    Column("key", Text, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("source", Text, nullable=False),
    Column("lane", Text, nullable=False),
    Column("episode_at", DateTime(timezone=True), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("last_item_at", DateTime(timezone=True), nullable=False),
    Column("status", Text, nullable=False),
    Column("item_ids", ARRAY(Integer), nullable=False, server_default=text("'{}'::int[]")),
    Column("final", Boolean, nullable=False, server_default=text("false")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("last_error", Text),
    UniqueConstraint("space", "key", "revision", name="uq_episodes_revision"),
    CheckConstraint("lane IN ('live', 'backfill')", name="ck_episodes_lane"),
    CheckConstraint(
        "status IN ('open', 'ready', 'running', 'done', 'failed')",
        name="ck_episodes_status",
    ),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("space", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("lane", Text, nullable=False),
    Column("payload", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("status", Text, nullable=False, server_default=text("'queued'")),
    Column("due_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    Column("last_error", Text),
    CheckConstraint("lane IN ('live', 'backfill')", name="ck_jobs_lane"),
    CheckConstraint(
        "status IN ('queued', 'running', 'done', 'failed')",
        name="ck_jobs_status",
    ),
)

wiki_changes = Table(
    "wiki_changes",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("space", Text, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("commit", Text),
    Column("kind", Text, nullable=False),
    Column("episode_id", Integer),
    Column("pages", ARRAY(Text), nullable=False, server_default=text("'{}'::text[]")),
    Column("source_ids", ARRAY(Integer), nullable=False, server_default=text("'{}'::int[]")),
    Column("reason", Text, nullable=False),
    Column("ok", Boolean, nullable=False),
    Column("error", Text),
    CheckConstraint("kind IN ('ingest', 'rollback')", name="ck_wiki_changes_kind"),
)

mcp_access = Table(
    "mcp_access",
    metadata,
    Column("space", Text, primary_key=True),
    Column("code", Text, nullable=False),
    Column("url", Text, nullable=False, server_default=text("''")),
)

mcp_members = Table(
    "mcp_members",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("space", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("client_id", Text, nullable=False),
    Column("client", JSONB, nullable=False),
    Column("token_hash", Text, nullable=False, unique=True),
    Column("connected_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("seen_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("space", "client_id", name="uq_mcp_members_client"),
)


def use_embedding_dim(dim: int) -> None:
    """설정의 임베딩 차원을 벡터 열에 반영한다. 엔진을 만들기 전에 부른다.

    `.env`와 YAML 값은 `os.environ`에 없으므로 import 시점의 DIM만으로는 알 수 없다.
    """
    chunks.c.embedding.type.dim = dim  # pyright: ignore[reportAttributeAccessIssue]
