"""setup 마법사가 쓰는 모델·임베딩 차원·Discord 조회 함수.

DB나 설정 파일을 건드리지 않는다.
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

from snaky.i18n import tr

DISCORD_API_BASE = "https://discord.com/api/v10"
TIMEOUT_SECONDS = 10.0
TEXT_CHANNEL_TYPES = (0, 5)
# 봇 초대 권한: 채널 보기, 메시지 보내기, 메시지 기록 읽기
DISCORD_BOT_PERMISSIONS = 1 << 10 | 1 << 11 | 1 << 16
# Message Content Intent. 인증된 봇은 18번, 작은 봇은 19번 비트가 켜진다.
DISCORD_MESSAGE_CONTENT_FLAGS = 1 << 18 | 1 << 19

GITHUB_API_BASE = "https://api.github.com"
NOTION_API_BASE = "https://api.notion.com/v1"
# 검색 결과에서 데이터 소스가 아니라 DB ID를 받으려면 이 버전이어야 한다.
NOTION_SEARCH_VERSION = "2022-06-28"

LOCAL_LLM_SERVERS = (
    ("Ollama", "http://localhost:11434/v1"),
    ("LM Studio", "http://localhost:1234/v1"),
    ("vLLM", "http://localhost:8000/v1"),
)
LOCAL_TIMEOUT_SECONDS = 0.7
REASON_CHARS = 200
ANTHROPIC_VERSION = "2023-06-01"


class DiscoveryError(RuntimeError):
    """외부 서비스 조회에 실패했을 때."""

    def __init__(self, message: str, status: int | None = None, reason: str = "") -> None:
        super().__init__(message)
        self.status = status
        # 서버가 응답 본문에 적어 준 이유
        self.reason = reason

    @property
    def hint(self) -> str:
        """사용자가 무엇을 고쳐야 하는지 알려 주는 한 줄."""
        if self.status in (401, 403):
            return tr(
                f"키나 토큰이 거부됐습니다 (HTTP {self.status}).",
                f"The key or token was rejected (HTTP {self.status}).",
            )
        if self.status == 404:
            return tr("주소를 찾을 수 없습니다 (HTTP 404).", "Address not found (HTTP 404).")
        if self.status is not None and self.reason:
            return tr(
                f"서버가 오류를 돌려줬습니다 (HTTP {self.status}): {self.reason}",
                f"The server returned an error (HTTP {self.status}): {self.reason}",
            )
        if self.status is not None:
            return tr(
                f"서버가 오류를 돌려줬습니다 (HTTP {self.status}).",
                f"The server returned an error (HTTP {self.status}).",
            )
        return str(self)


class DiscordGuild(BaseModel):
    id: int
    name: str


class DiscordChannel(BaseModel):
    id: int
    name: str


class DiscordApp(BaseModel):
    id: int
    message_content: bool

    @property
    def invite_url(self) -> str:
        return (
            "https://discord.com/oauth2/authorize"
            f"?client_id={self.id}&scope=bot&permissions={DISCORD_BOT_PERMISSIONS}"
        )


class LocalServer(BaseModel):
    name: str
    base_url: str


class NotionTarget(BaseModel):
    id: str
    title: str
    is_database: bool


def _bearer_headers(api_key: str) -> dict[str, str]:
    if not api_key or api_key == "none":
        return {}
    return {"Authorization": f"Bearer {api_key}"}


def _is_anthropic(url: str) -> bool:
    return httpx.URL(url).host == "api.anthropic.com"


def _error_reason(response: httpx.Response) -> str:
    """오류 응답의 설명을 한 줄로 꺼낸다. 보낸 키가 되돌아오면 가린다."""
    try:
        data = response.json()
    except ValueError:
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    found = error.get("message") if isinstance(error, dict) else error
    if not isinstance(found, str):
        found = data.get("message") if isinstance(data, dict) else None
    if not isinstance(found, str):
        return ""
    for name in ("authorization", "x-api-key"):
        for secret in response.request.headers.get(name, "").split()[-1:]:
            found = found.replace(secret, "***")
    return " ".join(found.split())[:REASON_CHARS]


def _request_json(method: str, url: str, **kwargs: Any) -> Any:
    kwargs.setdefault("timeout", TIMEOUT_SECONDS)
    try:
        response = httpx.request(method, url, **kwargs)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise DiscoveryError(
            tr(
                f"{url} 요청 실패: {exc}",
                f"Request to {url} failed: {exc}",
            )
        ) from exc
    if not response.is_success:
        raise DiscoveryError(
            tr(
                f"{url} 응답 오류: HTTP {response.status_code}",
                f"{url} returned HTTP {response.status_code}",
            ),
            status=response.status_code,
            reason=_error_reason(response),
        )
    try:
        return response.json()
    except ValueError as exc:
        raise DiscoveryError(
            tr(
                f"{url} 응답을 JSON으로 읽지 못함",
                f"Could not read the reply from {url} as JSON",
            )
        ) from exc


def discover_models(base_url: str, api_key: str) -> list[str]:
    """OpenAI 호환 /models 응답에서 모델 ID 목록을 반환한다."""
    url = f"{base_url.rstrip('/')}/models"
    if _is_anthropic(url):
        # 대화는 OpenAI 형식으로 받지만 모델 목록은 Anthropic 형식으로만 준다
        headers = {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}
        data = _request_json("GET", url, headers=headers, params={"limit": 1000})
    else:
        data = _request_json("GET", url, headers=_bearer_headers(api_key))
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise DiscoveryError(
            tr(
                "모델 목록 응답 형식이 올바르지 않음",
                "The model list has an unexpected format",
            )
        )
    models: list[str] = []
    for entry in data["data"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise DiscoveryError(
                tr(
                    "모델 목록 응답 형식이 올바르지 않음",
                    "The model list has an unexpected format",
                )
            )
        models.append(entry["id"])
    return models


def discover_local_servers() -> list[LocalServer]:
    """이 컴퓨터에서 응답하는 LLM 서버를 잘 알려진 포트에서 찾는다."""
    found: list[LocalServer] = []
    for name, base_url in LOCAL_LLM_SERVERS:
        try:
            data = _request_json("GET", f"{base_url}/models", timeout=LOCAL_TIMEOUT_SECONDS)
        except DiscoveryError:
            continue
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            found.append(LocalServer(name=name, base_url=base_url))
    return found


def probe_embedding_dim(base_url: str, model: str, api_key: str) -> int | None:
    """임베딩 엔드포인트에 한 번 요청해 벡터 차원을 추정한다. 실패하면 None."""
    url = f"{base_url.rstrip('/')}/embeddings"
    try:
        data = _request_json(
            "POST",
            url,
            headers=_bearer_headers(api_key),
            json={"model": model, "input": ["snaky"]},
        )
    except DiscoveryError:
        return None
    if not isinstance(data, dict):
        return None
    entries = data.get("data")
    if not isinstance(entries, list) or not entries:
        return None
    first = entries[0]
    if not isinstance(first, dict):
        return None
    embedding = first.get("embedding")
    if not isinstance(embedding, list) or not embedding:
        return None
    return len(embedding)


def discover_discord_guilds(token: str) -> list[DiscordGuild]:
    """봇 토큰으로 참여 중인 Discord 길드 목록을 가져온다."""
    data = _request_json(
        "GET",
        f"{DISCORD_API_BASE}/users/@me/guilds",
        headers={"Authorization": f"Bot {token}"},
    )
    if not isinstance(data, list):
        raise DiscoveryError(
            tr(
                "Discord 길드 목록 응답 형식이 올바르지 않음",
                "The Discord server list has an unexpected format",
            )
        )
    guilds: list[DiscordGuild] = []
    for entry in data:
        try:
            guilds.append(DiscordGuild.model_validate(entry))
        except ValidationError as exc:
            raise DiscoveryError(
                tr(
                    "Discord 길드 목록 응답 형식이 올바르지 않음",
                    "The Discord server list has an unexpected format",
                )
            ) from exc
    return guilds


def discover_discord_channels(token: str, guild_id: int) -> list[DiscordChannel]:
    """길드의 텍스트·공지 채널(type 0·5)만 골라 반환한다."""
    data = _request_json(
        "GET",
        f"{DISCORD_API_BASE}/guilds/{guild_id}/channels",
        headers={"Authorization": f"Bot {token}"},
    )
    if not isinstance(data, list):
        raise DiscoveryError(
            tr(
                "Discord 채널 목록 응답 형식이 올바르지 않음",
                "The Discord channel list has an unexpected format",
            )
        )
    channels: list[DiscordChannel] = []
    for entry in data:
        if not isinstance(entry, dict) or entry.get("type") not in TEXT_CHANNEL_TYPES:
            continue
        try:
            channels.append(DiscordChannel.model_validate(entry))
        except ValidationError as exc:
            raise DiscoveryError(
                tr(
                    "Discord 채널 목록 응답 형식이 올바르지 않음",
                    "The Discord channel list has an unexpected format",
                )
            ) from exc
    return channels


def discover_discord_app(token: str) -> DiscordApp:
    """봇 애플리케이션 ID와 Message Content Intent 상태를 가져온다."""
    data = _request_json(
        "GET",
        f"{DISCORD_API_BASE}/applications/@me",
        headers={"Authorization": f"Bot {token}"},
    )
    try:
        return DiscordApp(
            id=data["id"],
            message_content=bool(
                int(data.get("flags") or 0) & DISCORD_MESSAGE_CONTENT_FLAGS
            ),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise DiscoveryError(
            tr(
                "Discord 앱 정보 응답 형식이 올바르지 않음",
                "The Discord app details have an unexpected format",
            )
        ) from exc


def discover_github_repos(token: str) -> list[str]:
    """토큰으로 볼 수 있는 레포를 최근 push 순으로 최대 100개 반환한다."""
    data = _request_json(
        "GET",
        f"{GITHUB_API_BASE}/user/repos",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
        params={"per_page": 100, "sort": "pushed"},
    )
    if not isinstance(data, list):
        raise DiscoveryError(
            tr(
                "GitHub 레포 목록 응답 형식이 올바르지 않음",
                "The GitHub repo list has an unexpected format",
            )
        )
    return [
        entry["full_name"]
        for entry in data
        if isinstance(entry, dict) and isinstance(entry.get("full_name"), str)
    ]


def _notion_title(entry: dict[str, Any]) -> str:
    parts = entry.get("title")
    if not isinstance(parts, list):
        properties = entry.get("properties")
        values = properties.values() if isinstance(properties, dict) else ()
        parts = next(
            (
                value.get("title")
                for value in values
                if isinstance(value, dict) and value.get("type") == "title"
            ),
            None,
        )
    if not isinstance(parts, list):
        return tr("(제목 없음)", "(untitled)")
    text = "".join(
        str(part.get("plain_text", "")) for part in parts if isinstance(part, dict)
    )
    return text.strip() or tr("(제목 없음)", "(untitled)")


def discover_notion_targets(token: str) -> list[NotionTarget]:
    """통합에 공유된 페이지와 DB를 최대 100개 반환한다.

    수집은 하위 페이지까지 내려가므로, 부모가 함께 공유된 페이지는 목록에서 뺀다.
    DB는 회의록 DB로 고를 수 있어야 하므로 항상 남긴다.
    """
    data = _request_json(
        "POST",
        f"{NOTION_API_BASE}/search",
        headers={
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_SEARCH_VERSION,
        },
        json={"page_size": 100},
    )
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise DiscoveryError(
            tr(
                "Notion 검색 응답 형식이 올바르지 않음",
                "The Notion search result has an unexpected format",
            )
        )
    entries = [
        entry
        for entry in data["results"]
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    ]
    shared = {entry["id"] for entry in entries}
    targets: list[NotionTarget] = []
    for entry in entries:
        is_database = entry.get("object") == "database"
        parent = entry.get("parent")
        parent = parent if isinstance(parent, dict) else {}
        nested = bool({parent.get("page_id"), parent.get("database_id")} & shared)
        if nested and not is_database:
            continue
        targets.append(
            NotionTarget(
                id=entry["id"], title=_notion_title(entry), is_database=is_database
            )
        )
    return targets
