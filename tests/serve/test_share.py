from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import pytest

from snaky.config import EmbeddingConfig, EndpointConfig, McpConfig, Settings, SpaceConfig
from snaky.serve import share
from snaky.serve.share import ShareError, normalize_url, register_command, team_address


def make_settings(mcp: McpConfig) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="http://localhost/v1", model="test"),
        embeddings=EmbeddingConfig(base_url="http://localhost/v1", model="embed", dim=8),
        database_url="postgresql+psycopg://unused",
        wiki_root=Path("/tmp/wiki"),
        spaces={"demo": SpaceConfig()},
        mcp=mcp,
        mcp_token="shared-token",
    )


def fake_ngrok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> Path:
    """진짜 터널 대신 로그만 흉내 내는 ngrok."""
    path = tmp_path / "ngrok"
    path.write_text(f"#!/bin/sh\necho $$ > {tmp_path}/pid\necho \"$@\" > {tmp_path}/args\n{script}")
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return tmp_path


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("wiki.example.com", "https://wiki.example.com"),
        (" https://Wiki.example.com/mcp/ ", "https://wiki.example.com"),
        ("http://localhost:8765", "http://localhost:8765"),
    ],
)
def test_normalize_url(raw: str, expected: str) -> None:
    assert normalize_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "http://wiki.example.com", "https://a.com/wiki", "ftp://a.com", "https://a.com:x"],
)
def test_normalize_url_rejects(raw: str) -> None:
    with pytest.raises(ShareError):
        normalize_url(raw)


def test_command_has_secret_only_when_code_cannot_be_used() -> None:
    public = make_settings(McpConfig(space="demo", public_url="https://a.ngrok-free.app"))
    assert register_command(public).endswith(" snaky https://a.ngrok-free.app/mcp")
    for url in ("", "http://192.168.0.12:8765"):
        settings = make_settings(McpConfig(space="demo", public_url=url))
        assert "Bearer shared-token" in register_command(settings)


def test_lan_ip_prefers_wifi_over_vpn_route(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(share.sys, "platform", "darwin")
    monkeypatch.setattr(share, "_mac_ip", lambda: "192.168.0.12")
    assert share.lan_url(8765) == "http://192.168.0.12:8765"


def test_ngrok_address_is_used_while_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = fake_ngrok(
        tmp_path,
        monkeypatch,
        'echo \'{"lvl":"info","msg":"no configuration paths supplied"}\'\n'
        'echo \'{"lvl":"info","msg":"started tunnel","url":"https://team.ngrok-free.app"}\'\n'
        "exec sleep 60\n",
    )
    settings = make_settings(McpConfig(space="demo", port=9001, tunnel="ngrok"))
    with team_address(settings) as opened:
        assert opened.mcp.public_url == "https://team.ngrok-free.app"
        pid = int((home / "pid").read_text())
        os.kill(pid, 0)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    args = (home / "args").read_text()
    assert args.startswith("http 9001") and "--inspect=false" in args


def test_ngrok_failure_keeps_server_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake_ngrok(
        tmp_path, monkeypatch, 'echo \'{"lvl":"eror","err":"authentication failed"}\'\nexit 1\n'
    )
    with team_address(make_settings(McpConfig(space="demo", tunnel="ngrok"))) as opened:
        assert opened.mcp.public_url == ""
    assert "authentication failed" in caplog.text


def test_missing_ngrok_keeps_server_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with team_address(make_settings(McpConfig(space="demo", tunnel="ngrok"))) as opened:
        assert opened.mcp.public_url == ""
    assert "설치돼 있지 않아" in caplog.text


def test_lost_tunnel_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake_ngrok(
        tmp_path,
        monkeypatch,
        'echo \'{"msg":"started tunnel","url":"https://team.ngrok-free.app"}\'\nexit 0\n',
    )
    with team_address(make_settings(McpConfig(space="demo", tunnel="ngrok"))):
        deadline = time.monotonic() + 5
        while "접속할 수 없습니다" not in caplog.text and time.monotonic() < deadline:
            time.sleep(0.02)
    assert "접속할 수 없습니다" in caplog.text


def test_changed_wifi_address_is_updated_and_reported(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(share, "lan_ip", lambda: "192.168.0.20")
    caplog.set_level(logging.WARNING)
    saved = make_settings(McpConfig(space="demo", public_url="http://192.168.0.12:8765"))
    with team_address(saved) as opened:
        assert opened.mcp.public_url == "http://192.168.0.20:8765"
    assert "바뀌었습니다" in caplog.text

    domain = make_settings(McpConfig(space="demo", public_url="https://wiki.example.com"))
    with team_address(domain) as opened:
        assert opened.mcp.public_url == "https://wiki.example.com"
