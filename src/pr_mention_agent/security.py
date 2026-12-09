"""Security guardrails: authorization, anti-loop markers, command & mention sanitization."""

from __future__ import annotations

import re
from typing import Callable

from .config import UserProfile
from .models import MentionEvent

MARKER_PREFIX = "<!-- pr-mention-agent:v1"

# Standalone repository bot/governance slash commands that an AI review must NEVER emit.
DANGEROUS_LINE_COMMAND_RE = re.compile(
    r"^([ \t]*)(/(?:approve|lgtm|merge|close|reopen|retest|hold|cancel|gemini-review|claude-review|codex-review)|compile)\b",
    re.IGNORECASE,
)


def make_marker(*, user: str, event_key: str, head_sha: str) -> str:
    safe_user = re.sub(r"[^A-Za-z0-9_.-]", "", user)
    safe_key = re.sub(r"[^A-Za-z0-9_.:/#-]", "", event_key)
    safe_sha = re.sub(r"[^0-9a-fA-F]", "", head_sha)[:12]
    return f"{MARKER_PREFIX} user={safe_user} key={safe_key} head={safe_sha} -->"


def has_tool_marker(text: str | None) -> bool:
    return bool(text and MARKER_PREFIX in text)


def is_bot_actor(login: str, user_type: str) -> bool:
    if not login:
        return True
    if user_type and user_type != "User":
        return True
    lower = login.lower()
    return lower.endswith("[bot]") or lower.endswith("-bot") and user_type != "User"


def defang_mentions(text: str) -> str:
    """Prevent accidental or prompt-injected @mentions outside code spans and fenced code blocks."""
    out_lines: list[str] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        if fence is not None:
            if re.fullmatch(rf"[ \t]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", line.rstrip("\r\n")):
                fence = None
            out_lines.append(line)
            continue
        opening = re.match(r"[ \t]*(`{3,}|~{3,})", line)
        if opening:
            fence = opening.group(1)
            out_lines.append(line)
            continue
        parts = re.split(r"(`[^`\n]*`)", line)
        rebuilt = "".join(
            part if idx % 2 == 1 else re.sub(r"(?<![A-Za-z0-9_])@(?=[A-Za-z0-9_-])", "@&#8203;", part)
            for idx, part in enumerate(parts)
        )
        out_lines.append(rebuilt)
    return "".join(out_lines)


def sanitize_output_text(text: str) -> tuple[str, list[str]]:
    """Defang @mentions and neutralize forbidden governance commands like `/approve`."""
    blocked: list[str] = []
    sanitized_lines: list[str] = []
    fence: str | None = None

    for line in text.splitlines(keepends=True):
        if fence is not None:
            if re.fullmatch(rf"[ \t]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", line.rstrip("\r\n")):
                fence = None
                sanitized_lines.append(line)
                continue
            # Even inside fenced code blocks, break naive substring/line bot triggers like `/approve`.
            code_match = DANGEROUS_LINE_COMMAND_RE.match(line)
            if code_match and code_match.group(2).startswith("/"):
                cmd = code_match.group(2)
                blocked.append(cmd)
                line = DANGEROUS_LINE_COMMAND_RE.sub(
                    lambda m: f"{m.group(1)}/\u200b{m.group(2)[1:]}",
                    line,
                    count=1,
                )
            sanitized_lines.append(line)
            continue
        opening = re.match(r"[ \t]*(`{3,}|~{3,})", line)
        if opening:
            fence = opening.group(1)
            sanitized_lines.append(line)
            continue

        match = DANGEROUS_LINE_COMMAND_RE.match(line)
        if match:
            cmd = match.group(2)
            blocked.append(cmd)
            safe_cmd = f"/\u200b{cmd[1:]}" if cmd.startswith("/") else f"{cmd[0]}\u200b{cmd[1:]}"
            line = DANGEROUS_LINE_COMMAND_RE.sub(rf"\1[blocked-command:`{safe_cmd}`]", line, count=1)
        sanitized_lines.append(line)

    result = defang_mentions("".join(sanitized_lines))
    return result, blocked


def is_authorized_requester(
    event: MentionEvent,
    *,
    pr_author: str,
    profile: UserProfile,
    collaborator_permission_fn: Callable[[str, str], str | None] | None = None,
) -> tuple[bool, str]:
    """Check whether the commenting user is allowed to trigger this reviewer profile."""
    if is_bot_actor(event.author, event.author_type):
        return False, f"bot or non-User actor '{event.author}' ({event.author_type})"

    author_lower = event.author.lower()
    if profile.allowed_requesters:
        if any(u.lstrip("@").lower() == author_lower for u in profile.allowed_requesters):
            return True, "explicitly listed in allowed_requesters"

    if profile.allow_pr_author and pr_author and author_lower == pr_author.lower():
        return True, "PR author"

    if event.author_association.upper() in set(profile.allowed_author_associations):
        return True, f"author_association={event.author_association}"

    if collaborator_permission_fn is not None:
        perm = collaborator_permission_fn(event.repo, event.author)
        if perm in {"triage", "write", "maintain", "admin"}:
            return True, f"collaborator_permission={perm}"

    return False, (
        f"unauthorized requester '{event.author}' "
        f"(association={event.author_association}, pr_author={pr_author})"
    )
