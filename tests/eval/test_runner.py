from datetime import UTC, datetime

import pytest

from snaky.core.items import upsert_item
from snaky.core.types import Kind, SourceItemIn
from snaky.eval.questions import Question
from snaky.eval.runner import (
    resolve_snippets,
    run_bot_path,
    run_mcp_path,
    url_to_item_ids,
    write_report,
)
from snaky.eval.scoring import QuestionResult, Report

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def make_item(
    *,
    url: str = "https://example.com/items/1",
    content: str = "본문",
    external_id: str = "e1",
    space: str = "demo",
) -> SourceItemIn:
    return SourceItemIn(
        space=space,
        source="github",
        kind=Kind.ISSUE,
        external_id=external_id,
        url=url,
        created_at=NOW,
        updated_at=NOW,
        content=content,
    )


def make_question(**overrides) -> Question:
    fields = {
        "id": "q1",
        "question": "메인 DB는 뭐로 하기로 했어?",
        "type": "fact",
        "must_include": [],
        "must_not_claim_current": [],
        "expected_snippets": [],
    }
    fields.update(overrides)
    return Question(**fields)


async def test_url_to_item_id_mapping(db):
    version_one, _ = await upsert_item(db, make_item(external_id="e1"))
    version_two, _ = await upsert_item(
        db, make_item(external_id="e1", content="고친 본문")
    )
    other, _ = await upsert_item(
        db,
        make_item(
            external_id="e2",
            url="https://example.com/items/2",
            content="다른 항목",
        ),
    )

    mapping = await url_to_item_ids(
        db,
        [
            "https://example.com/items/1",
            "https://example.com/items/2",
            "https://example.com/missing",
        ],
    )

    assert mapping["https://example.com/items/1"] == sorted([version_one.id, version_two.id])
    assert mapping["https://example.com/items/2"] == [other.id]
    assert "https://example.com/missing" not in mapping


async def test_resolve_snippets(db):
    postgres, _ = await upsert_item(
        db,
        make_item(
            external_id="e1",
            content="12/10 회의에서 SQLite에서 PostgreSQL로 전환하자고 했다",
        ),
    )
    percent, _ = await upsert_item(
        db,
        make_item(
            external_id="e2",
            url="https://example.com/items/2",
            content="진행률은 50% 달성했다",
        ),
    )
    await upsert_item(
        db,
        make_item(
            external_id="e3",
            url="https://example.com/items/3",
            content="진행률은 50점 달성했다",
        ),
    )
    underscore, _ = await upsert_item(
        db,
        make_item(
            external_id="e4",
            url="https://example.com/items/4",
            content="v1_2 릴리스 노트",
        ),
    )
    await upsert_item(
        db,
        make_item(
            external_id="e5",
            url="https://example.com/items/5",
            content="v1x2 릴리스 노트",
        ),
    )

    question = make_question(
        expected_snippets=["PostgreSQL로 전환", "50% 달성", "v1_2", "없는 문구"]
    )

    snippets = await resolve_snippets(db, "demo", [question])

    assert snippets["PostgreSQL로 전환"] == {postgres.id}
    assert snippets["50% 달성"] == {percent.id}
    assert snippets["v1_2"] == {underscore.id}
    assert snippets["없는 문구"] == set()


async def test_resolve_snippets_ignores_other_spaces(db):
    await upsert_item(db, make_item(space="other", content="PostgreSQL로 전환"))

    snippets = await resolve_snippets(
        db, "demo", [make_question(expected_snippets=["PostgreSQL로 전환"])]
    )

    assert snippets["PostgreSQL로 전환"] == set()


async def test_run_mcp_path_with_fake_command(db):
    item, _ = await upsert_item(
        db,
        make_item(
            external_id="e1",
            url="https://example.com/issues/1",
            content="배포 서버는 Fly.io",
        ),
    )
    question = make_question(id="q1", question="배포 서버는 어디야?")

    answers = await run_mcp_path(
        [question],
        ["echo", "배포 서버는 Fly.io다. (출처: https://example.com/issues/1)."],
        conn=db,
    )

    assert len(answers) == 1
    answer = answers[0]
    assert answer.question_id == "q1"
    assert answer.path == "mcp"
    assert answer.confident is True
    assert answer.cited_ids == [item.id]
    assert answer.seconds >= 0

    unknown = await run_mcp_path(
        [question],
        ["sh", "-c", "echo '근거를 찾지 못했습니다'"],
        conn=db,
    )

    assert unknown[0].confident is False
    assert unknown[0].cited_ids == []


