"""snaky delete가 snaky가 만든 것만 지우는지 확인한다."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from snaky import cleanup, cli
from snaky.config import DatabaseConfig, EmbeddingConfig, EndpointConfig, McpConfig, Settings
from snaky.core.postgres import CONTAINER, VOLUME, PostgresError
from snaky.status import StatusItem


class FakeDocker:
    def __init__(self, *, managed: bool = True, daemon: bool = True) -> None:
        self.managed = managed
        self.daemon = daemon
        self.removed: list[str] = []

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        if not self.daemon:
            return subprocess.CompletedProcess(args, 1, "", "Cannot connect to the Docker daemon")
        if args[1:3] == ["volume", "ls"]:
            return subprocess.CompletedProcess(args, 0, f"other\n{VOLUME}\n", "")
        if args[1] == "inspect":
            labels = {"snaky.managed": "true"} if self.managed else {}
            return subprocess.CompletedProcess(
                args, 0, json.dumps({"Config": {"Labels": labels}}), ""
            )
        assert args[1:3] in (["rm", "-f"], ["volume", "rm"])
        self.removed.append(args[-1])
        return subprocess.CompletedProcess(args, 0, "", "")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    (tmp_path / "config").mkdir()
    for name in ("snaky.yaml", "snaky.yaml.bak", ".env"):
        (tmp_path / "config" / name).write_text("x")
    wiki = tmp_path / "wiki" / "default"
    (wiki / ".git").mkdir(parents=True)
    (wiki / "SCHEMA.md").write_text("x")
    (tmp_path / "wiki" / "내 문서").mkdir()
    return tmp_path


def settings(home: Path, mode: str = "docker") -> Settings:
    endpoint = {"base_url": "http://127.0.0.1:9/v1", "model": "m"}
    return Settings(
        llm=EndpointConfig(**endpoint),
        embeddings=EmbeddingConfig(**endpoint, dim=8),
        database_url="postgresql+psycopg://snaky:pw@127.0.0.1:9/snaky",
        wiki_root=home / "wiki",
        spaces={},
        mcp=McpConfig(space="default"),
        database=DatabaseConfig(mode=mode),  # pyright: ignore[reportArgumentType]
    )


def run(
    monkeypatch: pytest.MonkeyPatch, config: Settings, docker: FakeDocker, answer: str,
    *, serving: bool = False,
) -> tuple[int, str]:
    async def check(_settings: Settings) -> StatusItem:
        return StatusItem(label="MCP", value="", ok=serving)

    make_plan = cleanup.make_plan
    monkeypatch.setattr(cli, "check_mcp", check)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(cli, "load_settings", lambda: config)
    monkeypatch.setattr(cli.cleanup, "make_plan", lambda found: make_plan(found, docker))
    result = CliRunner().invoke(cli.app, ["delete"], input=answer)
    return result.exit_code, result.output


def test_delete_removes_only_what_snaky_made(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docker = FakeDocker()

    code, output = run(monkeypatch, settings(home), docker, "삭제\n")

    assert code == 0, output
    assert docker.removed == [CONTAINER, VOLUME]
    assert not (home / "config").exists()
    assert [path.name for path in (home / "wiki").iterdir()] == ["내 문서"]


@pytest.mark.parametrize("answer", ["\n", "y\n", ""])
def test_delete_needs_the_exact_word(
    home: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    docker = FakeDocker()

    _, output = run(monkeypatch, settings(home), docker, answer)

    assert "아무것도 지우지 않았습니다" in output
    assert docker.removed == []
    assert (home / "config" / ".env").exists()
    assert (home / "wiki" / "default").exists()


@pytest.mark.parametrize("docker", [FakeDocker(daemon=False), FakeDocker(managed=False)])
def test_delete_stops_before_anything_when_docker_is_unclear(
    home: Path, monkeypatch: pytest.MonkeyPatch, docker: FakeDocker
) -> None:
    code, output = run(monkeypatch, settings(home), docker, "삭제\n")

    assert code == 1
    assert "아무것도 지우지 않았습니다" in output
    assert docker.removed == []
    assert (home / "config" / "snaky.yaml").exists()


def test_delete_refuses_while_server_runs(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    docker = FakeDocker()

    code, output = run(monkeypatch, settings(home), docker, "삭제\n", serving=True)

    assert code == 1 and "켜져 있습니다" in output
    assert docker.removed == []


def test_failed_db_removal_keeps_config(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Stuck(FakeDocker):
        def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
            if args[1:3] == ["rm", "-f"]:
                return subprocess.CompletedProcess(args, 1, "", "busy")
            return super().__call__(args)

    code, _ = run(monkeypatch, settings(home), Stuck(), "삭제\n")

    assert code == 1
    assert (home / "config" / "snaky.yaml").exists()
    assert (home / "wiki" / "default").exists()


def test_external_db_and_foreign_env_are_kept(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = home / "project"
    project.mkdir()
    (project / "snaky.yaml").write_text("x")
    (project / ".env").write_text("OTHER_KEY=1")
    monkeypatch.setenv("SNAKY_CONFIG", str(project / "snaky.yaml"))
    docker = FakeDocker(daemon=False)

    code, output = run(monkeypatch, settings(home, "external"), docker, "삭제\n")

    assert code == 0, output
    assert "직접 운영하는 DB" in output
    assert [path.name for path in project.iterdir()] == [".env"]


def test_broken_config_still_finds_default_wiki(home: Path) -> None:
    wiki = home / "data" / "snaky" / "wiki" / "default"
    (wiki / ".git").mkdir(parents=True)
    (wiki / "SCHEMA.md").write_text("x")

    plan = cleanup.make_plan(None, FakeDocker())

    assert [target.label for target in plan.targets] == ["DB", "위키", "설정"]


def test_daemon_down_is_not_reported_as_nothing(home: Path) -> None:
    with pytest.raises(PostgresError):
        cleanup.make_plan(None, FakeDocker(daemon=False))
