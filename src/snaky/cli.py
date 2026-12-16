import asyncio
import hashlib
import shutil
import signal
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import typer
from click.exceptions import Abort as ClickAbort

from snaky import cleanup
from snaky.banner import ACCENT, DIM, WIDTH, open_screen, paint, text_width
from snaky.config import Settings, load_settings, resolve_config_path
from snaky.core.db import make_engine
from snaky.core.doctor import run_doctor
from snaky.core.members import Access
from snaky.core.migrate import upgrade_database
from snaky.core.postgres import ensure_postgres, password_from_url
from snaky.core.tables import use_embedding_dim
from snaky.eval.questions import load_questions
from snaky.eval.runner import (
    DEFAULT_MCP_COMMAND,
    resolve_snippets,
    run_bot_path,
    run_mcp_path,
    write_report,
)
from snaky.eval.scoring import Report, score
from snaky.i18n import saved_language, tr, use_languages
from snaky.log import configure_logging
from snaky.progress import pad, rule, use_color
from snaky.progress import status as progress
from snaky.serve.chat import run_chat
from snaky.serve.discord_app import run_discord
from snaky.serve.mcp_server import serve_mcp
from snaky.serve.share import local_url, team_address, uses_code
from snaky.serve.supervisor import ensure_mcp_port_available, serve_all
from snaky.setup import (
    SECTION_NAMES,
    SetupError,
    SetupResult,
    format_setup_summary,
    run_setup,
)
from snaky.setup_prompt import GoBack, default_prompter
from snaky.status import check_mcp, collect_status
from snaky.team import invite_lines, open_access, team_screen

# 도움말은 명령을 정의할 때 정해지므로 설정을 읽기 전에 언어부터 고른다
use_languages(saved_language(resolve_config_path()))

app = typer.Typer(
    invoke_without_command=True,
    help=tr("snaky — 팀 지식 위키와 Discord 봇", "snaky: a team wiki and Discord bot"),
)


def _metric_labels() -> dict[str, str]:
    return {
        "accuracy": tr("정답률", "accuracy"),
        "citation_accuracy": tr("근거 정확도", "citation accuracy"),
        "reversed_latest": tr("뒤집힌 결정", "reversed decisions"),
        "unknown_accuracy": tr("모름 정확도", "unknown accuracy"),
        "fabrication": tr("지어냄", "fabrication"),
        "median_seconds": tr("응답 시간 중앙값", "median response time"),
    }


def _git_commit() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.strip() or "unknown"


def _prompt_sha() -> str:
    path = Path("src/snaky/serve/prompts/answer.j2")
    if not path.exists():
        return tr("없음", "none")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _eval_meta(settings: Settings) -> dict[str, str]:
    return {
        "model": settings.llm.model,
        "commit": _git_commit(),
        "prompt_sha": _prompt_sha(),
    }


def _not_implemented(name: str) -> None:
    typer.echo(tr(f"{name}: 아직 구현되지 않음", f"{name}: not implemented yet"))


def _version() -> str:
    try:
        return metadata.version("snaky")
    except metadata.PackageNotFoundError:
        return "0.1.0"


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"snaky {_version()}")
        raise typer.Exit()


def _stdin_is_tty() -> bool:
    return bool(sys.stdin.isatty())


