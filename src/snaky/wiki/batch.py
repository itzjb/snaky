"""밀린 기록을 한꺼번에 정리하는 파이프라인.

편집장 LLM이 전체를 읽고 페이지별 작업 지시서를 만들면, 작업자들이 페이지를
하나씩 맡아 동시에 쓴다. 배정 검사, 링크 정리, 저장은 코드가 한다. 파일은 모든
작업자가 끝난 뒤 한 번에 쓰므로 중간에 꺼져도 위키가 반쯤 바뀌지 않는다.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime

import openai
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import insert, select

from snaky.core.llm import Effort, LLMOutputError
from snaky.core.tables import episodes, wiki_changes
from snaky.core.types import SourceItem
from snaky.i18n import prompt_name, tr, tw
from snaky.wiki.footnotes import fill_footnotes
from snaky.wiki.indexlog import PageChange, commit_message, prepend_log
from snaky.wiki.ingest import IngestPipeline, PageDraft, prompt_environment, prompt_items
from snaky.wiki.page import footnote_refs, parse_page, render_page
from snaky.wiki.repo import WikiRepo
from snaky.wiki.validate import validate_page

logger = logging.getLogger(__name__)

WRITERS = 8
PLAN_EFFORT: Effort = "none"
WRITE_EFFORT: Effort = "none"
PAGE_ITEM_LIMIT = 25
ATTEMPTS = 2
RATE_LIMIT_WAITS = (5.0, 15.0, 30.0)

_PATH_RE = re.compile(r"(?:topics|decisions|people|meetings)/[\w.-]+|overview|glossary")
_LINK_RE = re.compile(r"\[\[([^\[\]|]+)(?:\|([^\[\]]*))?\]\]")

Report = Callable[[str], None]


class PagePlan(BaseModel):
    path: str
    brief: str = ""
    source_ids: list[int]

    @field_validator("path")
    @classmethod
    def _clean_path(cls, value: str) -> str:
        return value.strip().strip("/").removesuffix(".md")


class SkippedItems(BaseModel):
    source_ids: list[int]
    reason: str = ""


class Plan(BaseModel):
    pages: list[PagePlan]
    skipped: list[SkippedItems] = Field(default_factory=list)


class OmittedItem(BaseModel):
    source_id: int
    reason: str = ""


class WrittenPage(PageDraft):
    omitted: list[OmittedItem] = Field(default_factory=list)


class BatchResult(BaseModel):
    """failed에 없는 에피소드는 모두 처리된 것이다. omitted는 원본 id별 이유."""

    commit: str | None = None
    pages: list[str] = Field(default_factory=list)
    failed: dict[int, str] = Field(default_factory=dict)
    omitted: dict[int, str] = Field(default_factory=dict)


def check_plan(plan: Plan, item_ids: set[int]) -> list[str]:
    """계획에서 빠진 원본, 잘못된 경로, 한쪽에 몰린 배정을 찾는다."""
    errors: list[str] = []
    planned = {item_id for page in plan.pages for item_id in page.source_ids}
    skipped = {item_id for group in plan.skipped for item_id in group.source_ids}
    missing = sorted(item_ids - planned - skipped)
    if missing:
        errors.append(
            tw(
                "pages 에도 skipped 에도 없는 원본: ",
                "Sources missing from both pages and skipped: ",
            )
            + ", ".join(f"s{i}" for i in missing)
        )
    seen: set[str] = set()
    for page in plan.pages:
        if not _PATH_RE.fullmatch(page.path):
            errors.append(tw(f"쓸 수 없는 경로: {page.path}", f"Path not allowed: {page.path}"))
        if page.path in seen:
            errors.append(tw(f"두 번 나온 페이지: {page.path}", f"Page listed twice: {page.path}"))
        seen.add(page.path)
        if len(page.source_ids) > PAGE_ITEM_LIMIT:
            errors.append(
                tw(
                    f"{page.path} 에 원본이 {len(page.source_ids)}개 몰렸다. "
                    f"{PAGE_ITEM_LIMIT}개 이하가 되게 주제를 나눠라",
                    f"{page.path} has {len(page.source_ids)} sources. "
                    f"Split the topic so each page has {PAGE_ITEM_LIMIT} or fewer",
                )
            )
    return errors


def normalize_plan(plan: Plan, item_ids: set[int]) -> Plan:
    """고쳐 쓰게 해도 남은 흠을 코드로 바로잡는다. 빠진 원본은 호출자가 처리한다."""
    merged: dict[str, PagePlan] = {}
    for page in plan.pages:
        ids = [item_id for item_id in dict.fromkeys(page.source_ids) if item_id in item_ids]
        if not ids or not _PATH_RE.fullmatch(page.path):
            continue
        known = merged.get(page.path)
        if known is None:
            merged[page.path] = PagePlan(path=page.path, brief=page.brief, source_ids=ids)
        else:
            known.source_ids = list(dict.fromkeys([*known.source_ids, *ids]))
            known.brief = f"{known.brief}\n{page.brief}".strip()
    return Plan(pages=list(merged.values()), skipped=plan.skipped)


def drop_dead_links(body: str, existing: set[str]) -> str:
    """쓰지 못한 페이지로 가는 링크는 글자만 남긴다."""

    def replace(match: re.Match[str]) -> str:
        path = match.group(1).strip()
        return match.group(0) if path in existing else (match.group(2) or path)

    return _LINK_RE.sub(replace, body)


class BatchPipeline(IngestPipeline):
    """하나씩 처리하는 파이프라인에 묶음 처리를 더한다."""

    async def run_batch(
        self, space: str, episode_ids: list[int], report: Report = lambda text: None
    ) -> BatchResult:
        async with self.space_lock(space):
            return await self._run_batch(space, episode_ids, report)

    async def _run_batch(
        self, space: str, episode_ids: list[int], report: Report
    ) -> BatchResult:
        episode_items = await self._episode_items(episode_ids)
        loaded = await self._load_items(
            sorted({item_id for ids in episode_items.values() for item_id in ids})
        )
        items = {item.id: item for item in loaded if not item.ingest_excluded}
        if not items:
            return BatchResult()

        repo = WikiRepo(self._wiki_root / space)
        repo.ensure_init()
        schema = repo.read("SCHEMA") or ""

        report(
            tr(
                f"목차 짜는 중 ({len(episode_ids):,}건)",
                f"planning pages ({len(episode_ids):,} records)",
            )
        )
        plan = await self._plan(repo, schema, items)
        planned = {item_id for page in plan.pages for item_id in page.source_ids}
        result = BatchResult(
            omitted={
                item_id: group.reason or tw("이유 없음", "no reason given")
                for group in plan.skipped
                for item_id in group.source_ids
                if item_id in items and item_id not in planned
            }
        )

        written, page_errors = await self._write_pages(repo, schema, plan, items, report)
        if written:
            report(tr("저장하는 중", "saving"))
            await self._save(repo, space, plan, written, episode_items, items, result)

        for page in plan.pages:
            if page.path in page_errors:
                continue
            used = footnote_refs(written[page.path].content)
            reasons = {o.source_id: o.reason for o in written[page.path].omitted}
            for item_id in page.source_ids:
                if item_id not in used:
                    result.omitted.setdefault(
                        item_id,
                        reasons.get(item_id)
                        or tw(
                            "이유 없음",
                            "no reason given",
                        ),
                    )
        failed_items = {
            item_id: f"{page.path}: {page_errors[page.path]}"
            for page in plan.pages
            if page.path in page_errors
            for item_id in page.source_ids
        }
        for item_id in items.keys() - planned - result.omitted.keys():
            failed_items[item_id] = tw(
                "편집장이 어느 페이지에도 배정하지 않았다",
                "the editor did not assign it to any page",
            )
        for episode_id, ids in episode_items.items():
            reason = next((failed_items[i] for i in ids if i in failed_items), None)
            if reason is not None:
                result.failed[episode_id] = reason
        return result

    async def _episode_items(self, episode_ids: list[int]) -> dict[int, list[int]]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(episodes.c.id, episodes.c.item_ids).where(
                    episodes.c.id.in_(episode_ids)
                )
            )
            return {int(row.id): [int(i) for i in row.item_ids] for row in rows}

    async def _call[T](self, request: Callable[[], Awaitable[T]]) -> T:
        """속도 제한에 걸리면 쉬었다가 다시 부른다."""
        for wait in RATE_LIMIT_WAITS:
            try:
                return await request()
            except openai.RateLimitError:
                logger.warning(
                    tr(
                        "LLM 속도 제한에 걸려 %.0f초 쉽니다",
                        "Hit the LLM rate limit, waiting %.0f seconds",
                    ),
                    wait,
                )
                await asyncio.sleep(wait)
        return await request()

    async def _plan(
        self, repo: WikiRepo, schema: str, items: dict[int, SourceItem]
    ) -> Plan:
        item_ids = set(items)
        errors: list[str] = []
        plan = Plan(pages=[])
        for _ in range(ATTEMPTS):
            user = (
                prompt_environment()
                .get_template(prompt_name("plan.j2"))
                .render(
                    index_text=repo.read("index") or "",
                    items=prompt_items(list(items.values())),
                    page_item_limit=PAGE_ITEM_LIMIT,
                    errors=errors,
                )
            )
            plan = await self._call(
                lambda user=user: self._llm.chat_json(
                    system=schema, user=user, schema=Plan, effort=PLAN_EFFORT
                )
            )
            errors = check_plan(plan, item_ids)
            if not errors:
                break
        return normalize_plan(plan, item_ids)

    async def _write_pages(
        self,
        repo: WikiRepo,
        schema: str,
        plan: Plan,
        items: dict[int, SourceItem],
        report: Report,
    ) -> tuple[dict[str, WrittenPage], dict[str, str]]:
        links = set(repo.list_pages()) | {page.path for page in plan.pages}
        written: dict[str, WrittenPage] = {}
        errors: dict[str, str] = {}
        seats = asyncio.Semaphore(WRITERS)

        def progress() -> None:
            report(
                tr(
                    f"페이지 쓰는 중 {len(written) + len(errors)}/{len(plan.pages)}",
                    f"writing pages {len(written) + len(errors)}/{len(plan.pages)}",
                )
            )

        async def write(page: PagePlan) -> None:
            async with seats:
                try:
                    draft, problem = await self._write_page(repo, schema, page, items, links)
                except LLMOutputError as exc:
                    draft, problem = None, str(exc)
            if draft is None:
                errors[page.path] = problem
            else:
                written[page.path] = draft
            progress()

        progress()
        async with asyncio.TaskGroup() as group:
            for page in plan.pages:
                group.create_task(write(page))
        return written, errors

    async def _write_page(
        self,
        repo: WikiRepo,
        schema: str,
        page: PagePlan,
        items: dict[int, SourceItem],
        links: set[str],
    ) -> tuple[WrittenPage | None, str]:
        existing = repo.read(page.path)
        errors: list[str] = []
        best: WrittenPage | None = None
        for _ in range(ATTEMPTS):
            user = (
                prompt_environment()
                .get_template(prompt_name("write.j2"))
                .render(
                    path=page.path,
                    brief=page.brief,
                    existing_page=existing
                    if existing is not None
                    else tw(
                        "(새 페이지)",
                        "(new page)",
                    ),
                    items=prompt_items([items[item_id] for item_id in page.source_ids]),
                    links=sorted(links - {page.path}),
                    today=date.today().isoformat(),
                    errors=errors,
                )
            )
            draft = await self._call(
                lambda user=user: self._llm.chat_json(
                    system=schema, user=user, schema=WrittenPage, effort=WRITE_EFFORT
                )
            )
            known = await self._known_ids(page.path, draft.content)
            errors = validate_page(draft.content, page.path, known, links, existing)
            if errors:
                continue
            best = draft
            explained = {o.source_id for o in draft.omitted}
            silent = set(page.source_ids) - footnote_refs(draft.content) - explained
            if not silent:
                break
            # 형식은 맞으므로 버리지 않고, 빠뜨린 원본만 한 번 더 챙기게 한다
            errors = [
                tw(
                    "각주로도 omitted 로도 다루지 않은 원본: ",
                    "Sources neither cited nor listed in omitted: ",
                )
                + ", ".join(f"s{i}" for i in sorted(silent))
            ]
        return best, "; ".join(errors)

    async def _save(
        self,
        repo: WikiRepo,
        space: str,
        plan: Plan,
        written: dict[str, WrittenPage],
        episode_items: dict[int, list[int]],
        items: dict[int, SourceItem],
        result: BatchResult,
    ) -> None:
        briefs = {page.path: page.brief for page in plan.pages}
        existing = set(repo.list_pages()) | set(written)
        changes: list[PageChange] = []
        texts: dict[str, str] = {}
        for path, draft in sorted(written.items()):
            page = parse_page(path, draft.content)
            refs = sorted(footnote_refs(page.body))
            referenced = await self._load_items(refs)
            page.body = fill_footnotes(
                drop_dead_links(page.body, existing), {item.id: item for item in referenced}
            )
            page.meta.sources = refs
            texts[path] = render_page(page)
            reason = (briefs[path].splitlines() or [""])[0][:120]
            changes.append(
                PageChange(
                    path=path, reason=reason, source_ids=sorted(set(refs) & items.keys())
                )
            )

        for path, text in texts.items():
            repo.write(path, text)
        self._write_index(repo, written)
        title = tw(f"밀린 기록 {len(episode_items)}건", f"{len(episode_items)} queued records")
        log_text = repo.read("log") or ""
        repo.write("log", prepend_log(log_text, datetime.now(UTC), "ingest", title, changes))
        result.commit = repo.commit(commit_message("ingest", title, changes))
        result.pages = list(texts)

        # 되돌리기가 에피소드별 기록을 보고 다시 처리할 대상을 찾으므로 하나씩 남긴다
        rows = [
            {
                "space": space,
                "kind": "ingest",
                "episode_id": episode_id,
                "commit": result.commit,
                "pages": [c.path for c in changes if set(c.source_ids) & set(ids)],
                "source_ids": ids,
                "reason": title,
                "ok": True,
            }
            for episode_id, ids in episode_items.items()
        ]
        rows = [row for row in rows if row["pages"]]
        if rows:
            async with self._engine.begin() as conn:
                await conn.execute(insert(wiki_changes), rows)
        for path, text in texts.items():
            await self._indexer.index_page(space, path, text)
