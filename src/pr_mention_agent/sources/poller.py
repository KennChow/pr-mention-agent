"""Zero-token GitHub polling source (repo comments + optional cross-repo notifications)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re

from ..config import AppConfig
from ..github_client import GitHubApiError, GitHubClient
from ..models import MentionEvent
from ..store import StateStore

LOG = logging.getLogger(__name__)
ISSUE_URL_NUM_RE = re.compile(r"/issues/(\d+)$")
PULL_URL_NUM_RE = re.compile(r"/pulls/(\d+)$")


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def _advance_cursor(current: str, timestamps: list[str]) -> str:
    if not timestamps:
        return current
    latest = max(_parse_iso(t) for t in timestamps if t)
    # Keep a 2-second overlap window to avoid missing same-second comments; SQLite deduplicates IDs.
    safe_next = latest - timedelta(seconds=2)
    cur_dt = _parse_iso(current)
    return _iso_utc(max(cur_dt, safe_next))


class GitHubPoller:
    """Polls GitHub REST APIs and emits normalized MentionEvents."""

    def __init__(self, config: AppConfig, github: GitHubClient, store: StateStore) -> None:
        self.config = config
        self.github = github
        self.store = store

    def _default_since(self) -> str:
        dt = datetime.now(timezone.utc) - timedelta(minutes=self.config.general.initial_lookback_minutes)
        return _iso_utc(dt)

    def _get_or_init_cursor(self, key: str, *, backfill_since: str | None = None) -> str:
        if backfill_since:
            return backfill_since
        existing = self.store.get_cursor(key)
        if existing:
            return existing
        initial = self._default_since()
        self.store.set_cursor(key, initial)
        return initial

    def _is_pr(self, repo: str, number: int) -> bool:
        cached = self.store.get_is_pr(repo, number)
        if cached is not None:
            return cached
        try:
            issue = self.github.get_issue(repo, number)
        except GitHubApiError as err:
            LOG.warning("Failed to inspect %s#%s: %s", repo, number, err)
            return False
        is_pr = "pull_request" in issue
        self.store.set_is_pr(repo, number, is_pr)
        return is_pr

    def poll_once(self, *, backfill_since: str | None = None) -> list[MentionEvent]:
        events: list[MentionEvent] = []
        seen_keys: set[tuple[str, str, str]] = set()

        def add_event(ev: MentionEvent) -> None:
            k = (ev.repo.lower(), ev.event_type, ev.source_id)
            if k not in seen_keys:
                seen_keys.add(k)
                events.append(ev)

        for repo in self.config.source.repos:
            for ev in self._poll_repo_issue_comments(repo, backfill_since=backfill_since):
                add_event(ev)
            for ev in self._poll_repo_review_comments(repo, backfill_since=backfill_since):
                add_event(ev)
            if self.config.source.watch_pr_body:
                for ev in self._poll_repo_pr_bodies(repo, backfill_since=backfill_since):
                    add_event(ev)

        if self.config.source.use_notifications:
            for ev in self._poll_notifications(backfill_since=backfill_since):
                add_event(ev)

        return events

    def _poll_repo_issue_comments(
        self,
        repo: str,
        *,
        backfill_since: str | None = None,
    ) -> list[MentionEvent]:
        cursor_key = f"poll:issue_comments:{repo}"
        since = self._get_or_init_cursor(cursor_key, backfill_since=backfill_since)
        try:
            comments = self.github.list_repo_issue_comments(repo, since=since)
        except GitHubApiError as err:
            LOG.error("Polling issue comments for %s failed: %s", repo, err)
            return []

        events: list[MentionEvent] = []
        timestamps: list[str] = []
        for c in comments:
            updated = str(c.get("updated_at") or c.get("created_at") or "")
            if updated:
                timestamps.append(updated)
            issue_url = str(c.get("issue_url") or "")
            match = ISSUE_URL_NUM_RE.search(issue_url)
            if not match:
                continue
            number = int(match.group(1))
            if not self._is_pr(repo, number):
                continue
            user = c.get("user") or {}
            events.append(
                MentionEvent(
                    repo=repo,
                    pr_number=number,
                    event_type="issue_comment",
                    source_id=str(c["id"]),
                    author=str(user.get("login") or ""),
                    author_type=str(user.get("type") or ""),
                    author_association=str(c.get("author_association") or "NONE"),
                    body=str(c.get("body") or ""),
                    html_url=str(c.get("html_url") or ""),
                    created_at=str(c.get("created_at") or ""),
                    updated_at=updated,
                )
            )
        if not backfill_since:
            self.store.set_cursor(cursor_key, _advance_cursor(since, timestamps))
        return events

    def _poll_repo_review_comments(
        self,
        repo: str,
        *,
        backfill_since: str | None = None,
    ) -> list[MentionEvent]:
        cursor_key = f"poll:review_comments:{repo}"
        since = self._get_or_init_cursor(cursor_key, backfill_since=backfill_since)
        try:
            comments = self.github.list_repo_review_comments(repo, since=since)
        except GitHubApiError as err:
            LOG.error("Polling PR review comments for %s failed: %s", repo, err)
            return []

        events: list[MentionEvent] = []
        timestamps: list[str] = []
        for c in comments:
            updated = str(c.get("updated_at") or c.get("created_at") or "")
            if updated:
                timestamps.append(updated)
            pr_url = str(c.get("pull_request_url") or "")
            match = PULL_URL_NUM_RE.search(pr_url)
            if not match:
                continue
            number = int(match.group(1))
            user = c.get("user") or {}
            line_val = c.get("line") or c.get("original_line")
            events.append(
                MentionEvent(
                    repo=repo,
                    pr_number=number,
                    event_type="pull_request_review_comment",
                    source_id=str(c["id"]),
                    author=str(user.get("login") or ""),
                    author_type=str(user.get("type") or ""),
                    author_association=str(c.get("author_association") or "NONE"),
                    body=str(c.get("body") or ""),
                    html_url=str(c.get("html_url") or ""),
                    created_at=str(c.get("created_at") or ""),
                    updated_at=updated,
                    comment_path=c.get("path"),
                    comment_line=int(line_val) if isinstance(line_val, int) else None,
                    diff_hunk=c.get("diff_hunk"),
                    in_reply_to_id=c.get("in_reply_to_id") or int(c["id"]),
                )
            )
        if not backfill_since:
            self.store.set_cursor(cursor_key, _advance_cursor(since, timestamps))
        return events

    def _poll_repo_pr_bodies(
        self,
        repo: str,
        *,
        backfill_since: str | None = None,
    ) -> list[MentionEvent]:
        cursor_key = f"poll:pr_bodies:{repo}"
        since = self._get_or_init_cursor(cursor_key, backfill_since=backfill_since)
        since_dt = _parse_iso(since)
        try:
            prs = self.github.list_open_prs(repo, per_page=30)
        except GitHubApiError as err:
            LOG.error("Polling open PRs for %s failed: %s", repo, err)
            return []

        events: list[MentionEvent] = []
        timestamps: list[str] = []
        for pr in prs:
            created = str(pr.get("created_at") or "")
            if not created:
                continue
            if _parse_iso(created) < since_dt:
                continue
            timestamps.append(created)
            user = pr.get("user") or {}
            events.append(
                MentionEvent(
                    repo=repo,
                    pr_number=int(pr["number"]),
                    event_type="pull_request_body",
                    source_id=str(pr["id"]),
                    author=str(user.get("login") or ""),
                    author_type=str(user.get("type") or ""),
                    author_association=str(pr.get("author_association") or "NONE"),
                    body=str(pr.get("body") or ""),
                    html_url=str(pr.get("html_url") or ""),
                    created_at=created,
                    updated_at=str(pr.get("updated_at") or created),
                )
            )
        if not backfill_since:
            self.store.set_cursor(cursor_key, _advance_cursor(since, timestamps))
        return events

    def _poll_notifications(self, *, backfill_since: str | None = None) -> list[MentionEvent]:
        cursor_key = "poll:notifications"
        etag_key = "poll:notifications:etag"
        since = self._get_or_init_cursor(cursor_key, backfill_since=backfill_since)
        etag = None if backfill_since else self.store.get_cursor(etag_key)
        try:
            status, items, headers = self.github.list_notifications(
                since=since,
                all_notifications=True,
                etag=etag,
            )
        except GitHubApiError as err:
            LOG.error("Polling GitHub notifications failed: %s", err)
            return []

        if status == 304:
            return []
        if not backfill_since and headers.get("etag"):
            self.store.set_cursor(etag_key, headers["etag"])

        since_dt = _parse_iso(since)
        events: list[MentionEvent] = []
        timestamps: list[str] = []
        inspected_prs: set[tuple[str, int]] = set()

        for notif in items:
            updated = str(notif.get("updated_at") or "")
            if updated:
                timestamps.append(updated)
            if notif.get("reason") not in {"mention", "comment", "review_requested", "team_mention"}:
                continue
            subject = notif.get("subject") or {}
            if subject.get("type") != "PullRequest":
                continue
            repo = str((notif.get("repository") or {}).get("full_name") or "")
            subj_url = str(subject.get("url") or "")
            match = PULL_URL_NUM_RE.search(subj_url)
            if not repo or not match:
                continue
            pr_num = int(match.group(1))
            if (repo, pr_num) in inspected_prs:
                continue
            inspected_prs.add((repo, pr_num))
            try:
                for c in self.github.get_issue_comments(repo, pr_num):
                    c_upd = str(c.get("updated_at") or c.get("created_at") or "")
                    if c_upd and _parse_iso(c_upd) < since_dt:
                        continue
                    user = c.get("user") or {}
                    events.append(
                        MentionEvent(
                            repo=repo,
                            pr_number=pr_num,
                            event_type="issue_comment",
                            source_id=str(c["id"]),
                            author=str(user.get("login") or ""),
                            author_type=str(user.get("type") or ""),
                            author_association=str(c.get("author_association") or "NONE"),
                            body=str(c.get("body") or ""),
                            html_url=str(c.get("html_url") or ""),
                            created_at=str(c.get("created_at") or ""),
                            updated_at=c_upd,
                        )
                    )
                for c in self.github.get_pr_review_comments(repo, pr_num):
                    c_upd = str(c.get("updated_at") or c.get("created_at") or "")
                    if c_upd and _parse_iso(c_upd) < since_dt:
                        continue
                    user = c.get("user") or {}
                    line_val = c.get("line") or c.get("original_line")
                    events.append(
                        MentionEvent(
                            repo=repo,
                            pr_number=pr_num,
                            event_type="pull_request_review_comment",
                            source_id=str(c["id"]),
                            author=str(user.get("login") or ""),
                            author_type=str(user.get("type") or ""),
                            author_association=str(c.get("author_association") or "NONE"),
                            body=str(c.get("body") or ""),
                            html_url=str(c.get("html_url") or ""),
                            created_at=str(c.get("created_at") or ""),
                            updated_at=c_upd,
                            comment_path=c.get("path"),
                            comment_line=int(line_val) if isinstance(line_val, int) else None,
                            diff_hunk=c.get("diff_hunk"),
                            in_reply_to_id=c.get("in_reply_to_id") or int(c["id"]),
                        )
                    )
            except GitHubApiError as err:
                LOG.warning("Failed fetching comments for notification %s#%s: %s", repo, pr_num, err)

        if not backfill_since:
            self.store.set_cursor(cursor_key, _advance_cursor(since, timestamps))
        return events
