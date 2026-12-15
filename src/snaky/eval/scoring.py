from statistics import median
from typing import Literal

from pydantic import BaseModel

from snaky.eval.questions import Question

UNKNOWN_PHRASES = ("근거를 찾지 못", "모르겠", "찾을 수 없", "정보가 없")
SENTENCE_ENDINGS = (".", "!", "?", "。", "\n")
TIMING_KEYS = ("search", "llm", "other")


class AnswerRecord(BaseModel):
    question_id: str
    path: Literal["bot", "mcp"]
    text: str
    cited_ids: list[int]
    confident: bool
    seconds: float
    timings: dict[str, float] | None = None


class QuestionResult(BaseModel):
    question_id: str
    path: Literal["bot", "mcp"]
    correct: bool
    citation_ok: bool | None
    fabricated: bool


class Report(BaseModel):
    accuracy: float
    citation_accuracy: float
    reversed_latest: float
    unknown_accuracy: float
    fabrication: float
    median_seconds: float | None
    timing_medians: dict[str, float] | None = None
    per_question: list[QuestionResult]

    def passed(self) -> dict[str, bool]:
        return {
            "accuracy": self.accuracy >= 0.85,
            "citation_accuracy": self.citation_accuracy >= 0.90,
            "reversed_latest": self.reversed_latest >= 0.95,
            "unknown_accuracy": self.unknown_accuracy >= 0.90,
            "fabrication": self.fabrication <= 0.05,
            "median_seconds": self.median_seconds is None or self.median_seconds <= 15,
        }


def is_unknown_text(text: str) -> bool:
    return any(phrase in text for phrase in UNKNOWN_PHRASES)


def first_sentence(text: str) -> str:
    end = min((text.find(e) for e in SENTENCE_ENDINGS if e in text), default=-1)
    return text if end == -1 else text[:end]


def _is_correct(question: Question, answer: AnswerRecord) -> tuple[bool, bool]:
    if question.type == "unanswerable":
        if answer.confident is False or is_unknown_text(answer.text):
            return True, False
        return False, True

    text = answer.text.lower()
    included = all(word.lower() in text for word in question.must_include)
    opening = first_sentence(answer.text).lower()
    contradicts = any(word.lower() in opening for word in question.must_not_claim_current)
    return included and not contradicts, False


def _citation_ok(
    question: Question, answer: AnswerRecord, snippet_ids: dict[str, set[int]]
) -> bool | None:
    if not question.expected_snippets:
        return None
    expected: set[int] = set()
    for snippet in question.expected_snippets:
        expected |= snippet_ids.get(snippet, set())
    return bool(set(answer.cited_ids) & expected)


def _ratio(values: list[bool]) -> float:
    return sum(values) / len(values) if values else 0.0


def score(
    questions: list[Question],
    answers: list[AnswerRecord],
    snippet_ids: dict[str, set[int]],
) -> Report:
    by_id = {question.id: question for question in questions}
    unknown_ids = {answer.question_id for answer in answers} - set(by_id)
    if unknown_ids:
        raise ValueError(f"시험지에 없는 question_id: {sorted(unknown_ids)}")

    results = []
    for answer in answers:
        question = by_id[answer.question_id]
        correct, fabricated = _is_correct(question, answer)
        results.append(
            QuestionResult(
                question_id=answer.question_id,
                path=answer.path,
                correct=correct,
                citation_ok=_citation_ok(question, answer, snippet_ids),
                fabricated=fabricated,
            )
        )

    answered = list(zip(answers, results, strict=True))
    answerable = [(a, r) for a, r in answered if by_id[a.question_id].type != "unanswerable"]
    unanswerable = [(a, r) for a, r in answered if by_id[a.question_id].type == "unanswerable"]
    reversed_answers = [
        (a, r) for a, r in answered if by_id[a.question_id].type == "reversed_decision"
    ]
    cited = [r for _, r in answered if r.citation_ok is not None]
    bot_seconds = [a.seconds for a, _ in answered if a.path == "bot"]
    bot_timings = [
        a.timings for a, _ in answered if a.path == "bot" and a.timings is not None
    ]
    timing_medians = {
        key: median(values)
        for key in TIMING_KEYS
        if (values := [timings[key] for timings in bot_timings if key in timings])
    }

    return Report(
        accuracy=_ratio([r.correct for _, r in answerable]),
        citation_accuracy=_ratio([r.citation_ok is True for r in cited]),
        reversed_latest=_ratio([r.correct for _, r in reversed_answers]),
        unknown_accuracy=_ratio([r.correct for _, r in unanswerable]),
        fabrication=_ratio([r.fabricated for _, r in unanswerable]),
        median_seconds=median(bot_seconds) if bot_seconds else None,
        timing_medians=timing_medians or None,
        per_question=results,
    )
