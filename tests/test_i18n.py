"""영어 화면과 영어 위키에 한국어가 새지 않고, 쓰던 한국어는 그대로인지 확인한다."""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jinja2
import pytest
from jinja2 import nodes
from typer.testing import CliRunner

import snaky.setup as setup_mod
from snaky import banner, cleanup, cli, i18n
from snaky.config import (
    DatabaseConfig,
    DiscordSpace,
    EmbeddingConfig,
    EndpointConfig,
    McpConfig,
    Settings,
    SpaceConfig,
    load_settings,
)
from snaky.core.doctor import Check
from snaky.core.items import get_items, upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.members import Access
from snaky.core.tables import DIM, wiki_changes
from snaky.core.types import Kind, SourceItemIn
from snaky.i18n import saved_language, use_languages
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.serve.answer import answer_question, format_reply
from snaky.serve.mcp_server import build_server
from snaky.setup_discovery import (
    DiscordApp,
    DiscordChannel,
    DiscordGuild,
    DiscoveryError,
    NotionTarget,
)
from snaky.setup_prompt import GoBack
from snaky.status import StatusItem
from snaky.wiki import worker
from snaky.wiki.batch import BatchPipeline
from snaky.wiki.digest import run_digest
from snaky.wiki.page import history_rows
from snaky.wiki.repo import WikiRepo
from snaky.wiki.validate import validate_page

SRC = Path(i18n.__file__).parent
HANGUL = re.compile("[가-힣]")
SPEC = re.compile(r"%[\d.]*[sdf]")
NOW = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)
# 언어를 고르는 질문은 두 언어를 함께 보여 준다
BOTH = ("Language / 언어", "한국어")


def korean_in(text: str) -> list[str]:
    for allowed in BOTH:
        text = text.replace(allowed, "")
    return [line for line in text.splitlines() if HANGUL.search(line)]


@pytest.fixture
def english() -> None:
    use_languages("en", "en")


# ── 빠진 문구가 없는지 코드 전체를 본다 ─────────────────────────────────


def _docstrings(tree: ast.AST) -> set[int]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, owners) and node.body and isinstance(node.body[0], ast.Expr)
    }


def _literal(node: ast.AST) -> str:
    return "".join(
        part.value
        for part in ast.walk(node)
        if isinstance(part, ast.Constant) and isinstance(part.value, str)
    )


def _sources() -> Iterator[tuple[str, ast.Module]]:
    for path in sorted(SRC.rglob("*.py")):
        # 평가 도구는 저장소에서만 쓰는 개발용이다
        if "eval" not in path.relative_to(SRC).parts:
            yield str(path.relative_to(SRC)), ast.parse(path.read_text(encoding="utf-8"))


def _pairs(tree: ast.Module) -> Iterator[ast.Call]:
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("tr", "tw")
        ):
            yield node


def test_every_korean_text_has_an_english_pair() -> None:
    missing: list[str] = []
    for name, tree in _sources():
        covered = _docstrings(tree)
        for call in _pairs(tree):
            covered |= {id(node) for node in ast.walk(call.args[0])}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in covered
                and HANGUL.search(node.value)
                and node.value not in BOTH
                # 제목은 두 언어를 모두 알아듣는다
                and "|" not in node.value
            ):
                missing.append(f"{name}:{node.lineno} {node.value!r}")
    assert missing == []


def test_pairs_carry_the_same_values() -> None:
    wrong: list[str] = []
    count = 0
    for name, tree in _sources():
        if name == "i18n.py":
            continue  # 받은 이름을 그대로 쓰는 도우미뿐이다
        for call in _pairs(tree):
            if len(call.args) != 2 or call.keywords:
                wrong.append(f"{name}:{call.lineno} 인자는 둘이어야 한다")
                continue
            count += 1
            ko, en = call.args
            if HANGUL.search(_literal(en)):
                wrong.append(f"{name}:{call.lineno} 영어에 한국어가 있다")
            # 로그의 %d·%s는 순서까지 같아야 값이 뒤바뀌지 않는다
            if SPEC.findall(_literal(ko)) != SPEC.findall(_literal(en)):
                wrong.append(f"{name}:{call.lineno} 형식 지정자가 다르다")
            values = [
                sorted(
                    ast.unparse(part)
                    for part in ast.walk(side)
                    if isinstance(part, ast.FormattedValue)
                    and not HANGUL.search(_literal(part.value))
                )
                for side in (ko, en)
            ]
            if values[0] != values[1] and not HANGUL.search(
                "".join(_literal(p.value) for p in ast.walk(ko) if isinstance(p, ast.FormattedValue))
            ):
                wrong.append(f"{name}:{call.lineno} 넣는 값이 다르다: {values}")
    assert wrong == []
    assert count > 400


