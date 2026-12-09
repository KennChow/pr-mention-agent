"""GitHub Webhook HTTP server for team / multi-user real-time deployments."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from typing import Any, Callable

from ..config import SourceConfig
from ..models import MentionEvent

LOG = logging.getLogger(__name__)


def verify_github_signature(secret: str, payload: bytes, signature_header: str) -> bool:
    """Verify GitHub's `X-Hub-Signature-256: sha256=<hex>` header."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header.strip())


def parse_webhook_event(
    event_name: str,
    payload: dict[str, Any],
    *,
    watch_pr_body: bool = False,
) -> MentionEvent | None:
    """Convert a raw GitHub webhook payload into a MentionEvent, or None if irrelevant."""
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    if not repo:
        return None
    action = str(payload.get("action") or "")

    if event_name == "issue_comment" and action == "created":
        issue = payload.get("issue") or {}
        if "pull_request" not in issue:
            return None
        comment = payload.get("comment") or {}
        user = comment.get("user") or {}
        return MentionEvent(
            repo=repo,
            pr_number=int(issue["number"]),
            event_type="issue_comment",
            source_id=str(comment["id"]),
            author=str(user.get("login") or ""),
            author_type=str(user.get("type") or ""),
            author_association=str(comment.get("author_association") or "NONE"),
            body=str(comment.get("body") or ""),
            html_url=str(comment.get("html_url") or ""),
            created_at=str(comment.get("created_at") or ""),
            updated_at=str(comment.get("updated_at") or comment.get("created_at") or ""),
        )

    if event_name == "pull_request_review_comment" and action == "created":
        pr = payload.get("pull_request") or {}
        comment = payload.get("comment") or {}
        user = comment.get("user") or {}
        line_val = comment.get("line") or comment.get("original_line")
        return MentionEvent(
            repo=repo,
            pr_number=int(pr["number"]),
            event_type="pull_request_review_comment",
            source_id=str(comment["id"]),
            author=str(user.get("login") or ""),
            author_type=str(user.get("type") or ""),
            author_association=str(comment.get("author_association") or "NONE"),
            body=str(comment.get("body") or ""),
            html_url=str(comment.get("html_url") or ""),
            created_at=str(comment.get("created_at") or ""),
            updated_at=str(comment.get("updated_at") or comment.get("created_at") or ""),
            comment_path=comment.get("path"),
            comment_line=int(line_val) if isinstance(line_val, int) else None,
            diff_hunk=comment.get("diff_hunk"),
            in_reply_to_id=comment.get("in_reply_to_id") or int(comment["id"]),
        )

    if event_name == "pull_request_review" and action == "submitted":
        pr = payload.get("pull_request") or {}
        review = payload.get("review") or {}
        body = str(review.get("body") or "").strip()
        if not body:
            return None
        user = review.get("user") or {}
        return MentionEvent(
            repo=repo,
            pr_number=int(pr["number"]),
            event_type="pull_request_review",
            source_id=str(review["id"]),
            author=str(user.get("login") or ""),
            author_type=str(user.get("type") or ""),
            author_association=str(review.get("author_association") or "NONE"),
            body=body,
            html_url=str(review.get("html_url") or ""),
            created_at=str(review.get("submitted_at") or ""),
            updated_at=str(review.get("submitted_at") or ""),
        )

    if event_name == "pull_request" and watch_pr_body and action in {"opened", "ready_for_review"}:
        pr = payload.get("pull_request") or {}
        user = pr.get("user") or {}
        return MentionEvent(
            repo=repo,
            pr_number=int(pr["number"]),
            event_type="pull_request_body",
            source_id=str(pr["id"]),
            author=str(user.get("login") or ""),
            author_type=str(user.get("type") or ""),
            author_association=str(pr.get("author_association") or "NONE"),
            body=str(pr.get("body") or ""),
            html_url=str(pr.get("html_url") or ""),
            created_at=str(pr.get("created_at") or ""),
            updated_at=str(pr.get("updated_at") or pr.get("created_at") or ""),
        )

    return None


def create_webhook_server(
    source_cfg: SourceConfig,
    on_event: Callable[[MentionEvent], None],
    *,
    max_workers: int = 2,
) -> tuple[ThreadingHTTPServer, ThreadPoolExecutor]:
    """Build a threaded GitHub webhook HTTP server that dispatches MentionEvents asynchronously."""
    secret = os.environ.get(source_cfg.webhook_secret_env, "").strip() if source_cfg.webhook_secret_env else ""
    if not secret:
        LOG.warning(
            "Webhook secret env '%s' is empty! Set it in production to verify X-Hub-Signature-256.",
            source_cfg.webhook_secret_env,
        )
    executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="pma-webhook")
    allowed_repos = {r.lower() for r in source_cfg.repos}
    webhook_path = source_cfg.webhook_path.rstrip("/") or "/webhook/github"

    class WebhookHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            LOG.info("webhook %s - " + format, self.address_string(), *args)

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/") == "/healthz":
                self._send_json(200, {"status": "ok"})
            else:
                self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") != webhook_path:
                self._send_json(404, {"error": "unknown webhook path"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "invalid Content-Length"})
                return
            if length <= 0 or length > 5 * 1024 * 1024:
                self._send_json(413, {"error": "payload size out of bounds"})
                return
            raw_body = self.rfile.read(length)
            if secret:
                sig = self.headers.get("X-Hub-Signature-256", "")
                if not verify_github_signature(secret, raw_body, sig):
                    self._send_json(401, {"error": "invalid webhook signature"})
                    return
            event_name = self.headers.get("X-GitHub-Event", "").strip()
            if event_name == "ping":
                self._send_json(200, {"status": "pong"})
                return
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except Exception:
                self._send_json(400, {"error": "invalid JSON payload"})
                return

            event = parse_webhook_event(
                event_name,
                payload,
                watch_pr_body=source_cfg.watch_pr_body,
            )
            if event is None:
                self._send_json(200, {"status": "ignored", "event": event_name})
                return
            if allowed_repos and event.repo.lower() not in allowed_repos:
                self._send_json(200, {"status": "ignored_repo", "repo": event.repo})
                return

            executor.submit(on_event, event)
            self._send_json(
                202,
                {
                    "status": "accepted",
                    "repo": event.repo,
                    "pr_number": event.pr_number,
                    "event_type": event.event_type,
                    "source_id": event.source_id,
                },
            )

    server = ThreadingHTTPServer((source_cfg.webhook_host, source_cfg.webhook_port), WebhookHandler)
    return server, executor
