"""로깅 설정 테스트."""

from __future__ import annotations

import importlib
import logging
import re

import pytest

import snaky.log as log_module
from snaky.log import configure_logging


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


def test_import_has_no_logging_side_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SNAKY_LOG_LEVEL", "DEBUG")
    root = _clear_root(monkeypatch)

    importlib.reload(log_module)

    assert root.handlers == []
    assert root.level == logging.WARNING
