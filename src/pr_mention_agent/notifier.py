"""Desktop (macOS / Linux) and optional webhook notifications."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from typing import Any
from urllib.error import URLError
from urllib.request import Request, urlopen

LOG = logging.getLogger(__name__)


def send_desktop_notification(title: str, message: str, *, subtitle: str = "") -> bool:
    """Best-effort desktop notification on macOS or Linux without shell injection."""
    clean_title = " ".join(title.splitlines()).strip()[:120]
    clean_msg = " ".join(message.splitlines()).strip()[:240]
    clean_sub = " ".join(subtitle.splitlines()).strip()[:120]

    try:
        if sys.platform == "darwin" and shutil.which("osascript"):
            script = (
                "on run argv\n"
                "  display notification (item 2 of argv) with title (item 1 of argv) subtitle (item 3 of argv)\n"
                "end run"
            )
            proc = subprocess.run(
                ["osascript", "-e", script, "--", clean_title, clean_msg, clean_sub],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            return proc.returncode == 0
        if shutil.which("notify-send"):
            body = f"{clean_sub}\n{clean_msg}".strip() if clean_sub else clean_msg
            proc = subprocess.run(
                ["notify-send", clean_title, body],
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            return proc.returncode == 0
    except Exception as exc:
        LOG.debug("Desktop notification failed: %s", exc)
    return False


def send_webhook_notification(env_var: str, *, title: str, message: str, metadata: dict[str, Any]) -> bool:
    """Send a best-effort JSON webhook (compatible with Slack / Feishu / custom receivers)."""
    if not env_var:
        return False
    url = os.environ.get(env_var, "").strip()
    if not url:
        return False
    text = f"[{title}] {message}"
    payload = {
        "text": text,
        "msg_type": "text",
        "content": {"text": text},
        "pr_mention_agent": metadata,
    }
    req = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "pr-mention-agent/0.1.0"},
        method="POST",
    )
    try:
        with urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except (URLError, OSError) as exc:
        LOG.warning("Webhook notification to %s failed: %s", env_var, exc)
        return False
