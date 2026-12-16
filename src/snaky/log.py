"""로깅 기본 설정."""

from __future__ import annotations

import logging
import os
import shutil
import sys

from snaky.banner import ACCENT, DIM, ERROR, WARN, WIDTH, paint, text_width
from snaky.i18n import tr
from snaky.progress import LABEL_WIDTH, pad, status, use_color

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DEFAULT_LEVEL = "INFO"
ERROR_DETAIL_CHARS = 200

# 요청마다 한 줄씩 찍는 라이브러리. 평소에는 경고부터, DEBUG에서는 모두 보여 준다.
NOISY_LOGGERS = ("httpx", "openai", "mcp", "uvicorn", "discord", "alembic")

def _labels() -> tuple[tuple[str, str], ...]:
    return (
        ("snaky.collectors.notion", "Notion"),
        ("snaky.collectors.github", "GitHub"),
        ("snaky.collectors.discord", "Discord"),
        ("snaky.serve.discord_app", "Discord"),
        ("snaky.wiki", tr("위키", "Wiki")),
        ("snaky.search", tr("검색", "Search")),
        ("snaky.serve.signin", "MCP"),
        ("snaky.serve.share", "MCP"),
        ("discord", "Discord"),
        ("uvicorn", "MCP"),
        ("mcp", "MCP"),
    )


def _label(name: str) -> str:
    return next((label for prefix, label in _labels() if name.startswith(prefix)), "snaky")


def wrap(text: str, columns: int) -> list[str]:
    """한글 폭을 반영해 낱말 단위로 줄을 나눈다. 한 줄보다 긴 낱말은 자른다."""
    lines = [""]
    for word in text.split():
        joined = f"{lines[-1]} {word}" if lines[-1] else word
        if text_width(joined) <= columns:
            lines[-1] = joined
            continue
        if lines[-1]:
            lines.append("")
        for ch in word:
            if text_width(lines[-1] + ch) > columns:
                lines.append("")
            lines[-1] += ch
    return lines


class ConsoleFormatter(logging.Formatter):
    """사람이 터미널에서 볼 때 쓰는 짧은 형식. 오류 추적은 이유 한 줄로 줄인다.

    로그를 남길 때 `extra={"mark": "✓"}`처럼 주면 그 기호를 앞에 붙인다.
    space가 하나뿐이면 `only_space`로 받아, 매번 같은 이름을 빼고 보여 준다.
    """

    def __init__(self, only_space: str | None = None) -> None:
        super().__init__()
        self._only_space = only_space

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if self._only_space:
            message = message.removesuffix(f" ({self._only_space})")
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            reason = (str(exc).splitlines() or [""])[0][:ERROR_DETAIL_CHARS]
            message = f"{message} ({reason or type(exc).__name__})"
        mark, tone = str(getattr(record, "mark", "·")), ACCENT
        if record.levelno >= logging.ERROR:
            mark, tone = "✗", ERROR
        elif record.levelno >= logging.WARNING:
            mark, tone = "!", WARN
        color = use_color()
        clock = paint(self.formatTime(record, "%H:%M"), DIM, color=color)
        label = paint(pad(_label(record.name), LABEL_WIDTH), ACCENT, color=color)
        # 시각·이름·기호가 차지하는 칸. 다음 줄도 본문 자리에 맞춘다
        indent = LABEL_WIDTH + 12
        columns = min(shutil.get_terminal_size().columns - 1, max(WIDTH, 100))
        first, *rest = wrap(message, max(20, columns - indent))
        lines = [f"  {clock}  {label} {paint(mark, tone, color=color)} {first}"]
        lines += [" " * indent + line for line in rest]
        return "\n".join(lines)


class StatusHandler(logging.Handler):
    """진행 줄과 겹치지 않게 로그를 그 위에 찍는다."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            status.print_above(self.format(record))
        except Exception:  # noqa: BLE001 — 로그를 못 찍어도 서버는 계속 돌아야 한다
            self.handleError(record)


def configure_logging(level: str | None = None, only_space: str | None = None) -> None:
    """루트 로거의 레벨과 형식을 설정한다.

    레벨 우선순위: 인자 → `SNAKY_LOG_LEVEL` 환경 변수 → `INFO`.
    터미널에서는 짧은 형식을 쓴다. DEBUG이거나 터미널이 아니면(Docker, systemd 등)
    날짜와 오류 추적이 담긴 전체 형식을 쓴다.
    이미 핸들러가 있는 환경에서는 핸들러를 중복 추가하지 않는다.
    """
    resolved = (level or os.environ.get("SNAKY_LOG_LEVEL") or DEFAULT_LEVEL).upper()
    root = logging.getLogger()
    root.setLevel(resolved)
    debug = root.level <= logging.DEBUG
    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(
            logging.INFO if debug else max(logging.WARNING, root.level)
        )
    if root.handlers:
        return
    handler = StatusHandler()
    compact = sys.stderr.isatty() and not debug
    handler.setFormatter(ConsoleFormatter(only_space) if compact else logging.Formatter(LOG_FORMAT))
    root.addHandler(handler)
