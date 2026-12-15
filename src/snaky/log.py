"""로깅 기본 설정."""

from __future__ import annotations

import logging
import os

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DEFAULT_LEVEL = "INFO"


def configure_logging(level: str | None = None) -> None:
    """루트 로거의 레벨과 형식을 설정한다.

    레벨 우선순위: 인자 → `SNAKY_LOG_LEVEL` 환경 변수 → `INFO`.
    이미 핸들러가 있는 환경에서는 핸들러를 중복 추가하지 않는다.
    """
    resolved = (level or os.environ.get("SNAKY_LOG_LEVEL") or DEFAULT_LEVEL).upper()
    root = logging.getLogger()
    if root.handlers:
        root.setLevel(resolved)
        return
    logging.basicConfig(level=resolved, format=LOG_FORMAT)
