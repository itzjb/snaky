from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent
from sqlalchemy import insert

from snaky.config import EmbeddingConfig, EndpointConfig, McpConfig, Settings, SpaceConfig
from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, wiki_changes
from snaky.core.types import Kind, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.serve.mcp_server import _build_http_app, build_server
from snaky.wiki.repo import WikiRepo

TOKEN = "secret-token"

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
PAGE = (
    "---\n"
    "title: 메인 DB 결정\n"
    "type: decision\n"
    "updated: 2026-12-10\n"
    "sources: [s1]\n"
    "---\n\n"
    "# 메인 DB 결정\n\n"
    "Postgres를 쓴다. [^1]\n\n"
    "[^1]: #db 채널 · 2026-12-10 · https://discord.com/channels/1/2/3\n"
)


def make_llm() -> FakeLLM:
    return FakeLLM(replies=lambda system, user: "{}", dim=DIM)


def make_settings(wiki_root: Path, mcp_token: str = "") -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="http://localhost/v1", model="test"),
        embeddings=EmbeddingConfig(base_url="http://localhost/v1", model="test-embed", dim=DIM),
        database_url="postgresql+psycopg://unused",
        wiki_root=wiki_root,
        spaces={"demo": SpaceConfig()},
        mcp=McpConfig(space="demo"),
        mcp_token=mcp_token,
    )


@asynccontextmanager
async def running_lifespan(app: Any) -> AsyncIterator[None]:
    """uvicorn 대신 ASGI lifespan 을 직접 돌려 세션 매니저를 시작한다."""
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await inbox.put({"type": "lifespan.startup"})
    started = asyncio.Event()
    failure: list[str] = []

    async def receive() -> dict[str, Any]:
        return await inbox.get()

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "lifespan.startup.complete":
            started.set()
        elif message["type"] == "lifespan.startup.failed":
            failure.append(message.get("message", ""))
            started.set()

    task = asyncio.create_task(app({"type": "lifespan"}, receive, send))
    await started.wait()
    if failure:
        task.cancel()
        raise RuntimeError(f"lifespan 시작 실패: {failure[0]}")
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        await task


def make_item(**overrides: object) -> SourceItemIn:
    values: dict[str, object] = {
        "space": "demo",
        "source": "discord",
        "kind": Kind.MESSAGE,
        "external_id": "m1",
        "url": "https://discord.com/channels/1/2/m1",
        "author": "alice",
        "created_at": BASE,
        "updated_at": BASE,
        "title": None,
        "content": "hello",
        "metadata": {"channel_id": "c1"},
    }
    values.update(overrides)
    return SourceItemIn.model_validate(values)


def payload(result: CallToolResult) -> Any:
    """도구 결과에서 구조화 출력(없으면 텍스트)을 꺼낸다."""
    if result.isError:
        raise AssertionError(f"도구 오류: {result.content}")
    structured = result.structuredContent
    if structured is not None:
        if set(structured) == {"result"}:
            return structured["result"]
        return structured
    assert result.content, "도구 결과가 비었다"
    first = result.content[0]
    assert isinstance(first, TextContent), f"텍스트 결과가 아니다: {type(first)}"
    return json.loads(first.text)


def error_text(result: CallToolResult) -> str:
    assert result.content, "도구 오류 본문이 비었다"
    first = result.content[0]
    assert isinstance(first, TextContent), f"텍스트 결과가 아니다: {type(first)}"
    return first.text


async def test_tools_listed_with_five_names(db, tmp_path):
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        listed = await session.list_tools()

    assert {tool.name for tool in listed.tools} == {
        "search",
        "read_page",
        "get_source",
        "recent_changes",
        "index",
    }
    assert server.instructions is not None
    for phrase in ("index", "search", "read_page", "get_source", "각주 URL"):
        assert phrase in server.instructions


async def test_read_page_includes_footnote_urls(db, tmp_path):
    WikiRepo(tmp_path / "demo").write("decisions/main-db", PAGE)
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("read_page", {"path": "/decisions/main-db.md"})

    text = payload(result)
    assert "메인 DB 결정" in text
    assert "https://discord.com/channels/1/2/3" in text


async def test_read_page_missing_lists_close_paths(db, tmp_path):
    WikiRepo(tmp_path / "demo").write("decisions/main-db", PAGE)
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("read_page", {"path": "decisions/main-dbb"})

    text = payload(result)
    assert "페이지 없음" in text
    assert "decisions/main-db" in text


