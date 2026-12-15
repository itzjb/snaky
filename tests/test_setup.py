"""setup 마법사 테스트. 실제 네트워크·Docker·LLM에 의존하지 않는다."""

from __future__ import annotations

import stat
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import snaky.setup as setup_mod
from snaky.config import (
    EmbeddingConfig,
    EndpointConfig,
    McpConfig,
    Settings,
    SpaceConfig,
    load_settings,
)
from snaky.core.doctor import Check
from snaky.core.postgres import database_url
from snaky.setup import (
    SetupResult,
    format_setup_summary,
    run_setup,
    write_setup_files,
)
from snaky.setup_discovery import (
    DiscordChannel,
    DiscordGuild,
    DiscoveryError,
)

EXISTING_YAML = """\
llm:
  base_url: https://old.test/v1
  model: old-model
embeddings:
  base_url: https://old.test/v1
  model: old-embed
  dim: 8
wiki_root: /tmp/old-wiki
spaces:
  default:
    github:
      repos:
        - old/repo
    discord:
      guild_id: 50
      channels:
        - old-channel
    notion:
      roots:
        - root-old
mcp:
  host: 0.0.0.0
  port: 8765
  space: default
database:
  mode: external
  port: 5433
"""


class FakePrompter:
    """라벨 앞부분으로 응답을 찾는 스크립트 대역."""

    def __init__(
        self,
        *,
        text: dict[str, Any] | None = None,
        confirm: dict[str, Any] | None = None,
        select: dict[str, Any] | None = None,
        select_many: dict[str, Any] | None = None,
    ) -> None:
        self._text = text or {}
        self._confirm = confirm or {}
        self._select = select or {}
        self._select_many = select_many or {}
        self.text_calls: list[tuple[str, str, bool]] = []
        self.confirm_calls: list[tuple[str, bool]] = []
        self.select_calls: list[tuple[str, list[str], int]] = []
        self.select_many_calls: list[tuple[str, list[str], list[int] | None]] = []

    def _lookup(
        self, answers: dict[str, Any], label: str, default: Any
    ) -> Any:
        for key, value in answers.items():
            if label == key or label.startswith(key + " "):
                if isinstance(value, BaseException):
                    raise value
                return value
        return default

    def text(self, label: str, default: str = "", hide: bool = False) -> str:
        self.text_calls.append((label, default, hide))
        return str(self._lookup(self._text, label, default))

    def confirm(self, label: str, default: bool = False) -> bool:
        self.confirm_calls.append((label, default))
        return bool(self._lookup(self._confirm, label, default))

    def select(self, label: str, choices: list[str], default: int = 0) -> int:
        self.select_calls.append((label, choices, default))
        return int(self._lookup(self._select, label, default))

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]:
        self.select_many_calls.append((label, choices, defaults))
        fallback: Any = defaults if defaults is not None else []
        return list(self._lookup(self._select_many, label, fallback))


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    models: list[str] | None = None,
    dim: int | None = 4,
    guilds: list[DiscordGuild] | None = None,
    channels: list[DiscordChannel] | None = None,
    checks: list[Check] | None = None,
) -> dict[str, list[Any]]:
    calls: dict[str, list[Any]] = {
        "discover_models": [],
        "probe_dim": [],
        "ensure_postgres": [],
        "upgrade": [],
        "doctor": [],
        "guilds": [],
        "channels": [],
    }
    model_list = ["qwen", "bge-m3"] if models is None else models
    guild_list = (
        [DiscordGuild(id=10, name="Snaky"), DiscordGuild(id=20, name="Other")]
        if guilds is None
        else guilds
    )
    channel_list = (
        [DiscordChannel(id=1, name="general"), DiscordChannel(id=2, name="random")]
        if channels is None
        else channels
    )
    doctor_checks = [Check(name="DB", ok=True, detail="연결과 확장 확인")] if checks is None else checks

    def fake_discover_models(base_url: str, api_key: str) -> list[str]:
        calls["discover_models"].append((base_url, api_key))
        return list(model_list)

    def fake_probe_dim(base_url: str, model: str, api_key: str) -> int | None:
        calls["probe_dim"].append((base_url, model, api_key))
        return dim

    def fake_ensure_postgres(port: int, password: str) -> None:
        calls["ensure_postgres"].append((port, password))

    def fake_upgrade(database_url_: str) -> None:
        calls["upgrade"].append(database_url_)

    async def fake_run_doctor(settings: Settings) -> list[Check]:
        calls["doctor"].append(settings)
        return list(doctor_checks)

    def fake_guilds(token: str) -> list[DiscordGuild]:
        calls["guilds"].append(token)
        return list(guild_list)

    def fake_channels(token: str, guild_id: int) -> list[DiscordChannel]:
        calls["channels"].append((token, guild_id))
        return list(channel_list)

    monkeypatch.setattr(setup_mod, "discover_models", fake_discover_models)
    monkeypatch.setattr(setup_mod, "probe_embedding_dim", fake_probe_dim)
    monkeypatch.setattr(setup_mod, "ensure_postgres", fake_ensure_postgres)
    monkeypatch.setattr(setup_mod, "upgrade_database", fake_upgrade)
    monkeypatch.setattr(setup_mod, "run_doctor", fake_run_doctor)
    monkeypatch.setattr(setup_mod, "discover_discord_guilds", fake_guilds)
    monkeypatch.setattr(setup_mod, "discover_discord_channels", fake_channels)
    return calls


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


