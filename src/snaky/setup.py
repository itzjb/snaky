"""대화형 setup 마법사와 설정 파일 작성."""

from __future__ import annotations

import asyncio
import os
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import typer
import yaml

from snaky.config import (
    DatabaseConfig,
    DiscordSpace,
    EmbeddingConfig,
    EndpointConfig,
    GitHubSpace,
    McpConfig,
    NotionSpace,
    Settings,
    SpaceConfig,
    load_settings,
    resolve_config_path,
)
from snaky.core.doctor import Check, run_doctor
from snaky.core.migrate import upgrade_database
from snaky.core.postgres import database_url, ensure_postgres, password_from_url
from snaky.core.tables import use_embedding_dim
from snaky.setup_discovery import (
    DiscordChannel,
    DiscordGuild,
    discover_discord_channels,
    discover_discord_guilds,
    discover_models,
    probe_embedding_dim,
)

MCP_TOKEN_GENERATED_LENGTH = 24
KEEP_SUFFIX = " (설정됨, Enter=유지)"


class SetupError(RuntimeError):
    """setup 중 사용자 입력이나 준비 작업이 실패했을 때."""


class Prompter(Protocol):
    def text(self, label: str, default: str = "", hide: bool = False) -> str: ...

    def confirm(self, label: str, default: bool = False) -> bool: ...

    def select(self, label: str, choices: list[str], default: int = 0) -> int: ...

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]: ...


class TyperPrompter:
    """Typer 프롬프트를 사용하는 기본 Prompter."""

    def text(self, label: str, default: str = "", hide: bool = False) -> str:
        return str(typer.prompt(label, default=default, hide_input=hide))

    def confirm(self, label: str, default: bool = False) -> bool:
        return bool(typer.confirm(label, default=default))

    def _print_choices(self, label: str, choices: list[str]) -> None:
        typer.echo(label)
        for number, choice in enumerate(choices, start=1):
            typer.echo(f"  {number}. {choice}")

    def select(self, label: str, choices: list[str], default: int = 0) -> int:
        if not choices:
            raise SetupError(f"{label} 선택지가 없습니다.")
        self._print_choices(label, choices)
        default_number = str(min(max(default, 0), len(choices) - 1) + 1)
        while True:
            raw = str(typer.prompt("번호 입력", default=default_number)).strip()
            try:
                index = int(raw) - 1
            except ValueError:
                index = -1
            if 0 <= index < len(choices):
                return index
            typer.echo(f"1에서 {len(choices)} 사이의 번호를 입력하세요.")

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]:
        if not choices:
            raise SetupError(f"{label} 선택지가 없습니다.")
        self._print_choices(label, choices)
        default_numbers = ",".join(
            str(index + 1)
            for index in (defaults or [])
            if 0 <= index < len(choices)
        )
        while True:
            raw = str(
                typer.prompt("번호 입력 (쉼표 구분)", default=default_numbers)
            ).strip()
            if not raw:
                return []
            numbers: list[int] = []
            valid = True
            for part in raw.split(","):
                text = part.strip()
                if not text:
                    continue
                try:
                    number = int(text)
                except ValueError:
                    valid = False
                    break
                if not 1 <= number <= len(choices):
                    valid = False
                    break
                numbers.append(number)
            if valid:
                return list(dict.fromkeys(number - 1 for number in numbers))
            typer.echo(f"1에서 {len(choices)} 사이의 번호를 쉼표로 구분해 입력하세요.")


@dataclass
class SetupResult:
    config_path: Path
    env_path: Path
    settings: Settings
    checks: list[Check]
    mcp_token: str


def _atomic_write(path: Path, text: str, mode: int) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass


def _read_env(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key:
            values[key] = value.strip()
    return values


def _merge_env(existing: str, updates: dict[str, str]) -> str:
    lines = existing.splitlines()
    output: list[str] = []
    seen: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            output.append(line)
            continue
        key = line.partition("=")[0].strip()
        if key in updates:
            if key not in seen:
                output.append(f"{key}={updates[key]}")
                seen.add(key)
        else:
            output.append(line)
    for key, value in updates.items():
        if key not in seen:
            output.append(f"{key}={value}")
    return "\n".join(output) + ("\n" if output else "")


def _yaml_text(settings: Settings) -> str:
    data: dict[str, Any] = settings.model_dump(mode="json")
    for section in ("llm", "embeddings"):
        section_data = data.get(section)
        if isinstance(section_data, dict):
            section_data.pop("api_key", None)
    for key in (
        "database_url",
        "github_token",
        "discord_token",
        "notion_token",
        "mcp_token",
    ):
        data.pop(key, None)
    return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)


