"""팀 코드로 MCP에 로그인하는 페이지와 OAuth 제공자.

MCP 클라이언트가 브라우저를 열면 이름과 팀 코드를 받고, 그 사람 전용 토큰을 준다.
로그인이 끝나기 전의 정보는 누구나 만들 수 있으므로 메모리에만, 개수를 정해 두고 담는다.
"""

from __future__ import annotations

import hmac
import logging
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from jinja2 import Environment, PackageLoader
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from snaky.core.members import (
    add_member,
    clean_name,
    ensure_access,
    find_client,
    find_member,
    remove_token,
    same_code,
)
from snaky.i18n import screen_language, tr

logger = logging.getLogger(__name__)

PAGE_PATH = "/connect"
SHARED = "shared"
REQUEST_SECONDS = 600
CODE_SECONDS = 60
PENDING_LIMIT = 500
CLIENT_BYTES = 8_000
FORM_BYTES = 4_000
# 주소를 아는 누구나 시도할 수 있다. 터널 뒤에서는 접속자 IP를 믿을 수 없어 전체로 센다
WRONG_LIMIT = 20
WRONG_SECONDS = 600

_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"
    ),
}


class _Pending[T](OrderedDict[str, T]):
    """오래된 것부터 버리는 크기 제한 저장소."""

    def put(self, key: str, value: T) -> None:
        self[key] = value
        while len(self) > PENDING_LIMIT:
            self.popitem(last=False)


@dataclass(frozen=True)
class _Request:
    client: OAuthClientInformationFull
    params: AuthorizationParams
    expires_at: float


@dataclass(frozen=True)
class _Issued:
    code: AuthorizationCode
    name: str