def test_first_run_writes_yaml_and_env_without_secrets_in_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    calls = _install_fakes(
        monkeypatch,
        checks=[
            Check(name="DB", ok=True, detail="연결과 확장 확인"),
            Check(name="chat", ok=True, detail="응답 확인"),
        ],
    )
    prompter = FakePrompter(
        text={
            "space 이름": "",
            "LLM base_url": "https://api.test/v1",
            "LLM API key": "sk-llm-secret",
            "GitHub 토큰": "gh-secret",
            "GitHub 레포": "owner/repo1, owner/repo2",
            "Discord 토큰": "dc-secret",
        },
        confirm={"GitHub 소스": True, "Discord 소스": True, "Notion 소스": False},
        select={"LLM 모델": 0, "임베딩 모델": 1, "Discord 서버": 0},
        select_many={"Discord 채널": [0, 1]},
    )

    result = run_setup(prompter)

    config_path = tmp_path / "snaky.yaml"
    env_path = tmp_path / ".env"
    assert result.config_path == config_path
    assert result.env_path == env_path
    assert config_path.exists()
    assert env_path.exists()
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o700

    yaml_text = config_path.read_text(encoding="utf-8")
    settings = load_settings(config_path)
    assert settings.llm.base_url == "https://api.test/v1"
    assert settings.llm.model == "qwen"
    assert settings.llm.api_key == "sk-llm-secret"
    assert settings.embeddings.base_url == "https://api.test/v1"
    assert settings.embeddings.model == "bge-m3"
    assert settings.embeddings.dim == 4
    assert settings.embeddings.api_key == "sk-llm-secret"
    assert settings.database.mode == "docker"
    assert settings.database.port == 5433
    assert settings.wiki_root == tmp_path / "data" / "snaky" / "wiki"
    assert settings.mcp.host == "0.0.0.0"
    assert settings.mcp.port == 8765
    assert settings.mcp.space == "default"
    assert settings.github_token == "gh-secret"
    assert settings.discord_token == "dc-secret"
    assert settings.mcp_token == result.mcp_token
    assert result.mcp_token != ""

    space = settings.spaces["default"]
    assert space.github is not None
    assert space.github.repos == ["owner/repo1", "owner/repo2"]
    assert space.discord is not None
    assert space.discord.guild_id == 10
    assert space.discord.channels == ["general", "random"]
    assert space.notion is None

    assert len(calls["ensure_postgres"]) == 1
    port, password = calls["ensure_postgres"][0]
    assert port == 5433
    assert password != ""
    expected_url = database_url(5433, password)
    assert calls["upgrade"] == [expected_url]
    assert settings.database_url == expected_url
    assert calls["doctor"] == [result.settings]
    assert result.checks == [
        Check(name="DB", ok=True, detail="연결과 확장 확인"),
        Check(name="chat", ok=True, detail="응답 확인"),
    ]
    assert result.settings.llm.api_key == "sk-llm-secret"

    for secret in (
        "sk-llm-secret",
        "gh-secret",
        "dc-secret",
        password,
        result.mcp_token,
    ):
        assert secret not in yaml_text
    for field in ("api_key", "database_url", "github_token", "discord_token", "mcp_token"):
        assert field not in yaml_text


