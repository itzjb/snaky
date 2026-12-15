from __future__ import annotations

import asyncio
import os
import re

import pytest

from snaky import progress
from snaky.banner import text_width
from snaky.progress import StatusPanel, duration, fit, pinned, rule, ticking


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(progress, "_on_terminal", lambda: True)
    _resize(monkeypatch, 80, 24)


def _resize(monkeypatch: pytest.MonkeyPatch, columns: int, rows: int) -> None:
    size = os.terminal_size((columns, rows))
    monkeypatch.setattr(progress.shutil, "get_terminal_size", lambda: size)


def _lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """마지막으로 그린 화면을 줄 단위로 돌려준다."""
    last = capsys.readouterr().err.split("\r")[-1]
    return [re.sub(r"\x1b\[\d*[A-Zm]", "", line) for line in last.split("\n")]


def test_fit_counts_korean_as_two_columns() -> None:
    assert fit("가나다", 6) == "가나다"
    assert text_width(fit("가나다라", 6)) <= 6


def test_duration() -> None:
    assert duration(24.9) == "24초"
    assert duration(124) == "2분 04초"


@pytest.mark.usefixtures("terminal")
def test_bars_line_up_and_shrink_with_window(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    panel = StatusPanel()
    panel.update("GitHub", "orato-server 파일", 52, 64)
    panel.update("Notion", "읽는 중", 3, 1200)
    github, notion = _lines(capsys)
    assert "━" * 16 + "─" * 4 + "   81%" in github
    assert github.endswith("52/64")
    assert text_width(github) == text_width(notion) == progress.WIDTH

    for columns in (60, 40, 24):
        _resize(monkeypatch, columns, 24)
        panel.update("GitHub", "아주 긴 저장소 이름이 들어가도 넘치지 않는다", 52, 64)
        lines = _lines(capsys)
        assert all(text_width(line) < columns for line in lines)
        assert "81%" in lines[0]


@pytest.mark.usefixtures("terminal")
def test_pinned_tasks_stay_when_idle(capsys: pytest.CaptureFixture[str]) -> None:
    panel = StatusPanel()
    panel.pin(["위키", "Notion"], "지금")
    _, title, wiki, notion = _lines(capsys)
    assert title == rule("지금", 79, color=False)
    assert (wiki.split(), notion.split()) == (
        ["·", "위키", "준비", "중"],
        ["·", "Notion", "준비", "중"],
    )

    panel.update("Notion", "읽는 중", 1, 2)
    panel.rest("Notion", "최신 상태")
    assert _lines(capsys)[-1].split() == ["✓", "Notion", "최신", "상태"]
    panel.rest("Notion", "실패", ok=False)
    assert _lines(capsys)[-1].split() == ["!", "Notion", "실패"]

    panel.unpin()
    assert panel._drawn == []
    assert capsys.readouterr().err.endswith("\x1b[K\x1b[J")


@pytest.mark.usefixtures("terminal")
def test_log_is_printed_above_status(capsys: pytest.CaptureFixture[str]) -> None:
    panel = StatusPanel()
    panel.update("Notion", "읽는 중")
    capsys.readouterr()
    panel.print_above("로그")
    log, notion = _lines(capsys)
    assert log == "로그"
    assert "Notion" in notion


@pytest.mark.usefixtures("terminal")
def test_panel_never_taller_than_window(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _resize(monkeypatch, 80, 4)
    panel = StatusPanel()
    panel.pin(["위키", "GitHub", "Notion", "Discord"], "지금")
    assert len(_lines(capsys)) == 3


@pytest.mark.usefixtures("terminal")
async def test_pinned_cleans_up_after_error() -> None:
    with pytest.raises(RuntimeError):
        async with pinned(["위키"]), ticking("위키", lambda: "정리 중"):
            await asyncio.sleep(0)
            raise RuntimeError
    assert progress.status._drawn == []


async def test_nothing_is_drawn_without_terminal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    async with pinned(["위키"]):
        progress.status.update("위키", "정리 중")
        progress.status.print_above("로그")
        progress.status.clear("위키")
    assert capsys.readouterr().err == "로그\n"
