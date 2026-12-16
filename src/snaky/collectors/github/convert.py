from __future__ import annotations

import re
from datetime import UTC, datetime

from snaky.core.types import Kind, SourceItemIn
from snaky.i18n import tr

SOURCE = "github"
LINKED_ISSUE_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)",
    re.IGNORECASE,
)
DOC_SUFFIXES = (".md", ".mdx", ".rst", ".txt")
DOC_NAMES = {"pyproject.toml", "package.json", "dockerfile"}
COMPOSE_RE = re.compile(r"^(?:docker-)?compose[^/]*\.ya?ml$", re.IGNORECASE)


def _parse_time(value: str | None, fallback: datetime | None = None) -> datetime:
    if value:
        return datetime.fromisoformat(value)
    if fallback is not None:
        return fallback
    raise ValueError(tr("시각 값이 없다", "missing time value"))


def _login(payload: dict, key: str) -> str | None:
    user = payload.get(key) or {}
    return user.get("login")


def _linked_issues(body: str) -> list[int]:
    seen: dict[int, None] = {}
    for match in LINKED_ISSUE_RE.finditer(body):
        seen.setdefault(int(match.group(1)), None)
    return list(seen)


def pr_to_items(
    space: str,
    repo: str,
    pr: dict,
    reviews: list[dict],
    review_comments: list[dict],
    comments: list[dict],
    commits: list[dict],
) -> list[SourceItemIn]:
    number = int(pr["number"])
    base = f"{repo}#pr{number}"
    created_at = _parse_time(pr.get("created_at"))
    updated_at = _parse_time(pr.get("updated_at"))
    body = pr.get("body") or ""

    items = [
        SourceItemIn(
            space=space,
            source=SOURCE,
            kind=Kind.PR,
            external_id=base,
            url=pr["html_url"],
            author=_login(pr, "user"),
            created_at=created_at,
            updated_at=updated_at,
            title=pr.get("title"),
            content=body,
            metadata={
                "state": pr.get("state"),
                "merged": bool(pr.get("merged")),
                "merged_at": pr.get("merged_at"),
                "linked_issues": _linked_issues(body),
                "labels": [
                    label["name"] for label in pr.get("labels") or [] if "name" in label
                ],
            },
        )
    ]

    for review in reviews:
        reviewed_at = _parse_time(review.get("submitted_at"), updated_at)
        items.append(
            SourceItemIn(
                space=space,
                source=SOURCE,
                kind=Kind.REVIEW,
                external_id=f"{base}/review{review['id']}",
                parent_external_id=base,
                url=review["html_url"],
                author=_login(review, "user"),
                created_at=reviewed_at,
                updated_at=reviewed_at,
                content=review.get("body") or "",
                metadata={"state": review.get("state")},
            )
        )

    for comment in review_comments:
        items.append(
            SourceItemIn(
                space=space,
                source=SOURCE,
                kind=Kind.COMMENT,
                external_id=f"{base}/rc{comment['id']}",
                parent_external_id=base,
                url=comment["html_url"],
                author=_login(comment, "user"),
                created_at=_parse_time(comment.get("created_at"), updated_at),
                updated_at=_parse_time(comment.get("updated_at"), updated_at),
                content=comment.get("body") or "",
                metadata={"path": comment.get("path"), "line": comment.get("line")},
            )
        )

    for comment in comments:
        items.append(
            SourceItemIn(
                space=space,
                source=SOURCE,
                kind=Kind.COMMENT,
                external_id=f"{base}/c{comment['id']}",
                parent_external_id=base,
                url=comment["html_url"],
                author=_login(comment, "user"),
                created_at=_parse_time(comment.get("created_at"), updated_at),
                updated_at=_parse_time(comment.get("updated_at"), updated_at),
                content=comment.get("body") or "",
            )
        )

    items.extend(commit_to_item(space, repo, commit, number) for commit in commits)
    return items


