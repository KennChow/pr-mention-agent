"""Tests for Webhook server, Poller, and end-to-end multi-user ReviewEngine."""

from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pr_mention_agent.config import SourceConfig, parse_config_dict
from pr_mention_agent.engine import ReviewEngine
from pr_mention_agent.models import MentionEvent, ReviewDecision
from pr_mention_agent.runners.base import BaseRunner, RunInput
from pr_mention_agent.sources.poller import GitHubPoller
from pr_mention_agent.sources.webhook import create_webhook_server, parse_webhook_event, verify_github_signature
from pr_mention_agent.store import StateStore


def test_webhook_signature_and_live_http_server(monkeypatch) -> None:
    secret = "super-secret-123"
    monkeypatch.setenv("TEST_WH_SECRET", secret)
    received: list[MentionEvent] = []
    done = threading.Event()

    def on_ev(ev: MentionEvent) -> None:
        received.append(ev)
        done.set()

    src = SourceConfig(
        mode="webhook",
        repos=["org/repo"],
        webhook_host="127.0.0.1",
        webhook_port=0,  # ephemeral free port
        webhook_path="/webhook/github",
        webhook_secret_env="TEST_WH_SECRET",
    )
    server, executor = create_webhook_server(src, on_ev, max_workers=1)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Health check
        with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as resp:
            assert resp.status == 200

        payload = {
            "action": "created",
            "repository": {"full_name": "org/repo"},
            "issue": {"number": 12, "pull_request": {"url": "https://api.github.com/repos/org/repo/pulls/12"}},
            "comment": {
                "id": 777,
                "body": "@alice please review",
                "html_url": "https://github.com/org/repo/pull/12#issuecomment-777",
                "created_at": "2026-12-09T02:00:00Z",
                "updated_at": "2026-12-09T02:00:00Z",
                "author_association": "MEMBER",
                "user": {"login": "dev1", "type": "User"},
            },
        }
        raw = json.dumps(payload).encode("utf-8")
        good_sig = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        assert verify_github_signature(secret, raw, good_sig)

        # Bad signature -> 401
        bad_req = Request(
            f"http://127.0.0.1:{port}/webhook/github",
            data=raw,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issue_comment",
                "X-Hub-Signature-256": "sha256=deadbeef",
            },
            method="POST",
        )
        try:
            urlopen(bad_req, timeout=5)
            assert False, "expected 401"
        except HTTPError as err:
            assert err.code == 401

        # Good signature -> 202 and event delivered
        good_req = Request(
            f"http://127.0.0.1:{port}/webhook/github",
            data=raw,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "issue_comment",
                "X-Hub-Signature-256": good_sig,
            },
            method="POST",
        )
        with urlopen(good_req, timeout=5) as resp:
            assert resp.status == 202
        assert done.wait(timeout=5)
        assert len(received) == 1
        assert received[0].pr_number == 12
        assert received[0].source_id == "777"
    finally:
        server.shutdown()
        server.server_close()
        executor.shutdown(wait=True)


def test_parse_webhook_ignores_non_pr_issue() -> None:
    payload = {
        "action": "created",
        "repository": {"full_name": "org/repo"},
        "issue": {"number": 99},  # no `pull_request` field
        "comment": {"id": 1, "body": "@alice", "user": {"login": "dev", "type": "User"}},
    }
    assert parse_webhook_event("issue_comment", payload) is None


class StubRunner(BaseRunner):
    def __init__(self, config, summary: str) -> None:
        super().__init__(config)
        self.summary = summary
        self.seen_prompts: list[str] = []

    def run(self, run_input: RunInput) -> ReviewDecision:
        self.seen_prompts.append(run_input.prompt)
        return ReviewDecision(
            response_mode="pr_review",
            summary=self.summary,
            runner_name=self.config.name,
            model="stub",
        )