def write_setup_files(
    config_path: Path,
    env_path: Path,
    settings: Settings,
    env_values: dict[str, str],
) -> None:
    """YAML과 `.env`를 원자적으로 쓴다. 비밀 값은 YAML에 남기지 않는다."""
    existing_env = (
        env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    )
    env_text = _merge_env(existing_env, env_values)
    yaml_text = _yaml_text(settings)
    for directory in dict.fromkeys((config_path.parent, env_path.parent)):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    _atomic_write(config_path, yaml_text, 0o600)
    _atomic_write(env_path, env_text, 0o600)


def format_setup_summary(result: SetupResult) -> str:
    """설정 요약과 다음 안내를 만든다. MCP 토큰 외의 비밀 값은 넣지 않는다."""
    lines = [
        f"설정 저장: {result.config_path}",
        f"space: {result.settings.mcp.space}",
    ]
    if result.checks:
        name_width = max(len(check.name) for check in result.checks)
        for check in result.checks:
            status = "OK  " if check.ok else "FAIL"
            lines.append(f"  {status}  {check.name:<{name_width}}  {check.detail}")
    else:
        lines.append("점검 결과: 건너뜀")
    lines.append("다음: snaky")
    host = result.settings.mcp.host
    if host in ("0.0.0.0", "::", ""):
        host = "localhost"
    token = result.mcp_token or result.settings.mcp_token
    lines.append(
        "MCP 등록: claude mcp add --transport http snaky "
        f"http://{host}:{result.settings.mcp.port}/mcp "
        f'--header "Authorization: Bearer {token}"'
    )
    if result.settings.discord_token:
        lines.append("Discord 봇 실행: snaky discord (또는 snaky serve)")
    return "\n".join(lines)


def _ask_text(prompter: Prompter, label: str, default: str = "") -> str:
    raw = prompter.text(label, default=default).strip()
    value = raw or default.strip()
    if not value:
        raise SetupError(f"{label} 값을 입력하세요.")
    return value


def _ask_secret(
    prompter: Prompter, label: str, existing: str, fallback: str = ""
) -> str:
    current = existing or fallback
    configured = current not in ("", "none")
    prompt_label = f"{label}{KEEP_SUFFIX}" if configured else label
    raw = prompter.text(prompt_label, default="", hide=True).strip()
    return raw or current


