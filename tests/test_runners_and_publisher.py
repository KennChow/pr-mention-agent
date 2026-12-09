"""Tests for multi-Agent runners and GitHub publisher (draft / auto / dry-run)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from unittest.mock import patch

from pr_mention_agent.config import AgentConfig, UserProfile
from pr_mention_agent.github_client import GitHubApiError
from pr_mention_agent.models import InlineFinding, MentionEvent, PRContext, PRFilePatch, ReviewDecision
from pr_mention_agent.prompt_builder import REVIEW_OUTPUT_SCHEMA
from pr_mention_agent.publisher import publish_decision
from pr_mention_agent.runners import create_runner
from pr_mention_agent.runners.base import RunInput, parse_decision
from pr_mention_agent.security import make_marker


def test_parse_decision_envelopes() -> None:
    # Antigravity CLI envelope (`structured_output`)
    agy_out = json.dumps(
        {
            "conversation_id": "abc",
            "status": "SUCCESS",
            "structured_output": {
                "response_mode": "pr_review",
                "skip_reason": "",
                "summary": "发现 1 项问题。",
                "inline_comments": [
                    {
                        "path": "src/a.py",
                        "line": 12,
                        "start_line": 0,
                        "side": "RIGHT",
                        "severity": "high",
                        "dimension": "正确性",
                        "body": "空指针风险。",
                    }
                ],
            },
        }
    )
    dec = parse_decision(agy_out, runner_name="agy_default", model="gemini")
    assert dec.response_mode == "pr_review"
    assert len(dec.inline_comments) == 1
    assert dec.inline_comments[0].start_line is None
    assert dec.metadata["conversation_id"] == "abc"

    # Claude envelope (`result` containing fenced JSON)
    claude_out = json.dumps(
        {
            "type": "result",
            "result": '```json\n{"response_mode":"skip","skip_reason":"just saying thanks","summary":"","inline_comments":[]}\n```',
        }
    )
    dec2 = parse_decision(claude_out, runner_name="claude_readonly")
    assert dec2.response_mode == "skip"
    assert "thanks" in dec2.skip_reason

    # Regression test: agy returns Markdown containing a Python/JSON dict snippet without `structured_output`
    md_with_dict = json.dumps(
        {
            "conversation_id": "conv-423",
            "status": "SUCCESS",
            "response": '### 检视结论\n发现 1 项问题，例如日志字典 `{"code": -705, "ok": false}` 未校验级别。\n',
            "json_schema": REVIEW_OUTPUT_SCHEMA,
        },
        ensure_ascii=False,
    )
    dec3 = parse_decision(md_with_dict, runner_name="agy_default")
    assert dec3.response_mode == "pr_review"
    assert "发现 1 项问题" in dec3.summary
    assert dec3.metadata["parsed_as"] == "envelope_text_fallback"

    # Error envelope surfaces explicit error instead of empty response_mode
    err_env = json.dumps({"conversation_id": "conv-err", "status": "ERROR", "error": "quota exceeded"})
    try:
        parse_decision(err_env, runner_name="agy_default")
        assert False, "expected RunnerError"
    except Exception as exc:
        assert "quota exceeded" in str(exc)


def test_custom_runner_executes_real_script(tmp_path: Path) -> None:
    script = tmp_path / "fake_agent.py"
    script.write_text(
        "import json, sys, pathlib\n"
        "prompt_text = pathlib.Path(sys.argv[1]).read_text(encoding='utf-8')\n"
        "out_file = pathlib.Path(sys.argv[2])\n"
        "out_file.write_text(json.dumps({\n"
        "  'response_mode': 'comment_reply',\n"
        "  'skip_reason': '',\n"
        "  'summary': f'Received {len(prompt_text)} chars.',\n"
        "  'inline_comments': []\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    cfg = AgentConfig(
        name="custom_test",
        type="custom",
        command=[sys.executable, str(script), "{prompt_file}", "{output_file}"],
    )
    runner = create_runner(cfg)
    dec = runner.run(
        RunInput(
            prompt="hello review",
            schema=REVIEW_OUTPUT_SCHEMA,
            workspace_dir=tmp_path,
            repo="org/repo",
            pr_number=7,
            target_user="alice",
        )
    )
    assert dec.response_mode == "comment_reply"
    assert "Received 12 chars." in dec.summary


def test_agy_claude_codex_argv_construction(tmp_path: Path) -> None:
    sample_stdout = json.dumps(
        {
            "structured_output": {
                "response_mode": "comment_reply",
                "skip_reason": "",
                "summary": "looks good",
                "inline_comments": [],
            }
        }
    )

    class FakeProc:
        returncode = 0
        stdout = sample_stdout
        stderr = ""

    # Agy runner
    agy = create_runner(AgentConfig(name="a", type="agy", model="pro", effort="high", sandbox=True))
    with patch("subprocess.run", return_value=FakeProc()) as m_run:
        agy.run(RunInput("short prompt", REVIEW_OUTPUT_SCHEMA, tmp_path, "org/repo", 1, "alice"))
        cmd = m_run.call_args.args[0]
        assert "--sandbox" in cmd
        assert "--mode" not in cmd
        assert "--disable-slash-commands" in cmd
        assert any(arg == "-p=short prompt" for arg in cmd)

    # Agy runner retries cleanly once if first turn hits denied_actions
    class DeniedProc:
        returncode = 0
        stdout = json.dumps({"status": "SUCCESS", "response": "", "denied_actions": [{"action": "command", "display_name": "Bash"}]})
        stderr = ""

    with patch("subprocess.run", side_effect=[DeniedProc(), FakeProc()]) as m_retry:
        dec_retry = agy.run(RunInput("short prompt", REVIEW_OUTPUT_SCHEMA, tmp_path, "org/repo", 1, "alice"))
        assert dec_retry.summary == "looks good"
        assert m_retry.call_count == 2

    # Agy runner retries on transient retryable network EOF error (both exit code 3 and exit code 1)
    class RetryableErrProc:
        returncode = 3
        stdout = ""
        stderr = 'AGY_ERROR: {"short_error":"EOF","retryable":true}'

    class Exit1EofProc:
        returncode = 1
        stdout = ""
        stderr = 'error: Eligibility check failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist": EOF'

    with patch("subprocess.run", side_effect=[RetryableErrProc(), Exit1EofProc(), FakeProc()]) as m_net, patch("time.sleep"):
        dec_net = agy.run(RunInput("short prompt", REVIEW_OUTPUT_SCHEMA, tmp_path, "org/repo", 1, "alice"))
        assert dec_net.summary == "looks good"
        assert m_net.call_count == 3

    # Claude runner
    claude = create_runner(AgentConfig(name="c", type="claude", restricted=True, tools=["Read", "Grep"]))
    with patch("subprocess.run", return_value=FakeProc()) as m_run:
        claude.run(RunInput("short prompt", REVIEW_OUTPUT_SCHEMA, tmp_path, "org/repo", 1, "alice"))
        cmd = m_run.call_args.args[0]
        assert "-p" in cmd
        assert "--restricted" in cmd
        assert "--tools" in cmd and "Read,Grep" in cmd
        assert m_run.call_args.kwargs["input"] == "short prompt"

    # Codex runner
    codex = create_runner(AgentConfig(name="x", type="codex", sandbox="read-only"))
    with patch("subprocess.run", return_value=FakeProc()) as m_run:
        codex.run(RunInput("short prompt", REVIEW_OUTPUT_SCHEMA, tmp_path, "org/repo", 1, "alice"))
        cmd = m_run.call_args.args[0]
        assert cmd[1] == "exec"
        assert "--sandbox" in cmd and "read-only" in cmd
        assert "--ephemeral" in cmd
        assert cmd[-1] == "-"


class FakeGitHub:
    def __init__(self, *, existing_reviews=None, existing_issue_comments=None, fail_inline_422: bool = False) -> None:
        self.existing_reviews = list(existing_reviews or [])
        self.existing_issue_comments = list(existing_issue_comments or [])
        self.fail_inline_422 = fail_inline_422
        self.created_reviews: list[dict] = []
        self.deleted_reviews: list[int] = []
        self.updated_reviews: list[tuple[int, str]] = []
        self.updated_issue_comments: list[tuple[int, str]] = []
        self.created_issue_comments: list[str] = []
        self.replied_review_comments: list[tuple[int, str]] = []

    def get_authenticated_login(self) -> str:
        return "reviewer1"

    def list_pr_reviews(self, repo: str, pr_number: int) -> list[dict]:
        return list(self.existing_reviews)

    def get_issue_comments(self, repo: str, pr_number: int) -> list[dict]:
        return list(self.existing_issue_comments)

    def delete_pending_review(self, repo: str, pr_number: int, review_id: int) -> None:
        self.deleted_reviews.append(review_id)

    def update_pr_review(self, repo: str, pr_number: int, review_id: int, body: str) -> dict:
        self.updated_reviews.append((review_id, body))
        return {"id": review_id}

    def update_issue_comment(self, repo: str, comment_id: int, body: str) -> dict:
        self.updated_issue_comments.append((comment_id, body))
        return {"id": comment_id}

    def create_pr_review(self, repo: str, pr_number: int, *, commit_id: str, body: str, event=None, comments=None) -> dict:
        if self.fail_inline_422 and comments:
            raise GitHubApiError(422, "Unprocessable Entity")
        rec = {"commit_id": commit_id, "body": body, "event": event, "comments": comments}
        self.created_reviews.append(rec)
        return {"id": 501, "html_url": f"https://github.com/{repo}/pull/{pr_number}#pullrequestreview-501"}

    def create_issue_comment(self, repo: str, pr_number: int, body: str) -> dict:
        self.created_issue_comments.append(body)
        return {"id": 601, "html_url": f"https://github.com/{repo}/pull/{pr_number}#issuecomment-601"}

    def reply_to_review_comment(self, repo: str, pr_number: int, comment_id: int, body: str) -> dict:
        self.replied_review_comments.append((comment_id, body))
        return {"id": 701, "html_url": f"https://github.com/{repo}/pull/{pr_number}#discussion_r701"}


def _sample_pr_ctx() -> PRContext:
    patch_str = "@@ -1,2 +1,3 @@\n line1\n+line2\n line3\n"
    return PRContext(
        repo="org/repo",
        pr_number=5,
        title="Fix bug",
        body="desc",
        state="open",
        draft=False,
        author="dev1",
        author_type="User",
        base_ref="main",
        base_sha="111111111111",
        head_ref="feat",
        head_sha="222222222222",
        head_repo="org/repo",
        html_url="https://github.com/org/repo/pull/5",
        changed_files=1,
        files=[PRFilePatch(filename="a.py", status="modified", additions=1, deletions=0, patch=patch_str)],
    )


def _sample_event(event_type: str = "issue_comment") -> MentionEvent:
    return MentionEvent(
        repo="org/repo",
        pr_number=5,
        event_type=event_type,  # type: ignore[arg-type]
        source_id="88",
        author="dev1",
        author_type="User",
        author_association="MEMBER",
        body="@reviewer1 please review",
        html_url="https://github.com/org/repo/pull/5#issuecomment-88",
        created_at="2026-12-09T01:00:00Z",
        updated_at="2026-12-09T01:00:00Z",
        in_reply_to_id=88 if event_type == "pull_request_review_comment" else None,
    )


def test_publisher_draft_mode_replaces_tool_draft_and_preserves_manual_draft(tmp_path: Path) -> None:
    profile = UserProfile(name="reviewer1", mentions=["reviewer1"], agent="agy_default", publish_mode="draft", notify_desktop=False)
    decision = ReviewDecision(
        response_mode="pr_review",
        summary="发现 1 项问题。\n/approve",
        inline_comments=[
            InlineFinding(path="a.py", line=2, body="检查空值"),
            InlineFinding(path="a.py", line=999, body="行号越界自动折回总评"),
        ],
        runner_name="agy_default",
    )

    # Case 1: existing tool pending review -> safely replaced
    tool_marker = make_marker(user="reviewer1", event_key="old", head_sha="000000")
    gh1 = FakeGitHub(existing_reviews=[{"id": 10, "state": "PENDING", "user": {"login": "reviewer1"}, "body": tool_marker}])
    res1 = publish_decision(
        github=gh1,  # type: ignore[arg-type]
        state_dir=tmp_path,
        event=_sample_event(),
        pr_context=_sample_pr_ctx(),
        profile=profile,
        decision=decision,
        uncovered_files=[],
    )
    assert res1.status == "drafted"
    assert gh1.deleted_reviews == [10]
    assert len(gh1.created_reviews) == 1
    assert gh1.created_reviews[0]["event"] is None  # PENDING!
    assert len(gh1.created_reviews[0]["comments"]) == 1
    assert "\n/approve" not in gh1.created_reviews[0]["body"]
    assert "行号越界自动折回总评" in gh1.created_reviews[0]["body"]
    assert Path(res1.local_draft_path).exists()

    # Case 2: existing MANUAL human pending review -> NEVER deleted, saved locally!
    gh2 = FakeGitHub(existing_reviews=[{"id": 20, "state": "PENDING", "user": {"login": "reviewer1"}, "body": "My hand-written notes"}])
    res2 = publish_decision(
        github=gh2,  # type: ignore[arg-type]
        state_dir=tmp_path,
        event=_sample_event(),
        pr_context=_sample_pr_ctx(),
        profile=profile,
        decision=decision,
        uncovered_files=[],
    )
    assert res2.status == "draft_saved_locally"
    assert gh2.deleted_reviews == []
    assert gh2.created_reviews == []
    assert Path(res2.local_draft_path).exists()


def test_publisher_auto_thread_reply_and_skip(tmp_path: Path) -> None:
    profile = UserProfile(name="reviewer1", mentions=["reviewer1"], agent="agy_default", publish_mode="auto", notify_desktop=False)
    gh = FakeGitHub()

    # Reply in review comment thread
    dec_reply = ReviewDecision(response_mode="comment_reply", summary="这里不会有竞态，因为持有锁。", runner_name="agy_default")
    res = publish_decision(
        github=gh,  # type: ignore[arg-type]
        state_dir=tmp_path,
        event=_sample_event("pull_request_review_comment"),
        pr_context=_sample_pr_ctx(),
        profile=profile,
        decision=dec_reply,
        uncovered_files=[],
    )
    assert res.status == "published"
    assert len(gh.replied_review_comments) == 1
    assert gh.replied_review_comments[0][0] == 88

    # Skip mode publishes nothing
    dec_skip = ReviewDecision(response_mode="skip", summary="", skip_reason="casual thanks")
    res_skip = publish_decision(
        github=gh,  # type: ignore[arg-type]
        state_dir=tmp_path,
        event=_sample_event(),
        pr_context=_sample_pr_ctx(),
        profile=profile,
        decision=dec_skip,
        uncovered_files=[],
    )
    assert res_skip.status == "skipped"
    assert gh.created_issue_comments == []


def test_publisher_auto_cleans_stale_tool_pending_and_folds_old_comments(tmp_path: Path) -> None:
    profile = UserProfile(name="reviewer1", mentions=["reviewer1"], agent="agy_default", publish_mode="auto", notify_desktop=False)
    old_marker = make_marker(user="reviewer1", event_key="issue_comment:1", head_sha="aaaa1111")
    gh = FakeGitHub(
        existing_reviews=[
            {"id": 101, "state": "PENDING", "user": {"login": "reviewer1"}, "body": old_marker + "\nold draft"},
            {"id": 102, "state": "COMMENTED", "user": {"login": "reviewer1"}, "body": old_marker + "\nold published review"},
        ],
        existing_issue_comments=[
            {"id": 201, "user": {"login": "reviewer1"}, "body": old_marker + "\nold fallback comment"},
        ],
    )
    decision = ReviewDecision(
        response_mode="pr_review",
        summary="新提交检视结果。",
        inline_comments=[InlineFinding(path="a.py", line=2, body="检查空值")],
        runner_name="agy_default",
    )
    res = publish_decision(
        github=gh,  # type: ignore[arg-type]
        state_dir=tmp_path,
        event=_sample_event(),
        pr_context=_sample_pr_ctx(),
        profile=profile,
        decision=decision,
        uncovered_files=[],
    )
    assert res.status == "published"
    assert gh.deleted_reviews == [101]
    assert len(gh.created_reviews) == 1 and gh.created_reviews[0]["event"] == "COMMENT"
    assert len(gh.updated_reviews) == 1 and gh.updated_reviews[0][0] == 102
    assert len(gh.updated_issue_comments) == 1 and gh.updated_issue_comments[0][0] == 201
    assert "已被[最新检视结果]" in gh.updated_reviews[0][1]
