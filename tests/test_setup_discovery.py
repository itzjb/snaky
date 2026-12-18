from __future__ import annotations

import httpx
import pytest
import respx

from snaky.setup_discovery import (
    DiscordChannel,
    DiscordGuild,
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

MODELS_URL = "https://llm.test/v1/models"
EMBEDDINGS_URL = "https://llm.test/v1/embeddings"
GUILDS_URL = "https://discord.com/api/v10/users/@me/guilds"
CHANNELS_URL = "https://discord.com/api/v10/guilds/1/channels"


@respx.mock
def test_discover_models_returns_ids_with_bearer_header():
    route = respx.get(MODELS_URL).mock(
        return_value=httpx.Response(200, json={"data": [{"id": "qwen"}, {"id": "bge-m3"}]})
    )

    assert discover_models("https://llm.test/v1/", "sk-x") == ["qwen", "bge-m3"]
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-x"


@respx.mock
def test_discover_models_omits_auth_header_without_key():
    route = respx.get(MODELS_URL).mock(
        return_value=httpx.Response(200, json={"data": [{"id": "qwen"}]})
    )

    assert discover_models("https://llm.test/v1", "none") == ["qwen"]
    assert "authorization" not in route.calls[0].request.headers


@respx.mock
def test_discover_models_raises_discovery_error_on_http_error():
    respx.get(MODELS_URL).mock(return_value=httpx.Response(500))

    with pytest.raises(DiscoveryError):
        discover_models("https://llm.test/v1", "")


@respx.mock
def test_probe_embedding_dim_returns_vector_length():
    route = respx.post(EMBEDDINGS_URL).mock(
        return_value=httpx.Response(
            200, json={"data": [{"embedding": [0.1, 0.2, 0.3, 0.4]}]}
        )
    )

    assert probe_embedding_dim("https://llm.test/v1/", "bge-m3", "sk-x") == 4
    request = route.calls[0].request
    assert request.headers["authorization"] == "Bearer sk-x"
    assert request.content == b'{"model":"bge-m3","input":["snaky"]}'


@respx.mock
def test_probe_embedding_dim_returns_none_on_error():
    respx.post(EMBEDDINGS_URL).mock(return_value=httpx.Response(500))

    assert probe_embedding_dim("https://llm.test/v1", "bge-m3", "") is None


@respx.mock
def test_probe_embedding_dim_returns_none_on_malformed_response():
    respx.post(EMBEDDINGS_URL).mock(return_value=httpx.Response(200, json={"data": []}))

    assert probe_embedding_dim("https://llm.test/v1", "bge-m3", "") is None


@respx.mock
def test_discover_discord_guilds_returns_guilds():
    route = respx.get(GUILDS_URL).mock(
        return_value=httpx.Response(200, json=[{"id": "10", "name": "snaky"}])
    )

    assert discover_discord_guilds("tok") == [DiscordGuild(id=10, name="snaky")]
    assert route.calls[0].request.headers["authorization"] == "Bot tok"


@respx.mock
def test_discover_discord_guilds_raises_discovery_error_on_http_error():
    respx.get(GUILDS_URL).mock(return_value=httpx.Response(401))

    with pytest.raises(DiscoveryError):
        discover_discord_guilds("bad")


@respx.mock
def test_discover_discord_channels_filters_text_and_announcement():
    respx.get(CHANNELS_URL).mock(
        return_value=httpx.Response(
            200,
            json=[
                {"id": "1", "name": "general", "type": 0},
                {"id": "2", "name": "voice", "type": 2},
                {"id": "3", "name": "news", "type": 5},
            ],
        )
    )

    assert discover_discord_channels("tok", 1) == [
        DiscordChannel(id=1, name="general"),
        DiscordChannel(id=3, name="news"),
    ]


@respx.mock
def test_discover_discord_channels_raises_discovery_error_on_http_error():
    respx.get(CHANNELS_URL).mock(return_value=httpx.Response(404))

    with pytest.raises(DiscoveryError):
        discover_discord_channels("tok", 1)


@respx.mock
def test_discovery_error_keeps_status_for_hint():
    respx.get(MODELS_URL).mock(return_value=httpx.Response(401))

    with pytest.raises(DiscoveryError) as caught:
        discover_models("https://llm.test/v1", "bad")

    assert caught.value.status == 401
    assert "거부" in caught.value.hint


@respx.mock
def test_discover_local_servers_returns_only_responding_ones():
    respx.get("http://localhost:11434/v1/models").mock(
        return_value=httpx.Response(200, json={"data": []})
    )
    respx.get("http://localhost:1234/v1/models").mock(side_effect=httpx.ConnectError("x"))
    respx.get("http://localhost:8000/v1/models").mock(
        return_value=httpx.Response(200, text="<html>")
    )

    assert [server.name for server in discover_local_servers()] == ["Ollama"]


@respx.mock
@pytest.mark.parametrize(
    ("flags", "enabled"), [(0, False), (1 << 18, True), (1 << 19, True), (1 << 12, False)]
)
def test_discover_discord_app_reads_message_content_intent(flags: int, enabled: bool):
    respx.get("https://discord.com/api/v10/applications/@me").mock(
        return_value=httpx.Response(200, json={"id": "42", "flags": flags})
    )

    app = discover_discord_app("token")

    assert app.message_content is enabled
    assert "client_id=42" in app.invite_url
    assert "permissions=68608" in app.invite_url


@respx.mock
def test_discover_github_repos_returns_full_names():
    route = respx.get(url__startswith="https://api.github.com/user/repos").mock(
        return_value=httpx.Response(200, json=[{"full_name": "a/b"}, {"full_name": "c/d"}])
    )

    assert discover_github_repos("gh") == ["a/b", "c/d"]
    assert route.calls[0].request.headers["authorization"] == "Bearer gh"


@respx.mock
def test_discover_notion_targets_hides_nested_pages_but_keeps_databases():
    def page(page_id: str, title: str, parent: dict[str, str]) -> dict[str, object]:
        return {
            "object": "page",
            "id": page_id,
            "parent": parent,
            "properties": {"이름": {"type": "title", "title": [{"plain_text": title}]}},
        }

    respx.post("https://api.notion.com/v1/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "results": [
                    page("root", "위키", {"type": "workspace"}),
                    page("child", "하위", {"page_id": "root"}),
                    {
                        "object": "database",
                        "id": "db",
                        "parent": {"page_id": "root"},
                        "title": [{"plain_text": "회의록"}],
                    },
                    page("row", "12월 회의", {"database_id": "db"}),
                ]
            },
        )
    )

    targets = discover_notion_targets("ntn")

    assert [(t.id, t.title, t.is_database) for t in targets] == [
        ("root", "위키", False),
        ("db", "회의록", True),
    ]


