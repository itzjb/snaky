"""setup 마법사가 쓰는 모델·임베딩 차원·Discord 조회 함수.

DB나 설정 파일을 건드리지 않는다.
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, ValidationError

DISCORD_API_BASE = "https://discord.com/api/v10"
TIMEOUT_SECONDS = 10.0
TEXT_CHANNEL_TYPES = (0, 5)


class DiscoveryError(RuntimeError):
    """외부 서비스 조회에 실패했을 때."""


class DiscordGuild(BaseModel):
    id: int
    name: str


class DiscordChannel(BaseModel):
    id: int
    name: str


def _bearer_headers(api_key: str) -> dict[str, str]:
    if not api_key or api_key == "none":
        return {}
    return {"Authorization": f"Bearer {api_key}"}


def _request_json(method: str, url: str, **kwargs: Any) -> Any:
    try:
        response = httpx.request(method, url, timeout=TIMEOUT_SECONDS, **kwargs)
    except httpx.HTTPError as exc:
        raise DiscoveryError(f"{url} 요청 실패: {exc}") from exc
    if not response.is_success:
        raise DiscoveryError(f"{url} 응답 오류: HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise DiscoveryError(f"{url} 응답을 JSON으로 읽지 못함") from exc


def discover_models(base_url: str, api_key: str) -> list[str]:
    """OpenAI 호환 /models 응답에서 모델 ID 목록을 반환한다."""
    url = f"{base_url.rstrip('/')}/models"
    data = _request_json("GET", url, headers=_bearer_headers(api_key))
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise DiscoveryError("모델 목록 응답 형식이 올바르지 않음")
    models: list[str] = []
    for entry in data["data"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise DiscoveryError("모델 목록 응답 형식이 올바르지 않음")
        models.append(entry["id"])
    return models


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
        raise DiscoveryError("Discord 길드 목록 응답 형식이 올바르지 않음")
    guilds: list[DiscordGuild] = []
    for entry in data:
        try:
            guilds.append(DiscordGuild.model_validate(entry))
        except ValidationError as exc:
            raise DiscoveryError("Discord 길드 목록 응답 형식이 올바르지 않음") from exc
    return guilds


def discover_discord_channels(token: str, guild_id: int) -> list[DiscordChannel]:
    """길드의 텍스트·공지 채널(type 0·5)만 골라 반환한다."""
    data = _request_json(
        "GET",
        f"{DISCORD_API_BASE}/guilds/{guild_id}/channels",
        headers={"Authorization": f"Bot {token}"},
    )
    if not isinstance(data, list):
        raise DiscoveryError("Discord 채널 목록 응답 형식이 올바르지 않음")
    channels: list[DiscordChannel] = []
    for entry in data:
        if not isinstance(entry, dict) or entry.get("type") not in TEXT_CHANNEL_TYPES:
            continue
        try:
            channels.append(DiscordChannel.model_validate(entry))
        except ValidationError as exc:
            raise DiscoveryError("Discord 채널 목록 응답 형식이 올바르지 않음") from exc
    return channels
