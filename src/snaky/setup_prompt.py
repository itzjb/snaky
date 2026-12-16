"""setup 마법사의 입력기와 화면 출력."""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any, Protocol

import questionary
import typer
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent, merge_key_bindings
from questionary.prompts.common import InquirerControl

from snaky.i18n import tr

SEARCH_THRESHOLD = 10
BACK = -1

_STYLE = questionary.Style(
    [
        ("qmark", "fg:ansigreen bold"),
        ("question", "bold"),
        ("answer", "fg:ansigreen"),
        ("pointer", "fg:ansigreen bold"),
        ("highlighted", "fg:ansigreen bold"),
        ("selected", "fg:ansigreen"),
        ("instruction", "fg:ansibrightblack"),
    ]
)


def back_label() -> str:
    return tr("← 뒤로", "← Back")


class SetupError(RuntimeError):
    """setup 중 사용자 입력이나 준비 작업이 실패했을 때."""


class GoBack(Exception):
    """사용자가 이전 질문으로 돌아가려 할 때."""


class Prompter(Protocol):
    def text(self, label: str, default: str = "", hide: bool = False) -> str: ...

    def confirm(self, label: str, default: bool = False) -> bool: ...

    def select(self, label: str, choices: list[str], default: int = 0) -> int: ...

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]: ...


class TyperPrompter:
    """번호를 입력받는 Prompter. 방향키를 쓸 수 없는 환경에서 쓴다."""

    def __init__(self, *, back: bool = True) -> None:
        self._back = back

    def text(self, label: str, default: str = "", hide: bool = False) -> str:
        return str(typer.prompt(label, default=default, hide_input=hide))

    def confirm(self, label: str, default: bool = False) -> bool:
        return bool(typer.confirm(label, default=default))

    def _print_choices(self, label: str, choices: list[str]) -> None:
        typer.echo(label)
        for number, choice in enumerate(choices, start=1):
            typer.echo(f"  {number}. {choice}")
        if self._back:
            typer.echo(f"  0. {back_label()}")

    def select(self, label: str, choices: list[str], default: int = 0) -> int:
        if not choices:
            raise SetupError(tr(f"{label} 선택지가 없습니다.", f"{label} has no choices."))
        self._print_choices(label, choices)
        default_number = str(min(max(default, 0), len(choices) - 1) + 1)
        while True:
            raw = self.text(tr("번호 입력", "Enter a number"), default=default_number).strip()
            if raw == "0" and self._back:
                raise GoBack
            try:
                index = int(raw) - 1
            except ValueError:
                index = -1
            if 0 <= index < len(choices):
                return index
            typer.echo(
                tr(
                    f"1에서 {len(choices)} 사이의 번호를 입력하세요.",
                    f"Enter a number from 1 to {len(choices)}.",
                )
            )

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]:
        if not choices:
            raise SetupError(tr(f"{label} 선택지가 없습니다.", f"{label} has no choices."))
        self._print_choices(label, choices)
        default_numbers = ",".join(
            str(index + 1)
            for index in (defaults or [])
            if 0 <= index < len(choices)
        )
        while True:
            raw = self.text(
                tr(
                    "번호 입력 (쉼표 구분)",
                    "Enter numbers (comma-separated)",
                ),
                default=default_numbers,
            ).strip()
            if raw == "0" and self._back:
                raise GoBack
            if not raw:
                return []
            numbers: list[int] = []
            valid = True
            for part in raw.split(","):
                text = part.strip()
                if not text:
                    continue
                try:
                    number = int(text)
                except ValueError:
                    valid = False
                    break
                if not 1 <= number <= len(choices):
                    valid = False
                    break
                numbers.append(number)
            if valid:
                return list(dict.fromkeys(number - 1 for number in numbers))
            typer.echo(
                tr(
                    f"1에서 {len(choices)} 사이의 번호를 쉼표로 구분해 입력하세요.",
                    f"Enter numbers from 1 to {len(choices)}, separated by commas.",
                )
            )


def _ask(question: questionary.Question) -> Any:
    """목록의 '← 뒤로', Esc, Ctrl+C로 돌아갈 수 있게 해서 묻는다.

    체크박스는 원래 스페이스로 고르고 Enter로 끝내지만, '← 뒤로' 위에서는
    둘 다 바로 뒤로 가게 한다.
    """
    app = question.application
    lists = [
        control
        for control in app.layout.find_all_controls()
        if isinstance(control, InquirerControl)
    ]
    keys = KeyBindings()

    @Condition
    def on_back() -> bool:
        return any(control.get_pointed_at().value == BACK for control in lists)

    def go_back(event: KeyPressEvent) -> None:
        event.app.erase_when_done = True
        event.app.exit(exception=GoBack())

    keys.add("escape", eager=True)(go_back)
    keys.add("c-c", eager=True)(go_back)
    keys.add("enter", filter=on_back, eager=True)(go_back)
    keys.add(" ", filter=on_back, eager=True)(go_back)
    app.key_bindings = merge_key_bindings(
        [bindings for bindings in (app.key_bindings, keys) if bindings is not None]
    )
    return question.unsafe_ask()