@respx.mock
def test_anthropic_model_list_uses_its_own_headers():
    route = respx.get("https://api.anthropic.com/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"type": "model", "id": "claude-x"}]})
    )

    assert discover_models("https://api.anthropic.com/v1", "sk-ant-x") == ["claude-x"]
    request = route.calls[0].request
    assert request.headers["x-api-key"] == "sk-ant-x"
    assert request.headers["anthropic-version"]
    assert "authorization" not in request.headers


@respx.mock
def test_key_goes_to_anthropic_header_only_for_its_real_host():
    route = respx.get("https://api.anthropic.com.evil.test/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "m"}]})
    )

    discover_models("https://api.anthropic.com.evil.test/v1", "sk-x")
    assert "x-api-key" not in route.calls[0].request.headers


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"error": {"message": "workspace id\n is required"}}, "workspace id is required"),
        ({"error": "model not loaded"}, "model not loaded"),
        ({"message": "Invalid Form Body"}, "Invalid Form Body"),
        ({"error": {"message": "bad key sk-secret"}}, "bad key ***"),
        ({"error": None}, ""),
        (["x"], ""),
        ("<html>", ""),
    ],
)
@respx.mock
def test_error_shows_why_the_server_refused(body: object, expected: str):
    reply = (
        httpx.Response(400, text=body)
        if isinstance(body, str)
        else httpx.Response(400, json=body)
    )
    respx.get(MODELS_URL).mock(return_value=reply)

    with pytest.raises(DiscoveryError) as caught:
        discover_models("https://llm.test/v1", "sk-secret")

    assert caught.value.reason == expected
    assert "HTTP 400" in caught.value.hint and expected in caught.value.hint
    assert "sk-secret" not in caught.value.hint
