from __future__ import annotations

from sqlalchemy import and_, insert, or_, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection

from snaky.core.tables import items
from snaky.core.types import Source, SourceItem, SourceItemIn


def _to_item(row: RowMapping) -> SourceItem:
    return SourceItem.model_validate(dict(row))


async def _latest_row(
    conn: AsyncConnection,
    space: str,
    source: Source,
    external_id: str,
) -> RowMapping | None:
    result = await conn.execute(
        select(items)
        .where(
            items.c.space == space,
            items.c.source == source,
            items.c.external_id == external_id,
        )
        .order_by(items.c.version.desc())
        .limit(1)
    )
    return result.mappings().first()


async def upsert_item(conn: AsyncConnection, item: SourceItemIn) -> tuple[SourceItem, bool]:
    """원본 항목을 저장한다.

    최신 버전과 제목·본문·메타데이터가 같으면 새 버전을 만들지 않는다.
    """
    current = await _latest_row(conn, item.space, item.source, item.external_id)
    if (
        current is not None
        and current["title"] == item.title
        and current["content"] == item.content
        and current["metadata"] == item.metadata
    ):
        return _to_item(current), False

    version = 1 if current is None else int(current["version"]) + 1
    result = await conn.execute(
        insert(items)
        .values(**item.model_dump(), version=version, deleted=False)
        .returning(*items.c)
    )
    return _to_item(result.mappings().one()), True


async def mark_deleted(
    conn: AsyncConnection,
    space: str,
    source: Source,
    external_id: str,
) -> SourceItem | None:
    current = await _latest_row(conn, space, source, external_id)
    if current is None:
        return None
    result = await conn.execute(
        update(items)
        .where(items.c.id == current["id"])
        .values(deleted=True)
        .returning(*items.c)
    )
    return _to_item(result.mappings().one())


async def get_items(conn: AsyncConnection, ids: list[int]) -> list[SourceItem]:
    if not ids:
        return []
    result = await conn.execute(select(items).where(items.c.id.in_(ids)).order_by(items.c.id))
    return [_to_item(row) for row in result.mappings()]


async def latest(
    conn: AsyncConnection,
    space: str,
    source: Source,
    external_id: str,
) -> SourceItem | None:
    row = await _latest_row(conn, space, source, external_id)
    return _to_item(row) if row is not None else None


async def neighbors(
    conn: AsyncConnection,
    item: SourceItem,
    before: int,
    after: int,
) -> list[SourceItem]:
    """같은 스레드에서 시간순으로 앞뒤 항목을 가져온다.

    부모가 없으면 같은 채널(`metadata["channel_id"]`) 안에서 찾는다.
    각 원본 항목의 최신 버전만 후보로 삼는다.
    """
    scope = [items.c.space == item.space, items.c.source == item.source]
    if item.source == "discord":
        scope.append(items.c.kind == item.kind.value)
    if item.parent_external_id is not None:
        scope.append(items.c.parent_external_id == item.parent_external_id)
    else:
        channel_id = item.metadata.get("channel_id")
        if channel_id is None:
            return []
        scope.append(items.c.metadata["channel_id"].astext == str(channel_id))

    latest_ids = (
        select(items.c.id)
        .ext(distinct_on(items.c.external_id))
        .where(*scope)
        .order_by(items.c.external_id, items.c.version.desc())
        .subquery()
    )

    def statement():
        return select(items).where(items.c.id.in_(select(latest_ids.c.id)))

    before_rows = (
        await conn.execute(
            statement()
            .where(
                or_(
                    items.c.created_at < item.created_at,
                    and_(
                        items.c.created_at == item.created_at,
                        items.c.id < item.id,
                    ),
                )
            )
            .order_by(items.c.created_at.desc(), items.c.id.desc())
            .limit(before)
        )
    ).mappings().all()
    after_rows = (
        await conn.execute(
            statement()
            .where(
                or_(
                    items.c.created_at > item.created_at,
                    and_(
                        items.c.created_at == item.created_at,
                        items.c.id > item.id,
                    ),
                )
            )
            .order_by(items.c.created_at, items.c.id)
            .limit(after)
        )
    ).mappings().all()

    rows = [*before_rows, *after_rows]
    rows.sort(key=lambda row: (row["created_at"], row["id"]))
    return [_to_item(row) for row in rows]