def test_embeddings_default_from_llm_but_local_override_is_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    calls = _install_fakes(monkeypatch, dim=768)
    prompter = FakePrompter(
        text={
            "LLM base_url": "https://api.test/v1",
            "LLM API key": "sk-model",
            "임베딩 base_url": "http://localhost:11434/v1",
            "임베딩 API key": "sk-local",
        },
        select={"LLM 모델": 0, "임베딩 모델": 1},
    )

    result = run_setup(prompter)

    config_path = tmp_path / "snaky.yaml"
    settings = load_settings(config_path)
    assert settings.embeddings.base_url == "http://localhost:11434/v1"
    assert settings.embeddings.model == "bge-m3"
    assert settings.embeddings.dim == 768
    assert settings.llm.api_key == "sk-model"
    assert settings.embeddings.api_key == "sk-local"
    assert any(
        base_url == "https://api.test/v1" for base_url, _ in calls["discover_models"]
    )
    assert any(
        base_url == "http://localhost:11434/v1" for base_url, _ in calls["discover_models"]
    )
    assert calls["probe_dim"] == [
        ("http://localhost:11434/v1", "bge-m3", "sk-local")
    ]
    assert result.settings.embeddings.api_key == "sk-local"


def test_setup_keeps_existing_secrets_on_blank_and_never_puts_them_in_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    config_path = tmp_path / "snaky.yaml"
    env_path = tmp_path / ".env"
    config_path.write_text(EXISTING_YAML, encoding="utf-8")
    env_path.write_text(
        "SNAKY_DATABASE_URL=postgresql+psycopg://u:old-db-pass@localhost:5432/db\n"
        "SNAKY_LLM__API_KEY=sk-existing\n"
        "SNAKY_EMBEDDINGS__API_KEY=emb-existing\n"
        "SNAKY_GITHUB_TOKEN=gh-old\n"
        "SNAKY_DISCORD_TOKEN=dc-old\n"
        "SNAKY_NOTION_TOKEN=notion-old\n"
        "SNAKY_MCP_TOKEN=mcp-old\n"
        "KEEP_ME=preserved\n",
        encoding="utf-8",
    )
    calls = _install_fakes(
        monkeypatch,
        models=["old-model", "old-embed"],
        dim=None,
        guilds=[DiscordGuild(id=50, name="Old Guild")],
        channels=[DiscordChannel(id=5, name="old-channel")],
    )
    prompter = FakePrompter()

    result = run_setup(prompter)

    settings = load_settings(config_path)
    assert settings.llm.api_key == "sk-existing"
    assert settings.embeddings.api_key == "emb-existing"
    assert settings.github_token == "gh-old"
    assert settings.discord_token == "dc-old"
    assert settings.notion_token == "notion-old"
    assert settings.mcp_token == "mcp-old"
    assert result.mcp_token == "mcp-old"
    assert settings.database_url == (
        "postgresql+psycopg://u:old-db-pass@localhost:5432/db"
    )
    assert calls["upgrade"] == [settings.database_url]
    assert calls["ensure_postgres"] == []
    assert "KEEP_ME=preserved" in env_path.read_text(encoding="utf-8")
    space = settings.spaces["default"]
    assert space.github is not None and space.github.repos == ["old/repo"]
    assert space.discord is not None
    assert space.discord.guild_id == 50
    assert space.discord.channels == ["old-channel"]
    assert space.notion is not None and space.notion.roots == ["root-old"]

    yaml_text = config_path.read_text(encoding="utf-8")
    for secret in (
        "sk-existing",
        "emb-existing",
        "gh-old",
        "dc-old",
        "notion-old",
        "old-db-pass",
        "mcp-old",
    ):
        assert secret not in yaml_text

    summary = format_setup_summary(result)
    for secret in (
        "sk-existing",
        "emb-existing",
        "gh-old",
        "dc-old",
        "notion-old",
        "old-db-pass",
    ):
        assert secret not in summary

    secret_calls = [
        (label, default, hide)
        for label, default, hide in prompter.text_calls
        if any(
            key in label
            for key in ("API key", "토큰", "데이터베이스 URL")
        )
    ]
    assert secret_calls
    for label, default, hide in secret_calls:
        assert hide is True
        assert default == ""
        assert "설정됨, Enter=유지" in label
        for secret in (
            "sk-existing",
            "emb-existing",
            "gh-old",
            "dc-old",
            "notion-old",
            "old-db-pass",
            "mcp-old",
        ):
            assert secret not in label


