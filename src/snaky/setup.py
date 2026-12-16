"""대화형 setup 마법사와 설정 파일 작성."""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import tempfile
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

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
from snaky.i18n import LANGUAGES, Language, screen_language, tr, use_languages
from snaky.serve.share import (
    ANY_HOST,
    ShareError,
    lan_url,
    ngrok_installed,
    normalize_url,
    register_command,
    uses_code,
)
from snaky.setup_discovery import (
    DiscordApp,
    DiscordChannel,
    DiscoveryError,
    discover_discord_app,
    discover_discord_channels,
    discover_discord_guilds,
    discover_github_repos,
    discover_local_servers,
    discover_models,
    discover_notion_targets,
    probe_embedding_dim,
)
from snaky.setup_ollama import (
    DOWNLOAD_URL,
    OLLAMA_V1_URL,
    installed_models,
    ollama_installed,
    pull_model,
    recommended_models,
    same_model,
    start_ollama,
)
from snaky.setup_prompt import (
    DownloadBar,
    GoBack,
    Prompter,
    ReplayPrompter,
    SetupError,
    default_prompter,
    heading,
    info,
    set_quiet,
    success,
    warn,
)

MCP_TOKEN_GENERATED_LENGTH = 24


def keep_suffix() -> str:
    return tr(" (설정됨, Enter=유지)", " (set, Enter keeps it)")


_REPO_RE = re.compile(
    r"(?:(?:https?://)?github\.com/)?(?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?/?"
)
_NOTION_ID_RE = re.compile(
    r"(?<![0-9a-fA-F])([0-9a-fA-F]{8}-?(?:[0-9a-fA-F]{4}-?){3}[0-9a-fA-F]{12})$"
)
EMBEDDING_NAME_HINTS = ("embed", "bge", "gte-", "e5-", "minilm")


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
    """YAML과 `.env`를 원자적으로 쓴다. 비밀 값은 YAML에 남기지 않는다.

    이전 YAML은 `.bak`으로 하나 남긴다.
    """
    existing_env = (
        env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    )
    env_text = _merge_env(existing_env, env_values)
    yaml_text = _yaml_text(settings)
    for directory in dict.fromkeys((config_path.parent, env_path.parent)):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    if config_path.exists():
        backup = config_path.with_name(f"{config_path.name}.bak")
        _atomic_write(backup, config_path.read_text(encoding="utf-8"), 0o600)
    _atomic_write(config_path, yaml_text, 0o600)
    _atomic_write(env_path, env_text, 0o600)


def format_setup_summary(result: SetupResult) -> str:
    """설정 요약과 다음 안내를 만든다. MCP 토큰 외의 비밀 값은 넣지 않는다."""
    lines = [
        tr(f"설정 저장: {result.config_path}", f"Settings saved: {result.config_path}"),
        f"space: {result.settings.mcp.space}",
    ]
    if result.checks:
        name_width = max(len(check.name) for check in result.checks)
        for check in result.checks:
            status = "OK  " if check.ok else "FAIL"
            lines.append(f"  {status}  {check.name:<{name_width}}  {check.detail}")
    else:
        lines.append(tr("점검 결과: 건너뜀", "Checks: skipped"))
    if any(not check.ok for check in result.checks):
        lines.append(
            tr(
                f"실패한 항목만 고치기: snaky setup <항목> ({', '.join(SECTION_NAMES)})",
                f"To fix only what failed: snaky setup <part> ({', '.join(SECTION_NAMES)})",
            )
        )
    lines.append(tr("다음: snaky", "Next: snaky"))
    mcp = result.settings.mcp
    if mcp.tunnel == "ngrok" or (mcp.public_url and uses_code(mcp.public_url)):
        lines.append(
            tr(
                "팀원 추가: 서버를 켜면 등록 명령과 팀 코드가 나옵니다",
                "To add teammates: start the server to see the command and team code",
            )
        )
    else:
        lines.append(
            tr(
                f"MCP 등록: {register_command(result.settings)}",
                f"Connect MCP: {register_command(result.settings)}",
            )
        )
    if result.settings.discord_token:
        lines.append(
            tr(
                "Discord 봇 실행: snaky discord (또는 snaky serve)",
                "Run the Discord bot: snaky discord (or snaky serve)",
            )
        )
    return "\n".join(lines)


def _ask_text(prompter: Prompter, label: str, default: str = "") -> str:
    while True:
        value = prompter.text(label, default=default).strip() or default.strip()
        if value:
            return value
        warn(tr(f"{label} 값을 입력하세요.", f"Enter a value for {label}."))


def _ask_secret(
    prompter: Prompter, label: str, existing: str, fallback: str = ""
) -> str:
    current = existing or fallback
    configured = current not in ("", "none")
    prompt_label = f"{label}{keep_suffix()}" if configured else label
    raw = prompter.text(prompt_label, default="", hide=True).strip()
    return raw or current


def _ask_port(prompter: Prompter, label: str, default: int) -> int:
    while True:
        raw = _ask_text(prompter, label, str(default))
        if raw.isdecimal() and 1 <= int(raw) <= 65535:
            return int(raw)
        warn(
            tr(
                f"{label}는 1에서 65535 사이의 숫자여야 합니다.",
                f"{label} must be a number from 1 to 65535.",
            )
        )


def _ask_positive_int(prompter: Prompter, label: str, default: str) -> int:
    while True:
        raw = _ask_text(prompter, label, default)
        if raw.isdecimal() and int(raw) > 0:
            return int(raw)
        warn(
            tr(
                f"{label}은(는) 1 이상의 숫자여야 합니다.",
                f"{label} must be a number of 1 or more.",
            )
        )


def _ask_url(prompter: Prompter, label: str, default: str) -> str:
    while True:
        value = _ask_text(prompter, label, default)
        if value.startswith(("http://", "https://")):
            return value.rstrip("/")
        warn(
            tr(
                "http:// 또는 https://로 시작하는 주소를 입력하세요.",
                "Enter an address that starts with http:// or https://.",
            )
        )


def _parse_csv(value: str) -> list[str]:
    return list(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))


def _ask_list(
    prompter: Prompter,
    label: str,
    current: list[str],
    parse: Callable[[str], str | None],
    example: str,
) -> list[str]:
    """쉼표로 구분한 값을 하나 이상 받는다. 이미 저장된 값은 형식을 다시 따지지 않는다."""
    default = ",".join(current)
    while True:
        raw = prompter.text(
            tr(
                f"{label} (쉼표 구분)",
                f"{label} (comma-separated)",
            ),
            default=default,
        ).strip()
        items = _parse_csv(raw or default)
        parsed = {item: item if item in current else parse(item) for item in items}
        wrong = [item for item, value in parsed.items() if value is None]
        if wrong:
            warn(
                tr(
                    f"형식이 맞지 않습니다: {', '.join(wrong)} (예: {example})",
                    f"Wrong format: {', '.join(wrong)} (example: {example})",
                )
            )
        elif not items:
            warn(
                tr(
                    f"{label}을(를) 하나 이상 입력하세요. (예: {example})",
                    f"Enter at least one value for {label}. (example: {example})",
                )
            )
        else:
            return list(dict.fromkeys(value for value in parsed.values() if value))


