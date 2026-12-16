"""Docker 기반 Postgres 컨테이너 관리."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from typing import cast
from urllib.parse import quote

from sqlalchemy.engine import make_url

from snaky.i18n import tr

IMAGE = "pgvector/pgvector:pg16"
CONTAINER = "snaky-postgres"
VOLUME = "snaky-pgdata"
MANAGED_LABEL = "snaky.managed=true"

READY_INTERVAL = 1.0

Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]


class PostgresError(RuntimeError):
    """Docker Postgres 관리 중 발생한 오류."""


def database_url(port: int, password: str) -> str:
    quoted = quote(password, safe="")
    return f"postgresql+psycopg://snaky:{quoted}@127.0.0.1:{port}/snaky"


def password_from_url(url: str) -> str:
    return make_url(url).password or ""


def default_runner(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, check=False)


def _call(
    runner: Runner, args: list[str], action: str
) -> subprocess.CompletedProcess[str]:
    try:
        return runner(args)
    except FileNotFoundError as exc:
        raise PostgresError(
            tr(
                "Docker CLI를 찾을 수 없습니다. Docker를 설치하고 `docker` 명령이 PATH에 "
                "있는지 확인하세요.",
                "Docker was not found. Install Docker and check that the `docker` command is in your PATH.",
            )
        ) from exc
    except OSError as exc:
        raise PostgresError(
            tr(
                f"Docker 명령을 실행하지 못했습니다 ({action}): {exc}. "
                "Docker 데몬이 실행 중인지 확인하세요.",
                f"Could not run Docker ({action}): {exc}. Check that Docker is running.",
            )
        ) from exc


def _run(
    args: list[str], runner: Runner, *, action: str
) -> subprocess.CompletedProcess[str]:
    result = _call(runner, args, action)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        message = tr(
            f"Docker 명령 실패 ({action}): `{' '.join(args[:3])}`",
            f"Docker command failed ({action}): `{' '.join(args[:3])}`",
        )
        if detail:
            message += f" — {detail}"
        message += tr(
            "\nDocker가 설치되어 있고 데몬이 실행 중인지 확인하세요.",
            "\nCheck that Docker is installed and running.",
        )
        raise PostgresError(message)
    return result


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return cast(dict[str, object], value)
    return {}


def _inspect(runner: Runner) -> dict[str, object] | None:
    args = [
        "docker",
        "inspect",
        "--type",
        "container",
        "--format",
        "{{json .}}",
        CONTAINER,
    ]
    result = _call(runner, args, tr("컨테이너 확인", "inspect container"))
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PostgresError(
            tr(
                f"컨테이너 '{CONTAINER}' 정보를 해석하지 못했습니다: {exc}",
                f"Could not read the details of container '{CONTAINER}': {exc}",
            )
        ) from exc
    if not isinstance(data, dict):
        raise PostgresError(
            tr(
                f"컨테이너 '{CONTAINER}' 정보 형식이 올바르지 않습니다.",
                f"Container '{CONTAINER}' returned details in an unexpected format.",
            )
        )
    return cast(dict[str, object], data)


def _validate_existing(data: dict[str, object], port: int, password: str) -> bool:
    """관리 컨테이너의 label·포트·비밀번호를 검사하고 실행 여부를 반환한다."""
    config = _as_dict(data.get("Config"))
    labels = _as_dict(config.get("Labels"))
    label_key, label_value = MANAGED_LABEL.split("=", 1)
    if labels.get(label_key) != label_value:
        raise PostgresError(
            tr(
                f"같은 이름의 컨테이너 '{CONTAINER}'가 있지만 snaky가 관리하는 컨테이너가 "
                f"아닙니다(label {MANAGED_LABEL} 없음). 기존 컨테이너를 건드리지 않았습니다. "
                "수동으로 정리하거나 컨테이너 이름을 변경하세요.",
                f"A container named '{CONTAINER}' exists, but snaky did not create it "
                f"(no label {MANAGED_LABEL}). It was left alone. "
                "Remove or rename it yourself.",
            )
        )

    network = _as_dict(data.get("NetworkSettings"))
    ports = _as_dict(network.get("Ports"))
    bindings = ports.get("5432/tcp")
    current_port: str | None = None
    if isinstance(bindings, list) and bindings:
        first = _as_dict(bindings[0])
        host_port = first.get("HostPort")
        if isinstance(host_port, str):
            current_port = host_port
    if current_port != str(port):
        raise PostgresError(
            tr(
                f"관리 컨테이너 '{CONTAINER}'의 호스트 포트({current_port or '없음'})가 "
                f"설정 포트({port})와 다릅니다. 설정의 database.port를 맞추거나 "
                f"`docker rm -f {CONTAINER}`로 제거한 뒤 다시 실행하세요.",
                f"Container '{CONTAINER}' uses host port {current_port or 'none'}, but the settings say "
                f"{port}. Match database.port in the settings, or remove the container with "
                f"`docker rm -f {CONTAINER}` and try again.",
            )
        )

    env_entries = config.get("Env")
    current_password: str | None = None
    if isinstance(env_entries, list):
        for entry in env_entries:
            if isinstance(entry, str) and entry.startswith("POSTGRES_PASSWORD="):
                current_password = entry.split("=", 1)[1]
                break
    if current_password != password:
        raise PostgresError(
            tr(
                f"관리 컨테이너 '{CONTAINER}'의 비밀번호(POSTGRES_PASSWORD)가 현재 설정과 "
                "다릅니다. 기존 .env의 DB URL을 유지하거나 "
                f"`docker rm -f {CONTAINER}`로 제거한 뒤 다시 실행하세요.",
                f"The password (POSTGRES_PASSWORD) of container '{CONTAINER}' differs from the settings. "
                "Keep the DB URL in your existing .env, or remove the container with "
                f"`docker rm -f {CONTAINER}` and try again.",
            )
        )

    state = _as_dict(data.get("State"))
    return state.get("Running") is True


def _wait_ready(
    runner: Runner, *, timeout: float, sleep: Callable[[float], None]
) -> None:
    args = ["docker", "exec", CONTAINER, "pg_isready", "-U", "snaky", "-d", "snaky"]
    waited = 0.0
    last_detail = ""
    while True:
        result = _call(runner, args, tr("Postgres 준비 확인", "check Postgres"))
        if result.returncode == 0:
            return
        last_detail = (result.stderr or result.stdout or "").strip()
        if waited >= timeout:
            detail = f" ({last_detail})" if last_detail else ""
            raise PostgresError(
                tr(
                    f"Postgres 컨테이너 '{CONTAINER}'가 {timeout:g}초 안에 준비되지 "
                    f"않았습니다{detail}. `docker logs {CONTAINER}`로 상태를 확인하세요.",
                    f"Postgres container '{CONTAINER}' was not ready within {timeout:g} seconds"
                    f"{detail}. Check `docker logs {CONTAINER}`.",
                )
            )
        interval = min(READY_INTERVAL, timeout - waited)
        sleep(interval)
        waited += interval


def ensure_postgres(
    port: int,
    password: str,
    *,
    runner: Runner = default_runner,
    timeout: float = 30.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Docker Postgres 컨테이너를 생성·시작하고 준비될 때까지 기다린다."""
    data = _inspect(runner)
    if data is None:
        run_args = [
            "docker",
            "run",
            "-d",
            "--name",
            CONTAINER,
            "--label",
            MANAGED_LABEL,
            "--restart",
            "unless-stopped",
            "-e",
            "POSTGRES_USER=snaky",
            "-e",
            f"POSTGRES_PASSWORD={password}",
            "-e",
            "POSTGRES_DB=snaky",
            "-p",
            f"127.0.0.1:{port}:5432",
            "-v",
            f"{VOLUME}:/var/lib/postgresql/data",
            IMAGE,
        ]
        _run(run_args, runner, action=tr("컨테이너 생성", "create container"))
    else:
        running = _validate_existing(data, port, password)
        if not running:
            _run(
                ["docker", "start", CONTAINER],
                runner,
                action=tr(
                    "컨테이너 시작",
                    "start container",
                ),
            )
    _wait_ready(runner, timeout=timeout, sleep=sleep)


