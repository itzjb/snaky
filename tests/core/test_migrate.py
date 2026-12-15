"""마이그레이션 패키징·업그레이드 테스트."""

from __future__ import annotations


def test_migrations_are_packaged():
    from importlib.resources import files

    assert files("snaky.migrations").joinpath("versions/0001_init.py").is_file()


def test_upgrade_database_signature_is_importable():
    from snaky.core.migrate import upgrade_database

    assert callable(upgrade_database)