def _parse_repo(value: str) -> str | None:
    match = _REPO_RE.fullmatch(value)
    return f"{match['owner']}/{match['name']}" if match else None


def _parse_notion_id(value: str) -> str | None:
    """Notion 링크나 ID에서 UUID를 꺼낸다. 링크의 `?v=`는 보기 ID라 무시한다."""
    path = value.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    match = _NOTION_ID_RE.search(path)
    return str(UUID(match.group(1))) if match else None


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


def _mask_password(message: str, url: str) -> str:
    """드라이버 오류에 섞여 나올 수 있는 연결 URL과 비밀번호를 가린다."""
    raw = url.partition("://")[2].rpartition("@")[0].partition(":")[2]
    for hidden in (url, raw, _safe_password(url)):
        if hidden:
            message = message.replace(hidden, "***")
    return message


def default_wiki_root() -> Path:
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "snaky" / "wiki"


@dataclass
class _Draft:
    """마법사가 채워 가는 설정. 기존 설정이 있으면 그 값으로 시작한다."""

    language: Language = field(default_factory=screen_language)
    wiki_language: Language = field(default_factory=screen_language)
    space: str = "default"
    spaces: dict[str, SpaceConfig] = field(default_factory=dict)
    llm: EndpointConfig | None = None
    embeddings: EmbeddingConfig | None = None
    database: DatabaseConfig = field(
        default_factory=lambda: DatabaseConfig(mode="docker")
    )
    db_url: str = ""
    # 컨테이너를 만든 비밀번호. 다시 시도하거나 뒤로 가도 같은 값을 써야 한다.
    docker_password: str = ""
    github_token: str = ""
    discord_token: str = ""
    notion_token: str = ""
    mcp_host: str = "0.0.0.0"
    mcp_port: int = 8765
    mcp_token: str = ""
    public_url: str = ""
    tunnel: Literal["none", "ngrok"] = "none"
    wiki_root: Path = field(default_factory=default_wiki_root)

    @property
    def current(self) -> SpaceConfig:
        return self.spaces.setdefault(self.space, SpaceConfig())

    def settings(self) -> Settings:
        if self.llm is None or self.embeddings is None:
            raise SetupError(
                tr(
                    "LLM과 임베딩 설정이 필요합니다.",
                    "LLM and embedding settings are required.",
                )
            )
        return Settings(
            language=self.language,
            wiki_language=self.wiki_language,
            llm=self.llm,
            embeddings=self.embeddings,
            database_url=self.db_url,
            wiki_root=self.wiki_root,
            spaces=self.spaces,
            mcp=McpConfig(
                host=self.mcp_host,
                port=self.mcp_port,
                space=self.space,
                public_url=self.public_url,
                tunnel=self.tunnel,
            ),
            database=self.database,
            github_token=self.github_token,
            discord_token=self.discord_token,
            notion_token=self.notion_token,
            mcp_token=self.mcp_token,
        )

    def env_values(self) -> dict[str, str]:
        assert self.llm is not None and self.embeddings is not None
        values = {
            "SNAKY_LLM__API_KEY": self.llm.api_key,
            "SNAKY_EMBEDDINGS__API_KEY": self.embeddings.api_key,
            "SNAKY_DATABASE_URL": self.db_url,
            "SNAKY_MCP_TOKEN": self.mcp_token,
        }
        for key, value in (
            ("SNAKY_GITHUB_TOKEN", self.github_token),
            ("SNAKY_DISCORD_TOKEN", self.discord_token),
            ("SNAKY_NOTION_TOKEN", self.notion_token),
        ):
            if value:
                values[key] = value
        return values


def _load_draft(existing: Settings | None, env: dict[str, str]) -> _Draft:
    if existing is None:
        return _Draft(
            db_url=env.get("SNAKY_DATABASE_URL", ""),
            github_token=env.get("SNAKY_GITHUB_TOKEN", ""),
            discord_token=env.get("SNAKY_DISCORD_TOKEN", ""),
            notion_token=env.get("SNAKY_NOTION_TOKEN", ""),
            mcp_token=env.get("SNAKY_MCP_TOKEN", ""),
        )

    def keep(key: str, fallback: str) -> str:
        return _existing_env_value(env, key, fallback)

    return _Draft(
        language=existing.language,
        wiki_language=existing.wiki_language,
        space=existing.mcp.space,
        spaces={name: config.model_copy(deep=True) for name, config in existing.spaces.items()},
        llm=existing.llm.model_copy(
            update={"api_key": keep("SNAKY_LLM__API_KEY", existing.llm.api_key)}
        ),
        embeddings=existing.embeddings.model_copy(
            update={"api_key": keep("SNAKY_EMBEDDINGS__API_KEY", existing.embeddings.api_key)}
        ),
        database=existing.database.model_copy(),
        db_url=keep("SNAKY_DATABASE_URL", existing.database_url),
        github_token=keep("SNAKY_GITHUB_TOKEN", existing.github_token),
        discord_token=keep("SNAKY_DISCORD_TOKEN", existing.discord_token),
        notion_token=keep("SNAKY_NOTION_TOKEN", existing.notion_token),
        mcp_host=existing.mcp.host,
        mcp_port=existing.mcp.port,
        mcp_token=keep("SNAKY_MCP_TOKEN", existing.mcp_token),
        public_url=existing.mcp.public_url,
        tunnel=existing.mcp.tunnel,
        wiki_root=existing.wiki_root,
    )


# ── 모델 ────────────────────────────────────────────────────────────────


def _is_embedding_model(name: str) -> bool:
    return any(word in name.lower() for word in EMBEDDING_NAME_HINTS)


def _find_models(base_url: str, api_key: str) -> tuple[str, list[str]]:
    """모델 목록을 가져온다. `/v1`을 빠뜨린 주소는 붙여서 한 번 더 본다."""
    try:
        return base_url, discover_models(base_url, api_key)
    except DiscoveryError as exc:
        if base_url.endswith("/v1") or exc.status in (401, 403):
            raise
        try:
            return f"{base_url}/v1", discover_models(f"{base_url}/v1", api_key)
        except DiscoveryError:
            raise exc from None


