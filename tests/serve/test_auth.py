from __future__ import annotations

from typing import Any

import httpx

from snaky.serve.auth import BearerAuthMiddleware

TOKEN = "secret-token"


async def ok_app(scope: Any, receive: Any, send: Any) -> None:
    """인증을 통과했을 때만 도달하는 최소 ASGI 앱."""
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/plain; charset=utf-8")],
        }
    )
    await send({"type": "http.response.body", "body": b"ok"})


def make_client(token: str) -> httpx.AsyncClient:
    app = BearerAuthMiddleware(ok_app, token)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://snaky.test")


async def test_request_without_token_is_401() -> None:
    async with make_client(TOKEN) as client:
        response = await client.get("/mcp")

    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["www-authenticate"] == "Bearer"


async def test_request_with_wrong_token_is_401() -> None:
    async with make_client(TOKEN) as client:
        response = await client.get("/mcp", headers={"Authorization": "Bearer wrong-token"})

    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}


async def test_request_with_valid_token_passes() -> None:
    async with make_client(TOKEN) as client:
        response = await client.get("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.status_code == 200
    assert response.text == "ok"


async def test_lowercase_bearer_scheme_is_allowed() -> None:
    async with make_client(TOKEN) as client:
        response = await client.get("/mcp", headers={"Authorization": f"bearer {TOKEN}"})

    assert response.status_code == 200
    assert response.text == "ok"


async def test_empty_configured_token_rejects_even_empty_credential() -> None:
    async with make_client("") as client:
        response = await client.get("/mcp", headers={"Authorization": "Bearer "})

    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}


async def test_lifespan_scope_passes_through() -> None:
    reached = False

    async def app(scope: Any, receive: Any, send: Any) -> None:
        nonlocal reached
        reached = True
        await send({"type": "lifespan.startup.complete"})

    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "lifespan.startup"}

    async def send(message: Any) -> None:
        sent.append(message)

    middleware = BearerAuthMiddleware(app, TOKEN)
    await middleware({"type": "lifespan"}, receive, send)

    assert reached
    assert sent == [{"type": "lifespan.startup.complete"}]
