"""설정된 자원의 로컬 상태를 요약한다."""

from __future__ import annotations

import asyncio
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.config import Settings
from snaky.core.db import make_engine
from snaky.core.postgres import password_from_url
from snaky.core.tables import jobs, wiki_changes
from snaky.i18n import tr


def _job_labels() -> dict[str, str]:
    return {
        "queued": tr("대기", "queued"),
        "running": tr("실행", "running"),
        "failed": tr("실패", "failed"),
        "done": tr("완료", "done"),
    }


MCP_CONNECT_TIMEOUT = 1.0


class StatusItem(BaseModel):
    label: str
    value: str
    ok: bool | None = None


def _error_detail(exc: Exception, settings: Settings) -> str:
    """오류 메시지에서 DB URL·비밀번호를 지운 짧은 설명을 만든다."""
    message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    message = message.replace(settings.database_url, "***")
    try:
        password = password_from_url(settings.database_url)
    except Exception:  # noqa: BLE001 — 잘못된 URL이어도 상태 표시는 계속한다
        password = ""
    if password:
        message = message.replace(password, "***")
    return message[:200]


async def _jobs_item(conn: AsyncConnection) -> StatusItem:
    result = await conn.execute(
        select(jobs.c.status, func.count()).group_by(jobs.c.status)
    )
    counts = {status: 0 for status in _job_labels()}
    for status, count in result:
        if status in counts:
            counts[status] = int(count)
    summary = " · ".join(f"{label} {counts[status]}" for status, label in _job_labels().items())
    return StatusItem(label=tr("작업 큐", "Queue"), value=summary)


def _changes_value(latest: dict[str, object] | None) -> str:
    if latest is None:
        return tr("없음", "none")
    at = latest["at"]
    timestamp = at.isoformat() if isinstance(at, datetime) else str(at)
    pages = latest["pages"]
    paths = ", ".join(str(page) for page in pages) if isinstance(pages, list) else ""
    if not paths:
        paths = tr("경로 없음", "no paths")
    return f"{timestamp} {latest['space']} {latest['kind']}: {paths}"


async def _changes_item(conn: AsyncConnection) -> StatusItem:
    result = await conn.execute(
        select(wiki_changes)
        .where(wiki_changes.c.ok.is_(True))
        .order_by(wiki_changes.c.at.desc(), wiki_changes.c.id.desc())
        .limit(1)
    )
    latest = result.mappings().first()
    return StatusItem(
        label=tr("최근 변경", "Latest change"),
        value=_changes_value(dict(latest) if latest is not None else None),
    )


async def _collect_database_items(
    settings: Settings,
) -> tuple[StatusItem, StatusItem, StatusItem]:
    engine = make_engine(settings.database_url)
    try:
        try:
            async with engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
                try:
                    jobs_item = await _jobs_item(conn)
                except Exception as exc:  # noqa: BLE001 — 항목별 실패를 모아 보고한다
                    jobs_item = StatusItem(
                        label=tr("작업 큐", "Queue"),
                        value=tr(
                            f"확인 불가: {_error_detail(exc, settings)}",
                            f"unavailable: {_error_detail(exc, settings)}",
                        ),
                        ok=False,
                    )
                try:
                    changes_item = await _changes_item(conn)
                except Exception as exc:  # noqa: BLE001 — 항목별 실패를 모아 보고한다
                    changes_item = StatusItem(
                        label=tr("최근 변경", "Latest change"),
                        value=tr(
                            f"확인 불가: {_error_detail(exc, settings)}",
                            f"unavailable: {_error_detail(exc, settings)}",
                        ),
                        ok=False,
                    )
                return (
                    StatusItem(label="DB", value=tr("연결됨", "connected"), ok=True),
                    jobs_item,
                    changes_item,
                )
        except Exception as exc:  # noqa: BLE001 — DB 실패도 상태로 보고한다
            detail = _error_detail(exc, settings)
            return (
                StatusItem(
                    label="DB",
                    value=tr(
                        f"연결 실패: {detail}",
                        f"connection failed: {detail}",
                    ),
                    ok=False,
                ),
                StatusItem(
                    label=tr(
                        "작업 큐",
                        "Queue",
                    ),
                    value=tr("확인 불가", "unavailable"),
                    ok=False,
                ),
                StatusItem(
                    label=tr(
                        "최근 변경",
                        "Latest change",
                    ),
                    value=tr("확인 불가", "unavailable"),
                    ok=False,
                ),
            )
    finally:
        await engine.dispose()


async def check_mcp(settings: Settings) -> StatusItem:
    host = "127.0.0.1" if settings.mcp.host == "0.0.0.0" else settings.mcp.host
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, settings.mcp.port),
            timeout=MCP_CONNECT_TIMEOUT,
        )
    except (OSError, TimeoutError):
        return StatusItem(label="MCP", value=tr("닫힘", "closed"), ok=False)
    try:
        writer.close()
        await writer.wait_closed()
    except OSError:
        pass
    return StatusItem(label="MCP", value=tr("수신 중", "listening"), ok=True)


async def collect_status(settings: Settings) -> list[StatusItem]:
    """DB·MCP·작업 큐·최근 변경 상태를 모은다. 실패는 예외 대신 ok=False로 보고한다."""
    db_item, jobs_item, changes_item = await _collect_database_items(settings)
    mcp_item = await check_mcp(settings)
    return [db_item, mcp_item, jobs_item, changes_item]
