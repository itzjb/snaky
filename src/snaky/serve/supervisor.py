"""worker·MCP·Discord 서비스를 함께 실행하고 종료를 관리한다."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket

from snaky.config import Settings
from snaky.progress import status
from snaky.serve.discord_app import run_discord
from snaky.serve.mcp_server import serve_mcp
from snaky.wiki.worker import run_worker

logger = logging.getLogger(__name__)

_SHUTDOWN_TIMEOUT_SECONDS = 5.0


def ensure_mcp_port_available(host: str, port: int) -> None:
    """MCP 서버가 바인드할 TCP 포트를 사용할 수 있는지 확인한다."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"MCP 포트를 사용할 수 없다: {host}:{port} ({exc.strerror or exc})"
            ) from exc


def _discord_configured(settings: Settings) -> bool:
    """Discord 토큰과 discord space 설정이 모두 있는지 확인한다."""
    if not settings.discord_token:
        return False
    return any(config.discord is not None for config in settings.spaces.values())


async def _finish_tasks(
    tasks: set[asyncio.Task[None]],
    handled: set[asyncio.Task[None]],
) -> None:
    """남은 태스크가 끝나기를 기다리고, 시간 초과면 취소한 뒤 예외를 로깅한다."""
    if not tasks:
        return
    _done, pending = await asyncio.wait(tasks, timeout=_SHUTDOWN_TIMEOUT_SECONDS)
    for task in pending:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    for task in tasks:
        if task in handled or task.cancelled():
            continue
        exc = task.exception()
        if exc is not None:
            logger.error("서비스 종료 중 오류: %r", exc, exc_info=exc)


async def run_services(settings: Settings, stop: asyncio.Event) -> None:
    """worker·MCP·(설정 시) Discord를 함께 실행한다.

    Discord 오류는 로그만 남기고 계속 실행한다. worker·MCP 오류는 stop을
    설정하고 나머지 서비스를 정리한 뒤 예외를 다시 올린다.
    """
    tasks: dict[str, asyncio.Task[None]] = {
        "worker": asyncio.create_task(run_worker(settings, stop)),
        "mcp": asyncio.create_task(serve_mcp(settings, stop)),
    }
    if _discord_configured(settings):
        tasks["discord"] = asyncio.create_task(run_discord(settings, stop))

    active: set[asyncio.Task[None]] = set(tasks.values())
    core_tasks: set[asyncio.Task[None]] = {tasks["worker"], tasks["mcp"]}
    handled: set[asyncio.Task[None]] = set()
    failure: BaseException | None = None
    async def wait_stopped() -> None:
        await stop.wait()

    stop_wait = asyncio.create_task(wait_stopped())

    try:
        while not stop.is_set() and active:
            done, _ = await asyncio.wait(
                {stop_wait, *active}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task is stop_wait:
                    continue
                active.discard(task)
                handled.add(task)
                if task.cancelled():
                    continue
                exc = task.exception()
                if exc is None:
                    continue
                label = next(name for name, item in tasks.items() if item is task)
                if task not in core_tasks:
                    logger.error(
                        "Discord 봇 실행 중 오류, 계속 진행: %r", exc, exc_info=exc
                    )
                    continue
                logger.error("%s 서비스 실행 중 오류: %r", label, exc, exc_info=exc)
                failure = exc
                stop.set()
                break
    finally:
        stop.set()
        if not stop_wait.done():
            stop_wait.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_wait
        await _finish_tasks(active, handled)

    if failure is not None:
        raise failure


async def serve_all(settings: Settings) -> None:
    """SIGINT·SIGTERM을 받을 때까지 모든 서비스를 실행한다."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            continue
        installed.append(sig)
    try:
        await run_services(settings, stop)
    finally:
        status.clear_all()
        for sig in installed:
            loop.remove_signal_handler(sig)


__all__: list[str] = ["ensure_mcp_port_available", "run_services", "serve_all"]