def _choose_endpoint(
    prompter: Prompter,
    label: str,
    current: EndpointConfig | None,
    *,
    url: str = "",
    ask_url: bool = True,
    api_key: str = "none",
    embedding: bool = False,
) -> EndpointConfig:
    """주소·키·모델을 정한다. 연결되지 않으면 이유를 보여 주고 다시 묻는다."""
    default_url = url or (current.base_url if current is not None else "")
    saved_url, saved_key = default_url, api_key
    if current is not None:
        saved_url, saved_key = current.base_url, current.api_key
    while True:
        base_url = (
            _ask_url(prompter, f"{label} base_url", default_url)
            if ask_url
            else default_url
        )
        # 저장된 키를 다른 서버로 보내지 않도록 주소가 같을 때만 이어 쓴다
        key = saved_key if base_url.rstrip("/") == saved_url.rstrip("/") else "none"
        if ask_url or current is not None:
            key = _ask_secret(prompter, f"{label} API key", key, fallback="none")
        try:
            base_url, models = _find_models(base_url, key)
        except DiscoveryError as exc:
            models = []
            reason = exc.hint
        else:
            reason = tr(
                "서버가 모델 목록을 비워서 보냈습니다.",
                "The server returned an empty model list.",
            )
        if models:
            break
        warn(
            tr(
                f"{label} 서버를 확인하지 못했습니다. {reason}",
                f"Could not reach the {label} server. {reason}",
            )
        )
        if prompter.select(
            tr(f"{label} 연결 실패", f"{label} connection failed"),
            [
                tr("주소와 키 다시 입력", "Enter the address and key again"),
                tr(
                    "이 주소 그대로 쓰고 모델 이름 직접 입력",
                    "Keep this address and type the model name",
                ),
            ],
        ):
            model = _ask_text(
                prompter,
                tr(
                    f"{label} 모델",
                    f"{label} model",
                ),
                current.model if current is not None else "",
            )
            return EndpointConfig(base_url=base_url, model=model, api_key=key)
        default_url, ask_url = base_url, True
        saved_url, saved_key = base_url, key

    success(tr(f"연결됨, 모델 {len(models)}개", f"Connected, {len(models)} models"))
    labels = list(models)
    if (
        current is not None
        and current.base_url.rstrip("/") == base_url.rstrip("/")
        and current.model not in models
    ):
        models = [current.model, *models]
        labels = [
            tr(
                f"{current.model} (현재 설정, 서버 목록에 없음)",
                f"{current.model} (current, not in the server list)",
            ),
            *labels,
        ]
    if current is not None and current.model in models:
        default = models.index(current.model)
    else:
        default = next(
            (i for i, name in enumerate(models) if _is_embedding_model(name) == embedding),
            0,
        )
    index = prompter.select(tr(f"{label} 모델", f"{label} model"), labels, default=default)
    return EndpointConfig(base_url=base_url, model=models[index], api_key=key)


def _setup_llm(prompter: Prompter, draft: _Draft) -> None:
    heading(
        "LLM",
        tr(
            "답변과 위키 작성에 쓸 OpenAI 호환 서버입니다. 예: http://localhost:11434/v1",
            "The OpenAI-compatible server that writes answers and the wiki. Example: http://localhost:11434/v1",
        ),
    )
    if draft.llm is None:
        info(tr("이 컴퓨터에서 실행 중인 서버를 찾는 중…", "Looking for servers on this computer…"))
        servers = discover_local_servers()
        if servers:
            choices = [f"{server.name} ({server.base_url})" for server in servers]
            index = prompter.select(
                tr("LLM 서버", "LLM server"),
                [
                    *choices,
                    tr(
                        "다른 주소 직접 입력",
                        "Enter another address",
                    ),
                ],
            )
            if index < len(servers):
                draft.llm = _choose_endpoint(
                    prompter, "LLM", None, url=servers[index].base_url, ask_url=False
                )
                return
    draft.llm = _choose_endpoint(prompter, "LLM", draft.llm)


def _ready_ollama(prompter: Prompter) -> list[str] | None:
    """Ollama를 쓸 수 있게 하고 설치된 모델을 돌려준다. 그만두면 None."""
    while (models := installed_models()) is None:
        if ollama_installed():
            warn(
                tr(
                    "Ollama가 설치돼 있지만 실행 중이 아닙니다.",
                    "Ollama is installed but not running.",
                )
            )
            action = tr("Ollama 시작", "Start Ollama")
        else:
            warn(tr("Ollama가 설치돼 있지 않습니다.", "Ollama is not installed."))
            info(tr(f"설치: {DOWNLOAD_URL}", f"Install it: {DOWNLOAD_URL}"))
            action = tr("설치하고 실행했으니 다시 찾기", "I installed and started it, look again")
        if prompter.select(
            tr("Ollama 준비", "Get Ollama ready"),
            [
                action,
                tr(
                    "다른 방법으로 임베딩 설정",
                    "Set up embeddings another way",
                ),
            ],
        ):
            return None
        if action == tr("Ollama 시작", "Start Ollama"):
            info(tr("Ollama를 시작하는 중…", "Starting Ollama…"))
            if not start_ollama():
                warn(
                    tr(
                        "Ollama가 응답하지 않습니다. 직접 실행한 뒤 다시 시도하세요.",
                        "Ollama is not responding. Start it yourself, then try again.",
                    )
                )
    return models


def _install_embedding(prompter: Prompter) -> EndpointConfig | None:
    """이 컴퓨터의 Ollama에 임베딩 모델을 설치한다. 그만두면 None."""
    installed = _ready_ollama(prompter)
    if installed is None:
        return None

    def has(name: str) -> bool:
        return any(same_model(name, other) for other in installed)

    names = [name for name, _ in recommended_models()]
    labels = [
        tr(
            f"{name} ({'설치됨' if has(name) else note})",
            f"{name} ({'installed' if has(name) else note})",
        )
        for name, note in recommended_models()
    ]
    for name in installed:
        if _is_embedding_model(name) and not any(same_model(name, n) for n in names):
            names.append(name)
            labels.append(tr(f"{name} (설치됨)", f"{name} (installed)"))
    while True:
        index = prompter.select(
            tr(
                "설치할 임베딩 모델",
                "Embedding model to install",
            ),
            [
                *labels,
                tr(
                    "다른 Ollama 모델 이름 입력",
                    "Type another Ollama model name",
                ),
            ],
        )
        name = (
            names[index]
            if index < len(names)
            else _ask_text(prompter, tr("Ollama 모델 이름", "Ollama model name"))
        )
        if not has(name):
            info(
                tr(
                    f"{name} 내려받는 중… 중단해도 다음에 이어받습니다.",
                    f"Downloading {name}… If you stop, it continues next time.",
                )
            )
            bar = DownloadBar()
            try:
                pull_model(name, bar)
            except DiscoveryError as exc:
                bar.close()
                warn(str(exc))
                if prompter.select(
                    tr(
                        "모델 설치 실패",
                        "Model install failed",
                    ),
                    [
                        tr("다시 고르기", "Choose again"),
                        tr(
                            "다른 방법으로 임베딩 설정",
                            "Set up embeddings another way",
                        ),
                    ],
                ):
                    return None
                continue
            bar.close()
        success(tr(f"{name} 준비 완료", f"{name} is ready"))
        return EndpointConfig(base_url=OLLAMA_V1_URL, model=name)


def _serves_embeddings(endpoint: EndpointConfig) -> bool:
    try:
        models = discover_models(endpoint.base_url, endpoint.api_key)
    except DiscoveryError:
        return False
    return any(_is_embedding_model(name) for name in models)


