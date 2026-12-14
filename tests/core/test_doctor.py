from __future__ import annotations

import json

import httpx
import pytest
import respx

from snaky.config import EmbeddingConfig, EndpointConfig, McpConfig, Settings
from snaky.core import doctor as doctor_module
from snaky.core.doctor import Check, run_doctor

pytestmark = pytest.mark.asyncio

CHAT_URL = "https://llm.test/v1/chat/completions"
EMBEDDINGS_URL = "https://llm.test/v1/embeddings"


def make_settings(tmp_path) -> Settings:
    return Settings(
        llm=EndpointConfig(base_url="https://llm.test/v1", model="chat-model"),
        embeddings=EmbeddingConfig(
            base_url="https://llm.test/v1", model="embed-model", dim=8
        ),
        database_url="postgresql://snaky:snaky@localhost:5432/snaky",
        wiki_root=tmp_path / "wiki",
        spaces={},
        mcp=McpConfig(space="demo"),
    )


def chat_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": "chat-model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
        },
    )


def embeddings_response(request: httpx.Request) -> httpx.Response:
    inputs = json.loads(request.content)["input"]
    return httpx.Response(
        200,
        json={
            "object": "list",
            "model": "embed-model",
            "data": [
                {"object": "embedding", "index": i, "embedding": [0.1] * 8}
                for i, _ in enumerate(inputs)
            ],
        },
    )


@respx.mock
async def test_doctor_reports_failed_endpoint(tmp_path, monkeypatch):
    async def fake_check_db(settings: Settings) -> Check:
        return Check(name="DB", ok=True, detail="가짜 DB")

    monkeypatch.setattr(doctor_module, "_check_db", fake_check_db)
    respx.post(CHAT_URL).mock(return_value=httpx.Response(500, json={"error": "boom"}))
    respx.post(EMBEDDINGS_URL).mock(side_effect=embeddings_response)

    checks = await run_doctor(make_settings(tmp_path))

    assert [check.name for check in checks] == ["DB", "chat", "embeddings", "wiki_root"]
    by_name = {check.name: check for check in checks}
    assert by_name["chat"].ok is False
    assert by_name["DB"].ok is True
    assert by_name["embeddings"].ok is True
    assert by_name["wiki_root"].ok is True
    assert (tmp_path / "wiki").is_dir()
