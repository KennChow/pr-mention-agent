"""Command-line interface for pr-mention-agent."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
from typing import Sequence

from . import __version__
from .config import (
    AppConfig,
    ConfigError,
    default_config_path,
    load_config,
    render_personal_config_toml,
)
from .daemon import (
    LAUNCHD_LABEL,
    daemon_unit_path,
    default_daemon_target,
    render_launchd_plist,
    render_systemd_unit,
)
from .engine import ReviewEngine
from .github_client import GitHubApiError, GitHubClient, resolve_github_token
from .models import MentionEvent
from .portal.log_buffer import PortalLogBuffer
from .portal.server import PortalController, create_portal_server
from .runners import create_runner
from .sources.poller import GitHubPoller
from .sources.webhook import create_webhook_server
from .store import StateStore

LOG = logging.getLogger("pr_mention_agent")
GITHUB_REMOTE_RE = re.compile(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$")


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _detect_github_repo_from_cwd() -> tuple[str | None, str | None]:
    """Detect owner/repo and top-level git path from current working directory."""
    try:
        top = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if top.returncode != 0:
            return None, None
        repo_root = top.stdout.strip()
        for remote in ("upstream", "origin"):
            url_proc = subprocess.run(
                ["git", "remote", "get-url", remote],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if url_proc.returncode == 0:
                match = GITHUB_REMOTE_RE.search(url_proc.stdout.strip())
                if match:
                    return match.group(1), repo_root
    except FileNotFoundError:
        pass
    return None, None


def _detect_github_user() -> str:
    try:
        token = resolve_github_token()
        return GitHubClient(token).get_authenticated_login()
    except Exception:
        return "your-github-handle"


def _detect_agent_type() -> str:
    for name in ("agy", "claude", "codex", "gemini"):
        if shutil.which(name):
            return name
    return "agy"


def _build_runtime(config: AppConfig) -> tuple[StateStore, GitHubClient, ReviewEngine]:
    store = StateStore(config.general.state_dir / "state.db")
    token = resolve_github_token(config.source.github_token_env)
    github = GitHubClient(token, api_base=config.source.github_api_base)
    engine = ReviewEngine(config, store=store, default_github=github)
    return store, github, engine


def cmd_init(args: argparse.Namespace) -> int:
    output = Path(args.output).expanduser() if args.output else default_config_path()
    if output.exists() and not args.force:
        print(f"Config already exists: {output} (pass --force to overwrite)", file=sys.stderr)
        return 1

    detected_repo, repo_root = _detect_github_repo_from_cwd()
    repos = list(args.repo) if args.repo else ([detected_repo] if detected_repo else [])
    local_map: dict[str, str] = {}
    if detected_repo and repo_root and detected_repo in repos:
        local_map[detected_repo] = repo_root

    user = args.user or _detect_github_user()
    agent = args.agent or _detect_agent_type()
    content = render_personal_config_toml(
        github_user=user,
        repos=repos,
        agent_type=agent,
        local_repo_map=local_map,
        publish_mode=args.publish_mode,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(content, encoding="utf-8")
    print(f"Created config: {output}")
    print(f"  GitHub user : {user}")
    print(f"  Repos       : {', '.join(repos) if repos else '(none; edit [source].repos or set use_notifications = true)'}")
    print(f"  Agent       : {agent}")
    print(f"  Publish mode: {args.publish_mode}")
    print("\nNext steps:")
    print(f"  1. pr-mention-agent doctor -c {output}")
    print(f"  2. pr-mention-agent once -c {output} --publish-mode dry-run")
    print(f"  3. pr-mention-agent watch -c {output}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    ok_all = True
    try:
        config = load_config(args.config)
    except ConfigError as err:
        print(f"[FAIL] Config: {err}", file=sys.stderr)
        return 1
    print(f"[OK]   Config loaded: {config.config_path}")

    # Check git
    git_path = shutil.which("git")
    if git_path:
        print(f"[OK]   git: {git_path}")
    else:
        print("[FAIL] git not found in PATH")
        ok_all = False

    # Check state_dir
    try:
        config.general.state_dir.mkdir(parents=True, exist_ok=True)
        print(f"[OK]   state_dir writable: {config.general.state_dir}")
    except OSError as err:
        print(f"[FAIL] state_dir not writable: {err}")
        ok_all = False

    # Check default GitHub auth
    default_gh: GitHubClient | None = None
    try:
        token = resolve_github_token(config.source.github_token_env)
        default_gh = GitHubClient(token, api_base=config.source.github_api_base)
        login = default_gh.get_authenticated_login()
        print(f"[OK]   GitHub auth (default): logged in as @{login}")
    except Exception as err:
        print(f"[FAIL] GitHub auth (default): {err}")
        ok_all = False

    # Check per-user tokens
    for uname, profile in config.users.items():
        if profile.github_token_env:
            try:
                tok = resolve_github_token(profile.github_token_env)
                u_login = GitHubClient(tok, api_base=config.source.github_api_base).get_authenticated_login()
                print(f"[OK]   GitHub auth (user '{uname}' via {profile.github_token_env}): @{u_login}")
            except Exception as err:
                print(f"[FAIL] GitHub auth (user '{uname}' via {profile.github_token_env}): {err}")
                ok_all = False

    # Check watched repos
    if default_gh:
        for repo in config.source.repos:
            try:
                data = default_gh.get_json(f"repos/{repo}")
                print(f"[OK]   Repo reachable: {data.get('full_name', repo)} (default_branch={data.get('default_branch')})")
            except GitHubApiError as err:
                print(f"[FAIL] Repo {repo}: {err}")
                ok_all = False

    # Check agents
    for name, acfg in config.agents.items():
        runner = create_runner(acfg)
        avail, info = runner.check_available()
        used_by = [u for u, p in config.users.items() if p.agent == name]
        used_tag = f" (used by: {', '.join(used_by)})" if used_by else " (unused)"
        if avail:
            print(f"[OK]   Agent '{name}' [{acfg.type}]: {info}{used_tag}")
        else:
            prefix = "[FAIL]" if used_by else "[WARN]"
            print(f"{prefix} Agent '{name}' [{acfg.type}]: {info}{used_tag}")
            if used_by:
                ok_all = False

    return 0 if ok_all else 1


def _dispatch_events(
    engine: ReviewEngine,
    events: list[MentionEvent],
    *,
    max_workers: int,
    publish_mode_override: str | None = None,
) -> int:
    if not events:
        return 0
    handled = 0
    if max_workers <= 1 or len(events) == 1:
        for ev in events:
            res = engine.handle_event(ev, publish_mode_override=publish_mode_override)  # type: ignore[arg-type]
            handled += len(res)
        return handled

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="pma-worker") as pool:
        futures = [
            pool.submit(engine.handle_event, ev, publish_mode_override=publish_mode_override)  # type: ignore[arg-type]
            for ev in events
        ]
        for fut in futures:
            res = fut.result()
            handled += len(res)
    return handled


def cmd_once(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    store, github, engine = _build_runtime(config)
    poller = GitHubPoller(config, github, store)
    events = poller.poll_once(backfill_since=args.since)
    LOG.info("Polled %d candidate PR event(s).", len(events))
    handled = _dispatch_events(
        engine,
        events,
        max_workers=config.general.max_concurrency,
        publish_mode_override=args.publish_mode,
    )
    LOG.info("Processed %d matched mention(s).", handled)
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    store, github, engine = _build_runtime(config)
    mode = args.mode or config.source.mode
    interval = args.interval or config.general.poll_interval_seconds
    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: object) -> None:
        LOG.info("Received signal %d; shutting down gracefully...", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    webhook_server = None
    webhook_executor = None
    webhook_thread = None

    if mode in {"webhook", "both"}:
        webhook_server, webhook_executor = create_webhook_server(
            config.source,
            lambda ev: engine.handle_event(ev, publish_mode_override=args.publish_mode),  # type: ignore[arg-type]
            max_workers=config.general.max_concurrency,
        )
        webhook_thread = threading.Thread(
            target=webhook_server.serve_forever,
            name="pma-webhook-http",
            daemon=True,
        )
        webhook_thread.start()
        LOG.info(
            "Webhook server listening on http://%s:%d%s",
            config.source.webhook_host,
            config.source.webhook_port,
            config.source.webhook_path,
        )

    LOG.info(
        "pr-mention-agent v%s started (mode=%s, users=%s, repos=%s, interval=%ds)",
        __version__,
        mode,
        list(config.users.keys()),
        config.source.repos,
        interval,
    )

    poller = GitHubPoller(config, github, store) if mode in {"poll", "both"} else None
    try:
        while not stop_event.is_set():
            if poller is not None:
                try:
                    events = poller.poll_once()
                    if events:
                        _dispatch_events(
                            engine,
                            events,
                            max_workers=config.general.max_concurrency,
                            publish_mode_override=args.publish_mode,
                        )
                except Exception:
                    LOG.exception("Unhandled error in polling loop; will retry next cycle.")
                stop_event.wait(interval)
            else:
                stop_event.wait(1.0)
    finally:
        if webhook_server is not None:
            webhook_server.shutdown()
            webhook_server.server_close()
        if webhook_executor is not None:
            webhook_executor.shutdown(wait=True)
    return 0


def cmd_review_pr(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _, _, engine = _build_runtime(config)
    result = engine.review_pr_manual(
        args.repo,
        args.pr_number,
        user_name=args.user,
        question=args.question or "",
        publish_mode_override=args.publish_mode,  # type: ignore[arg-type]
    )
    print(f"Status        : {result.status}")
    print(f"Publish mode  : {result.publish_mode}")
    if result.html_url:
        print(f"URL           : {result.html_url}")
    if result.local_draft_path:
        print(f"Local draft   : {result.local_draft_path}")
    inline_label = {
        "dry_run": "Inline preview",
        "drafted": "Inline drafted",
        "draft_saved_locally": "Inline local ",
    }.get(result.status, "Inline posted ")
    print(f"{inline_label}: {result.inline_posted} (unanchored: {result.inline_unanchored})")
    if result.detail:
        print(f"Detail        : {result.detail}")
    return 0 if result.status != "failed" else 1


def cmd_history(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    store = StateStore(config.general.state_dir / "state.db")
    counts = store.summary_counts()
    if counts:
        stats = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        print(f"Totals: {stats}\n")
    runs = store.list_runs(limit=args.limit, repo=args.repo, target_user=args.user)
    if not runs:
        print("No runs recorded yet.")
        return 0
    for r in runs:
        print(
            f"#{r['id']:<4} [{r['status']:<19}] {r['repo']}#{r['pr_number']} "
            f"@{r['requester']} -> {r['target_user']} ({r['agent_name']}/{r['publish_mode']}) {r['created_at']}"
        )
        if r["html_url"]:
            print(f"      url  : {r['html_url']}")
        if r["local_draft_path"]:
            print(f"      draft: {r['local_draft_path']}")
        if r["detail"]:
            print(f"      note : {r['detail'][:160]}")
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    cfg_path = config.config_path or default_config_path()
    target = args.target or default_daemon_target()
    rendered = (
        render_launchd_plist(config_path=cfg_path, state_dir=config.general.state_dir)
        if target == "launchd"
        else render_systemd_unit(config_path=cfg_path, state_dir=config.general.state_dir)
    )
    unit_path = daemon_unit_path(target)

    if args.daemon_action == "print":
        print(rendered)
        return 0
    if args.daemon_action == "install":
        (config.general.state_dir / "logs").mkdir(parents=True, exist_ok=True)
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(rendered, encoding="utf-8")
        print(f"Wrote {target} service definition to: {unit_path}")
        if target == "launchd":
            print("\nStart now with:")
            print(f"  launchctl unload {unit_path} 2>/dev/null || true")
            print(f"  launchctl load -w {unit_path}")
            print(f"  launchctl list | grep {LAUNCHD_LABEL}")
        else:
            print("\nStart now with:")
            print("  systemctl --user daemon-reload")
            print("  systemctl --user enable --now pr-mention-agent.service")
            print("  systemctl --user status pr-mention-agent.service")
        return 0
    if args.daemon_action == "uninstall":
        if unit_path.exists():
            unit_path.unlink()
            print(f"Removed: {unit_path}")
        else:
            print(f"Service file not found: {unit_path}")
        return 0
    return 1


def cmd_portal(args: argparse.Namespace) -> int:
    import webbrowser

    cfg_path = Path(args.config).expanduser() if args.config else default_config_path()
    if not cfg_path.exists():
        # Auto-initialize starter config on first Portal launch for smooth UX.
        init_args = argparse.Namespace(
            output=str(cfg_path),
            user=None,
            repo=None,
            agent=None,
            publish_mode="draft",
            force=False,
        )
        print(f"Config not found at {cfg_path}; auto-generating starter config...")
        cmd_init(init_args)

    config = load_config(cfg_path)
    log_buffer = PortalLogBuffer(maxlen=400)
    log_buffer.setFormatter(logging.Formatter("%(message)s"))
    logging.getLogger("pr_mention_agent").addHandler(log_buffer)

    controller = PortalController(
        config,
        log_buffer=log_buffer,
        start_watcher=not args.no_watch,
    )
    server = create_portal_server(
        controller,
        host=args.host,
        port=args.port,
        auth_token=args.auth_token or "",
    )
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}/"

    def _on_signal(signum: int, _frame: object) -> None:
        LOG.info("Portal received signal %d; shutting down...", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    LOG.info("PR Mention Agent Portal listening at %s (watcher=%s)", url, "on" if not args.no_watch else "paused")
    print(f"Portal running at {url}")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    finally:
        controller.shutdown()
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr-mention-agent",
        description="Multi-user, multi-agent GitHub PR @mention watcher and reviewer.",
    )
    parser.add_argument("-V", "--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Generate a starter config.toml from current gh & git setup")
    p_init.add_argument("-o", "--output", help="Config output path (default: ~/.config/pr-mention-agent/config.toml)")
    p_init.add_argument("--user", help="GitHub username to watch mentions for")
    p_init.add_argument("--repo", action="append", help="Repository owner/name (repeatable)")
    p_init.add_argument("--agent", choices=["agy", "claude", "codex", "gemini"], help="Default agent CLI")
    p_init.add_argument("--publish-mode", choices=["draft", "auto", "dry-run"], default="draft")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")
    p_init.set_defaults(func=cmd_init)

    # doctor
    p_doc = sub.add_parser("doctor", help="Validate config, GitHub credentials, repos, and agent CLIs")
    p_doc.add_argument("-c", "--config", help="Path to config.toml")
    p_doc.set_defaults(func=cmd_doctor)

    # once
    p_once = sub.add_parser("once", help="Run one polling cycle and exit")
    p_once.add_argument("-c", "--config", help="Path to config.toml")
    p_once.add_argument("--since", help="Override lookback timestamp (ISO8601 UTC, e.g. 2026-12-09T00:00:00Z)")
    p_once.add_argument("--publish-mode", choices=["draft", "auto", "dry-run"], help="Override publish_mode")
    p_once.set_defaults(func=cmd_once)

    # watch
    p_watch = sub.add_parser("watch", help="Run continuously (polling, webhook, or both per config)")
    p_watch.add_argument("-c", "--config", help="Path to config.toml")
    p_watch.add_argument("--mode", choices=["poll", "webhook", "both"], help="Override source.mode")
    p_watch.add_argument("--interval", type=int, help="Override poll interval in seconds")
    p_watch.add_argument("--publish-mode", choices=["draft", "auto", "dry-run"], help="Override publish_mode")
    p_watch.set_defaults(func=cmd_watch)

    # serve (shortcut for webhook mode)
    p_serve = sub.add_parser("serve", help="Run in GitHub Webhook server mode")
    p_serve.add_argument("-c", "--config", help="Path to config.toml")
    p_serve.add_argument("--publish-mode", choices=["draft", "auto", "dry-run"], help="Override publish_mode")
    p_serve.set_defaults(func=lambda a: cmd_watch(argparse.Namespace(**vars(a), mode="webhook", interval=None)))

    # review-pr
    p_rev = sub.add_parser("review-pr", help="Manually run a review on a specific PR right now")
    p_rev.add_argument("repo", help="GitHub repo (owner/name)")
    p_rev.add_argument("pr_number", type=int, help="Pull Request number")
    p_rev.add_argument("-c", "--config", help="Path to config.toml")
    p_rev.add_argument("--user", help="User profile name from config [users.*]")
    p_rev.add_argument("-q", "--question", help="Custom focus question to simulate a mention")
    p_rev.add_argument("--publish-mode", choices=["draft", "auto", "dry-run"], help="Override publish_mode")
    p_rev.set_defaults(func=cmd_review_pr)

    # history
    p_hist = sub.add_parser("history", help="Show processed mention history from SQLite state store")
    p_hist.add_argument("-c", "--config", help="Path to config.toml")
    p_hist.add_argument("-n", "--limit", type=int, default=20, help="Number of recent entries")
    p_hist.add_argument("--repo", help="Filter by owner/repo")
    p_hist.add_argument("--user", help="Filter by target user profile")
    p_hist.set_defaults(func=cmd_history)

    # daemon
    p_dae = sub.add_parser("daemon", help="Generate or install macOS launchd / Linux systemd user service")
    p_dae.add_argument("daemon_action", choices=["print", "install", "uninstall"])
    p_dae.add_argument("-c", "--config", help="Path to config.toml")
    p_dae.add_argument("--target", choices=["launchd", "systemd"], help="Service manager target")
    p_dae.set_defaults(func=cmd_daemon)

    # portal
    p_por = sub.add_parser("portal", help="Launch local/team Web Portal UI for drafts, config, and live monitoring")
    p_por.add_argument("-c", "--config", help="Path to config.toml (auto-initialized if missing)")
    p_por.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_por.add_argument("--port", type=int, default=8790, help="Bind port (default: 8790)")
    p_por.add_argument("--no-watch", action="store_true", help="Start Portal with background polling paused")
    p_por.add_argument("--open", action="store_true", help="Open Portal URL in default browser")
    p_por.add_argument("--auth-token", help="Optional Bearer token (or set PMA_PORTAL_TOKEN env)")
    p_por.set_defaults(func=cmd_portal)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    try:
        return int(args.func(args))
    except ConfigError as err:
        print(f"Configuration error: {err}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
