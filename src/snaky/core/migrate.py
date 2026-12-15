"""데이터베이스 마이그레이션 실행."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def upgrade_database(database_url: str, schema: str | None = None) -> None:
    """패키지에 포함된 마이그레이션을 최신 버전까지 적용한다."""
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", database_url)
    if schema is not None:
        config.attributes["schema"] = schema
    command.upgrade(config, "head")
