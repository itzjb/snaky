"""snaky 시작 로고. 뱀 한 마리가 몸을 꼬아 snaky를 쓴다."""

from __future__ import annotations

import os
import shutil
import sys
import unicodedata

from snaky.i18n import tr

LOGO = """\
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⣶⣿⣿⣦⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣴⣶⣿⣿⣷⣶⣄
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣿⣿⠁⢻⣿⡆⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢿⣿⣿⣧⣼⣿⣤⣿
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣿⣿⠀⣼⣿⠇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⢹⣿⣿⠿⠿⠛⠁
⠀⠀⠀⠀⠀⠀⢀⣴⣾⣿⣿⣿⣶⣶⣤⡀⢀⣤⣶⣾⣷⣶⣤⡀⠀⠀⠀⠀⢀⣤⣶⣿⣿⣿⡶⣀⡀⠀⠀⠀⢰⣿⡿⢘⣭⣶⣾⣷⣦⡀⠀⠀⠀⠀⣤⣤⡀⠀⠀⠀⠀⠀⢀⣤⣄⠀⠀⠀⠀⠀⣼⣿⡇
⠀⠀⠀⠀⠀⠀⣿⣿⡋⠁⠀⠉⠉⠛⢿⢣⣾⣿⠛⠉⠉⠙⣿⣿⡀⠀⠀⢠⣿⡿⠋⠁⠀⠉⢸⣿⣷⠀⠀⠀⢸⡟⣴⣿⡿⠋⠉⢙⣿⣿⠀⠀⠀⢠⣿⣿⡇⠀⠀⠀⠀⠀⢸⣿⣿⠀⠀⠀⠀⢠⣿⣿
⡀⠀⠀⠀⠀⠀⠙⢿⣿⣶⣦⣄⠀⠀⠈⣾⣿⠇⠀⠀⠀⠀⢹⣿⡇⠀⠀⣿⣿⠃⠀⠀⠀⠀⢸⣿⣿⠀⠀⠀⠈⣼⡟⣭⣤⣤⣴⣾⣿⠏⠀⠀⠀⡸⣿⣿⡇⠀⠀⠀⠀⠀⡞⣿⣿⠀⠀⠀⣰⣿⡿⠃
⠹⣦⡀⠀⠀⠀⠀⠀⠉⠉⠻⣿⣷⡀⠀⣿⣿⠀⠀⠀⠀⠀⢸⣿⡇⠀⠀⢿⣿⡄⠀⠀⠀⢠⡆⣿⣿⠀⠀⢀⣠⣿⣧⠛⠿⣿⣿⣮⡀⠀⠀⠀⢠⣷⢹⣿⣇⠀⠀⠀⠀⣰⣿⣿⠿⣀⣴⣾⣿⠟
⠀⠈⠻⣶⣤⣀⣀⣀⣀⣠⣴⣿⡿⠃⠀⣿⣿⠀⠀⠀⠀⠀⠘⢿⣿⣦⣴⣜⢿⣿⣦⣤⣴⣿⡷⢻⣿⣧⣤⣾⡿⣿⣿⠀⠀⠀⠙⢿⣿⣦⣤⣴⣿⡿⠊⢿⣿⣦⡤⢄⣚⣯⣵⣶⣿⡿⠟⠋
⠀⠀⠀⠀⠉⠛⠛⠿⠿⠟⠛⠉⠀⠀⠀⠙⠉⠀⠀⠀⠀⠀⠀⠈⠙⠿⠟⠋⠀⠙⠛⠛⠛⠋⠀⠀⠉⠛⠻⠛⠁⠙⠋⠀⠀⠀⠀⠀⠉⠛⠻⠟⠋⠀⠀⠀⢙⣭⣾⣿⡿⠿⢛⣫⡅
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣾⣿⠛⠁⠀⢠⣿⣿⠁
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢿⣿⣦⣤⣴⣿⡿⠃
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠙⠛⠛⠛⠋
"""
COMPACT_LOGO = """\
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣠⣤⡀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⣶⣾⣿⣿⣷⣦⡄
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣾⡟⢹⣷⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣿⣿⣿⣤⣿⣧⣼⡇
⠀⠀⠀⠀⢀⣤⣤⣤⣤⣀⠀⣠⣤⣤⣄⠀⠀⠀⢀⣤⣤⣤⡄⠀⠀⠀⣿⡇⣚⣯⣤⡀⠀⠀⢀⣀⠀⠀⠀⠀⢀⡀⠀⠈⠛⣿⡿⠿⠟⠋⠁
⠀⠀⠀⠀⣿⣏⡉⠉⠉⠛⣼⡟⠉⠉⢻⣧⠀⢠⣿⠋⠉⠉⣾⣷⠀⠀⢟⣾⠟⠉⣹⣿⠀⠀⢸⣿⠀⠀⠀⠀⣿⡇⠀⠀⣰⣿⠁
⠢⡀⠀⠀⠈⠛⠻⣷⡄⢸⣿⠀⠀⠀⢸⣿⠀⢸⣿⠀⠀⢠⢸⣿⠀⢀⣼⡟⠿⣿⣟⠁⠀⢀⡎⣿⡄⠀⠀⣠⣿⢇⣠⣾⠟⠁
⠀⠈⠳⢦⣤⣤⣴⠿⠃⠸⠿⠀⠀⠀⠈⢿⣶⡧⠻⣷⣶⡿⠋⢿⣶⣿⢿⠇⠀⠈⠻⢷⣶⣾⠏⠹⠿⣒⣬⣷⡾⠿⠛⠁
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣾⡟⠉⢠⣿⠃
⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠻⣷⣾⠿⠃
"""
WIDTH = 77
COMPACT_WIDTH = 51
# 작은 로고 아래에 서버 안내와 진행 표시까지 보이는 높이
SERVER_ROWS = 38
# 큰 로고와 명령 상자 아래에 메뉴까지 보이는 높이
FULL_ROWS = 30
TOP, BOTTOM = (200, 245, 120), (46, 140, 78)
ACCENT, DIM, TEXT = (150, 225, 110), (98, 128, 92), (232, 240, 224)
WARN, ERROR = (235, 190, 80), (235, 100, 90)