class StubGitHub:
    token = "fake-token"

    def __init__(self, login: str = "bot-user") -> None:
        self.login = login
        self.created_reviews: list[tuple[str, dict]] = []
        self.requested_rule_refs: list[str] = []

    def get_authenticated_login(self) -> str:
        return self.login

    def list_repo_issue_comments(self, repo: str, *, since=None) -> list[dict]:
        return [
            {
                "id": 1001,
                "issue_url": f"https://api.github.com/repos/{repo}/issues/5",
                "body": "@alice @bob please take a look",
                "html_url": f"https://github.com/{repo}/pull/5#issuecomment-1001",
                "created_at": "2026-12-09T03:00:00Z",
                "updated_at": "2026-12-09T03:00:00Z",
                "author_association": "MEMBER",
                "user": {"login": "dev1", "type": "User"},
            },
            {
                "id": 1002,
                "issue_url": f"https://api.github.com/repos/{repo}/issues/6",  # normal issue, not PR
                "body": "@alice issue mention",
                "html_url": f"https://github.com/{repo}/issues/6#issuecomment-1002",
                "created_at": "2026-12-09T03:01:00Z",
                "updated_at": "2026-12-09T03:01:00Z",
                "author_association": "MEMBER",
                "user": {"login": "dev1", "type": "User"},
            },
        ]

    def list_repo_review_comments(self, repo: str, *, since=None) -> list[dict]:
        return []

    def get_issue(self, repo: str, number: int) -> dict:
        if number == 5:
            return {"number": 5, "pull_request": {"url": f"https://api.github.com/repos/{repo}/pulls/5"}}
        return {"number": number}

    def get_pr(self, repo: str, pr_number: int) -> dict:
        return {
            "number": pr_number,
            "state": "open",
            "draft": False,
            "title": "Add feature X",
            "body": "PR description",
            "html_url": f"https://github.com/{repo}/pull/{pr_number}",
            "changed_files": 1,
            "user": {"login": "dev1", "type": "User"},
            "base": {"ref": "main", "sha": "base_sha_trusted"},
            "head": {"ref": "feat-x", "sha": "head_sha_untrusted", "repo": {"full_name": repo}},
        }

    def get_pr_files(self, repo: str, pr_number: int) -> list[dict]:
        return [
            {
                "filename": "pkg/mod.py",
                "status": "modified",
                "additions": 1,
                "deletions": 0,
                "patch": "@@ -1,1 +1,2 @@\n x = 1\n+y = 2\n",
            }
        ]

    def get_issue_comments(self, repo: str, number: int) -> list[dict]:
        return []

    def get_pr_review_comments(self, repo: str, pr_number: int) -> list[dict]:
        return []

    def list_pr_reviews(self, repo: str, pr_number: int) -> list[dict]:
        return []

    def get_file_content(self, repo: str, path: str, *, ref: str) -> str | None:
        self.requested_rule_refs.append(ref)
        if path == "AGENTS.md":
            return "Always check thread safety."
        return None

    def get_collaborator_permission(self, repo: str, username: str) -> str | None:
        return None

    def create_pr_review(self, repo: str, pr_number: int, *, commit_id: str, body: str, event=None, comments=None) -> dict:
        self.created_reviews.append((self.login, {"event": event, "body": body, "comments": comments}))
        return {"id": 900, "html_url": f"https://github.com/{repo}/pull/{pr_number}#pullrequestreview-900"}