def _parse_int(
    value: str,
    label: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    try:
        number = int(value.strip())
    except ValueError as exc:
        raise SetupError(f"{label} 값이 정수가 아닙니다: {value!r}") from exc
    if minimum is not None and number < minimum:
        raise SetupError(f"{label} 값은 {minimum} 이상이어야 합니다.")
    if maximum is not None and number > maximum:
        raise SetupError(f"{label} 값은 {maximum} 이하여야 합니다.")
    return number


def _parse_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _pick_index(
    prompter: Prompter,
    label: str,
    choices: list[str],
    default: int,
) -> int:
    if not choices:
        raise SetupError(f"{label} 목록이 비어 있습니다.")
    index = prompter.select(label, choices, default=default)
    if not 0 <= index < len(choices):
        raise SetupError(f"{label} 선택이 올바르지 않습니다: {index}")
    return index


def _pick_many(
    prompter: Prompter,
    label: str,
    choices: list[str],
    defaults: list[int] | None,
) -> list[str]:
    if not choices:
        raise SetupError(f"{label} 목록이 비어 있습니다.")
    indices = prompter.select_many(label, choices, defaults=defaults)
    names: list[str] = []
    for index in indices:
        if not 0 <= index < len(choices):
            raise SetupError(f"{label} 선택이 올바르지 않습니다: {index}")
        names.append(choices[index])
    unique = list(dict.fromkeys(names))
    if not unique:
        raise SetupError(f"{label}를 하나 이상 선택하세요.")
    return unique


def _choose_model(
    prompter: Prompter,
    label: str,
    base_url: str,
    api_key: str,
    existing_model: str,
) -> str:
    try:
        models = discover_models(base_url, api_key)
    except Exception:  # noqa: BLE001 — 조회 실패 시 직접 입력으로 넘어간다
        models = []
    if models:
        default_index = (
            models.index(existing_model) if existing_model in models else 0
        )
        return models[_pick_index(prompter, label, models, default_index)]
    return _ask_text(prompter, label, existing_model)


def _existing_env_value(
    env_values: dict[str, str], key: str, fallback: str
) -> str:
    value = env_values.get(key)
    if value:
        return value
    return fallback


def _safe_password(url: str) -> str:
    if not url:
        return ""
    try:
        return password_from_url(url)
    except Exception:  # noqa: BLE001 — 기존 URL을 해석하지 못하면 새로 생성한다
        return ""


def _default_wiki_root() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "snaky" / "wiki"


def _manual_channels(
    prompter: Prompter, old_channels: list[str] | None
) -> list[str]:
    default_channels = ",".join(old_channels or [])
    raw = prompter.text(
        "Discord 채널 이름 (쉼표 구분)", default=default_channels
    ).strip()
    channels = _parse_csv(raw or default_channels)
    if not channels:
        raise SetupError("Discord 채널 이름을 하나 이상 입력하세요.")
    return channels


def _prepare_database(
    prompter: Prompter,
    existing: Settings | None,
    existing_db_url: str,
) -> tuple[DatabaseConfig, str]:
    default_mode = existing.database.mode if existing is not None else "docker"
    mode_index = _pick_index(
        prompter,
        "데이터베이스 모드",
        ["docker", "external"],
        0 if default_mode == "docker" else 1,
    )
    if mode_index == 0:
        default_port = existing.database.port if existing is not None else 5433
        port_raw = _ask_text(prompter, "Docker 호스트 포트", str(default_port))
        port = _parse_int(
            port_raw, "Docker 호스트 포트", minimum=1, maximum=65535
        )
        existing_password = ""
        if existing is not None and existing.database.mode == "docker":
            existing_password = _safe_password(existing_db_url)
        password = existing_password or secrets.token_urlsafe(24)
        db_url = database_url(port, password)
        try:
            ensure_postgres(port, password)
            upgrade_database(db_url)
        except Exception as exc:
            raise SetupError(f"데이터베이스 준비 실패: {exc}") from exc
        return DatabaseConfig(mode="docker", port=port), db_url

    db_url = _ask_secret(
        prompter, "데이터베이스 URL", existing_db_url, fallback=""
    )
    if not db_url:
        raise SetupError("데이터베이스 URL을 입력하세요.")
    try:
        upgrade_database(db_url)
    except Exception as exc:
        raise SetupError(f"데이터베이스 마이그레이션 실패: {exc}") from exc
    port = existing.database.port if existing is not None else 5433
    return DatabaseConfig(mode="external", port=port), db_url


def run_setup(
    prompter: Prompter | None = None, *, check: bool = True
) -> SetupResult:
    """대화형 setup을 실행하고 설정 파일을 쓴 뒤 점검한다."""
    active = prompter if prompter is not None else TyperPrompter()
    config_path = resolve_config_path()
    env_path = config_path.parent / ".env"
    try:
        existing: Settings | None = load_settings(config_path)
    except Exception:  # noqa: BLE001 — 설정이 없거나 깨졌으면 첫 실행으로 본다
        existing = None
    existing_env = _read_env(env_path)

    github_token = _existing_env_value(
        existing_env,
        "SNAKY_GITHUB_TOKEN",
        existing.github_token if existing is not None else "",
    )
    discord_token = _existing_env_value(
        existing_env,
        "SNAKY_DISCORD_TOKEN",
        existing.discord_token if existing is not None else "",
    )
    notion_token = _existing_env_value(
        existing_env,
        "SNAKY_NOTION_TOKEN",
        existing.notion_token if existing is not None else "",
    )
    mcp_token = _existing_env_value(
        existing_env,
        "SNAKY_MCP_TOKEN",
        existing.mcp_token if existing is not None else "",
    )
    existing_db_url = _existing_env_value(
        existing_env,
        "SNAKY_DATABASE_URL",
        existing.database_url if existing is not None else "",
    )

    existing_space_names = list(existing.spaces) if existing is not None else []
    if len(existing_space_names) > 1:
        choices = [*existing_space_names, "새 space"]
        current_space = existing.mcp.space if existing is not None else ""
        default_index = (
            choices.index(current_space)
            if current_space in existing_space_names
            else 0
        )
        index = _pick_index(active, "관리할 space", choices, default_index)
        if index == len(existing_space_names):
            space_name = _ask_text(active, "새 space 이름", "")
        else:
            space_name = choices[index]
    else:
        default_space = (
            existing.mcp.space if existing is not None else "default"
        )
        space_name = _ask_text(active, "space 이름", default_space)
    old_space = (
        existing.spaces.get(space_name) if existing is not None else None
    )

    default_llm_url = existing.llm.base_url if existing is not None else ""
    llm_url = _ask_text(active, "LLM base_url", default_llm_url)
    existing_llm_key = _existing_env_value(
        existing_env,
        "SNAKY_LLM__API_KEY",
        existing.llm.api_key if existing is not None else "",
    )
    llm_api_key = _ask_secret(
        active, "LLM API key", existing_llm_key, fallback="none"
    )
    existing_llm_model = existing.llm.model if existing is not None else ""
    llm_model = _choose_model(
        active, "LLM 모델", llm_url, llm_api_key, existing_llm_model
    )

    if existing is not None:
        default_emb_url = existing.embeddings.base_url
        existing_emb_key = _existing_env_value(
            existing_env, "SNAKY_EMBEDDINGS__API_KEY", existing.embeddings.api_key
        )
        emb_key_fallback = existing.embeddings.api_key
        default_emb_model = existing.embeddings.model
        default_dim = str(existing.embeddings.dim)
    else:
        default_emb_url = llm_url
        existing_emb_key = _existing_env_value(
            existing_env, "SNAKY_EMBEDDINGS__API_KEY", ""
        )
        emb_key_fallback = llm_api_key
        default_emb_model = ""
        default_dim = "1024"
    emb_url = _ask_text(active, "임베딩 base_url", default_emb_url)
    emb_api_key = _ask_secret(
        active,
        "임베딩 API key",
        existing_emb_key,
        fallback=emb_key_fallback,
    )
    emb_model = _choose_model(
        active, "임베딩 모델", emb_url, emb_api_key, default_emb_model
    )
    try:
        probed_dim = probe_embedding_dim(emb_url, emb_model, emb_api_key)
    except Exception:  # noqa: BLE001 — 감지 실패 시 직접 입력으로 넘어간다
        probed_dim = None
    if probed_dim is not None and probed_dim > 0:
        emb_dim = probed_dim
    else:
        dim_raw = _ask_text(active, "임베딩 차원", default_dim)
        emb_dim = _parse_int(dim_raw, "임베딩 차원", minimum=1)

    use_embedding_dim(emb_dim)
    database, db_url = _prepare_database(active, existing, existing_db_url)

    old_github = old_space.github if old_space is not None else None
    old_discord = old_space.discord if old_space is not None else None
    old_notion = old_space.notion if old_space is not None else None

    github_config: GitHubSpace | None = None
    if active.confirm("GitHub 소스 설정", default=old_github is not None):
        github_token = _ask_secret(
            active, "GitHub 토큰", github_token, fallback=""
        )
        default_repos = ",".join(old_github.repos) if old_github is not None else ""
        raw_repos = active.text(
            "GitHub 레포 (쉼표 구분)", default=default_repos
        ).strip()
        repos = _parse_csv(raw_repos or default_repos)
        if not repos:
            raise SetupError("GitHub 레포를 하나 이상 입력하세요.")
        github_config = GitHubSpace(
            repos=repos,
            poll_seconds=old_github.poll_seconds if old_github is not None else 300,
        )

    discord_config: DiscordSpace | None = None
    if active.confirm("Discord 소스 설정", default=old_discord is not None):
        discord_token = _ask_secret(
            active, "Discord 토큰", discord_token, fallback=""
        )
        guilds: list[DiscordGuild] | None = None
        if discord_token:
            try:
                discovered_guilds = discover_discord_guilds(discord_token)
                if discovered_guilds:
                    guilds = discovered_guilds
            except Exception:  # noqa: BLE001 — 조회 실패 시 수동 입력
                guilds = None
        if guilds is not None:
            guild_choices = [f"{guild.name} ({guild.id})" for guild in guilds]
            default_guild_index = next(
                (
                    index
                    for index, guild in enumerate(guilds)
                    if old_discord is not None
                    and guild.id == old_discord.guild_id
                ),
                0,
            )
            guild = guilds[
                _pick_index(active, "Discord 서버", guild_choices, default_guild_index)
            ]
            guild_id = guild.id
            discovered_channels: list[DiscordChannel] | None = None
            try:
                found_channels = discover_discord_channels(
                    discord_token, guild_id
                )
                if found_channels:
                    discovered_channels = found_channels
            except Exception:  # noqa: BLE001 — 조회 실패 시 수동 입력
                discovered_channels = None
            if discovered_channels is not None:
                channel_choices = [
                    channel.name for channel in discovered_channels
                ]
                default_channels = [
                    index
                    for index, name in enumerate(channel_choices)
                    if old_discord is not None
                    and name in old_discord.channels
                ]
                channel_names = _pick_many(
                    active,
                    "Discord 채널",
                    channel_choices,
                    default_channels or None,
                )
            else:
                channel_names = _manual_channels(
                    active,
                    old_discord.channels if old_discord is not None else None,
                )
        else:
            guild_default = (
                str(old_discord.guild_id) if old_discord is not None else ""
            )
            guild_raw = _ask_text(active, "Discord guild_id", guild_default)
            guild_id = _parse_int(
                guild_raw, "Discord guild_id", minimum=1
            )
            channel_names = _manual_channels(
                active,
                old_discord.channels if old_discord is not None else None,
            )
        discord_config = DiscordSpace(guild_id=guild_id, channels=channel_names)

    notion_config: NotionSpace | None = None
    if active.confirm("Notion 소스 설정", default=old_notion is not None):
        notion_token = _ask_secret(
            active, "Notion 토큰", notion_token, fallback=""
        )
        default_roots = (
            ",".join(old_notion.roots) if old_notion is not None else ""
        )
        raw_roots = active.text(
            "Notion 루트 페이지 ID (쉼표 구분)", default=default_roots
        ).strip()
        roots = _parse_csv(raw_roots or default_roots)
        if not roots:
            raise SetupError("Notion 루트 페이지 ID를 하나 이상 입력하세요.")
        default_meeting = (
            ",".join(old_notion.meeting_databases)
            if old_notion is not None
            else ""
        )
        raw_meeting = active.text(
            "Notion 회의록 DB ID (쉼표 구분)", default=default_meeting
        ).strip()
        meeting_databases = _parse_csv(raw_meeting or default_meeting)
        notion_config = NotionSpace(
            roots=roots,
            meeting_databases=meeting_databases,
            poll_seconds=old_notion.poll_seconds if old_notion is not None else 600,
        )

    default_host = existing.mcp.host if existing is not None else "0.0.0.0"
    mcp_host = _ask_text(active, "MCP host", default_host)
    default_port = existing.mcp.port if existing is not None else 8765
    mcp_port = _parse_int(
        _ask_text(active, "MCP port", str(default_port)),
        "MCP port",
        minimum=1,
        maximum=65535,
    )
    mcp_token_label = (
        f"MCP 토큰{KEEP_SUFFIX}" if mcp_token else "MCP 토큰 (비우면 자동 생성)"
    )
    raw_mcp_token = active.text(
        mcp_token_label, default="", hide=True
    ).strip()
    if raw_mcp_token:
        mcp_token = raw_mcp_token
    elif not mcp_token:
        mcp_token = secrets.token_urlsafe(MCP_TOKEN_GENERATED_LENGTH)

    default_wiki = existing.wiki_root if existing is not None else _default_wiki_root()
    wiki_value = _ask_text(active, "wiki_root", str(default_wiki))
    wiki_root = Path(wiki_value).expanduser()

    spaces: dict[str, SpaceConfig] = {}
    if existing is not None:
        spaces = {
            name: config.model_copy(deep=True)
            for name, config in existing.spaces.items()
        }
    spaces[space_name] = SpaceConfig(
        github=github_config,
        discord=discord_config,
        notion=notion_config,
    )

    settings = Settings(
        llm=EndpointConfig(
            base_url=llm_url, model=llm_model, api_key=llm_api_key
        ),
        embeddings=EmbeddingConfig(
            base_url=emb_url,
            model=emb_model,
            dim=emb_dim,
            api_key=emb_api_key,
        ),
        database_url=db_url,
        wiki_root=wiki_root,
        spaces=spaces,
        mcp=McpConfig(host=mcp_host, port=mcp_port, space=space_name),
        database=database,
        github_token=github_token,
        discord_token=discord_token,
        notion_token=notion_token,
        mcp_token=mcp_token,
    )

    env_values: dict[str, str] = {
        "SNAKY_LLM__API_KEY": llm_api_key,
        "SNAKY_EMBEDDINGS__API_KEY": emb_api_key,
        "SNAKY_DATABASE_URL": db_url,
        "SNAKY_MCP_TOKEN": mcp_token,
    }
    for key, value in (
        ("SNAKY_GITHUB_TOKEN", github_token),
        ("SNAKY_DISCORD_TOKEN", discord_token),
        ("SNAKY_NOTION_TOKEN", notion_token),
    ):
        if value:
            env_values[key] = value

    write_setup_files(config_path, env_path, settings, env_values)

    checks: list[Check] = []
    if check:
        try:
            checks = asyncio.run(run_doctor(settings))
        except Exception as exc:  # noqa: BLE001 — 점검 실패로 저장을 취소하지 않는다
            checks = [Check(name="doctor", ok=False, detail=str(exc))]
    return SetupResult(
        config_path=config_path,
        env_path=env_path,
        settings=settings,
        checks=checks,
        mcp_token=mcp_token,
    )
