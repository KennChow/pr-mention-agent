"""Local / team Web Portal HTTP server (pure Python stdlib)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse
import uuid

from .. import __version__
from ..config import (
    AppConfig,
    ConfigError,
    config_to_dict,
    default_config_path,
    load_config,
    parse_config_dict,
    save_config,
)
from ..daemon import (
    LAUNCHD_LABEL,
    daemon_unit_path,
    default_daemon_target,
    render_launchd_plist,
    render_systemd_unit,
)
from ..engine import ReviewEngine
from ..github_client import GitHubApiError, GitHubClient, resolve_github_token
from ..models import PublishMode
from ..publisher import discard_saved_draft, load_draft_payload, submit_saved_draft
from ..runners import create_runner
from ..sources.poller import GitHubPoller
from ..store import StateStore
from .log_buffer import PortalLogBuffer

LOG = logging.getLogger("pr_mention_agent.portal")
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_ALLOWLIST = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/static/app.css": ("app.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

DRAFT_ID_RE = re.compile(r"^/api/drafts/(\d+)(?:/(submit|discard))?$")
HISTORY_RERUN_RE = re.compile(r"^/api/history/(\d+)/rerun$")
REPO_PRS_RE = re.compile(r"^/api/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/prs$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PortalController:
    """Thread-safe controller coordinating config hot-reload, watcher loop, async jobs, and drafts."""

    def __init__(
        self,
        config: AppConfig,
        *,
        log_buffer: PortalLogBuffer,
        github_client: GitHubClient | None = None,
        start_watcher: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self.log_buffer = log_buffer
        self.config = config
        self._injected_github = github_client

        self.store: StateStore
        self.github: GitHubClient | None = None
        self.github_login: str = ""
        self.github_error: str = ""
        self.engine: ReviewEngine | None = None
        self.poller: GitHubPoller | None = None
        self._rebuild_runtime()

        # Background async job runner (manual reviews, reruns, poll-now)
        self._job_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pma-portal-job")
        self._jobs: dict[str, dict[str, Any]] = {}

        # Toggleable background polling thread
        self._watcher_stop = threading.Event()
        self._watcher_thread: threading.Thread | None = None
        self.watcher_running: bool = False
        self.last_poll_at: str = ""
        self.last_poll_events: int = 0
        self.last_poll_matched: int = 0
        self.last_poll_error: str = ""

        if start_watcher:
            self.start_watcher()

    def _rebuild_runtime(self) -> None:
        with self._lock:
            self.store = StateStore(self.config.general.state_dir / "state.db")
            self.github_error = ""
            if self._injected_github is not None:
                self.github = self._injected_github
            else:
                try:
                    token = resolve_github_token(self.config.source.github_token_env)
                    self.github = GitHubClient(token, api_base=self.config.source.github_api_base)
                except Exception as exc:
                    self.github = None
                    self.github_login = ""
                    self.github_error = str(exc)
                    self.engine = None
                    self.poller = None
                    LOG.warning("GitHub client unavailable: %s", exc)
                    return

            try:
                self.github_login = self.github.get_authenticated_login()
            except Exception as exc:
                self.github_login = ""
                self.github_error = str(exc)
            self.engine = ReviewEngine(self.config, store=self.store, default_github=self.github)
            self.poller = GitHubPoller(self.config, self.github, self.store)

    def _require_runtime(self) -> tuple[GitHubClient, ReviewEngine, GitHubPoller]:
        with self._lock:
            if self.github is None or self.engine is None or self.poller is None:
                raise RuntimeError(self.github_error or "GitHub runtime not initialized; check `gh auth login`.")
            return self.github, self.engine, self.poller

    # --- Watcher lifecycle ---

    def start_watcher(self) -> dict[str, Any]:
        with self._lock:
            if self.watcher_running:
                return {"running": True, "detail": "Watcher already running"}
            self._watcher_stop.clear()
            self.watcher_running = True
            self._watcher_thread = threading.Thread(
                target=self._watcher_loop,
                name="pma-portal-watcher",
                daemon=True,
            )
            self._watcher_thread.start()
            LOG.info("Background watcher started (interval=%ds).", self.config.general.poll_interval_seconds)
            return {"running": True, "detail": "Watcher started"}

    def stop_watcher(self) -> dict[str, Any]:
        with self._lock:
            if not self.watcher_running:
                return {"running": False, "detail": "Watcher is already stopped"}
            self._watcher_stop.set()
            self.watcher_running = False
            LOG.info("Background watcher stopped.")
            return {"running": False, "detail": "Watcher stopped"}

    def _watcher_loop(self) -> None:
        while not self._watcher_stop.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                LOG.exception("Watcher poll error: %s", exc)
                self.last_poll_error = str(exc)
            interval = max(5, self.config.general.poll_interval_seconds)
            self._watcher_stop.wait(interval)

    def poll_once(
        self,
        *,
        since: str | None = None,
        publish_mode: PublishMode | None = None,
        async_dispatch: bool = False,
    ) -> dict[str, Any]:
        _, engine, poller = self._require_runtime()
        events = poller.poll_once(backfill_since=since)
        matched = 0
        queued_jobs: list[dict[str, Any]] = []

        for ev in events:
            profiles = engine.router.route(ev)
            if not profiles:
                continue
            for profile in profiles:
                if self.store.is_processed(ev.dedupe_key(profile.name)):
                    continue
                matched += 1
                if async_dispatch:
                    queued_jobs.append(
                        self._submit_mention_job(
                            engine=engine,
                            event=ev,
                            profile_name=profile.name,
                            publish_mode=publish_mode,
                        )
                    )
                else:
                    engine.process_for_profile(ev, profile, publish_mode_override=publish_mode)

        with self._lock:
            self.last_poll_at = _utc_now()
            self.last_poll_events = len(events)
            self.last_poll_matched = matched
            self.last_poll_error = ""
        LOG.info(
            "Poll complete: %d candidate event(s), %d matched mention(s)%s.",
            len(events),
            matched,
            " (dispatched async)" if async_dispatch and queued_jobs else "",
        )
        return {
            "polled_at": self.last_poll_at,
            "candidate_events": len(events),
            "matched_mentions": matched,
            "queued_jobs": queued_jobs,
        }

    def _submit_mention_job(
        self,
        *,
        engine: ReviewEngine,
        event: Any,
        profile_name: str,
        publish_mode: PublishMode | None = None,
    ) -> dict[str, Any]:
        profile = self.config.users[profile_name]
        job_id = uuid.uuid4().hex[:10]
        job: dict[str, Any] = {
            "id": job_id,
            "kind": "mention",
            "repo": event.repo,
            "pr_number": int(event.pr_number),
            "user": profile.name,
            "requester": event.author,
            "publish_mode": publish_mode or profile.publish_mode,
            "status": "running",
            "created_at": _utc_now(),
            "finished_at": "",
            "result": None,
            "error": "",
        }
        with self._lock:
            self._jobs[job_id] = job

        def _worker() -> None:
            try:
                res = engine.process_for_profile(event, profile, publish_mode_override=publish_mode)
                with self._lock:
                    job["finished_at"] = _utc_now()
                    if res is None:
                        job["status"] = "completed"
                        job["result"] = {"status": "skipped", "detail": "Already processed"}
                    else:
                        job["status"] = "completed" if res.status != "failed" else "failed"
                        job["result"] = {
                            "status": res.status,
                            "publish_mode": res.publish_mode,
                            "html_url": res.html_url,
                            "local_draft_path": res.local_draft_path,
                            "inline_posted": res.inline_posted,
                            "inline_unanchored": res.inline_unanchored,
                            "detail": res.detail,
                        }
                        if res.status == "failed":
                            job["error"] = res.detail
            except Exception as exc:
                LOG.exception("Async mention job %s failed: %s", job_id, exc)
                with self._lock:
                    job["status"] = "failed"
                    job["finished_at"] = _utc_now()
                    job["error"] = str(exc)

        self._job_pool.submit(_worker)
        return job

    def clear_finished_jobs(self) -> dict[str, Any]:
        with self._lock:
            before = len(self._jobs)
            self._jobs = {k: v for k, v in self._jobs.items() if v.get("status") == "running"}
            removed = before - len(self._jobs)
        return {"removed": removed, "remaining": len(self._jobs)}

    # --- Status & Diagnostics ---

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            counts = self.store.summary_counts()
            draft_count = sum(counts.get(k, 0) for k in ("drafted", "draft_saved_locally", "dry_run"))
            jobs = sorted(self._jobs.values(), key=lambda j: j["created_at"], reverse=True)[:15]
            return {
                "version": __version__,
                "config_path": str(self.config.config_path or default_config_path()),
                "state_dir": str(self.config.general.state_dir),
                "github_login": self.github_login,
                "github_error": self.github_error,
                "watcher": {
                    "running": self.watcher_running,
                    "mode": self.config.source.mode,
                    "interval_seconds": self.config.general.poll_interval_seconds,
                    "last_poll_at": self.last_poll_at,
                    "last_poll_events": self.last_poll_events,
                    "last_poll_matched": self.last_poll_matched,
                    "last_poll_error": self.last_poll_error,
                },
                "counts": {
                    "drafts_pending": draft_count,
                    "published": counts.get("published", 0),
                    "skipped": counts.get("skipped", 0),
                    "rejected": counts.get("rejected", 0),
                    "failed": counts.get("failed", 0),
                    "discarded": counts.get("discarded", 0),
                    "total": sum(counts.values()),
                },
                "repos": list(self.config.source.repos),
                "users_count": len(self.config.users),
                "agents_count": len(self.config.agents),
                "jobs": jobs,
            }

    def get_agents_status(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            result: dict[str, dict[str, Any]] = {}
            for name, acfg in self.config.agents.items():
                runner = create_runner(acfg)
                avail, info = runner.check_available()
                used_by = [u for u, p in self.config.users.items() if p.agent == name]
                result[name] = {
                    "name": name,
                    "type": acfg.type,
                    "model": acfg.model,
                    "available": avail,
                    "info": info,
                    "used_by": used_by,
                }
            return result

    def run_doctor(self) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        with self._lock:
            cfg = self.config
            gh = self.github
        checks.append({"name": "Config", "ok": True, "detail": str(cfg.config_path or default_config_path())})

        git_bin = shutil.which("git")
        checks.append({"name": "git", "ok": bool(git_bin), "detail": git_bin or "git not found in PATH"})

        try:
            cfg.general.state_dir.mkdir(parents=True, exist_ok=True)
            checks.append({"name": "state_dir", "ok": True, "detail": str(cfg.general.state_dir)})
        except OSError as exc:
            checks.append({"name": "state_dir", "ok": False, "detail": str(exc)})

        if gh is not None:
            try:
                login = gh.get_authenticated_login()
                checks.append({"name": "GitHub Auth", "ok": True, "detail": f"@{login}"})
            except Exception as exc:
                checks.append({"name": "GitHub Auth", "ok": False, "detail": str(exc)})
            for repo in cfg.source.repos:
                try:
                    info = gh.get_json(f"repos/{repo}")
                    checks.append(
                        {
                            "name": f"Repo {repo}",
                            "ok": True,
                            "detail": f"default_branch={info.get('default_branch', 'main')}",
                        }
                    )
                except Exception as exc:
                    checks.append({"name": f"Repo {repo}", "ok": False, "detail": str(exc)})
        else:
            checks.append({"name": "GitHub Auth", "ok": False, "detail": self.github_error or "Not authenticated"})

        for name, st in self.get_agents_status().items():
            checks.append(
                {
                    "name": f"Agent {name} ({st['type']})",
                    "ok": bool(st["available"]),
                    "detail": st["info"],
                    "warning": not st["available"] and not st["used_by"],
                }
            )
        all_ok = all(c["ok"] or c.get("warning") for c in checks)
        return {"ok": all_ok, "checks": checks}

    # --- Config Read/Write ---

    def get_config_payload(self) -> dict[str, Any]:
        with self._lock:
            return {
                "config_path": str(self.config.config_path or default_config_path()),
                "config": config_to_dict(self.config),
                "agents_status": self.get_agents_status(),
            }

    def update_config(self, raw_dict: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            target_path = self.config.config_path or default_config_path()
            new_cfg = parse_config_dict(raw_dict, config_path=target_path)
            saved_path = save_config(new_cfg, target_path)
            self.config = new_cfg
            self._rebuild_runtime()
            LOG.info("Configuration updated and reloaded from %s.", saved_path)
            return self.get_config_payload()

    # --- Open PRs & Manual Async Review ---

    def list_repo_open_prs(self, repo: str) -> list[dict[str, Any]]:
        gh, _, _ = self._require_runtime()
        prs = gh.list_open_prs(repo, per_page=25)
        return [
            {
                "number": int(p["number"]),
                "title": str(p.get("title") or ""),
                "author": str((p.get("user") or {}).get("login") or ""),
                "draft": bool(p.get("draft", False)),
                "html_url": str(p.get("html_url") or ""),
                "updated_at": str(p.get("updated_at") or ""),
            }
            for p in prs
        ]

    def submit_manual_review_job(
        self,
        *,
        repo: str,
        pr_number: int,
        user_name: str | None = None,
        question: str = "",
        publish_mode: PublishMode | None = None,
    ) -> dict[str, Any]:
        _, engine, _ = self._require_runtime()
        job_id = uuid.uuid4().hex[:10]
        job = {
            "id": job_id,
            "kind": "review_pr",
            "repo": repo,
            "pr_number": int(pr_number),
            "user": user_name or next(iter(self.config.users.keys())),
            "publish_mode": publish_mode or self.config.users[user_name or next(iter(self.config.users.keys()))].publish_mode,
            "status": "running",
            "created_at": _utc_now(),
            "finished_at": "",
            "result": None,
            "error": "",
        }
        with self._lock:
            self._jobs[job_id] = job

        def _worker() -> None:
            try:
                res = engine.review_pr_manual(
                    repo,
                    int(pr_number),
                    user_name=user_name,
                    question=question,
                    publish_mode_override=publish_mode,
                )
                with self._lock:
                    job["status"] = "completed" if res.status != "failed" else "failed"
                    job["finished_at"] = _utc_now()
                    job["result"] = {
                        "status": res.status,
                        "publish_mode": res.publish_mode,
                        "html_url": res.html_url,
                        "local_draft_path": res.local_draft_path,
                        "inline_posted": res.inline_posted,
                        "inline_unanchored": res.inline_unanchored,
                        "detail": res.detail,
                    }
                    if res.status == "failed":
                        job["error"] = res.detail
            except Exception as exc:
                LOG.exception("Portal manual review job %s failed: %s", job_id, exc)
                with self._lock:
                    job["status"] = "failed"
                    job["finished_at"] = _utc_now()
                    job["error"] = str(exc)

        self._job_pool.submit(_worker)
        return job

    # --- Drafts & History ---

    def list_drafts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.store.list_draft_runs(limit=50)
        items: list[dict[str, Any]] = []
        for row in rows:
            payload = load_draft_payload(row)
            items.append({**row, "draft": payload})
        return items

    def get_draft(self, run_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self.store.get_run(run_id)
        if not row:
            return None
        return {**row, "draft": load_draft_payload(row)}

    def submit_draft(self, run_id: int, *, edited_body: str | None = None) -> dict[str, Any]:
        with self._lock:
            row = self.store.get_run(run_id)
            if not row:
                raise KeyError(f"Draft run #{run_id} not found")
            if row["status"] not in {"drafted", "draft_saved_locally", "dry_run"}:
                raise ValueError(f"Run #{run_id} has status '{row['status']}', not a submittable draft")
            _, engine, _ = self._require_runtime()
            profile = self.config.users.get(row["target_user"])
            gh = engine._get_github_for_profile(profile) if profile else self.github
            assert gh is not None

        html_url, detail = submit_saved_draft(github=gh, run_row=row, edited_body=edited_body)
        self.store.update_run_by_id(run_id, status="published", html_url=html_url, detail=detail)
        LOG.info("Submitted draft #%d for %s#%s -> %s", run_id, row["repo"], row["pr_number"], html_url)
        return {"id": run_id, "status": "published", "html_url": html_url, "detail": detail}

    def discard_draft(self, run_id: int) -> dict[str, Any]:
        with self._lock:
            row = self.store.get_run(run_id)
            if not row:
                raise KeyError(f"Draft run #{run_id} not found")
            _, engine, _ = self._require_runtime()
            profile = self.config.users.get(row["target_user"])
            gh = engine._get_github_for_profile(profile) if profile else self.github
            assert gh is not None

        detail = discard_saved_draft(github=gh, run_row=row)
        self.store.update_run_by_id(run_id, status="discarded", detail=detail)
        LOG.info("Discarded draft #%d for %s#%s.", run_id, row["repo"], row["pr_number"])
        return {"id": run_id, "status": "discarded", "detail": detail}

    def list_history(
        self,
        *,
        limit: int = 50,
        repo: str | None = None,
        user: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.store.list_runs(limit=limit, repo=repo or None, target_user=user or None)
        if status:
            rows = [r for r in rows if r["status"] == status]
        return rows

    def rerun_history(self, run_id: int, *, publish_mode: PublishMode | None = None) -> dict[str, Any]:
        with self._lock:
            row = self.store.get_run(run_id)
        if not row:
            raise KeyError(f"Run #{run_id} not found")
        user_name = row["target_user"] if row["target_user"] in self.config.users else None
        return self.submit_manual_review_job(
            repo=row["repo"],
            pr_number=int(row["pr_number"]),
            user_name=user_name,
            publish_mode=publish_mode,
        )

    # --- Daemon helpers ---

    def get_daemon_info(self, target: str | None = None) -> dict[str, Any]:
        with self._lock:
            cfg_path = self.config.config_path or default_config_path()
            state_dir = self.config.general.state_dir
        chosen = target if target in {"launchd", "systemd"} else default_daemon_target()
        content = (
            render_launchd_plist(config_path=cfg_path, state_dir=state_dir)
            if chosen == "launchd"
            else render_systemd_unit(config_path=cfg_path, state_dir=state_dir)
        )
        unit_path = daemon_unit_path(chosen)
        commands = (
            [
                f"launchctl unload {unit_path} 2>/dev/null || true",
                f"launchctl load -w {unit_path}",
                f"launchctl list | grep {LAUNCHD_LABEL}",
            ]
            if chosen == "launchd"
            else [
                "systemctl --user daemon-reload",
                "systemctl --user enable --now pr-mention-agent.service",
                "systemctl --user status pr-mention-agent.service",
            ]
        )
        return {
            "target": chosen,
            "unit_path": str(unit_path),
            "installed": unit_path.exists(),
            "content": content,
            "commands": commands,
        }

    def install_daemon(self, target: str | None = None) -> dict[str, Any]:
        info = self.get_daemon_info(target)
        unit_path = Path(info["unit_path"])
        (self.config.general.state_dir / "logs").mkdir(parents=True, exist_ok=True)
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(info["content"], encoding="utf-8")
        info["installed"] = True
        LOG.info("Installed %s daemon definition at %s.", info["target"], unit_path)
        return info

    def shutdown(self) -> None:
        self.stop_watcher()
        self._job_pool.shutdown(wait=False)


def create_portal_server(
    controller: PortalController,
    *,
    host: str = "127.0.0.1",
    port: int = 8790,
    auth_token: str = "",
) -> ThreadingHTTPServer:
    """Create the Portal ThreadingHTTPServer with CSRF & optional Bearer auth protection."""
    token = auth_token or os.environ.get("PMA_PORTAL_TOKEN", "").strip()
    if host not in {"127.0.0.1", "localhost", "::1"} and not token:
        LOG.warning(
            "Portal binding to non-localhost '%s' without PMA_PORTAL_TOKEN! Set --auth-token or PMA_PORTAL_TOKEN.",
            host,
        )

    class PortalHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            LOG.debug("portal %s - " + format, self.address_string(), *args)

        def _send_bytes(self, status: int, data: bytes, content_type: str) -> None:
            try:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, status: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, raw, "application/json; charset=utf-8")

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError:
                raise ValueError("Invalid Content-Length") from None
            if length == 0:
                return {}
            if length < 0 or length > 2 * 1024 * 1024:
                raise ValueError("Request body too large")
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def _check_auth(self) -> bool:
            if not token:
                return True
            auth_hdr = self.headers.get("Authorization", "")
            cand = ""
            if auth_hdr.startswith("Bearer "):
                cand = auth_hdr[7:].strip()
            elif self.headers.get("X-PMA-Token"):
                cand = self.headers.get("X-PMA-Token", "").strip()
            if not cand or not hmac.compare_digest(cand, token):
                self._send_json(401, {"error": "Authentication required", "auth_required": True})
                return False
            return True

        def _check_csrf(self) -> bool:
            if self.headers.get("X-PMA-CSRF") == "1":
                return True
            origin = self.headers.get("Origin", "").strip()
            host_hdr = self.headers.get("Host", "").strip()
            if origin and host_hdr:
                parsed = urlparse(origin)
                if parsed.netloc == host_hdr:
                    return True
            self._send_json(403, {"error": "Missing CSRF header (X-PMA-CSRF: 1)"})
            return False

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            # Serve static frontend assets without API token (UI prompts for token if needed).
            if path in STATIC_ALLOWLIST:
                filename, mime = STATIC_ALLOWLIST[path]
                file_path = STATIC_DIR / filename
                if not file_path.exists():
                    self._send_json(404, {"error": f"Static asset missing: {filename}"})
                    return
                self._send_bytes(200, file_path.read_bytes(), mime)
                return

            if path == "/healthz":
                self._send_json(200, {"status": "ok", "version": __version__})
                return

            if not path.startswith("/api/"):
                self._send_json(404, {"error": "Not found"})
                return
            if not self._check_auth():
                return

            try:
                if path == "/api/status":
                    self._send_json(200, controller.get_status())
                    return
                if path == "/api/config":
                    self._send_json(200, controller.get_config_payload())
                    return
                if path == "/api/agents/status":
                    self._send_json(200, controller.get_agents_status())
                    return
                if path == "/api/doctor":
                    self._send_json(200, controller.run_doctor())
                    return
                if path == "/api/drafts":
                    self._send_json(200, {"drafts": controller.list_drafts()})
                    return
                m_draft = DRAFT_ID_RE.match(path)
                if m_draft and m_draft.group(2) is None:
                    item = controller.get_draft(int(m_draft.group(1)))
                    if item is None:
                        self._send_json(404, {"error": "Draft not found"})
                    else:
                        self._send_json(200, item)
                    return
                if path == "/api/history":
                    limit = min(200, max(1, int(qs.get("limit", ["50"])[0])))
                    repo = qs.get("repo", [""])[0]
                    user = qs.get("user", [""])[0]
                    status_f = qs.get("status", [""])[0]
                    self._send_json(
                        200,
                        {"runs": controller.list_history(limit=limit, repo=repo, user=user, status=status_f)},
                    )
                    return
                if path == "/api/logs":
                    after_seq = int(qs.get("after", ["0"])[0])
                    self._send_json(200, {"logs": controller.log_buffer.snapshot(after_seq=after_seq)})
                    return
                if path == "/api/daemon":
                    target = qs.get("target", [""])[0] or None
                    self._send_json(200, controller.get_daemon_info(target))
                    return
                m_prs = REPO_PRS_RE.match(path)
                if m_prs:
                    prs = controller.list_repo_open_prs(m_prs.group(1))
                    self._send_json(200, {"repo": m_prs.group(1), "prs": prs})
                    return
                self._send_json(404, {"error": f"Unknown endpoint: {path}"})
            except (ConfigError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
            except GitHubApiError as exc:
                self._send_json(502, {"error": str(exc)})
            except Exception as exc:
                LOG.exception("GET %s failed: %s", path, exc)
                self._send_json(500, {"error": str(exc)})

        def do_PUT(self) -> None:  # noqa: N802
            self._handle_mutation("PUT")

        def do_POST(self) -> None:  # noqa: N802
            self._handle_mutation("POST")

        def _handle_mutation(self, method: str) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            if not path.startswith("/api/"):
                self._send_json(404, {"error": "Not found"})
                return
            if not self._check_auth() or not self._check_csrf():
                return

            try:
                body = self._read_json_body()
                if method == "PUT" and path == "/api/config":
                    updated = controller.update_config(body)
                    self._send_json(200, updated)
                    return
                if method == "POST" and path == "/api/watcher/start":
                    self._send_json(200, controller.start_watcher())
                    return
                if method == "POST" and path == "/api/watcher/stop":
                    self._send_json(200, controller.stop_watcher())
                    return
                if method == "POST" and path == "/api/watcher/poll-now":
                    since = body.get("since") or None
                    pub = body.get("publish_mode") or None
                    self._send_json(200, controller.poll_once(since=since, publish_mode=pub, async_dispatch=True))
                    return
                if method == "POST" and path == "/api/jobs/clear":
                    self._send_json(200, controller.clear_finished_jobs())
                    return
                if method == "POST" and path == "/api/review-pr":
                    repo = str(body.get("repo") or "").strip()
                    pr_num = int(body.get("pr_number") or 0)
                    if not repo or pr_num <= 0:
                        raise ValueError("Valid 'repo' (owner/name) and positive 'pr_number' are required")
                    job = controller.submit_manual_review_job(
                        repo=repo,
                        pr_number=pr_num,
                        user_name=body.get("user") or None,
                        question=str(body.get("question") or ""),
                        publish_mode=body.get("publish_mode") or None,
                    )
                    self._send_json(202, job)
                    return
                m_draft = DRAFT_ID_RE.match(path)
                if method == "POST" and m_draft and m_draft.group(2) == "submit":
                    edited = body.get("body") if "body" in body else None
                    res = controller.submit_draft(int(m_draft.group(1)), edited_body=edited)
                    self._send_json(200, res)
                    return
                if method == "POST" and m_draft and m_draft.group(2) == "discard":
                    res = controller.discard_draft(int(m_draft.group(1)))
                    self._send_json(200, res)
                    return
                m_rerun = HISTORY_RERUN_RE.match(path)
                if method == "POST" and m_rerun:
                    pub = body.get("publish_mode") or None
                    job = controller.rerun_history(int(m_rerun.group(1)), publish_mode=pub)
                    self._send_json(202, job)
                    return
                if method == "POST" and path == "/api/daemon/install":
                    target = body.get("target") or None
                    self._send_json(200, controller.install_daemon(target))
                    return
                self._send_json(404, {"error": f"Unknown endpoint: {method} {path}"})
            except KeyError as exc:
                self._send_json(404, {"error": str(exc)})
            except (ConfigError, ValueError) as exc:
                self._send_json(400, {"error": str(exc)})
            except GitHubApiError as exc:
                self._send_json(502, {"error": str(exc)})
            except Exception as exc:
                LOG.exception("%s %s failed: %s", method, path, exc)
                self._send_json(500, {"error": str(exc)})

    return ThreadingHTTPServer((host, port), PortalHandler)
