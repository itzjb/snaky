"""터미널에서 팀 기록에 묻고 답을 받는 채팅.

이어지는 질문은 앞 대화를 보고 홀로 설 수 있는 질문으로 풀어 쓴 뒤, Discord 봇과
같은 검색·인용 검사를 거친다. 대화는 실행 중에만 기억하고 저장하지 않는다.
"""

from __future__ import annotations

import asyncio
import signal
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import typer
from jinja2 import Environment, PackageLoader
from prompt_toolkit import PromptSession
from prompt_toolkit.formatted_text import HTML
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.llm import LLM, LLMClient, LLMOutputError
from snaky.core.tables import items
from snaky.i18n import prompt_name, tr
from snaky.progress import ticking
from snaky.search.searcher import Searcher
from snaky.serve.answer import AnswerResult, answer_question
from snaky.wiki.footnotes import source_label
from snaky.wiki.repo import WikiRepo

MAX_TURNS = 5
# 답이 길어도 풀어 쓰기에는 앞부분이면 충분하다
ANSWER_CONTEXT_CHARS = 600
EXIT_COMMANDS = frozenset({"/bye", "/exit", "/quit"})


def _unknown_text() -> str:
    return tr("기록에서 근거를 찾지 못했어요.", "I found no evidence in your records.")


_USER_MARKER = "<!-- user -->"

Read = Callable[[], Awaitable[str]]


class _Condensed(BaseModel):
    question: str


@dataclass
class Turn:
    question: str
    answer: str


@dataclass
class ChatReply:
    """asked는 실제로 검색에 쓴 질문이다. 풀어 쓰지 않았으면 입력과 같다."""

    asked: str
    result: AnswerResult


class ChatSession:
    def __init__(
        self,
        engine: AsyncEngine,
        llm: LLM,
        searcher: Searcher,
        repo: WikiRepo,
        space: str,
    ) -> None:
        self._engine = engine
        self._llm = llm
        self._searcher = searcher
        self._repo = repo
        self._space = space
        self._template = Environment(
            loader=PackageLoader("snaky.serve", "prompts"), autoescape=False
        ).get_template(prompt_name("condense.j2"))
        self.turns: deque[Turn] = deque(maxlen=MAX_TURNS)

    async def ask(self, question: str) -> ChatReply:
        asked = await self._condense(question) if self.turns else question
        result = await answer_question(
            self._engine, self._llm, self._searcher, self._repo, self._space, asked
        )
        answer = result.text if result.known else _unknown_text()
        self.turns.append(Turn(asked, answer[:ANSWER_CONTEXT_CHARS]))
        return ChatReply(asked=asked, result=result)

    async def _condense(self, question: str) -> str:
        rendered = self._template.render(turns=self.turns, question=question)
        system, _, user = rendered.partition(_USER_MARKER)
        try:
            condensed = await self._llm.chat_json(system.strip(), user.strip(), _Condensed)
        except LLMOutputError:
            # 풀어 쓰지 못해도 적힌 그대로 찾아볼 수는 있다
            return question
        return condensed.question.strip() or question


def format_chat_reply(question: str, reply: ChatReply) -> str:
    lines: list[str] = []
    if reply.asked != question:
        lines.append(typer.style(f"  ↳ {reply.asked}", dim=True))
    result = reply.result
    if result.known:
        lines.append(result.text)
        sources = [
            (source_label(item), f"{item.created_at:%m/%d}", item.url)
            for item in result.citations
        ]
    else:
        lines.append(_unknown_text())
        if result.nearest:
            lines.append(typer.style(tr("  가장 가까운 자료", "  Closest records"), dim=True))
        sources = [
            (hit.title, f"{hit.date:%m/%d}" if hit.date else "", hit.url or "")
            for hit in result.nearest
        ]
    for number, parts in enumerate(sources, start=1):
        text = "  ".join(part for part in parts if part)
        lines.append(typer.style(f"  [{number}] {text}", dim=True))
    return "\n".join(lines)


async def _ask_or_cancel(session: ChatSession, question: str) -> ChatReply | None:
    """답을 기다린다. 그동안 누른 Ctrl+C는 채팅을 끄지 않고 이 질문만 취소한다."""
    task = asyncio.create_task(session.ask(question))
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGINT, task.cancel)
    try:
        async with ticking("snaky", lambda: tr("찾는 중…", "searching…")):
            return await task
    except asyncio.CancelledError:
        if task.cancelled():
            return None
        raise
    finally:
        loop.remove_signal_handler(signal.SIGINT)


async def chat_loop(session: ChatSession, read: Read) -> None:
    while True:
        try:
            question = (await read()).strip()
        except (EOFError, KeyboardInterrupt):
            return
        if not question:
            continue
        if question in EXIT_COMMANDS:
            return
        try:
            reply = await _ask_or_cancel(session, question)
        except Exception as exc:  # noqa: BLE001 — 한 번 실패해도 대화는 이어 간다
            reason = (str(exc).splitlines() or [""])[0][:200] or type(exc).__name__
            typer.echo(tr(f"답하지 못했습니다: {reason}\n", f"Could not answer: {reason}\n"))
            continue
        if reply is None:
            typer.echo(tr("취소했습니다.\n", "Cancelled.\n"))
            continue
        typer.echo(f"{format_chat_reply(question, reply)}\n")


async def run_chat(settings: Settings) -> None:
    space = settings.mcp.space
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    try:
        async with engine.connect() as conn:
            count = (
                await conn.execute(
                    select(func.count()).select_from(items).where(items.c.space == space)
                )
            ).scalar_one()
        typer.echo(
            tr(
                f"{space}의 기록 {count:,}건에서 찾습니다. 끝내려면 /bye",
                f"Searching {space} with {count:,} records. Type /bye to quit",
            )
        )
        if not count:
            typer.echo(
                tr(
                    "아직 모은 기록이 없습니다. 먼저 서버를 켜서 수집하세요.",
                    "No records yet. Start the server first to collect some.",
                )
            )
        typer.echo("")
        prompt: PromptSession[str] = PromptSession()

        async def read() -> str:
            return await prompt.prompt_async(HTML("<ansigreen><b>> </b></ansigreen>"))

        session = ChatSession(
            engine, llm, Searcher(engine, llm), WikiRepo(settings.wiki_root / space), space
        )
        await chat_loop(session, read)
    finally:
        await llm.aclose()
        await engine.dispose()


__all__: list[str] = ["ChatReply", "ChatSession", "chat_loop", "format_chat_reply", "run_chat"]
