"""마이그레이션 패키징·업그레이드 테스트."""

from __future__ import annotations

import pytest
from alembic.config import Config

from snaky.core import migrate


def test_migrations_are_packaged():
    from importlib.resources import files

    assert files("snaky.migrations").joinpath("versions/0001_init.py").is_file()


def test_upgrade_database_signature_is_importable():
    from snaky.core.migrate import upgrade_database

    assert callable(upgrade_database)


def test_upgrade_database_accepts_percent_encoded_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []

    def fake_upgrade(config: Config, revision: str) -> None:
        seen.append(config.get_main_option("sqlalchemy.url"))

    monkeypatch.setattr(migrate.command, "upgrade", fake_upgrade)
    url = "postgresql://user:p%40ss@db.test/snaky"

    migrate.upgrade_database(url)

    assert seen == [url]
