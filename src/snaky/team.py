"""팀원을 추가하고 연결을 끊는 터미널 화면."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import typer
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.members import (
    Access,
    Member,
    ensure_access,
    list_members,
    remove_member,
    renew_code,
)
from snaky.serve.share import register_command, uses_code
from snaky.setup_prompt import GoBack, Prompter, heading, info, success


def run_db[T](settings: Settings, work: Callable[[AsyncConnection], Awaitable[T]]) -> T:
    async def run() -> T:
        engine = make_engine(settings.database_url)
        try:
            async with engine.begin() as conn:
                return await work(conn)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def open_access(settings: Settings) -> Access:
    """서버를 켤 때 부른다. 지금 주소를 남겨 두어 팀원 화면에서도 볼 수 있게 한다."""
    mcp = settings.mcp
    return run_db(settings, lambda conn: ensure_access(conn, mcp.space, mcp.public_url))


def invite_lines(settings: Settings, url: str, code: str) -> list[str]:
    return [register_command(settings, url), f"팀 코드: {code}"]


def _member_label(member: Member) -> str:
    return f"연결 끊기: {member.name} (마지막 사용 {member.seen_at.astimezone():%m/%d %H:%M})"


async def _load(conn: AsyncConnection, space: str) -> tuple[Access, list[Member]]:
    return await ensure_access(conn, space), await list_members(conn, space)


def _show_invite(settings: Settings, access: Access) -> bool:
    """팀원에게 보낼 내용을 보여 준다. 팀 코드를 쓰는 주소면 True."""
    ngrok = settings.mcp.tunnel == "ngrok"
    url = settings.mcp.public_url or (access.url if ngrok else "")
    if not url:
        heading("팀원")
        info(
            "서버를 한 번 켜면 ngrok 주소가 정해지고 등록 명령이 나옵니다."
            if ngrok
            else "지금은 이 컴퓨터에서만 쓸 수 있습니다. 팀 주소를 먼저 정하세요."
        )
        return ngrok
    heading("팀원에게 이대로 보내세요")
    if not uses_code(url):
        typer.echo(f"\n{register_command(settings, url)}\n")
        info("명령에 팀 공용 토큰이 들어 있으니 공개된 곳에 올리지 마세요.")
        return False
    typer.echo("\n" + "\n".join(invite_lines(settings, url, access.code)) + "\n")
    info("명령을 실행한 뒤 Claude Code의 /mcp에서 Authenticate를 누르고 코드를 넣으면 됩니다.")
    info("코드를 아는 사람은 모은 기록을 모두 볼 수 있습니다.")
    return True


def team_screen(settings: Settings, prompter: Prompter) -> bool:
    """팀원 화면을 띄운다. 주소를 바꾸겠다고 하면 True, 그냥 나가면 False."""
    space = settings.mcp.space
    while True:
        access, members = run_db(settings, lambda conn: _load(conn, space))
        actions: list[Callable[[], None]] = []
        labels: list[str] = []
        if _show_invite(settings, access):

            def renew() -> None:
                code = run_db(settings, lambda conn: renew_code(conn, space))
                success(f"새 코드: {code} (이미 연결된 사람은 그대로입니다)")

            labels.append("새 코드 만들기")
            actions.append(renew)
        for member in members:

            def disconnect(member: Member = member) -> None:
                run_db(settings, lambda conn: remove_member(conn, space, member.id))
                success(f"{member.name} 님의 연결을 끊었습니다")
                info("다시 들어오지 못하게 하려면 코드도 새로 만드세요.")

            labels.append(_member_label(member))
            actions.append(disconnect)
        labels.append("팀 주소 바꾸기")
        try:
            choice = prompter.select("무엇을 할까요?", labels)
        except (GoBack, KeyboardInterrupt):
            return False
        if choice == len(actions):
            return True
        actions[choice]()


__all__: list[str] = ["invite_lines", "open_access", "team_screen"]
