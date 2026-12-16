"""snaky가 이 컴퓨터에 만든 것을 찾아 지운다."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from snaky.config import Settings, config_dir, resolve_config_path
from snaky.core.postgres import Runner, default_runner, managed_storage, remove_storage
from snaky.i18n import tr
from snaky.setup import default_wiki_root


@dataclass
class Target:
    """지울 것 하나. 화면에 보일 이름과 지우는 방법."""

    label: str
    detail: str
    remove: Callable[[], None]


@dataclass
class Plan:
    targets: list[Target] = field(default_factory=list)
    # 지우지 않고 남기는 것과 이유
    kept: list[str] = field(default_factory=list)


def _remove_files(paths: list[Path], folder: Path) -> None:
    for path in paths:
        path.unlink(missing_ok=True)
    with suppress(OSError):  # 다른 파일이 남아 있으면 폴더는 둔다
        folder.rmdir()


def _remove_wikis(wikis: list[Path], root: Path) -> None:
    for wiki in wikis:
        shutil.rmtree(wiki)
    with suppress(OSError):
        root.rmdir()


def find_wikis(root: Path) -> list[Path]:
    """snaky가 만든 위키 폴더만 고른다. wiki_root에 사용자의 다른 폴더가 있을 수 있다."""
    if not root.is_dir():
        return []
    return sorted(
        path
        for path in root.iterdir()
        if not path.is_symlink() and (path / ".git").is_dir() and (path / "SCHEMA.md").is_file()
    )


def make_plan(settings: Settings | None, runner: Runner = default_runner) -> Plan:
    """지울 것을 모은다. 설정을 읽지 못하면 기본 위치에서 찾는다."""
    plan = Plan()
    external = settings is not None and settings.database.mode == "external"
    if external:
        plan.kept.append(
            tr(
                "직접 운영하는 DB의 snaky 테이블 (DB에서 직접 지우세요)",
                "snaky tables in your own database (delete them there yourself)",
            )
        )
    else:
        names = managed_storage(runner)
        if names:
            plan.targets.append(
                Target(
                    "DB",
                    tr(
                        f"모은 기록, 검색 색인, 팀원 연결 (Docker {', '.join(names)})",
                        f"Collected records, search index, team connections (Docker {', '.join(names)})",
                    ),
                    lambda: remove_storage(runner),
                )
            )

    root = settings.wiki_root if settings is not None else default_wiki_root()
    wikis = find_wikis(root)
    if wikis:
        plan.targets.append(
            Target(
                tr("위키", "Wiki"),
                ", ".join(str(path) for path in wikis),
                lambda: _remove_wikis(wikis, root),
            )
        )

    config = resolve_config_path()
    files = [config, config.with_name(f"{config.name}.bak")]
    env = config.parent / ".env"
    if config.parent == config_dir():
        files.append(env)
    elif env.exists():
        # SNAKY_CONFIG가 가리키는 폴더의 .env에는 다른 프로그램의 키도 있을 수 있다
        plan.kept.append(
            tr(
                f"{env} (다른 프로그램도 쓸 수 있어 남깁니다)",
                f"{env} (kept, because other programs may use it)",
            )
        )
    files = [path for path in files if path.exists()]
    if files:
        # 중간에 실패해도 다시 실행할 수 있게 설정은 마지막에 지운다
        plan.targets.append(
            Target(
                tr("설정", "Settings"),
                ", ".join(str(path) for path in files),
                lambda: _remove_files(files, config.parent),
            )
        )
    return plan
