import asyncio
import hashlib
import signal
import subprocess
from pathlib import Path

import typer

from snaky.config import Settings, load_settings
from snaky.core.db import make_engine
from snaky.core.doctor import run_doctor
from snaky.eval.questions import load_questions
from snaky.eval.runner import (
    DEFAULT_MCP_COMMAND,
    resolve_snippets,
    run_bot_path,
    run_mcp_path,
    write_report,
)
from snaky.eval.scoring import Report, score
from snaky.serve.discord_app import run_discord
from snaky.serve.mcp_server import serve_mcp

app = typer.Typer(help="snaky — 팀 지식 위키와 Discord 봇")

_METRIC_LABELS = {
    "accuracy": "정답률",
    "citation_accuracy": "근거 정확도",
    "reversed_latest": "뒤집힌 결정",
    "unknown_accuracy": "모름 정확도",
    "fabrication": "지어냄",
    "median_seconds": "응답 시간 중앙값",
}


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip() or "unknown"


def _prompt_sha() -> str:
    path = Path("src/snaky/serve/prompts/answer.j2")
    if not path.exists():
        return "없음"
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _eval_meta(settings: Settings) -> dict[str, str]:
    return {
        "model": settings.llm.model,
        "commit": _git_commit(),
        "prompt_sha": _prompt_sha(),
    }


def _not_implemented(name: str) -> None:
    typer.echo(f"{name}: 아직 구현되지 않음")


@app.command()
def doctor() -> None:
    """설정·DB·LLM 연결 상태를 점검한다."""
    try:
        settings = load_settings()
    except Exception as exc:
        typer.echo(f"설정을 읽지 못했다: {exc}", err=True)
        raise typer.Exit(1) from exc

    checks = asyncio.run(run_doctor(settings))
    name_width = max(len(check.name) for check in checks)
    for check in checks:
        status = "OK  " if check.ok else "FAIL"
        typer.echo(f"{status}  {check.name:<{name_width}}  {check.detail}")
    if not all(check.ok for check in checks):
        raise typer.Exit(1)


@app.command()
def worker() -> None:
    """GitHub·Notion 수집 워커를 실행한다."""
    try:
        settings = load_settings()
    except Exception as exc:
        typer.echo(f"설정을 읽지 못했다: {exc}", err=True)
        raise typer.Exit(1) from exc

    from snaky.wiki.worker import run_worker  # pyright: ignore[reportAttributeAccessIssue]

    async def run() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await run_worker(settings, stop)

    asyncio.run(run())


@app.command()
def mcp() -> None:
    """MCP 서버를 실행한다."""
    try:
        settings = load_settings()
    except Exception as exc:
        typer.echo(f"설정을 읽지 못했다: {exc}", err=True)
        raise typer.Exit(1) from exc

    asyncio.run(serve_mcp(settings))


@app.command()
def discord() -> None:
    """Discord 봇을 실행한다."""
    try:
        settings = load_settings()
    except Exception as exc:
        typer.echo(f"설정을 읽지 못했다: {exc}", err=True)
        raise typer.Exit(1) from exc

    asyncio.run(run_discord(settings))


@app.command()
def eval(
    space: str = typer.Option("demo", help="평가할 space"),
    path: str = typer.Option("mcp", help="mcp | bot | all"),
) -> None:
    """평가 세트를 실행한다."""
    if path not in ("mcp", "bot", "all"):
        typer.echo(f"알 수 없는 경로: {path} (mcp|bot|all 중 하나)", err=True)
        raise typer.Exit(1)
    try:
        settings = load_settings()
    except Exception as exc:
        typer.echo(f"설정을 읽지 못했다: {exc}", err=True)
        raise typer.Exit(1) from exc

    questions = load_questions(Path("eval/questions.yaml"))
    meta = _eval_meta(settings)

    async def run() -> Report:
        engine = make_engine(settings.database_url)
        try:
            async with engine.connect() as conn:
                snippet_ids = await resolve_snippets(conn, space, questions)
                answers = []
                if path in ("mcp", "all"):
                    answers.extend(
                        await run_mcp_path(questions, DEFAULT_MCP_COMMAND, conn=conn)
                    )
                if path in ("bot", "all"):
                    answers.extend(
                        await run_bot_path(settings, questions, space=space)
                    )
        finally:
            await engine.dispose()
        return score(questions, answers, snippet_ids)

    report = asyncio.run(run())
    out_path = write_report(report, meta, Path("eval/results"))
    passed = report.passed()

    typer.echo(f"결과 파일: {out_path}")
    for key, label in _METRIC_LABELS.items():
        status = "통과" if passed[key] else "미달"
        typer.echo(f"{status}  {label}: {getattr(report, key)}")


wiki_app = typer.Typer(help="위키 관련 작업을 수행한다.")
app.add_typer(wiki_app, name="wiki")


@wiki_app.command("rollback")
def wiki_rollback(
    space: str = typer.Argument(..., help="대상 space"),
    sha: str = typer.Argument(..., help="되돌릴 커밋 sha"),
) -> None:
    """위키를 지정한 커밋으로 되돌리고 이후 에피소드를 다시 대기열에 넣는다."""
    try:
        settings = load_settings()
    except Exception as exc:
        typer.echo(f"설정을 읽지 못했다: {exc}", err=True)
        raise typer.Exit(1) from exc

    from snaky.core.llm import LLMClient
    from snaky.search.indexer import Indexer
    from snaky.wiki.repo import WikiRepo
    from snaky.wiki.rollback import RollbackResult, rollback

    async def run() -> RollbackResult:
        engine = make_engine(settings.database_url)
        llm = LLMClient(settings.llm, settings.embeddings)
        try:
            indexer = Indexer(engine, llm)
            repo = WikiRepo(settings.wiki_root / space)
            return await rollback(engine, indexer, repo, space, sha)
        finally:
            await llm.aclose()
            await engine.dispose()

    try:
        result = asyncio.run(run())
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"되돌리기 완료: {result.head} (재대기열 {result.requeued}개)")
