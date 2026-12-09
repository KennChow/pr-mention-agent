"""Safe GitHub review/comment publisher supporting draft (Pending Review), auto, and dry-run modes."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any

from .config import UserProfile
from .diff_utils import anchor_inline_finding, build_diff_line_map
from .github_client import GitHubApiError, GitHubClient
from .models import InlineFinding, MentionEvent, PRContext, PublishMode, PublishResult, ReviewDecision
from .notifier import send_desktop_notification, send_webhook_notification
from .security import has_tool_marker, make_marker, sanitize_output_text

LOG = logging.getLogger(__name__)

SEVERITY_LABELS = {
    "critical": "严重",
    "high": "高危",
    "medium": "中等",
    "low": "轻微",
}


def _format_inline_body(finding: InlineFinding, sanitized_body: str) -> str:
    stripped = sanitized_body.lstrip()
    if stripped.startswith(("【", "**【")):
        return sanitized_body
    sev = SEVERITY_LABELS.get(finding.severity, finding.severity)
    dim = f"【{finding.dimension}】" if finding.dimension else ""
    return f"**【{sev}】{dim}**\n\n{sanitized_body}"


def _format_unanchored_section(items: list[tuple[InlineFinding, str]]) -> str:
    if not items:
        return ""
    lines = ["\n### 补充意见（未定位到具体 diff 行）\n"]
    for idx, (finding, body) in enumerate(items, 1):
        sev = SEVERITY_LABELS.get(finding.severity, finding.severity)
        dim = f"【{finding.dimension}】" if finding.dimension else ""
        loc = f"`{finding.path}:{finding.start_line}-{finding.line}`" if finding.start_line else f"`{finding.path}:{finding.line}`"
        lines.append(f"{idx}. **【{sev}】{dim}** ({loc})\n   {body}")
    return "\n".join(lines)


def _format_header(
    *,
    marker: str,
    event: MentionEvent,
    pr_context: PRContext,
    profile: UserProfile,
    decision: ReviewDecision,
    uncovered_files: list[str],
    inline_count: int,
) -> str:
    agent_tag = f"`{decision.runner_name}`" + (f" ({decision.model})" if decision.model else "")
    if profile.post_as_bot:
        label = profile.bot_label or f"代表 `{profile.name}` 的 AI 预审助手"
        banner = f"> 🤖 **{label}**（via {agent_tag}），响应 [触发评论]({event.html_url})；仅供参考，不代表人工审批。"
    else:
        banner = f"> 🤖 AI 辅助意见（via {agent_tag}），响应 [触发评论]({event.html_url})；基于提交 `{pr_context.head_sha[:12]}`，不代表审批确认。"

    parts = [marker, banner]
    if inline_count > 0:
        parts.append(f"已附带 {inline_count} 条行间检视评论。")
    if uncovered_files:
        shown = ", ".join(f"`{f}`" for f in uncovered_files[:10])
        more = f" 等共 {len(uncovered_files)} 个文件" if len(uncovered_files) > 10 else ""
        parts.append(f"未完整覆盖 diff 的文件：{shown}{more}。")
    return "\n\n".join(parts)


def _save_local_draft(
    state_dir: Path,
    *,
    event: MentionEvent,
    pr_context: PRContext,
    profile: UserProfile,
    decision: ReviewDecision,
    full_body: str,
    summary_markdown: str,
    anchored_comments: list[dict[str, Any]],
    unanchored_items: list[tuple[InlineFinding, str]],
) -> tuple[Path, Path]:
    drafts_dir = state_dir / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    safe_repo = re.sub(r"[^A-Za-z0-9_.-]", "_", event.repo)
    safe_user = re.sub(r"[^A-Za-z0-9_.-]", "_", profile.name)
    safe_src = re.sub(r"[^A-Za-z0-9_.-]", "_", event.source_id)
    stem = f"{safe_repo}__pr{event.pr_number}__{safe_user}__{safe_src}"
    draft_path = drafts_dir / f"{stem}.md"
    json_path = drafts_dir / f"{stem}.json"

    sections = [
        f"# PR Draft Review: {event.repo}#{event.pr_number}",
        f"- **PR**: {pr_context.html_url}",
        f"- **Trigger**: {event.html_url} (by `{event.author}`)",
        f"- **Profile**: `{profile.name}` | **Commit**: `{pr_context.head_sha[:12]}`",
        "",
        "## Summary Body",
        "",
        full_body,
    ]
    if anchored_comments:
        sections.extend(["", "## Inline Comments", ""])
        for i, item in enumerate(anchored_comments, 1):
            loc = (
                f"{item['path']}:{item['start_line']}-{item['line']}"
                if "start_line" in item
                else f"{item['path']}:{item['line']}"
            )
            sections.append(f"### {i}. `{loc}` ({item.get('side', 'RIGHT')})\n\n{item['body']}\n")
    draft_path.write_text("\n".join(sections) + "\n", encoding="utf-8")

    payload = {
        "repo": event.repo,
        "pr_number": event.pr_number,
        "pr_title": pr_context.title,
        "pr_url": pr_context.html_url,
        "head_sha": pr_context.head_sha,
        "base_sha": pr_context.base_sha,
        "trigger_url": event.html_url,
        "event_type": event.event_type,
        "source_id": event.source_id,
        "requester": event.author,
        "target_user": profile.name,
        "agent_name": decision.runner_name,
        "model": decision.model,
        "response_mode": decision.response_mode,
        "duration_seconds": round(decision.duration_seconds, 2),
        "summary_markdown": summary_markdown,
        "review_body": full_body,
        "inline_comments": anchored_comments,
        "unanchored_comments": [
            {
                "path": f.path,
                "line": f.line,
                "start_line": f.start_line,
                "side": f.side,
                "severity": f.severity,
                "dimension": f.dimension,
                "body": clean_body,
            }
            for f, clean_body in unanchored_items
        ],
    }
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return draft_path, json_path


def publish_decision(
    *,
    github: GitHubClient,
    state_dir: Path,
    event: MentionEvent,
    pr_context: PRContext,
    profile: UserProfile,
    decision: ReviewDecision,
    uncovered_files: list[str],
    publish_mode_override: PublishMode | None = None,
) -> PublishResult:
    """Sanitize and publish (or draft/dry-run/skip) a ReviewDecision."""
    mode: PublishMode = publish_mode_override or profile.publish_mode

    if decision.response_mode == "skip":
        return PublishResult(
            status="skipped",
            publish_mode=mode,
            detail=decision.skip_reason or "skipped as casual mention",
        )

    sanitized_summary, blocked_summary = sanitize_output_text(decision.summary)
    blocked_all = list(blocked_summary)

    line_map = build_diff_line_map(pr_context.files)
    anchored_comments: list[dict[str, Any]] = []
    unanchored_items: list[tuple[InlineFinding, str]] = []

    for finding in decision.inline_comments:
        clean_body, blocked_inline = sanitize_output_text(finding.body)
        blocked_all.extend(blocked_inline)
        target = anchor_inline_finding(finding, line_map)
        if target is not None:
            anchored_comments.append({**target, "body": _format_inline_body(finding, clean_body)})
        else:
            unanchored_items.append((finding, clean_body))

    if blocked_all:
        LOG.warning(
            "Blocked dangerous commands in agent output for %s#%s: %s",
            event.repo,
            event.pr_number,
            blocked_all,
        )

    marker = make_marker(
        user=profile.name,
        event_key=f"{event.event_type}:{event.source_id}",
        head_sha=pr_context.head_sha,
    )
    header = _format_header(
        marker=marker,
        event=event,
        pr_context=pr_context,
        profile=profile,
        decision=decision,
        uncovered_files=uncovered_files,
        inline_count=len(anchored_comments),
    )

    body_with_unanchored = sanitized_summary + _format_unanchored_section(unanchored_items)
    full_body_for_fallback = (
        sanitized_summary
        + _format_unanchored_section(
            [(f, sanitize_output_text(f.body)[0]) for f in decision.inline_comments]
        )
    )
    review_body = f"{header}\n\n{body_with_unanchored}".strip()
    fallback_body = f"{header}\n\n{full_body_for_fallback}".strip()

    # Keep within GitHub's 65536 char comment limit.
    if len(review_body) > 60_000:
        review_body = review_body[:59_900] + "\n\n... (truncated)"
    if len(fallback_body) > 60_000:
        fallback_body = fallback_body[:59_900] + "\n\n... (truncated)"

    local_draft_path = ""
    draft_json_path = ""
    if mode in {"draft", "dry-run"}:
        saved_md, saved_json = _save_local_draft(
            state_dir,
            event=event,
            pr_context=pr_context,
            profile=profile,
            decision=decision,
            full_body=review_body,
            summary_markdown=sanitized_summary,
            anchored_comments=anchored_comments,
            unanchored_items=unanchored_items,
        )
        local_draft_path = str(saved_md)
        draft_json_path = str(saved_json)

    if mode == "dry-run":
        result = PublishResult(
            status="dry_run",
            publish_mode=mode,
            html_url=pr_context.html_url,
            local_draft_path=local_draft_path,
            draft_json_path=draft_json_path,
            inline_posted=len(anchored_comments),
            inline_unanchored=len(unanchored_items),
            detail="dry-run only; saved locally",
        )
        _notify(profile, event, pr_context, result)
        return result

    if mode == "draft":
        result = _publish_pending_review(
            github=github,
            event=event,
            pr_context=pr_context,
            profile=profile,
            review_body=review_body,
            fallback_body=fallback_body,
            anchored_comments=anchored_comments,
            unanchored_count=len(unanchored_items),
            local_draft_path=local_draft_path,
            draft_json_path=draft_json_path,
        )
        _notify(profile, event, pr_context, result)
        return result

    # mode == "auto"
    result = _publish_auto(
        github=github,
        event=event,
        pr_context=pr_context,
        profile=profile,
        decision=decision,
        review_body=review_body,
        fallback_body=fallback_body,
        anchored_comments=anchored_comments,
        unanchored_count=len(unanchored_items),
    )
    _notify(profile, event, pr_context, result)
    return result


def _cleanup_tool_pending_reviews(
    *,
    github: GitHubClient,
    repo: str,
    pr_number: int,
    replace_existing_tool_draft: bool,
) -> tuple[bool, str]:
    """Delete stale tool-created PENDING reviews by the acting user.

    Returns (can_create_review, reason). Never touches human-written PENDING reviews.
    """
    acting_login = ""
    try:
        acting_login = github.get_authenticated_login().lower()
    except GitHubApiError:
        pass

    try:
        existing_reviews = github.list_pr_reviews(repo, pr_number)
    except GitHubApiError as err:
        LOG.warning("Could not list existing reviews on %s#%s: %s", repo, pr_number, err)
        return True, ""

    for rev in existing_reviews:
        if rev.get("state") != "PENDING":
            continue
        rev_user = str((rev.get("user") or {}).get("login") or "").lower()
        if acting_login and rev_user != acting_login:
            continue
        if has_tool_marker(rev.get("body")) and replace_existing_tool_draft:
            try:
                github.delete_pending_review(repo, pr_number, int(rev["id"]))
                LOG.info("Deleted stale tool pending review %s on %s#%s", rev["id"], repo, pr_number)
            except GitHubApiError as err:
                LOG.warning("Failed deleting stale tool pending review %s: %s", rev["id"], err)
                return False, f"Could not replace existing pending review ({err})"
        else:
            return False, "Existing manual PENDING review found on GitHub; preserved it."
    return True, ""


def _collapse_earlier_tool_posts(
    *,
    github: GitHubClient,
    repo: str,
    pr_number: int,
    profile_name: str,
    new_url: str,
    new_review_id: int | None = None,
    new_comment_id: int | None = None,
) -> None:
    """Fold earlier published tool reviews/comments for the same profile on this PR to keep timeline clean."""
    acting_login = ""
    try:
        acting_login = github.get_authenticated_login().lower()
    except GitHubApiError:
        pass

    user_tag = f"user={re.sub(r'[^A-Za-z0-9_.-]', '', profile_name)} "

    # Fold earlier tool-created PR reviews (keeps inline threads intact).
    try:
        for rev in github.list_pr_reviews(repo, pr_number):
            rev_id = rev.get("id")
            if rev_id == new_review_id or rev.get("state") == "PENDING":
                continue
            rev_user = str((rev.get("user") or {}).get("login") or "").lower()
            if acting_login and rev_user != acting_login:
                continue
            old_body = str(rev.get("body") or "")
            if has_tool_marker(old_body) and user_tag in old_body and "已被[" not in old_body:
                head_m = re.search(r"head=([0-9a-fA-F]{6,12})", old_body)
                sha_note = f"（提交 `{head_m.group(1)}`）" if head_m else ""
                folded = f"> 此前的 AI 辅助意见{sha_note}已被[最新检视结果]({new_url})取代，原行间讨论保留在对应代码行。"
                try:
                    github.update_pr_review(repo, pr_number, int(rev_id), folded)
                except GitHubApiError as err:
                    LOG.debug("Could not fold earlier review %s: %s", rev_id, err)
    except GitHubApiError:
        pass

    # Fold earlier tool-created PR issue comments.
    try:
        for comment in github.get_issue_comments(repo, pr_number):
            cid = comment.get("id")
            if cid == new_comment_id:
                continue
            c_user = str((comment.get("user") or {}).get("login") or "").lower()
            if acting_login and c_user != acting_login:
                continue
            old_body = str(comment.get("body") or "")
            if has_tool_marker(old_body) and user_tag in old_body and "已被[" not in old_body:
                head_m = re.search(r"head=([0-9a-fA-F]{6,12})", old_body)
                sha_note = f"（提交 `{head_m.group(1)}`）" if head_m else ""
                folded = f"> 此前的 AI 辅助意见{sha_note}已被[最新检视结果]({new_url})取代，原文见评论编辑历史。"
                try:
                    github.update_issue_comment(repo, int(cid), folded)
                except GitHubApiError as err:
                    LOG.debug("Could not fold earlier comment %s: %s", cid, err)
    except GitHubApiError:
        pass


def _publish_pending_review(
    *,
    github: GitHubClient,
    event: MentionEvent,
    pr_context: PRContext,
    profile: UserProfile,
    review_body: str,
    fallback_body: str,
    anchored_comments: list[dict[str, Any]],
    unanchored_count: int,
    local_draft_path: str,
    draft_json_path: str,
) -> PublishResult:
    can_create, reason = _cleanup_tool_pending_reviews(
        github=github,
        repo=event.repo,
        pr_number=event.pr_number,
        replace_existing_tool_draft=profile.replace_existing_tool_draft,
    )
    if not can_create:
        return PublishResult(
            status="draft_saved_locally",
            publish_mode="draft",
            html_url=pr_context.html_url,
            local_draft_path=local_draft_path,
            draft_json_path=draft_json_path,
            detail=f"{reason} Saved AI draft locally.",
        )

    try:
        posted = github.create_pr_review(
            event.repo,
            event.pr_number,
            commit_id=pr_context.head_sha,
            body=review_body,
            event=None,  # Omit `event` -> PENDING draft review
            comments=anchored_comments or None,
        )
        return PublishResult(
            status="drafted",
            publish_mode="draft",
            html_url=str(posted.get("html_url") or pr_context.html_url),
            local_draft_path=local_draft_path,
            draft_json_path=draft_json_path,
            review_id=int(posted["id"]) if "id" in posted else None,
            inline_posted=len(anchored_comments),
            inline_unanchored=unanchored_count,
            detail="Created GitHub Pending Review (draft); open PR to edit and submit.",
        )
    except GitHubApiError as err:
        if err.status == 422 and anchored_comments:
            LOG.warning("Pending review with inline comments rejected (422); retrying summary-only: %s", err)
            try:
                posted = github.create_pr_review(
                    event.repo,
                    event.pr_number,
                    commit_id=pr_context.head_sha,
                    body=fallback_body,
                    event=None,
                    comments=None,
                )
                return PublishResult(
                    status="drafted",
                    publish_mode="draft",
                    html_url=str(posted.get("html_url") or pr_context.html_url),
                    local_draft_path=local_draft_path,
                    draft_json_path=draft_json_path,
                    review_id=int(posted["id"]) if "id" in posted else None,
                    inline_posted=0,
                    inline_unanchored=len(anchored_comments) + unanchored_count,
                    detail="Created summary-only GitHub Pending Review (inline anchors rejected by 422).",
                )
            except GitHubApiError as err2:
                err = err2
        return PublishResult(
            status="draft_saved_locally",
            publish_mode="draft",
            html_url=pr_context.html_url,
            local_draft_path=local_draft_path,
            draft_json_path=draft_json_path,
            detail=f"GitHub Pending Review failed ({err}); draft preserved locally.",
        )


def _publish_auto(
    *,
    github: GitHubClient,
    event: MentionEvent,
    pr_context: PRContext,
    profile: UserProfile,
    decision: ReviewDecision,
    review_body: str,
    fallback_body: str,
    anchored_comments: list[dict[str, Any]],
    unanchored_count: int,
) -> PublishResult:
    # Direct conversational reply when Agent chose `comment_reply` and produced no inline findings.
    if decision.response_mode == "comment_reply" and not anchored_comments:
        if event.event_type == "pull_request_review_comment" and event.in_reply_to_id:
            try:
                posted = github.reply_to_review_comment(
                    event.repo,
                    event.pr_number,
                    event.in_reply_to_id,
                    review_body,
                )
                return PublishResult(
                    status="published",
                    publish_mode="auto",
                    html_url=str(posted.get("html_url") or pr_context.html_url),
                    detail="Posted reply in PR review comment thread.",
                )
            except GitHubApiError as err:
                LOG.warning("Thread reply failed (%s); falling back to issue comment.", err)
        posted = github.create_issue_comment(event.repo, event.pr_number, review_body)
        return PublishResult(
            status="published",
            publish_mode="auto",
            html_url=str(posted.get("html_url") or pr_context.html_url),
            detail="Posted PR comment reply.",
        )

    # Clear any stale tool-created PENDING review so GitHub won't reject POST /reviews with 422.
    can_create_review, pending_reason = _cleanup_tool_pending_reviews(
        github=github,
        repo=event.repo,
        pr_number=event.pr_number,
        replace_existing_tool_draft=profile.replace_existing_tool_draft,
    )

    # Formal PR Review with event="COMMENT" (NEVER APPROVE!)
    if can_create_review:
        try:
            posted = github.create_pr_review(
                event.repo,
                event.pr_number,
                commit_id=pr_context.head_sha,
                body=review_body,
                event="COMMENT",
                comments=anchored_comments or None,
            )
            new_url = str(posted.get("html_url") or pr_context.html_url)
            new_rev_id = int(posted["id"]) if "id" in posted else None
            _collapse_earlier_tool_posts(
                github=github,
                repo=event.repo,
                pr_number=event.pr_number,
                profile_name=profile.name,
                new_url=new_url,
                new_review_id=new_rev_id,
            )
            return PublishResult(
                status="published",
                publish_mode="auto",
                html_url=new_url,
                review_id=new_rev_id,
                inline_posted=len(anchored_comments),
                inline_unanchored=unanchored_count,
                detail="Published PR review (COMMENT).",
            )
        except GitHubApiError as err:
            pending_reason = str(err)
            LOG.warning("PR review publish failed (%s); falling back to PR issue comment.", err)
    else:
        LOG.info("Manual PENDING review preserved on %s#%s; posting summary as issue comment.", event.repo, event.pr_number)

    posted = github.create_issue_comment(event.repo, event.pr_number, fallback_body)
    new_url = str(posted.get("html_url") or pr_context.html_url)
    new_cid = int(posted["id"]) if "id" in posted else None
    _collapse_earlier_tool_posts(
        github=github,
        repo=event.repo,
        pr_number=event.pr_number,
        profile_name=profile.name,
        new_url=new_url,
        new_comment_id=new_cid,
    )
    return PublishResult(
        status="published",
        publish_mode="auto",
        html_url=new_url,
        inline_posted=0,
        inline_unanchored=len(anchored_comments) + unanchored_count,
        detail=f"Published fallback issue comment ({pending_reason}).",
    )


def _notify(
    profile: UserProfile,
    event: MentionEvent,
    pr_context: PRContext,
    result: PublishResult,
) -> None:
    title = f"PR Review ({profile.name}): {event.repo}#{event.pr_number}"
    subtitle = f"@{event.author} 提到了你 | {result.status}"
    if result.status == "drafted":
        msg = f"已生成 GitHub Pending Review 草稿（{result.inline_posted} 条行间意见），打开 PR 确认提交：{result.html_url}"
    elif result.status == "draft_saved_locally":
        msg = f"草稿已保存到本地：{result.local_draft_path}（{result.detail}）"
    elif result.status == "published":
        msg = f"已自动发表意见：{result.html_url}"
    elif result.status == "dry_run":
        msg = f"预览已保存到本地：{result.local_draft_path}"
    else:
        msg = result.detail

    if profile.notify_desktop:
        send_desktop_notification(title, msg, subtitle=subtitle)
    if profile.notify_webhook_url_env:
        send_webhook_notification(
            profile.notify_webhook_url_env,
            title=title,
            message=msg,
            metadata={
                "repo": event.repo,
                "pr_number": event.pr_number,
                "pr_title": pr_context.title,
                "pr_url": pr_context.html_url,
                "target_user": profile.name,
                "requester": event.author,
                "status": result.status,
                "html_url": result.html_url,
                "local_draft_path": result.local_draft_path,
            },
        )


def load_draft_payload(run_row: dict[str, Any]) -> dict[str, Any]:
    """Load structured draft JSON sidecar (falling back to markdown file if older run)."""
    json_path_str = str(run_row.get("draft_json_path") or "")
    if json_path_str:
        jp = Path(json_path_str)
        if jp.exists():
            try:
                data = json.loads(jp.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception as exc:
                LOG.warning("Failed reading draft JSON %s: %s", jp, exc)

    md_path_str = str(run_row.get("local_draft_path") or "")
    md_text = ""
    if md_path_str:
        mp = Path(md_path_str)
        if mp.exists():
            md_text = mp.read_text(encoding="utf-8", errors="replace")
    return {
        "repo": run_row.get("repo", ""),
        "pr_number": run_row.get("pr_number", 0),
        "pr_title": "",
        "pr_url": run_row.get("html_url", ""),
        "head_sha": run_row.get("head_sha", ""),
        "requester": run_row.get("requester", ""),
        "target_user": run_row.get("target_user", ""),
        "agent_name": run_row.get("agent_name", ""),
        "response_mode": run_row.get("response_mode", "pr_review"),
        "summary_markdown": md_text or str(run_row.get("summary_preview") or ""),
        "review_body": md_text or str(run_row.get("summary_preview") or ""),
        "inline_comments": [],
        "unanchored_comments": [],
    }


def submit_saved_draft(
    *,
    github: GitHubClient,
    run_row: dict[str, Any],
    edited_body: str | None = None,
) -> tuple[str, str]:
    """Submit a pending GitHub review or publish a local/dry-run draft as COMMENT.

    Returns (html_url, detail). Always sanitizes text and enforces COMMENT-only (never APPROVE).
    """
    repo = str(run_row["repo"])
    pr_number = int(run_row["pr_number"])
    status = str(run_row["status"])
    review_id = run_row.get("review_id")
    draft = load_draft_payload(run_row)

    raw_body = edited_body if edited_body is not None else str(draft.get("review_body") or "")
    clean_body, blocked = sanitize_output_text(raw_body)
    if blocked:
        LOG.warning("Blocked dangerous commands while submitting draft #%s: %s", run_row.get("id"), blocked)

    if status == "drafted" and review_id:
        posted = github.submit_pending_review(
            repo,
            pr_number,
            int(review_id),
            body=clean_body if edited_body is not None else None,
            event="COMMENT",
        )
        return str(posted.get("html_url") or draft.get("pr_url") or ""), "Submitted GitHub Pending Review as COMMENT."

    # For `dry_run` or `draft_saved_locally`, publish a new COMMENT review (or fallback issue comment).
    head_sha = str(draft.get("head_sha") or run_row.get("head_sha") or "")
    inline_comments = draft.get("inline_comments") or []
    sanitized_inline: list[dict[str, Any]] = []
    for item in inline_comments:
        if not isinstance(item, dict):
            continue
        c_body, _ = sanitize_output_text(str(item.get("body") or ""))
        copy_item = {k: v for k, v in item.items() if k in {"path", "line", "side", "start_line", "start_side"}}
        copy_item["body"] = c_body
        sanitized_inline.append(copy_item)

    if head_sha:
        try:
            posted = github.create_pr_review(
                repo,
                pr_number,
                commit_id=head_sha,
                body=clean_body,
                event="COMMENT",
                comments=sanitized_inline or None,
            )
            return str(posted.get("html_url") or draft.get("pr_url") or ""), "Published draft as PR Review (COMMENT)."
        except GitHubApiError as err:
            LOG.warning("Publishing local draft as PR review failed (%s); falling back to issue comment.", err)

    posted = github.create_issue_comment(repo, pr_number, clean_body)
    return str(posted.get("html_url") or draft.get("pr_url") or ""), "Published draft as PR issue comment."


def discard_saved_draft(*, github: GitHubClient, run_row: dict[str, Any]) -> str:
    """Discard a pending GitHub review (if present) without touching manual human drafts."""
    repo = str(run_row["repo"])
    pr_number = int(run_row["pr_number"])
    status = str(run_row["status"])
    review_id = run_row.get("review_id")
    if status == "drafted" and review_id:
        try:
            github.delete_pending_review(repo, pr_number, int(review_id))
            return f"Deleted GitHub Pending Review #{review_id} and marked discarded."
        except GitHubApiError as err:
            if err.status in {404, 422}:
                return f"Pending review #{review_id} already submitted/deleted on GitHub; marked discarded locally."
            raise
    return "Marked local draft as discarded."