def _choose_embedding(
    prompter: Prompter, old: EmbeddingConfig | None, llm: EndpointConfig | None
) -> EndpointConfig:
    """임베딩을 돌릴 곳을 고른다. 설치를 그만두면 다시 고르게 한다."""
    places = [tr("이 컴퓨터에 설치 (Ollama)", "Install on this computer (Ollama)")]
    if old is not None:
        places.insert(0, tr(f"지금 쓰는 서버 ({old.base_url})", f"Current server ({old.base_url})"))
    elif llm is not None:
        places.insert(
            0,
            tr(
                f"LLM과 같은 서버 ({llm.base_url})",
                f"Same server as the LLM ({llm.base_url})",
            ),
        )
    places.append(tr("다른 서버 주소 입력", "Enter another server address"))
    # 기존 설정이 없고 LLM 서버에 임베딩 모델도 없으면 설치를 먼저 권한다
    default = int(old is None and llm is not None and not _serves_embeddings(llm))
    while True:
        place = places[
            prompter.select(
                tr(
                    "임베딩을 돌릴 곳",
                    "Where to run embeddings",
                ),
                places,
                default=default,
            )
        ]
        if place.startswith(tr("이 컴퓨터", "This computer")):
            installed = _install_embedding(prompter)
            if installed is not None:
                return installed
            continue
        if place.startswith("LLM") and llm is not None:
            return _choose_endpoint(
                prompter,
                tr("임베딩", "Embedding"),
                None,
                url=llm.base_url,
                ask_url=False,
                api_key=llm.api_key,
                embedding=True,
            )
        return _choose_endpoint(prompter, tr("임베딩", "Embedding"), old, embedding=True)


def _setup_embeddings(prompter: Prompter, draft: _Draft) -> None:
    heading(
        tr("임베딩", "Embedding"),
        tr(
            "의미 검색에 쓸 모델입니다. 가벼워서 이 컴퓨터에서 돌리기 좋습니다.",
            "The model behind search by meaning. It is light enough to run on this computer.",
        ),
    )
    old = draft.embeddings
    chosen = _choose_embedding(prompter, old, draft.llm)
    dim = probe_embedding_dim(chosen.base_url, chosen.model, chosen.api_key)
    if dim is not None and dim > 0:
        success(tr(f"벡터 차원 {dim} 확인", f"Vector dimension {dim} confirmed"))
    else:
        warn(
            tr(
                "임베딩 요청이 실패해 차원을 알아내지 못했습니다. 임베딩 모델이 맞는지 확인하세요.",
                "The embedding request failed, so the dimension is unknown. Check that this is an embedding model.",
            )
        )
        dim = _ask_positive_int(
            prompter,
            tr(
                "임베딩 차원",
                "Embedding dimension",
            ),
            str(old.dim) if old is not None else "1024",
        )
    if old is not None and (old.model, old.dim) != (chosen.model, dim):
        warn(
            tr(
                "이미 쌓인 검색 색인은 이전 모델로 만든 것이라 새 모델과 맞지 않습니다.",
                "Your current search index was made with the old model and will not match the new one.",
            )
        )
        warn(
            tr(
                "바꾼 뒤 서버를 끄고 `snaky reindex`를 실행하세요.",
                "After changing it, stop the server and run `snaky reindex`.",
            )
        )
        if not prompter.confirm(
            tr(
                "그래도 임베딩 모델을 바꿀까요?",
                "Change the embedding model anyway?",
            ),
            default=False,
        ):
            info(
                tr(
                    f"기존 모델 {old.model}을 유지합니다.",
                    f"Keeping the current model {old.model}.",
                )
            )
            return
    draft.embeddings = EmbeddingConfig(**chosen.model_dump(), dim=dim)


# ── 데이터베이스 ────────────────────────────────────────────────────────


def _setup_database(
    prompter: Prompter, draft: _Draft, *, quick: bool = False
) -> None:
    heading(tr("데이터베이스", "Database"))
    ask = not quick
    reuse = draft.database.mode if draft.db_url else None
    while True:
        if ask:
            mode = prompter.select(
                tr("데이터베이스 모드", "Database mode"),
                [
                    tr(
                        "Docker로 자동 관리 (권장)",
                        "Managed with Docker (recommended)",
                    ),
                    tr("직접 운영하는 Postgres", "My own Postgres"),
                ],
                default=0 if draft.database.mode == "docker" else 1,
            )
            draft.database.mode = "docker" if mode == 0 else "external"
            if mode == 0:
                draft.database.port = _ask_port(
                    prompter, tr("Docker 호스트 포트", "Docker host port"), draft.database.port
                )
        if draft.embeddings is not None:
            use_embedding_dim(draft.embeddings.dim)
        url = ""
        try:
            if draft.database.mode == "docker":
                saved = _safe_password(draft.db_url) if reuse == "docker" else ""
                password = saved or draft.docker_password or secrets.token_urlsafe(24)
                draft.docker_password = password
                url = database_url(draft.database.port, password)
                info(
                    tr(
                        "Postgres를 준비하는 중… 처음에는 이미지를 받느라 몇 분 걸릴 수 있습니다.",
                        "Getting Postgres ready… The first time can take a few minutes to download the image.",
                    )
                )
                ensure_postgres(draft.database.port, password)
            else:
                info(
                    tr(
                        "예: postgresql://사용자:비밀번호@호스트:5432/snaky",
                        "Example: postgresql://user:password@host:5432/snaky",
                    )
                )
                url = _ask_secret(
                    prompter,
                    tr("데이터베이스 URL", "Database URL"),
                    draft.db_url if reuse == "external" else "",
                )
                if not url:
                    raise SetupError(
                        tr(
                            "데이터베이스 URL을 입력하세요.",
                            "Enter the database URL.",
                        )
                    )
            upgrade_database(url)
        except Exception as exc:
            warn(
                tr(
                    f"데이터베이스 준비 실패: {_mask_password(str(exc), url)}",
                    f"Could not get the database ready: {_mask_password(str(exc), url)}",
                )
            )
            choice = prompter.select(
                tr("데이터베이스 연결 실패", "Database connection failed"),
                [
                    tr("다시 시도", "Try again"),
                    tr(
                        "방식이나 포트 바꾸기",
                        "Change the mode or port",
                    ),
                    tr("setup 중단", "Stop setup"),
                ],
            )
            if choice == 2:
                raise SetupError(
                    tr(
                        "데이터베이스를 준비하지 못해 중단했습니다.",
                        "Stopped because the database is not ready.",
                    )
                ) from exc
            ask = choice == 1
            continue
        draft.db_url = url
        success(tr("데이터베이스 준비 완료", "Database is ready"))
        return


# ── 수집할 소스 ─────────────────────────────────────────────────────────


