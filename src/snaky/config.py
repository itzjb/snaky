from __future__ import annotations

import os
from datetime import time
from pathlib import Path
from typing import Annotated, ClassVar, Literal
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from snaky.i18n import Language, tr


class EndpointConfig(BaseModel):
    base_url: str
    model: str
    api_key: str = "none"


class EmbeddingConfig(EndpointConfig):
    dim: int


class GitHubSpace(BaseModel):
    repos: list[str]
    poll_seconds: int = 300


def _clock(value: str) -> str:
    return f"{time.fromisoformat(value):%H:%M}"


def _zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (KeyError, ValueError, OSError) as exc:
        raise ValueError(tr(f"알 수 없는 시간대: {value}", f"Unknown time zone: {value}")) from exc
    return value


class DiscordSpace(BaseModel):
    guild_id: int
    channels: list[str]
    # 쌓인 대화를 주제별로 정리하는 시각. YAML에서는 따옴표로 감싼다
    digest_times: Annotated[
        list[Annotated[str, AfterValidator(_clock)]], Field(min_length=1)
    ] = ["03:00", "15:00"]
    timezone: Annotated[str, AfterValidator(_zone)] = "Asia/Seoul"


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
    # 팀원이 들어오는 주소. 비어 있으면 이 컴퓨터에서만 쓴다
    public_url: str = ""
    # ngrok이면 서버를 켤 때 터널을 열고 public_url을 그 주소로 채운다
    tunnel: Literal["none", "ngrok"] = "none"


class DatabaseConfig(BaseModel):
    mode: Literal["docker", "external"] = "external"
    port: int = 5433


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SNAKY_", env_nested_delimiter="__", extra="ignore"
    )

    _yaml_file: ClassVar[str | None] = None

    # 화면 언어와, 팀이 함께 읽는 위키·답변의 언어. 이 설정이 없던 파일은 한국어로 쓴다
    language: Language = "ko"
    wiki_language: Language = "ko"

    llm: EndpointConfig
    embeddings: EmbeddingConfig
    database_url: str
    wiki_root: Path
    spaces: dict[str, SpaceConfig]
    mcp: McpConfig
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)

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
        sources: list[PydanticBaseSettingsSource] = [
            init_settings,
            env_settings,
            dotenv_settings,
        ]
        if cls._yaml_file is not None and Path(cls._yaml_file).exists():
            sources.append(YamlConfigSettingsSource(settings_cls, yaml_file=cls._yaml_file))
        return tuple(sources)


def config_dir() -> Path:
    home = os.environ.get("SNAKY_HOME")
    if home:
        return Path(home).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "snaky"


def resolve_config_path() -> Path:
    env_path = os.environ.get("SNAKY_CONFIG")
    if env_path:
        return Path(env_path).expanduser()
    return config_dir() / "snaky.yaml"


def load_settings(path: Path | None = None) -> Settings:
    """설정을 읽는다.

    경로 우선순위: 인자 → `SNAKY_CONFIG` 환경 변수 → `SNAKY_HOME`/XDG 디렉터리의 `snaky.yaml`.
    같은 디렉터리의 `.env`를 자동으로 읽으며, 우선순위는 init > 환경 변수 > `.env` > yaml 이다.
    """
    if path is None:
        path = resolve_config_path()
    Settings._yaml_file = str(path)
    try:
        return Settings(_env_file=str(path.parent / ".env"))  # pyright: ignore[reportCallIssue]
    finally:
        Settings._yaml_file = None