class ArrowPrompter:
    """방향키와 스페이스로 고르는 Prompter. 목록이 길면 글자로 걸러낸다."""

    def __init__(self, *, back: bool = True) -> None:
        self._back = back

    def text(self, label: str, default: str = "", hide: bool = False) -> str:
        ask = questionary.password if hide else questionary.text
        return str(
            _ask(
                ask(
                    label,
                    default=default,
                    instruction=tr(
                        "(Esc 뒤로) ",
                        "(Esc to go back) ",
                    ),
                    style=_STYLE,
                )
            )
        )

    def confirm(self, label: str, default: bool = False) -> bool:
        return (
            self.select(
                label,
                [
                    tr(
                        "예",
                        "Yes",
                    ),
                    tr("아니요", "No"),
                ],
                default=0 if default else 1,
            )
            == 0
        )

    def _options(
        self, label: str, choices: list[str], checked: set[int]
    ) -> list[questionary.Choice]:
        if not choices:
            raise SetupError(tr(f"{label} 선택지가 없습니다.", f"{label} has no choices."))
        options = [
            questionary.Choice(title=choice, value=index, checked=index in checked)
            for index, choice in enumerate(choices)
        ]
        if self._back:
            options.append(questionary.Choice(title=back_label(), value=BACK))
        return options

    def select(self, label: str, choices: list[str], default: int = 0) -> int:
        options = self._options(label, choices, set())
        search = len(choices) > SEARCH_THRESHOLD
        question = questionary.select(
            label,
            choices=options,
            default=options[min(max(default, 0), len(choices) - 1)],
            use_search_filter=search,
            use_jk_keys=False,
            instruction=tr(
                "(↑↓ 이동, 글자로 검색, Enter)",
                "(↑↓ to move, type to search, Enter)",
            )
            if search
            else tr(
                "(↑↓ 이동, Enter)",
                "(↑↓ to move, Enter)",
            ),
            style=_STYLE,
        )
        return int(_ask(question))

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]:
        options = self._options(label, choices, set(defaults or []))
        search = len(choices) > SEARCH_THRESHOLD
        question = questionary.checkbox(
            label,
            choices=options,
            use_search_filter=search,
            use_jk_keys=False,
            instruction=(
                tr(
                    "(스페이스로 선택, 글자로 검색, Enter로 완료)",
                    "(Space to select, type to search, Enter when done)",
                )
                if search
                else tr("(스페이스로 선택, Enter로 완료)", "(Space to select, Enter when done)")
            ),
            style=_STYLE,
        )
        # '전체 선택' 단축키는 '← 뒤로'까지 체크하므로 걸러낸다
        return [int(index) for index in _ask(question) if index != BACK]


class ReplayPrompter:
    """답을 기록하고, 뒤로 갔을 때 앞선 답을 다시 넣어 주는 Prompter.

    질문 흐름을 처음부터 다시 실행하되 이미 답한 질문은 묻지 않고 지나간다.
    """

    def __init__(self, inner: Prompter, replay: list[tuple[str, Any]]) -> None:
        self._inner = inner
        self._replay = list(replay)
        self.answers: list[tuple[str, Any]] = []
        set_quiet(bool(self._replay))

    def _answer(self, label: str, ask: Callable[[], Any]) -> Any:
        value: Any = None
        replayed = bool(self._replay) and self._replay[0][0] == label
        if replayed:
            value = self._replay.pop(0)[1]
        else:
            # 조회 결과가 달라져 질문 순서가 바뀌면 남은 기록은 믿지 않는다
            self._replay.clear()
        set_quiet(bool(self._replay))
        if not replayed:
            value = ask()
        self.answers.append((label, value))
        return value

    def text(self, label: str, default: str = "", hide: bool = False) -> str:
        return self._answer(label, lambda: self._inner.text(label, default, hide))

    def confirm(self, label: str, default: bool = False) -> bool:
        return self._answer(label, lambda: self._inner.confirm(label, default))

    def select(self, label: str, choices: list[str], default: int = 0) -> int:
        return self._answer(label, lambda: self._inner.select(label, choices, default))

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]:
        return self._answer(
            label, lambda: self._inner.select_many(label, choices, defaults)
        )


def default_prompter(*, back: bool = True) -> Prompter:
    """back=False는 돌아갈 곳이 없는 첫 메뉴에 쓴다. 거기서 뒤로 가면 종료로 본다."""
    if sys.stdin.isatty() and sys.stdout.isatty():
        return ArrowPrompter(back=back)
    return TyperPrompter(back=back)


_quiet = False


def set_quiet(quiet: bool) -> None:
    """답을 다시 넣는 동안 이미 본 안내가 또 찍히지 않게 한다."""
    global _quiet
    _quiet = quiet


def heading(title: str, note: str = "") -> None:
    typer.echo("")
    typer.secho(f"◆ {title}", fg=typer.colors.GREEN, bold=True)
    if note:
        info(note)


def info(message: str) -> None:
    if _quiet:
        return
    typer.secho(f"  {message}", dim=True)


def success(message: str) -> None:
    if _quiet:
        return
    typer.secho(f"  ✓ {message}", fg=typer.colors.GREEN)


def warn(message: str) -> None:
    if _quiet:
        return
    typer.secho(f"  ! {message}", fg=typer.colors.YELLOW)


class DownloadBar:
    """한 줄에서 갱신되는 다운로드 진행률. 터미널이 아니면 아무것도 찍지 않는다."""

    def __init__(self) -> None:
        self._last = -1

    def __call__(self, done: int, total: int) -> None:
        percent = done * 100 // total if total else 0
        if percent == self._last or not sys.stdout.isatty():
            return
        self._last = percent
        filled = percent // 5
        bar = "█" * filled + "░" * (20 - filled)
        typer.echo(
            f"\r\x1b[K  {bar} {percent:3d}%  {done / 1e6:,.0f} / {total / 1e6:,.0f}MB",
            nl=False,
        )

    def close(self) -> None:
        if self._last >= 0:
            typer.echo("")
