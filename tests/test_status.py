"""snaky status 명령 테스트."""

from __future__ import annotations

import asyncio
import socket
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlalchemy.engine import URL
from typer.testing import CliRunner

import snaky.cli
from snaky.cli import app
from snaky.config import (
    EmbeddingConfig,
    EndpointConfig,
    McpConfig,
    Settings,
)
from snaky.core.tables import jobs, wiki_changes
from snaky.status import StatusItem, collect_status

runner = CliRunner()


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _settings(
    tmp_path: Path,
    *,
    database_url: str,
    mcp_host: str = "127.0.0.1",
    mcp_port: int | None = None,
    mcp_space: str = "default",
) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="https://llm.test/v1", model="llm"),
        embeddings=EmbeddingConfig(
            base_url="https://llm.test/v1", model="embed", dim=8
        ),
        database_url=database_url,
        wiki_root=tmp_path / "wiki",
        spaces={},
        mcp=McpConfig(
            host=mcp_host,
            port=_unused_port() if mcp_port is None else mcp_port,
            space=mcp_space,
        ),
    )


def _schema_url(url: URL, schema: str) -> str:
    rendered = url.update_query_dict({"options": f"-c search_path={schema},public"})
    return rendered.render_as_string(hide_password=False)


async def test_collect_status_reports_db_mcp_jobs_and_changes(
    db, migrated_schema: str, tmp_path: Path
) -> None:
    database_url = _schema_url(db.engine.url, migrated_schema)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    await db.execute(
        insert(jobs),
        [
            {"space": "demo", "kind": "ingest", "lane": "live", "status": "queued"},
            {"space": "demo", "kind": "ingest", "lane": "live", "status": "queued"},
            {"space": "demo", "kind": "ingest", "lane": "live", "status": "running"},
            {"space": "demo", "kind": "ingest", "lane": "live", "status": "failed"},
            {"space": "demo", "kind": "ingest", "lane": "live", "status": "done"},
        ],
    )
    await db.execute(
        insert(wiki_changes),
        [
            {
                "space": "demo",
                "at": now,
                "kind": "ingest",
                "pages": ["wiki/old.md"],
                "reason": "old",
                "ok": True,
            },
            {
                "space": "demo",
                "at": now.replace(hour=13),
                "kind": "ingest",
                "pages": ["wiki/latest.md"],
                "reason": "new",
                "ok": True,
            },
            {
                "space": "demo",
                "at": now.replace(hour=14),
                "kind": "ingest",
                "pages": ["wiki/failed.md"],
                "reason": "failed",
                "ok": False,
            },
        ],
    )
    await db.commit()

    async def close_writer(
        _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(close_writer, "127.0.0.1", 0)
    mcp_port = int(server.sockets[0].getsockname()[1])
    try:
        settings = _settings(
            tmp_path,
            database_url=database_url,
            mcp_host="0.0.0.0",
            mcp_port=mcp_port,
        )
        items = await collect_status(settings)
    finally:
        server.close()
        await server.wait_closed()

    by_label = {item.label: item for item in items}
    assert list(by_label) == ["DB", "MCP", "작업 큐", "최근 변경"]
    assert by_label["DB"].ok is True
    assert by_label["MCP"].ok is True
    assert by_label["MCP"].value == "수신 중"

    jobs_value = by_label["작업 큐"].value
    assert "2" in jobs_value
    assert "1" in jobs_value
    assert "wiki/latest.md" in by_label["최근 변경"].value
    assert "2026-12-15" in by_label["최근 변경"].value
    assert "wiki/failed.md" not in by_label["최근 변경"].value
    assert "pw-" not in " ".join(item.value for item in items)


async def test_collect_status_mcp_closed_when_no_listener(tmp_path: Path) -> None:
    port = _unused_port()
    settings = _settings(
        tmp_path,
        database_url="postgresql+psycopg://u:secret@127.0.0.1:1/db",
        mcp_host="127.0.0.1",
        mcp_port=port,
    )

    items = await collect_status(settings)

    mcp = next(item for item in items if item.label == "MCP")
    assert mcp.ok is False
    assert mcp.value == "닫힘"


async def test_collect_status_reports_db_failure_without_raising(
    tmp_path: Path,
) -> None:
    port = _unused_port()
    settings = _settings(
        tmp_path,
        database_url=(
            f"postgresql+psycopg://u:db-SECRET@127.0.0.1:{port}/db?connect_timeout=1"
        ),
    )

    items = await collect_status(settings)

    by_label = {item.label: item for item in items}
    assert by_label["DB"].ok is False
    assert by_label["작업 큐"].ok is False
    assert by_label["작업 큐"].value == "확인 불가"
    assert by_label["최근 변경"].ok is False
    assert "db-SECRET" not in by_label["DB"].value


async def test_collect_status_changes_none_when_no_rows(
    db, migrated_schema: str, tmp_path: Path
) -> None:
    database_url = _schema_url(db.engine.url, migrated_schema)
    settings = _settings(tmp_path, database_url=database_url)

    items = await collect_status(settings)

    changes = next(item for item in items if item.label == "최근 변경")
    assert changes.value == "없음"


def test_status_command_prints_config_and_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    monkeypatch.delenv("SNAKY_CONFIG", raising=False)
    settings = _settings(
        tmp_path,
        database_url="postgresql+psycopg://u:pw-secret@127.0.0.1:1/db",
        mcp_space="demo",
    )
    monkeypatch.setattr(snaky.cli, "load_settings", lambda: settings)

    async def fake_collect_status(_settings: Settings) -> list[StatusItem]:
        return [
            StatusItem(label="DB", value="연결됨", ok=True),
            StatusItem(label="MCP", value="닫힘", ok=False),
        ]

    monkeypatch.setattr(snaky.cli, "collect_status", fake_collect_status)

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0, result.output
    assert f"설정: {tmp_path / 'snaky.yaml'}" in result.output
    assert "space: demo" in result.output
    assert "소스: 없음" in result.output
    assert "DB: 연결됨" in result.output
    assert "MCP: 닫힘" in result.output
    assert "pw-secret" not in result.output


def test_status_command_settings_error_exits_1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> Settings:
        raise RuntimeError("snaky.yaml 없음")

    monkeypatch.setattr(snaky.cli, "load_settings", fail)

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 1
    assert "설정을 읽지 못했다" in result.output
