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
    # ConfigParser가 %를 치환 문법으로 읽으므로, 인코딩된 비밀번호(%40 등)를 이스케이프한다
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    if schema is not None:
        config.attributes["schema"] = schema
    command.upgrade(config, "head")