def test_poller_and_multiuser_engine_end_to_end(tmp_path: Path) -> None:
    cfg = parse_config_dict(
        {
            "general": {
                "state_dir": str(tmp_path),
                "default_workspace_mode": "diff-only",
                "rule_files": ["AGENTS.md"],
            },
            "source": {"mode": "poll", "repos": ["org/repo"]},
            "agents": {
                "agy_agent": {"type": "agy"},
                "claude_agent": {"type": "claude"},
            },
            "users": {
                "alice": {
                    "mentions": ["alice"],
                    "agent": "agy_agent",
                    "publish_mode": "draft",
                    "notify_desktop": False,
                },
                "bob": {
                    "mentions": ["bob"],
                    "agent": "claude_agent",
                    "publish_mode": "auto",
                    "post_as_bot": True,
                    "notify_desktop": False,
                },
            },
        }
    )
    store = StateStore(tmp_path / "state.db")
    gh = StubGitHub(login="team-bot")
    poller = GitHubPoller(cfg, gh, store)  # type: ignore[arg-type]

    events = poller.poll_once(backfill_since="2026-12-09T00:00:00Z")
    # Issue #6 (non-PR) must be filtered out; only PR #5 comment remains
    assert len(events) == 1
    assert events[0].pr_number == 5

    runners = {
        "agy_agent": StubRunner(cfg.agents["agy_agent"], "Alice (agy) review summary."),
        "claude_agent": StubRunner(cfg.agents["claude_agent"], "Bob (claude) review summary."),
    }
    engine = ReviewEngine(
        cfg,
        store=store,
        default_github=gh,  # type: ignore[arg-type]
        runner_factory=lambda name: runners[name],
    )

    results = engine.handle_event(events[0])
    assert len(results) == 2
    by_user = {p.name: r for p, r in results}
    assert by_user["alice"].status == "drafted"
    assert by_user["bob"].status == "published"

    # Trusted rules must ONLY ever be fetched from base_sha, never head_sha!
    assert gh.requested_rule_refs and all(ref == "base_sha_trusted" for ref in gh.requested_rule_refs)
    assert "Always check thread safety." in runners["agy_agent"].seen_prompts[0]

    # Alice posted PENDING (event=None), Bob posted COMMENT (event="COMMENT") with bot delegation banner
    assert gh.created_reviews[0][1]["event"] is None
    assert gh.created_reviews[1][1]["event"] == "COMMENT"
    assert "代表 `bob`" in gh.created_reviews[1][1]["body"]

    # Replaying the exact same event must be deduplicated cleanly (0 new runs)
    assert engine.handle_event(events[0]) == []


def test_engine_skips_publish_when_pr_head_changes_during_review(tmp_path: Path) -> None:
    cfg = parse_config_dict(
        {
            "general": {"state_dir": str(tmp_path), "default_workspace_mode": "diff-only", "rule_files": []},
            "source": {"mode": "poll", "repos": ["org/repo"]},
            "agents": {"agy_agent": {"type": "agy"}},
            "users": {"alice": {"mentions": ["alice"], "agent": "agy_agent", "publish_mode": "auto", "notify_desktop": False}},
        }
    )
    store = StateStore(tmp_path / "state.db")

    class AdvancingHeadGitHub(StubGitHub):
        def __init__(self) -> None:
            super().__init__(login="alice")
            self.pr_calls = 0

        def get_pr(self, repo: str, pr_number: int) -> dict:
            self.pr_calls += 1
            data = super().get_pr(repo, pr_number)
            data["head"]["sha"] = "old_sha_111111" if self.pr_calls == 1 else "new_sha_222222"
            return data

    gh = AdvancingHeadGitHub()
    runner = StubRunner(cfg.agents["agy_agent"], "Stale review")
    engine = ReviewEngine(cfg, store=store, default_github=gh, runner_factory=lambda _: runner)  # type: ignore[arg-type]

    ev = MentionEvent(
        repo="org/repo",
        pr_number=5,
        event_type="issue_comment",
        source_id="999",
        author="dev1",
        author_type="User",
        author_association="MEMBER",
        body="@alice review",
        html_url="https://github.com/org/repo/pull/5#issuecomment-999",
        created_at="2026-12-09T03:00:00Z",
        updated_at="2026-12-09T03:00:00Z",
    )
    results = engine.handle_event(ev)
    assert len(results) == 1
    assert results[0][1].status == "skipped"
    assert "head changed during review" in results[0][1].detail
    assert gh.created_reviews == []
