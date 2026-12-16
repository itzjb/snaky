"""서버가 도는 동안 터미널 맨 아래에 고정해 두는 진행 표시.

작업마다 한 줄씩 갖는다. 로그도 이 객체를 거쳐 찍어야 진행 표시와 겹치지 않는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field

from snaky.banner import ACCENT, BOTTOM, DIM, WARN, WIDTH, paint, text_width
from snaky.i18n import tr

BAR_CELLS = 20
SHORT_BAR_CELLS = 8
COUNT_WIDTH = 11
LABEL_WIDTH = 8
# 왼쪽 설명이 이보다 좁아지면 막대를 줄인다
MIN_TEXT = 16
FRAME_SECONDS = 0.1
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def fit(text: str, columns: int) -> str:
    """줄이 접히면 지울 수 없으므로 화면 폭에 맞춰 자른다."""
    if text_width(text) <= columns:
        return text
    kept = ""
    for ch in text:
        if text_width(kept + ch) > columns - 1:
            break
        kept += ch
    return f"{kept}…" if columns > 0 else ""


def pad(text: str, columns: int) -> str:
    return text + " " * max(0, columns - text_width(text))


def duration(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    return (
        tr(
            f"{minutes}분 {rest:02d}초",
            f"{minutes}m {rest:02d}s",
        )
        if minutes
        else tr(f"{rest}초", f"{rest}s")
    )


def rule(title: str, columns: int, color: bool = True) -> str:
    line = "─" * max(0, min(columns, WIDTH) - text_width(title) - 6)
    return (
        f"  {paint('──', BOTTOM, color=color)} {paint(title, ACCENT, True, color)} "
        f"{paint(line, BOTTOM, color=color)}"
    )


def use_color() -> bool:
    return "NO_COLOR" not in os.environ


def _on_terminal() -> bool:
    return sys.stderr.isatty()


@dataclass(frozen=True)
class _Task:
    text: str
    done: int | None = None
    total: int = 0
    started: float | None = None


@dataclass(frozen=True)
class _Rest:
    """일이 없을 때 보여 줄 말. mark가 없으면 아직 첫 확인 전이다."""

    text: str
    mark: str = ""


def _right_side(task: _Task, columns: int) -> tuple[str, str]:
    """줄 오른쪽에 놓을 막대와 숫자를 (채운 부분, 나머지)로 만든다."""
    if task.done is None:
        return "", duration(time.monotonic() - task.started) if task.started else ""
    percent = min(100, task.done * 100 // task.total) if task.total > 0 else 0
    count = f"{task.done:,}/{task.total:,}".rjust(COUNT_WIDTH)
    for cells in (BAR_CELLS, SHORT_BAR_CELLS):
        if columns - cells - COUNT_WIDTH - 7 >= MIN_TEXT:
            filled = percent * cells // 100
            return "━" * filled, f"{'─' * (cells - filled)}  {percent:3d}%{count}"
    return "", f"{percent}%"


def _row(label: str, state: _Task | _Rest, columns: int, color: bool) -> str:
    name = paint(pad(label, LABEL_WIDTH), ACCENT, color=color)
    room = min(columns, WIDTH) - LABEL_WIDTH - 5
    if isinstance(state, _Rest):
        tone = WARN if state.mark == "!" else ACCENT
        mark = paint(state.mark or "·", tone if state.mark else DIM, color=color)
        return f"  {mark} {name} {paint(fit(state.text, room), DIM, color=color)}"
    frame = SPINNER[int(time.monotonic() / FRAME_SECONDS) % len(SPINNER)]
    filled, rest = _right_side(state, room)
    side = text_width(filled + rest)
    text = pad(fit(state.text, room - side - 2), room - side)
    return (
        f"  {paint(frame, ACCENT, color=color)} {name} {text}"
        f"{paint(filled, ACCENT, color=color)}{paint(rest, DIM, color=color)}"
    )


@dataclass
class StatusPanel:
    """작업별 진행 상태를 한 줄씩 그린다. 터미널이 아니면 그리지 않는다.

    pin()으로 고정하면 일이 없는 작업도 쉬는 중이라고 계속 보여 준다.
    """

    title: str = ""
    _tasks: dict[str, _Task] = field(default_factory=dict[str, _Task])
    _rests: dict[str, _Rest] = field(default_factory=dict[str, _Rest])
    _drawn: list[int] = field(default_factory=list[int])
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def pin(self, names: Sequence[str], title: str) -> None:
        with self._lock:
            self.title = title
            self._rests = {name: _Rest(tr("준비 중", "starting")) for name in names}
            self.draw()

    def unpin(self) -> None:
        with self._lock:
            self.title = ""
            self._tasks.clear()
            self._rests.clear()
            self.draw()

    def rename(self, title: str) -> None:
        with self._lock:
            if self.title:
                self.title = title
                self.draw()

    def update(
        self,
        name: str,
        text: str,
        done: int | None = None,
        total: int = 0,
        started: float | None = None,
    ) -> None:
        with self._lock:
            self._tasks[name] = _Task(text, done, total, started)
            self.draw()

    def rest(self, name: str, text: str, ok: bool = True) -> None:
        """작업을 끝내고, 다음 일이 생길 때까지 보여 줄 말을 남긴다."""
        with self._lock:
            self._tasks.pop(name, None)
            if name in self._rests:
                self._rests[name] = _Rest(text, "✓" if ok else "!")
            self.draw()

    def clear(self, name: str) -> None:
        with self._lock:
            if self._tasks.pop(name, None) is not None:
                self.draw()

    def print_above(self, text: str) -> None:
        """진행 표시를 지우고 글을 남긴 뒤 다시 그린다."""
        with self._lock:
            self._paint(text)

    def draw(self) -> None:
        with self._lock:
            self._paint()

    def _lines(self, columns: int, rows: int) -> list[str]:
        color = use_color()
        working = [
            _row(name, task, columns, color)
            for name, task in self._tasks.items()
            if name not in self._rests
        ]
        pinned = [
            _row(name, self._tasks.get(name, rest), columns, color)
            for name, rest in self._rests.items()
        ]
        lines = [*pinned, *working]
        if self.title:
            lines = ["", rule(self.title, columns, color), *lines]
        # 화면보다 길면 위로 밀려난 줄을 지울 수 없다
        return lines[-max(1, rows - 1) :]

    def _paint(self, above: str | None = None) -> None:
        """한 번에 써서 깜빡이지 않게 덮어 그린다."""
        size = shutil.get_terminal_size()
        out = ""
        if self._drawn:
            # 그린 뒤에 창이 좁아지면 줄이 접혀 차지하는 높이가 늘어난다
            columns = max(1, size.columns)
            height = sum(max(1, -(-width // columns)) for width in self._drawn)
            out = "\r" + (f"\x1b[{height - 1}A" if height > 1 else "")
        end = "\x1b[K\n" if self._drawn else "\n"
        if above is not None:
            out += "".join(f"{line}{end}" for line in above.split("\n"))
        # 마지막 칸까지 채우면 커서가 다음 줄로 넘어가는 터미널이 있다
        lines = self._lines(size.columns - 1, size.lines) if _on_terminal() else []
        out += "\x1b[K\n".join(lines)
        if lines or self._drawn:
            out += "\x1b[K\x1b[J"
        self._drawn = [text_width(_plain(line)) for line in lines]
        sys.stderr.write(out)
        sys.stderr.flush()


def _plain(line: str) -> str:
    """색 코드를 뺀 글자만 남긴다."""
    head, *rest = line.split("\x1b[")
    return head + "".join(part.partition("m")[2] for part in rest)


status = StatusPanel()


async def _animate(draw: Callable[[], None]) -> None:
    while True:
        draw()
        await asyncio.sleep(FRAME_SECONDS)


@contextlib.asynccontextmanager
async def _animating(draw: Callable[[], None]) -> AsyncIterator[None]:
    animation = asyncio.create_task(_animate(draw))
    try:
        yield
    finally:
        animation.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await animation


@contextlib.contextmanager
def _quiet_keyboard() -> Iterator[None]:
    """누른 글자가 화면에 찍혀 진행 표시를 밀어내지 않게 한다. Ctrl+C는 그대로 듣는다."""
    try:
        import termios
    except ImportError:  # 터미널 설정이 없는 Windows
        yield
        return
    try:
        fd = sys.stdin.fileno()
        # 백그라운드에서 터미널 설정을 바꾸면 프로세스가 멈춘다
        if os.tcgetpgrp(fd) != os.getpgrp():
            raise OSError
        saved = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        yield
        return
    quiet = termios.tcgetattr(fd)
    quiet[3] &= ~(termios.ECHO | termios.ECHONL)
    termios.tcsetattr(fd, termios.TCSADRAIN, quiet)
    sys.stderr.write("\x1b[?25l")
    try:
        yield
    finally:
        sys.stderr.write("\x1b[?25h")
        sys.stderr.flush()
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


@contextlib.asynccontextmanager
async def pinned(names: Sequence[str]) -> AsyncIterator[None]:
    """서버가 도는 동안 작업 목록을 화면 맨 아래에 고정한다."""
    if not _on_terminal():
        yield
        return
    with _quiet_keyboard():
        status.pin(names, tr("지금", "Now"))
        try:
            async with _animating(status.draw):
                yield
        finally:
            status.unpin()


@contextlib.asynccontextmanager
async def ticking(name: str, text: Callable[[], str]) -> AsyncIterator[None]:
    """오래 걸리는 일 하나가 멈춘 것처럼 보이지 않게 지난 시간을 계속 갱신한다."""
    started = time.monotonic()
    try:
        async with _animating(lambda: status.update(name, text(), started=started)):
            yield
    finally:
        status.clear(name)
