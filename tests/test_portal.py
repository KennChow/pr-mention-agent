"""Tests for TOML config persistence and Web Portal HTTP API + draft workflows."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pr_mention_agent.config import config_to_dict, load_config, parse_config_dict, save_config
from pr_mention_agent.models import InlineFinding, MentionEvent, PRContext, PRFilePatch, ReviewDecision
from pr_mention_agent.portal.log_buffer import PortalLogBuffer
from pr_mention_agent.portal.server import PortalController, create_portal_server
from pr_mention_agent.publisher import publish_decision


class PortalFakeGitHub:
    token = "fake-token"

    def __init__(self) -> None:
        self.submitted_pending: list[tuple[int, str | None]] = []
        self.deleted_pending: list[int] = []
        self.created_reviews: list[dict] = []
        self.created_comments: list[str] = []

    def get_authenticated_login(self) -> str:
        return "reviewer1"

    def get_json(self, path: str, *, params=None):
        if path.startswith("repos/"):
            return {"full_name": path.removeprefix("repos/"), "default_branch": "main"}
        return {}

    def list_open_prs(self, repo: str, *, per_page: int = 25):
        return [
            {
                "number": 423,
                "title": "fix(kv-pool): example PR",
                "user": {"login": "dev1"},
                "draft": False,
                "html_url": f"https://github.com/{repo}/pull/423",
                "updated_at": "2026-12-09T06:00:00Z",
            }
        ]

    def list_pr_reviews(self, repo: str, pr_number: int):
        return []

    def create_pr_review(self, repo: str, pr_number: int, *, commit_id: str, body: str, event=None, comments=None):
        self.created_reviews.append({"event": event, "body": body, "comments": comments})
        return {"id": 808, "html_url": f"https://github.com/{repo}/pull/{pr_number}#pullrequestreview-808"}

    def submit_pending_review(self, repo: str, pr_number: int, review_id: int, *, body=None, event: str = "COMMENT"):
        assert event == "COMMENT"
        self.submitted_pending.append((review_id, body))
        return {"id": review_id, "html_url": f"https://github.com/{repo}/pull/{pr_number}#pullrequestreview-{review_id}"}

    def delete_pending_review(self, repo: str, pr_number: int, review_id: int):
        self.deleted_pending.append(review_id)

    def create_issue_comment(self, repo: str, pr_number: int, body: str):
        self.created_comments.append(body)
        return {"id": 909, "html_url": f"https://github.com/{repo}/pull/{pr_number}#issuecomment-909"}


def _http_json(url: str, *, method: str = "GET", body=None, headers=None):
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=hdrs, method=method)
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_config_save_toml_roundtrip(tmp_path: Path) -> None:
    cfg = parse_config_dict(
        {
            "general": {
                "state_dir": str(tmp_path / "state"),
                "local_repo_map": {"org/repo": "/abs/path/repo"},
            },
            "source": {"mode": "both", "repos": ["org/repo"], "use_notifications": True},
            "agents": {
                "agy_default": {"type": "agy", "effort": "high", "sandbox": True},
                "deepseek": {"type": "http_openai", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key_env": "DS_KEY"},
            },
            "users": {
                "reviewer1": {"mentions": ["reviewer1"], "agent": "agy_default", "publish_mode": "draft"},
                "ai-perf": {"mentions": ["ai-perf"], "agent": "deepseek", "publish_mode": "auto", "post_as_bot": True},
            },
        },
        config_path=tmp_path / "config.toml",
    )
    saved = save_config(cfg)
    reloaded = load_config(saved)
    assert config_to_dict(reloaded) == config_to_dict(cfg)


def test_portal_server_apis_csrf_auth_and_draft_submit(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg = parse_config_dict(
        {
            "general": {"state_dir": str(tmp_path / "state"), "default_workspace_mode": "diff-only"},
            "source": {"mode": "poll", "repos": ["org/repo"]},
            "agents": {"agy_default": {"type": "agy"}},
            "users": {"reviewer1": {"mentions": ["reviewer1"], "agent": "agy_default", "publish_mode": "draft", "notify_desktop": False}},
        },
        config_path=cfg_path,
    )
    save_config(cfg, cfg_path)

    gh = PortalFakeGitHub()
    buf = PortalLogBuffer(maxlen=50)
    buf.emit(logging.LogRecord("test", logging.INFO, "", 0, "hello portal log", (), None))
    ctrl = PortalController(cfg, log_buffer=buf, github_client=gh, start_watcher=False)  # type: ignore[arg-type]

    # Seed one GitHub Pending Review draft in the store + sidecar JSON
    pr_ctx = PRContext(
        repo="org/repo",
        pr_number=423,
        title="fix(kv-pool): example PR",
        body="desc",
        state="open",
        draft=False,
        author="dev1",
        author_type="User",
        base_ref="main",
        base_sha="aaaa",
        head_ref="feat",
        head_sha="bbbb1234",
        head_repo="org/repo",
        html_url="https://github.com/org/repo/pull/423",
        changed_files=1,
        files=[PRFilePatch(filename="a.py", status="modified", additions=1, deletions=0, patch="@@ -1,1 +1,2 @@\n x\n+y\n")],
    )
    ev = MentionEvent(
        repo="org/repo",
        pr_number=423,
        event_type="issue_comment",
        source_id="55",
        author="dev1",
        author_type="User",
        author_association="MEMBER",
        body="@reviewer1 review",
        html_url="https://github.com/org/repo/pull/423#issuecomment-55",
        created_at="2026-12-09T06:00:00Z",
        updated_at="2026-12-09T06:00:00Z",
    )
    dec = ReviewDecision(
        response_mode="pr_review",
        summary="发现 1 项小问题。",
        inline_comments=[InlineFinding(path="a.py", line=2, body="检查空值")],
        runner_name="agy_default",
        model="agy-default",
    )
    pub = publish_decision(
        github=gh,  # type: ignore[arg-type]
        state_dir=cfg.general.state_dir,
        event=ev,
        pr_context=pr_ctx,
        profile=cfg.users["reviewer1"],
        decision=dec,
        uncovered_files=[],
    )
    dk = ev.dedupe_key("reviewer1")
    ctrl.store.try_claim(
        dedupe_key=dk,
        repo="org/repo",
        pr_number=423,
        event_type="issue_comment",
        source_id="55",
        target_user="reviewer1",
        requester="dev1",
        agent_name="agy_default",
        publish_mode="draft",
    )
    ctrl.store.update_run(
        dk,
        status=pub.status,
        head_sha=pr_ctx.head_sha,
        response_mode="pr_review",
        html_url=pub.html_url,
        local_draft_path=pub.local_draft_path,
        draft_json_path=pub.draft_json_path,
        review_id=pub.review_id,
        summary_preview="发现 1 项小问题。",
    )

    server = create_portal_server(ctrl, host="127.0.0.1", port=0, auth_token="secret-tok")
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        # Static index served without auth token
        with urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            assert b"PR Mention Agent" in resp.read()

        # API without token -> 401
        try:
            _http_json(f"{base}/api/status")
            assert False, "expected 401"
        except HTTPError as err:
            assert err.code == 401

        auth_hdr = {"Authorization": "Bearer secret-tok"}
        csrf_hdr = {**auth_hdr, "X-PMA-CSRF": "1"}

        # Status + drafts + open PRs + doctor + logs
        code, st = _http_json(f"{base}/api/status", headers=auth_hdr)
        assert code == 200 and st["counts"]["drafts_pending"] == 1
        assert st["github_login"] == "reviewer1"

        _, dr = _http_json(f"{base}/api/drafts", headers=auth_hdr)
        assert len(dr["drafts"]) == 1
        run_id = dr["drafts"][0]["id"]
        assert dr["drafts"][0]["draft"]["pr_title"] == "fix(kv-pool): example PR"
        assert len(dr["drafts"][0]["draft"]["inline_comments"]) == 1

        _, prs = _http_json(f"{base}/api/repos/org/repo/prs", headers=auth_hdr)
        assert prs["prs"][0]["number"] == 423

        _, logs = _http_json(f"{base}/api/logs", headers=auth_hdr)
        assert any("hello portal log" in r["message"] for r in logs["logs"])

        # Mutation without CSRF header -> 403
        try:
            _http_json(f"{base}/api/drafts/{run_id}/submit", method="POST", body={}, headers=auth_hdr)
            assert False, "expected 403"
        except HTTPError as err:
            assert err.code == 403

        # Submit draft with edited body containing `/approve` -> sanitized & submitted as COMMENT!
        code, sub = _http_json(
            f"{base}/api/drafts/{run_id}/submit",
            method="POST",
            body={"body": "确认意见如下\n/approve\n"},
            headers=csrf_hdr,
        )
        assert code == 200 and sub["status"] == "published"
        assert len(gh.submitted_pending) == 1
        assert gh.submitted_pending[0][0] == 808
        assert "/approve" not in (gh.submitted_pending[0][1] or "")

        # Config hot-reload: add a second user via PUT /api/config
        _, cfg_res = _http_json(f"{base}/api/config", headers=auth_hdr)
        new_cfg = cfg_res["config"]
        new_cfg["users"]["Alice"] = {
            **new_cfg["users"]["reviewer1"],
            "mentions": ["Alice"],
            "publish_mode": "auto",
        }
        code, updated = _http_json(f"{base}/api/config", method="PUT", body=new_cfg, headers=csrf_hdr)
        assert code == 200 and "Alice" in updated["config"]["users"]
        assert "Alice" in load_config(cfg_path).users

        # Clear finished jobs keeps running jobs and removes completed/failed ones
        ctrl._jobs["j_done"] = {"id": "j_done", "status": "completed", "created_at": "2026-12-09T00:00:00Z"}
        ctrl._jobs["j_run"] = {"id": "j_run", "status": "running", "created_at": "2026-12-09T00:01:00Z"}
        code, cleared = _http_json(f"{base}/api/jobs/clear", method="POST", body={}, headers=csrf_hdr)
        assert code == 200 and cleared == {"removed": 1, "remaining": 1}
        assert "j_run" in ctrl._jobs and "j_done" not in ctrl._jobs
    finally:
        server.shutdown()
        server.server_close()
        ctrl.shutdown()
