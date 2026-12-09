"""GitHub REST API client supporting `gh auth token` and explicit token env vars."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


class GitHubApiError(RuntimeError):
    """Raised when a GitHub REST API request fails."""

    def __init__(self, status: int, message: str, body: str = "") -> None:
        super().__init__(f"GitHub API HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.body = body


def resolve_github_token(token_env: str = "") -> str:
    """Resolve a GitHub token from a named env var, `gh auth token`, or GITHUB_TOKEN/GH_TOKEN."""
    if token_env:
        val = os.environ.get(token_env, "").strip()
        if not val:
            raise RuntimeError(f"Environment variable '{token_env}' is not set or empty")
        return val

    # Prefer `gh auth token` in personal setups so existing keyring login works out of the box.
    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except FileNotFoundError:
        pass

    for fallback_env in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(fallback_env, "").strip()
        if val:
            return val

    raise RuntimeError(
        "No GitHub token found. Run `gh auth login` or set GITHUB_TOKEN / configure github_token_env."
    )


class GitHubClient:
    """Lightweight GitHub REST API client using Python stdlib urllib."""

    def __init__(
        self,
        token: str,
        *,
        api_base: str = "https://api.github.com",
        timeout: int = 30,
    ) -> None:
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._login_cache: str | None = None

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
        payload: dict[str, Any] | None = None,
        etag: str | None = None,
    ) -> tuple[int, Any, dict[str, str]]:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            url = path_or_url
        else:
            url = f"{self.api_base}/{path_or_url.lstrip('/')}"
        if params:
            filtered = {k: v for k, v in params.items() if v is not None}
            if filtered:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}{urlencode(filtered)}"

        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "pr-mention-agent/0.1.0",
        }
        if etag:
            headers["If-None-Match"] = etag

        data: bytes | None = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        method_upper = method.upper()
        req = Request(url, data=data, headers=headers, method=method_upper)
        max_attempts = 3 if method_upper == "GET" else 1
        for attempt in range(max_attempts):
            try:
                with urlopen(req, timeout=self.timeout) as resp:
                    status = resp.status
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    raw = resp.read()
                    parsed = json.loads(raw.decode("utf-8")) if raw else None
                    return status, parsed, resp_headers
            except HTTPError as err:
                resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
                if err.code == 304:
                    return 304, None, resp_headers
                if attempt + 1 < max_attempts and err.code in {502, 503, 504}:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                raw_body = ""
                try:
                    raw_body = err.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                msg = raw_body
                try:
                    parsed_err = json.loads(raw_body)
                    if isinstance(parsed_err, dict) and parsed_err.get("message"):
                        msg = str(parsed_err["message"])
                        if parsed_err.get("errors"):
                            msg += f" ({parsed_err['errors']})"
                except Exception:
                    pass
                raise GitHubApiError(err.code, msg or str(err), raw_body) from err
            except (URLError, TimeoutError, ConnectionResetError) as err:
                if attempt + 1 < max_attempts:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                reason = getattr(err, "reason", err)
                raise GitHubApiError(0, f"Network error: {reason}") from err
        raise GitHubApiError(0, "Request failed after retries")

    def get_json(
        self,
        path_or_url: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> Any:
        _, data, _ = self.request("GET", path_or_url, params=params)
        return data

    def get_pages(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_url: str | None = path
        next_params = dict(params or {})
        next_params.setdefault("per_page", 100)
        pages = 0
        while next_url and pages < max_pages:
            _, data, headers = self.request("GET", next_url, params=next_params if pages == 0 else None)
            if isinstance(data, list):
                results.extend(data)
            elif data is not None:
                results.append(data)
            link = headers.get("link", "")
            match = LINK_NEXT_RE.search(link)
            next_url = match.group(1) if match else None
            pages += 1
        return results

    # --- Identity & Repository reads ---

    def get_authenticated_login(self) -> str:
        if self._login_cache is None:
            data = self.get_json("user")
            self._login_cache = str(data.get("login", ""))
        return self._login_cache

    def get_pr(self, repo: str, pr_number: int) -> dict[str, Any]:
        return self.get_json(f"repos/{repo}/pulls/{int(pr_number)}")

    def get_pr_files(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self.get_pages(f"repos/{repo}/pulls/{int(pr_number)}/files")

    def get_issue(self, repo: str, number: int) -> dict[str, Any]:
        return self.get_json(f"repos/{repo}/issues/{int(number)}")

    def get_issue_comments(self, repo: str, number: int) -> list[dict[str, Any]]:
        return self.get_pages(f"repos/{repo}/issues/{int(number)}/comments", max_pages=5)

    def get_pr_review_comments(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self.get_pages(f"repos/{repo}/pulls/{int(pr_number)}/comments", max_pages=5)

    def list_pr_reviews(self, repo: str, pr_number: int) -> list[dict[str, Any]]:
        return self.get_pages(f"repos/{repo}/pulls/{int(pr_number)}/reviews", max_pages=5)

    def list_repo_issue_comments(
        self,
        repo: str,
        *,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.get_pages(
            f"repos/{repo}/issues/comments",
            params={"since": since, "sort": "updated", "direction": "asc"},
            max_pages=5,
        )

    def list_repo_review_comments(
        self,
        repo: str,
        *,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.get_pages(
            f"repos/{repo}/pulls/comments",
            params={"since": since, "sort": "updated", "direction": "asc"},
            max_pages=5,
        )

    def list_open_prs(self, repo: str, *, per_page: int = 30) -> list[dict[str, Any]]:
        return self.get_json(
            f"repos/{repo}/pulls",
            params={"state": "open", "sort": "created", "direction": "desc", "per_page": per_page},
        )

    def list_notifications(
        self,
        *,
        since: str | None = None,
        all_notifications: bool = True,
        etag: str | None = None,
    ) -> tuple[int, list[dict[str, Any]], dict[str, str]]:
        status, data, headers = self.request(
            "GET",
            "notifications",
            params={
                "all": "true" if all_notifications else "false",
                "participating": "true",
                "since": since,
                "per_page": 50,
            },
            etag=etag,
        )
        if status == 304 or data is None:
            return status, [], headers
        return status, data if isinstance(data, list) else [], headers

    def get_file_content(self, repo: str, path: str, *, ref: str) -> str | None:
        encoded_path = "/".join(quote(part, safe="") for part in path.lstrip("/").split("/"))
        try:
            data = self.get_json(f"repos/{repo}/contents/{encoded_path}", params={"ref": ref})
        except GitHubApiError as err:
            if err.status == 404:
                return None
            raise
        if not isinstance(data, dict) or data.get("type") != "file":
            return None
        content = data.get("content")
        encoding = data.get("encoding")
        if isinstance(content, str) and encoding == "base64":
            return base64.b64decode(content).decode("utf-8", errors="replace")
        return None

    def get_collaborator_permission(self, repo: str, username: str) -> str | None:
        try:
            data = self.get_json(f"repos/{repo}/collaborators/{quote(username, safe='')}/permission")
        except GitHubApiError as err:
            if err.status in {403, 404}:
                return None
            raise
        if not isinstance(data, dict):
            return None
        return str(data.get("role_name") or data.get("permission") or "") or None

    # --- Write operations ---

    def create_pr_review(
        self,
        repo: str,
        pr_number: int,
        *,
        commit_id: str,
        body: str,
        event: str | None = None,
        comments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Create a PR review. Omitting `event` creates a PENDING draft review on GitHub."""
        payload: dict[str, Any] = {
            "commit_id": commit_id,
            "body": body,
        }
        if event is not None:
            payload["event"] = event
        if comments:
            payload["comments"] = comments
        _, data, _ = self.request("POST", f"repos/{repo}/pulls/{int(pr_number)}/reviews", payload=payload)
        return data

    def delete_pending_review(self, repo: str, pr_number: int, review_id: int) -> None:
        self.request("DELETE", f"repos/{repo}/pulls/{int(pr_number)}/reviews/{int(review_id)}")

    def submit_pending_review(
        self,
        repo: str,
        pr_number: int,
        review_id: int,
        *,
        body: str | None = None,
        event: str = "COMMENT",
    ) -> dict[str, Any]:
        """Submit an existing PENDING review. Enforces COMMENT-only (never APPROVE)."""
        if event != "COMMENT":
            raise ValueError("pr-mention-agent only permits submitting reviews with event='COMMENT'")
        payload: dict[str, Any] = {"event": "COMMENT"}
        if body is not None:
            payload["body"] = body
        _, data, _ = self.request(
            "POST",
            f"repos/{repo}/pulls/{int(pr_number)}/reviews/{int(review_id)}/events",
            payload=payload,
        )
        return data

    def create_issue_comment(self, repo: str, pr_number: int, body: str) -> dict[str, Any]:
        _, data, _ = self.request(
            "POST",
            f"repos/{repo}/issues/{int(pr_number)}/comments",
            payload={"body": body},
        )
        return data

    def update_issue_comment(self, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        _, data, _ = self.request(
            "PATCH",
            f"repos/{repo}/issues/comments/{int(comment_id)}",
            payload={"body": body},
        )
        return data

    def update_pr_review(self, repo: str, pr_number: int, review_id: int, body: str) -> dict[str, Any]:
        _, data, _ = self.request(
            "PUT",
            f"repos/{repo}/pulls/{int(pr_number)}/reviews/{int(review_id)}",
            payload={"body": body},
        )
        return data

    def reply_to_review_comment(
        self,
        repo: str,
        pr_number: int,
        comment_id: int,
        body: str,
    ) -> dict[str, Any]:
        _, data, _ = self.request(
            "POST",
            f"repos/{repo}/pulls/{int(pr_number)}/comments/{int(comment_id)}/replies",
            payload={"body": body},
        )
        return data