@pytest.mark.parametrize("moment", ["LLM API key"])
def test_setup_interrupt_preserves_existing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    _setup_env(tmp_path, monkeypatch)
    config_path = tmp_path / "snaky.yaml"
    env_path = tmp_path / ".env"
    original_yaml = EXISTING_YAML.encode("utf-8")
    original_env = (
        b"SNAKY_DATABASE_URL=postgresql+psycopg://u:p@localhost:5432/db\n"
        b"SNAKY_LLM__API_KEY=sk-existing\n"
    )
    config_path.write_bytes(original_yaml)
    env_path.write_bytes(original_env)
    calls = _install_fakes(monkeypatch)
    prompter = FakePrompter(
        text={
            "LLM base_url": "https://new.test/v1",
            moment: KeyboardInterrupt(),
        }
    )

    with pytest.raises(KeyboardInterrupt):
        run_setup(prompter)

    assert config_path.read_bytes() == original_yaml
    assert env_path.read_bytes() == original_env
    assert calls["ensure_postgres"] == []
    assert calls["upgrade"] == []
    assert calls["doctor"] == []


def test_setup_error_preserves_existing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    config_path = tmp_path / "snaky.yaml"
    env_path = tmp_path / ".env"
    config_path.write_text(EXISTING_YAML, encoding="utf-8")
    env_path.write_text(
        "SNAKY_DATABASE_URL=postgresql+psycopg://u:p@localhost:5432/db\n",
        encoding="utf-8",
    )
    original_yaml = config_path.read_bytes()
    original_env = env_path.read_bytes()
    _install_fakes(monkeypatch)
    prompter = FakePrompter(
        text={"Docker 호스트 포트": "not-a-port"},
        select={"데이터베이스 모드": 0},
    )

    with pytest.raises(setup_mod.SetupError):
        run_setup(prompter)

    assert config_path.read_bytes() == original_yaml
    assert env_path.read_bytes() == original_env


