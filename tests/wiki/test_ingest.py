"""ingest 파이프라인 테스트: 추출·재작성·검사·반영."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

from sqlalchemy import select

from snaky.core.items import upsert_item
from snaky.core.llm import FakeLLM
from snaky.core.tables import DIM, wiki_changes
from snaky.core.types import Kind, SourceItemIn
from snaky.search.indexer import Indexer
from snaky.search.searcher import Searcher
from snaky.wiki.episodes import touch_episode
from snaky.wiki.ingest import DecisionClaim, IngestPipeline, prompt_items
from snaky.wiki.page import history_rows, parse_page
from snaky.wiki.repo import WikiRepo

BASE = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


def make_item(**overrides: object) -> SourceItemIn:
    values: dict[str, object] = {
        "space": "demo",
        "source": "discord",
        "kind": Kind.MESSAGE,
        "external_id": "m1",
        "url": "https://discord.com/channels/1/2/m1",
        "author": "alice",
        "created_at": BASE,
        "updated_at": BASE,
        "title": None,
        "content": "hello",
        "metadata": {"channel_id": "1", "channel_name": "backend"},
    }
    values.update(overrides)
    return SourceItemIn.model_validate(values)


async def make_episode(
    db, items: list[SourceItemIn], *, final: bool = False
) -> tuple[int, list[int]]:
    """원본 항목을 저장하고 한 에피소드로 묶은 뒤 커밋한다."""
    stored_ids: list[int] = []
    episode_id = 0
    for item in items:
        stored, _ = await upsert_item(db, item)
        stored_ids.append(stored.id)
        episode_id = await touch_episode(db, stored, "live", BASE, ready_now=True, final=final)
    await db.commit()
    return episode_id, stored_ids


def json_reply(**values: object) -> str:
    return json.dumps(values, ensure_ascii=False)


def draft_reply(content: str, summary: str = "한 줄 요약") -> str:
    return json_reply(content=content, summary=summary)


def make_pipeline(db, llm: FakeLLM, tmp_path: Path) -> IngestPipeline:
    return IngestPipeline(
        db.engine,
        llm,
        Searcher(db.engine, llm),
        Indexer(db.engine, llm),
        tmp_path,
    )


def test_decision_claim_normalizes_datetime_string_to_date() -> None:
    claim = DecisionClaim.model_validate(
        {
            "topic": "메인 DB",
            "decision": "PostgreSQL 사용",
            "status": "decided",
            "previous": "SQLite",
            "at": "2026-12-10 12:00",
            "source_ids": [1],
        }
    )

    assert claim.at == date(2026, 12, 10)


def test_decision_claim_normalizes_empty_list_previous_to_none() -> None:
    claim = DecisionClaim.model_validate(
        {
            "topic": "메인 DB",
            "decision": "PostgreSQL 사용",
            "status": "decided",
            "previous": [],
            "at": "2026-12-10",
            "source_ids": [1],
        }
    )

    assert claim.previous is None


def test_decision_claim_normalizes_single_item_list_previous() -> None:
    claim = DecisionClaim.model_validate(
        {
            "topic": "메인 DB",
            "decision": "PostgreSQL 사용",
            "status": "decided",
            "previous": ["SQLite"],
            "at": "2026-12-10",
            "source_ids": [1],
        }
    )

    assert claim.previous == "SQLite"


def test_decision_claim_normalizes_multi_item_list_previous() -> None:
    claim = DecisionClaim.model_validate(
        {
            "topic": "메인 DB",
            "decision": "PostgreSQL 사용",
            "status": "decided",
            "previous": ["A", "B"],
            "at": "2026-12-10",
            "source_ids": [1],
        }
    )

    assert claim.previous == "A, B"


def test_decision_claim_normalizes_datetime_to_date() -> None:
    claim = DecisionClaim(
        topic="메인 DB",
        decision="PostgreSQL 사용",
        status="decided",
        previous="SQLite",
        at=datetime(2026, 12, 10, 12, 0),
        source_ids=[1],
    )

    assert claim.at == date(2026, 12, 10)


async def test_episode_creates_decision_page_and_commit(db, tmp_path: Path) -> None:
    item = make_item(content="메인 DB를 SQLite에서 PostgreSQL로 바꾸기로 했다.")
    episode_id, (item_id,) = await make_episode(db, [item], final=True)

    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{item_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{item_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{item_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{item_id}] |\n"
    )
    extraction = json_reply(
        facts=[{"text": "PostgreSQL로 바꾼다", "source_ids": [item_id]}],
        decisions=[
            {
                "topic": "메인 DB",
                "decision": "PostgreSQL 사용",
                "status": "decided",
                "previous": "SQLite",
                "at": "2026-12-14",
                "source_ids": [item_id],
            }
        ],
        targets=[{"path": "decisions/main-db", "reason": "결정 반영"}],
    )
    llm = FakeLLM(replies=[extraction, draft_reply(page, "PostgreSQL을 쓴다")], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert result.commit is not None
    assert [change.path for change in result.changes] == ["decisions/main-db"]

    repo = WikiRepo(tmp_path / "demo")
    assert repo.head() == result.commit
    text = repo.read("decisions/main-db")
    assert text is not None
    assert f"[^s{item_id}]: Discord #backend · 2026-12-14 · {item.url}" in text

    log = repo.read("log")
    assert log is not None
    lines = log.splitlines()
    assert lines[0] == "# 변경 기록"
    assert "· ingest · Discord #backend 2026-12-14" in lines[2]

    rows = (await db.execute(select(wiki_changes))).mappings().all()
    assert len(rows) == 1
    assert rows[0]["ok"] is True
    assert rows[0]["commit"] == result.commit
    assert rows[0]["pages"] == ["decisions/main-db"]


async def test_missing_summary_falls_back_to_title(db, tmp_path: Path) -> None:
    item = make_item(content="메인 DB를 SQLite에서 PostgreSQL로 바꾸기로 했다.")
    episode_id, (item_id,) = await make_episode(db, [item], final=True)

    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{item_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{item_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{item_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{item_id}] |\n"
    )
    extraction = json_reply(
        facts=[],
        decisions=[],
        targets=[{"path": "decisions/main-db", "reason": "결정 반영"}],
    )
    # summary 를 빼고 content 만 내는 응답
    llm = FakeLLM(replies=[extraction, json_reply(content=page)], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert result.commit is not None
    repo = WikiRepo(tmp_path / "demo")
    assert repo.read("decisions/main-db") is not None
    index = repo.read("index")
    assert index is not None
    assert "- [[decisions/main-db]] — 메인 DB" in index


async def test_target_path_md_extension_is_normalized(db, tmp_path: Path) -> None:
    item = make_item(content="메인 DB를 SQLite에서 PostgreSQL로 바꾸기로 했다.")
    episode_id, (item_id,) = await make_episode(db, [item], final=True)

    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{item_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{item_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{item_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{item_id}] |\n"
    )
    extraction = json_reply(
        facts=[],
        decisions=[],
        targets=[{"path": "decisions/main-db.md", "reason": "결정 반영"}],
    )
    llm = FakeLLM(replies=[extraction, draft_reply(page, "PostgreSQL을 쓴다")], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    repo = WikiRepo(tmp_path / "demo")
    pages = repo.list_pages()
    assert "decisions/main-db" in pages
    assert "decisions/main-db.md" not in pages
    assert repo.read("decisions/main-db") is not None

    index = repo.read("index")
    assert index is not None
    assert "[[decisions/main-db]]" in index
    assert "[[decisions/main-db.md]]" not in index

    rows = (await db.execute(select(wiki_changes))).mappings().all()
    assert len(rows) == 1
    assert rows[0]["pages"] == ["decisions/main-db"]


async def test_reserved_targets_are_skipped(db, tmp_path: Path) -> None:
    item = make_item(content="메인 DB를 SQLite에서 PostgreSQL로 바꾸기로 했다.")
    episode_id, (item_id,) = await make_episode(db, [item], final=True)

    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{item_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{item_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{item_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{item_id}] |\n"
    )
    extraction = json_reply(
        facts=[],
        decisions=[],
        targets=[
            {"path": "index.md", "reason": "목차 갱신"},
            {"path": "decisions/main-db.md", "reason": "결정 반영"},
        ],
    )
    llm = FakeLLM(replies=[extraction, draft_reply(page, "PostgreSQL을 쓴다")], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert [change.path for change in result.changes] == ["decisions/main-db"]

    repo = WikiRepo(tmp_path / "demo")
    assert not (tmp_path / "demo" / "index.md.md").exists()
    index = repo.read("index")
    assert index is not None
    assert "[[decisions/main-db]]" in index
    assert repo.list_pages() == ["decisions/main-db", "overview"]

    rows = (await db.execute(select(wiki_changes))).mappings().all()
    assert len(rows) == 1
    assert rows[0]["pages"] == ["decisions/main-db"]


async def test_invalid_page_retried_then_episode_rejected(db, tmp_path: Path) -> None:
    item = make_item(content="없는 자료를 인용하는 에피소드")
    episode_id, _ids = await make_episode(db, [item])

    repo = WikiRepo(tmp_path / "demo")
    repo.ensure_init()
    head = repo.head()

    bad_page = (
        "---\n"
        "title: 잘못된 페이지\n"
        "type: topic\n"
        "updated: 2026-12-14\n"
        "sources: [s999999]\n"
        "---\n\n"
        "# 잘못된 페이지\n\n"
        "없는 자료를 인용한다.[^s999999]\n"
    )
    extraction = json_reply(
        facts=[], decisions=[], targets=[{"path": "topics/bad", "reason": "새 주제"}]
    )
    llm = FakeLLM(replies=[extraction, draft_reply(bad_page), draft_reply(bad_page)], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is False
    assert result.commit is None
    assert result.errors
    assert repo.head() == head
    assert repo.read("topics/bad") is None
    assert len(llm.calls) == 3

    rows = (await db.execute(select(wiki_changes))).mappings().all()
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["error"]


async def test_excluded_items_not_sent_to_llm(db, tmp_path: Path) -> None:
    normal = make_item(external_id="m1", content="Postgres로 바꾼다")
    secret = make_item(external_id="m2", content="봇 질문 비밀 내용", ingest_excluded=True)
    episode_id, _ids = await make_episode(db, [normal, secret])

    extraction = json_reply(facts=[], decisions=[], targets=[])
    llm = FakeLLM(replies=[extraction], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    prompts = [user for _system, user in llm.calls]
    assert prompts
    assert all("봇 질문 비밀 내용" not in prompt for prompt in prompts)
    assert any("Postgres로 바꾼다" in prompt for prompt in prompts)


async def test_open_pr_prompt_marks_discussion(db, tmp_path: Path) -> None:
    pr = make_item(
        source="github",
        kind=Kind.PR,
        external_id="acme/repo#pr42",
        url="https://github.com/acme/repo/pull/42",
        content="인증을 세션으로 바꾸자는 논의",
        metadata={},
    )
    episode_id, _ids = await make_episode(db, [pr], final=False)

    extraction = json_reply(facts=[], decisions=[], targets=[])
    llm = FakeLLM(replies=[extraction], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert any("논의 중" in user for _system, user in llm.calls)


async def test_reversed_decision_keeps_history(db, tmp_path: Path) -> None:
    old_item, _ = await upsert_item(
        db, make_item(external_id="old", content="SQLite로 시작하기로 했다")
    )
    await db.commit()

    new_item, _ = await upsert_item(db, make_item(external_id="new", content="PostgreSQL로 바꾼다"))
    episode_id = await touch_episode(db, new_item, "live", BASE, ready_now=True, final=True)
    await db.commit()

    repo = WikiRepo(tmp_path / "demo")
    repo.ensure_init()
    repo.write(
        "decisions/main-db",
        (
            "---\n"
            "title: 메인 DB\n"
            "type: decision\n"
            "status: current\n"
            "updated: 2026-12-03\n"
            "decided: 2026-12-03\n"
            f"sources: [s{old_item.id}]\n"
            "---\n\n"
            "# 메인 DB: SQLite\n\n"
            "## 현재 결정\n"
            f"SQLite 사용.[^s{old_item.id}]\n\n"
            "## 이유\n"
            f"단순함.[^s{old_item.id}]\n\n"
            "## 이력\n"
            "| 날짜 | 결정 | 근거 |\n"
            "|---|---|---|\n"
            f"| 2026-12-03 | SQLite로 시작 | [^s{old_item.id}] |\n"
        ),
    )
    repo.commit("ingest: SQLite 결정")

    old_id = old_item.id
    new_id = new_item.id
    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{old_id}, s{new_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{new_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{new_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{new_id}] |\n"
        f"| 2026-12-03 | SQLite로 시작 | [^s{old_id}] |\n"
    )
    extraction = json_reply(
        facts=[],
        decisions=[
            {
                "topic": "메인 DB",
                "decision": "PostgreSQL 사용",
                "status": "reversed",
                "previous": "SQLite",
                "at": "2026-12-14",
                "source_ids": [new_id],
            }
        ],
        targets=[{"path": "decisions/main-db", "reason": "결정 변경"}],
    )
    llm = FakeLLM(replies=[extraction, draft_reply(page)], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    text = repo.read("decisions/main-db")
    assert text is not None
    parsed = parse_page("decisions/main-db", text)
    rows = history_rows(parsed.body)
    assert len(rows) == 2
    current = parsed.body.split("## 현재 결정", 1)[1].split("##", 1)[0]
    assert "PostgreSQL" in current


async def rewrite_prompt_for_decision(db, tmp_path: Path) -> str:
    """결정 페이지 재작성 프롬프트(두 번째 LLM 호출의 user)를 돌려준다."""
    item = make_item(content="메인 DB를 SQLite에서 PostgreSQL로 바꾸기로 했다.")
    episode_id, (item_id,) = await make_episode(db, [item], final=True)

    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{item_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{item_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{item_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{item_id}] |\n"
    )
    extraction = json_reply(
        facts=[],
        decisions=[],
        targets=[{"path": "decisions/main-db", "reason": "결정 반영"}],
    )
    llm = FakeLLM(replies=[extraction, draft_reply(page, "PostgreSQL을 쓴다")], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert len(llm.calls) == 2
    _system, user = llm.calls[1]
    return user


async def test_rewrite_prompt_requires_decision_sections(db, tmp_path: Path) -> None:
    prompt = await rewrite_prompt_for_decision(db, tmp_path)

    assert "type=decision 이면" in prompt
    assert "## 현재 결정" in prompt
    assert "## 이유" in prompt
    assert "## 이력" in prompt


async def test_rewrite_prompt_matches_type_to_folder(db, tmp_path: Path) -> None:
    prompt = await rewrite_prompt_for_decision(db, tmp_path)

    assert "decisions/ 가 아닌 경로에는 type=decision 을 쓰지 않는다" in prompt
    assert "decisions→decision" in prompt
    assert "topics→topic" in prompt
    assert "people→person" in prompt
    assert "meetings→meeting" in prompt


async def test_episode_accepts_decision_at_with_time(db, tmp_path: Path) -> None:
    item = make_item(content="메인 DB를 SQLite에서 PostgreSQL로 바꾸기로 했다.")
    episode_id, (item_id,) = await make_episode(db, [item], final=True)

    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{item_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{item_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{item_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{item_id}] |\n"
    )
    extraction = json_reply(
        facts=[],
        decisions=[
            {
                "topic": "메인 DB",
                "decision": "PostgreSQL 사용",
                "status": "decided",
                "previous": "SQLite",
                "at": "2026-12-14 12:00",
                "source_ids": [item_id],
            }
        ],
        targets=[{"path": "decisions/main-db", "reason": "결정 반영"}],
    )
    llm = FakeLLM(replies=[extraction, draft_reply(page, "PostgreSQL을 쓴다")], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert result.commit is not None
    assert [change.path for change in result.changes] == ["decisions/main-db"]
    repo = WikiRepo(tmp_path / "demo")
    assert repo.read("decisions/main-db") is not None


async def test_extract_prompt_includes_previous_version_diff(db, tmp_path: Path) -> None:
    diff = "--- previous\n+++ current\n-옛 결정\n+새 결정"
    item = make_item(
        source="notion",
        kind=Kind.PAGE,
        external_id="1111aaaa-2222-3333-4444-555566667777",
        url="https://www.notion.so/1111aaaa222233334444555566667777",
        title="결제 설계",
        content="새 결정",
        metadata={"properties": {"Name": "결제 설계"}, "diff": diff},
    )
    episode_id, _ids = await make_episode(db, [item])
    extraction = json_reply(facts=[], decisions=[], targets=[])
    llm = FakeLLM(replies=[extraction], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert len(llm.calls) == 1
    _system, user = llm.calls[0]
    assert "이전 버전과의 차이" in user
    assert "-옛 결정" in user
    assert "+새 결정" in user


async def test_episode_accepts_decision_previous_as_list(db, tmp_path: Path) -> None:
    item = make_item(content="메인 DB를 SQLite에서 PostgreSQL로 바꾸기로 했다.")
    episode_id, (item_id,) = await make_episode(db, [item], final=True)

    page = (
        "---\n"
        "title: 메인 DB\n"
        "type: decision\n"
        "status: current\n"
        "updated: 2026-12-14\n"
        "decided: 2026-12-14\n"
        f"sources: [s{item_id}]\n"
        "---\n\n"
        "# 메인 DB: PostgreSQL\n\n"
        "## 현재 결정\n"
        f"PostgreSQL 사용.[^s{item_id}]\n\n"
        "## 이유\n"
        f"동시 쓰기 문제.[^s{item_id}]\n\n"
        "## 이력\n"
        "| 날짜 | 결정 | 근거 |\n"
        "|---|---|---|\n"
        f"| 2026-12-14 | SQLite → PostgreSQL | [^s{item_id}] |\n"
    )
    extraction = json_reply(
        facts=[],
        decisions=[
            {
                "topic": "메인 DB",
                "decision": "PostgreSQL 사용",
                "status": "decided",
                "previous": [],
                "at": "2026-12-14",
                "source_ids": [item_id],
            }
        ],
        targets=[{"path": "decisions/main-db", "reason": "결정 반영"}],
    )
    llm = FakeLLM(replies=[extraction, draft_reply(page, "PostgreSQL을 쓴다")], dim=DIM)

    result = await make_pipeline(db, llm, tmp_path).run_episode(episode_id)

    assert result.ok is True
    assert result.commit is not None
    assert [change.path for change in result.changes] == ["decisions/main-db"]
    repo = WikiRepo(tmp_path / "demo")
    assert repo.read("decisions/main-db") is not None


async def test_database_row_without_body_shows_its_properties(db) -> None:
    item, _ = await upsert_item(
        db,
        make_item(
            source="notion",
            kind=Kind.PAGE,
            title="user_id",
            content="",
            metadata={
                "properties": {
                    "이름": "user_id",
                    "타입": "BIGINT",
                    "태그": ["PK", "필수"],
                    "설명": None,
                }
            },
        ),
    )

    assert prompt_items([item])[0]["content"] == "- 타입: BIGINT\n- 태그: PK, 필수"
