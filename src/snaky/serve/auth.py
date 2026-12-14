"""MCP 서버의 Bearer 토큰 인증."""

from __future__ import annotations

import hmac
import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Any

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

_UNAUTHORIZED_BODY = json.dumps({"error": "unauthorized"}).encode()
_UNAUTHORIZED_HEADERS = [
    (b"content-type", b"application/json"),
    (b"www-authenticate", b"Bearer"),
    (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode()),
]


class BearerAuthMiddleware:
    """`Authorization: Bearer <token>` 를 검사하는 순수 ASGI 미들웨어.

    HTTP 요청만 검사하고 lifespan·websocket 등 다른 scope 는 그대로 통과시킨다.
    설정된 토큰이 빈 문자열이면 모든 요청을 401 로 막는다.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._authorized(scope):
            await self.app(scope, receive, send)
            return
        await send({"type": "http.response.start", "status": 401, "headers": _UNAUTHORIZED_HEADERS})
        await send({"type": "http.response.body", "body": _UNAUTHORIZED_BODY})

    def _authorized(self, scope: Scope) -> bool:
        if not self.token:
            return False
        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"authorization")
        if raw is None:
            return False
        value = raw.decode("latin-1")
        scheme, separator, credential = value.partition(" ")
        if not separator or scheme.lower() != "bearer":
            return False
        return hmac.compare_digest(credential.encode("utf-8"), self.token.encode("utf-8"))