def _shape(source: str) -> list[str]:
    """지시문이 쓰는 변수와 반복·조건의 순서."""
    tree = jinja2.Environment().parse(source)
    shape: list[str] = []
    for node in tree.find_all((nodes.For, nodes.If, nodes.Getattr, nodes.Name)):
        shape.append(
            f"{type(node).__name__}:{getattr(node, 'name', '') or getattr(node, 'attr', '')}"
        )
    return sorted(shape)


def _ko_prompts() -> list[Path]:
    return [p for p in sorted(SRC.rglob("prompts/*.j2"))]


def test_english_prompts_exist_for_all() -> None:
    assert len(_ko_prompts()) == 7
    assert {p.name for p in SRC.rglob("prompts/en/*.j2")} == {p.name for p in _ko_prompts()}


@pytest.mark.parametrize("path", _ko_prompts(), ids=lambda path: path.name)
def test_english_prompt_matches_the_korean_one(path: Path) -> None:
    ko = path.read_text(encoding="utf-8")
    en = (path.parent / "en" / path.name).read_text(encoding="utf-8")
    assert not HANGUL.search(en)
    assert _shape(ko) == _shape(en)
    assert ("<!-- user -->" in ko) == ("<!-- user -->" in en)
    # LLM이 돌려줄 JSON의 키가 같아야 같은 코드로 읽는다
    keys = [sorted(set(re.findall(r'"(\w+)":', text))) for text in (ko, en)]
    assert keys[0] == keys[1]


# ── 언어 정하기 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"LANG": "ko_KR.UTF-8"}, "ko"),
        ({"LANG": "en_US.UTF-8"}, "en"),
        ({"LANG": "ja_JP.UTF-8"}, "en"),
        ({"LC_ALL": "ko_KR.UTF-8", "LANG": "en_US.UTF-8"}, "ko"),
        ({"LC_ALL": "C.UTF-8", "LANG": "ko_KR.UTF-8"}, "ko"),
        ({"LANG": "C"}, "en"),
        ({}, "en"),
    ],
)
def test_first_language_follows_the_computer(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "platform", "linux")
    assert i18n.computer_language() == expected


def test_mac_without_lang_asks_the_system(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        i18n.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, "ko_KR\n", ""),
    )
    assert i18n.computer_language() == "ko"

    def missing(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(i18n.subprocess, "run", missing)
    assert i18n.computer_language() == "en"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("language: en\nwiki_language: ko\n", "en"),
        ("wiki_language: en\nlanguage: 'ko'\n", "ko"),
        ("wiki_language: en\n", "ko"),
        ("llm: [깨진 파일", "ko"),
    ],
)
def test_saved_language(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, expected: str
) -> None:
    monkeypatch.delenv("SNAKY_LANGUAGE", raising=False)
    monkeypatch.setattr(i18n, "computer_language", lambda: "en")
    config = tmp_path / "snaky.yaml"
    assert saved_language(config) == "en", "처음이면 컴퓨터 언어를 따른다"
    config.write_text(text, encoding="utf-8")
    assert saved_language(config) == expected
    monkeypatch.setenv("SNAKY_LANGUAGE", "en")
    assert saved_language(config) == "en"


