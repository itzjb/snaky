"""팀 코드 로그인을 실제 MCP 클라이언트와 서버로 확인한다."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from pydantic import AnyUrl

from snaky.config import EmbeddingConfig, EndpointConfig, McpConfig, Settings, SpaceConfig
from snaky.core.llm import FakeLLM
from snaky.core.members import ensure_access, list_members, remove_member, renew_code
from snaky.core.tables import DIM
from snaky.serve import signin as signin_module
from snaky.serve.mcp_server import _build_http_app

CALLBACK = "http://localhost:3999/callback"
SHARED = "shared-token"


def make_settings(root: Path, url: str) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="http://localhost/v1", model="test"),
        embeddings=EmbeddingConfig(base_url="http://localhost/v1", model="embed", dim=DIM),
        database_url="postgresql+psycopg://unused",
        wiki_root=root,
        spaces={"demo": SpaceConfig()},
        mcp=McpConfig(space="demo", public_url=url),
        mcp_token=SHARED,
    )


@asynccontextmanager
async def running(db: Any, root: Path) -> AsyncIterator[str]:
    """빈 포트에 실제 서버를 띄운다."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://localhost:{port}"
    app = _build_http_app(
        make_settings(root, url), db.engine, FakeLLM(replies=lambda system, user: "{}", dim=DIM)
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    try:
        yield url
    finally:
        server.should_exit = True
        await task


class Memory:
    """클라이언트가 토큰과 등록 정보를 두는 곳."""

    def __init__(self) -> None:
        self.tokens: OAuthToken | None = None
        self.client: OAuthClientInformationFull | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        return self.client

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client = client_info


async def submit(page_url: str, name: str, code: str) -> httpx.Response:
    key = parse_qs(urlsplit(page_url).query)["request"][0]
    async with httpx.AsyncClient() as browser:
        return await browser.post(
            page_url.split("?")[0], data={"request": key, "name": name, "code": code}
        )


def sign_in(url: str, storage: Memory, name: str, code: str) -> OAuthClientProvider:
    """브라우저 대신 페이지를 열고 이름과 코드를 넣는다."""
    result: dict[str, str] = {}

    async def open_browser(authorize_url: str) -> None:
        async with httpx.AsyncClient(follow_redirects=True) as browser:
            page = await browser.get(authorize_url)
        assert page.status_code == 200
        assert "snaky에 연결" in page.text and "Claude Code" in page.text
        done = await submit(str(page.url), name, code)
        assert done.status_code == 303, done.text
        assert done.headers["location"].startswith(CALLBACK)
        query = parse_qs(urlsplit(done.headers["location"]).query)
        result.update(code=query["code"][0], state=query["state"][0])

    async def callback() -> tuple[str, str | None]:
        return result["code"], result["state"]

    return OAuthClientProvider(
        server_url=f"{url}/mcp",
        client_metadata=OAuthClientMetadata(
            client_name="Claude Code",
            redirect_uris=[AnyUrl(CALLBACK)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        ),
        storage=storage,
        redirect_handler=open_browser,
        callback_handler=callback,
    )


async def tool_names(url: str, auth: httpx.Auth) -> set[str]:
    async with (
        streamablehttp_client(f"{url}/mcp", auth=auth) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        return {tool.name for tool in (await session.list_tools()).tools}


async def ping(url: str, token: str) -> int:
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"{url}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json, text/event-stream",
            },
        )
    return response.status_code


async def prepare(db: Any) -> str:
    access = await ensure_access(db, "demo")
    await db.commit()
    return access.code


async def start_login(url: str) -> str:
    """클라이언트 등록부터 로그인 페이지 주소를 받기까지."""
    async with httpx.AsyncClient() as client:
        registered = await client.post(
            f"{url}/register",
            json={
                "client_name": "<b>Claude</b> Code",
                "redirect_uris": [CALLBACK],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        assert registered.status_code == 201, registered.text
        answer = await client.get(
            f"{url}/authorize",
            params={
                "client_id": registered.json()["client_id"],
                "redirect_uri": CALLBACK,
                "response_type": "code",
                "code_challenge": "x" * 43,
                "code_challenge_method": "S256",
                "state": "st",
            },
        )
    assert answer.status_code == 302, answer.text
    return answer.headers["location"]


async def test_member_signs_in_with_code_and_can_be_disconnected(
    db: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="snaky")
    code = await prepare(db)
    storage = Memory()
    async with running(db, tmp_path) as url:
        # 소문자와 빠진 줄표, 이름에 섞인 터미널 제어 문자도 받아들인다
        auth = sign_in(url, storage, "준호\x1b[31m", code.lower().replace("-", " "))
        assert "search" in await tool_names(url, auth)
        assert storage.tokens is not None
        token = storage.tokens.access_token

        [member] = await list_members(db, "demo")
        await db.rollback()
        assert member.name == "준호 [31m"
        assert "님이 MCP에 연결했습니다" in caplog.text and "\x1b" not in caplog.text
        assert token not in caplog.text and code not in caplog.text

        # 코드를 바꿔도 이미 연결된 사람은 그대로다
        await renew_code(db, "demo")
        await db.commit()
        assert await ping(url, token) != 401

        await remove_member(db, "demo", member.id)
        await db.commit()
        assert await ping(url, token) == 401
        assert await ping(url, SHARED) != 401
        assert await ping(url, "wrong") == 401


async def test_connection_survives_server_restart(db: Any, tmp_path: Path) -> None:
    code = await prepare(db)
    storage = Memory()
    async with running(db, tmp_path) as url:
        await tool_names(url, sign_in(url, storage, "준호", code))
    assert storage.tokens is not None
    async with running(db, tmp_path) as url:
        assert await ping(url, storage.tokens.access_token) != 401


async def test_wrong_code_is_rejected_then_blocked(
    db: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(signin_module, "WRONG_LIMIT", 3)
    code = await prepare(db)
    async with running(db, tmp_path) as url:
        page = await start_login(url)
        async with httpx.AsyncClient() as browser:
            shown = await browser.get(page)
        assert "&lt;b&gt;Claude" in shown.text and "<b>Claude" not in shown.text
        assert shown.headers["x-frame-options"] == "DENY"

        assert "이름을 넣어" in (await submit(page, " ", code)).text
        for _ in range(3):
            wrong = await submit(page, "준호", "AAAA-AAAA")
            assert wrong.status_code == 400
            assert "코드가 맞지 않습니다" in wrong.text
        blocked = await submit(page, "준호", code)
        assert blocked.status_code == 429
    assert await list_members(db, "demo") == []


async def test_login_request_works_once(db: Any, tmp_path: Path) -> None:
    code = await prepare(db)
    async with running(db, tmp_path) as url:
        page = await start_login(url)
        assert (await submit(page, "준호", code)).status_code == 303
        again = await submit(page, "준호", code)
        assert again.status_code == 400
        assert "다시 시작해 주세요" in again.text
        assert (await submit(page, "가" * 5000, code)).status_code == 413


@pytest.mark.parametrize(
    ("host", "allowed"),
    [("wiki.example.com", True), ("localhost:8765", True), ("evil.example.com", False)],
)
async def test_only_team_address_is_accepted(
    db: Any, tmp_path: Path, host: str, allowed: bool
) -> None:
    app: Any = _build_http_app(
        make_settings(tmp_path, "https://wiki.example.com"),
        db.engine,
        FakeLLM(replies=lambda system, user: "{}", dim=DIM),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=f"http://{host}") as client,
    ):
        response = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={
                "Authorization": f"Bearer {SHARED}",
                "Accept": "application/json, text/event-stream",
            },
        )
        unauthorized = await client.post("/mcp", json={})
        metadata = await client.get("/.well-known/oauth-authorization-server")
    assert (response.status_code != 421) is allowed
    assert unauthorized.status_code == 401
    assert "https://wiki.example.com/.well-known/" in unauthorized.headers["www-authenticate"]
    assert metadata.json()["token_endpoint"] == "https://wiki.example.com/token"
