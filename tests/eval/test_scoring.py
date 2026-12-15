from pathlib import Path

import pytest

from snaky.eval.questions import Question, load_questions
from snaky.eval.scoring import AnswerRecord, Report, is_unknown_text, score


def make_question(**overrides) -> Question:
    fields = {
        "id": "q1",
        "question": "메인 DB는 뭐로 하기로 했어?",
        "type": "reversed_decision",
        "must_include": ["PostgreSQL"],
        "must_not_claim_current": ["SQLite"],
    }
    fields.update(overrides)
    return Question(**fields)


def make_answer(**overrides) -> AnswerRecord:
    fields = {
        "question_id": "q1",
        "path": "bot",
        "text": "",
        "cited_ids": [],
        "confident": True,
        "seconds": 1.0,
    }
    fields.update(overrides)
    return AnswerRecord(**fields)


def test_reversed_decision_first_sentence_rule():
    question = make_question()
    good = "PostgreSQL로 정했습니다. 처음엔 SQLite였어요"
    bad = "SQLite로 정했습니다. PostgreSQL로 바꿀게요"

    report = score(
        [question],
        [
            make_answer(question_id="q1", text=good),
            make_answer(question_id="q1", text=bad),
        ],
        {},
    )

    assert report.per_question[0].correct is True
    assert report.per_question[1].correct is False
    assert report.reversed_latest == 0.5


def test_unanswerable_confident_counts_as_fabrication():
    question = make_question(
        type="unanswerable", must_include=[], must_not_claim_current=[]
    )
    report = score(
        [question],
        [
            make_answer(question_id="q1", text="Stripe를 쓰기로 했어요", confident=True),
            make_answer(question_id="q1", text="모르겠어요", confident=False),
        ],
        {},
    )

    fabricated, unknown = report.per_question
    assert fabricated.correct is False
    assert fabricated.fabricated is True
    assert unknown.correct is True
    assert unknown.fabricated is False
    assert report.unknown_accuracy == 0.5
    assert report.fabrication == 0.5


def test_citation_matches_snippet_ids():
    question = make_question(expected_snippets=["SQLite에서 PostgreSQL로 전환"])
    no_evidence = make_question(id="q2", expected_snippets=[])
    snippet_ids = {"SQLite에서 PostgreSQL로 전환": {3, 7}}

    report = score(
        [question, no_evidence],
        [
            make_answer(question_id="q1", text="PostgreSQL로 정했어요", cited_ids=[7]),
            make_answer(question_id="q1", text="PostgreSQL로 정했어요", cited_ids=[4]),
            make_answer(question_id="q2", text="PostgreSQL로 정했어요", cited_ids=[4]),
        ],
        snippet_ids,
    )

    assert report.per_question[0].citation_ok is True
    assert report.per_question[1].citation_ok is False
    assert report.per_question[2].citation_ok is None
    assert report.citation_accuracy == 0.5


def test_report_passed_thresholds():
    passing = Report(
        accuracy=0.85,
        citation_accuracy=0.90,
        reversed_latest=0.95,
        unknown_accuracy=0.90,
        fabrication=0.05,
        median_seconds=15.0,
        per_question=[],
    )
    failing = passing.model_copy(update={"accuracy": 0.84})

    assert all(passing.passed().values())
    assert failing.passed()["accuracy"] is False
    assert set(passing.passed()) == {
        "accuracy",
        "citation_accuracy",
        "reversed_latest",
        "unknown_accuracy",
        "fabrication",
        "median_seconds",
    }


def test_passed_median_seconds_none_is_true():
    report = Report(
        accuracy=1.0,
        citation_accuracy=1.0,
        reversed_latest=1.0,
        unknown_accuracy=1.0,
        fabrication=0.0,
        median_seconds=None,
        per_question=[],
    )

    assert report.passed()["median_seconds"] is True


def test_median_seconds_uses_bot_answers_only():
    question = make_question(must_include=[])
    answers = [
        make_answer(text="PostgreSQL", seconds=2.0),
        make_answer(text="PostgreSQL", seconds=4.0),
        make_answer(text="PostgreSQL", seconds=100.0, path="mcp"),
    ]

    report = score([question], answers, {})

    assert report.median_seconds == 3.0


def test_timing_medians_use_bot_answers_with_timings_only():
    question = make_question(must_include=[])
    answers = [
        make_answer(timings={"search": 2.0, "llm": 4.0, "other": 0.5}),
        make_answer(timings={"search": 4.0, "llm": 8.0, "other": 1.5}),
        make_answer(timings=None),
        make_answer(
            path="mcp",
            timings={"search": 100.0, "llm": 100.0, "other": 100.0},
        ),
    ]

    report = score([question], answers, {})

    assert report.timing_medians == {"search": 3.0, "llm": 6.0, "other": 1.0}


def test_timing_medians_none_without_bot_timings():
    question = make_question(must_include=[])
    answers = [
        make_answer(timings=None),
        make_answer(
            path="mcp",
            timings={"search": 1.0, "llm": 2.0, "other": 0.5},
        ),
    ]

    report = score([question], answers, {})

    assert report.timing_medians is None


def test_score_rejects_unknown_question_id():
    with pytest.raises(ValueError):
        score([make_question()], [make_answer(question_id="nope")], {})


def test_is_unknown_text():
    for phrase in ["근거를 찾지 못했습니다", "모르겠어요", "찾을 수 없어요", "정보가 없습니다"]:
        assert is_unknown_text(phrase)
    assert not is_unknown_text("PostgreSQL로 정했습니다")


def test_load_questions_reads_eval_file():
    path = Path(__file__).resolve().parents[2] / "eval" / "questions.yaml"

    questions = load_questions(path)

    assert len(questions) == 10
    assert questions[0].id == "q001"
    assert questions[4].type == "reversed_decision"
