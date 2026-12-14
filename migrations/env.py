from __future__ import annotations

import asyncio
import os

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from snaky.core.tables import metadata

config = context.config
target_metadata = metadata


def _database_url() -> str:
    return os.environ.get("SNAKY_DATABASE_URL") or config.get_main_option("sqlalchemy.url", "")


def _connect_args() -> dict:
    schema = config.attributes.get("schema")
    if not schema:
        return {}
    return {"server_settings": {"search_path": f'"{schema}", public'}}


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(_database_url(), connect_args=_connect_args())
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
