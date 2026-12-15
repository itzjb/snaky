from __future__ import annotations

import httpx
import pytest
import respx

from snaky.setup_discovery import (
    DiscordChannel,
    DiscordGuild,
    DiscoveryError,
    discover_discord_channels,
    discover_discord_guilds,
    discover_models,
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
