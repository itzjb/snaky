"""테스트 공통 설정."""

from __future__ import annotations

import asyncio
import importlib
import os
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from snaky.core.llm import FakeLLM
from snaky.core.migrate import upgrade_database
from snaky.core.tables import chunks, use_embedding_dim
from snaky.i18n import use_languages

# 명령 도움말은 snaky.cli를 불러올 때 정해진다. 설정 테스트에 남지 않게 바로 지운다
os.environ["SNAKY_LANGUAGE"] = "ko"
importlib.import_module("snaky.cli")
del os.environ["SNAKY_LANGUAGE"]

DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://postgres:snaky@localhost:5433/postgres"


def _async_url(url: str) -> str:
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def _database_url() -> str:
    return _async_url(os.environ.get("SNAKY_TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL))


@pytest.fixture(autouse=True)
def _korean() -> Iterator[None]:
    """테스트는 컴퓨터 언어와 상관없이 한국어로 시작한다. 영어는 test_i18n에서 고른다."""
    use_languages("ko", "ko")
    yield
    use_languages("ko", "ko")


@pytest.fixture(autouse=True)
def _restore_embedding_dim() -> Iterator[None]:
    """CLI·setup 테스트가 바꾼 전역 벡터 차원이 DB 테스트로 새지 않게 한다."""
    dim = chunks.c.embedding.type.dim  # pyright: ignore[reportAttributeAccessIssue]
    yield
    use_embedding_dim(dim)


@pytest.fixture(scope="session")
def migrated_schema() -> Iterator[str]:
    """테스트 세션마다 새 스키마를 만들어 마이그레이션을 적용한다."""
    schema = f"snaky_test_{uuid.uuid4().hex[:12]}"
    url = _database_url()

    async def run(sql: str) -> None:
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                await conn.execute(text(sql))
        finally:
            await engine.dispose()

    asyncio.run(run(f'CREATE SCHEMA "{schema}"'))
    upgrade_database(url, schema=schema)
    try:
        yield schema
    finally:
        asyncio.run(run(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


@pytest.fixture
async def db(migrated_schema: str) -> AsyncIterator[AsyncConnection]:
    """각 테스트마다 깨끗한 테이블을 가진 연결을 넘긴다."""
    engine = create_async_engine(
        _database_url(),
        connect_args={"options": f"-c search_path={migrated_schema},public"},
    )
    try:
        async with engine.connect() as conn:
            await conn.execute(
                text(
                    "TRUNCATE items, chunks, cursors, episodes, jobs, wiki_changes,"
                    " mcp_access, mcp_members RESTART IDENTITY"
                )
            )
            await conn.commit()
            yield conn
    finally:
        await engine.dispose()


@pytest.fixture
def fake_llm() -> FakeLLM:
    """네트워크 없이 쓰는 LLM 대역. 응답이 필요한 테스트는 직접 FakeLLM을 만든다."""
    return FakeLLM(replies=lambda system, user: "{}")
