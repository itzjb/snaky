from __future__ import annotations

import json

import httpx
import pytest
import respx
from pydantic import BaseModel

from snaky.config import EmbeddingConfig, EndpointConfig
from snaky.core.llm import FakeLLM, LLMClient, LLMOutputError, _extract_json

pytestmark = pytest.mark.asyncio

CHAT_URL = "https://llm.test/v1/chat/completions"
EMBEDDINGS_URL = "https://llm.test/v1/embeddings"


class Answer(BaseModel):
    a: int


def make_client(dim: int = 8) -> LLMClient:
    return LLMClient(
        llm=EndpointConfig(base_url="https://llm.test/v1", model="chat-model"),
        emb=EmbeddingConfig(base_url="https://llm.test/v1", model="embed-model", dim=dim),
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


def embeddings_response(request: httpx.Request, dim: int) -> httpx.Response:
    body = json.loads(request.content)
    inputs = body["input"]
    return httpx.Response(
        200,
        json={
            "object": "list",
            "model": "embed-model",
            "data": [
                {"object": "embedding", "index": i, "embedding": [0.1] * dim}
                for i, _ in enumerate(inputs)
            ],
        },
    )


@respx.mock
async def test_chat_json_strips_code_fence():
    route = respx.post(CHAT_URL).mock(
        return_value=chat_response('설명\n```json\n{"a": 1}\n```\n끝')
    )

    result = await make_client().chat_json("system", "user", Answer)

    assert result == Answer(a=1)
    assert route.call_count == 1


@respx.mock
async def test_chat_json_retries_once():
    route = respx.post(CHAT_URL).mock(
        side_effect=[
            chat_response("oops"),
            chat_response('{"a": 1}'),
        ]
    )

    result = await make_client().chat_json("system", "user", Answer)

    assert result == Answer(a=1)
    assert route.call_count == 2
    retry_body = json.loads(route.calls[1].request.content)
    assert "파싱" in retry_body["messages"][-1]["content"]


@respx.mock
async def test_chat_json_raises_after_two_failures():
    route = respx.post(CHAT_URL).mock(return_value=chat_response("oops"))

    with pytest.raises(LLMOutputError):
        await make_client().chat_json("system", "user", Answer)

    assert route.call_count == 2


@respx.mock
async def test_embed_checks_dim():
    respx.post(EMBEDDINGS_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "object": "list",
                "model": "embed-model",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.1] * 4}],
            },
        )
    )

    with pytest.raises(LLMOutputError):
        await make_client(dim=8).embed(["hello"])


@respx.mock
async def test_embed_splits_into_batches_of_64():
    route = respx.post(EMBEDDINGS_URL).mock(
        side_effect=lambda request: embeddings_response(request, dim=8)
    )

    vectors = await make_client(dim=8).embed([f"text-{i}" for i in range(65)])

    assert len(vectors) == 65
    assert route.call_count == 2
    batch_sizes = [len(json.loads(call.request.content)["input"]) for call in route.calls]
    assert batch_sizes == [64, 1]


async def test_fake_llm_embeddings_are_deterministic():
    fake = FakeLLM(replies=[], dim=8)

    first = await fake.embed(["같은 텍스트"])
    second = await fake.embed(["같은 텍스트"])
    other = await fake.embed(["다른 텍스트"])

    assert first == second
    assert len(first[0]) == 8
    assert first != other


async def test_fake_llm_uses_callable_reply():
    def reply(system: str, user: str) -> str:
        assert system == "system"
        assert user == "user"
        return '{"a": 2}'

    fake = FakeLLM(replies=reply)

    assert await fake.chat_json("system", "user", Answer) == Answer(a=2)


def stream_response(*parts: str) -> httpx.Response:
    chunks = [
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": part}, "finish_reason": None}],
        }
        for part in parts
    ]
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body)


class _Note(BaseModel):
    content: str


def _client() -> LLMClient:
    return LLMClient(
        EndpointConfig(base_url="https://effort.test/v1", model="m"),
        EmbeddingConfig(base_url="https://effort.test/v1", model="e", dim=2),
    )


@respx.mock
async def test_effort_streams_and_falls_back_when_unsupported() -> None:
    route = respx.post("https://effort.test/v1/chat/completions").mock(
        side_effect=[
            httpx.Response(400, json={"error": {"message": "unknown: reasoning_effort"}}),
            stream_response('{"content": ', '"a"}'),
            stream_response('{"content": "b"}'),
        ]
    )
    client = _client()

    first = await client.chat_json("s", "u", _Note, effort="none")
    second = await client.chat_json("s", "u", _Note, effort="none")
    await client.aclose()

    assert (first.content, second.content) == ("a", "b")
    sent = [json.loads(call.request.content) for call in route.calls]
    assert [body.get("reasoning_effort") for body in sent] == ["none", None, None]
    assert all(body["stream"] for body in sent)


@pytest.mark.parametrize(
    "text",
    [
        '{"content": "예시\\n```json\\n{\\"a\\": 1}\\n```\\n끝"}',
        '```json\n{"content": "예시\\n```json\\n{\\"a\\": 1}\\n```\\n끝"}\n```\n{참고}',
        '{"content": "예시\n```json\n{\\"a\\": 1}\n```\n끝"}',
    ],
)
async def test_extract_json_keeps_code_blocks_inside_content(text: str) -> None:
    content = json.loads(_extract_json(text))["content"]
    assert content == '예시\n```json\n{"a": 1}\n```\n끝'


@respx.mock
async def test_embed_rejects_nan() -> None:
    body = (
        '{"object":"list","model":"m","data":'
        '[{"object":"embedding","index":0,"embedding":[NaN,0.1]}]}'
    )
    respx.post(EMBEDDINGS_URL).mock(
        return_value=httpx.Response(
            200, text=body, headers={"content-type": "application/json"}
        )
    )
    with pytest.raises(LLMOutputError, match="NaN"):
        await make_client(dim=2).embed(["x"])


@respx.mock
@pytest.mark.parametrize(("system", "roles"), [("", ["user"]), ("규칙", ["system", "user"])])
async def test_empty_system_message_is_not_sent(system: str, roles: list[str]) -> None:
    route = respx.post(CHAT_URL).mock(return_value=chat_response('{"a": 1}'))

    await make_client().chat_json(system, "질문", Answer)

    sent = json.loads(route.calls[0].request.content)["messages"]
    assert [message["role"] for message in sent] == roles
