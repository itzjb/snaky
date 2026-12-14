from __future__ import annotations

import pytest
from typer.testing import CliRunner

from snaky import cli


def test_mcp_command_serves_with_loaded_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = object()
    served: list[object] = []

    async def fake_serve(received: object) -> None:
        served.append(received)

    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "serve_mcp", fake_serve)

    result = CliRunner().invoke(cli.app, ["mcp"])

    assert result.exit_code == 0
    assert served == [settings]


def test_mcp_command_reports_settings_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail() -> None:
        raise RuntimeError("snaky.yaml 없음")

    monkeypatch.setattr(cli, "load_settings", fail)

    result = CliRunner().invoke(cli.app, ["mcp"])

    assert result.exit_code == 1
    assert "설정을 읽지 못했다" in result.output
    assert "snaky.yaml 없음" in result.output
