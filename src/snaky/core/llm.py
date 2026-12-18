from __future__ import annotations

import hashlib
import json
import math
import random
from collections.abc import Callable
from typing import Literal, Protocol, TypeVar

from openai import AsyncOpenAI, BadRequestError, OpenAIError
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, ValidationError

from snaky.config import EmbeddingConfig, EndpointConfig
from snaky.i18n import tr, tw

T = TypeVar("T", bound=BaseModel)

# 답을 쓰기 전에 생각하는 양. 주면 응답을 스트리밍으로 받는다.
Effort = Literal["none", "low"]

EMBED_BATCH_SIZE = 64


def _retry_message(error: Exception, schema: str) -> str:
    return tw(
        f"이전 응답을 JSON으로 파싱하지 못했다: {error}\n"
        f"{schema} 스키마에 맞는 JSON 객체만 출력하라. 코드펜스나 설명을 붙이지 마라.",
        f"Your previous reply could not be parsed as JSON: {error}\n"
        f"Reply with one JSON object that matches the {schema} schema. "
        "Do not add a code fence or an explanation.",
    )


class LLMOutputError(Exception):
    """LLM 응답을 해석할 수 없을 때 난다."""


# 임베딩 서버가 낼 수 있는 오류. 저장과 낱말 검색은 이 오류와 무관하게 이어 간다
EMBED_ERRORS = (OpenAIError, LLMOutputError)


class LLM(Protocol):
    async def chat_json(
        self, system: str, user: str, schema: type[T], effort: Effort | None = None
    ) -> T: ...

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def _extract_json(text: str) -> str:
    """응답에서 첫 JSON 객체를 꺼낸다. 앞뒤 설명과 코드펜스는 무시한다.

    위키 본문에는 ``` 블록이나 이스케이프하지 않은 줄바꿈이 섞여 오므로, 펜스를
    찾아 자르지 않고 `{`부터 객체가 끝나는 곳까지 실제로 해석한다.
    """
    start = text.find("{")
    if start == -1:
        raise ValueError(tw("응답에서 JSON 객체를 찾지 못했다", "no JSON object in the reply"))
    value, _ = json.JSONDecoder(strict=False).raw_decode(text, start)
    return json.dumps(value, ensure_ascii=False)


class LLMClient(LLM):
    """OpenAI 호환 `/v1` 엔드포인트용 클라이언트."""

    def __init__(self, llm: EndpointConfig, emb: EmbeddingConfig) -> None:
        self._llm = llm
        self._emb = emb
        self._effort_supported = True
        self._chat_client = AsyncOpenAI(
            base_url=llm.base_url, api_key=llm.api_key, max_retries=0
        )
        self._embed_client = AsyncOpenAI(
            base_url=emb.base_url, api_key=emb.api_key, max_retries=0
        )

    async def _complete(
        self, messages: list[ChatCompletionMessageParam], effort: Effort | None
    ) -> str:
        if effort is None:
            response = await self._chat_client.chat.completions.create(
                model=self._llm.model, messages=messages
            )
            return response.choices[0].message.content or ""

        # 몇 분 걸리는 응답을 통째로 기다리면 중간 서버가 연결을 끊으므로 조각으로 받는다
        options = {"reasoning_effort": effort} if self._effort_supported else {}
        try:
            stream = await self._chat_client.chat.completions.create(
                model=self._llm.model, messages=messages, stream=True, extra_body=options
            )
        except BadRequestError:
            if not options:
                raise
            # 생각하는 양을 조절하지 못하는 서버다. 이후에는 묻지 않고 기본값을 쓴다
            self._effort_supported = False
            return await self._complete(messages, effort)
        parts = [
            chunk.choices[0].delta.content or "" async for chunk in stream if chunk.choices
        ]
        return "".join(parts)

    async def chat_json(
        self, system: str, user: str, schema: type[T], effort: Effort | None = None
    ) -> T:
        messages: list[ChatCompletionMessageParam] = [{"role": "user", "content": user}]
        if system.strip():
            # 빈 글을 거절하는 서버가 있다
            messages.insert(0, {"role": "system", "content": system})
        last_error: Exception | None = None
        for _ in range(2):
            content = await self._complete(messages, effort)
            try:
                return schema.model_validate_json(_extract_json(content))
            except (ValueError, ValidationError) as exc:
                last_error = exc
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": _retry_message(exc, schema.__name__),
                    }
                )
        raise LLMOutputError(
            tr(
                f"두 번 모두 JSON으로 파싱하지 못했다: {last_error}",
                f"Could not parse the reply as JSON twice: {last_error}",
            )
        )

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
                    tr(
                        f"임베딩 개수가 요청과 다르다: {len(ordered)} != {len(batch)}",
                        f"Wrong number of embeddings: {len(ordered)} != {len(batch)}",
                    )
                )
            for item in ordered:
                vector = list(item.embedding)
                if len(vector) != self._emb.dim:
                    raise LLMOutputError(
                        tr(
                            f"임베딩 차원이 설정과 다르다: {len(vector)} != {self._emb.dim}",
                            f"Embedding dimension differs from the settings: {len(vector)} != {self._emb.dim}",
                        )
                    )
                if not all(map(math.isfinite, vector)):
                    raise LLMOutputError(
                        tr(
                            "임베딩에 숫자가 아닌 값(NaN)이 있다",
                            "An embedding contains a value that is not a number (NaN)",
                        )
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

    async def chat_json(
        self, system: str, user: str, schema: type[T], effort: Effort | None = None
    ) -> T:
        self.calls.append((system, user))
        if callable(self._replies):
            raw = self._replies(system, user)
        else:
            if not self._replies:
                raise LLMOutputError(tr("FakeLLM에 응답이 없다", "FakeLLM has no replies"))
            raw = self._replies[min(self._index, len(self._replies) - 1)]
            self._index += 1
        try:
            return schema.model_validate_json(_extract_json(raw))
        except (ValueError, ValidationError) as exc:
            raise LLMOutputError(
                tr(
                    f"FakeLLM 응답을 파싱하지 못했다: {exc}",
                    f"Could not parse the FakeLLM reply: {exc}",
                )
            ) from exc

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    def _vector(self, text: str) -> list[float]:
        digest = hashlib.sha256(text.encode("utf-8")).digest()
        rng = random.Random(int.from_bytes(digest[:8], "big"))
        return [rng.uniform(-1.0, 1.0) for _ in range(self.dim)]


__all__: list[str] = [
    "EMBED_ERRORS",
    "LLM",
    "FakeLLM",
    "LLMClient",
    "LLMOutputError",
]
