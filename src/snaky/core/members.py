"""MCP에 연결한 팀원과 팀 코드를 DB에 보관한다.

서버가 도는 동안 다른 터미널에서 코드를 바꾸거나 연결을 끊어도 바로 반영되도록,
메모리나 설정 파일이 아니라 DB를 기준으로 삼는다.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as upsert
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.core.tables import mcp_access, mcp_members

# 받아 적을 때 헷갈리는 0·O, 1·I·L은 뺀다
CODE_LETTERS = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
NAME_LIMIT = 40
# 요청마다 쓰지 않도록 마지막 사용 시각은 드문드문 남긴다
SEEN_EVERY = timedelta(minutes=1)


@dataclass(frozen=True)
class Access:
    code: str
    url: str


@dataclass(frozen=True)
class Member:
    id: int
    name: str
    client_id: str
    connected_at: datetime
    seen_at: datetime


def new_code() -> str:
    letters = "".join(secrets.choice(CODE_LETTERS) for _ in range(8))
    return f"{letters[:4]}-{letters[4:]}"


def same_code(typed: str, code: str) -> bool:
    """소문자로 쓰거나 줄표와 빈칸을 다르게 넣어도 같은 코드로 본다."""

    def plain(text: str) -> bytes:
        return "".join(ch for ch in text.upper() if ch.isalnum()).encode()

    return hmac.compare_digest(plain(typed), plain(code))


def clean_name(raw: str) -> str:
    """터미널에 그대로 찍히므로 제어 문자를 없앤다."""
    text = "".join(ch if ch.isprintable() else " " for ch in raw)
    return " ".join(text.split())[:NAME_LIMIT].strip()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def ensure_access(conn: AsyncConnection, space: str, url: str | None = None) -> Access:
    """팀 코드를 읽는다. 없으면 만들고, url을 주면 지금 팀 주소로 기록한다."""
    await conn.execute(
        upsert(mcp_access)
        .values(space=space, code=new_code(), url=url or "")
        .on_conflict_do_nothing()
    )
    if url is not None:
        await conn.execute(
            update(mcp_access).where(mcp_access.c.space == space).values(url=url)
        )
    row = (
        await conn.execute(select(mcp_access).where(mcp_access.c.space == space))
    ).mappings().one()
    return Access(code=row["code"], url=row["url"])


async def renew_code(conn: AsyncConnection, space: str) -> str:
    code = new_code()
    await ensure_access(conn, space)
    await conn.execute(
        update(mcp_access).where(mcp_access.c.space == space).values(code=code)
    )
    return code


async def add_member(
    conn: AsyncConnection, space: str, name: str, client_id: str, client: dict[str, Any]
) -> str:
    """팀원을 등록하고 전용 토큰을 돌려준다. 토큰은 해시로만 남긴다.

    같은 프로그램에서 다시 로그인하면 이전 연결을 대신한다.
    """
    token = secrets.token_urlsafe(32)
    await conn.execute(
        delete(mcp_members).where(
            mcp_members.c.space == space, mcp_members.c.client_id == client_id
        )
    )
    await conn.execute(
        insert(mcp_members).values(
            space=space,
            name=name,
            client_id=client_id,
            client=client,
            token_hash=_hash(token),
        )
    )
    return token


async def find_client(conn: AsyncConnection, space: str, client_id: str) -> dict[str, Any] | None:
    return (
        await conn.execute(
            select(mcp_members.c.client).where(
                mcp_members.c.space == space, mcp_members.c.client_id == client_id
            )
        )
    ).scalar_one_or_none()


def _member(row: Any) -> Member:
    return Member(
        id=row["id"],
        name=row["name"],
        client_id=row["client_id"],
        connected_at=row["connected_at"],
        seen_at=row["seen_at"],
    )


async def find_member(conn: AsyncConnection, space: str, token: str) -> Member | None:
    """토큰의 주인을 찾고 마지막 사용 시각을 남긴다."""
    row = (
        await conn.execute(
            select(mcp_members).where(
                mcp_members.c.space == space, mcp_members.c.token_hash == _hash(token)
            )
        )
    ).mappings().one_or_none()
    if row is None:
        return None
    now = datetime.now(UTC)
    if now - row["seen_at"] > SEEN_EVERY:
        await conn.execute(
            update(mcp_members).where(mcp_members.c.id == row["id"]).values(seen_at=now)
        )
    return _member(row)


async def list_members(conn: AsyncConnection, space: str) -> list[Member]:
    rows = await conn.execute(
        select(mcp_members)
        .where(mcp_members.c.space == space)
        .order_by(mcp_members.c.connected_at, mcp_members.c.id)
    )
    return [_member(row) for row in rows.mappings()]


async def remove_member(conn: AsyncConnection, space: str, member_id: int) -> None:
    await conn.execute(
        delete(mcp_members).where(mcp_members.c.space == space, mcp_members.c.id == member_id)
    )


async def remove_token(conn: AsyncConnection, space: str, token: str) -> None:
    await conn.execute(
        delete(mcp_members).where(
            mcp_members.c.space == space, mcp_members.c.token_hash == _hash(token)
        )
    )
