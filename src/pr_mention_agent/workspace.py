"""Isolated read-only git mirror and ephemeral worktree manager."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import threading
from typing import Iterator
import uuid


class WorkspaceError(RuntimeError):
    """Raised when preparing a read-only PR worktree fails."""


class WorkspaceManager:
    """Manages bare mirrors and short-lived detached worktrees without touching user checkouts."""

    def __init__(
        self,
        state_dir: Path,
        *,
        local_repo_map: dict[str, str] | None = None,
    ) -> None:
        self.mirrors_dir = state_dir / "mirrors"
        self.worktrees_dir = state_dir / "worktrees"
        self.mirrors_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.local_repo_map = {k.lower(): v for k, v in (local_repo_map or {}).items()}
        self._locks_guard = threading.Lock()
        self._repo_locks: dict[str, threading.Lock] = {}

    def _repo_lock(self, repo: str) -> threading.Lock:
        key = repo.lower()
        with self._locks_guard:
            lock = self._repo_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._repo_locks[key] = lock
            return lock

    def _mirror_path(self, repo: str) -> Path:
        safe = repo.replace("/", "__")
        return self.mirrors_dir / f"{safe}.git"

    @contextmanager
    def _git_env(self, token: str | None) -> Iterator[dict[str, str]]:
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        askpass_path: Path | None = None
        try:
            if token:
                fd, tmp = tempfile.mkstemp(prefix="pma-askpass-", suffix=".sh")
                askpass_path = Path(tmp)
                os.write(
                    fd,
                    b'#!/bin/sh\ncase "$1" in\n  *Username*) printf "%s\\n" "x-access-token" ;;\n  *) printf "%s\\n" "$PMA_GIT_TOKEN" ;;\nesac\n',
                )
                os.close(fd)
                os.chmod(askpass_path, stat.S_IRUSR | stat.S_IXUSR)
                env["GIT_ASKPASS"] = str(askpass_path)
                env["PMA_GIT_TOKEN"] = token
            yield env
        finally:
            if askpass_path and askpass_path.exists():
                try:
                    askpass_path.unlink()
                except OSError:
                    pass

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str],
        timeout: int = 180,
    ) -> str:
        cmd = [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "protocol.ext.allow=never",
            "-c",
            "submodule.recurse=false",
            *args,
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            raise WorkspaceError(
                f"git {' '.join(args)} failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        return proc.stdout

    def _ensure_mirror(self, repo: str, *, env: dict[str, str]) -> Path:
        mirror = self._mirror_path(repo)
        remote_url = f"https://github.com/{repo}.git"
        if not mirror.exists():
            clone_args = ["clone", "--bare", "--filter=blob:none"]
            local_ref = self.local_repo_map.get(repo.lower())
            if local_ref and Path(local_ref).exists():
                clone_args.extend(["--reference-if-able", local_ref])
            clone_args.extend([remote_url, str(mirror)])
            self._run_git(clone_args, env=env)
        return mirror

    @contextmanager
    def checkout_pr_readonly(
        self,
        repo: str,
        *,
        pr_number: int,
        head_sha: str,
        base_ref: str,
        token: str | None = None,
    ) -> Iterator[Path]:
        """Prepare a detached ephemeral worktree at PR `head_sha` and always clean it up."""
        worktree_dir = self.worktrees_dir / f"{repo.replace('/', '__')}-pr{pr_number}-{uuid.uuid4().hex[:8]}"
        mirror: Path | None = None

        with self._git_env(token) as env:
            with self._repo_lock(repo):
                mirror = self._ensure_mirror(repo, env=env)
                # Fetch both the PR head ref and the base branch so `git diff` works locally.
                refspecs = [
                    f"+refs/pull/{int(pr_number)}/head:refs/pma/pr-{int(pr_number)}",
                    f"+refs/heads/{base_ref}:refs/pma/base-{base_ref}",
                ]
                self._run_git(["--git-dir", str(mirror), "fetch", "--no-tags", "origin", *refspecs], env=env)
                # Verify requested commit exists (fallback to fetched PR ref if head_sha matches).
                target_commit = head_sha
                try:
                    self._run_git(
                        ["--git-dir", str(mirror), "cat-file", "-e", f"{target_commit}^{{commit}}"],
                        env=env,
                        timeout=30,
                    )
                except WorkspaceError:
                    target_commit = f"refs/pma/pr-{int(pr_number)}"
                self._run_git(
                    [
                        "--git-dir",
                        str(mirror),
                        "worktree",
                        "add",
                        "--detach",
                        "--force",
                        str(worktree_dir),
                        target_commit,
                    ],
                    env=env,
                )

            try:
                yield worktree_dir
            finally:
                with self._repo_lock(repo):
                    if mirror and mirror.exists():
                        try:
                            self._run_git(
                                ["--git-dir", str(mirror), "worktree", "remove", "--force", str(worktree_dir)],
                                env=env,
                                timeout=60,
                            )
                        except WorkspaceError:
                            shutil.rmtree(worktree_dir, ignore_errors=True)
                            try:
                                self._run_git(["--git-dir", str(mirror), "worktree", "prune"], env=env, timeout=30)
                            except WorkspaceError:
                                pass
                    else:
                        shutil.rmtree(worktree_dir, ignore_errors=True)
