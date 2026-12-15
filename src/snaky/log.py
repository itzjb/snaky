"""로깅 기본 설정."""

from __future__ import annotations

import logging
import os
import sys

from snaky.progress import status

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DEFAULT_LEVEL = "INFO"
ERROR_DETAIL_CHARS = 200

# 요청마다 한 줄씩 찍는 라이브러리. 평소에는 경고부터, DEBUG에서는 모두 보여 준다.
NOISY_LOGGERS = ("httpx", "openai", "mcp", "uvicorn", "discord", "alembic")

_LABELS = (
    ("snaky.collectors.notion", "Notion"),
    ("snaky.collectors.github", "GitHub"),
    ("snaky.collectors.discord", "Discord"),
    ("snaky.serve.discord_app", "Discord"),
    ("snaky.wiki", "위키"),
    ("discord", "Discord"),
    ("uvicorn", "MCP"),
    ("mcp", "MCP"),
)


def _label(name: str) -> str:
    return next((label for prefix, label in _LABELS if name.startswith(prefix)), "snaky")


class ConsoleFormatter(logging.Formatter):
    """사람이 터미널에서 볼 때 쓰는 짧은 형식. 오류 추적은 이유 한 줄로 줄인다."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            reason = (str(exc).splitlines() or [""])[0][:ERROR_DETAIL_CHARS]
            message = f"{message} ({reason or type(exc).__name__})"
        mark = "! " if record.levelno >= logging.WARNING else ""
        clock = self.formatTime(record, "%H:%M:%S")
        return f"{clock}  {_label(record.name)}  {mark}{message}"


class StatusHandler(logging.Handler):
    """진행 줄과 겹치지 않게 로그를 그 위에 찍는다."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            status.print_above(self.format(record))
        except Exception:  # noqa: BLE001 — 로그를 못 찍어도 서버는 계속 돌아야 한다
            self.handleError(record)


def configure_logging(level: str | None = None) -> None:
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
    handler.setFormatter(ConsoleFormatter() if compact else logging.Formatter(LOG_FORMAT))
    root.addHandler(handler)
