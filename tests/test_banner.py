from __future__ import annotations

import os
import re

import pytest

from snaky import banner


def test_banner_fits_80_columns_and_box_is_aligned() -> None:
    lines = banner.render("0.1.0", columns=80, color=False).splitlines()
    widths = {banner.text_width(line) for line in lines if line[:1] in {"╭", "│", "╰"}}
    assert widths == {banner.WIDTH}
    assert max(banner.text_width(line) for line in lines) <= 80


def test_banner_colors_do_not_change_text() -> None:
    colored = banner.render("0.1.0")
    assert re.sub(r"\x1b\[[\d;]*m", "", colored) == banner.render("0.1.0", color=False)


@pytest.mark.parametrize(("columns", "rows"), [(76, 50), (51, 50), (120, 20)])
def test_small_terminal_gets_compact_logo(columns: int, rows: int) -> None:
    lines = banner.render("0.1.0", columns, rows, color=False).splitlines()
    assert lines[:8] == banner.COMPACT_LOGO.splitlines()
    assert "snaky v0.1.0" in lines
    assert max(banner.text_width(line) for line in lines) <= columns


def test_tiny_terminal_gets_plain_title() -> None:
    assert banner.render("0.1.0", columns=40, color=False) == "snaky v0.1.0\n"


def test_open_screen_keeps_history_and_starts_at_top(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(banner.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(
        banner.shutil, "get_terminal_size", lambda: os.terminal_size((100, 30))
    )
    banner.open_screen("0.1.0")
    output = capsys.readouterr().out
    assert output.startswith("\x1b[30;1H" + "\n" * 30 + "\x1b[H\x1b[J")
    # 스크롤 기록까지 지우는 코드를 쓰지 않는다
    assert "\x1b[3J" not in output


def test_open_screen_is_silent_without_tty(capsys: pytest.CaptureFixture[str]) -> None:
    banner.open_screen("0.1.0")
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("rows", "logo"), [(50, True), (24, False)])
def test_server_screen_starts_clean(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], rows: int, logo: bool
) -> None:
    monkeypatch.setattr(banner.sys.stdout, "isatty", lambda: True, raising=False)
    size = os.terminal_size((100, rows))
    monkeypatch.setattr(banner.shutil, "get_terminal_size", lambda: size)
    monkeypatch.setenv("NO_COLOR", "1")
    banner.open_screen("0.1.0", server=True)
    cleared, shown = capsys.readouterr().out.split("\x1b[H\x1b[J")
    assert cleared.count("\n") == rows
    assert (banner.COMPACT_LOGO.splitlines()[0] in shown) is logo
    assert "snaky setup" not in shown
