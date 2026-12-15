from __future__ import annotations

CHUNK_CHARS = 1200


def chunk_text(text: str, max_chars: int = CHUNK_CHARS, overlap: int = 200) -> list[str]:
    """본문을 `max_chars` 이하 청크로 나눈다.

    문단 경계(`\\n\\n`)를 우선하고, 문단 하나가 한도를 넘으면 글자 단위로 자른다.
    이웃한 청크는 최대 `overlap` 글자만큼 겹친다.
    """
    if not text.strip():
        return []
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    overlap = max(0, min(overlap, max_chars - 1))

    chunks: list[str] = []
    start = 0
    length = len(text)
    while start < length:
        end = min(start + max_chars, length)
        if end < length:
            # 겹친 구간 안에서 자르면 한 글자씩만 나아가며 같은 청크를 수백 개 만든다
            boundary = text.rfind("\n\n", start + overlap + 1, end)
            if boundary > start:
                end = boundary
        chunks.append(text[start:end])
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks
