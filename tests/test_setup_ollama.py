from __future__ import annotations

import json

import httpx
import pytest
import respx

from snaky import setup_ollama
from snaky.setup_discovery import DiscoveryError
from snaky.setup_ollama import pull_model, same_model, start_ollama

PULL_URL = "http://localhost:11434/api/pull"


def _stream(*events: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, text="\n".join(json.dumps(event) for event in events))


@respx.mock
def test_pull_model_reports_progress_across_layers() -> None:
    route = respx.post(PULL_URL).mock(
        return_value=_stream(
            {"status": "pulling manifest"},
            {"status": "pulling a", "digest": "a", "total": 100},
            {"status": "pulling a", "digest": "a", "total": 100, "completed": 100},
            {"status": "pulling b", "digest": "b", "total": 50, "completed": 25},
            {"status": "success"},
        )
    )
    seen: list[tuple[int, int]] = []

    pull_model("bge-m3", lambda done, total: seen.append((done, total)))

    assert seen == [(0, 100), (100, 100), (125, 150)]
    assert json.loads(route.calls[0].request.content) == {"model": "bge-m3"}


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        _stream({"status": "pulling manifest"}, {"error": "file does not exist"}),
        httpx.Response(500, text="no space left"),
        _stream({"status": "pulling manifest"}),
    ],
)
def test_pull_model_fails_unless_stream_ends_in_success(response: httpx.Response) -> None:
    respx.post(PULL_URL).mock(return_value=response)

    with pytest.raises(DiscoveryError):
        pull_model("nope", lambda done, total: None)


def test_same_model_ignores_latest_tag() -> None:
    assert same_model("bge-m3", "bge-m3:latest")
    assert not same_model("qwen3-embedding:0.6b", "qwen3-embedding:latest")


def test_start_ollama_gives_up_after_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_ollama.subprocess, "Popen", lambda *args, **kwargs: None)
    monkeypatch.setattr(setup_ollama, "installed_models", lambda: None)
    waits: list[float] = []

    assert start_ollama(sleep=waits.append) is False
    assert sum(waits) == setup_ollama.START_TIMEOUT_SECONDS
