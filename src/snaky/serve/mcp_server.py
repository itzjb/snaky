"""snaky MCP 서버: 찾기·읽기만 담당하는 도구 5개."""

from __future__ import annotations

import asyncio
import contextlib
import difflib
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlsplit

import uvicorn
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.items import get_items, neighbors
from snaky.core.llm import LLM, LLMClient
from snaky.core.properties import property_texts
from snaky.core.tables import wiki_changes
from snaky.core.types import Kind, SourceItem
from snaky.i18n import tw
from snaky.search.searcher import Scope, Searcher
from snaky.serve.auth import ASGIApp, BearerAuthMiddleware
from snaky.serve.share import ANY_HOST, LOCAL_HOSTS, uses_code
from snaky.serve.signin import PAGE_PATH, TeamSignIn
from snaky.wiki.repo import WikiRepo


def _instructions() -> str:
    return tw(
        """권장 사용 순서
1. `index` 또는 `search`로 찾기
2. `read_page`로 읽기
3. 필요하면 `get_source`로 원문 확인
4. 답변에 각주 URL 인용""",
        """Recommended order
1. Find pages with `index` or `search`
2. Read them with `read_page`
3. Check the original with `get_source` if needed
4. Cite the footnote URLs in your answer""",
    )


SCOPES: frozenset[str] = frozenset({"wiki", "sources", "all"})


def _normalize_path(path: str) -> str:
    """페이지 경로에서 앞뒤 `/` 와 끝 `.md` 를 떼어낸다."""
    return path.strip().strip("/").removesuffix(".md")


def _parse_item_id(raw: str) -> int | None:
    """`s123`·`123` 을 정수 id 로 바꾼다. 잘못된 표기는 None."""
    text = raw.strip().removeprefix("s")
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _source_dict(item: SourceItem) -> dict[str, Any]:
    """도구 응답에 쓰는 원본 항목 표현."""
    return {
        "id": f"s{item.id}",
        "source": item.source,
        "kind": item.kind.value,
        "title": item.title,
        "author": item.author,
        "created_at": item.created_at.isoformat(),
        "url": item.url,
        "content": item.content,
        "properties": property_texts(item),
        "deleted": item.deleted,
    }


def _parse_since(since: str) -> datetime:
    """`YYYY-MM-DD` 또는 ISO 시각을 UTC 기준 datetime 으로 바꾼다."""
    parsed = datetime.fromisoformat(since)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _allowed_addresses(settings: Settings) -> TransportSecuritySettings:
    """이 컴퓨터와 팀 주소로 온 요청만 받는다. 악성 웹 페이지가 우회해 들어오는 것을 막는다."""
    hosts = [*LOCAL_HOSTS[:2], "[::1]"]
    if settings.mcp.host not in (*ANY_HOST, *LOCAL_HOSTS):
        hosts.append(settings.mcp.host)
    allowed = [f"{host}:*" for host in hosts]
    origins = [f"http://{host}:*" for host in hosts]
    if settings.mcp.public_url:
        allowed.append(urlsplit(settings.mcp.public_url).netloc)
        origins.append(settings.mcp.public_url)
    return TransportSecuritySettings(allowed_hosts=allowed, allowed_origins=origins)


