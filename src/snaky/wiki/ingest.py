"""에피소드 단위 ingest 파이프라인: 추출·재작성·검사·반영."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import yaml
from jinja2 import Environment, PackageLoader
from pydantic import BaseModel, field_validator
from sqlalchemy import insert, select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncEngine

from snaky.core.items import get_items
from snaky.core.llm import LLM, LLMOutputError
from snaky.core.tables import episodes, wiki_changes
from snaky.core.types import SourceItem
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.wiki.footnotes import fill_footnotes, source_label
from snaky.wiki.indexlog import PageChange, build_index, commit_message, prepend_log
from snaky.wiki.page import PageMeta, footnote_refs, parse_page, render_page
from snaky.wiki.repo import WikiRepo
from snaky.wiki.validate import validate_page

ITEM_CONTENT_LIMIT = 4000
QUERY_LIMIT = 2000
RELATED_PAGE_LIMIT = 8
_RESERVED_PAGES = {"SCHEMA", "index", "log"}

_LOCK_SQL = "SELECT pg_advisory_lock(hashtext('snaky-ingest:' || :space))"
_UNLOCK_SQL = "SELECT pg_advisory_unlock(hashtext('snaky-ingest:' || :space))"
_SUMMARY_RE = re.compile(r"^- \[\[(.+?)\]\] — (.*)$")

_ENV: Environment | None = None


def prompt_environment() -> Environment:
    global _ENV
    if _ENV is None:
        _ENV = Environment(
            loader=PackageLoader("snaky.wiki", "prompts"),
            autoescape=False,
            keep_trailing_newline=True,
        )
    return _ENV


class Claim(BaseModel):
    text: str
    source_ids: list[int]


class DecisionClaim(BaseModel):
    topic: str
    decision: str
    status: Literal["proposed", "decided", "reversed"]
    previous: str | None
    at: date
    source_ids: list[int]

    @field_validator("previous", mode="before")
    @classmethod
    def _normalize_previous(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            return value or None
        if isinstance(value, list):
            if not value:
                return None
            return ", ".join(str(item) for item in value)
        return str(value)

    @field_validator("at", mode="before")
    @classmethod
    def _normalize_at(cls, value: object) -> object:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, str):
            return date.fromisoformat(value[:10])
        return value


class PageTarget(BaseModel):
    path: str
    reason: str

    @field_validator("path")
    @classmethod
    def _strip_md_extension(cls, value: str) -> str:
        return value.removesuffix(".md")


class Extraction(BaseModel):
    facts: list[Claim]
    decisions: list[DecisionClaim]
    targets: list[PageTarget]

    @field_validator("targets")
    @classmethod
    def _drop_reserved_targets(cls, targets: list[PageTarget]) -> list[PageTarget]:
        return [target for target in targets if target.path not in _RESERVED_PAGES]


class PageDraft(BaseModel):
    content: str
    summary: str = ""


class IngestResult(BaseModel):
    ok: bool
    commit: str | None
    changes: list[PageChange]
    errors: list[str]


def _prompt_content(item: SourceItem) -> str:
    """본문 앞에 Notion DB 속성을 붙인다. DB 행은 본문 없이 속성만 있는 경우가 많다."""
    properties = item.metadata.get("properties")
    lines: list[str] = []
    if isinstance(properties, dict):
        for name, value in properties.items():
            if value in (None, "", [], {}) or value == item.title:
                continue
            text = ", ".join(map(str, value)) if isinstance(value, list) else str(value)
            lines.append(f"- {name}: {text}")
    return "\n".join([*lines, item.content]).strip()[:ITEM_CONTENT_LIMIT]


def prompt_items(items: list[SourceItem]) -> list[dict[str, object]]:
    return [
        {
            "id": item.id,
            "label": source_label(item),
            "date": f"{item.created_at:%Y-%m-%d}",
            "author": item.author or "",
            "title": item.title or "",
            "content": _prompt_content(item),
            "diff": item.metadata.get("diff") or "",
        }
        for item in items
    ]


def _read_summaries(index_text: str) -> dict[str, str]:
    summaries: dict[str, str] = {}
    for line in index_text.splitlines():
        match = _SUMMARY_RE.match(line.strip())
        if match is not None:
            summaries[match.group(1)] = match.group(2)
    return summaries


def _is_open_pr(episode: RowMapping) -> bool:
    return str(episode["key"]).startswith("github:pr:") and not bool(episode["final"])


class IngestPipeline:
    """에피소드 하나를 위키 페이지 변경·커밋으로 반영한다."""

    def __init__(
        self,
        engine: AsyncEngine,
        llm: LLM,
        searcher: Searcher,
        indexer: Indexer,
        wiki_root: Path,
    ) -> None:
        self._engine = engine
        self._llm = llm
        self._searcher = searcher
        self._indexer = indexer
        self._wiki_root = Path(wiki_root)

    async def run_episode(self, episode_id: int) -> IngestResult:
        episode = await self._load_episode(episode_id)
        space = str(episode["space"])

        async with self.space_lock(space):
            return await self._run(episode)

    @asynccontextmanager
    async def space_lock(self, space: str) -> AsyncIterator[None]:
        """위키 저장소를 한 번에 한 작업만 고치게 한다."""
        async with self._engine.connect() as lock_conn:
            await lock_conn.execute(text(_LOCK_SQL), {"space": space})
            await lock_conn.commit()
            try:
                yield
            finally:
                await lock_conn.execute(text(_UNLOCK_SQL), {"space": space})
                await lock_conn.commit()

    async def _load_episode(self, episode_id: int) -> RowMapping:
        async with self._engine.connect() as conn:
            row = (
                (await conn.execute(select(episodes).where(episodes.c.id == episode_id)))
                .mappings()
                .first()
            )
        if row is None:
            raise ValueError(f"에피소드를 찾을 수 없다: {episode_id}")
        return row

    async def _load_items(self, item_ids: list[int]) -> list[SourceItem]:
        if not item_ids:
            return []
        async with self._engine.connect() as conn:
            return await get_items(conn, item_ids)

    async def _run(self, episode: RowMapping) -> IngestResult:
        space = str(episode["space"])
        episode_id = int(episode["id"])
        episode_item_ids = [int(item_id) for item_id in episode["item_ids"]]

        loaded = await self._load_items(episode_item_ids)
        items = [item for item in loaded if not item.ingest_excluded]
        if not items:
            return IngestResult(ok=True, commit=None, changes=[], errors=[])

        repo = WikiRepo(self._wiki_root / space)
        repo.ensure_init()
        schema = repo.read("SCHEMA") or ""
        title = self._title(items, episode["episode_at"])

        try:
            extraction = await self._extract(repo, space, episode, items, schema)
            if not extraction.targets:
                return IngestResult(ok=True, commit=None, changes=[], errors=[])
            drafts, errors = await self._draft_pages(repo, schema, extraction, items)
        except LLMOutputError as exc:
            return IngestResult(ok=False, commit=None, changes=[], errors=[str(exc)])

        if errors:
            await self._record_failure(
                space, episode_id, episode_item_ids, extraction, title, errors
            )
            return IngestResult(ok=False, commit=None, changes=[], errors=errors)

        return await self._apply(
            repo, space, episode_id, episode_item_ids, title, extraction, drafts
        )

    @staticmethod
    def _title(items: list[SourceItem], episode_at: datetime) -> str:
        return f"{source_label(items[0])} {episode_at:%Y-%m-%d}"

    async def _extract(
        self,
        repo: WikiRepo,
        space: str,
        episode: RowMapping,
        items: list[SourceItem],
        schema: str,
    ) -> Extraction:
        body = "\n".join(item.content for item in items)[:QUERY_LIMIT]
        hits = await self._searcher.search(space, body, scope="wiki", limit=RELATED_PAGE_LIMIT)
        related: list[dict[str, str]] = []
        seen: set[str] = set()
        for hit in hits:
            if hit.ref in seen:
                continue
            seen.add(hit.ref)
            page_text = repo.read(hit.ref)
            if page_text is not None:
                related.append({"path": hit.ref, "text": page_text})

        user = (
            prompt_environment()
            .get_template("extract.j2")
            .render(
                space=space,
                source=episode["source"],
                episode_at=f"{episode['episode_at']:%Y-%m-%d %H:%M}",
                open_pr=_is_open_pr(episode),
                index_text=repo.read("index") or "",
                related_pages=related,
                items=prompt_items(items),
            )
        )
        return await self._llm.chat_json(system=schema, user=user, schema=Extraction)

    async def _known_ids(self, path: str, draft_text: str) -> set[int]:
        try:
            page = parse_page(path, draft_text)
        except (ValueError, TypeError, yaml.YAMLError):
            return set()
        refs = footnote_refs(page.body)
        if not refs:
            return set()
        items = await self._load_items(sorted(refs))
        return {item.id for item in items}

    async def _draft_pages(
        self,
        repo: WikiRepo,
        schema: str,
        extraction: Extraction,
        items: list[SourceItem],
    ) -> tuple[dict[str, PageDraft], list[str]]:
        existing_paths = set(repo.list_pages()) | {target.path for target in extraction.targets}
        rendered_items = prompt_items(items)
        extraction_json = extraction.model_dump_json(indent=2)
        today = date.today().isoformat()
        drafts: dict[str, PageDraft] = {}

        for target in extraction.targets:
            existing_text = repo.read(target.path)
            errors: list[str] = []
            for _attempt in range(2):
                user = (
                    prompt_environment()
                    .get_template("rewrite.j2")
                    .render(
                        path=target.path,
                        existing_page=existing_text if existing_text is not None else "(새 페이지)",
                        extraction_json=extraction_json,
                        items=rendered_items,
                        today=today,
                        errors=errors,
                    )
                )
                draft = await self._llm.chat_json(system=schema, user=user, schema=PageDraft)
                known_ids = await self._known_ids(target.path, draft.content)
                errors = validate_page(
                    draft.content,
                    target.path,
                    known_ids,
                    existing_paths,
                    existing_text,
                )
                if not errors:
                    drafts[target.path] = draft
                    break
            else:
                return drafts, errors

        return drafts, []

    async def _record_failure(
        self,
        space: str,
        episode_id: int,
        episode_item_ids: list[int],
        extraction: Extraction,
        title: str,
        errors: list[str],
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(wiki_changes).values(
                    space=space,
                    kind="ingest",
                    episode_id=episode_id,
                    pages=[target.path for target in extraction.targets],
                    source_ids=episode_item_ids,
                    reason=title,
                    ok=False,
                    error="\n".join(errors),
                )
            )

    async def _apply(
        self,
        repo: WikiRepo,
        space: str,
        episode_id: int,
        episode_item_ids: list[int],
        title: str,
        extraction: Extraction,
        drafts: dict[str, PageDraft],
    ) -> IngestResult:
        changes: list[PageChange] = []
        final_texts: dict[str, str] = {}
        for target in extraction.targets:
            draft = drafts[target.path]
            page = parse_page(target.path, draft.content)
            refs = sorted(footnote_refs(page.body))
            referenced = await self._load_items(refs)
            page.body = fill_footnotes(page.body, {item.id: item for item in referenced})
            page.meta.sources = refs
            final_text = render_page(page)
            repo.write(target.path, final_text)
            final_texts[target.path] = final_text
            changes.append(
                PageChange(
                    path=target.path,
                    reason=target.reason,
                    source_ids=sorted(set(refs) & set(episode_item_ids)),
                )
            )

        self._write_index(repo, drafts)
        log_text = repo.read("log") or ""
        repo.write("log", prepend_log(log_text, datetime.now(UTC), "ingest", title, changes))
        sha = repo.commit(commit_message("ingest", title, changes))

        async with self._engine.begin() as conn:
            await conn.execute(
                insert(wiki_changes).values(
                    space=space,
                    kind="ingest",
                    episode_id=episode_id,
                    commit=sha,
                    pages=[change.path for change in changes],
                    source_ids=episode_item_ids,
                    reason=title,
                    ok=True,
                )
            )

        for path, final_text in final_texts.items():
            await self._indexer.index_page(space, path, final_text)

        return IngestResult(ok=True, commit=sha, changes=changes, errors=[])

    @staticmethod
    def _write_index(repo: WikiRepo, drafts: Mapping[str, PageDraft]) -> None:
        summaries = _read_summaries(repo.read("index") or "")
        metas: dict[str, PageMeta] = {}
        for path in repo.list_pages():
            page_text = repo.read(path)
            if page_text is None:
                continue
            try:
                metas[path] = parse_page(path, page_text).meta
            except (ValueError, TypeError, yaml.YAMLError):
                continue
        for path, draft in drafts.items():
            summaries[path] = draft.summary
        repo.write("index", build_index(metas, summaries))
