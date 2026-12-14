from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel

QuestionType = Literal[
    "fact",
    "decision",
    "reversed_decision",
    "cross_source",
    "unanswerable",
    "non_decision",
]


class Question(BaseModel):
    id: str
    question: str
    type: QuestionType
    must_include: list[str] = []
    must_not_claim_current: list[str] = []
    expected_snippets: list[str] = []


def load_questions(path: Path) -> list[Question]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return [Question.model_validate(item) for item in data]