def managed_storage(runner: Runner = default_runner) -> list[str]:
    """snaky가 만든 컨테이너와 볼륨 중 남아 있는 것의 이름."""
    # Docker가 꺼져 있으면 여기서 오류가 난다. 없다고 잘못 알리지 않는다
    found = _run(
        ["docker", "volume", "ls", "--format", "{{.Name}}"],
        runner,
        action=tr(
            "볼륨 확인",
            "list volumes",
        ),
    ).stdout.split()
    names: list[str] = []
    data = _inspect(runner)
    if data is not None:
        labels = _as_dict(_as_dict(data.get("Config")).get("Labels"))
        key, value = MANAGED_LABEL.split("=", 1)
        if labels.get(key) != value:
            raise PostgresError(
                tr(
                    f"컨테이너 '{CONTAINER}'는 snaky가 만든 것이 아니어서 지우지 않습니다. "
                    "직접 확인해 주세요.",
                    f"snaky did not create container '{CONTAINER}', so it will not delete it. "
                    "Please check it yourself.",
                )
            )
        names.append(CONTAINER)
    if VOLUME in found:
        names.append(VOLUME)
    return names


def remove_storage(runner: Runner = default_runner) -> None:
    """snaky가 만든 컨테이너와 볼륨을 지운다."""
    names = managed_storage(runner)
    if CONTAINER in names:
        _run(
            ["docker", "rm", "-f", CONTAINER],
            runner,
            action=tr(
                "컨테이너 삭제",
                "remove container",
            ),
        )
    if VOLUME in names:
        _run(["docker", "volume", "rm", VOLUME], runner, action=tr("볼륨 삭제", "remove volume"))
