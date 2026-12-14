"""snaky CLI 명령 테스트."""

from __future__ import annotations

import asyncio

import pytest
from typer.testing import CliRunner

import snaky.cli
from snaky.cli import app

runner = CliRunner()


def test_worker_exits_1_when_settings_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode() -> None:
        raise RuntimeError("설정 없음")

    monkeypatch.setattr(snaky.cli, "load_settings", explode)

    result = runner.invoke(app, ["worker"])

    assert result.exit_code == 1


def test_worker_runs_run_worker_with_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = object()
    monkeypatch.setattr(snaky.cli, "load_settings", lambda: settings)
    calls: list[object] = []

    async def fake_run_worker(received: object, stop: asyncio.Event) -> None:
        calls.append(received)
        stop.set()

    monkeypatch.setattr("snaky.wiki.worker.run_worker", fake_run_worker, raising=False)

    result = runner.invoke(app, ["worker"])

    assert result.exit_code == 0
    assert calls == [settings]