def test_settings_made_before_languages_stay_korean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("SNAKY_LANGUAGE", "SNAKY_WIKI_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "snaky.yaml"
    config.write_text(
        "llm: {base_url: 'http://x/v1', model: m}\n"
        "embeddings: {base_url: 'http://x/v1', model: e, dim: 4}\n"
        "database_url: postgresql://x\nwiki_root: /tmp/w\nspaces: {}\nmcp: {space: demo}\n"
    )
    settings = load_settings(config)
    assert (settings.language, settings.wiki_language) == ("ko", "ko")


# ── 영어 화면 ───────────────────────────────────────────────────────────


def _run_cli(tmp_path: Path, *args: str, language: str | None = "en") -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SNAKY_", "LC_", "LANG"))}
    env |= {"SNAKY_HOME": str(tmp_path), "COLUMNS": "200", "LANG": "en_US.UTF-8"}
    if language is not None:
        env["SNAKY_LANGUAGE"] = language
    done = subprocess.run(
        [sys.executable, "-c", "from snaky.cli import app; app()", *args],
        env=env,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    return done.stdout + done.stderr


COMMANDS = [
    (),
    ("setup",),
    ("serve",),
    ("chat",),
    ("team",),
    ("digest",),
    ("reindex",),
    ("delete",),
    ("status",),
    ("doctor",),
    ("eval",),
    ("worker",),
    ("mcp",),
    ("discord",),
    ("wiki",),
    ("wiki", "rebuild"),
    ("wiki", "rollback"),
]


def test_help_is_english_for_every_command(tmp_path: Path) -> None:
    registered = {command.name or command.callback.__name__ for command in cli.app.registered_commands}  # pyright: ignore[reportOptionalMemberAccess]
    assert registered <= {args[0] for args in COMMANDS if args}
    for args in COMMANDS:
        output = _run_cli(tmp_path, *args, "--help")
        assert "Usage" in output
        assert korean_in(output) == [], args


def test_fresh_english_computer_needs_no_setting(tmp_path: Path) -> None:
    assert "not set up yet" in _run_cli(tmp_path, language=None)
    assert korean_in(_run_cli(tmp_path, "status", language=None)) == []
    assert "마법사로" in _run_cli(tmp_path, "setup", "--help", language="ko")


@pytest.mark.parametrize("columns", [40, 60, 100])
def test_english_logo_fits(english: None, columns: int) -> None:
    drawn = banner.render("1.0", columns, 40, color=False)
    assert korean_in(drawn) == []
    boxed = [line for line in drawn.splitlines() if line.startswith(("│", "╭", "╰"))]
    assert {banner.text_width(line) for line in boxed} <= {banner.WIDTH}


def _settings(root: Path, **changes: Any) -> Settings:
    values: dict[str, Any] = {
        "llm": EndpointConfig(base_url="http://127.0.0.1:9/v1", model="m"),
        "embeddings": EmbeddingConfig(base_url="http://127.0.0.1:9/v1", model="e", dim=DIM),
        "database_url": "postgresql+psycopg://snaky:pw@127.0.0.1:9/snaky",
        "wiki_root": root / "wiki",
        "spaces": {"demo": SpaceConfig(discord=DiscordSpace(guild_id=1, channels=["dev"]))},
        "mcp": McpConfig(space="demo", port=9),
        "database": DatabaseConfig(mode="external"),
        "language": "en",
        "wiki_language": "en",
    }
    return Settings(**(values | changes))


@pytest.mark.parametrize("url", ["", "https://wiki.example.com"])
def test_english_server_header(english: None, tmp_path: Path, url: str) -> None:
    settings = _settings(tmp_path, mcp=McpConfig(space="demo", public_url=url))
    access = Access(code="ABCD-EFGH", url=url) if url else None
    header = cli._server_header(settings, access, 100, False)
    assert korean_in(header) == []
    assert "Settings  " in header, "라벨과 값이 붙지 않는다"


def test_english_delete_takes_the_english_word(
    english: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def off(_settings: Settings) -> StatusItem:
        return StatusItem(label="MCP", value="", ok=False)

    removed: list[str] = []
    plan = cleanup.Plan(
        [cleanup.Target("Settings", "file", lambda: removed.append("x"))], ["something"]
    )
    monkeypatch.setattr(cli, "_stdin_is_tty", lambda: True)
    monkeypatch.setattr(cli, "load_settings", lambda: _settings(tmp_path))
    monkeypatch.setattr(cli, "check_mcp", off)
    monkeypatch.setattr(cli.cleanup, "make_plan", lambda _settings: plan)

    refused = CliRunner().invoke(cli.app, ["delete"], input="삭제\n").output
    assert removed == []
    done = CliRunner().invoke(cli.app, ["delete"], input="delete\n").output
    assert removed == ["x"]
    assert korean_in(refused.replace("삭제", "")) == [] and korean_in(done) == []


def test_english_cleanup_plan(
    english: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SNAKY_CONFIG", str(tmp_path / "project" / "snaky.yaml"))
    (tmp_path / "project").mkdir()
    (tmp_path / "project" / "snaky.yaml").write_text("x")
    (tmp_path / "project" / ".env").write_text("x")
    WikiRepo(tmp_path / "wiki" / "demo").ensure_init()
    plan = cleanup.make_plan(_settings(tmp_path))
    text = "\n".join([*(t.label for t in plan.targets), *plan.kept])
    assert "Wiki" in text and korean_in(text) == []


# ── 영어 설정 마법사 ────────────────────────────────────────────────────


class Recorder:
    """물어본 말을 모두 적어 둔다. 답은 순서대로, 다 쓰면 기본값."""

    def __init__(self, selects: list[int] | None = None) -> None:
        self.selects = selects or []
        self.seen: list[str] = []

    def text(self, label: str, default: str = "", hide: bool = False) -> str:
        self.seen.append(label)
        if default:
            return default
        answers = {"address": "http://llm.test/v1", "LLM base_url": "http://llm.test/v1"}
        if label in answers:
            return answers[label]
        return "token" if hide else "https://wiki.example.com"

    def confirm(self, label: str, default: bool = False) -> bool:
        self.seen.append(label)
        return default

    def select(self, label: str, choices: list[str], default: int = 0) -> int:
        self.seen += [label, *choices]
        return self.selects.pop(0) if self.selects else default

    def select_many(
        self, label: str, choices: list[str], defaults: list[int] | None = None
    ) -> list[int]:
        self.seen += [label, *choices]
        if label == "Sources to collect":
            return [0, 1, 2]
        return defaults or [0]


@pytest.fixture
def fake_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SNAKY_HOME", str(tmp_path))
    for name in ("SNAKY_CONFIG", "SNAKY_LANGUAGE", "SNAKY_WIKI_LANGUAGE"):
        monkeypatch.delenv(name, raising=False)

    async def checks(_settings: Settings) -> list[Check]:
        return [Check(name="DB", ok=True, detail="ok")]

    for name, value in {
        "discover_local_servers": list,
        "discover_models": lambda url, key: ["qwen", "bge-m3"],
        "probe_embedding_dim": lambda url, key, model: 4,
        "ensure_postgres": lambda port, password: None,
        "upgrade_database": lambda url: None,
        "discover_github_repos": lambda token: ["team/app"],
        "discover_discord_app": lambda token: DiscordApp(id=3, message_content=False),
        "discover_discord_guilds": lambda token: [DiscordGuild(id=1, name="Team")],
        "discover_discord_channels": lambda token, guild: [DiscordChannel(id=2, name="dev")],
        "discover_notion_targets": lambda token: [
            NotionTarget(id="1" * 32, title="Home", is_database=False),
            NotionTarget(id="2" * 32, title="Meetings", is_database=True),
        ],
        "run_doctor": checks,
        "ollama_installed": lambda: False,
        "ngrok_installed": lambda: False,
        "lan_url": lambda port: None,
    }.items():
        # 이름이 바뀌면 조용히 실제 서버로 가지 않고 여기서 실패한다
        monkeypatch.setattr(setup_mod, name, value)
    return tmp_path


def test_choosing_english_first_makes_the_whole_setup_english(
    fake_setup: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 한국어 컴퓨터에서 영어를 고른 뒤 전체 설정으로 모든 질문을 지난다
    prompter = Recorder([1, 1, 1])

    result = setup_mod.run_setup(prompter)

    start = prompter.seen.index("Language / 언어")
    assert korean_in("\n".join(prompter.seen[start:])) == []
    output = capsys.readouterr().out + setup_mod.format_setup_summary(result)
    # 언어를 고르기 전에 나온 안내 한 줄만 한국어다
    assert len(korean_in(output)) == 1
    settings = load_settings(fake_setup / "snaky.yaml")
    assert (settings.language, settings.wiki_language) == ("en", "en")
    assert len(prompter.seen) > 30


def test_screen_and_wiki_languages_are_separate(fake_setup: Path) -> None:
    setup_mod.run_setup(Recorder([1, 0, 0]))
    settings = load_settings(fake_setup / "snaky.yaml")
    assert (settings.language, settings.wiki_language) == ("en", "ko")
    assert (i18n.screen_language(), i18n.wiki_language()) == ("en", "ko")


@pytest.mark.parametrize("section", setup_mod.SECTION_NAMES)
def test_each_section_is_english(
    fake_setup: Path, capsys: pytest.CaptureFixture[str], section: str
) -> None:
    use_languages("en", "en")
    setup_mod.run_setup(Recorder())
    capsys.readouterr()
    prompter = Recorder()

    setup_mod.run_setup(prompter, section=section)

    assert korean_in("\n".join(prompter.seen) + capsys.readouterr().out) == []


def test_changing_only_the_language_keeps_everything_else(
    fake_setup: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_mod.run_setup(Recorder([0, 0, 0]))
    before = load_settings(fake_setup / "snaky.yaml")

    setup_mod.run_setup(Recorder([1, 1]), section="language")

    after = load_settings(fake_setup / "snaky.yaml")
    assert (after.language, after.wiki_language) == ("en", "en")
    changed = {"language", "wiki_language"}
    assert after.model_dump(exclude=changed) == before.model_dump(exclude=changed)
    assert "snaky wiki rebuild" in capsys.readouterr().out


def test_leaving_without_saving_restores_the_screen(fake_setup: Path) -> None:
    class Leave(Recorder):
        steps = 0

        def select(self, label: str, choices: list[str], default: int = 0) -> int:
            self.steps += 1
            if self.steps == 1:
                return 1
            raise GoBack

    with pytest.raises(GoBack):
        setup_mod.run_setup(Leave())
    assert i18n.screen_language() == "ko"
    assert not (fake_setup / "snaky.yaml").exists()


@pytest.mark.parametrize("token", ["token", ""])
def test_connection_failure_choices_work_in_both_languages(token: str) -> None:
    def refuse(_token: str) -> list[str]:
        raise DiscoveryError("x", status=401)

    class Pick(Recorder):
        def __init__(self, wanted: str) -> None:
            super().__init__()
            self.wanted = wanted

        def text(self, label: str, default: str = "", hide: bool = False) -> str:
            return token

        def select(self, label: str, choices: list[str], default: int = 0) -> int:
            return next(i for i, choice in enumerate(choices) if self.wanted in choice)

    for language, skip, manual in (("ko", "건너뛰기", "확인하지"), ("en", "Skip GitHub", "Skip the")):
        use_languages(language)  # pyright: ignore[reportArgumentType]
        assert setup_mod._connect_source(Pick(skip), "GitHub", "", refuse) is None
        if token:
            assert setup_mod._connect_source(Pick(manual), "GitHub", "", refuse) == (token, None)


# ── 영어 위키 ───────────────────────────────────────────────────────────

DECISION = """---
title: Main DB
type: decision
status: current
updated: 2026-12-15
decided: 2026-12-15
sources: [s1]
---

## {current}

Postgres.[^s1]

## Why

Writes.[^s1]

## {history}

| Date | Decision | Source |
|---|---|---|
| 2026-12-10 | SQLite | [^s1] |
"""


@pytest.mark.parametrize(
    ("current", "history"), [("Current decision", "History"), ("현재 결정", "이력")]
)
def test_decision_pages_are_valid_in_either_language(current: str, history: str) -> None:
    text = DECISION.format(current=current, history=history)
    for language in i18n.LANGUAGES:
        use_languages(wiki=language)
        assert validate_page(text, "decisions/main-db", {1}, set(), None) == []


def test_history_survives_a_language_change(english: None) -> None:
    old = DECISION.format(current="현재 결정", history="이력")
    kept = DECISION.format(current="Current decision", history="History")
    assert history_rows(old) == history_rows(kept) != []
    assert validate_page(kept, "decisions/main-db", {1}, set(), old) == []
    lost = validate_page(kept.replace("SQLite", "MySQL"), "decisions/main-db", {1}, set(), old)
    assert len(lost) == 1 and korean_in(lost[0]) == []


def test_untouched_rules_follow_the_language_but_edited_ones_stay(tmp_path: Path) -> None:
    repo = WikiRepo(tmp_path / "demo")
    repo.ensure_init()
    assert "한국어로 쓴다" in (repo.read("SCHEMA") or "")
    use_languages(wiki="en")
    repo.ensure_init()
    assert korean_in(repo.read("SCHEMA") or "") == []
    repo.write("SCHEMA", "우리 팀 규칙")
    use_languages(wiki="ko")
    repo.ensure_init()
    assert repo.read("SCHEMA") == "우리 팀 규칙"


def _record(number: int, **changes: Any) -> SourceItemIn:
    values: dict[str, Any] = {
        "space": "demo",
        "source": "notion",
        "kind": Kind.PAGE,
        "external_id": f"p{number}",
        "url": f"https://notion.test/{number}",
        "author": "alice",
        "created_at": NOW,
        "updated_at": NOW,
        "title": f"Vendor {number}",
        "content": "Uses Postgres.",
        "metadata": {"properties": {"Replied": True}},
    }
    return SourceItemIn(**(values | changes))


async def test_english_wiki_from_records_to_answer(
    english: None, db: Any, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """수집한 기록이 위키와 답변이 되기까지 LLM이 보는 글과 남는 글이 모두 영어다."""
    from snaky.wiki.episodes import touch_episode

    caplog.set_level("DEBUG", logger="snaky")
    for number in range(5):
        item, _ = await upsert_item(db, _record(number))
        await touch_episode(db, item, "backfill", NOW, ready_now=True)
    for number, text in enumerate(["Shall we use Postgres?", "Yes, go"], start=1):
        await upsert_item(
            db,
            _record(
                100 + number,
                source="discord",
                kind=Kind.MESSAGE,
                external_id=f"10/{number}",
                title=None,
                content=text,
                metadata={
                    "channel_id": 10,
                    "channel_name": "dev",
                    "thread_id": 7 if number == 2 else None,
                    "reply_to": 1 if number == 2 else None,
                    "attachments": [["a.png", "u"]] if number == 1 else [],
                },
            ),
        )
    await db.commit()
    plans = rewrites = 0

    def reply(system: str, user: str) -> str:
        nonlocal plans, rewrites
        if '"topics":' in user:
            ids = [int(i) for i in re.findall(r"^\[(\d+)\]", user, re.MULTILINE)]
            topic = {
                "title": "Database",
                "summary": "Use Postgres.",
                "flow": ["alice asked"],
                "decisions": ["Postgres"],
                "reasons": ["writes"],
                "todos": ["alice: set it up"],
                "message_ids": ids,
            }
            return json.dumps({"topics": [topic]})
        ids = [int(i) for i in re.findall(r"^\[s(\d+)\]", user, re.MULTILINE)]
        if "Extraction JSON" in user:
            claim = {"text": "Postgres", "source_ids": ids}
            target = {"path": "topics/storage", "reason": "new topic"}
            return json.dumps({"facts": [claim], "decisions": [], "targets": [target]})
        if "PageDraft JSON" in user:
            rewrites += 1
            body = f"Postgres.[^s{ids[0]}]" + (" [[topics/nope]]" if rewrites == 1 else "")
            head = "---\ntitle: Storage\ntype: topic\nupdated: 2026-12-15\nsources: []\n---\n\n"
            return json.dumps({"content": head + body, "summary": "Where data lives"})
        if '"pages":' in user:
            plans += 1
            # 첫 계획은 틀리게 내서 오류 안내도 영어인지 본다
            paths = ["wrong/a"] if plans == 1 else ["decisions/main-db"]
            return json.dumps({"pages": [{"path": p, "source_ids": ids[:4]} for p in paths]})
        if '"omitted":' in user:
            content = DECISION.format(current="Current decision", history="History")
            content = content.replace("[^s1]", "".join(f"[^s{i}]" for i in ids))
            return json.dumps({"content": content, "summary": "The main DB"})
        return json.dumps({"answer": "Postgres.", "citations": [1], "confident": True})

    llm = FakeLLM(reply, dim=DIM)
    indexer, searcher = Indexer(db.engine, llm), Searcher(db.engine, llm)
    config = DiscordSpace(guild_id=1, channels=["dev"])

    await run_digest(db.engine, llm, indexer, "demo", config, everything=True)
    pipeline = BatchPipeline(db.engine, llm, searcher, indexer, tmp_path)
    assert await worker.consume_once(db.engine, pipeline) is True
    assert await worker.consume_batch(db.engine, pipeline) is True
    repo = WikiRepo(tmp_path / "demo")
    result = await answer_question(db.engine, llm, searcher, repo, "demo", "Which DB?")

    assert repo.list_pages() == ["decisions/main-db", "overview", "topics/storage"]
    assert (plans, rewrites) == (2, 2), "틀린 답을 고치라는 안내도 지나간다"
    for system, user in llm.calls:
        assert korean_in(system + user) == []
    for path in ["SCHEMA", "index", "log", *repo.list_pages()]:
        assert korean_in(repo.read(path) or "") == [], path
    assert korean_in(repo._git("log", "--format=%B")) == []
    reasons = (await db.execute(wiki_changes.select())).mappings().all()
    assert reasons and all(korean_in(row["reason"]) == [] for row in reasons)
    assert korean_in(format_reply(result)) == []
    assert korean_in(caplog.text) == []
    digest = (await searcher.search("demo", "Database", "sources", limit=10))[0]
    (stored,) = await get_items(db, [int(digest.ref[1:])])
    assert stored.kind == Kind.DIGEST and korean_in(stored.content) == []

    nothing = FakeLLM(
        lambda system, user: json.dumps({"answer": "", "citations": [], "confident": False}), dim=DIM
    )
    unknown = await answer_question(db.engine, nothing, searcher, repo, "demo", "Lunch?")
    assert korean_in(format_reply(unknown)) == []


async def test_english_mcp_tools(english: None, db: Any, tmp_path: Path) -> None:
    server = build_server(_settings(tmp_path), db.engine, FakeLLM([], dim=DIM))
    listed = await server.list_tools()
    assert len(listed) == 5
    assert all(tool.description and korean_in(tool.description) == [] for tool in listed)
    assert korean_in(server.instructions or "") == []
    for name, args in (
        ("read_page", {"path": "nope"}),
        ("get_source", {"id": "x"}),
        ("get_source", {"id": "s999"}),
        ("index", {}),
    ):
        assert korean_in(str(await server.call_tool(name, args))) == [], name


@pytest.mark.parametrize("values", [{"expired": True}, {"error": "x"}])
def test_signin_page_follows_the_screen_language(values: dict[str, Any]) -> None:
    template = jinja2.Environment(
        loader=jinja2.PackageLoader("snaky.serve", "pages"), autoescape=True
    ).get_template("connect.html")
    given = {"app": "<b>App</b>", "key": "k", "destination": "this computer", **values}
    for language, title in (("en", "Connect to snaky"), ("ko", "snaky에 연결")):
        use_languages(language)  # pyright: ignore[reportArgumentType]
        page = template.render(tr=i18n.tr, lang=i18n.screen_language(), **given)
        assert f'lang="{language}"' in page and title in page
        assert "<b>App</b>" not in page, "앱 이름은 그대로 HTML이 되면 안 된다"
        if language == "en":
            css = page.index("</style>")
            assert korean_in(page[css:]) == []
