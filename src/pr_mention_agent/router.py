"""Multi-user @mention extraction and routing."""

from __future__ import annotations

import logging
import re

from .config import AppConfig, UserProfile
from .models import MentionEvent
from .security import has_tool_marker, is_bot_actor

LOG = logging.getLogger(__name__)

# GitHub usernames: 1-39 chars, alphanumeric or single hyphen (not leading/trailing).
# Use ASCII negative lookahead instead of Unicode `\b` so `@alice帮忙看看` matches without a space.
MENTION_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)(?![A-Za-z0-9_-])"
)


def strip_non_mention_regions(text: str) -> str:
    """Remove fenced code blocks, inline code spans, and markdown quote lines (`> ...`)."""
    kept_lines: list[str] = []
    fence: str | None = None
    for line in (text or "").splitlines():
        if fence is not None:
            if re.fullmatch(rf"[ \t]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*", line):
                fence = None
            continue
        opening = re.match(r"[ \t]*(`{3,}|~{3,})", line)
        if opening:
            fence = opening.group(1)
            continue
        if line.lstrip().startswith(">"):
            continue
        # Remove inline code spans on this line.
        cleaned = re.sub(r"`[^`\n]*`", " ", line)
        kept_lines.append(cleaned)
    return "\n".join(kept_lines)


def extract_mentions(text: str) -> list[str]:
    """Return unique @handles mentioned in active prose (preserving first-seen order)."""
    cleaned = strip_non_mention_regions(text)
    seen: set[str] = set()
    handles: list[str] = []
    for match in MENTION_RE.finditer(cleaned):
        handle = match.group(1)
        key = handle.lower()
        if key not in seen:
            seen.add(key)
            handles.append(handle)
    return handles


def matches_keywords(text: str, keywords: list[str]) -> bool:
    if not keywords:
        return True
    active_lower = strip_non_mention_regions(text).lower()
    return any(kw.lower() in active_lower for kw in keywords)


class MentionRouter:
    """Route a MentionEvent to all matching configured UserProfiles."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._handle_to_profiles: dict[str, list[UserProfile]] = {}
        for profile in config.users.values():
            for handle in profile.mentions:
                self._handle_to_profiles.setdefault(handle.lower(), []).append(profile)

    def route(self, event: MentionEvent) -> list[UserProfile]:
        """Return matching UserProfiles for `event`, respecting anti-loop and keyword rules."""
        if has_tool_marker(event.body):
            return []
        if is_bot_actor(event.author, event.author_type):
            return []

        mentions = extract_mentions(event.body)
        if not mentions:
            return []

        matched: list[UserProfile] = []
        seen_users: set[str] = set()
        author_lower = event.author.lower()

        for handle in mentions:
            for profile in self._handle_to_profiles.get(handle.lower(), []):
                if profile.name in seen_users:
                    continue
                if not profile.matches_repo(event.repo):
                    continue
                own_handles = {m.lower() for m in profile.mentions} | {profile.name.lower()}
                if not profile.allow_self_mention and author_lower in own_handles:
                    LOG.info(
                        "Ignored self-mention on %s#%s by @%s (profile=%s has allow_self_mention=false)",
                        event.repo,
                        event.pr_number,
                        event.author,
                        profile.name,
                    )
                    continue
                if not matches_keywords(event.body, profile.trigger_keywords):
                    LOG.info(
                        "Ignored mention on %s#%s for %s: trigger_keywords %s not matched",
                        event.repo,
                        event.pr_number,
                        profile.name,
                        profile.trigger_keywords,
                    )
                    continue
                seen_users.add(profile.name)
                matched.append(profile)
        return matched
