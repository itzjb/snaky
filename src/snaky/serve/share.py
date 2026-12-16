"""팀원이 MCP에 들어올 주소를 정한다. ngrok을 고르면 터널도 함께 연다."""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import queue
import shutil
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from urllib.parse import urlsplit

from snaky.config import McpConfig, Settings
from snaky.i18n import tr

logger = logging.getLogger(__name__)

OPEN_SECONDS = 20.0
CLOSE_SECONDS = 5.0
ANY_HOST = ("0.0.0.0", "::", "")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class ShareError(RuntimeError):
    """팀 주소를 열지 못했을 때."""


def _mac_ip() -> str | None:
    """Mac의 와이파이·유선 IP. VPN을 켜면 기본 경로가 VPN이라 따로 물어봐야 한다."""
    for device in ("en0", "en1"):
        try:
            found = subprocess.run(
                ["ipconfig", "getifaddr", device],
                check=False,
                capture_output=True,
                text=True,
                timeout=2,
            ).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return None
        if found:
            return found
    return None


def lan_ip() -> str | None:
    """같은 네트워크에서 이 컴퓨터를 부르는 IP. 실제로 보내는 데이터는 없다."""
    if sys.platform == "darwin" and (found := _mac_ip()):
        return found
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))
            ip = str(sock.getsockname()[0])
        except OSError:
            return None
    return None if ip.startswith("127.") else ip


def lan_url(port: int) -> str | None:
    ip = lan_ip()
    return f"http://{ip}:{port}" if ip else None


def normalize_url(raw: str) -> str:
    """입력한 주소를 `https://도메인` 꼴로 다듬는다."""
    text = raw.strip()
    parts = urlsplit(text if "://" in text else f"https://{text}")
    try:
        valid = bool(parts.hostname) and (parts.port is None or parts.port > 0)
    except ValueError:
        valid = False
    local = parts.hostname in LOCAL_HOSTS
    if not valid or parts.scheme not in ("https", "http") or parts.username:
        raise ShareError(
            tr(
                "https://wiki.example.com 같은 주소를 넣어 주세요.",
                "Enter an address like https://wiki.example.com.",
            )
        )
    if parts.scheme == "http" and not local:
        raise ShareError(
            tr(
                "인터넷에 여는 주소는 https여야 합니다.",
                "A public address must use https.",
            )
        )
    if parts.path.rstrip("/") not in ("", "/mcp") or parts.query or parts.fragment:
        raise ShareError(
            tr(
                "경로 없이 도메인까지만 넣어 주세요.",
                "Enter the domain only, without a path.",
            )
        )
    return f"{parts.scheme}://{parts.netloc.lower()}"


def local_url(config: McpConfig) -> str:
    host = "localhost" if config.host in ANY_HOST else config.host
    return f"http://{host}:{config.port}"


def uses_code(url: str) -> bool:
    """브라우저 로그인을 쓸 수 있는 주소인지. 규격이 https나 localhost만 허용한다."""
    parts = urlsplit(url)
    return parts.scheme == "https" or parts.hostname in LOCAL_HOSTS


def register_command(settings: Settings, url: str = "") -> str:
    """팀원이 실행할 등록 명령. 코드로 로그인하는 주소면 비밀 값이 들어가지 않는다."""
    base = url or settings.mcp.public_url
    command = f"claude mcp add --transport http snaky {base or local_url(settings.mcp)}/mcp"
    if base and uses_code(base):
        return command
    return f'{command} --header "Authorization: Bearer {settings.mcp_token}"'


def _is_lan(url: str) -> bool:
    try:
        return ipaddress.ip_address(urlsplit(url).hostname or "").is_private
    except ValueError:
        return False


class _Ngrok:
    """ngrok을 자식 프로세스로 띄우고 로그에서 주소를 읽는다."""

    def __init__(self, port: int) -> None:
        # 요청에 토큰이 담기므로 ngrok이 내용을 보관하는 검사 기능은 끈다
        self._process = subprocess.Popen(
            ["ngrok", "http", str(port), "--inspect=false", "--log=stdout", "--log-format=json"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self._closing = False
        self._opened = False
        self._result: queue.Queue[tuple[str, str]] = queue.Queue()
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self) -> None:
        """파이프가 차서 멈추지 않도록 끝날 때까지 읽는다."""
        reason = ""
        assert self._process.stdout is not None
        for line in self._process.stdout:
            try:
                entry = json.loads(line)
            except ValueError:
                reason = line.strip() or reason
                continue
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("url") or "")
            if entry.get("msg") == "started tunnel" and url.startswith("https://"):
                self._opened = True
                self._result.put(("url", url))
            error = str(entry.get("err") or "")
            if error and error != "<nil>":
                reason = error
        self._result.put(("error", reason or tr("이유를 알 수 없습니다", "unknown reason")))
        if self._opened and not self._closing:
            logger.error(
                tr(
                    "ngrok이 꺼져 팀원이 접속할 수 없습니다. snaky를 다시 켜 주세요",
                    "ngrok stopped, so teammates cannot connect. Restart snaky",
                )
            )

    def wait_url(self) -> str:
        try:
            kind, value = self._result.get(timeout=OPEN_SECONDS)
        except queue.Empty:
            raise ShareError(tr("ngrok이 응답하지 않습니다", "ngrok did not respond")) from None
        if kind == "error":
            raise ShareError(" ".join(value.split())[:300])
        return value

    def close(self) -> None:
        self._closing = True
        self._process.terminate()
        try:
            self._process.wait(CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()


def ngrok_installed() -> bool:
    return shutil.which("ngrok") is not None


def _with_url(settings: Settings, url: str) -> Settings:
    return settings.model_copy(
        update={"mcp": settings.mcp.model_copy(update={"public_url": url})}
    )


@contextlib.contextmanager
def team_address(settings: Settings) -> Iterator[Settings]:
    """서버가 도는 동안 쓸 팀 주소를 담은 설정을 넘긴다.

    주소를 열지 못해도 수집과 위키 정리는 할 수 있으므로 알리기만 하고 계속한다.
    """
    config = settings.mcp
    if config.tunnel != "ngrok":
        current = lan_url(config.port)
        saved = config.public_url
        if saved.startswith("http://") and _is_lan(saved) and current and current != saved:
            logger.warning(
                tr(
                    "와이파이 주소가 %s로 바뀌었습니다. 팀원에게 등록 명령을 다시 보내 주세요",
                    "Your Wi-Fi address changed to %s. Send your teammates the new command",
                ),
                current,
            )
            settings = _with_url(settings, current)
        yield settings
        return

    tunnel: _Ngrok | None = None
    url = ""
    try:
        try:
            tunnel = _Ngrok(config.port)
            url = tunnel.wait_url()
        except FileNotFoundError:
            logger.error(
                tr(
                    "ngrok이 설치돼 있지 않아 이 컴퓨터에서만 접속할 수 있습니다",
                    "ngrok is not installed, so only this computer can connect",
                )
            )
        except (OSError, ShareError) as exc:
            logger.error(
                tr(
                    "ngrok을 열지 못해 이 컴퓨터에서만 접속할 수 있습니다: %s",
                    "Could not open ngrok, so only this computer can connect: %s",
                ),
                exc,
            )
        yield _with_url(settings, url)
    finally:
        if tunnel is not None:
            tunnel.close()


__all__: list[str] = [
    "ShareError",
    "lan_url",
    "local_url",
    "ngrok_installed",
    "normalize_url",
    "register_command",
    "team_address",
    "uses_code",
]
