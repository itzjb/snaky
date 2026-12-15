"""실제 키 입력으로 방향키 Prompter를 확인한다."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import PipeInput, create_pipe_input
from prompt_toolkit.output import DummyOutput

from snaky.setup_prompt import ArrowPrompter, GoBack, TyperPrompter

DOWN, UP, ESC, CTRL_C = "\x1b[B", "\x1b[A", "\x1b", "\x03"


@pytest.fixture
def keys() -> Iterator[PipeInput]:
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        yield pipe


ASK: dict[str, Callable[[ArrowPrompter], object]] = {
    "select": lambda p: p.select("고르기", ["a", "b"]),
    "select_many": lambda p: p.select_many("고르기", ["a", "b"], defaults=[0]),
    "confirm": lambda p: p.confirm("확인", default=True),
    "text": lambda p: p.text("입력", default="기존 값"),
    "secret": lambda p: p.text("토큰", hide=True),
}


@pytest.mark.parametrize("name", ["select", "select_many", "confirm"])
@pytest.mark.parametrize("press", ["\r", " "])
def test_back_item_is_last_choice(keys: PipeInput, name: str, press: str) -> None:
    keys.send_text(UP + press)
    with pytest.raises(GoBack):
        ASK[name](ArrowPrompter())


@pytest.mark.parametrize("name", list(ASK))
@pytest.mark.parametrize("press", [ESC, CTRL_C])
def test_escape_and_ctrl_c_go_back(keys: PipeInput, name: str, press: str) -> None:
    keys.send_text(press)
    with pytest.raises(GoBack):
        ASK[name](ArrowPrompter())


def test_choices_still_return_their_index(keys: PipeInput) -> None:
    prompter = ArrowPrompter()
    keys.send_text(DOWN + "\r")
    assert prompter.select("고르기", ["a", "b"]) == 1
    keys.send_text(DOWN + " \r")
    assert prompter.select_many("고르기", ["a", "b"], defaults=[0]) == [0, 1]
    keys.send_text("\r")
    assert prompter.confirm("확인", default=False) is False
    keys.send_text("a<b\r")
    assert prompter.text("토큰", hide=True) == "a<b"


def test_select_all_shortcut_does_not_return_back_item(keys: PipeInput) -> None:
    keys.send_text("a\r")
    assert ArrowPrompter().select_many("고르기", ["a", "b"]) == [0, 1]


def test_back_item_can_be_hidden(keys: PipeInput) -> None:
    keys.send_text(UP + "\r")
    assert ArrowPrompter(back=False).select("고르기", ["a", "b"]) == 1


def test_number_prompter_goes_back_on_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("typer.prompt", lambda *args, **kwargs: "0")
    with pytest.raises(GoBack):
        TyperPrompter().select("고르기", ["a"])
