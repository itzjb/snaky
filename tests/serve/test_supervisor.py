"""서비스 슈퍼바이저 테스트."""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path

import pytest

from snaky.config import (
    DiscordSpace,
    EmbeddingConfig,
    EndpointConfig,
    McpConfig,
    Settings,
    SpaceConfig,
)
from snaky.core.tables import DIM
from snaky.serve import supervisor

SPACE = "demo"


def make_settings(wiki_root: Path, *, with_discord: bool) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="http://localhost/v1", model="test"),
        embeddings=EmbeddingConfig(
            base_url="http://localhost/v1", model="test-embed", dim=DIM
        ),
        database_url="postgresql+psycopg://unused",
        wiki_root=wiki_root,
        spaces={
            SPACE: SpaceConfig(
                discord=(
                    DiscordSpace(guild_id=10, channels=["backend"])
                    if with_discord
                    else None
                )
            )
        },
        mcp=McpConfig(space=SPACE),
        discord_token="token" if with_discord else "",
    )


async def test_run_services_starts_worker_mcp_and_skips_discord_without_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path, with_discord=False)
    started: list[str] = []
    stopped: list[str] = []
    worker_started = asyncio.Event()
    mcp_started = asyncio.Event()

    async def fake_worker(settings: Settings, stop: asyncio.Event) -> None:
        started.append("worker")
        worker_started.set()
        await stop.wait()
        stopped.append("worker")

    async def fake_mcp(settings: Settings, stop: asyncio.Event | None = None) -> None:
        started.append("mcp")
        mcp_started.set()
        assert stop is not None
        await stop.wait()
        stopped.append("mcp")

    async def fake_discord(settings: Settings, stop: asyncio.Event | None = None) -> None:
        started.append("discord")

    monkeypatch.setattr(supervisor, "run_worker", fake_worker)
    monkeypatch.setattr(supervisor, "serve_mcp", fake_mcp)
    monkeypatch.setattr(supervisor, "run_discord", fake_discord)

    stop = asyncio.Event()
    task = asyncio.create_task(supervisor.run_services(settings, stop))
    await asyncio.wait_for(
        asyncio.gather(worker_started.wait(), mcp_started.wait()), timeout=2
    )

    assert sorted(started) == ["mcp", "worker"]
    assert not stop.is_set()

    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert sorted(stopped) == ["mcp", "worker"]


async def test_discord_failure_does_not_stop_worker_and_mcp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path, with_discord=True)
    worker_started = asyncio.Event()
    mcp_started = asyncio.Event()
    discord_failed = asyncio.Event()

    async def fake_worker(settings: Settings, stop: asyncio.Event) -> None:
        worker_started.set()
        await stop.wait()

    async def fake_mcp(settings: Settings, stop: asyncio.Event | None = None) -> None:
        mcp_started.set()
        assert stop is not None
        await stop.wait()

    async def fake_discord(settings: Settings, stop: asyncio.Event | None = None) -> None:
        discord_failed.set()
        raise RuntimeError("discord 로그인 실패")

    monkeypatch.setattr(supervisor, "run_worker", fake_worker)
    monkeypatch.setattr(supervisor, "serve_mcp", fake_mcp)
    monkeypatch.setattr(supervisor, "run_discord", fake_discord)

    stop = asyncio.Event()
    task = asyncio.create_task(supervisor.run_services(settings, stop))
    await asyncio.wait_for(
        asyncio.gather(
            worker_started.wait(), mcp_started.wait(), discord_failed.wait()
        ),
        timeout=2,
    )
    await asyncio.sleep(0.05)

    assert not task.done()
    assert not stop.is_set()

    stop.set()
    await asyncio.wait_for(task, timeout=2)


async def test_worker_failure_sets_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path, with_discord=False)
    mcp_started = asyncio.Event()
    mcp_stopped = asyncio.Event()

    async def fake_worker(settings: Settings, stop: asyncio.Event) -> None:
        raise RuntimeError("worker 실패")

    async def fake_mcp(settings: Settings, stop: asyncio.Event | None = None) -> None:
        mcp_started.set()
        assert stop is not None
        await stop.wait()
        mcp_stopped.set()

    monkeypatch.setattr(supervisor, "run_worker", fake_worker)
    monkeypatch.setattr(supervisor, "serve_mcp", fake_mcp)

    stop = asyncio.Event()
    with pytest.raises(RuntimeError, match="worker 실패"):
        await asyncio.wait_for(supervisor.run_services(settings, stop), timeout=2)
    assert stop.is_set()
    assert mcp_stopped.is_set()


def test_ensure_mcp_port_available_rejects_used_port() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = int(server.getsockname()[1])
        with pytest.raises(RuntimeError):
            supervisor.ensure_mcp_port_available("127.0.0.1", port)
        with pytest.raises(RuntimeError):
            supervisor.ensure_mcp_port_available("0.0.0.0", port)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = int(probe.getsockname()[1])

    supervisor.ensure_mcp_port_available("127.0.0.1", free_port)
    supervisor.ensure_mcp_port_available("0.0.0.0", free_port)
