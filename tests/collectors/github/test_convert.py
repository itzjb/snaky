"""GitHub 응답 변환과 API 클라이언트 테스트."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import respx

from snaky.collectors.github.client import GitHubClient
from snaky.collectors.github.convert import (
    commit_to_item,
    discussion_to_items,
    file_to_item,
    is_doc_file,
    issue_to_items,
    pr_to_items,
)
from snaky.core.types import Kind

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_pr_items_link_parent_and_merge_state() -> None:
    pr = fixture("pr.json")
    items = pr_to_items(
        "team",
        "owner/repo",
        pr,
        fixture("pr_reviews.json"),
        fixture("pr_review_comments.json"),
        fixture("pr_comments.json"),
        fixture("pr_commits.json"),
    )
    base = "owner/repo#pr42"
    by_id = {item.external_id: item for item in items}

    pr_item = by_id[base]
    assert pr_item.kind is Kind.PR
    assert pr_item.source == "github"
    assert pr_item.url == "https://github.com/owner/repo/pull/42"
    assert pr_item.author == "alice"
    assert pr_item.title == "결제 취소 API 추가"
    assert pr_item.content == pr["body"]
    assert pr_item.created_at == datetime(2026, 12, 11, 9, tzinfo=UTC)
    assert pr_item.updated_at == datetime(2026, 12, 13, 10, tzinfo=UTC)
    assert pr_item.parent_external_id is None
    assert pr_item.metadata["state"] == "closed"
    assert pr_item.metadata["merged"] is True
    assert pr_item.metadata["merged_at"] == "2026-12-13T10:00:00Z"
    assert pr_item.metadata["linked_issues"] == [12, 34]

    children = [
        item for item in items if item.external_id != base and item.kind is not Kind.COMMIT
    ]
    assert len(children) == 4
    assert all(item.parent_external_id == base for item in children)

    review = by_id[f"{base}/review1001"]
    assert review.kind is Kind.REVIEW
    assert review.content == ""
    assert review.metadata["state"] == "APPROVED"

    review_comment = by_id[f"{base}/rc2001"]
    assert review_comment.kind is Kind.COMMENT
    assert review_comment.metadata["path"] == "src/pay.py"
    assert review_comment.metadata["line"] == 15

    comment = by_id[f"{base}/c3001"]
    assert comment.kind is Kind.COMMENT
    assert comment.content == "확인했습니다"

    commit = by_id["owner/repo@abc123"]
    assert commit.kind is Kind.COMMIT
    assert commit.title == "결제 취소 API 추가"
    assert commit.content == "결제 취소 API 추가\n\n취소 사유를 남긴다."
    assert commit.metadata["pr"] == 42
    assert commit.metadata["sha"] == "abc123"
    assert commit.metadata["files"] == ["src/pay.py", "tests/test_pay.py"]


def test_issue_items_include_labels_and_comments() -> None:
    issue = fixture("issues.json")[0]
    items = issue_to_items("team", "owner/repo", issue, fixture("issue_comments.json"))
    base = "owner/repo#issue7"

    assert items[0].kind is Kind.ISSUE
    assert items[0].external_id == base
    assert items[0].url == "https://github.com/owner/repo/issues/7"
    assert items[0].metadata == {
        "state": "closed",
        "labels": ["bug", "urgent"],
        "closed_at": "2026-12-12T00:00:00Z",
    }

    comment = items[1]
    assert comment.kind is Kind.COMMENT
    assert comment.external_id == f"{base}/c9001"
    assert comment.parent_external_id == base
    assert comment.author == "bob"


def test_discussion_items_mark_answer() -> None:
    node = fixture("discussions.json")["data"]["repository"]["discussions"]["nodes"][0]
    items = discussion_to_items("team", "owner/repo", node)
    base = "owner/repo#disc5"

    discussion = items[0]
    assert discussion.kind is Kind.DISCUSSION
    assert discussion.external_id == "owner/repo#disc5"
    assert discussion.external_id == base
    assert discussion.url == "https://github.com/owner/repo/discussions/5"
    assert discussion.metadata["category"] == "Q&A"
    assert discussion.metadata["answer_chosen"] is True

    assert {item.external_id for item in items[1:]} == {
        f"{base}/cIC_500",
        f"{base}/cIC_501",
    }

    answers = [item for item in items if item.metadata.get("is_answer")]
    assert len(answers) == 1
    assert answers[0].external_id == f"{base}/cIC_501"
    assert answers[0].parent_external_id == base


def test_commit_without_pr_or_files() -> None:
    commit = fixture("pr_commits.json")[0]
    commit = {key: value for key, value in commit.items() if key != "files"}
    item = commit_to_item("team", "owner/repo", commit, None)
    assert item.metadata["files"] == []
    assert item.metadata["pr"] is None
    assert item.url == "https://github.com/owner/repo/commit/abc123"


def test_is_doc_file_cases() -> None:
    for path in (
        "README.md",
        "docs/a.py",
        "compose.yaml",
        "docker-compose.yml",
        "pyproject.toml",
        "package.json",
        "Dockerfile",
        "a/b.mdx",
        "src/README",
        "notes.txt",
        "docs/guide/x.rst",
    ):
        assert is_doc_file(path), path

    for path in ("src/app.py", "src/main.ts", "LICENSE"):
        assert not is_doc_file(path), path


def test_code_file_is_ingest_excluded() -> None:
    code = file_to_item("team", "owner/repo", "src/app.py", "sha-app", "print('x')", "main")
    assert code.kind is Kind.CODE_FILE
    assert code.ingest_excluded is True
    assert code.external_id == "owner/repo:src/app.py"
    assert code.url == "https://github.com/owner/repo/blob/main/src/app.py"
    assert code.title == "src/app.py"
    assert code.content == "print('x')"
    assert code.metadata == {"path": "src/app.py", "sha": "sha-app", "ref": "main"}

    doc = file_to_item("team", "owner/repo", "docs/a.py", "sha-doc", "# 문서", "main")
    assert doc.kind is Kind.DOC_FILE
    assert doc.ingest_excluded is False


@respx.mock
async def test_issue_excludes_pull_requests() -> None:
    route = respx.get("https://api.github.com/repos/owner/repo/issues").mock(
        return_value=httpx.Response(200, json=fixture("issues.json"))
    )
    since = datetime(2026, 12, 1, tzinfo=UTC)
    async with GitHubClient(token="t") as client:
        issues = [issue async for issue in client.list_issues("owner/repo", since)]

    assert [issue["number"] for issue in issues] == [7]
    params = route.calls.last.request.url.params
    assert params["state"] == "all"
    assert params["since"] == since.isoformat()
    assert params["per_page"] == "100"


@respx.mock
async def test_list_pulls_stops_at_since() -> None:
    respx.get("https://api.github.com/repos/owner/repo/pulls").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"number": 2, "updated_at": "2026-12-14T00:00:00Z"},
                {"number": 1, "updated_at": "2026-12-10T00:00:00Z"},
            ],
        )
    )
    since = datetime(2026, 12, 12, tzinfo=UTC)
    async with GitHubClient(token="t") as client:
        pulls = [pr async for pr in client.list_pulls("owner/repo", since)]

    assert [pr["number"] for pr in pulls] == [2]


@respx.mock
async def test_list_pulls_follows_next_link() -> None:
    respx.get("https://api.github.com/repos/owner/repo/pulls").mock(
        side_effect=[
            httpx.Response(
                200,
                json=[{"number": 2, "updated_at": "2026-12-14T00:00:00Z"}],
                headers={
                    "Link": '<https://api.github.com/repos/owner/repo/pulls?page=2>; rel="next"'
                },
            ),
            httpx.Response(
                200,
                json=[{"number": 1, "updated_at": "2026-12-13T00:00:00Z"}],
            ),
        ]
    )
    async with GitHubClient(token="t") as client:
        pulls = [pr async for pr in client.list_pulls("owner/repo", None)]

    assert [pr["number"] for pr in pulls] == [2, 1]


@respx.mock
async def test_tree_returns_blobs_only() -> None:
    respx.get("https://api.github.com/repos/owner/repo/git/trees/main").mock(
        return_value=httpx.Response(200, json=fixture("tree.json"))
    )
    async with GitHubClient(token="t") as client:
        tree = await client.tree("owner/repo", "main")

    assert tree == [("README.md", "sha-readme"), ("src/app.py", "sha-app")]


@respx.mock
async def test_file_text_returns_none_for_binary_and_large() -> None:
    route = respx.get("https://api.github.com/repos/owner/repo/contents/src/app.py")

    def contents(payload: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json=payload)

    route.mock(
        side_effect=[
            contents(
                {
                    "size": 5,
                    "encoding": "base64",
                    "content": base64.b64encode(b"hello").decode(),
                }
            ),
            contents(
                {
                    "size": 2,
                    "encoding": "base64",
                    "content": base64.b64encode(b"\xff\xfe").decode(),
                }
            ),
            contents({"size": 1_000_001, "encoding": "base64", "content": ""}),
        ]
    )
    async with GitHubClient(token="t") as client:
        assert await client.file_text("owner/repo", "src/app.py", "main") == "hello"
        assert await client.file_text("owner/repo", "src/app.py", "main") is None
        assert await client.file_text("owner/repo", "src/app.py", "main") is None


@respx.mock
async def test_list_discussions_stops_at_since() -> None:
    route = respx.post("https://api.github.com/graphql").mock(
        return_value=httpx.Response(200, json=fixture("discussions.json"))
    )
    since = datetime(2026, 12, 13, tzinfo=UTC)
    async with GitHubClient(token="t") as client:
        discussions = [node async for node in client.list_discussions("owner/repo", since)]

    assert [node["number"] for node in discussions] == [5]
    assert route.calls.last.request.headers["Authorization"] == "Bearer t"


@respx.mock
async def test_pull_details_collects_all_parts() -> None:
    respx.get("https://api.github.com/repos/owner/repo/pulls/42/reviews").mock(
        return_value=httpx.Response(200, json=fixture("pr_reviews.json"))
    )
    respx.get("https://api.github.com/repos/owner/repo/pulls/42/comments").mock(
        return_value=httpx.Response(200, json=fixture("pr_review_comments.json"))
    )
    respx.get("https://api.github.com/repos/owner/repo/issues/42/comments").mock(
        return_value=httpx.Response(200, json=fixture("pr_comments.json"))
    )
    respx.get("https://api.github.com/repos/owner/repo/pulls/42/commits").mock(
        return_value=httpx.Response(200, json=fixture("pr_commits.json"))
    )
    async with GitHubClient(token="t") as client:
        reviews, review_comments, comments, commits = await client.pull_details(
            "owner/repo", 42
        )

    assert len(reviews) == 2
    assert len(review_comments) == 1
    assert len(comments) == 1
    assert len(commits) == 1