def _load_settings_or_exit() -> Settings:
    try:
        settings = load_settings()
    except Exception as exc:
        typer.echo(
            tr(
                f"설정을 읽지 못했다: {exc}",
                f"Could not read the settings: {exc}",
            ),
            err=True,
        )
        typer.echo(
            tr(
                "힌트: `snaky setup`으로 설정을 만들거나 snaky.example.yaml을 참고하세요.",
                "Hint: create them with `snaky setup`, or see snaky.example.yaml.",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc
    use_embedding_dim(settings.embeddings.dim)
    use_languages(settings.language, settings.wiki_language)
    return settings


def _run_setup(section: str | None = None) -> SetupResult:
    try:
        result = run_setup(section=section)
    except (KeyboardInterrupt, ClickAbort, typer.Abort):
        typer.echo(tr("설정이 취소되었습니다.", "Setup cancelled."), err=True)
        raise typer.Exit(1) from None
    except SetupError as exc:
        typer.echo(tr(f"setup 실패: {exc}", f"Setup failed: {exc}"), err=True)
        raise typer.Exit(1) from exc
    typer.echo("")
    typer.echo(format_setup_summary(result))
    return result


def _source_names(settings: Settings) -> str:
    names: list[str] = []
    for config in settings.spaces.values():
        if config.github is not None:
            names.append("github")
        if config.discord is not None:
            names.append("discord")
        if config.notion is not None:
            names.append("notion")
    unique = list(dict.fromkeys(names))
    return ", ".join(unique) if unique else tr("없음", "none")


_SOURCE_LABELS = {"github": "GitHub", "discord": "Discord", "notion": "Notion"}


def _short_path(path: Path) -> str:
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def _server_header(
    settings: Settings, access: Access | None, columns: int, color: bool
) -> str:
    """터미널에서 서버를 켤 때 보여 주는 안내."""
    width = min(columns, WIDTH)
    title, hint = tr("snaky 실행 중", "snaky is running"), tr("Ctrl+C로 종료", "Ctrl+C to stop")
    gap = width - 4 - text_width(title) - text_width(hint)
    head = f"  {paint('●', ACCENT, color=color)} {paint(title, ACCENT, True, color)}"
    if gap >= 2:
        head += " " * gap + paint(hint, DIM, color=color)
    names = _source_names(settings).split(", ")
    facts = [
        ("MCP", f"{settings.mcp.public_url or local_url(settings.mcp)}/mcp"),
        (tr("소스", "Sources"), " · ".join(_SOURCE_LABELS.get(name, name) for name in names)),
        ("DB", settings.database.mode),
        (tr("설정", "Settings"), _short_path(resolve_config_path())),
    ]
    if len(settings.spaces) > 1:
        facts.insert(1, ("space", settings.mcp.space))
    if not settings.mcp.public_url:
        facts.append(
            (
                tr("팀원", "Team"),
                tr(
                    "아직 이 컴퓨터에서만 (메뉴의 '팀원'에서 열기)",
                    "this computer only for now (open it under 'Team' in the menu)",
                ),
            )
        )
    elif access is None:
        facts.append(
            (
                tr("팀원", "Team"),
                tr(
                    "등록 명령은 메뉴의 '팀원'에서",
                    "find the command under 'Team' in the menu",
                ),
            )
        )
    label_width = max(8, *(text_width(name) + 2 for name, _ in facts))
    lines = [head, ""]
    lines += [f"    {paint(pad(name, label_width), DIM, color=color)}{value}" for name, value in facts]
    if access is not None:
        lines += ["", rule(tr("팀원에게 보내기", "Send to your teammates"), columns, color)]
        # 복사하기 쉽게 명령은 줄여 쓰지 않고 한 줄로 둔다
        lines += [
            f"    {line}" for line in invite_lines(settings, settings.mcp.public_url, access.code)
        ]
    return "\n".join([*lines, "", rule(tr("기록", "Activity"), columns, color)])


def _print_banner(settings: Settings, access: Access | None) -> None:
    if sys.stdout.isatty():
        columns = shutil.get_terminal_size().columns - 1
        typer.echo(_server_header(settings, access, columns, use_color()))
        return
    typer.echo(
        tr(
            f"snaky 서버를 시작합니다 (space: {settings.mcp.space}, "
            f"소스: {_source_names(settings)}, "
            f"MCP: {settings.mcp.public_url or local_url(settings.mcp)}/mcp, "
            f"DB: {settings.database.mode}, "
            f"설정: {resolve_config_path()})",
            f"Starting the snaky server (space: {settings.mcp.space}, "
            f"sources: {_source_names(settings)}, "
            f"MCP: {settings.mcp.public_url or local_url(settings.mcp)}/mcp, "
            f"DB: {settings.database.mode}, "
            f"settings: {resolve_config_path()})",
        )
    )


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        help=tr("버전을 출력하고 종료한다.", "Show the version and exit."),
        is_eager=True,
        callback=_version_callback,
    ),
) -> None:
    if ctx.invoked_subcommand is not None:
        return
    configured = resolve_config_path().exists()
    if not _stdin_is_tty():
        # systemd·Docker처럼 물어볼 사람이 없으면 바로 서빙한다
        if configured:
            serve()
            return
        typer.echo(
            tr(
                "snaky 설정이 없습니다. `snaky setup`을 실행하세요.",
                "snaky is not set up yet. Run `snaky setup`.",
            ),
            err=True,
        )
        raise typer.Exit(1)
    open_screen(_version())
    while True:
        if configured:
            try:
                choice = default_prompter(back=False).select(
                    tr("무엇을 할까요?", "What would you like to do?"),
                    [
                        tr(
                            "서버 시작",
                            "Start server",
                        ),
                        tr("채팅", "Chat"),
                        tr("팀원", "Team"),
                        tr(
                            "설정 바꾸기",
                            "Change settings",
                        ),
                        tr(
                            "종료",
                            "Quit",
                        ),
                    ],
                )
            except (GoBack, KeyboardInterrupt, ClickAbort, typer.Abort):
                return
            if choice == 4:
                return
            if choice == 0:
                _start_server()
                return
            if choice == 1:
                _start_chat()
                continue
            if choice == 2:
                _open_team()
                continue
        try:
            result = _run_setup()
        except GoBack:
            if configured:
                continue
            typer.echo(tr("저장하지 않고 끝냅니다.", "Nothing was saved."))
            return
        break
    if not all(check.ok for check in result.checks):
        return
    try:
        start = default_prompter(back=False).confirm(
            tr(
                "지금 서버를 시작할까요?",
                "Start the server now?",
            ),
            default=True,
        )
    except (GoBack, KeyboardInterrupt, ClickAbort, typer.Abort):
        return
    if start:
        _start_server()