def test_setup_multi_space_preserves_other_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    config_path = tmp_path / "snaky.yaml"
    env_path = tmp_path / ".env"
    config_path.write_text(
        """\
llm:
  base_url: https://api.test/v1
  model: qwen
embeddings:
  base_url: https://api.test/v1
  model: bge-m3
  dim: 4
wiki_root: /tmp/wiki
spaces:
  a:
    github:
      repos:
        - keep/a
    notion:
      roots:
        - root-a
  b:
    github:
      repos:
        - old/b
mcp:
  host: 0.0.0.0
  port: 8765
  space: b
database:
  mode: external
  port: 5433
""",
        encoding="utf-8",
    )
    env_path.write_text(
        "SNAKY_DATABASE_URL=postgresql+psycopg://u:p@localhost:5432/db\n",
        encoding="utf-8",
    )
    _install_fakes(monkeypatch)
    prompter = FakePrompter(
        text={"GitHub 레포": "new/b, other/b"},
        select={"관리할 space": 1},
    )

    run_setup(prompter)

    settings = load_settings(config_path)
    assert list(settings.spaces) == ["a", "b"]
    a = settings.spaces["a"]
    assert a.github is not None and a.github.repos == ["keep/a"]
    assert a.notion is not None and a.notion.roots == ["root-a"]
    b = settings.spaces["b"]
    assert b.github is not None and b.github.repos == ["new/b", "other/b"]
    assert b.discord is None
    assert b.notion is None
    assert settings.mcp.space == "b"
    space_select = next(call for call in prompter.select_calls if call[0] == "관리할 space")
    assert space_select[1] == ["a", "b", "새 space"]


def test_setup_discord_discovery_failure_falls_back_to_manual_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    calls = _install_fakes(monkeypatch)

    def failing_guilds(token: str) -> list[DiscordGuild]:
        calls["guilds"].append(token)
        raise DiscoveryError("Discord 조회 실패")

    monkeypatch.setattr(setup_mod, "discover_discord_guilds", failing_guilds)
    prompter = FakePrompter(
        text={
            "LLM base_url": "https://api.test/v1",
            "Discord 토큰": "bad-token",
            "Discord guild_id": "12345",
            "Discord 채널 이름": "general, random",
        },
        confirm={"Discord 소스": True},
    )

    run_setup(prompter)

    settings = load_settings(tmp_path / "snaky.yaml")
    discord = settings.spaces["default"].discord
    assert discord is not None
    assert discord.guild_id == 12345
    assert discord.channels == ["general", "random"]
    assert calls["channels"] == []


