"""Generate macOS launchd and Linux systemd user service definitions."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
from xml.sax.saxutils import escape

LAUNCHD_LABEL = "com.pr-mention-agent.watch"


def _effective_path_env() -> str:
    """Build a stable PATH for background daemons (macOS launchd strips ~/.local/bin & Homebrew)."""
    parts: list[str] = []
    home = str(Path.home())
    candidates = [
        f"{home}/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ]
    current = os.environ.get("PATH", "").split(os.pathsep)
    for item in [*candidates, *current]:
        if not item or item in parts:
            continue
        # Exclude ephemeral session/temp directories from persisted daemon units.
        if item.startswith(("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")):
            continue
        parts.append(item)
    return os.pathsep.join(parts)


def _resolve_program_args(config_path: Path) -> list[str]:
    exe = shutil.which("pr-mention-agent")
    if exe:
        return [exe, "watch", "-c", str(config_path)]
    return [sys.executable, "-m", "pr_mention_agent", "watch", "-c", str(config_path)]


def render_launchd_plist(*, config_path: Path, state_dir: Path) -> str:
    log_dir = state_dir / "logs"
    stdout_log = log_dir / "watch.stdout.log"
    stderr_log = log_dir / "watch.stderr.log"
    args = _resolve_program_args(config_path)
    args_xml = "\n".join(f"        <string>{escape(a)}</string>" for a in args)
    path_env = _effective_path_env()
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}
    </array>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>{escape(path_env)}</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>StandardOutPath</key>
    <string>{escape(str(stdout_log))}</string>
    <key>StandardErrorPath</key>
    <string>{escape(str(stderr_log))}</string>
</dict>
</plist>
"""


def render_systemd_unit(*, config_path: Path, state_dir: Path) -> str:
    args = _resolve_program_args(config_path)
    exec_start = " ".join(f'"{a}"' if " " in a else a for a in args)
    path_env = _effective_path_env()
    return f"""[Unit]
Description=pr-mention-agent GitHub PR @mention watcher
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={exec_start}
Restart=on-failure
RestartSec=10
Environment="PATH={path_env}"
Environment="PYTHONUNBUFFERED=1"
StandardOutput=append:{state_dir / 'logs' / 'watch.stdout.log'}
StandardError=append:{state_dir / 'logs' / 'watch.stderr.log'}

[Install]
WantedBy=default.target
"""


def default_daemon_target() -> str:
    return "launchd" if sys.platform == "darwin" else "systemd"


def daemon_unit_path(target: str) -> Path:
    if target == "launchd":
        return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
    return Path.home() / ".config" / "systemd" / "user" / "pr-mention-agent.service"
