"""서버가 도는 동안 터미널 맨 아래에 띄우는 진행 줄.

수집과 위키 정리가 동시에 돌기 때문에 작업마다 자리를 하나씩 갖고, 한 줄에
나란히 놓는다. 로그도 이 객체를 거쳐 찍어야 진행 줄과 겹치지 않는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable

from snaky.banner import text_width

BAR_CELLS = 12
SEPARATOR = "  ·  "


def percent_bar(done: int, total: int) -> str:
    percent = min(100, done * 100 // total) if total > 0 else 0
    filled = percent * BAR_CELLS // 100
    return f"{'█' * filled}{'░' * (BAR_CELLS - filled)} {percent:3d}%  {done:,}/{total:,}"


def fit(text: str, columns: int) -> str:
    """줄이 접히면 지울 수 없으므로 화면 폭에 맞춰 자른다."""
    if text_width(text) <= columns:
        return text
    kept = ""
    for ch in text:
        if text_width(kept + ch) > columns - 1:
            break
        kept += ch
    return f"{kept}…"


def _on_terminal() -> bool:
    return sys.stderr.isatty()


class StatusLine:
    """작업별 진행 상태를 한 줄에 모아 그린다. 터미널이 아니면 그리지 않는다."""

    def __init__(self) -> None:
        self._tasks: dict[str, str] = {}
        self._lock = threading.RLock()
        self._drawn = False

    def update(self, name: str, text: str) -> None:
        with self._lock:
            self._tasks[name] = text
            self._draw()

    def clear(self, name: str) -> None:
        with self._lock:
            if self._tasks.pop(name, None) is not None:
                self._draw()

    def clear_all(self) -> None:
        with self._lock:
            self._tasks.clear()
            self._draw()

    def print_above(self, line: str) -> None:
        """진행 줄을 지우고 한 줄을 남긴 뒤 다시 그린다."""
        with self._lock:
            self._erase()
            sys.stderr.write(f"{line}\n")
            self._draw()

    def _erase(self) -> None:
        if self._drawn:
            sys.stderr.write("\r\x1b[K")
            self._drawn = False

    def _draw(self) -> None:
        self._erase()
        if self._tasks and _on_terminal():
            line = SEPARATOR.join(f"{name} {text}" for name, text in self._tasks.items())
            # 마지막 칸까지 채우면 커서가 다음 줄로 넘어가는 터미널이 있다
            columns = shutil.get_terminal_size().columns - 1
            sys.stderr.write(fit(line, columns))
            self._drawn = True
        sys.stderr.flush()


status = StatusLine()


@contextlib.asynccontextmanager
async def ticking(name: str, text: Callable[[int], str]) -> AsyncIterator[None]:
    """오래 걸리는 일 하나가 멈춘 것처럼 보이지 않게 지난 시간을 1초마다 갱신한다."""
    started = time.monotonic()

    async def tick() -> None:
        while True:
            status.update(name, text(int(time.monotonic() - started)))
            await asyncio.sleep(1)

    ticker = asyncio.create_task(tick())
    try:
        yield
    finally:
        ticker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticker
        status.clear(name)