async def test_run_mcp_path_without_conn_has_no_citations(db):
    question = make_question(id="q1")

    answers = await run_mcp_path(
        [question],
        ["echo", "출처는 https://example.com/issues/1 이다"],
    )

    assert answers[0].cited_ids == []


async def test_run_mcp_path_raises_on_nonzero_exit(db):
    with pytest.raises(RuntimeError, match="실패"):
        await run_mcp_path(
            [make_question()],
            ["sh", "-c", "echo '명령 실패' >&2; exit 3"],
        )


async def test_run_bot_path_records_bot_answers(monkeypatch, tmp_path):
    from snaky.config import (
        EmbeddingConfig,
        EndpointConfig,
        McpConfig,
        Settings,
        SpaceConfig,
    )
    from snaky.core.types import SourceItem
    from snaky.eval import runner as runner_module
    from snaky.serve.answer import AnswerResult, format_reply

    item = SourceItem(
        id=7,
        version=1,
        deleted=False,
        space="demo",
        source="discord",
        kind=Kind.MESSAGE,
        external_id="200/10",
        url="https://discord.com/channels/10/200/10",
        author="alice",
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
        updated_at=datetime(2026, 12, 10, tzinfo=UTC),
        content="DB는 Postgres로 쓴다",
        metadata={"channel_name": "backend"},
    )
    result = AnswerResult(
        known=True,
        text="Postgres를 쓴다.",
        citations=[item],
        nearest=[],
        timings={"search": 0.12, "llm": 0.84, "other": 0.04},
    )
    calls: list[tuple[str, str]] = []

    async def fake_answer(engine, llm, searcher, repo, space, question):
        calls.append((space, question))
        return result

    class DummyEngine:
        disposed = False

        async def dispose(self) -> None:
            self.disposed = True

    class DummyLLM:
        closed = False

        async def aclose(self) -> None:
            self.closed = True

    settings = Settings(
        llm=EndpointConfig(base_url="http://localhost/v1", model="test"),
        embeddings=EmbeddingConfig(
            base_url="http://localhost/v1", model="test-embed", dim=8
        ),
        database_url="postgresql+psycopg://unused",
        wiki_root=tmp_path,
        spaces={"demo": SpaceConfig()},
        mcp=McpConfig(space="demo"),
    )
    engine = DummyEngine()
    llm = DummyLLM()
    monkeypatch.setattr(runner_module, "make_engine", lambda url: engine)
    monkeypatch.setattr(runner_module, "LLMClient", lambda llm_cfg, emb_cfg: llm)
    monkeypatch.setattr(runner_module, "answer_question", fake_answer)

    answers = await run_bot_path(
        settings, [make_question(id="q1", question="DB 뭐 써?")]
    )

    assert len(answers) == 1
    answer = answers[0]
    assert answer.question_id == "q1"
    assert answer.path == "bot"
    assert answer.text == format_reply(result)
    assert answer.cited_ids == [item.id]
    assert answer.confident is True
    assert answer.seconds >= 0
    assert answer.timings == {"search": 0.12, "llm": 0.84, "other": 0.04}
    assert calls == [("demo", "DB 뭐 써?")]
    assert engine.disposed is True
    assert llm.closed is True


def test_report_file_contains_thresholds(tmp_path):
    report = Report(
        accuracy=0.80,
        citation_accuracy=0.95,
        reversed_latest=0.96,
        unknown_accuracy=0.91,
        fabrication=0.04,
        median_seconds=12.5,
        per_question=[
            QuestionResult(
                question_id="q1",
                path="mcp",
                correct=True,
                citation_ok=True,
                fabricated=False,
            )
        ],
    )
    meta = {
        "model": "test-model",
        "commit": "abc1234",
        "prompt_sha": "deadbeef",
    }

    path = write_report(report, meta, tmp_path / "results")

    assert path.exists()
    assert path.parent == tmp_path / "results"
    assert path.suffix == ".md"
    body = path.read_text(encoding="utf-8")
    for threshold in ["0.85", "0.90", "0.95", "0.05", "15"]:
        assert threshold in body
    for value in meta.values():
        assert value in body
    assert "q1" in body
    assert "0.80" in body


def test_report_file_contains_timing_breakdown(tmp_path):
    report = Report(
        accuracy=1.0,
        citation_accuracy=1.0,
        reversed_latest=1.0,
        unknown_accuracy=1.0,
        fabrication=0.0,
        median_seconds=1.25,
        timing_medians={"search": 0.12, "llm": 1.10, "other": 0.03},
        per_question=[],
    )

    path = write_report(report, {}, tmp_path / "results")
    body = path.read_text(encoding="utf-8")

    assert "## 응답 시간 분해" in body
    for value in ["0.12초", "1.10초", "0.03초"]:
        assert value in body
