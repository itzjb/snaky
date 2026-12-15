from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from snaky import team
from snaky.config import EmbeddingConfig, EndpointConfig, McpConfig, Settings, SpaceConfig
from snaky.core.members import Access, Member
from snaky.setup_prompt import GoBack

NOW = datetime(2026, 12, 15, tzinfo=UTC)


class Picks:
    """정해 둔 순서대로 고르고, 다 고르면 뒤로 간다."""

    def __init__(self, *choices: str) -> None:
        self._choices = list(choices)
        self.seen: list[list[str]] = []

    def select(self, label: str, choices: list[str], default: int = 0) -> int:
        self.seen.append(choices)
        if not self._choices:
            raise GoBack
        wanted = self._choices.pop(0)
        return next(i for i, choice in enumerate(choices) if choice.startswith(wanted))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    data: dict[str, Any] = {
        "access": Access("7K4M-Q2XD", "https://team.ngrok-free.app"),
        "members": [Member(1, "준호", "c1", NOW, NOW)],
    }

    async def ensure(conn: object, space: str, url: str | None = None) -> Access:
        return data["access"]

    async def members(conn: object, space: str) -> list[Member]:
        return list(data["members"])

    async def remove(conn: object, space: str, member_id: int) -> None:
        data["members"] = [m for m in data["members"] if m.id != member_id]

    async def renew(conn: object, space: str) -> str:
        data["access"] = Access("NEW2-CODE", data["access"].url)
        return "NEW2-CODE"

    def run_db(settings: Settings, work: Callable[[Any], Awaitable[Any]]) -> Any:
        import asyncio

        async def run() -> Any:
            return await work(None)

        return asyncio.run(run())

    monkeypatch.setattr(team, "ensure_access", ensure)
    monkeypatch.setattr(team, "list_members", members)
    monkeypatch.setattr(team, "remove_member", remove)
    monkeypatch.setattr(team, "renew_code", renew)
    monkeypatch.setattr(team, "run_db", run_db)
    return data


def make_settings(**mcp: Any) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="http://localhost/v1", model="test"),
        embeddings=EmbeddingConfig(base_url="http://localhost/v1", model="embed", dim=8),
        database_url="postgresql+psycopg://unused",
        wiki_root=Path("/tmp/wiki"),
        spaces={"demo": SpaceConfig()},
        mcp=McpConfig(space="demo", **mcp),
        mcp_token="shared-token",
    )


def test_invite_renew_and_disconnect(
    store: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    picks: Any = Picks("새 코드", "연결 끊기: 준호")
    assert team.team_screen(make_settings(tunnel="ngrok"), picks) is False
    output = capsys.readouterr().out
    assert "snaky https://team.ngrok-free.app/mcp\n팀 코드: 7K4M-Q2XD" in output
    assert "NEW2-CODE" in output
    assert "shared-token" not in output
    assert store["members"] == []
    assert not any(choice.startswith("연결 끊기") for choice in picks.seen[-1])


@pytest.mark.usefixtures("store")
def test_without_address_asks_to_choose_one(capsys: pytest.CaptureFixture[str]) -> None:
    picks: Any = Picks("팀 주소 바꾸기")
    assert team.team_screen(make_settings(), picks) is True
    output = capsys.readouterr().out
    assert "팀 주소를 먼저 정하세요" in output
    assert "7K4M" not in output


@pytest.mark.usefixtures("store")
def test_wifi_shows_shared_token_command(capsys: pytest.CaptureFixture[str]) -> None:
    picks: Any = Picks()
    team.team_screen(make_settings(public_url="http://192.168.0.12:8765"), picks)
    output = capsys.readouterr().out
    assert "http://192.168.0.12:8765/mcp" in output and "Bearer shared-token" in output
    assert "팀 코드:" not in output
