"""화면 언어와 위키 언어. 문구를 쓰는 자리에 한국어와 영어를 나란히 둔다.

화면(`tr`)은 snaky를 켜는 사람이 보는 글이고, 위키(`tw`)는 팀이 함께 읽는 위키·
답변과 LLM에 주는 글이다. 둘은 따로 고른다. 로그에 쓰는 `%d`는 두 언어에서 순서가
같아야 한다.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Literal, cast

Language = Literal["ko", "en"]
LANGUAGES: tuple[Language, ...] = ("ko", "en")

_SAVED_RE = re.compile(r"^language:\s*[\"']?(ko|en)\b", re.MULTILINE)

_screen: Language = "ko"
_wiki: Language = "ko"


def use_languages(screen: Language | None = None, wiki: Language | None = None) -> None:
    """준 것만 바꾼다."""
    global _screen, _wiki
    _screen = screen or _screen
    _wiki = wiki or _wiki


def screen_language() -> Language:
    return _screen


def wiki_language() -> Language:
    return _wiki


def tr(ko: str, en: str) -> str:
    return ko if _screen == "ko" else en


def tw(ko: str, en: str) -> str:
    return ko if _wiki == "ko" else en


def prompt_name(name: str) -> str:
    """위키 언어에 맞는 LLM 지시문. 한국어로 지시하면 영어 글에도 한국어가 섞인다."""
    return tw(name, f"en/{name}")


def computer_language() -> Language:
    """처음 설정할 때 쓸 언어. 한국어 컴퓨터가 아니면 영어다."""
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        value = os.environ.get(name, "")
        if value and value.split(".")[0] not in ("C", "POSIX"):
            return "ko" if value.lower().startswith("ko") else "en"
    if sys.platform == "darwin":
        # 터미널 설정에 따라 LANG이 비어 있을 수 있다
        try:
            found = subprocess.run(
                ["defaults", "read", "-g", "AppleLocale"],
                capture_output=True,
                text=True,
                check=False,
                timeout=2,
            )
        except (OSError, subprocess.SubprocessError):
            return "en"
        return "ko" if found.stdout.lower().startswith("ko") else "en"
    return "en"


def saved_language(config_path: Path) -> Language:
    """설정을 다 읽기 전에 화면 언어를 정한다. 설정이 깨져도 안내는 나와야 한다."""
    chosen = os.environ.get("SNAKY_LANGUAGE", "").strip().lower()
    if chosen in LANGUAGES:
        return cast(Language, chosen)
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return computer_language()
    except (OSError, UnicodeDecodeError):
        return "ko"
    found = _SAVED_RE.search(text)
    # 언어 설정이 생기기 전에 만든 파일이다. 쓰던 대로 한국어로 둔다
    return cast(Language, found.group(1)) if found else "ko"


__all__: list[str] = [
    "LANGUAGES",
    "Language",
    "computer_language",
    "prompt_name",
    "saved_language",
    "screen_language",
    "tr",
    "tw",
    "use_languages",
    "wiki_language",
]