async def test_get_source_accepts_s_prefix_and_context(db, tmp_path):
    first, _ = await upsert_item(
        db,
        make_item(external_id="m1", created_at=BASE, content="첫 메시지", url="https://ex/1"),
    )
    middle, _ = await upsert_item(
        db,
        make_item(
            external_id="m2",
            created_at=BASE + timedelta(minutes=1),
            content="가운데 메시지",
            url="https://ex/2",
        ),
    )
    last, _ = await upsert_item(
        db,
        make_item(
            external_id="m3",
            created_at=BASE + timedelta(minutes=2),
            content="마지막 메시지",
            url="https://ex/3",
        ),
    )
    await db.commit()
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        prefixed = payload(
            await session.call_tool("get_source", {"id": f"s{middle.id}", "context": 1})
        )
        bare = payload(await session.call_tool("get_source", {"id": str(middle.id)}))

    assert prefixed["id"] == f"s{middle.id}"
    assert prefixed["content"] == "가운데 메시지"
    assert prefixed["url"] == "https://ex/2"
    assert prefixed["author"] == "alice"
    assert prefixed["deleted"] is False
    assert [entry["id"] for entry in prefixed["before"]] == [f"s{first.id}"]
    assert [entry["id"] for entry in prefixed["after"]] == [f"s{last.id}"]
    assert set(prefixed["before"][0]) == {
        "id",
        "source",
        "kind",
        "title",
        "author",
        "created_at",
        "url",
        "content",
        "properties",
        "deleted",
    }

    assert bare["id"] == f"s{middle.id}"
    assert bare["before"] == []
    assert bare["after"] == []


async def test_get_source_reports_bad_id(db, tmp_path):
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        bad = payload(await session.call_tool("get_source", {"id": "nope"}))
        missing = payload(await session.call_tool("get_source", {"id": "s999999"}))

    assert "error" in bad
    assert "error" in missing


async def test_recent_changes_filters_space_ok_and_since(db, tmp_path):
    await db.execute(
        insert(wiki_changes),
        [
            {
                "space": "demo",
                "at": BASE - timedelta(days=3),
                "commit": "old",
                "kind": "ingest",
                "pages": ["topics/old"],
                "source_ids": [1],
                "reason": "오래된 변경",
                "ok": True,
            },
            {
                "space": "demo",
                "at": BASE,
                "commit": "new",
                "kind": "ingest",
                "pages": ["topics/new"],
                "source_ids": [2, 3],
                "reason": "새 변경",
                "ok": True,
            },
            {
                "space": "demo",
                "at": BASE,
                "commit": None,
                "kind": "rollback",
                "pages": ["topics/bad"],
                "source_ids": [],
                "reason": "실패한 변경",
                "ok": False,
            },
            {
                "space": "other",
                "at": BASE,
                "commit": "other",
                "kind": "ingest",
                "pages": ["topics/other"],
                "source_ids": [],
                "reason": "다른 스페이스",
                "ok": True,
            },
        ],
    )
    await db.commit()
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        changes = payload(
            await session.call_tool(
                "recent_changes",
                {"since": (BASE - timedelta(days=1)).date().isoformat(), "limit": 10},
            )
        )

    assert [change["reason"] for change in changes] == ["새 변경"]
    assert changes[0]["at"] == BASE.isoformat()
    assert changes[0]["kind"] == "ingest"
    assert changes[0]["pages"] == ["topics/new"]
    assert changes[0]["source_ids"] == ["s2", "s3"]
    assert changes[0]["commit"] == "new"


async def test_index_returns_index_page(db, tmp_path):
    WikiRepo(tmp_path / "demo").write("index", "# 목차\n- topics/main-db\n")
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        text = payload(await session.call_tool("index", {}))

    assert text.startswith("# 목차")
    assert "topics/main-db" in text


async def test_index_reports_missing_page(db, tmp_path):
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        text = payload(await session.call_tool("index", {}))

    assert "index.md" in text
    assert "없" in text


async def test_search_returns_dicts_without_score(db, tmp_path):
    llm = make_llm()
    item, _ = await upsert_item(db, make_item(content="DB는 Postgres로 간다"))
    await db.commit()
    await Indexer(db.engine, llm).index_item(item)
    server = build_server(make_settings(tmp_path), db.engine, llm)

    async with create_connected_server_and_client_session(server) as session:
        hits = payload(await session.call_tool("search", {"query": "DB"}))

    assert isinstance(hits, list)
    assert hits
    assert hits[0]["kind"] == "item"
    assert hits[0]["ref"] == f"s{item.id}"
    assert "score" not in hits[0]
    assert set(hits[0]) == {"kind", "ref", "title", "snippet", "date", "url"}


async def test_search_rejects_unknown_scope(db, tmp_path):
    server = build_server(make_settings(tmp_path), db.engine, make_llm())

    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool("search", {"query": "DB", "scope": "nonsense"})

    assert result.isError
    assert "scope" in error_text(result)


async def test_request_without_token_is_401(db, tmp_path):
    app = _build_http_app(make_settings(tmp_path, mcp_token=TOKEN), db.engine, make_llm())
    transport = httpx.ASGITransport(app=app)

    async with running_lifespan(app), httpx.AsyncClient(
        transport=transport, base_url="http://snaky.test"
    ) as client:
        missing = await client.get("/mcp")
        wrong = await client.get("/mcp", headers={"Authorization": "Bearer wrong-token"})
        valid = await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            content=b"{}",
        )

    assert missing.status_code == 401
    assert missing.json() == {"error": "unauthorized"}
    assert wrong.status_code == 401
    assert valid.status_code != 401
