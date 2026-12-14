from __future__ import annotations

import hashlib
import random
import re
from collections.abc import Callable
from typing import Protocol, TypeVar

from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, ValidationError

from snaky.config import EmbeddingConfig, EndpointConfig

T = TypeVar("T", bound=BaseModel)

EMBED_BATCH_SIZE = 64
RETRY_MESSAGE = (
    "이전 응답을 JSON으로 파싱하지 못했다: {error}\n"
    "{schema} 스키마에 맞는 JSON 객체만 출력하라. 코드펜스나 설명을 붙이지 마라."
)


class LLMOutputError(Exception):
    """LLM 응답을 해석할 수 없을 때 난다."""


class LLM(Protocol):
    async def chat_json(self, system: str, user: str, schema: type[T]) -> T: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def _extract_json(text: str) -> str:
    """응답에서 JSON 객체 부분만 꺼낸다.

    코드펜스가 있으면 그 안쪽을, 없으면 첫 `{`부터 마지막 `}`까지 쓴다.
    """
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end < start:
        raise ValueError("응답에서 JSON 객체를 찾지 못했다")
    return candidate[start : end + 1]


class LLMClient(LLM):
    """OpenAI 호환 `/v1` 엔드포인트용 클라이언트."""

    def __init__(self, llm: EndpointConfig, emb: EmbeddingConfig) -> None:
        self._llm = llm
        self._emb = emb
        self._chat_client = AsyncOpenAI(
            base_url=llm.base_url, api_key=llm.api_key, max_retries=0
        )
        self._embed_client = AsyncOpenAI(
            base_url=emb.base_url, api_key=emb.api_key, max_retries=0
        )

    async def chat_json(self, system: str, user: str, schema: type[T]) -> T:
        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        last_error: Exception | None = None
        for _ in range(2):
            response = await self._chat_client.chat.completions.create(
                model=self._llm.model, messages=messages
            )
            content = response.choices[0].message.content or ""
            try:
                return schema.model_validate_json(_extract_json(content))
            except (ValueError, ValidationError) as exc:
                last_error = exc
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": RETRY_MESSAGE.format(
                            error=exc, schema=schema.__name__
                        ),
                    }
                )
        raise LLMOutputError(f"두 번 모두 JSON으로 파싱하지 못했다: {last_error}")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), EMBED_BATCH_SIZE):
            batch = texts[start : start + EMBED_BATCH_SIZE]
            response = await self._embed_client.embeddings.create(
                model=self._emb.model, input=batch
            )
            ordered = sorted(response.data, key=lambda item: item.index)
            if len(ordered) != len(batch):
                raise LLMOutputError(
                    f"임베딩 개수가 요청과 다르다: {len(ordered)} != {len(batch)}"
                )
            for item in ordered:
                vector = list(item.embedding)
                if len(vector) != self._emb.dim:
                    raise LLMOutputError(
                        f"임베딩 차원이 설정과 다르다: {len(vector)} != {self._emb.dim}"
                    )
                vectors.append(vector)
        return vectors

    async def aclose(self) -> None:
        await self._chat_client.close()
        await self._embed_client.close()


class FakeLLM(LLM):
    """테스트용 LLM 대역. 네트워크를 타지 않는다."""

    def __init__(
        self,
        replies: list[str] | Callable[[str, str], str],
        dim: int = 8,
    ) -> None:
        self._replies = replies
        self.dim = dim
        self._index = 0
        self.calls: list[tuple[str, str]] = []

    async def chat_json(self, system: str, user: str, schema: type[T]) -> T:
        self.calls.append((system, user))
        if callable(self._replies):
            raw = self._replies(system, user)
        else:
            if not self._replies:
                raise LLMOutputError("FakeLLM에 응답이 없다")
            raw = self._replies[min(self._index, len(self._replies) - 1)]
            self._index += 1
        try:
            return schema.model_validate_json(_extract_json(raw))
        except (ValueError, ValidationError) as exc:
            raise LLMOutputError(f"FakeLLM 응답을 파싱하지 못했다: {exc}") from exc

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        rng = random.Random(int.from_bytes(digest[:8], "big"))
        return [rng.uniform(-1.0, 1.0) for _ in range(self.dim)]


__all__: list[str] = [
    "LLM",
    "FakeLLM",
    "LLMClient",
    "LLMOutputError",
]
