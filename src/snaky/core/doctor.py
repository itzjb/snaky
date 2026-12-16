from __future__ import annotations

import tempfile
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from snaky.config import Settings
from snaky.core.llm import LLMClient
from snaky.i18n import tr, tw

REQUIRED_EXTENSIONS = ("vector", "pg_trgm")


class Check(BaseModel):
    name: str
    ok: bool
    detail: str


class _Ping(BaseModel):
    ok: bool


def _async_database_url(url: str) -> str:
    """psycopg 3 비동기 드라이버를 쓰도록 URL 스킴을 맞춘다."""
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix) :]
    return url


async def _check_db(settings: Settings) -> Check:
    engine = create_async_engine(_async_database_url(settings.database_url))
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
            result = await conn.execute(text("SELECT extname FROM pg_extension"))
            installed = {row[0] for row in result}
        missing = [name for name in REQUIRED_EXTENSIONS if name not in installed]
        if missing:
            return Check(
                name="DB",
                ok=False,
                detail=tr(
                    f"확장 누락: {', '.join(missing)}",
                    f"missing extensions: {', '.join(missing)}",
                ),
            )
        return Check(
            name="DB",
            ok=True,
            detail=tr(
                "연결과 확장 확인",
                "connected, extensions found",
            ),
        )
    except Exception as exc:  # noqa: BLE001 — 점검은 실패를 모아 보고하는 것이 목적이다
        return Check(name="DB", ok=False, detail=str(exc))
    finally:
        await engine.dispose()


async def _check_chat(client: LLMClient) -> Check:
    try:
        ping = await client.chat_json(
            tw(
                "연결 점검이다. JSON만 출력한다.",
                "This is a connection check. Reply with JSON only.",
            ),
            tw('{"ok": true} 형식의 JSON으로 답하라.', 'Reply with JSON like {"ok": true}.'),
            _Ping,
        )
        return Check(
            name="chat",
            ok=True,
            detail=tr(
                f"응답 확인 (ok={ping.ok})",
                f"got a reply (ok={ping.ok})",
            ),
        )
    except Exception as exc:  # noqa: BLE001 — 점검은 실패를 모아 보고하는 것이 목적이다
        return Check(name="chat", ok=False, detail=str(exc))


async def _check_embeddings(settings: Settings, client: LLMClient) -> Check:
    try:
        vectors = await client.embed(["snaky doctor"])
        if not vectors or len(vectors[0]) != settings.embeddings.dim:
            return Check(
                name="embeddings",
                ok=False,
                detail=tr(
                    f"차원 불일치: 설정 {settings.embeddings.dim}",
                    f"dimension mismatch: settings say {settings.embeddings.dim}",
                ),
            )
        return Check(
            name="embeddings",
            ok=True,
            detail=tr(
                f"차원 {settings.embeddings.dim} 확인",
                f"dimension {settings.embeddings.dim} confirmed",
            ),
        )
    except Exception as exc:  # noqa: BLE001 — 점검은 실패를 모아 보고하는 것이 목적이다
        return Check(name="embeddings", ok=False, detail=str(exc))


def _check_wiki_root(wiki_root: Path) -> Check:
    try:
        wiki_root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=wiki_root, prefix=".snaky-doctor-"):
            pass
        return Check(name="wiki_root", ok=True, detail=str(wiki_root))
    except OSError as exc:
        return Check(name="wiki_root", ok=False, detail=str(exc))


async def run_doctor(settings: Settings) -> list[Check]:
    """설정된 자원을 차례로 점검한다. 하나가 실패해도 나머지를 계속 본다."""
    checks = [await _check_db(settings)]
    client = LLMClient(settings.llm, settings.embeddings)
    try:
        checks.append(await _check_chat(client))
        checks.append(await _check_embeddings(settings, client))
    finally:
        await client.aclose()
    checks.append(_check_wiki_root(settings.wiki_root))
    return checks