def _connect_source[T](
    prompter: Prompter,
    name: str,
    token: str,
    discover: Callable[[str], T],
) -> tuple[str, T | None] | None:
    """토큰을 받아 조회까지 해 본다. 건너뛰면 None, 직접 입력이면 결과 자리가 None이다."""
    while True:
        token = _ask_secret(prompter, tr(f"{name} 토큰", f"{name} token"), token)
        if token:
            try:
                return token, discover(token)
            except DiscoveryError as exc:
                warn(
                    tr(
                        f"{name}에 연결하지 못했습니다. {exc.hint}",
                        f"Could not connect to {name}. {exc.hint}",
                    )
                )
        else:
            warn(
                tr(
                    f"토큰이 없으면 {name}을(를) 수집할 수 없습니다.",
                    f"snaky cannot collect {name} without a token.",
                )
            )
        skip = tr(f"{name} 건너뛰기", f"Skip {name}")
        manual = tr("확인하지 않고 직접 입력", "Skip the check and type it in")
        choices = [tr("토큰 다시 입력", "Enter the token again"), skip]
        if token:
            choices.insert(1, manual)
        choice = choices[
            prompter.select(tr(f"{name} 연결 실패", f"{name} connection failed"), choices)
        ]
        if choice == skip:
            return None
        if choice == manual:
            return token, None


def _pick_from(
    prompter: Prompter,
    label: str,
    options: list[tuple[str, str]],
    current: list[str],
    manual: Callable[[list[str]], list[str]],
) -> list[str]:
    """찾은 목록에서 고르고, 목록에 없는 것은 직접 입력받는다."""
    if not options:
        return manual(current)
    values = [value for value, _ in options]
    missing = [value for value in current if value not in values]
    while True:
        picked = prompter.select_many(
            label,
            [
                *(text for _, text in options),
                tr(
                    "목록에 없는 것 직접 입력",
                    "Type in something not listed",
                ),
            ],
            defaults=[i for i, value in enumerate(values) if value in current]
            + ([len(values)] if missing else []),
        )
        chosen = [values[index] for index in picked if index < len(values)]
        if len(values) in picked:
            chosen += manual(missing)
        if chosen:
            return list(dict.fromkeys(chosen))
        warn(tr(f"{label}을(를) 하나 이상 고르세요.", f"Choose at least one for {label}."))


def _setup_github(prompter: Prompter, draft: _Draft) -> None:
    heading(
        "GitHub",
        tr(
            "토큰 만들기: https://github.com/settings/personal-access-tokens",
            "Create a token: https://github.com/settings/personal-access-tokens",
        ),
    )
    info(
        tr(
            "읽기 권한이면 됩니다: Contents, Issues, Pull requests, Discussions",
            "Read access is enough: Contents, Issues, Pull requests, Discussions",
        )
    )
    old = draft.current.github
    connected = _connect_source(
        prompter, "GitHub", draft.github_token, discover_github_repos
    )
    if connected is None:
        return
    draft.github_token, repos = connected
    picked = _pick_from(
        prompter,
        tr("GitHub 레포", "GitHub repos"),
        [(repo, repo) for repo in repos or []],
        old.repos if old is not None else [],
        lambda current: _ask_list(
            prompter, tr("GitHub 레포", "GitHub repos"), current, _parse_repo, "owner/repo"
        ),
    )
    draft.current.github = GitHubSpace(
        repos=picked, poll_seconds=old.poll_seconds if old is not None else 300
    )
    success(tr(f"GitHub 레포 {len(picked)}개", f"{len(picked)} GitHub repos"))


def _check_discord_app(token: str) -> DiscordApp | None:
    try:
        app = discover_discord_app(token)
    except DiscoveryError:
        return None
    if not app.message_content:
        warn(
            tr(
                "Message Content Intent가 꺼져 있어 봇이 메시지를 읽지 못합니다.",
                "Message Content Intent is off, so the bot cannot read messages.",
            )
        )
        warn(
            tr(
                f"켜기: https://discord.com/developers/applications/{app.id}/bot",
                f"Turn it on: https://discord.com/developers/applications/{app.id}/bot",
            )
        )
    return app


def _setup_discord(prompter: Prompter, draft: _Draft) -> None:
    heading(
        "Discord",
        tr(
            "봇 만들기: https://discord.com/developers/applications",
            "Create a bot: https://discord.com/developers/applications",
        ),
    )
    old = draft.current.discord
    connected = _connect_source(
        prompter, "Discord", draft.discord_token, discover_discord_guilds
    )
    if connected is None:
        return
    draft.discord_token, guilds = connected

    if guilds is not None:
        app = _check_discord_app(draft.discord_token)
        while not guilds:
            warn(tr("봇이 들어가 있는 서버가 없습니다.", "The bot is not in any server yet."))
            if app is not None:
                info(tr(f"초대 링크: {app.invite_url}", f"Invite link: {app.invite_url}"))
            if prompter.select(
                tr(
                    "Discord 서버 없음",
                    "No Discord server",
                ),
                [
                    tr("초대했으니 다시 찾기", "I invited it, look again"),
                    tr(
                        "Discord 건너뛰기",
                        "Skip Discord",
                    ),
                ],
            ):
                return
            try:
                guilds = discover_discord_guilds(draft.discord_token)
            except DiscoveryError as exc:
                warn(exc.hint)

    channels: list[DiscordChannel] = []
    if guilds:
        default = next(
            (
                index
                for index, guild in enumerate(guilds)
                if old is not None and guild.id == old.guild_id
            ),
            0,
        )
        guild_id = guilds[
            prompter.select(
                tr(
                    "Discord 서버",
                    "Discord server",
                ),
                [guild.name for guild in guilds],
                default=default,
            )
        ].id
        try:
            channels = discover_discord_channels(draft.discord_token, guild_id)
        except DiscoveryError as exc:
            warn(
                tr(
                    f"채널 목록을 가져오지 못했습니다. {exc.hint}",
                    f"Could not load the channel list. {exc.hint}",
                )
            )
    else:
        guild_id = _ask_positive_int(
            prompter, "Discord guild_id", str(old.guild_id) if old is not None else ""
        )

    current = old.channels if old is not None and old.guild_id == guild_id else []
    if channels:
        names = list(dict.fromkeys(channel.name for channel in channels))
        while not (
            picked := prompter.select_many(
                tr("Discord 채널", "Discord channels"),
                [f"#{name}" for name in names],
                defaults=[i for i, name in enumerate(names) if name in current],
            )
        ):
            warn(tr("Discord 채널을 하나 이상 고르세요.", "Choose at least one Discord channel."))
        current = [names[index] for index in picked]
    else:
        current = _ask_list(
            prompter,
            tr("Discord 채널 이름", "Discord channel names"),
            current,
            lambda name: name.removeprefix("#") or None,
            "general, backend",
        )
    picked_source = {"guild_id": guild_id, "channels": current}
    # 직접 고친 정리 시각은 채널을 다시 골라도 남긴다
    draft.current.discord = (
        old.model_copy(update=picked_source)
        if old is not None
        else DiscordSpace(guild_id=guild_id, channels=current)
    )
    success(tr(f"Discord 채널 {len(current)}개", f"{len(current)} Discord channels"))


