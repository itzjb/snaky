from __future__ import annotations

import os

import pytest

from snaky import progress
from snaky.banner import text_width
from snaky.progress import StatusLine, fit, percent_bar


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress, "_on_terminal", lambda: True)
    monkeypatch.setattr(
        progress.shutil, "get_terminal_size", lambda: os.terminal_size((60, 24))
    )


def test_percent_bar() -> None:
    assert percent_bar(77, 120) == "███████░░░░░  64%  77/120"
    assert percent_bar(0, 0).endswith("0%  0/0")


def test_fit_counts_korean_as_two_columns() -> None:
    assert fit("가나다", 6) == "가나다"
    assert text_width(fit("가나다라", 6)) <= 6


@pytest.mark.usefixtures("terminal")
def test_tasks_share_one_line(capsys: pytest.CaptureFixture[str]) -> None:
    line = StatusLine()
    line.update("Notion", "64%")
    line.update("위키", "3건 남음")
    output = capsys.readouterr().err
    assert output.endswith("\r\x1b[KNotion 64%  ·  위키 3건 남음")
    assert "\n" not in output

    line.clear("Notion")
    assert capsys.readouterr().err.endswith("\r\x1b[K위키 3건 남음")
    line.clear_all()
    assert capsys.readouterr().err == "\r\x1b[K"


@pytest.mark.usefixtures("terminal")
def test_log_is_printed_above_status(capsys: pytest.CaptureFixture[str]) -> None:
    line = StatusLine()
    line.update("Notion", "64%")
    capsys.readouterr()
    line.print_above("로그")
    assert capsys.readouterr().err == "\r\x1b[K로그\nNotion 64%"


def test_no_status_without_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    line = StatusLine()
    line.update("Notion", "64%")
    line.print_above("로그")
    line.clear_all()
    assert capsys.readouterr().err == "로그\n"
