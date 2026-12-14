from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from snaky.core.items import get_items, latest, mark_deleted, neighbors, upsert_item
from snaky.core.tables import items
from snaky.core.types import Kind, SourceItemIn

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def make_item(**overrides: object) -> SourceItemIn:
    values: dict[str, object] = {
        "space": "demo",
        "source": "discord",
        "kind": Kind.MESSAGE,
        "external_id": "m1",
        "url": "https://discord.com/channels/1/2/m1",
        "author": "alice",
        "created_at": BASE,
        "updated_at": BASE,
        "content": "hello",
    }
    values.update(overrides)
    return SourceItemIn.model_validate(values)


async def count_items(conn) -> int:
    result = await conn.execute(select(func.count()).select_from(items))
    return int(result.scalar_one())


async def test_upsert_new_item_version_1(db):
    stored, changed = await upsert_item(db, make_item())

    assert changed is True
    assert stored.version == 1
    assert stored.id > 0
    assert stored.deleted is False
    assert await count_items(db) == 1


async def test_upsert_same_content_is_noop(db):
    first, _ = await upsert_item(db, make_item())
    second, changed = await upsert_item(db, make_item())

    assert changed is False
    assert second.id == first.id
    assert await count_items(db) == 1


async def test_upsert_changed_content_adds_version(db):
    await upsert_item(db, make_item())
    changed_item, changed = await upsert_item(db, make_item(content="hello again"))

    assert changed is True
    assert changed_item.version == 2
    newest = await latest(db, "demo", "discord", "m1")
    assert newest is not None
    assert newest.content == "hello again"
    assert newest.version == 2


async def test_mark_deleted_keeps_content(db):
    await upsert_item(db, make_item())
    deleted = await mark_deleted(db, "demo", "discord", "m1")

    assert deleted is not None
    assert deleted.deleted is True
    assert deleted.content == "hello"
    newest = await latest(db, "demo", "discord", "m1")
    assert newest is not None
    assert newest.deleted is True


async def test_neighbors_same_thread(db):
    root = "thread-root"
    for i in range(5):
        await upsert_item(
            db,
            make_item(
                external_id=f"m{i}",
                parent_external_id=root,
                content=f"message {i}",
                created_at=BASE + timedelta(minutes=i),
                updated_at=BASE + timedelta(minutes=i),
            ),
        )

    third = await latest(db, "demo", "discord", "m2")
    assert third is not None
    around = await neighbors(db, third, before=1, after=1)

    assert [item.content for item in around] == ["message 1", "message 3"]


async def test_get_items_returns_requested_rows(db):
    first, _ = await upsert_item(db, make_item())
    second, _ = await upsert_item(db, make_item(external_id="m2", content="second"))

    assert await get_items(db, []) == []
    originals = await get_items(db, [second.id, first.id])
    assert [item.id for item in originals] == [first.id, second.id]