def test_setup_external_database_uses_url_and_upgrades(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    calls = _install_fakes(monkeypatch)
    external_url = "postgresql://user:ext-pass@db.test:5432/snaky"
    prompter = FakePrompter(
        text={
            "LLM base_url": "https://api.test/v1",
            "데이터베이스 URL": external_url,
        },
        select={"데이터베이스 모드": 1},
    )

    result = run_setup(prompter)

    config_path = tmp_path / "snaky.yaml"
    settings = load_settings(config_path)
    assert settings.database.mode == "external"
    assert settings.database_url == external_url
    assert calls["ensure_postgres"] == []
    assert calls["upgrade"] == [external_url]
    yaml_text = config_path.read_text(encoding="utf-8")
    assert external_url not in yaml_text
    assert "ext-pass" not in yaml_text
    assert result.settings.database_url == external_url


def test_setup_saves_files_even_when_doctor_checks_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_env(tmp_path, monkeypatch)
    failures = [Check(name="DB", ok=False, detail="연결 실패"), Check(name="chat", ok=True, detail="ok")]
    calls = _install_fakes(monkeypatch, checks=failures)
    prompter = FakePrompter(text={"LLM base_url": "https://api.test/v1"})

    result = run_setup(prompter)

    assert (tmp_path / "snaky.yaml").exists()
    assert (tmp_path / ".env").exists()
    assert calls["doctor"] == [result.settings]
    assert result.checks == failures
    summary = format_setup_summary(result)
    assert "FAIL" in summary
    assert "연결 실패" in summary


def test_setup_summary_masks_secrets(tmp_path: Path) -> None:
    settings = Settings(
        llm=EndpointConfig(
            base_url="https://api.test/v1",
            model="qwen",
            api_key="sk-llm-SECRET",
        ),
        embeddings=EmbeddingConfig(
            base_url="https://api.test/v1",
            model="bge-m3",
            dim=4,
            api_key="emb-SECRET",
        ),
        database_url="postgresql://u:db-SECRET@db.test:5432/snaky",
        wiki_root=Path("/tmp/wiki"),
        spaces={"demo": SpaceConfig()},
        mcp=McpConfig(host="0.0.0.0", port=8765, space="demo"),
        github_token="gh-SECRET",
        discord_token="dc-SECRET",
        notion_token="notion-SECRET",
        mcp_token="mcp-TOKEN-ALLOWED",
    )
    result = SetupResult(
        config_path=tmp_path / "snaky.yaml",
        env_path=tmp_path / ".env",
        settings=settings,
        checks=[
            Check(name="DB", ok=True, detail="연결과 확장 확인"),
            Check(name="chat", ok=False, detail="timeout"),
        ],
        mcp_token="mcp-TOKEN-ALLOWED",
    )

    summary = format_setup_summary(result)

    assert f"설정 저장: {tmp_path / 'snaky.yaml'}" in summary
    assert "demo" in summary
    assert "DB" in summary and "연결과 확장 확인" in summary
    assert "FAIL" in summary and "timeout" in summary
    assert "다음: snaky" in summary
    assert (
        'claude mcp add --transport http snaky http://localhost:8765/mcp '
        '--header "Authorization: Bearer mcp-TOKEN-ALLOWED"'
    ) in summary
    for secret in (
        "sk-llm-SECRET",
        "emb-SECRET",
        "db-SECRET",
        "gh-SECRET",
        "dc-SECRET",
        "notion-SECRET",
    ):
        assert secret not in summary

    remote = replace(
        result,
        settings=settings.model_copy(
            update={"mcp": McpConfig(host="192.168.0.5", port=9000, space="demo")}
        ),
    )
    remote_summary = format_setup_summary(remote)
    assert "http://192.168.0.5:9000/mcp" in remote_summary


def test_write_setup_files_updates_managed_env_keys_and_preserves_others(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "cfg" / "snaky.yaml"
    env_path = config_path.parent / ".env"
    env_path.parent.mkdir()
    env_path.write_text(
        "# comment\nOTHER=keep\nSNAKY_LLM__API_KEY=old\n  indented=line\n",
        encoding="utf-8",
    )
    settings = Settings(
        llm=EndpointConfig(base_url="https://api.test/v1", model="qwen", api_key="new-key"),
        embeddings=EmbeddingConfig(
            base_url="https://api.test/v1", model="bge-m3", dim=4, api_key="none"
        ),
        database_url="postgresql://u:p@h:5432/db",
        wiki_root=tmp_path / "wiki",
        spaces={"default": SpaceConfig()},
        mcp=McpConfig(host="0.0.0.0", port=8765, space="default"),
        mcp_token="mcp-tok",
    )

    write_setup_files(
        config_path,
        env_path,
        settings,
        {
            "SNAKY_LLM__API_KEY": "new-key",
            "SNAKY_DATABASE_URL": "postgresql://u:p@h:5432/db",
        },
    )

    env_text = env_path.read_text(encoding="utf-8")
    assert "# comment" in env_text
    assert "OTHER=keep" in env_text
    assert "  indented=line" in env_text
    assert "SNAKY_LLM__API_KEY=new-key" in env_text
    assert "SNAKY_LLM__API_KEY=old" not in env_text
    assert "SNAKY_DATABASE_URL=postgresql://u:p@h:5432/db" in env_text
    yaml_text = config_path.read_text(encoding="utf-8")
    assert "new-key" not in yaml_text
    assert "mcp-tok" not in yaml_text
    assert "database_url" not in yaml_text
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_path.parent.stat().st_mode) == 0o700
