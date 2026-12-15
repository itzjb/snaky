from __future__ import annotations

from snaky.search.chunking import chunk_text


def test_chunk_text_overlap_and_limit():
    text = "가" * 2500

    chunks = chunk_text(text, max_chars=1200, overlap=200)

    assert len(chunks) >= 3
    assert all(len(chunk) <= 1200 for chunk in chunks)
    assert chunks[0][-200:] == chunks[1][:200]
    assert chunks[1][-200:] == chunks[2][:200]


def test_chunk_text_prefers_paragraph_boundary():
    text = "첫 문단." * 60 + "\n\n" + "둘째 문단." * 60 + "\n\n" + "셋째 문단."

    chunks = chunk_text(text, max_chars=600, overlap=100)

    assert chunks[0].endswith("첫 문단.")


def test_chunk_text_empty_returns_no_chunks():
    assert chunk_text("   \n\n ") == []


def test_long_paragraphs_do_not_produce_near_duplicate_chunks() -> None:
    text = "\n\n".join(letter * 1100 for letter in "abcd")

    result = chunk_text(text)

    assert len(result) <= 8
    assert all(len(chunk) <= 1200 for chunk in result)
    assert all(letter * 200 in "".join(result) for letter in "abcd")