def _setup_notion(prompter: Prompter, draft: _Draft) -> None:
    heading(
        "Notion",
        tr(
            "통합 만들기: https://www.notion.so/profile/integrations",
            "Create an integration: https://www.notion.so/profile/integrations",
        ),
    )
    info(
        tr(
            "수집할 페이지의 ⋯ 메뉴 → 연결에서 통합을 추가해야 목록에 나옵니다.",
            "Pages show up here after you add the integration under the ⋯ menu → Connections of a page.",
        )
    )
    old = draft.current.notion
    connected = _connect_source(
        prompter, "Notion", draft.notion_token, discover_notion_targets
    )
    if connected is None:
        return
    draft.notion_token, found = connected
    targets = found or []
    if found is not None and not found:
        warn(
            tr(
                "통합에 공유된 페이지가 없습니다. 링크를 넣으면 저장은 되지만, 연결을 추가해야 수집됩니다.",
                "No pages are shared with the integration. You can paste a link now, but snaky collects the page only after you add the connection.",
            )
        )

    def ask(label: str) -> Callable[[list[str]], list[str]]:
        return lambda current: _ask_list(
            prompter,
            label,
            current,
            _parse_notion_id,
            tr(
                "페이지 링크 또는 32자리 ID",
                "page link or 32-character ID",
            ),
        )

    roots = _pick_from(
        prompter,
        tr("Notion 루트 페이지", "Notion root pages"),
        [
            (target.id, f"{target.title}{' [DB]' if target.is_database else ''}")
            for target in targets
        ],
        old.roots if old is not None else [],
        ask(tr("Notion 루트 페이지", "Notion root pages")),
    )
    meetings = old.meeting_databases if old is not None else []
    databases = [target for target in targets if target.is_database]
    if databases:
        known = [database.id for database in databases]
        picked = prompter.select_many(
            tr("회의록 DB (없으면 그냥 Enter)", "Meeting notes database (press Enter if none)"),
            [database.title for database in databases],
            defaults=[i for i, value in enumerate(known) if value in meetings],
        )
        meetings = [value for value in meetings if value not in known] + [
            known[index] for index in picked
        ]
    elif prompter.confirm(
        tr(
            "회의록 DB를 따로 지정할까요?",
            "Choose a meeting notes database?",
        ),
        default=bool(meetings),
    ):
        meetings = ask(tr("Notion 회의록 DB", "Notion meeting notes database"))(meetings)
    else:
        meetings = []
    draft.current.notion = NotionSpace(
        roots=roots,
        meeting_databases=meetings,
        poll_seconds=old.poll_seconds if old is not None else 600,
    )
    success(
        tr(
            f"Notion 루트 {len(roots)}개, 회의록 DB {len(meetings)}개",
            f"{len(roots)} Notion root pages, {len(meetings)} meeting notes databases",
        )
    )


def _setup_sources(prompter: Prompter, draft: _Draft) -> None:
    heading(
        tr("수집할 소스", "Sources"),
        tr(
            "고른 채널·레포·페이지만 수집합니다.",
            "snaky only collects the channels, repos, and pages you choose.",
        ),
    )
    space = draft.current
    configured = [space.github, space.discord, space.notion]
    picked = prompter.select_many(
        tr("수집할 소스", "Sources to collect"),
        ["GitHub", "Discord", "Notion"],
        defaults=[i for i, config in enumerate(configured) if config is not None],
    )
    if 0 in picked:
        _setup_github(prompter, draft)
    else:
        space.github = None
    if 1 in picked:
        _setup_discord(prompter, draft)
    else:
        space.discord = None
    if 2 in picked:
        _setup_notion(prompter, draft)
    else:
        space.notion = None
    if not any((space.github, space.discord, space.notion)):
        warn(
            tr(
                "수집할 소스가 없습니다. 나중에 `snaky setup github`처럼 추가할 수 있습니다.",
                "No sources to collect. You can add one later, for example with `snaky setup github`.",
            )
        )


# ── MCP·위키 ────────────────────────────────────────────────────────────


def _ask_domain(prompter: Prompter, current: str) -> str:
    while True:
        raw = _ask_text(
            prompter,
            tr(
                "팀 주소 (예: https://wiki.example.com)",
                "Team address (example: https://wiki.example.com)",
            ),
            current,
        )
        try:
            return normalize_url(raw)
        except ShareError as exc:
            warn(str(exc))


def _setup_team(prompter: Prompter, draft: _Draft) -> None:
    """팀원이 들어올 주소를 정한다. 등록 명령과 서버가 허용하는 주소가 모두 여기서 나온다."""
    heading(
        tr("팀 주소", "Team address"),
        tr(
            "팀원이 자기 컴퓨터에서 MCP에 접속할 때 쓰는 주소입니다.",
            "The address teammates use to reach MCP from their computers.",
        ),
    )
    wifi = lan_url(draft.mcp_port)
    if draft.tunnel == "ngrok":
        now = 0
    elif not draft.public_url:
        now = 3
    else:
        now = 2 if uses_code(draft.public_url) else 1
    choice = prompter.select(
        tr("팀원은 어떤 주소로 접속하나요?", "How will your teammates connect?"),
        [
            tr(
                "어디서든: ngrok이 주소를 자동으로 만들기",
                "From anywhere: let ngrok create an address",
            ),
            tr(
                f"같은 와이파이에서만: {wifi or '지금은 네트워크에 연결돼 있지 않음'}",
                f"Same Wi-Fi only: {wifi or 'not connected to a network right now'}",
            ),
            tr(
                "내 도메인 직접 입력: Cloudflare 터널이나 서버가 있을 때",
                "My own domain: if you have a Cloudflare tunnel or a server",
            ),
            tr("나만 쓰기", "Only me"),
        ],
        default=now,
    )
    if choice == 2:
        draft.public_url = _ask_domain(prompter, draft.public_url if now == 2 else "")
        draft.tunnel = "none"
        info(
            tr(
                f"이 주소로 온 요청을 이 컴퓨터의 {draft.mcp_port} 포트로 보내 주세요.",
                f"Forward requests for this address to port {draft.mcp_port} on this computer.",
            )
        )
        return
    if choice == 1:
        if wifi is None and now != 1:
            warn(
                tr(
                    "네트워크에 연결한 뒤 다시 골라 주세요. 주소는 바꾸지 않았습니다.",
                    "Connect to a network, then choose again. The address was not changed.",
                )
            )
            return
        draft.public_url = wifi or draft.public_url
        draft.tunnel = "none"
        if draft.mcp_host not in ANY_HOST:
            draft.mcp_host = "0.0.0.0"
        info(
            tr(
                "와이파이에서는 팀 코드 대신 공용 토큰이 든 명령을 씁니다.",
                "On Wi-Fi, the command contains a shared token instead of a team code.",
            )
        )
        return
    if choice != now:
        # 터널은 이 컴퓨터 안에서 들어오므로 바깥에 포트를 열 필요가 없다
        draft.mcp_host = "127.0.0.1"
    draft.public_url = ""
    draft.tunnel = "ngrok" if choice == 0 else "none"
    if choice == 0 and not ngrok_installed():
        warn(
            tr(
                "ngrok이 아직 없습니다. 서버를 켜기 전에 두 가지를 해 주세요.",
                "ngrok is not installed yet. Do these two things before you start the server.",
            )
        )
        info(
            tr(
                "1. 설치: https://ngrok.com/download (Mac은 brew install ngrok)",
                "1. Install it: https://ngrok.com/download (on a Mac: brew install ngrok)",
            )
        )
        info(
            tr(
                "2. 가입 후 토큰 등록: ngrok config add-authtoken <토큰>",
                "2. Sign up and add your token: ngrok config add-authtoken <token>",
            )
        )


