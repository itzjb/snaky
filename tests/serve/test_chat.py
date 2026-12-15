from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM
from snaky.core.types import Kind, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.serve.answer import AnswerResult
from snaky.serve.chat import ChatReply, ChatSession, chat_loop
from snaky.wiki.repo import WikiRepo

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
MESSAGE = SourceItemIn(
    space="demo",
    source="discord",
    kind=Kind.MESSAGE,
    external_id="m1",
    url="https://discord.com/channels/1/2/m1",
    author="alice",
    created_at=BASE,
    updated_at=BASE,
    title=None,
    content="DB는 Postgres로 쓴다",
    metadata={"channel_name": "backend"},
)


def reader(*lines: str) -> Callable[[], Any]:
    queue = list(lines)

    async def read() -> str:
        if not queue:
            raise EOFError
        return queue.pop(0)

    return read


async def make_session(
    db: Any, tmp_path: Path, replies: Callable[[str, str], str]
) -> tuple[ChatSession, FakeLLM]:
    llm = FakeLLM(replies=replies, dim=DIM)
    session = ChatSession(
        db.engine, llm, Searcher(db.engine, llm), WikiRepo(tmp_path / "demo"), "demo"
    )
    return session, llm


async def test_follow_up_is_rewritten_before_search(
    db: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    item, _ = await upsert_item(db, MESSAGE)
    await db.commit()

    def replies(system: str, user: str) -> str:
        if "풀어 쓴다" in system:
            assert "메인 DB는?" in user and "Postgres예요" in user
            return json.dumps({"question": "메인 DB를 Postgres로 정한 이유"})
        answer = "락 때문이에요" if "정한 이유" in user else "Postgres예요"
        return json.dumps({"answer": answer, "citations": [item.id], "confident": True})

    session, llm = await make_session(db, tmp_path, replies)
    await Indexer(db.engine, llm).index_item(item)

    await chat_loop(session, reader("메인 DB는?", "그건 왜?", "/bye", "안 읽음"))

    output = capsys.readouterr().out
    assert output.index("Postgres예요") < output.index("↳ 메인 DB를 Postgres로 정한 이유")
    assert "락 때문이에요" in output
    assert "[1] Discord #backend  12/14  https://discord.com/channels/1/2/m1" in output
    assert output.count("↳") == 1
    assert len(llm.calls) == 3


async def test_unparsable_rewrite_falls_back_to_original(db: Any, tmp_path: Path) -> None:
    def replies(system: str, user: str) -> str:
        if "풀어 쓴다" in system:
            return "JSON 아님"
        return json.dumps({"answer": "", "citations": [], "confident": False})

    session, _ = await make_session(db, tmp_path, replies)

    await session.ask("첫 질문")
    reply = await session.ask("그건 왜?")

    assert reply.asked == "그건 왜?"
    assert reply.result.known is False


async def test_history_is_limited(db: Any, tmp_path: Path) -> None:
    session, _ = await make_session(
        db,
        tmp_path,
        lambda system, user: json.dumps(
            {"question": "q", "answer": "", "citations": [], "confident": False}
        ),
    )
    for number in range(8):
        await session.ask(f"질문 {number}")
    assert len(session.turns) == 5


class _StubSession(ChatSession):
    def __init__(self, answer: Callable[[str], Any]) -> None:
        self._answer = answer

    async def ask(self, question: str) -> ChatReply:
        return await self._answer(question)


async def test_error_and_ctrl_c_do_not_end_chat(capsys: pytest.CaptureFixture[str]) -> None:
    async def answer(question: str) -> ChatReply:
        if question == "오류":
            raise RuntimeError("HTTP 500")
        if question == "오래":
            asyncio.get_running_loop().call_later(
                0.05, os.kill, os.getpid(), signal.SIGINT
            )
            await asyncio.sleep(30)
        result = AnswerResult(known=True, text="답", citations=[], nearest=[], timings={})
        return ChatReply(asked=question, result=result)

    await asyncio.wait_for(
        chat_loop(_StubSession(answer), reader("오류", "오래", "", "정상")), timeout=5
    )

    output = capsys.readouterr().out
    assert "답하지 못했습니다: HTTP 500" in output
    assert "취소했습니다." in output
    assert output.rstrip().endswith("답")
