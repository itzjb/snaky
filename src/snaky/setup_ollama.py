"""임베딩 모델을 이 컴퓨터의 Ollama에 설치한다."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from snaky.i18n import tr
from snaky.setup_discovery import DiscoveryError, discover_models

OLLAMA_URL = "http://localhost:11434"
OLLAMA_V1_URL = f"{OLLAMA_URL}/v1"
DOWNLOAD_URL = "https://ollama.com/download"
MAC_APP = Path("/Applications/Ollama.app")
START_TIMEOUT_SECONDS = 20.0
# 큰 파일은 조각 사이가 길게 벌어질 수 있어 읽기 제한만 넉넉히 둔다
PULL_TIMEOUT = httpx.Timeout(10.0, read=300.0)


def recommended_models() -> tuple[tuple[str, str], ...]:
    return (
        (
            "bge-m3",
            tr("1.2GB, 한국어 포함 다국어, 권장", "1.2GB, multilingual, recommended"),
        ),
        ("qwen3-embedding:0.6b", tr("639MB, 다국어, 더 가벼움", "639MB, multilingual, lighter")),
    )


Progress = Callable[[int, int], None]


def same_model(left: str, right: str) -> bool:
    """Ollama는 태그가 없으면 `:latest`로 본다."""
    return left.removesuffix(":latest") == right.removesuffix(":latest")


def installed_models() -> list[str] | None:
    """설치된 모델 목록. Ollama가 응답하지 않으면 None."""
    try:
        return discover_models(OLLAMA_V1_URL, "none")
    except DiscoveryError:
        return None


def ollama_installed() -> bool:
    return shutil.which("ollama") is not None or (
        sys.platform == "darwin" and MAC_APP.exists()
    )


def start_ollama(sleep: Callable[[float], None] = time.sleep) -> bool:
    """Ollama를 켜고 응답할 때까지 기다린다. setup이 끝나도 계속 실행된다."""
    if sys.platform == "darwin" and MAC_APP.exists():
        command = ["open", "-g", "-a", str(MAC_APP)]
    else:
        command = ["ollama", "serve"]
    try:
        subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
    waited = 0.0
    while installed_models() is None:
        if waited >= START_TIMEOUT_SECONDS:
            return False
        sleep(0.5)
        waited += 0.5
    return True


def pull_model(name: str, progress: Progress) -> None:
    """모델을 내려받는다. 중단돼도 다음 실행에서 이어받는다."""
    layers: dict[str, tuple[int, int]] = {}
    finished = False
    try:
        with httpx.stream(
            "POST",
            f"{OLLAMA_URL}/api/pull",
            json={"model": name},
            timeout=PULL_TIMEOUT,
        ) as response:
            if not response.is_success:
                response.read()
                raise DiscoveryError(
                    tr(
                        f"{name} 다운로드 실패: {response.text.strip()}",
                        f"Could not download {name}: {response.text.strip()}",
                    ),
                )
            for line in response.iter_lines():
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("error"):
                    raise DiscoveryError(
                        tr(
                            f"{name} 다운로드 실패: {event['error']}",
                            f"Could not download {name}: {event['error']}",
                        )
                    )
                finished = event.get("status") == "success"
                if event.get("digest") and event.get("total"):
                    layers[event["digest"]] = (
                        int(event.get("completed") or 0),
                        int(event["total"]),
                    )
                    progress(
                        sum(done for done, _ in layers.values()),
                        sum(total for _, total in layers.values()),
                    )
    except (httpx.HTTPError, json.JSONDecodeError) as exc:
        raise DiscoveryError(
            tr(
                f"{name} 다운로드 실패: {exc}",
                f"Could not download {name}: {exc}",
            )
        ) from exc
    if not finished:
        raise DiscoveryError(
            tr(
                f"{name} 다운로드가 끝나기 전에 연결이 끊겼습니다.",
                f"The connection dropped before {name} finished downloading.",
            )
        )
