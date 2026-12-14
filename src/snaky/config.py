from __future__ import annotations

import os
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)


class EndpointConfig(BaseModel):
    base_url: str
    model: str
    api_key: str = "none"


class EmbeddingConfig(EndpointConfig):
    dim: int


class GitHubSpace(BaseModel):
    repos: list[str]
    poll_seconds: int = 300


class DiscordSpace(BaseModel):
    guild_id: int
    channels: list[str]


class NotionSpace(BaseModel):
    roots: list[str]
    meeting_databases: list[str] = []
    poll_seconds: int = 600


class SpaceConfig(BaseModel):
    github: GitHubSpace | None = None
    discord: DiscordSpace | None = None
    notion: NotionSpace | None = None


class McpConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8765
    space: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SNAKY_", extra="ignore")

    _yaml_file: ClassVar[str | None] = None

    llm: EndpointConfig
    embeddings: EmbeddingConfig
    database_url: str
    wiki_root: Path
    spaces: dict[str, SpaceConfig]
    mcp: McpConfig

    github_token: str = ""
    discord_token: str = ""
    notion_token: str = ""
    mcp_token: str = ""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]
        if cls._yaml_file is not None and Path(cls._yaml_file).exists():
            sources.append(YamlConfigSettingsSource(settings_cls, yaml_file=cls._yaml_file))
        return tuple(sources)


def load_settings(path: Path | None = None) -> Settings:
    """설정을 읽는다.

    경로 우선순위: 인자 → `SNAKY_CONFIG` 환경 변수 → `./snaky.yaml`.
    환경 변수 값은 yaml 값보다 우선한다.
    """
    if path is None:
        env_path = os.environ.get("SNAKY_CONFIG")
        path = Path(env_path) if env_path else Path("snaky.yaml")
    Settings._yaml_file = str(path)
    try:
        return Settings()  # pyright: ignore[reportCallIssue]
    finally:
        Settings._yaml_file = None
