"""Main orchestration engine connecting event routing, context building, runners, and publishing."""

from __future__ import annotations

from contextlib import nullcontext
import logging
from pathlib import Path
import threading
from typing import Callable

from .config import AppConfig, UserProfile
from .github_client import GitHubApiError, GitHubClient, resolve_github_token
from .models import (
    MentionEvent,
    PRCommentSnippet,
    PRContext,
    PRFilePatch,
    PublishMode,
    PublishResult,
)
from .prompt_builder import REVIEW_OUTPUT_SCHEMA, build_review_prompt
from .publisher import publish_decision
from .router import MentionRouter
from .runners import BaseRunner, RunInput, RunnerError, create_runner
from .security import is_authorized_requester
from .store import StateStore
from .workspace import WorkspaceError, WorkspaceManager

LOG = logging.getLogger(__name__)


class ReviewEngine:
    """Processes MentionEvents end-to-end across multiple users and multiple Agent runners."""

    def __init__(
        self,
        config: AppConfig,
        *,
        store: StateStore,
        default_github: GitHubClient,
        workspace_manager: WorkspaceManager | None = None,
        runner_factory: Callable[[str], BaseRunner] | None = None,
        github_for_profile: Callable[[UserProfile], GitHubClient] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.default_github = default_github
        self.router = MentionRouter(config)
        self.workspace_manager = workspace_manager or WorkspaceManager(
            config.general.state_dir,
            local_repo_map=config.general.local_repo_map,
        )
        self._runner_factory = runner_factory
        self._github_for_profile_override = github_for_profile
        self._profile_clients_lock = threading.Lock()
        self._profile_clients: dict[str, GitHubClient] = {}
        self._pr_locks_guard = threading.Lock()
        self._pr_locks: dict[tuple[str, int, str], threading.Lock] = {}

    def _pr_lock(self, repo: str, pr_number: int, target_user: str) -> threading.Lock:
        key = (repo.lower(), int(pr_number), target_user.lower())
        with self._pr_locks_guard:
            lock = self._pr_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._pr_locks[key] = lock
            return lock

    def _get_github_for_profile(self, profile: UserProfile) -> GitHubClient:
        if self._github_for_profile_override is not None:
            return self._github_for_profile_override(profile)
        if not profile.github_token_env:
            return self.default_github
        with self._profile_clients_lock:
            client = self._profile_clients.get(profile.github_token_env)
            if client is None:
                token = resolve_github_token(profile.github_token_env)
                client = GitHubClient(token, api_base=self.config.source.github_api_base)
                self._profile_clients[profile.github_token_env] = client
            return client

    def _get_runner(self, agent_name: str) -> BaseRunner:
        if self._runner_factory is not None:
            return self._runner_factory(agent_name)
        return create_runner(self.config.agents[agent_name])

    def handle_event(
        self,
        event: MentionEvent,
        *,
        publish_mode_override: PublishMode | None = None,
        force: bool = False,
    ) -> list[tuple[UserProfile, PublishResult]]:
        """Route a MentionEvent and execute all matching UserProfiles."""
        profiles = self.router.route(event)
        if not profiles:
            return []

        results: list[tuple[UserProfile, PublishResult]] = []
        for profile in profiles:
            res = self.process_for_profile(
                event,
                profile,
                publish_mode_override=publish_mode_override,
                force=force,
            )
            if res is not None:
                results.append((profile, res))
        return results

    def process_for_profile(
        self,
        event: MentionEvent,
        profile: UserProfile,
        *,
        publish_mode_override: PublishMode | None = None,
        force: bool = False,
    ) -> PublishResult | None:
        """Process a single (MentionEvent, UserProfile) pair with deduplication and guardrails."""
        dedupe_key = event.dedupe_key(profile.name)
        effective_publish_mode: PublishMode = publish_mode_override or profile.publish_mode

        if force:
            self.store.delete_claim(dedupe_key)

        claimed = self.store.try_claim(
            dedupe_key=dedupe_key,
            repo=event.repo,
            pr_number=event.pr_number,
            event_type=event.event_type,
            source_id=event.source_id,
            target_user=profile.name,
            requester=event.author,
            agent_name=profile.agent,
            publish_mode=effective_publish_mode,
        )
        if not claimed:
            LOG.debug("Already processed %s; skipping.", dedupe_key)
            return None

        with self._pr_lock(event.repo, event.pr_number, profile.name):
            return self._process_claimed(
                event,
                profile,
                dedupe_key=dedupe_key,
                effective_publish_mode=effective_publish_mode,
                publish_mode_override=publish_mode_override,
            )

    def _process_claimed(
        self,
        event: MentionEvent,
        profile: UserProfile,
        *,
        dedupe_key: str,
        effective_publish_mode: PublishMode,
        publish_mode_override: PublishMode | None,
    ) -> PublishResult:
        LOG.info(
            "Handling mention %s#%s (%s by @%s -> profile=%s, agent=%s, mode=%s)",
            event.repo,
            event.pr_number,
            event.event_type,
            event.author,
            profile.name,
            profile.agent,
            effective_publish_mode,
        )

        read_gh = self.default_github
        try:
            pr_data = read_gh.get_pr(event.repo, event.pr_number)
        except GitHubApiError as err:
            self.store.update_run(dedupe_key, status="failed", detail=f"Failed fetching PR: {err}")
            LOG.error("Failed fetching PR %s#%s: %s", event.repo, event.pr_number, err)
            return PublishResult(status="failed", publish_mode=effective_publish_mode, detail=str(err))

        pr_state = str(pr_data.get("state") or "")
        pr_draft = bool(pr_data.get("draft", False))
        pr_author = str((pr_data.get("user") or {}).get("login") or "")
        head_sha = str((pr_data.get("head") or {}).get("sha") or "")

        if pr_state != "open":
            msg = f"PR is {pr_state}, not open"
            self.store.update_run(dedupe_key, status="skipped", head_sha=head_sha, detail=msg)
            return PublishResult(status="skipped", publish_mode=effective_publish_mode, detail=msg)

        if pr_draft and not profile.review_draft_prs:
            msg = "PR is draft and review_draft_prs=false"
            self.store.update_run(dedupe_key, status="skipped", head_sha=head_sha, detail=msg)
            return PublishResult(status="skipped", publish_mode=effective_publish_mode, detail=msg)

        # Authorize requester
        authorized, auth_reason = is_authorized_requester(
            event,
            pr_author=pr_author,
            profile=profile,
            collaborator_permission_fn=read_gh.get_collaborator_permission,
        )
        if not authorized:
            LOG.warning("Rejected mention on %s#%s: %s", event.repo, event.pr_number, auth_reason)
            self.store.update_run(dedupe_key, status="rejected", head_sha=head_sha, detail=auth_reason)
            return PublishResult(status="skipped", publish_mode=effective_publish_mode, detail=auth_reason)

        try:
            pr_context = self._collect_pr_context(read_gh, event.repo, pr_data)
        except Exception as err:
            self.store.update_run(dedupe_key, status="failed", head_sha=head_sha, detail=f"Context error: {err}")
            LOG.error("Failed collecting PR context for %s#%s: %s", event.repo, event.pr_number, err)
            return PublishResult(status="failed", publish_mode=effective_publish_mode, detail=str(err))

        ws_mode = self.config.effective_workspace_mode(profile)
        ws_cm = nullcontext(None)
        if ws_mode == "worktree":
            ws_cm = self._open_worktree_or_fallback(
                event.repo,
                pr_number=event.pr_number,
                head_sha=pr_context.head_sha,
                base_ref=pr_context.base_ref,
                token=read_gh.token,
            )

        try:
            with ws_cm as ws_dir:
                pr_context.workspace_dir = str(ws_dir) if ws_dir else None
                prompt, uncovered = build_review_prompt(
                    event=event,
                    pr_context=pr_context,
                    profile=profile,
                    max_diff_bytes=self.config.general.max_diff_bytes,
                )
                runner = self._get_runner(profile.agent)
                decision = runner.run(
                    RunInput(
                        prompt=prompt,
                        schema=REVIEW_OUTPUT_SCHEMA,
                        workspace_dir=Path(ws_dir) if ws_dir else None,
                        repo=event.repo,
                        pr_number=event.pr_number,
                        target_user=profile.name,
                    )
                )

                # Revalidate PR is still open AND head commit did not advance during review.
                latest_pr = read_gh.get_pr(event.repo, event.pr_number)
                if latest_pr.get("state") != "open":
                    msg = f"PR closed during review ({latest_pr.get('state')}); output not published"
                    self.store.update_run(dedupe_key, status="skipped", head_sha=head_sha, detail=msg)
                    return PublishResult(status="skipped", publish_mode=effective_publish_mode, detail=msg)
                latest_head = str((latest_pr.get("head") or {}).get("sha") or "")
                if latest_head and latest_head != pr_context.head_sha:
                    msg = (
                        f"PR head changed during review ({pr_context.head_sha[:12]} -> {latest_head[:12]}); "
                        "stale output not published"
                    )
                    LOG.info("Skipping stale review for %s#%s: %s", event.repo, event.pr_number, msg)
                    self.store.update_run(dedupe_key, status="skipped", head_sha=pr_context.head_sha, detail=msg)
                    return PublishResult(status="skipped", publish_mode=effective_publish_mode, detail=msg)

                publish_gh = self._get_github_for_profile(profile)
                pub_result = publish_decision(
                    github=publish_gh,
                    state_dir=self.config.general.state_dir,
                    event=event,
                    pr_context=pr_context,
                    profile=profile,
                    decision=decision,
                    uncovered_files=uncovered,
                    publish_mode_override=publish_mode_override,
                )
                preview = " ".join(decision.summary.splitlines())[:200]
                self.store.update_run(
                    dedupe_key,
                    status=pub_result.status,
                    head_sha=pr_context.head_sha,
                    response_mode=decision.response_mode,
                    html_url=pub_result.html_url,
                    local_draft_path=pub_result.local_draft_path,
                    draft_json_path=pub_result.draft_json_path,
                    review_id=pub_result.review_id,
                    summary_preview=preview,
                    detail=pub_result.detail,
                )
                LOG.info(
                    "Finished %s#%s for %s: status=%s mode=%s inline=%d url=%s draft=%s",
                    event.repo,
                    event.pr_number,
                    profile.name,
                    pub_result.status,
                    decision.response_mode,
                    pub_result.inline_posted,
                    pub_result.html_url,
                    pub_result.local_draft_path,
                )
                return pub_result
        except (RunnerError, GitHubApiError, Exception) as err:
            LOG.exception("Review failed for %s#%s (%s): %s", event.repo, event.pr_number, profile.name, err)
            self.store.update_run(dedupe_key, status="failed", head_sha=head_sha, detail=str(err)[:1000])
            return PublishResult(status="failed", publish_mode=effective_publish_mode, detail=str(err))

    def _open_worktree_or_fallback(
        self,
        repo: str,
        *,
        pr_number: int,
        head_sha: str,
        base_ref: str,
        token: str,
    ):
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            try:
                with self.workspace_manager.checkout_pr_readonly(
                    repo,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    base_ref=base_ref,
                    token=token,
                ) as path:
                    yield path
            except WorkspaceError as err:
                LOG.warning(
                    "Worktree checkout failed for %s#%s (%s); falling back to diff-only mode.",
                    repo,
                    pr_number,
                    err,
                )
                yield None

        return _cm()

    def _collect_pr_context(self, gh: GitHubClient, repo: str, pr_data: dict) -> PRContext:
        pr_number = int(pr_data["number"])
        changed_files = int(pr_data.get("changed_files") or 0)
        if changed_files > self.config.general.max_files:
            raise ValueError(
                f"PR has {changed_files} changed files (limit {self.config.general.max_files}); skipping automated review."
            )

        raw_files = gh.get_pr_files(repo, pr_number)
        files = [
            PRFilePatch(
                filename=str(f.get("filename") or ""),
                status=str(f.get("status") or "modified"),
                additions=int(f.get("additions") or 0),
                deletions=int(f.get("deletions") or 0),
                patch=str(f.get("patch") or ""),
                previous_filename=f.get("previous_filename"),
                sha=f.get("sha"),
            )
            for f in raw_files
        ]

        # Collect recent discussion comments for context (best-effort).
        snippets: list[PRCommentSnippet] = []
        try:
            for c in gh.get_issue_comments(repo, pr_number)[-10:]:
                snippets.append(
                    PRCommentSnippet(
                        author=str((c.get("user") or {}).get("login") or ""),
                        created_at=str(c.get("created_at") or ""),
                        body=str(c.get("body") or ""),
                        html_url=str(c.get("html_url") or ""),
                    )
                )
            for c in gh.get_pr_review_comments(repo, pr_number)[-10:]:
                line_val = c.get("line") or c.get("original_line")
                snippets.append(
                    PRCommentSnippet(
                        author=str((c.get("user") or {}).get("login") or ""),
                        created_at=str(c.get("created_at") or ""),
                        body=str(c.get("body") or ""),
                        html_url=str(c.get("html_url") or ""),
                        path=c.get("path"),
                        line=int(line_val) if isinstance(line_val, int) else None,
                    )
                )
        except GitHubApiError as err:
            LOG.debug("Could not fetch recent PR comments for %s#%s: %s", repo, pr_number, err)
        snippets.sort(key=lambda s: s.created_at)

        # Always read trusted repository rule files from the BASE commit, NEVER from the PR head.
        base_sha = str((pr_data.get("base") or {}).get("sha") or "")
        base_ref = str((pr_data.get("base") or {}).get("ref") or "main")
        repo_rules: dict[str, str] = {}
        for rule_path in self.config.general.rule_files:
            try:
                content = gh.get_file_content(repo, rule_path, ref=base_sha or base_ref)
            except GitHubApiError:
                content = None
            if content:
                repo_rules[rule_path] = content

        head = pr_data.get("head") or {}
        user = pr_data.get("user") or {}
        return PRContext(
            repo=repo,
            pr_number=pr_number,
            title=str(pr_data.get("title") or ""),
            body=str(pr_data.get("body") or ""),
            state=str(pr_data.get("state") or "open"),
            draft=bool(pr_data.get("draft", False)),
            author=str(user.get("login") or ""),
            author_type=str(user.get("type") or "User"),
            base_ref=base_ref,
            base_sha=base_sha,
            head_ref=str(head.get("ref") or ""),
            head_sha=str(head.get("sha") or ""),
            head_repo=(head.get("repo") or {}).get("full_name"),
            html_url=str(pr_data.get("html_url") or ""),
            changed_files=changed_files,
            files=files,
            recent_comments=snippets,
            repo_rules=repo_rules,
        )

    def review_pr_manual(
        self,
        repo: str,
        pr_number: int,
        *,
        user_name: str | None = None,
        question: str = "",
        publish_mode_override: PublishMode | None = None,
    ) -> PublishResult:
        """Manually trigger a review of any PR from the CLI (great for testing or ad-hoc reviews)."""
        if user_name:
            if user_name not in self.config.users:
                raise ValueError(f"Unknown user profile '{user_name}'. Available: {list(self.config.users)}")
            profile = self.config.users[user_name]
        else:
            profile = next(iter(self.config.users.values()))

        pr_data = self.default_github.get_pr(repo, pr_number)
        pr_author = str((pr_data.get("user") or {}).get("login") or "manual")
        prompt_text = question.strip() or f"@{profile.mentions[0]} 请帮忙全面检视这个 PR。"
        synthetic_event = MentionEvent(
            repo=repo,
            pr_number=pr_number,
            event_type="issue_comment",
            source_id=f"manual-{pr_data.get('head', {}).get('sha', '')[:12]}",
            author=pr_author,
            author_type="User",
            author_association="OWNER",
            body=prompt_text,
            html_url=str(pr_data.get("html_url") or f"https://github.com/{repo}/pull/{pr_number}"),
            created_at="",
            updated_at="",
        )
        res = self.process_for_profile(
            synthetic_event,
            profile,
            publish_mode_override=publish_mode_override,
            force=True,
        )
        assert res is not None
        return res