@app.command(
    help=tr(
        "대화형 setup 마법사로 설정을 만들거나 다시 설정한다.",
        "Create or change the settings with the setup wizard.",
    )
)
def setup(
    section: str | None = typer.Argument(
        None,
        help=tr(
            f"이 항목만 다시 설정한다: {', '.join(SECTION_NAMES)}",
            f"Set up only this part again: {', '.join(SECTION_NAMES)}",
        ),
    ),
) -> None:
    open_screen(_version())
    try:
        _run_setup(section)
    except GoBack:
        typer.echo(tr("저장하지 않고 끝냅니다.", "Nothing was saved."))


@app.command(
    help=tr(
        "worker·MCP·Discord 봇을 함께 실행한다.",
        "Run the worker, MCP server, and Discord bot together.",
    )
)
def serve() -> None:
    _start_server()


@app.command(
    help=tr(
        "모아 둔 기록에 묻고 근거와 함께 답을 받는다.",
        "Ask about your records and get answers with sources.",
    )
)
def chat() -> None:
    if not _stdin_is_tty():
        typer.echo(
            tr(
                "채팅은 터미널에서만 쓸 수 있습니다.",
                "Chat only works in a terminal.",
            ),
            err=True,
        )
        raise typer.Exit(1)
    open_screen(_version())
    _start_chat()


def _prepare_database(settings: Settings) -> None:
    if settings.database.mode == "docker":
        ensure_postgres(
            settings.database.port,
            password_from_url(settings.database_url),
        )
    upgrade_database(settings.database_url)


