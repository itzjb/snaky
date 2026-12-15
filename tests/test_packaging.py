"""패키지 리소스 포함 여부 테스트."""

from __future__ import annotations

from importlib.resources import files


def test_wheel_resources_are_present() -> None:
    for rel in [
        "migrations/versions/0001_init.py",
        "migrations/versions/0002_mcp_members.py",
        "serve/pages/connect.html",
        "wiki/templates/SCHEMA.md",
        "wiki/prompts/extract.j2",
        "serve/prompts/answer.j2",
    ]:
        assert files("snaky").joinpath(rel).is_file()