def issue_to_items(
    space: str,
    repo: str,
    issue: dict,
    comments: list[dict],
) -> list[SourceItemIn]:
    number = int(issue["number"])
    base = f"{repo}#issue{number}"
    created_at = _parse_time(issue.get("created_at"))
    updated_at = _parse_time(issue.get("updated_at"))

    items = [
        SourceItemIn(
            space=space,
            source=SOURCE,
            kind=Kind.ISSUE,
            external_id=base,
            url=issue["html_url"],
            author=_login(issue, "user"),
            created_at=created_at,
            updated_at=updated_at,
            title=issue.get("title"),
            content=issue.get("body") or "",
            metadata={
                "state": issue.get("state"),
                "labels": [
                    label["name"] for label in issue.get("labels") or [] if "name" in label
                ],
                "closed_at": issue.get("closed_at"),
            },
        )
    ]

    for comment in comments:
        items.append(
            SourceItemIn(
                space=space,
                source=SOURCE,
                kind=Kind.COMMENT,
                external_id=f"{base}/c{comment['id']}",
                parent_external_id=base,
                url=comment["html_url"],
                author=_login(comment, "user"),
                created_at=_parse_time(comment.get("created_at"), updated_at),
                updated_at=_parse_time(comment.get("updated_at"), updated_at),
                content=comment.get("body") or "",
            )
        )

    return items


def discussion_to_items(space: str, repo: str, node: dict) -> list[SourceItemIn]:
    number = int(node["number"])
    base = f"{repo}#disc{number}"
    created_at = _parse_time(node.get("createdAt"))
    updated_at = _parse_time(node.get("updatedAt"))
    comment_nodes = (node.get("comments") or {}).get("nodes") or []
    answer_chosen = node.get("answerChosenAt") is not None or any(
        bool(comment.get("isAnswer")) for comment in comment_nodes
    )

    items = [
        SourceItemIn(
            space=space,
            source=SOURCE,
            kind=Kind.DISCUSSION,
            external_id=base,
            url=node["url"],
            author=_login(node, "author"),
            created_at=created_at,
            updated_at=updated_at,
            title=node.get("title"),
            content=node.get("body") or "",
            metadata={
                "category": (node.get("category") or {}).get("name"),
                "answer_chosen": answer_chosen,
            },
        )
    ]

    for comment in comment_nodes:
        items.append(
            SourceItemIn(
                space=space,
                source=SOURCE,
                kind=Kind.COMMENT,
                external_id=f"{base}/c{comment['id']}",
                parent_external_id=base,
                url=comment["url"],
                author=_login(comment, "author"),
                created_at=_parse_time(comment.get("createdAt"), updated_at),
                updated_at=_parse_time(comment.get("updatedAt"), updated_at),
                content=comment.get("body") or "",
                metadata={"is_answer": bool(comment.get("isAnswer"))},
            )
        )

    return items


def commit_to_item(
    space: str,
    repo: str,
    commit: dict,
    pr_number: int | None,
) -> SourceItemIn:
    sha = commit["sha"]
    commit_data = commit.get("commit") or {}
    author_data = commit_data.get("author") or {}
    committer_data = commit_data.get("committer") or {}
    created_at = _parse_time(author_data.get("date") or committer_data.get("date"))
    updated_at = _parse_time(committer_data.get("date") or author_data.get("date"))
    message = commit_data.get("message") or ""
    lines = message.splitlines()

    return SourceItemIn(
        space=space,
        source=SOURCE,
        kind=Kind.COMMIT,
        external_id=f"{repo}@{sha}",
        url=commit["html_url"],
        author=(commit.get("author") or {}).get("login"),
        created_at=created_at,
        updated_at=updated_at,
        title=lines[0] if lines else "",
        content=message,
        metadata={
            "sha": sha,
            "pr": pr_number,
            "files": [
                file["filename"] for file in commit.get("files") or [] if "filename" in file
            ],
        },
    )


def is_doc_file(path: str) -> bool:
    normalized = path.replace("\\", "/").lower()
    name = normalized.rsplit("/", 1)[-1]
    if name.startswith("readme"):
        return True
    if name in DOC_NAMES:
        return True
    if normalized.endswith(DOC_SUFFIXES):
        return True
    if normalized.startswith("docs/") or "/docs/" in normalized:
        return True
    return COMPOSE_RE.match(name) is not None


def file_to_item(
    space: str,
    repo: str,
    path: str,
    sha: str,
    text: str,
    ref: str,
) -> SourceItemIn:
    now = datetime.now(UTC)
    doc = is_doc_file(path)
    return SourceItemIn(
        space=space,
        source=SOURCE,
        kind=Kind.DOC_FILE if doc else Kind.CODE_FILE,
        external_id=f"{repo}:{path}",
        url=f"https://github.com/{repo}/blob/{ref}/{path}",
        created_at=now,
        updated_at=now,
        title=path,
        content=text,
        metadata={"path": path, "sha": sha, "ref": ref},
        ingest_excluded=not doc,
    )
