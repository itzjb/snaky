"""로깅 설정 테스트."""

from __future__ import annotations

import importlib
import logging
import re
import sys
from collections.abc import Iterator

import pytest

import snaky.log as log_module
from snaky.banner import text_width
from snaky.log import ConsoleFormatter, configure_logging


def _clear_root(monkeypatch: pytest.MonkeyPatch) -> logging.Logger:
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    monkeypatch.setattr(root, "level", logging.WARNING)
    return root


def test_configure_logging_uses_snaky_log_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SNAKY_LOG_LEVEL", "DEBUG")
    root = _clear_root(monkeypatch)

    configure_logging()

    assert root.level == logging.DEBUG
    assert len(root.handlers) == 1
    formatter = root.handlers[0].formatter
    assert formatter is not None
    record = logging.LogRecord(
        "snaky.test", logging.INFO, __file__, 1, "hello", None, None
    )
    formatted = formatter.format(record)
    assert re.match(
        r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} INFO snaky\.test: hello$",
        formatted,
    )


def test_configure_logging_defaults_to_info(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SNAKY_LOG_LEVEL", raising=False)
    root = _clear_root(monkeypatch)

    configure_logging()

    assert root.level == logging.INFO


def test_configure_logging_explicit_level_overrides_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SNAKY_LOG_LEVEL", "ERROR")
    root = _clear_root(monkeypatch)

    configure_logging("WARNING")

    assert root.level == logging.WARNING


def test_configure_logging_does_not_duplicate_existing_handlers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SNAKY_LOG_LEVEL", raising=False)
    root = logging.getLogger()
    existing = logging.StreamHandler()
    monkeypatch.setattr(root, "handlers", [existing])
    monkeypatch.setattr(root, "level", logging.WARNING)

    configure_logging()

    assert root.handlers == [existing]
    assert root.level == logging.INFO


@pytest.fixture
def _library_levels() -> Iterator[None]:
    saved = {name: logging.getLogger(name).level for name in log_module.NOISY_LOGGERS}
    yield
    for name, level in saved.items():
        logging.getLogger(name).setLevel(level)


@pytest.mark.usefixtures("_library_levels")
@pytest.mark.parametrize(
    ("level", "shown"), [("INFO", False), ("DEBUG", True), ("WARNING", False)]
)
def test_library_request_logs_only_in_debug(
    monkeypatch: pytest.MonkeyPatch, level: str, shown: bool
) -> None:
    _clear_root(monkeypatch)

    configure_logging(level)

    for name in ("httpx", "openai", "mcp.server.lowlevel", "uvicorn.access"):
        assert logging.getLogger(name).isEnabledFor(logging.INFO) is shown
        assert logging.getLogger(name).isEnabledFor(logging.WARNING)


def _record(message: str, level: int = logging.INFO) -> logging.LogRecord:
    return logging.LogRecord("snaky.wiki.worker", level, __file__, 1, message, None, None)


def test_console_marks_and_hides_the_only_space(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    record = _record("첫 수집을 시작합니다 (default)")
    record.mark = "↓"
    assert ConsoleFormatter("default").format(record).endswith(
        "  위키     ↓ 첫 수집을 시작합니다"
    )
    assert ConsoleFormatter().format(record).endswith("(default)")
    assert " ! 느림" in ConsoleFormatter().format(_record("느림", logging.WARNING))


def test_console_wraps_under_the_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("COLUMNS", "50")
    message = "가나다 라마바 " * 8 + "x" * 60
    first, *rest = ConsoleFormatter().format(_record(message)).split("\n")
    start = text_width(first[: first.index("가")])
    assert rest
    assert all(line.startswith(" " * start) and line[start] != " " for line in rest)
    assert all(text_width(line) < 50 for line in (first, *rest))
    joined = "".join([first[first.index("가") :], *rest]).replace(" ", "")
    assert joined == message.replace(" ", "")


def test_console_format_is_short_and_hides_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    try:
        raise RuntimeError("HTTP 401\n자세한 내용")
    except RuntimeError:
        record = logging.LogRecord(
            "snaky.collectors.notion.loop",
            logging.ERROR,
            __file__,
            1,
            "수집 실패",
            None,
            sys.exc_info(),
        )

    line = ConsoleFormatter().format(record)

    assert re.fullmatch(r"  \d{2}:\d{2}  Notion   ✗ 수집 실패 \(HTTP 401\)", line)


def test_import_has_no_logging_side_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SNAKY_LOG_LEVEL", "DEBUG")
    root = _clear_root(monkeypatch)

    importlib.reload(log_module)

    assert root.handlers == []
    assert root.level == logging.WARNING
