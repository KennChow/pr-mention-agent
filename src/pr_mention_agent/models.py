"""Core domain models for pr-mention-agent."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

EventType = Literal[
    "issue_comment",
    "pull_request_review_comment",
    "pull_request_review",
    "pull_request_body",
]

ResponseMode = Literal["pr_review", "comment_reply", "skip"]
PublishMode = Literal["draft", "auto", "dry-run"]
Severity = Literal["critical", "high", "medium", "low"]


@dataclass(frozen=True)
class MentionEvent:
    """Normalized GitHub event that may contain one or more @mentions on a PR."""

    repo: str  # "owner/name"
    pr_number: int
    event_type: EventType
    source_id: str  # unique comment/review/pr id as string
    author: str
    author_type: str  # "User", "Bot", etc.
    author_association: str  # "OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE", ...
    body: str
    html_url: str
    created_at: str
    updated_at: str
    # Optional fields for inline review comments
    comment_path: str | None = None
    comment_line: int | None = None
    diff_hunk: str | None = None
    in_reply_to_id: int | None = None

    def dedupe_key(self, target_user: str) -> str:
        return f"{self.repo}#{self.pr_number}:{self.event_type}:{self.source_id}:{target_user.lower()}"


@dataclass(frozen=True)
class PRFilePatch:
    filename: str
    status: str
    additions: int
    deletions: int
    patch: str = ""
    previous_filename: str | None = None
    sha: str | None = None


@dataclass(frozen=True)
class PRCommentSnippet:
    author: str
    created_at: str
    body: str
    html_url: str
    path: str | None = None
    line: int | None = None


@dataclass
class PRContext:
    """Collected context for a single PR at the time of review."""

    repo: str
    pr_number: int
    title: str
    body: str
    state: str
    draft: bool
    author: str
    author_type: str
    base_ref: str
    base_sha: str
    head_ref: str
    head_sha: str
    head_repo: str | None
    html_url: str
    changed_files: int
    files: list[PRFilePatch] = field(default_factory=list)
    uncovered_files: list[str] = field(default_factory=list)
    recent_comments: list[PRCommentSnippet] = field(default_factory=list)
    repo_rules: dict[str, str] = field(default_factory=dict)  # filename -> content from base branch
    workspace_dir: str | None = None


@dataclass(frozen=True)
class InlineFinding:
    """A single structured finding that can be anchored to a diff line."""

    path: str
    line: int
    body: str
    severity: str = "medium"
    dimension: str = ""
    start_line: int | None = None
    side: Literal["RIGHT", "LEFT"] = "RIGHT"


@dataclass
class ReviewDecision:
    """Structured output returned by an Agent runner."""

    response_mode: ResponseMode
    summary: str
    skip_reason: str = ""
    inline_comments: list[InlineFinding] = field(default_factory=list)
    raw_output: str = ""
    runner_name: str = ""
    model: str = ""
    duration_seconds: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class PublishResult:
    """Outcome of publishing (or drafting/skipping) a ReviewDecision."""

    status: Literal["published", "drafted", "dry_run", "skipped", "draft_saved_locally", "failed"]
    publish_mode: PublishMode
    html_url: str = ""
    local_draft_path: str = ""
    draft_json_path: str = ""
    review_id: int | None = None
    inline_posted: int = 0
    inline_unanchored: int = 0
    detail: str = ""
