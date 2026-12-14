import asyncio
import signal

import typer

from snaky.config import load_settings
from snaky.core.doctor import run_doctor
from snaky.serve.mcp_server import serve_mcp

app = typer.Typer(help="snaky — 팀 지식 위키와 Discord 봇")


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
    _not_implemented("discord")


@app.command()
def eval() -> None:
    """평가 세트를 실행한다."""
    _not_implemented("eval")


@app.command()
def wiki() -> None:
    """위키 관련 작업을 수행한다."""
    _not_implemented("wiki")
