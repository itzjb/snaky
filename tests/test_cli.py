"""snaky CLI 명령 테스트."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest
from typer.testing import CliRunner

import snaky.cli
from snaky import cli
from snaky.banner import text_width
from snaky.cli import app
from snaky.config import (
    DatabaseConfig,
    EmbeddingConfig,
    EndpointConfig,
    McpConfig,
    Settings,
)
from snaky.core.doctor import Check
from snaky.core.members import Access
from snaky.setup import SetupError, SetupResult
from snaky.setup_prompt import GoBack

runner = CliRunner()


def _make_settings(
    tmp_path: Path,
    *,
    mode: Literal["docker", "external"] = "docker",
    port: int = 5433,
    mcp_port: int = 8765,
) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="https://llm.test/v1", model="llm"),
        embeddings=EmbeddingConfig(
            base_url="https://llm.test/v1", model="embed", dim=8
        ),
        database_url=(
            f"postgresql+psycopg://snaky:pw-secret@127.0.0.1:{port}/snaky"
        ),
        wiki_root=tmp_path / "wiki",
        spaces={},
        mcp=McpConfig(host="0.0.0.0", port=mcp_port, space="default"),
        database=DatabaseConfig(mode=mode, port=port),
        mcp_token="mcp-token-123",
    )


def _any_settings() -> SimpleNamespace:
    """명령이 설정을 그대로 넘기는지만 볼 때 쓰는 대역."""
    return SimpleNamespace(
        embeddings=SimpleNamespace(dim=8),
        mcp=McpConfig(space="demo"),
        language="ko",
        wiki_language="ko",
    )


def _make_setup_result(tmp_path: Path) -> SetupResult:
    return SetupResult(
        config_path=tmp_path / "snaky.yaml",
        env_path=tmp_path / ".env",
        settings=_make_settings(tmp_path),
        checks=[Check(name="DB", ok=True, detail="좋음")],
        mcp_token="mcp-token-123",
    )


def test_worker_exits_1_when_settings_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode() -> None:
        raise RuntimeError("설정 없음")

    monkeypatch.setattr(snaky.cli, "load_settings", explode)

    result = runner.invoke(app, ["worker"])

    assert result.exit_code == 1


def test_worker_runs_run_worker_with_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _any_settings()
    monkeypatch.setattr(snaky.cli, "load_settings", lambda: settings)
    calls: list[object] = []

    async def fake_run_worker(received: object, stop: asyncio.Event) -> None:
        calls.append(received)
        stop.set()

    monkeypatch.setattr("snaky.wiki.worker.run_worker", fake_run_worker, raising=False)

    result = runner.invoke(app, ["worker"])

    assert result.exit_code == 0
    assert calls == [settings]


def test_mcp_command_serves_with_loaded_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _any_settings()
    served: list[object] = []

    async def fake_serve(received: object) -> None:
        served.append(received)

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "serve_mcp", fake_serve)

    result = runner.invoke(cli.app, ["mcp"])

    assert result.exit_code == 0
    assert served == [settings]


def test_mcp_command_reports_settings_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> None:
        raise RuntimeError("snaky.yaml 없음")

    monkeypatch.setattr(cli, "load_settings", fail)

    result = runner.invoke(cli.app, ["mcp"])

    assert result.exit_code == 1
    assert "설정을 읽지 못했다" in result.output
    assert "snaky.yaml 없음" in result.output


def test_bare_snaky_without_tty_exits_with_setup_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.setattr("snaky.cli.sys.stdin.isatty", lambda: False)

    result = runner.invoke(app, [])

    assert result.exit_code == 1
    assert "snaky setup" in result.output


def test_bare_snaky_with_tty_and_no_config_starts_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    setup_result = _make_setup_result(tmp_path)
    calls: list[bool] = []

    def fake_run_setup(section: str | None = None) -> SetupResult:
        calls.append(True)
        return setup_result

    monkeypatch.setattr(cli, "run_setup", fake_run_setup)

    result = runner.invoke(app, [], input="n\n")

    assert result.exit_code == 0
    assert calls == [True]
    assert "지금 서버를 시작할까요?" in result.output
    assert "설정 저장" in result.output


@pytest.mark.parametrize(
    ("checks_ok", "answer", "started"),
    [(True, "y\n", True), (True, "n\n", False), (False, "", False)],
)
def test_first_setup_offers_to_start_server_only_when_checks_pass(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    checks_ok: bool,
    answer: str,
    started: bool,
) -> None:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    setup_result = _make_setup_result(tmp_path)
    setup_result.checks = [Check(name="DB", ok=checks_ok, detail="-")]
    monkeypatch.setattr(cli, "run_setup", lambda section=None: setup_result)
    calls: list[bool] = []
    monkeypatch.setattr(cli, "_start_server", lambda: calls.append(True))

    result = runner.invoke(app, [], input=answer)

    assert result.exit_code == 0
    assert bool(calls) is started


def test_setup_command_passes_section(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    received: list[str | None] = []

    def fake_run_setup(section: str | None = None) -> SetupResult:
        received.append(section)
        return _make_setup_result(tmp_path)

    monkeypatch.setattr(cli, "run_setup", fake_run_setup)

    result = runner.invoke(app, ["setup", "discord"])

    assert result.exit_code == 0
    assert received == ["discord"]


def test_bare_snaky_with_config_and_no_tty_runs_serve(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    (tmp_path / "snaky.yaml").write_text("llm: {}\n", encoding="utf-8")
    calls: list[bool] = []
    monkeypatch.setattr(cli, "serve", lambda: calls.append(True))

    result = runner.invoke(app, [])

    assert result.exit_code == 0
    assert calls == [True]


@pytest.mark.parametrize(
    ("answers", "events"),
    [
        ("1\n", ["serve"]),
        ("\n", ["serve"]),
        ("2\n5\n", ["chat"]),
        ("3\n5\n", ["team"]),
        ("4\ny\n", ["setup", "serve"]),
        ("4\nn\n", ["setup"]),
        ("5\n", []),
        ("", []),
    ],
)
def test_bare_snaky_with_config_asks_serve_or_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answers: str, events: list[str]
) -> None:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    (tmp_path / "snaky.yaml").write_text("llm: {}\n", encoding="utf-8")
    seen: list[str] = []

    def fake_run_setup(section: str | None = None) -> SetupResult:
        seen.append("setup")
        return _make_setup_result(tmp_path)

    monkeypatch.setattr(cli, "run_setup", fake_run_setup)
    monkeypatch.setattr(cli, "_start_server", lambda: seen.append("serve"))
    monkeypatch.setattr(cli, "_start_chat", lambda: seen.append("chat"))
    monkeypatch.setattr(cli, "_open_team", lambda: seen.append("team"))

    result = runner.invoke(app, [], input=answers)

    assert result.exit_code == 0, result.output
    assert seen == events


def test_back_from_settings_returns_to_start_menu(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    (tmp_path / "snaky.yaml").write_text("llm: {}\n", encoding="utf-8")

    def go_back(section: str | None = None) -> SetupResult:
        raise GoBack

    monkeypatch.setattr(cli, "run_setup", go_back)
    started: list[bool] = []
    monkeypatch.setattr(cli, "_start_server", lambda: started.append(True))

    result = runner.invoke(app, [], input="4\n1\n")

    assert result.exit_code == 0, result.output
    assert result.output.count("무엇을 할까요?") == 2
    assert started == [True]


def test_setup_command_prints_summary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    setup_result = _make_setup_result(tmp_path)
    monkeypatch.setattr(cli, "run_setup", lambda section=None: setup_result)

    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 0
    assert f"설정 저장: {tmp_path / 'snaky.yaml'}" in result.output
    assert "OK" in result.output
    assert "다음: snaky" in result.output
    assert (
        "MCP 등록: claude mcp add --transport http snaky "
        "http://localhost:8765/mcp" in result.output
    )
    assert "Bearer mcp-token-123" in result.output
    assert "pw-secret" not in result.output


def test_setup_command_keyboard_interrupt_exits_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def interrupt(section: str | None = None) -> SetupResult:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "run_setup", interrupt)

    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 1
    assert "취소" in result.output


def test_setup_command_reports_setup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(section: str | None = None) -> SetupResult:
        raise SetupError("입력 오류")

    monkeypatch.setattr(cli, "run_setup", fail)

    result = runner.invoke(app, ["setup"])

    assert result.exit_code == 1
    assert "입력 오류" in result.output


def test_serve_prepares_database_and_runs_supervisor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _make_settings(tmp_path, mode="docker", port=5434, mcp_port=8766)
    events: list[object] = []
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(
        cli, "configure_logging", lambda only_space=None: events.append("logging")
    )
    monkeypatch.setattr(
        cli,
        "ensure_postgres",
        lambda port, password: events.append(("postgres", port, password)),
    )
    monkeypatch.setattr(
        cli,
        "upgrade_database",
        lambda url: events.append(("upgrade", url)),
    )
    monkeypatch.setattr(cli, "_check_vectors", lambda _settings: events.append("vectors"))
    monkeypatch.setattr(
        cli,
        "ensure_mcp_port_available",
        lambda host, port: events.append(("port", host, port)),
    )

    async def fake_serve_all(received: Settings) -> None:
        events.append(("serve_all", received))

    monkeypatch.setattr(cli, "serve_all", fake_serve_all)

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    assert events == [
        "logging",
        ("postgres", 5434, "pw-secret"),
        ("upgrade", settings.database_url),
        "vectors",
        ("port", "0.0.0.0", 8766),
        ("serve_all", settings),
    ]


@pytest.mark.parametrize("columns", [90, 30])
def test_server_header_fits_window(tmp_path: Path, columns: int) -> None:
    settings = _make_settings(tmp_path, mode="docker")
    header = cli._server_header(settings, None, columns, False)
    lines = header.split("\n")
    assert "snaky 실행 중" in lines[0]
    assert ("Ctrl+C로 종료" in lines[0]) is (columns == 90)
    assert "    MCP     http://localhost:8765/mcp" in lines
    assert text_width(lines[0]) <= columns and text_width(lines[-1]) <= columns
    assert "이 컴퓨터에서만" in header and "팀 코드" not in header


def test_server_header_shows_invite_only_with_code(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, mode="docker")
    settings.mcp.public_url = "https://team.ngrok-free.app"
    header = cli._server_header(settings, Access("7K4M-Q2XD", ""), 90, False)
    assert "snaky https://team.ngrok-free.app/mcp" in header
    assert "팀 코드: 7K4M-Q2XD" in header
    assert "Bearer" not in header


def test_serve_skips_docker_for_external_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _make_settings(tmp_path, mode="external", port=5433)
    events: list[object] = []
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "configure_logging", lambda only_space=None: None)

    def fail_postgres(port: int, password: str) -> None:
        raise AssertionError("external 모드에서 ensure_postgres 호출")

    monkeypatch.setattr(cli, "ensure_postgres", fail_postgres)
    monkeypatch.setattr(
        cli, "upgrade_database", lambda url: events.append(("upgrade", url))
    )
    monkeypatch.setattr(cli, "_check_vectors", lambda _settings: None)
    monkeypatch.setattr(
        cli,
        "ensure_mcp_port_available",
        lambda host, port: events.append(("port", host, port)),
    )

    async def fake_serve_all(received: Settings) -> None:
        events.append(("serve_all", received))

    monkeypatch.setattr(cli, "serve_all", fake_serve_all)

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 0, result.output
    assert events == [
        ("upgrade", settings.database_url),
        ("port", "0.0.0.0", 8765),
        ("serve_all", settings),
    ]


def test_serve_reports_startup_error_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = _make_settings(tmp_path)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "configure_logging", lambda only_space=None: None)
    monkeypatch.setattr(cli, "ensure_postgres", lambda port, password: None)
    monkeypatch.setattr(cli, "upgrade_database", lambda url: None)
    monkeypatch.setattr(cli, "_check_vectors", lambda _settings: None)

    def busy_port(host: str, port: int) -> None:
        raise RuntimeError("MCP 포트를 사용할 수 없다: 0.0.0.0:8765")

    monkeypatch.setattr(cli, "ensure_mcp_port_available", busy_port)

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "MCP 포트를 사용할 수 없다" in result.output
    assert "snaky doctor" in result.output


def test_settings_error_includes_setup_and_example_hints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> None:
        raise RuntimeError("snaky.yaml 없음")

    monkeypatch.setattr(cli, "load_settings", fail)

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 1
    assert "설정을 읽지 못했다" in result.output
    assert "snaky.yaml 없음" in result.output
    assert "snaky setup" in result.output
    assert "snaky.example.yaml" in result.output


def test_mcp_command_configures_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _any_settings()
    calls: list[str] = []

    async def fake_serve(received: object) -> None:
        pass

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(
        cli, "configure_logging", lambda level=None: calls.append("logging")
    )
    monkeypatch.setattr(cli, "serve_mcp", fake_serve)

    result = runner.invoke(cli.app, ["mcp"])

    assert result.exit_code == 0
    assert calls == ["logging"]


def test_version_flag_prints_version() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.startswith("snaky ")


def test_help_lists_product_commands() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    for name in ("setup", "serve", "doctor", "eval", "wiki"):
        assert name in result.output


def test_chat_needs_terminal() -> None:
    result = runner.invoke(app, ["chat"])

    assert result.exit_code == 1
    assert "터미널" in result.output


@pytest.mark.parametrize("command", [["reindex"], ["wiki", "rebuild"]])
def test_rebuilding_commands_refuse_while_server_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    async def serving(_settings: Settings) -> SimpleNamespace:
        return SimpleNamespace(ok=True)

    monkeypatch.setattr(cli, "load_settings", lambda: _make_settings(tmp_path))
    monkeypatch.setattr(cli, "check_mcp", serving)
    monkeypatch.setattr(
        cli, "_prepare_database", lambda _settings: pytest.fail("DB를 건드리면 안 된다")
    )

    result = runner.invoke(app, command)

    assert result.exit_code == 1
    assert "켜져 있습니다" in result.output
