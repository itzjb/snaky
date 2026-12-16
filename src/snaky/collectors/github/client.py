from __future__ import annotations

import base64
import binascii
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Self

import httpx

from snaky.i18n import tr

API_URL = "https://api.github.com"
PER_PAGE = 100
MAX_FILE_SIZE = 1_000_000

DISCUSSIONS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    discussions(first: 100, after: $cursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number
        title
        body
        url
        createdAt
        updatedAt
        answerChosenAt
        category { name }
        author { login }
        comments(first: 100) {
          nodes {
            id
            body
            url
            createdAt
            updatedAt
            isAnswer
            author { login }
          }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _parse_time(value: str) -> datetime:
    return _aware(datetime.fromisoformat(value))


class GitHubClient:
    """GitHub REST·GraphQL API 클라이언트."""

    def __init__(self, token: str, http: httpx.AsyncClient | None = None) -> None:
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(
            base_url=API_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            },
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{API_URL}{path}"

    async def _pages(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> AsyncIterator[httpx.Response]:
        next_url: str | None = self._url(url)
        while next_url is not None:
            response = await self._http.request(method, next_url, params=params)
            response.raise_for_status()
            yield response
            next_link = response.links.get("next")
            next_url = next_link.get("url") if next_link else None
            params = None

    async def _collect(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        collected: list[dict[str, Any]] = []
        async for page in self._pages("GET", path, params=params):
            payload = page.json()
            if isinstance(payload, list):
                collected.extend(payload)
        return collected

    async def list_pulls(
        self,
        repo: str,
        since: datetime | None,
    ) -> AsyncIterator[dict[str, Any]]:
        params = {
            "state": "all",
            "sort": "updated",
            "direction": "desc",
            "per_page": PER_PAGE,
        }
        async for page in self._pages("GET", f"/repos/{repo}/pulls", params=params):
            for pull in page.json():
                if since is not None and _parse_time(pull["updated_at"]) < _aware(since):
                    return
                yield pull

    async def pull_details(
        self,
        repo: str,
        n: int,
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
    ]:
        reviews = await self._collect(f"/repos/{repo}/pulls/{n}/reviews")
        review_comments = await self._collect(f"/repos/{repo}/pulls/{n}/comments")
        comments = await self._collect(f"/repos/{repo}/issues/{n}/comments")
        commits = await self._collect(f"/repos/{repo}/pulls/{n}/commits")
        return reviews, review_comments, comments, commits

    async def list_issues(
        self,
        repo: str,
        since: datetime | None,
    ) -> AsyncIterator[dict[str, Any]]:
        params: dict[str, Any] = {"state": "all", "per_page": PER_PAGE}
        if since is not None:
            params["since"] = _aware(since).isoformat()
        async for page in self._pages("GET", f"/repos/{repo}/issues", params=params):
            for issue in page.json():
                if "pull_request" in issue:
                    continue
                yield issue

    async def issue_comments(self, repo: str, n: int) -> list[dict[str, Any]]:
        return await self._collect(f"/repos/{repo}/issues/{n}/comments")

    async def list_discussions(
        self,
        repo: str,
        since: datetime | None,
    ) -> AsyncIterator[dict[str, Any]]:
        owner, _, name = repo.partition("/")
        if not owner or not name:
            raise ValueError(
                tr(
                    f"저장소 표기는 owner/name 이어야 한다: {repo}",
                    f"Write the repository as owner/name: {repo}",
                )
            )

        cursor: str | None = None
        while True:
            response = await self._http.post(
                self._url("/graphql"),
                json={
                    "query": DISCUSSIONS_QUERY,
                    "variables": {"owner": owner, "name": name, "cursor": cursor},
                },
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("errors"):
                raise RuntimeError(
                    tr(
                        f"GraphQL 오류: {payload['errors']}",
                        f"GraphQL error: {payload['errors']}",
                    )
                )

            repository = (payload.get("data") or {}).get("repository")
            if repository is None:
                return
            discussions = repository["discussions"]
            for node in discussions["nodes"]:
                if since is not None and _parse_time(node["updatedAt"]) < _aware(since):
                    return
                yield node

            page_info = discussions["pageInfo"]
            if not page_info.get("hasNextPage"):
                return
            cursor = page_info["endCursor"]

    async def list_commits(
        self,
        repo: str,
        since: datetime | None,
    ) -> AsyncIterator[dict[str, Any]]:
        params: dict[str, Any] = {"per_page": PER_PAGE}
        if since is not None:
            params["since"] = _aware(since).isoformat()
        async for page in self._pages("GET", f"/repos/{repo}/commits", params=params):
            for commit in page.json():
                yield commit

    async def tree(self, repo: str, ref: str) -> list[tuple[str, str]]:
        response = await self._http.get(
            self._url(f"/repos/{repo}/git/trees/{ref}"),
            params={"recursive": "1"},
        )
        response.raise_for_status()
        return [
            (node["path"], node["sha"])
            for node in response.json().get("tree", [])
            if node.get("type") == "blob"
        ]

    async def file_text(self, repo: str, path: str, ref: str) -> str | None:
        response = await self._http.get(
            self._url(f"/repos/{repo}/contents/{path}"),
            params={"ref": ref},
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            return None
        if payload.get("size", 0) > MAX_FILE_SIZE:
            return None
        if payload.get("encoding") != "base64" or "content" not in payload:
            return None
        try:
            raw = base64.b64decode(payload["content"])
        except (binascii.Error, ValueError):
            return None
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