def _setup_mcp(prompter: Prompter, draft: _Draft) -> None:
    heading(
        tr("MCP 서버와 위키", "MCP server and wiki"),
        tr(
            "Claude Code 같은 도구가 접속하는 포트와 토큰입니다.",
            "The port and token that tools like Claude Code use.",
        ),
    )
    draft.mcp_port = _ask_port(prompter, "MCP port", draft.mcp_port)
    label = (
        tr(f"MCP 토큰{keep_suffix()}", f"MCP token{keep_suffix()}")
        if draft.mcp_token
        else tr(
            "MCP 토큰 (비우면 자동 생성)",
            "MCP token (leave empty to create one)",
        )
    )
    raw = prompter.text(label, default="", hide=True).strip()
    if raw:
        draft.mcp_token = raw
    draft.wiki_root = Path(
        _ask_text(prompter, "wiki_root", str(draft.wiki_root))
    ).expanduser()


# ── 언어 ────────────────────────────────────────────────────────────────

LANGUAGE_NAMES: dict[Language, str] = {"ko": "한국어", "en": "English"}


def _setup_language(prompter: Prompter, draft: _Draft) -> None:
    names = [LANGUAGE_NAMES[language] for language in LANGUAGES]
    first = draft.llm is None
    # 아직 언어를 모르는 사람도 읽을 수 있게 두 언어로 묻는다
    draft.language = LANGUAGES[
        prompter.select("Language / 언어", names, default=LANGUAGES.index(draft.language))
    ]
    use_languages(draft.language)
    before = draft.language if first else draft.wiki_language
    draft.wiki_language = LANGUAGES[
        prompter.select(
            tr("위키와 답변을 쓸 언어", "Language for the wiki and answers"),
            names,
            default=LANGUAGES.index(before),
        )
    ]
    if not first and draft.wiki_language != before:
        info(
            tr(
                "이미 쓴 위키는 그대로입니다. 새 언어로 다시 쓰려면 "
                "서버를 끄고 `snaky wiki rebuild`를 실행하세요.",
                "Existing wiki pages stay as they are. To rewrite them, stop the server "
                "and run `snaky wiki rebuild`.",
            )
        )


# ── 흐름 ────────────────────────────────────────────────────────────────

_SECTIONS: dict[str, Callable[[Prompter, _Draft], None]] = {
    "llm": _setup_llm,
    "embeddings": _setup_embeddings,
    "database": _setup_database,
    "github": _setup_github,
    "discord": _setup_discord,
    "notion": _setup_notion,
    "mcp": _setup_mcp,
    "team": _setup_team,
    "language": _setup_language,
}
SECTION_NAMES = tuple(_SECTIONS)
_SOURCE_SECTIONS = ("github", "discord", "notion")
_CHECK_SECTIONS = {
    "DB": "database",
    "chat": "llm",
    "embeddings": "embeddings",
    "wiki_root": "mcp",
}


def _choose_space(prompter: Prompter, draft: _Draft) -> None:
    names = list(draft.spaces)
    if len(names) < 2:
        draft.space = _ask_text(prompter, tr("space 이름", "space name"), draft.space)
        return
    index = prompter.select(
        tr("관리할 space", "space to manage"),
        [*names, tr("새 space", "new space")],
        default=names.index(draft.space) if draft.space in names else 0,
    )
    draft.space = (
        names[index]
        if index < len(names)
        else _ask_text(prompter, tr("새 space 이름", "new space name"))
    )


def _section_menu(draft: _Draft) -> list[str]:
    """재설정 메뉴. 지금 값을 함께 보여 주되 비밀 값은 넣지 않는다."""
    space = draft.current
    assert draft.llm is not None and draft.embeddings is not None
    values = {
        "llm": draft.llm.model,
        "embeddings": tr(
            f"{draft.embeddings.model} ({draft.embeddings.dim}차원)",
            f"{draft.embeddings.model} ({draft.embeddings.dim} dimensions)",
        ),
        "database": "Docker"
        if draft.database.mode == "docker"
        else tr(
            "외부 Postgres",
            "your own Postgres",
        ),
        "github": ", ".join(space.github.repos) if space.github else tr("꺼짐", "off"),
        "discord": (
            ", ".join(f"#{name}" for name in space.discord.channels)
            if space.discord
            else tr("꺼짐", "off")
        ),
        "notion": tr(
            f"루트 {len(space.notion.roots)}개",
            f"{len(space.notion.roots)} root pages",
        )
        if space.notion
        else tr("꺼짐", "off"),
        "mcp": f"{draft.mcp_host}:{draft.mcp_port}",
        "team": "ngrok"
        if draft.tunnel == "ngrok"
        else draft.public_url
        or tr(
            "나만 쓰기",
            "only me",
        ),
    }
    values["language"] = tr(
        f"화면 {LANGUAGE_NAMES[draft.language]}, 위키 {LANGUAGE_NAMES[draft.wiki_language]}",
        f"screen {LANGUAGE_NAMES[draft.language]}, wiki {LANGUAGE_NAMES[draft.wiki_language]}",
    )
    return [f"{name}: {values[name]}" for name in SECTION_NAMES]


type _Step = Callable[[Prompter, _Draft], None]


def _restore(draft: _Draft, snapshot: _Draft) -> None:
    saved = deepcopy(snapshot)
    for item in fields(_Draft):
        if item.name != "docker_password":
            setattr(draft, item.name, getattr(saved, item.name))
    use_languages(draft.language)


def _run_steps(prompter: Prompter, draft: _Draft, steps: list[_Step]) -> bool:
    """단계를 차례로 실행한다. 첫 질문에서 뒤로 가면 draft를 되돌리고 False."""
    snapshots: dict[int, _Draft] = {}
    answered: dict[int, list[tuple[str, Any]]] = {}
    replay: list[tuple[str, Any]] = []
    index = 0
    while index < len(steps):
        snapshots[index] = deepcopy(draft)
        recorder = ReplayPrompter(prompter, replay)
        try:
            steps[index](recorder, draft)
        except (GoBack, KeyboardInterrupt):
            # 내려받기나 DB 준비 중에 누른 Ctrl+C도 직전 질문으로 돌린다
            answers = recorder.answers
            _restore(draft, snapshots[index])
            while not answers:
                index -= 1
                if index < 0:
                    return False
                answers = answered[index]
                _restore(draft, snapshots[index])
            replay = answers[:-1]
        else:
            answered[index] = recorder.answers
            replay = []
            index += 1
        finally:
            set_quiet(False)
    return True


