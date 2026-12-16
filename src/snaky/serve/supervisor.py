"""worker·MCP·Discord 서비스를 함께 실행하고 종료를 관리한다."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import socket

from snaky.config import Settings
from snaky.i18n import tr
from snaky.progress import pinned, status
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
                tr(
                    f"MCP 포트를 사용할 수 없다: {host}:{port} ({exc.strerror or exc})",
                    f"The MCP port is not available: {host}:{port} ({exc.strerror or exc})",
                )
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
            logger.error(
                tr(
                    "종료하는 중에 오류가 났습니다",
                    "Something went wrong while stopping",
                ),
                exc_info=exc,
            )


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
                        tr(
                            "Discord 봇이 오류로 멈췄습니다. 나머지는 계속 실행합니다",
                            "The Discord bot stopped with an error. Everything else keeps running",
                        ),
                        exc_info=exc,
                    )
                    status.rest("Discord", tr("멈춤", "stopped"), ok=False)
                    continue
                logger.error(
                    tr(
                        "%s 서비스가 오류로 멈췄습니다",
                        "The %s service stopped with an error",
                    ),
                    label,
                    exc_info=exc,
                )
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


def _panel_names(settings: Settings) -> list[str]:
    spaces = settings.spaces.values()
    names = [tr("위키", "Wiki")]
    if any(config.github is not None for config in spaces):
        names.append("GitHub")
    if any(config.notion is not None for config in spaces):
        names.append("Notion")
    if _discord_configured(settings):
        names.append("Discord")
    return names


async def serve_all(settings: Settings) -> None:
    """SIGINT·SIGTERM을 받을 때까지 모든 서비스를 실행한다."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop() -> None:
        stop.set()
        status.rename(tr("종료하는 중", "Stopping"))

    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, request_stop)
        except (NotImplementedError, RuntimeError):
            continue
        installed.append(sig)
    try:
        async with pinned(_panel_names(settings)):
            await run_services(settings, stop)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


__all__: list[str] = ["ensure_mcp_port_available", "run_services", "serve_all"]