class TeamSignIn(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(
        self, engine: AsyncEngine, space: str, public_url: str, shared_token: str
    ) -> None:
        self._engine = engine
        self._space = space
        self._public_url = public_url
        self._shared_token = shared_token
        self._clients: _Pending[OAuthClientInformationFull] = _Pending()
        self._requests: _Pending[_Request] = _Pending()
        self._issued: _Pending[_Issued] = _Pending()
        self._wrong: deque[float] = deque()
        self._template = Environment(
            loader=PackageLoader("snaky.serve", "pages"), autoescape=True
        ).get_template("connect.html")

    # ── OAuth ──────────────────────────────────────────────────────────

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id in self._clients:
            return self._clients[client_id]
        async with self._engine.connect() as conn:
            saved = await find_client(conn, self._space, client_id)
        return OAuthClientInformationFull.model_validate(saved) if saved else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if len(client_info.model_dump_json()) > CLIENT_BYTES:
            raise RegistrationError(
                "invalid_client_metadata",
                tr(
                    "등록 정보가 너무 깁니다",
                    "The registration is too large",
                ),
            )
        assert client_info.client_id is not None
        self._clients.put(client_info.client_id, client_info)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        key = secrets.token_urlsafe(24)
        self._requests.put(key, _Request(client, params, time.time() + REQUEST_SECONDS))
        return construct_redirect_uri(f"{self._public_url}{PAGE_PATH}", request=key)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        issued = self._issued.get(authorization_code)
        return issued.code if issued else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        # 같은 코드로 두 번 받지 못하게 먼저 꺼낸다
        issued = self._issued.pop(authorization_code.code, None)
        if issued is None:
            raise TokenError(
                "invalid_grant",
                tr(
                    "이미 쓴 코드입니다",
                    "This code was already used",
                ),
            )
        client_id = authorization_code.client_id
        async with self._engine.begin() as conn:
            token = await add_member(
                conn, self._space, issued.name, client_id, client.model_dump(mode="json")
            )
        self._clients.pop(client_id, None)
        logger.info(
            tr(
                "%s 님이 MCP에 연결했습니다",
                "%s connected to MCP",
            ),
            issued.name,
            extra={"mark": "✓"},
        )
        # 요청마다 DB에서 확인하므로 만료 대신 연결을 끊는 것으로 막는다
        return OAuthToken(access_token=token, scope=" ".join(authorization_code.scopes) or None)

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        return None

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        raise TokenError(
            "invalid_grant",
            tr(
                "갱신 토큰을 쓰지 않습니다",
                "Refresh tokens are not used",
            ),
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        # setup이 만든 공용 토큰으로 이미 등록한 사람도 계속 쓸 수 있다
        if self._shared_token and hmac.compare_digest(
            token.encode(), self._shared_token.encode()
        ):
            return AccessToken(token=token, client_id=SHARED, scopes=[])
        async with self._engine.begin() as conn:
            member = await find_member(conn, self._space, token)
        if member is None:
            return None
        return AccessToken(
            token=token, client_id=member.client_id, scopes=[], subject=member.name
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        async with self._engine.begin() as conn:
            await remove_token(conn, self._space, token.token)

    # ── 페이지 ─────────────────────────────────────────────────────────

    def _page(self, status: int = 200, **values: object) -> Response:
        return HTMLResponse(
            self._template.render(tr=tr, lang=screen_language(), **values), status, _HEADERS
        )

    def _form(
        self, key: str, request: _Request, name: str = "", error: str = "", status: int = 200
    ) -> Response:
        target = request.params.redirect_uri
        return self._page(
            status,
            key=key,
            name=name,
            error=error,
            app=clean_name(request.client.client_name or "") or tr("MCP 프로그램", "an MCP app"),
            # 로그인 결과가 다른 곳으로 가면 알아볼 수 있게 보여 준다
            destination=(
                tr(
                    "이 컴퓨터",
                    "this computer",
                )
                if target.host in ("localhost", "127.0.0.1", "[::1]")
                else target.host or tr(f"{target.scheme} 앱", f"{target.scheme} app")
            ),
        )

    def _blocked(self) -> bool:
        now = time.monotonic()
        while self._wrong and now - self._wrong[0] > WRONG_SECONDS:
            self._wrong.popleft()
        return len(self._wrong) >= WRONG_LIMIT

    async def page(self, http: Request) -> Response:
        """GET은 입력 화면을, POST는 코드를 확인하고 프로그램으로 돌려보낸다."""
        fields: dict[str, str] = {}
        if http.method == "POST":
            body = bytearray()
            async for chunk in http.stream():
                body += chunk
                if len(body) > FORM_BYTES:
                    return self._page(413, expired=True)
            http._body = bytes(body)  # 이미 읽은 본문을 폼 해석기에 넘긴다
            form = await http.form()
            fields = {name: value for name, value in form.items() if isinstance(value, str)}
        key = fields.get("request") or http.query_params.get("request", "")
        request = self._requests.get(key)
        if request is None or request.expires_at < time.time():
            return self._page(400, expired=True)
        if http.method != "POST":
            return self._form(key, request)

        name = clean_name(fields.get("name", ""))
        if not name:
            return self._form(
                key,
                request,
                error=tr(
                    "이름을 넣어 주세요.",
                    "Enter your name.",
                ),
                status=400,
            )
        if self._blocked():
            error = tr(
                "코드를 여러 번 틀려 잠시 막았습니다. 10분 뒤 다시 해 주세요.",
                "Too many wrong codes. Try again in 10 minutes.",
            )
            return self._form(key, request, name, error, 429)
        async with self._engine.begin() as conn:
            access = await ensure_access(conn, self._space)
        if not same_code(fields.get("code", ""), access.code):
            self._wrong.append(time.monotonic())
            if self._blocked():
                logger.warning(
                    tr(
                        "팀 코드를 %d번 틀려 10분 동안 새 연결을 막습니다",
                        "Wrong team code %d times. Blocking new sign-ins for 10 minutes",
                    ),
                    WRONG_LIMIT,
                )
            error = tr(
                "코드가 맞지 않습니다. 팀에서 받은 코드를 다시 확인해 주세요.",
                "That code is not right. Check the code your team sent you.",
            )
            return self._form(key, request, name, error, 400)

        # 확인하는 사이 같은 요청이 먼저 끝났을 수 있다
        if self._requests.pop(key, None) is None:
            return self._page(400, expired=True)
        params = request.params
        assert request.client.client_id is not None
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=params.scopes or [],
            expires_at=time.time() + CODE_SECONDS,
            client_id=request.client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        self._issued.put(code.code, _Issued(code, name))
        target = construct_redirect_uri(
            str(params.redirect_uri), code=code.code, state=params.state
        )
        return RedirectResponse(target, 303, {"Cache-Control": "no-store"})


__all__: list[str] = ["PAGE_PATH", "TeamSignIn"]
