"""테스트 공통 설정."""

import pytest

from snaky.core.llm import FakeLLM


@pytest.fixture
def fake_llm() -> FakeLLM:
    """네트워크 없이 쓰는 LLM 대역. 응답이 필요한 테스트는 직접 FakeLLM을 만든다."""
    return FakeLLM(replies=lambda system, user: "{}")

