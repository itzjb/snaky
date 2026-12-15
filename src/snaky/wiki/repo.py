"""위키 git 저장소: 초기화·페이지 읽기/쓰기·커밋·되돌리기."""

from __future__ import annotations

import subprocess
from datetime import date, datetime
from importlib import resources
from pathlib import Path

from snaky.wiki.page import Page, PageMeta, render_page

_GIT = (
    "git",
    "-c",
    "user.name=snaky",
    "-c",
    "user.email=snaky@localhost",
    "-c",
    "commit.gpgsign=false",
)
_EXCLUDED_PAGES = {"SCHEMA", "index", "log"}


class WikiRepo:
    """위키 저장소 루트(`wiki_root / space`) 하나를 다룬다.

    페이지 경로는 확장자 없는 상대경로다. 예: `decisions/main-db`
    ↔ `root/decisions/main-db.md`
    """

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            [*_GIT, *args],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout

    def _file(self, path: str) -> Path:
        return self.root / f"{path}.md"

    def ensure_init(self) -> None:
        """저장소가 없으면 만들고 기본 페이지와 첫 커밋을 준비한다."""
        if (self.root / ".git").exists():
            return

        self.root.mkdir(parents=True, exist_ok=True)
        # 이 환경의 git 2.25 는 `init -b` 가 없어서 기본 브랜치를 직접 지정한다.
        self._git("init", "-q")
        self._git("symbolic-ref", "HEAD", "refs/heads/main")

        template = resources.files("snaky.wiki") / "templates" / "SCHEMA.md"
        self.write("SCHEMA", template.read_text(encoding="utf-8"))
        self._write_blank()
        self.commit("init: 위키 저장소 생성")

    def clear_pages(self) -> None:
        """페이지와 목차·변경 기록을 처음 상태로 비운다. 작성 규칙(SCHEMA)은 남긴다."""
        for path in self.list_pages():
            file = self._file(path)
            file.unlink()
            for folder in file.parents:
                if folder == self.root or any(folder.iterdir()):
                    break
                folder.rmdir()
        self._write_blank()

    def _write_blank(self) -> None:
        self.write("index", "# 목차\n")
        self.write("log", "# 변경 기록\n")

        overview = Page(
            path="overview",
            meta=PageMeta(
                title="프로젝트 개요",
                type="overview",
                updated=date.today(),
            ),
            body="",
        )
        self.write("overview", render_page(overview))

    def read(self, path: str) -> str | None:
        """페이지 텍스트를 읽는다. 파일이 없으면 None."""
        file = self._file(path)
        if not file.is_file():
            return None
        return file.read_text(encoding="utf-8")

    def write(self, path: str, text: str) -> None:
        """페이지를 UTF-8 로 쓴다. 상위 폴더가 없으면 만든다."""
        file = self._file(path)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def list_pages(self) -> list[str]:
        """저장소 아래 페이지 경로를 정렬해 돌려준다.

        `.git` 안은 제외하고, 최상위 `SCHEMA`·`index`·`log` 만 뺀다.
        """
        pages: list[str] = []
        for file in self.root.rglob("*.md"):
            relative = file.relative_to(self.root)
            if ".git" in relative.parts:
                continue
            page = relative.with_suffix("").as_posix()
            if page in _EXCLUDED_PAGES:
                continue
            pages.append(page)
        return sorted(pages)

    def commit(self, message: str) -> str:
        """모든 변경을 커밋하고 새 HEAD sha 를 돌려준다.

        바뀐 것이 없으면 커밋하지 않고 현재 HEAD 를 돌려준다.
        """
        self._git("add", "-A")
        if not self._git("status", "--porcelain").strip():
            return self.head()
        self._git("commit", "-q", "-m", message)
        return self.head()

    def head(self) -> str:
        return self._git("rev-parse", "HEAD").strip()

    def reset_hard(self, sha: str) -> None:
        """커밋 상태로 되돌리고 untracked 페이지도 지운다."""
        self._git("reset", "--hard", sha)
        self._git("clean", "-fd")

    def commit_time(self, sha: str) -> datetime:
        return datetime.fromisoformat(self._git("show", "-s", "--format=%cI", sha).strip())
