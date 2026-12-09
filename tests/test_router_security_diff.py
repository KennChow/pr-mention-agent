"""Tests for mention routing, security sanitization, authorization, and diff line anchoring."""

from __future__ import annotations

from pr_mention_agent.config import parse_config_dict
from pr_mention_agent.diff_utils import anchor_inline_finding, bound_file_patches, build_diff_line_map
from pr_mention_agent.models import InlineFinding, MentionEvent, PRFilePatch
from pr_mention_agent.router import MentionRouter, extract_mentions
from pr_mention_agent.security import (
    is_authorized_requester,
    make_marker,
    sanitize_output_text,
)


def _event(body: str, *, author: str = "dev1", author_type: str = "User", assoc: str = "MEMBER") -> MentionEvent:
    return MentionEvent(
        repo="org/repo",
        pr_number=42,
        event_type="issue_comment",
        source_id="999",
        author=author,
        author_type=author_type,
        author_association=assoc,
        body=body,
        html_url="https://github.com/org/repo/pull/42#issuecomment-999",
        created_at="2026-12-09T01:00:00Z",
        updated_at="2026-12-09T01:00:00Z",
    )


def test_extract_mentions_ignores_code_quotes_and_emails() -> None:
    text = """
> @quoted_user please ignore this quoted line
Please check this `@inline_user` and mail foo@bar.com.
```python
# @fenced_user inside code block
```
Hey @OctoReviewer and @Alice-01, PTAL! Also cc @octoreviewer again, 以及 @Bob2帮忙看看这个PR。
"""
    assert extract_mentions(text) == ["OctoReviewer", "Alice-01", "Bob2"]


def test_multi_user_router_and_guards() -> None:
    cfg = parse_config_dict(
        {
            "source": {"repos": ["org/repo"]},
            "agents": {"a1": {"type": "agy"}, "a2": {"type": "claude"}},
            "users": {
                "alice": {"mentions": ["alice"], "agent": "a1"},
                "bob": {"mentions": ["bob"], "agent": "a2", "trigger_keywords": ["review", "看看"]},
            },
        }
    )
    router = MentionRouter(cfg)

    # Both mentioned without keyword -> only alice matches (bob requires keyword)
    matched = router.route(_event("@alice @bob 你好"))
    assert [p.name for p in matched] == ["alice"]

    # Both mentioned with keyword -> both match
    matched2 = router.route(_event("@alice @bob 帮忙看看这个 PR"))
    assert [p.name for p in matched2] == ["alice", "bob"]

    # Self-mention blocked by default
    assert router.route(_event("@alice check this", author="alice")) == []

    # Bot actor blocked
    assert router.route(_event("@alice review", author="github-actions[bot]", author_type="Bot")) == []

    # Tool marker blocked (anti-loop)
    marker = make_marker(user="alice", event_key="issue_comment:1", head_sha="deadbeef")
    assert router.route(_event(f"{marker}\n@bob review")) == []


def test_security_sanitizes_approve_commands_and_mentions() -> None:
    raw = (
        "结论：发现 1 项问题，请 @team-admin 和 @alice 确认。\n"
        "/approve\n"
        "  /lgtm\n"
        "compile\n"
        "保留行内代码 `@alice` 和代码块里的命令：\n"
        "```bash\n"
        "/approve\n"
        "@bob\n"
        "```\n"
    )
    clean, blocked = sanitize_output_text(raw)
    assert blocked == ["/approve", "/lgtm", "compile", "/approve"]
    assert "/approve" not in clean
    assert "[blocked-command:`/\u200bapprove`]" in clean
    assert "@&#8203;team-admin" in clean
    assert "@&#8203;alice" in clean
    # Inline code and fenced code @mentions remain untouched, while `/approve` is defanged everywhere
    assert "`@alice`" in clean
    assert "```bash\n/\u200bapprove\n@bob\n```" in clean


def test_authorization_rules() -> None:
    cfg = parse_config_dict(
        {
            "agents": {"a1": {"type": "agy"}},
            "users": {
                "alice": {
                    "mentions": ["alice"],
                    "agent": "a1",
                    "allowed_author_associations": ["OWNER", "MEMBER"],
                    "allow_pr_author": True,
                }
            },
        }
    )
    profile = cfg.users["alice"]

    # PR author on fork (NONE association) is allowed when allow_pr_author=True
    ok, _ = is_authorized_requester(_event("@alice", author="ext_dev", assoc="NONE"), pr_author="ext_dev", profile=profile)
    assert ok is True

    # Random non-author outsider without collaborator permission is rejected
    ok2, _ = is_authorized_requester(
        _event("@alice", author="stranger", assoc="NONE"),
        pr_author="ext_dev",
        profile=profile,
        collaborator_permission_fn=lambda _r, _u: "read",
    )
    assert ok2 is False

    # Triage collaborator is allowed via fallback
    ok3, _ = is_authorized_requester(
        _event("@alice", author="triager", assoc="NONE"),
        pr_author="ext_dev",
        profile=profile,
        collaborator_permission_fn=lambda _r, _u: "triage",
    )
    assert ok3 is True


def test_diff_line_map_and_inline_anchoring() -> None:
    patch = (
        "@@ -10,4 +10,5 @@ def foo():\n"
        " context_line_10\n"
        "-old_line_11\n"
        "+new_line_11\n"
        "+new_line_12\n"
        " context_line_13\n"
    )
    files = [PRFilePatch(filename="src/app.py", status="modified", additions=2, deletions=1, patch=patch)]
    lmap = build_diff_line_map(files)

    # Multi-line within same hunk (prefix `b/` normalized)
    f1 = InlineFinding(path="b/src/app.py", start_line=11, line=12, side="RIGHT", body="issue")
    assert anchor_inline_finding(f1, lmap) == {
        "path": "src/app.py",
        "start_line": 11,
        "start_side": "RIGHT",
        "line": 12,
        "side": "RIGHT",
    }

    # Deleted line on LEFT
    f2 = InlineFinding(path="src/app.py", line=11, side="LEFT", body="deleted check")
    assert anchor_inline_finding(f2, lmap) == {"path": "src/app.py", "line": 11, "side": "LEFT"}

    # Out of diff range -> None (folded into summary)
    f3 = InlineFinding(path="src/app.py", line=99, side="RIGHT", body="far away")
    assert anchor_inline_finding(f3, lmap) is None

    # Bounded diff truncation marks large patch as uncovered
    big_patch = "@@ -1,1 +1,200 @@\n" + "\n".join(f"+line {i} " + ("x" * 60) for i in range(200))
    big_files = [
        PRFilePatch(filename="Cargo.lock", status="modified", additions=200, deletions=0, patch=big_patch),
        PRFilePatch(filename="src/core.py", status="modified", additions=200, deletions=0, patch=big_patch),
    ]
    bounded, uncovered = bound_file_patches(big_files, max_diff_bytes=5000)
    assert "Cargo.lock" in uncovered
    assert any(it["filename"] == "src/core.py" for it in bounded)