def _start_chat() -> None:
    settings = _load_settings_or_exit()
    configure_logging()
    try:
        _prepare_database(settings)
        _check_vectors(settings)
        asyncio.run(run_chat(settings))
    except (KeyboardInterrupt, ClickAbort):
        return
    except Exception as exc:
        typer.echo(
            tr(
                f"채팅을 시작하지 못했다: {exc}",
                f"Could not start the chat: {exc}",
            ),
            err=True,
        )
        typer.echo(
            tr(
                "힌트: `snaky doctor`로 상태를 확인하세요.",
                "Hint: check the status with `snaky doctor`.",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc


def _open_team() -> None:
    while True:
        settings = _load_settings_or_exit()
        try:
            _prepare_database(settings)
            change = team_screen(settings, default_prompter())
        except Exception as exc:
            typer.echo(
                tr(
                    f"팀원 화면을 열지 못했다: {exc}",
                    f"Could not open the team screen: {exc}",
                ),
                err=True,
            )
            typer.echo(
                tr(
                    "힌트: `snaky doctor`로 DB 상태를 확인하세요.",
                    "Hint: check the database with `snaky doctor`.",
                ),
                err=True,
            )
            raise typer.Exit(1) from exc
        if not change:
            return
        try:
            _run_setup("team")
        except GoBack:
            continue


@app.command(
    help=tr(
        "팀원에게 보낼 등록 명령과 코드를 보고, 연결을 끊는다.",
        "See the command and code for teammates, or disconnect them.",
    )
)
def team() -> None:
    if not _stdin_is_tty():
        typer.echo(
            tr(
                "팀원 화면은 터미널에서만 쓸 수 있습니다.",
                "The team screen only works in a terminal.",
            ),
            err=True,
        )
        raise typer.Exit(1)
    open_screen(_version())
    _open_team()


def _access(settings: Settings) -> Access | None:
    """팀 코드로 들어오는 주소일 때만 코드를 준비한다."""
    url = settings.mcp.public_url
    return open_access(settings) if url and uses_code(url) else None


def _start_server() -> None:
    settings = _load_settings_or_exit()
    open_screen(_version(), server=True)
    configure_logging(
        only_space=next(iter(settings.spaces)) if len(settings.spaces) == 1 else None
    )
    try:
        _prepare_database(settings)
        _check_vectors(settings)
        ensure_mcp_port_available(settings.mcp.host, settings.mcp.port)
        if settings.mcp.tunnel == "ngrok":
            progress.update("ngrok", tr("팀 주소를 여는 중", "opening the team address"))
        with team_address(settings) as settings:
            progress.clear("ngrok")
            _print_banner(settings, _access(settings))
            asyncio.run(serve_all(settings))
    except (KeyboardInterrupt, ClickAbort):
        return
    except Exception as exc:
        typer.echo(
            tr(
                f"서버를 시작하지 못했다: {exc}",
                f"Could not start the server: {exc}",
            ),
            err=True,
        )
        typer.echo(
            tr(
                "힌트: `snaky doctor`로 상태를 확인하고 DB·포트·설정 문제를 해결한 뒤 다시 실행하세요.",
                "Hint: run `snaky doctor`, fix the database, port, or settings, then try again.",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc


@app.command(
    help=tr(
        "설정·DB·LLM 연결 상태를 점검한다.",
        "Check the settings, database, and LLM connections.",
    )
)
def doctor() -> None:
    settings = _load_settings_or_exit()

    checks = asyncio.run(run_doctor(settings))
    name_width = max(len(check.name) for check in checks)
    for check in checks:
        status = "OK  " if check.ok else "FAIL"
        typer.echo(f"{status}  {check.name:<{name_width}}  {check.detail}")
    if not all(check.ok for check in checks):
        raise typer.Exit(1)


@app.command(
    help=tr(
        "설정·DB·MCP·작업 큐의 로컬 상태를 요약한다.",
        "Summarize the settings, database, MCP, and queue.",
    )
)
def status() -> None:
    settings = _load_settings_or_exit()
    typer.echo(tr(f"설정: {resolve_config_path()}", f"Settings: {resolve_config_path()}"))
    typer.echo(f"space: {settings.mcp.space}")
    typer.echo(tr(f"소스: {_source_names(settings)}", f"Sources: {_source_names(settings)}"))
    for item in asyncio.run(collect_status(settings)):
        typer.echo(f"{item.label}: {item.value}")


def _exit_if_serving(settings: Settings) -> None:
    if asyncio.run(check_mcp(settings)).ok:
        typer.echo(
            tr(
                "snaky 서버가 켜져 있습니다. Ctrl+C로 끈 뒤 다시 실행하세요.",
                "The snaky server is running. Stop it with Ctrl+C, then try again.",
            ),
            err=True,
        )
        raise typer.Exit(1)


def _check_vectors(settings: Settings) -> None:
    """모델을 바꿔 벡터 길이가 달라졌으면 저장할 때마다 실패하므로 켜기 전에 알린다."""
    from snaky.search.indexer import stored_dim

    async def read() -> int:
        engine = make_engine(settings.database_url)
        try:
            async with engine.connect() as conn:
                return await stored_dim(conn)
        finally:
            await engine.dispose()

    stored = asyncio.run(read())
    if stored != settings.embeddings.dim:
        raise RuntimeError(
            tr(
                f"임베딩 모델의 벡터 길이가 바뀌었습니다 ({stored} → {settings.embeddings.dim}). "
                "`snaky reindex`를 먼저 실행하세요.",
                f"The embedding model now returns vectors of a different length ({stored} → {settings.embeddings.dim}). "
                "Run `snaky reindex` first.",
            )
        )


@app.command(
    help=tr(
        "모아 둔 Discord 대화를 지금 주제별로 정리해 검색과 위키에 넣는다.",
        "Digest new Discord messages now for search and the wiki.",
    )
)
def digest() -> None:
    settings = _load_settings_or_exit()
    sources = {
        name: config.discord
        for name, config in settings.spaces.items()
        if config.discord is not None
    }
    if not sources:
        typer.echo(
            tr(
                "Discord가 설정돼 있지 않습니다. `snaky setup discord`로 연결하세요.",
                "Discord is not set up. Connect it with `snaky setup discord`.",
            ),
            err=True,
        )
        raise typer.Exit(1)

    from snaky.core.llm import LLMClient
    from snaky.search.indexer import Indexer
    from snaky.wiki.digest import ChannelResult, run_digest

    async def run() -> list[ChannelResult]:
        engine = make_engine(settings.database_url)
        llm = LLMClient(settings.llm, settings.embeddings)
        indexer = Indexer(engine, llm)
        try:
            return [
                result
                for name, source in sources.items()
                for result in await run_digest(
                    engine, llm, indexer, name, source, everything=True
                )
            ]
        finally:
            await llm.aclose()
            await engine.dispose()

    configure_logging()
    serving = asyncio.run(check_mcp(settings)).ok
    if not serving:
        typer.echo(
            tr(
                "서버가 꺼져 있어, 마지막으로 켰을 때까지 받은 대화만 정리합니다.",
                "The server is off, so this only covers messages received while it was last running.",
            )
        )
    try:
        _prepare_database(settings)
        _check_vectors(settings)
        results = asyncio.run(run())
    except (KeyboardInterrupt, ClickAbort):
        typer.echo(
            tr(
                "멈췄습니다. 정리하지 못한 대화는 다음에 다시 합니다.",
                "Stopped. Remaining messages will be digested next time.",
            )
        )
        raise typer.Exit(1) from None
    except Exception as exc:
        typer.echo(
            tr(
                f"대화를 정리하지 못했습니다: {exc}",
                f"Could not digest the messages: {exc}",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc
    if not results:
        typer.echo(tr("새로 정리할 대화가 없습니다.", "No new messages to digest."))
        return
    for result in results:
        mark = "✗" if result.error else "✓"
        typer.echo(
            tr(
                f"{mark} #{result.channel}  메시지 {result.messages:,}건 → 주제 {result.topics:,}개",
                f"{mark} #{result.channel}  {result.messages:,} messages → {result.topics:,} topics",
            )
        )
        if result.error:
            typer.echo(
                tr(
                    f"  남은 대화는 다음에 다시 합니다: {result.error}",
                    f"  Remaining messages will be retried next time: {result.error}",
                )
            )
    if not serving and any(result.topics for result in results):
        typer.echo(
            tr(
                "위키에는 `snaky`로 서버를 켜면 씁니다.",
                "Start the server with `snaky` to add them to the wiki.",
            )
        )
    if any(result.error for result in results):
        raise typer.Exit(1)


@app.command(
    help=tr(
        "기록과 위키를 다시 나누고 임베딩한다. 임베딩 모델을 바꾼 뒤에도 쓴다.",
        "Split and embed all records and wiki pages again. Run it after changing the embedding model.",
    )
)
def reindex() -> None:
    settings = _load_settings_or_exit()
    _exit_if_serving(settings)

    from snaky.core.llm import LLMClient
    from snaky.search.indexer import Indexer
    from snaky.wiki.repo import WikiRepo

    async def run() -> tuple[int, int]:
        engine = make_engine(settings.database_url)
        llm = LLMClient(settings.llm, settings.embeddings)
        wikis = {path.name: WikiRepo(path) for path in cleanup.find_wikis(settings.wiki_root)}
        try:
            return await Indexer(engine, llm).reindex(
                wikis,
                settings.embeddings.dim,
                lambda done, total: progress.update(
                    tr("검색", "Search"),
                    tr(
                        "임베딩하는 중",
                        "embedding",
                    ),
                    done,
                    total,
                ),
            )
        finally:
            progress.clear(tr("검색", "Search"))
            await llm.aclose()
            await engine.dispose()

    configure_logging()
    typer.echo(
        tr(
            f"{settings.embeddings.model}로 다시 색인합니다.",
            f"Rebuilding the search index with {settings.embeddings.model}.",
        )
    )
    try:
        _prepare_database(settings)
        total, skipped = asyncio.run(run())
    except (KeyboardInterrupt, ClickAbort):
        typer.echo(
            tr(
                "멈췄습니다. 남은 임베딩은 서버를 켜면 이어서 채웁니다.",
                "Stopped. The server will finish the remaining embeddings when you start it.",
            )
        )
        raise typer.Exit(1) from None
    except Exception as exc:
        typer.echo(
            tr(
                f"다시 색인하지 못했습니다: {exc}",
                f"Could not rebuild the search index: {exc}",
            ),
            err=True,
        )
        typer.echo(
            tr(
                "힌트: 임베딩 서버가 켜져 있는지 `snaky doctor`로 확인한 뒤 다시 실행하세요.",
                "Hint: check that the embedding server is running with `snaky doctor`, then try again.",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc
    typer.echo(tr(f"✓ 조각 {total:,}개를 다시 색인했습니다", f"✓ Indexed {total:,} chunks"))
    if skipped:
        typer.echo(
            tr(
                f"! {skipped:,}개는 임베딩하지 못해 낱말 검색에만 나옵니다",
                f"! Could not embed {skipped:,} of them, so they only show up in keyword search",
            )
        )


@app.command(
    help=tr(
        "snaky가 이 컴퓨터에 만든 DB·위키·설정을 모두 지운다.",
        "Delete the database, wiki, and settings snaky made on this computer.",
    )
)
def delete() -> None:
    if not _stdin_is_tty():
        typer.echo(
            tr(
                "삭제는 터미널에서만 할 수 있습니다.",
                "Delete only works in a terminal.",
            ),
            err=True,
        )
        raise typer.Exit(1)
    try:
        settings = load_settings()
    except Exception:  # noqa: BLE001 — 설정이 깨졌어도 지울 수 있어야 한다
        settings = None
    if settings is not None:
        _exit_if_serving(settings)
    try:
        plan = cleanup.make_plan(settings)
    except Exception as exc:
        typer.echo(
            tr(
                f"지울 것을 확인하지 못해 아무것도 지우지 않았습니다: {exc}",
                f"Could not check what to delete, so nothing was deleted: {exc}",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc

    kept = tr("남김", "Kept")
    labels = [target.label for target in plan.targets] + [kept]
    label_width = max(text_width(label) for label in labels) + 2
    if not plan.targets:
        typer.echo(tr("지울 것이 없습니다.", "Nothing to delete."))
    else:
        typer.echo(
            tr(
                "아래를 지웁니다. 되돌릴 수 없습니다.\n",
                "This will be deleted. You cannot undo it.\n",
            )
        )
        for target in plan.targets:
            typer.echo(f"  {pad(target.label, label_width)}{target.detail}")
    for note in plan.kept:
        typer.echo(f"  {pad(kept, label_width)}{note}")
    if not plan.targets:
        return

    typer.echo("")
    try:
        answer = typer.prompt(
            tr(
                "지우려면 '삭제'를 입력하세요",
                "Type 'delete' to confirm",
            ),
            default="",
            show_default=False,
        )
    except (KeyboardInterrupt, ClickAbort, typer.Abort):
        answer = ""
    if answer.strip() != tr("삭제", "delete"):
        typer.echo(tr("아무것도 지우지 않았습니다.", "Nothing was deleted."))
        return
    for target in plan.targets:
        try:
            target.remove()
        except Exception as exc:
            typer.echo(
                tr(
                    f"✗ {target.label}을(를) 지우지 못해 멈췄습니다: {exc}",
                    f"✗ Stopped, could not delete {target.label}: {exc}",
                ),
                err=True,
            )
            typer.echo(
                tr(
                    "해결한 뒤 `snaky delete`를 다시 실행하세요.",
                    "Fix the problem, then run `snaky delete` again.",
                ),
                err=True,
            )
            raise typer.Exit(1) from exc
        typer.echo(tr(f"✓ {target.label} 삭제", f"✓ Deleted {target.label}"))
    typer.echo(
        tr(
            "\n프로그램까지 지우려면: uv tool uninstall snaky",
            "\nTo remove the program too: uv tool uninstall snaky",
        )
    )


@app.command(
    help=tr(
        "GitHub·Notion 수집 워커를 실행한다.",
        "Run the worker that collects from GitHub and Notion.",
    )
)
def worker() -> None:
    settings = _load_settings_or_exit()
    configure_logging()

    from snaky.wiki.worker import run_worker  # pyright: ignore[reportAttributeAccessIssue]

    async def run() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await run_worker(settings, stop)

    asyncio.run(run())


@app.command(
    help=tr(
        "MCP 서버를 실행한다.",
        "Run the MCP server.",
    )
)
def mcp() -> None:
    settings = _load_settings_or_exit()
    configure_logging()

    with team_address(settings) as settings:
        _access(settings)
        asyncio.run(serve_mcp(settings))


@app.command(
    help=tr(
        "Discord 봇을 실행한다.",
        "Run the Discord bot.",
    )
)
def discord() -> None:
    settings = _load_settings_or_exit()
    configure_logging()

    asyncio.run(run_discord(settings))


@app.command(
    help=tr(
        "평가 세트를 실행한다.",
        "Run the evaluation set.",
    )
)
def eval(
    space: str = typer.Option("demo", help=tr("평가할 space", "space to evaluate")),
    path: str = typer.Option("mcp", help="mcp | bot | all"),
) -> None:
    if path not in ("mcp", "bot", "all"):
        typer.echo(
            tr(
                f"알 수 없는 경로: {path} (mcp|bot|all 중 하나)",
                f"Unknown path: {path} (use mcp, bot, or all)",
            ),
            err=True,
        )
        raise typer.Exit(1)
    settings = _load_settings_or_exit()
    configure_logging()

    questions = load_questions(Path("eval/questions.yaml"))
    meta = _eval_meta(settings)

    async def run() -> Report:
        engine = make_engine(settings.database_url)
        try:
            async with engine.connect() as conn:
                snippet_ids = await resolve_snippets(conn, space, questions)
                answers = []
                if path in ("mcp", "all"):
                    answers.extend(
                        await run_mcp_path(questions, DEFAULT_MCP_COMMAND, conn=conn)
                    )
                if path in ("bot", "all"):
                    answers.extend(
                        await run_bot_path(settings, questions, space=space)
                    )
        finally:
            await engine.dispose()
        return score(questions, answers, snippet_ids)

    report = asyncio.run(run())
    out_path = write_report(report, meta, Path("eval/results"))
    passed = report.passed()

    typer.echo(tr(f"결과 파일: {out_path}", f"Report: {out_path}"))
    for key, label in _metric_labels().items():
        status = tr("통과", "pass") if passed[key] else tr("미달", "fail")
        typer.echo(f"{status}  {label}: {getattr(report, key)}")


wiki_app = typer.Typer(help=tr("위키 관련 작업을 수행한다.", "Work with the wiki."))
app.add_typer(wiki_app, name="wiki")


@wiki_app.command(
    "rollback",
    help=tr(
        "위키를 지정한 커밋으로 되돌리고 이후 에피소드를 다시 대기열에 넣는다.",
        "Roll the wiki back to a commit and queue the later records again.",
    ),
)
def wiki_rollback(
    space: str = typer.Argument(..., help=tr("대상 space", "Target space")),
    sha: str = typer.Argument(..., help=tr("되돌릴 커밋 sha", "Commit sha to go back to")),
) -> None:
    settings = _load_settings_or_exit()

    from snaky.core.llm import LLMClient
    from snaky.search.indexer import Indexer
    from snaky.wiki.repo import WikiRepo
    from snaky.wiki.rollback import RollbackResult, rollback

    async def run() -> RollbackResult:
        engine = make_engine(settings.database_url)
        llm = LLMClient(settings.llm, settings.embeddings)
        try:
            indexer = Indexer(engine, llm)
            repo = WikiRepo(settings.wiki_root / space)
            return await rollback(engine, indexer, repo, space, sha)
        finally:
            await llm.aclose()
            await engine.dispose()

    try:
        result = asyncio.run(run())
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo(
        tr(
            f"되돌리기 완료: {result.head} (재대기열 {result.requeued}개)",
            f"Rolled back: {result.head} ({result.requeued} records queued again)",
        )
    )


@wiki_app.command(
    "rebuild",
    help=tr(
        "위키를 비우고 모아 둔 기록 전부로 다시 쓴다. LLM 비용이 든다.",
        "Clear the wiki and rewrite it from all records. Uses your LLM.",
    ),
)
def wiki_rebuild(
    space: str | None = typer.Argument(
        None,
        help=tr(
            "대상 space. 비우면 기본 space",
            "Target space. Leave empty for the default space",
        ),
    ),
) -> None:
    settings = _load_settings_or_exit()
    _exit_if_serving(settings)
    name = space or settings.mcp.space

    from snaky.wiki.rebuild import RebuildResult, WikiBusyError, count_records, rebuild
    from snaky.wiki.repo import WikiRepo

    repo = WikiRepo(settings.wiki_root / name)

    async def count() -> int:
        engine = make_engine(settings.database_url)
        try:
            return await count_records(engine, name)
        finally:
            await engine.dispose()

    async def run() -> RebuildResult:
        engine = make_engine(settings.database_url)
        try:
            return await rebuild(engine, repo, name)
        finally:
            await engine.dispose()

    try:
        _prepare_database(settings)
        records = asyncio.run(count())
    except Exception as exc:
        typer.echo(
            tr(
                f"기록을 확인하지 못했습니다: {exc}",
                f"Could not read the records: {exc}",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc
    if not records:
        typer.echo(
            tr(
                f"'{name}'에 정리할 기록이 없어 위키를 그대로 두었습니다.",
                f"'{name}' has no records to write about, so the wiki was left as is.",
            )
        )
        return
    pages = len(repo.list_pages()) if repo.root.is_dir() else 0
    typer.echo(
        tr(
            f"위키 '{name}'의 페이지 {pages:,}개를 비우고 기록 {records:,}건으로 다시 씁니다.",
            f"This clears the wiki '{name}' ({pages:,} pages) and rewrites it from {records:,} records.",
        )
    )
    typer.echo(
        tr(
            "LLM 비용이 듭니다. 다 쓸 때까지 위키 내용이 비어 보일 수 있습니다.",
            "It uses your LLM. The wiki may look empty until it finishes.",
        )
    )
    try:
        agreed = typer.confirm(tr("계속할까요?", "Continue?"), default=False)
    except (KeyboardInterrupt, ClickAbort, typer.Abort):
        agreed = False
    if not agreed:
        typer.echo(tr("아무것도 바꾸지 않았습니다.", "Nothing was changed."))
        return
    try:
        result = asyncio.run(run())
    except WikiBusyError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except Exception as exc:
        typer.echo(
            tr(
                f"위키를 비우지 못해 이전 상태로 되돌렸습니다: {exc}",
                f"Could not clear the wiki, so it was put back as it was: {exc}",
            ),
            err=True,
        )
        raise typer.Exit(1) from exc
    typer.echo(
        tr(
            f"✓ 기록 {result.requeued:,}건을 대기열에 넣었습니다. `snaky`로 서버를 켜면 씁니다",
            f"✓ Queued {result.requeued:,} records. Start the server with `snaky` to write them",
        )
    )
    typer.echo(
        tr(
            f"  이전 위키는 git 기록에 있습니다: {repo.root} ({result.previous[:7]})",
            f"  The old wiki is in the git history: {repo.root} ({result.previous[:7]})",
        )
    )