def _all_steps(*, quick: bool) -> list[_Step]:
    if quick:
        return [
            _setup_llm,
            _setup_embeddings,
            lambda prompter, draft: _setup_database(prompter, draft, quick=True),
            _setup_sources,
        ]
    return [
        _choose_space,
        _setup_llm,
        _setup_embeddings,
        _setup_database,
        _setup_sources,
        _setup_mcp,
        _setup_team,
    ]


def _section_steps(draft: _Draft, section: str) -> list[_Step]:
    if section in _SOURCE_SECTIONS and len(draft.spaces) > 1:
        return [_choose_space, _SECTIONS[section]]
    return [_SECTIONS[section]]


def _first_setup(prompter: Prompter, draft: _Draft) -> None:
    """처음 설정한다. 첫 질문에서 뒤로 가면 GoBack이 나간다."""
    while True:
        if not _run_steps(prompter, draft, [_setup_language]):
            raise GoBack
        if _choose_mode(prompter, draft):
            return


def _choose_mode(prompter: Prompter, draft: _Draft) -> bool:
    """설정 방식을 고르고 끝까지 묻는다. 방식 질문에서 뒤로 가면 False."""
    while True:
        try:
            mode = prompter.select(
                tr("설정 방식", "Setup type"),
                [
                    tr(
                        "빠른 설정 (권장): 모델과 소스만 고르고 나머지는 기본값",
                        "Quick (recommended): choose models and sources, use defaults for the rest",
                    ),
                    tr("전체 설정: 모든 항목을 직접 정하기", "Full: decide everything yourself"),
                ],
            )
        except (GoBack, KeyboardInterrupt):
            return False
        if _run_steps(prompter, draft, _all_steps(quick=mode == 0)):
            return True


def _change_setup(prompter: Prompter, draft: _Draft, section: str | None) -> None:
    """메뉴에서 고른 부분을 바꾼다. 메뉴에서 뒤로 가면 GoBack이 그대로 나간다."""
    if section is not None and _run_steps(
        prompter, draft, _section_steps(draft, section)
    ):
        return
    while True:
        index = prompter.select(
            tr("무엇을 바꿀까요?", "What would you like to change?"),
            [
                tr(
                    "전체를 차례로 확인 (Enter로 현재 값 유지)",
                    "Go through everything (Enter keeps the current value)",
                ),
                *_section_menu(draft),
            ],
        )
        steps = (
            [_setup_language, *_all_steps(quick=False)]
            if index == 0
            else _section_steps(draft, SECTION_NAMES[index - 1])
        )
        if _run_steps(prompter, draft, steps):
            return


def _wants_fix(prompter: Prompter, section: str) -> bool:
    try:
        return prompter.confirm(
            tr(
                f"{section} 설정을 지금 고칠까요?",
                f"Fix the {section} settings now?",
            ),
            default=True,
        )
    except GoBack:
        return False


def _save(draft: _Draft, config_path: Path, env_path: Path) -> Settings:
    if not draft.mcp_token:
        draft.mcp_token = secrets.token_urlsafe(MCP_TOKEN_GENERATED_LENGTH)
    settings = draft.settings()
    use_languages(settings.language, settings.wiki_language)
    write_setup_files(config_path, env_path, settings, draft.env_values())
    return settings


def _run_checks(settings: Settings) -> list[Check]:
    heading(tr("연결 점검", "Connection check"))
    try:
        checks = asyncio.run(run_doctor(settings))
    except KeyboardInterrupt:
        warn(
            tr(
                "점검을 건너뜁니다. 설정은 이미 저장했습니다.",
                "Skipping the checks. Your settings are already saved.",
            )
        )
        return []
    except Exception as exc:  # noqa: BLE001 — 점검 실패로 저장을 취소하지 않는다
        checks = [Check(name="doctor", ok=False, detail=str(exc))]
    for item in checks:
        (success if item.ok else warn)(f"{item.name}: {item.detail}")
    return checks


def run_setup(
    prompter: Prompter | None = None,
    *,
    section: str | None = None,
    check: bool = True,
) -> SetupResult:
    """대화형 setup을 실행하고 설정 파일을 쓴 뒤 점검한다.

    section을 주면 그 부분만 다시 설정한다. 설정이 아직 없으면 전체를 진행한다.
    첫 질문이나 재설정 메뉴에서 뒤로 가면 아무것도 저장하지 않고 GoBack을 낸다.
    """
    if section is not None and section not in _SECTIONS:
        raise SetupError(
            tr(
                f"알 수 없는 항목: {section} (가능: {', '.join(SECTION_NAMES)})",
                f"Unknown part: {section} (available: {', '.join(SECTION_NAMES)})",
            )
        )
    active = prompter if prompter is not None else default_prompter()
    config_path = resolve_config_path()
    env_path = config_path.parent / ".env"
    try:
        existing: Settings | None = load_settings(config_path)
    except Exception:  # noqa: BLE001 — 설정이 없거나 깨졌으면 첫 실행으로 본다
        existing = None
    draft = _load_draft(existing, _read_env(env_path))
    shown = screen_language()
    try:
        info(tr("이전 질문으로: ← 뒤로, Esc, Ctrl+C", "To go back: ← Back, Esc, Ctrl+C"))

        if existing is None:
            if config_path.exists():
                warn(
                    tr(
                        "기존 설정 파일을 읽지 못해 처음부터 다시 만듭니다.",
                        "Could not read the existing settings file, so starting from scratch.",
                    )
                )
                warn(
                    tr(
                        f"저장할 때 이전 파일을 {config_path.name}.bak으로 남깁니다.",
                        f"The old file will be kept as {config_path.name}.bak when you save.",
                    )
                )
            elif section is not None:
                info(
                    tr(
                        "아직 설정이 없어 전체 setup을 진행합니다.",
                        "snaky is not set up yet, so running the full setup.",
                    )
                )
            _first_setup(active, draft)
        else:
            _change_setup(active, draft, section)
    except GoBack:
        # 저장하지 않았으니 화면도 원래 언어로 돌린다
        use_languages(shown)
        raise

    settings = _save(draft, config_path, env_path)
    checks = _run_checks(settings) if check else []
    while broken := next(
        (
            _CHECK_SECTIONS[item.name]
            for item in checks
            if not item.ok and item.name in _CHECK_SECTIONS
        ),
        None,
    ):
        if not _wants_fix(active, broken):
            break
        if not _run_steps(active, draft, _section_steps(draft, broken)):
            continue
        settings = _save(draft, config_path, env_path)
        checks = _run_checks(settings)
    return SetupResult(
        config_path=config_path,
        env_path=env_path,
        settings=settings,
        checks=checks,
        mcp_token=draft.mcp_token,
    )
