from pathlib import Path

from snaky.eval.questions import load_questions

ROOT = Path(__file__).resolve().parents[2]


def test_expected_snippets_exist_in_scenarios():
    questions = load_questions(ROOT / "eval" / "questions.yaml")
    scenario_texts = [
        path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "eval" / "scenarios").glob("*.md"))
    ]
    assert scenario_texts

    missing = [
        (question.id, snippet)
        for question in questions
        for snippet in question.expected_snippets
        if not any(snippet in text for text in scenario_texts)
    ]

    assert missing == []
