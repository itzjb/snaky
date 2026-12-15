from __future__ import annotations

import asyncio
import re
from datetime import datetime
from pathlib import Path
from time import perf_counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.llm import LLMClient
from snaky.core.tables import items
from snaky.eval.questions import Question
from snaky.eval.scoring import AnswerRecord, Report, is_unknown_text
from snaky.search.searcher import Searcher
from snaky.serve.answer import answer_question, format_reply
from snaky.wiki.repo import WikiRepo

DEFAULT_MCP_COMMAND = ["claude", "-p", "--output-format", "text"]

_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")
_URL_TRAILING = ".,;:!?)]}'\">。、"

_METRICS = (
    ("정답률", "accuracy", "0.85 이상"),
    ("근거 정확도", "citation_accuracy", "0.90 이상"),
    ("뒤집힌 결정", "reversed_latest", "0.95 이상"),
    ("모름 정확도", "unknown_accuracy", "0.90 이상"),
    ("지어냄", "fabrication", "0.05 이하"),
    ("응답 시간 중앙값", "median_seconds", "15초 이내"),
)


def _like_escape(text: str) -> str:
    """LIKE 패턴에서 `%`, `_`, `\\`를 리터럴로 취급하게 이스케이프한다."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def resolve_snippets(
    conn: AsyncConnection, space: str, questions: list[Question]
) -> dict[str, set[int]]:
    """시험지의 예상 문구마다 원본 content에서 찾은 항목 id 집합을 만든다."""
    snippets = list(
        dict.fromkeys(
            snippet for question in questions for snippet in question.expected_snippets
        )
    )
    resolved: dict[str, set[int]] = {}
    for snippet in snippets:
        result = await conn.execute(
            select(items.c.id).where(
                items.c.space == space,
                items.c.content.ilike(f"%{_like_escape(snippet)}%", escape="\\"),
            )
        )
        resolved[snippet] = set(result.scalars())
    return resolved


async def url_to_item_ids(
    conn: AsyncConnection, urls: list[str]
) -> dict[str, list[int]]:
    """URL에 정확히 일치하는 원본 항목 id를 모은다. 없는 URL은 키를 만들지 않는다."""
    if not urls:
        return {}
    result = await conn.execute(
        select(items.c.url, items.c.id).where(items.c.url.in_(list(dict.fromkeys(urls))))
    )
    mapping: dict[str, list[int]] = {}
    for url, item_id in result:
        mapping.setdefault(url, []).append(item_id)
    for ids in mapping.values():
        ids.sort()
    return mapping


def _extract_urls(text: str) -> list[str]:
    found = (match.group(0).rstrip(_URL_TRAILING) for match in _URL_PATTERN.finditer(text))
    return [url for url in dict.fromkeys(found) if url]


async def run_mcp_path(
    questions: list[Question],
    command: list[str],
    conn: AsyncConnection | None = None,
) -> list[AnswerRecord]:
    """MCP 경로: 질문마다 명령을 실행하고 답의 인용 URL을 원본 id로 바꾼다."""
    records: list[AnswerRecord] = []
    for question in questions:
        started = perf_counter()
        process = await asyncio.create_subprocess_exec(
            *command,
            question.question,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        seconds = perf_counter() - started
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"MCP 명령이 실패했다 (종료 코드 {process.returncode}): {detail}"
            )

        text = stdout.decode("utf-8", errors="replace").strip()
        cited_ids: list[int] = []
        if conn is not None:
            mapping = await url_to_item_ids(conn, _extract_urls(text))
            cited_ids = sorted({item_id for ids in mapping.values() for item_id in ids})
        records.append(
            AnswerRecord(
                question_id=question.id,
                path="mcp",
                text=text,
                cited_ids=cited_ids,
                confident=not is_unknown_text(text),
                seconds=seconds,
            )
        )
    return records


async def run_bot_path(
    settings: Settings, questions: list[Question], space: str | None = None
) -> list[AnswerRecord]:
    """봇 경로: 질문마다 답변 생성 함수를 직접 호출하고 답을 기록한다."""
    target_space = space if space is not None else settings.mcp.space
    engine = make_engine(settings.database_url)
    llm = LLMClient(settings.llm, settings.embeddings)
    searcher = Searcher(engine, llm)
    repo = WikiRepo(settings.wiki_root / target_space)
    records: list[AnswerRecord] = []
    try:
        for question in questions:
            started = perf_counter()
            result = await answer_question(
                engine, llm, searcher, repo, target_space, question.question
            )
            seconds = perf_counter() - started
            records.append(
                AnswerRecord(
                    question_id=question.id,
                    path="bot",
                    text=format_reply(result),
                    cited_ids=[item.id for item in result.citations],
                    confident=result.known,
                    seconds=seconds,
                    timings=result.timings,
                )
            )
    finally:
        await llm.aclose()
        await engine.dispose()
    return records


def _format_value(key: str, value: float | None) -> str:
    if value is None:
        return "측정 없음"
    if key == "median_seconds":
        return f"{value:.2f}초"
    return f"{value:.3f}"


def _format_judgement(ok: bool) -> str:
    return "통과" if ok else "미달"


def _format_optional(ok: bool | None) -> str:
    if ok is None:
        return "해당 없음"
    return _format_judgement(ok)


def write_report(report: Report, meta: dict, out_dir: Path) -> Path:
    """평가 결과를 `YYYY-MM-DD-HHMM.md`로 남기고 그 경로를 돌려준다."""
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{datetime.now().strftime('%Y-%m-%d-%H%M')}.md"
    passed = report.passed()

    lines = [
        "# 평가 결과",
        "",
        f"- 모델: {meta.get('model', '없음')}",
        f"- 커밋: {meta.get('commit', '없음')}",
        f"- 프롬프트 해시: {meta.get('prompt_sha', '없음')}",
        "",
        "## 지표",
        "",
        "| 지표 | 값 | 합격 기준 | 판정 |",
        "|---|---|---|---|",
    ]
    for label, key, threshold in _METRICS:
        value = _format_value(key, getattr(report, key))
        lines.append(
            f"| {label} | {value} | {threshold} | {_format_judgement(passed[key])} |"
        )

    timing_medians = report.timing_medians or {}
    lines += [
        "",
        "## 응답 시간 분해",
        "",
        "| 단계 | 중앙값 |",
        "|---|---|",
    ]
    for key in ("search", "llm", "other"):
        value = _format_value("median_seconds", timing_medians.get(key))
        lines.append(f"| {key} | {value} |")

    lines += [
        "",
        "## 질문별 결과",
        "",
        "| 질문 | 경로 | 정답 | 근거 | 지어냄 |",
        "|---|---|---|---|---|",
    ]
    for result in report.per_question:
        lines.append(
            "| "
            f"{result.question_id} | {result.path} | "
            f"{_format_judgement(result.correct)} | "
            f"{_format_optional(result.citation_ok)} | "
            f"{'예' if result.fabricated else '아니오'} |"
        )
    lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    return path
