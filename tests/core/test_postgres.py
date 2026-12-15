"""Docker Postgres 관리 테스트."""

from __future__ import annotations

import json
import subprocess

import pytest

from snaky.core.postgres import (
    CONTAINER,
    IMAGE,
    MANAGED_LABEL,
    VOLUME,
    PostgresError,
    database_url,
    ensure_postgres,
    password_from_url,
)


def _done(
    args: list[str], returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)


def _inspect_json(
    *,
    running: bool = True,
    port: str | None = "5433",
    password: str | None = "secret",
    managed: bool = True,
) -> str:
    labels = {"snaky.managed": "true"} if managed else {}
    ports = (
        {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": port}]}
        if port is not None
        else {}
    )
    env = ["POSTGRES_USER=snaky", "POSTGRES_DB=snaky"]
    if password is not None:
        env.append(f"POSTGRES_PASSWORD={password}")
    return json.dumps(
        {
            "Config": {"Labels": labels, "Env": env},
            "State": {"Running": running},
            "NetworkSettings": {"Ports": ports},
        }
    )


class FakeDocker:
    """실제 Docker를 호출하지 않는 가짜 runner."""

    def __init__(
        self,
        inspect_result: subprocess.CompletedProcess[str],
        *,
        ready_failures: int = 0,
        run_result: subprocess.CompletedProcess[str] | None = None,
    ) -> None:
        self.inspect_result = inspect_result
        self.ready_failures = ready_failures
        self.run_result = run_result
        self.calls: list[list[str]] = []
        self.ready_calls = 0

    def __call__(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[:2] == ["docker", "inspect"]:
            return self.inspect_result
        if args[:2] == ["docker", "run"]:
            if self.run_result is not None:
                return self.run_result
            return _done(args)
        if args[:2] == ["docker", "start"]:
            return _done(args)
        if args[:3] == ["docker", "exec", CONTAINER]:
            self.ready_calls += 1
            if self.ready_calls <= self.ready_failures:
                return _done(args, 1, stderr="no response")
            return _done(args, 0, stdout="accepting connections")
        raise AssertionError(f"unexpected call: {args}")

    def commands(self, prefix: list[str]) -> list[list[str]]:
        return [call for call in self.calls if call[: len(prefix)] == prefix]


def test_constants_expose_defaults():
    assert IMAGE == "pgvector/pgvector:pg16"
    assert CONTAINER == "snaky-postgres"
    assert VOLUME == "snaky-pgdata"
    assert MANAGED_LABEL == "snaky.managed=true"


def test_database_url_quotes_password():
    assert database_url(5433, "a@b:c") == (
        "postgresql+psycopg://snaky:a%40b%3Ac@127.0.0.1:5433/snaky"
    )


def test_password_from_url_roundtrip():
    assert password_from_url(database_url(5433, "a@b:c")) == "a@b:c"


def test_ensure_creates_labelled_container():
    runner = FakeDocker(_done(["docker", "inspect"], 1, stderr="No such object"))
    sleeps: list[float] = []

    ensure_postgres(5433, "p@ss word", runner=runner, sleep=sleeps.append)

    run_calls = runner.commands(["docker", "run"])
    assert len(run_calls) == 1
    assert run_calls[0] == [
        "docker",
        "run",
        "-d",
        "--name",
        "snaky-postgres",
        "--label",
        "snaky.managed=true",
        "--restart",
        "unless-stopped",
        "-e",
        "POSTGRES_USER=snaky",
        "-e",
        "POSTGRES_PASSWORD=p@ss word",
        "-e",
        "POSTGRES_DB=snaky",
        "-p",
        "127.0.0.1:5433:5432",
        "-v",
        "snaky-pgdata:/var/lib/postgresql/data",
        "pgvector/pgvector:pg16",
    ]
    assert runner.commands(["docker", "start"]) == []
    assert runner.commands(["docker", "exec", CONTAINER, "pg_isready"]) == [
        ["docker", "exec", "snaky-postgres", "pg_isready", "-U", "snaky", "-d", "snaky"]
    ]
    assert sleeps == []


def test_ensure_starts_existing_managed_container_and_rejects_unmanaged():
    managed = FakeDocker(
        _done(["docker", "inspect"], 0, stdout=_inspect_json(running=False))
    )
    sleeps: list[float] = []

    ensure_postgres(5433, "secret", runner=managed, sleep=sleeps.append)

    assert managed.commands(["docker", "run"]) == []
    assert managed.commands(["docker", "start"]) == [["docker", "start", "snaky-postgres"]]

    unmanaged = FakeDocker(
        _done(["docker", "inspect"], 0, stdout=_inspect_json(managed=False))
    )
    with pytest.raises(PostgresError, match="snaky.managed"):
        ensure_postgres(5433, "secret", runner=unmanaged, sleep=sleeps.append)
    assert unmanaged.commands(["docker", "run"]) == []
    assert unmanaged.commands(["docker", "start"]) == []
    assert unmanaged.commands(["docker", "exec"]) == []


def test_ensure_skips_start_for_running_container():
    runner = FakeDocker(_done(["docker", "inspect"], 0, stdout=_inspect_json(running=True)))

    ensure_postgres(5433, "secret", runner=runner, sleep=lambda _: None)

    assert runner.commands(["docker", "start"]) == []
    assert len(runner.commands(["docker", "exec", CONTAINER, "pg_isready"])) == 1


def test_ensure_rejects_port_mismatch():
    runner = FakeDocker(_done(["docker", "inspect"], 0, stdout=_inspect_json(port="5434")))

    with pytest.raises(PostgresError, match="5434"):
        ensure_postgres(5433, "secret", runner=runner, sleep=lambda _: None)

    assert runner.commands(["docker", "run"]) == []
    assert runner.commands(["docker", "start"]) == []


def test_ensure_rejects_password_mismatch_without_leaking_password():
    runner = FakeDocker(
        _done(["docker", "inspect"], 0, stdout=_inspect_json(password="old-secret"))
    )

    with pytest.raises(PostgresError, match="비밀번호") as exc_info:
        ensure_postgres(5433, "new-secret", runner=runner, sleep=lambda _: None)

    assert "old-secret" not in str(exc_info.value)
    assert "new-secret" not in str(exc_info.value)
    assert runner.commands(["docker", "start"]) == []


def test_ensure_waits_for_readiness():
    runner = FakeDocker(
        _done(["docker", "inspect"], 0, stdout=_inspect_json(running=True)),
        ready_failures=1,
    )
    sleeps: list[float] = []

    ensure_postgres(5433, "secret", runner=runner, timeout=5.0, sleep=sleeps.append)

    assert runner.ready_calls == 2
    assert len(sleeps) == 1


def test_ensure_raises_when_readiness_times_out():
    runner = FakeDocker(
        _done(["docker", "inspect"], 0, stdout=_inspect_json(running=True)),
        ready_failures=100,
    )
    sleeps: list[float] = []

    with pytest.raises(PostgresError, match="준비되지 않았습니다"):
        ensure_postgres(5433, "secret", runner=runner, timeout=2.0, sleep=sleeps.append)

    assert runner.ready_calls >= 1
    assert len(sleeps) == 2


def test_ensure_wraps_missing_docker():
    def missing(args: list[str]) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(args[0])

    with pytest.raises(PostgresError, match="Docker"):
        ensure_postgres(5433, "secret", runner=missing, sleep=lambda _: None)


def test_ensure_wraps_run_failure_with_guidance():
    runner = FakeDocker(
        _done(["docker", "inspect"], 1, stderr="No such object"),
        run_result=_done(
            ["docker", "run"],
            125,
            stderr="docker: Error response from daemon: driver failed: port is already allocated",
        ),
    )

    with pytest.raises(PostgresError, match="port is already allocated"):
        ensure_postgres(5433, "secret", runner=runner, sleep=lambda _: None)