def tagline() -> str:
    return tr(
        "Discord · GitHub · Notion에 흩어진 팀 기록을 하나로",
        "One team wiki from Discord, GitHub, and Notion",
    )


def commands() -> tuple[tuple[str, str], ...]:
    return (
        ("snaky setup", tr("설정 마법사", "Setup wizard")),
        (
            "snaky serve",
            tr("worker · MCP · Discord 봇 실행", "Run the worker, MCP server, and Discord bot"),
        ),
        ("snaky chat", tr("모은 기록에 질문하기", "Ask questions about your records")),
        (
            "snaky doctor",
            tr("DB · LLM · 임베딩 연결 점검", "Check the DB, LLM, and embedding connections"),
        ),
        (
            "snaky status",
            tr("수집 상태와 최근 위키 변경", "See the queue and the latest wiki change"),
        ),
    )


def text_width(text: str) -> int:
    """한글처럼 두 칸을 차지하는 글자를 반영한 폭."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def paint(
    text: str, rgb: tuple[int, int, int], bold: bool = False, color: bool = True
) -> str:
    if not color or not text:
        return text
    return f"\x1b[{'1;' if bold else ''}38;2;{rgb[0]};{rgb[1]};{rgb[2]}m{text}\x1b[0m"


def render(
    version: str = "", columns: int = 80, rows: int = 40, color: bool = True
) -> str:
    """창 크기에 맞는 로고를 만든다. 줄이 접히면 그림이 깨지므로 폭을 넘기지 않는다."""

    def tint(text: str, rgb: tuple[int, int, int], bold: bool = False) -> str:
        return paint(text, rgb, bold, color)

    def gradient(logo: str) -> list[str]:
        art = logo.splitlines()
        painted: list[str] = []
        for i, row in enumerate(art):
            t = i / (len(art) - 1)
            r, g, b = (
                round(top + (bottom - top) * t)
                for top, bottom in zip(TOP, BOTTOM, strict=True)
            )
            painted.append(tint(row, (r, g, b)))
        return painted

    title = f"snaky v{version}" if version else "snaky"
    if columns < COMPACT_WIDTH:
        return f"{tint(title, ACCENT, bold=True)}\n"
    if columns < WIDTH or rows < FULL_ROWS:
        lines = [*gradient(COMPACT_LOGO), "", tint(title, ACCENT, bold=True)]
        if text_width(tagline()) <= columns:
            lines.append(tint(tagline(), DIM))
        return "\n".join(lines) + "\n"

    lines = gradient(LOGO)
    inner = WIDTH - 2
    head = f" {title} "
    left = (inner - len(head)) // 2
    lines += ["", tint("╭" + "─" * left, BOTTOM) + tint(head, ACCENT, bold=True)
              + tint("─" * (inner - left - len(head)) + "╮", BOTTOM)]
    side = tint("│", BOTTOM)

    def boxed(plain: str, painted: str) -> str:
        return side + painted + " " * (inner - text_width(plain)) + side

    lines.append(boxed(f"  {tagline()}", f"  {tint(tagline(), TEXT)}"))
    lines.append(boxed("", ""))
    for name, text in commands():
        cell = f"  {name:<16}"
        lines.append(boxed(cell + text, tint(cell, ACCENT) + tint(text, DIM)))
    lines.append(tint("╰" + "─" * inner + "╯", BOTTOM))
    return "\n".join(lines) + "\n"


def open_screen(version: str = "", *, server: bool = False) -> None:
    """화면을 비우고 맨 위에 로고를 띄운다. 터미널이 아니면 아무것도 하지 않는다.

    서버 화면은 안내와 로그가 주인공이라 작은 로고만, 창이 낮으면 로고 없이 시작한다.

    보이던 내용은 지우지 않고 스크롤 위로 밀어 올려, 올려 보면 그대로 남아 있다.
    """
    if not sys.stdout.isatty():
        return
    size = shutil.get_terminal_size()
    push_up = f"\x1b[{size.lines};1H" + "\n" * size.lines
    logo = ""
    if not server or size.lines >= SERVER_ROWS:
        rows = 0 if server else size.lines
        logo = render(version, size.columns, rows, color="NO_COLOR" not in os.environ) + "\n"
    sys.stdout.write(f"{push_up}\x1b[H\x1b[J{logo}")
    sys.stdout.flush()