def build_server(
    settings: Settings, engine: AsyncEngine, llm: LLM, signin: TeamSignIn | None = None
) -> FastMCP:
    """설정·DB·LLM 으로 MCP 서버와 도구 5개를 만든다. signin을 주면 코드 로그인을 붙인다."""
    space = settings.mcp.space
    repo = WikiRepo(settings.wiki_root / space)
    searcher = Searcher(engine, llm)

    auth: AuthSettings | None = None
    if signin is not None:
        base = settings.mcp.public_url
        auth = AuthSettings(
            issuer_url=AnyHttpUrl(base),
            resource_server_url=AnyHttpUrl(f"{base}/mcp"),
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            # 토큰은 이 서버가 만들고 DB에서 확인하므로 대상 주소를 따로 보지 않는다
            validate_token_resource=False,
        )
    server = FastMCP(
        "snaky",
        instructions=_instructions(),
        auth=auth,
        auth_server_provider=signin,
        transport_security=_allowed_addresses(settings),
    )
    if signin is not None:
        server.custom_route(PAGE_PATH, methods=["GET", "POST"])(signin.page)

    @server.tool(
        description=tw(
            "위키 페이지와 원본 항목을 키워드·의미로 검색한다.",
            "Search wiki pages and source records by keyword and meaning.",
        )
    )
    async def search(query: str, scope: str = "all", limit: int = 10) -> list[dict[str, Any]]:
        if scope not in SCOPES:
            raise ValueError(
                tw(
                    f"잘못된 scope: {scope} (wiki, sources, all 중 하나)",
                    f"Invalid scope: {scope} (use wiki, sources, or all)",
                )
            )
        hits = await searcher.search(space, query, cast(Scope, scope), limit)
        return [hit.model_dump(mode="json", exclude={"score"}) for hit in hits]

    @server.tool(
        description=tw(
            "위키 페이지 전체 마크다운을 읽는다. 각주 URL 이 포함된다.",
            "Read the full Markdown of a wiki page, including footnote URLs.",
        )
    )
    async def read_page(path: str) -> str:
        normalized = _normalize_path(path)
        text = repo.read(normalized)
        if text is not None:
            return text
        close = difflib.get_close_matches(normalized, repo.list_pages(), n=3, cutoff=0)
        lines = [tw(f"페이지 없음: {normalized}", f"Page not found: {normalized}")]
        if close:
            lines.append(tw("가까운 경로: ", "Similar paths: ") + ", ".join(close))
        return "\n".join(lines)

    @server.tool(
        description=tw(
            "원본 항목의 내용·작성자·시각·URL 과 앞뒤 메시지를 읽는다.",
            "Read a source record: content, author, time, URL, and nearby messages.",
        )
    )
    async def get_source(id: str, context: int = 0) -> dict[str, Any]:
        item_id = _parse_item_id(id)
        if item_id is None:
            return {"error": tw(f"잘못된 원본 id: {id}", f"Invalid source id: {id}")}
        async with engine.connect() as conn:
            items = await get_items(conn, [item_id])
            if not items:
                return {"error": tw(f"원본 없음: {id}", f"Source not found: {id}")}
            item = items[0]
            result = _source_dict(item)
            if item.kind == Kind.DIGEST:
                originals = await get_items(conn, item.metadata.get("message_ids") or [])
                result["messages"] = [_source_dict(entry) for entry in originals]
            before: list[dict[str, Any]] = []
            after: list[dict[str, Any]] = []
            if context > 0:
                around = await neighbors(conn, item, context, context)
                key = (item.created_at, item.id)
                before = [
                    _source_dict(entry) for entry in around if (entry.created_at, entry.id) < key
                ]
                after = [
                    _source_dict(entry) for entry in around if (entry.created_at, entry.id) > key
                ]
        result["before"] = before
        result["after"] = after
        return result

    @server.tool(
        description=tw(
            "지정한 시각 이후 성공한 위키 변경 기록을 최신순으로 읽는다.",
            "Read wiki changes since a given time, newest first.",
        )
    )
    async def recent_changes(since: str, limit: int = 20) -> list[dict[str, Any]]:
        try:
            start = _parse_since(since)
        except ValueError as exc:
            raise ValueError(
                tw(
                    f"잘못된 since 형식: {since}",
                    f"Invalid since value: {since}",
                )
            ) from exc
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(wiki_changes)
                    .where(
                        wiki_changes.c.space == space,
                        wiki_changes.c.ok.is_(True),
                        wiki_changes.c.at >= start,
                    )
                    .order_by(wiki_changes.c.at.desc(), wiki_changes.c.id.desc())
                    .limit(limit)
                )
            ).mappings()
            return [
                {
                    "at": row["at"].isoformat(),
                    "kind": row["kind"],
                    "pages": list(row["pages"]),
                    "reason": row["reason"],
                    "source_ids": [f"s{source_id}" for source_id in row["source_ids"]],
                    "commit": row["commit"],
                }
                for row in rows
            ]

    @server.tool(
        description=tw(
            "위키 전체 지도인 index.md 내용을 읽는다.",
            "Read index.md, the map of the whole wiki.",
        )
    )
    async def index() -> str:
        text = repo.read("index")
        if text is None:
            return tw("index.md 가 아직 없음", "index.md does not exist yet")
        return text

    return server


def _build_http_app(settings: Settings, engine: AsyncEngine, llm: LLM) -> ASGIApp:
    """Streamable HTTP 앱에 인증을 붙여 만든다.

    팀 주소가 브라우저 로그인을 지원하면 팀 코드로, 아니면 공용 토큰으로 확인한다.
    """
    url = settings.mcp.public_url
    if url and uses_code(url):
        signin = TeamSignIn(engine, settings.mcp.space, url, settings.mcp_token)
        return build_server(settings, engine, llm, signin).streamable_http_app()
    server = build_server(settings, engine, llm)
    return BearerAuthMiddleware(server.streamable_http_app(), settings.mcp_token)


async def serve_mcp(settings: Settings, stop: asyncio.Event | None = None) -> None:
    """MCP 서버를 Streamable HTTP 로 서빙한다.

    stop이 설정되면 uvicorn 서버의 should_exit를 올려 정상 종료한다.
    """
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    watcher: asyncio.Task[None] | None = None
    try:
        app = _build_http_app(settings, engine, llm)
        config = uvicorn.Config(
            app,
            host=settings.mcp.host,
            port=settings.mcp.port,
            # 자체 핸들러를 달지 않고 configure_logging 설정을 따르게 한다
            log_config=None,
        )
        server = uvicorn.Server(config)
        if stop is not None:

            async def watch_stop() -> None:
                await stop.wait()
                server.should_exit = True

            watcher = asyncio.create_task(watch_stop())
        await server.serve()
    finally:
        if watcher is not None:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
        await llm.aclose()
        await engine.dispose()


__all__: list[str] = ["build_server", "serve_mcp"]
