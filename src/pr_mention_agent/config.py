"""Configuration loading and validation for pr-mention-agent."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import tomllib
from typing import Any

from .models import PublishMode

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
VALID_AGENT_TYPES = {
    "agy",
    "claude",
    "codex",
    "gemini",
    "http_openai",
    "http_anthropic",
    "custom",
}
VALID_PUBLISH_MODES = {"draft", "auto", "dry-run"}
VALID_SOURCE_MODES = {"poll", "webhook", "both"}
VALID_WORKSPACE_MODES = {"worktree", "diff-only"}


class ConfigError(ValueError):
    """Raised when configuration is invalid or unreadable."""


@dataclass
class GeneralConfig:
    state_dir: Path = field(default_factory=lambda: Path("~/.local/state/pr-mention-agent").expanduser())
    poll_interval_seconds: int = 30
    initial_lookback_minutes: int = 5
    max_concurrency: int = 2
    default_workspace_mode: str = "worktree"
    max_diff_bytes: int = 90_000
    max_files: int = 120
    rule_files: list[str] = field(
        default_factory=lambda: [
            "AGENTS.md",
            ".github/gemini-review.md",
            "CONTRIBUTING.md",
            "CLAUDE.md",
        ]
    )
    local_repo_map: dict[str, str] = field(default_factory=dict)


@dataclass
class SourceConfig:
    mode: str = "poll"
    repos: list[str] = field(default_factory=list)
    use_notifications: bool = False
    watch_pr_body: bool = False
    github_token_env: str = ""
    github_api_base: str = "https://api.github.com"
    webhook_host: str = "127.0.0.1"
    webhook_port: int = 8787
    webhook_path: str = "/webhook/github"
    webhook_secret_env: str = "PMA_WEBHOOK_SECRET"


@dataclass
class AgentConfig:
    name: str
    type: str
    binary: str = ""
    model: str = ""
    effort: str = ""
    timeout_seconds: int = 300
    sandbox: bool | str = True
    restricted: bool = True
    tools: list[str] = field(default_factory=lambda: ["Read", "Grep", "Glob"])
    extra_args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    command: list[str] = field(default_factory=list)
    base_url: str = ""
    api_key_env: str = ""
    max_tokens: int = 4096


@dataclass
class UserProfile:
    name: str
    mentions: list[str]
    agent: str
    publish_mode: PublishMode = "draft"
    repos: list[str] = field(default_factory=list)
    github_token_env: str = ""
    post_as_bot: bool = False
    bot_label: str = ""
    notify_desktop: bool = True
    notify_webhook_url_env: str = ""
    allow_casual_skip: bool = True
    trigger_keywords: list[str] = field(default_factory=list)
    allowed_author_associations: list[str] = field(
        default_factory=lambda: ["OWNER", "MEMBER", "COLLABORATOR"]
    )
    allowed_requesters: list[str] = field(default_factory=list)
    allow_pr_author: bool = True
    allow_self_mention: bool = False
    review_draft_prs: bool = False
    workspace_mode: str = ""
    language: str = "zh-CN"
    extra_instructions: str = ""
    replace_existing_tool_draft: bool = True

    def matches_repo(self, repo: str) -> bool:
        if not self.repos:
            return True
        repo_lower = repo.lower()
        return any(r.lower() == repo_lower for r in self.repos)


@dataclass
class AppConfig:
    general: GeneralConfig
    source: SourceConfig
    agents: dict[str, AgentConfig]
    users: dict[str, UserProfile]
    config_path: Path | None = None

    def effective_workspace_mode(self, profile: UserProfile) -> str:
        return profile.workspace_mode or self.general.default_workspace_mode


def default_config_path() -> Path:
    env_path = os.environ.get("PMA_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "pr-mention-agent" / "config.toml"


def _load_raw_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}")
    suffix = path.suffix.lower()
    raw_bytes = path.read_bytes()
    if suffix == ".toml":
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    elif suffix == ".json":
        data = json.loads(raw_bytes.decode("utf-8"))
    elif suffix in {".yaml", ".yml"}:
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise ConfigError(
                "YAML config requires PyYAML (`pip install pyyaml`), or use TOML (.toml)."
            ) from exc
        data = yaml.safe_load(raw_bytes.decode("utf-8"))
    else:
        raise ConfigError(f"Unsupported config extension: {suffix} (use .toml, .json, or .yaml)")
    if not isinstance(data, dict):
        raise ConfigError("Top-level config must be a table/object")
    return data


def _as_str_list(val: Any, field_name: str) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return [val]
    if isinstance(val, list) and all(isinstance(x, str) for x in val):
        return list(val)
    raise ConfigError(f"'{field_name}' must be a list of strings")


def load_config(path: Path | str | None = None) -> AppConfig:
    cfg_path = Path(path).expanduser() if path is not None else default_config_path()
    raw = _load_raw_file(cfg_path)
    return parse_config_dict(raw, config_path=cfg_path)


def parse_config_dict(raw: dict[str, Any], *, config_path: Path | None = None) -> AppConfig:
    g_raw = raw.get("general") or {}
    if not isinstance(g_raw, dict):
        raise ConfigError("[general] must be a table")
    state_dir = Path(str(g_raw.get("state_dir", "~/.local/state/pr-mention-agent"))).expanduser()
    ws_mode = str(g_raw.get("default_workspace_mode", "worktree"))
    if ws_mode not in VALID_WORKSPACE_MODES:
        raise ConfigError(f"general.default_workspace_mode must be one of {sorted(VALID_WORKSPACE_MODES)}")
    local_repo_map_raw = g_raw.get("local_repo_map") or {}
    if not isinstance(local_repo_map_raw, dict):
        raise ConfigError("general.local_repo_map must be a table of repo -> local path")
    local_repo_map = {
        str(k): str(Path(str(v)).expanduser()) for k, v in local_repo_map_raw.items()
    }
    general = GeneralConfig(
        state_dir=state_dir,
        poll_interval_seconds=max(5, int(g_raw.get("poll_interval_seconds", 30))),
        initial_lookback_minutes=max(0, int(g_raw.get("initial_lookback_minutes", 5))),
        max_concurrency=max(1, int(g_raw.get("max_concurrency", 2))),
        default_workspace_mode=ws_mode,
        max_diff_bytes=max(8_000, int(g_raw.get("max_diff_bytes", 90_000))),
        max_files=max(1, int(g_raw.get("max_files", 120))),
        rule_files=_as_str_list(
            g_raw.get("rule_files", ["AGENTS.md", ".github/gemini-review.md", "CONTRIBUTING.md", "CLAUDE.md"]),
            "general.rule_files",
        ),
        local_repo_map=local_repo_map,
    )

    s_raw = raw.get("source") or {}
    if not isinstance(s_raw, dict):
        raise ConfigError("[source] must be a table")
    source_mode = str(s_raw.get("mode", "poll"))
    if source_mode not in VALID_SOURCE_MODES:
        raise ConfigError(f"source.mode must be one of {sorted(VALID_SOURCE_MODES)}")
    repos = _as_str_list(s_raw.get("repos", []), "source.repos")
    for repo in repos:
        if not REPO_RE.match(repo):
            raise ConfigError(f"Invalid repo name '{repo}'; expected 'owner/repo'")
    source = SourceConfig(
        mode=source_mode,
        repos=repos,
        use_notifications=bool(s_raw.get("use_notifications", False)),
        watch_pr_body=bool(s_raw.get("watch_pr_body", False)),
        github_token_env=str(s_raw.get("github_token_env", "")).strip(),
        github_api_base=str(s_raw.get("github_api_base", "https://api.github.com")).rstrip("/"),
        webhook_host=str(s_raw.get("webhook_host", "127.0.0.1")),
        webhook_port=int(s_raw.get("webhook_port", 8787)),
        webhook_path=str(s_raw.get("webhook_path", "/webhook/github")),
        webhook_secret_env=str(s_raw.get("webhook_secret_env", "PMA_WEBHOOK_SECRET")).strip(),
    )

    agents_raw = raw.get("agents") or {}
    if not isinstance(agents_raw, dict) or not agents_raw:
        raise ConfigError("At least one [agents.<name>] entry is required")
    agents: dict[str, AgentConfig] = {}
    for name, cfg in agents_raw.items():
        if not isinstance(cfg, dict):
            raise ConfigError(f"[agents.{name}] must be a table")
        agent_type = str(cfg.get("type", "")).strip()
        if agent_type not in VALID_AGENT_TYPES:
            raise ConfigError(
                f"agents.{name}.type '{agent_type}' invalid; expected one of {sorted(VALID_AGENT_TYPES)}"
            )
        env_raw = cfg.get("env") or {}
        if not isinstance(env_raw, dict):
            raise ConfigError(f"agents.{name}.env must be a table")
        command = _as_str_list(cfg.get("command", []), f"agents.{name}.command")
        if agent_type == "custom" and not command:
            raise ConfigError(f"agents.{name}.command is required when type = 'custom'")
        agents[name] = AgentConfig(
            name=name,
            type=agent_type,
            binary=str(cfg.get("binary", "")).strip(),
            model=str(cfg.get("model", "")).strip(),
            effort=str(cfg.get("effort", "")).strip(),
            timeout_seconds=max(10, int(cfg.get("timeout_seconds", 300))),
            sandbox=cfg.get("sandbox", True),
            restricted=bool(cfg.get("restricted", True)),
            tools=_as_str_list(cfg.get("tools", ["Read", "Grep", "Glob"]), f"agents.{name}.tools"),
            extra_args=_as_str_list(cfg.get("extra_args", []), f"agents.{name}.extra_args"),
            env={str(k): str(v) for k, v in env_raw.items()},
            command=command,
            base_url=str(cfg.get("base_url", "")).strip(),
            api_key_env=str(cfg.get("api_key_env", "")).strip(),
            max_tokens=max(256, int(cfg.get("max_tokens", 4096))),
        )

    users_raw = raw.get("users") or {}
    if not isinstance(users_raw, dict) or not users_raw:
        raise ConfigError("At least one [users.<name>] entry is required")
    users: dict[str, UserProfile] = {}
    for name, cfg in users_raw.items():
        if not isinstance(cfg, dict):
            raise ConfigError(f"[users.{name}] must be a table")
        agent_name = str(cfg.get("agent", "")).strip()
        if agent_name not in agents:
            raise ConfigError(f"users.{name}.agent '{agent_name}' is not defined in [agents]")
        publish_mode = str(cfg.get("publish_mode", "draft")).strip()
        if publish_mode not in VALID_PUBLISH_MODES:
            raise ConfigError(
                f"users.{name}.publish_mode '{publish_mode}' invalid; expected one of {sorted(VALID_PUBLISH_MODES)}"
            )
        mentions = _as_str_list(cfg.get("mentions", [name]), f"users.{name}.mentions")
        mentions = [m.lstrip("@").strip() for m in mentions if m.lstrip("@").strip()]
        if not mentions:
            raise ConfigError(f"users.{name}.mentions must contain at least one GitHub handle")
        user_repos = _as_str_list(cfg.get("repos", []), f"users.{name}.repos")
        for repo in user_repos:
            if not REPO_RE.match(repo):
                raise ConfigError(f"Invalid repo '{repo}' in users.{name}.repos")
        user_ws_mode = str(cfg.get("workspace_mode", "")).strip()
        if user_ws_mode and user_ws_mode not in VALID_WORKSPACE_MODES:
            raise ConfigError(
                f"users.{name}.workspace_mode must be one of {sorted(VALID_WORKSPACE_MODES)}"
            )
        users[name] = UserProfile(
            name=name,
            mentions=mentions,
            agent=agent_name,
            publish_mode=publish_mode,  # type: ignore[arg-type]
            repos=user_repos,
            github_token_env=str(cfg.get("github_token_env", "")).strip(),
            post_as_bot=bool(cfg.get("post_as_bot", False)),
            bot_label=str(cfg.get("bot_label", "")).strip(),
            notify_desktop=bool(cfg.get("notify_desktop", True)),
            notify_webhook_url_env=str(cfg.get("notify_webhook_url_env", "")).strip(),
            allow_casual_skip=bool(cfg.get("allow_casual_skip", True)),
            trigger_keywords=_as_str_list(cfg.get("trigger_keywords", []), f"users.{name}.trigger_keywords"),
            allowed_author_associations=[
                s.upper()
                for s in _as_str_list(
                    cfg.get("allowed_author_associations", ["OWNER", "MEMBER", "COLLABORATOR"]),
                    f"users.{name}.allowed_author_associations",
                )
            ],
            allowed_requesters=_as_str_list(cfg.get("allowed_requesters", []), f"users.{name}.allowed_requesters"),
            allow_pr_author=bool(cfg.get("allow_pr_author", True)),
            allow_self_mention=bool(cfg.get("allow_self_mention", False)),
            review_draft_prs=bool(cfg.get("review_draft_prs", False)),
            workspace_mode=user_ws_mode,
            language=str(cfg.get("language", "zh-CN")).strip() or "zh-CN",
            extra_instructions=str(cfg.get("extra_instructions", "")),
            replace_existing_tool_draft=bool(cfg.get("replace_existing_tool_draft", True)),
        )

    return AppConfig(
        general=general,
        source=source,
        agents=agents,
        users=users,
        config_path=config_path,
    )


def _toml_key(key: str) -> str:
    if re.match(r"^[A-Za-z0-9_-]+$", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(x) for x in val) + "]"
    raise ConfigError(f"Unsupported TOML value type: {type(val).__name__}")


def config_to_dict(config: AppConfig) -> dict[str, Any]:
    """Serialize AppConfig into a JSON-friendly dictionary (no secrets, only env var names)."""
    return {
        "general": {
            "state_dir": str(config.general.state_dir),
            "poll_interval_seconds": config.general.poll_interval_seconds,
            "initial_lookback_minutes": config.general.initial_lookback_minutes,
            "max_concurrency": config.general.max_concurrency,
            "default_workspace_mode": config.general.default_workspace_mode,
            "max_diff_bytes": config.general.max_diff_bytes,
            "max_files": config.general.max_files,
            "rule_files": list(config.general.rule_files),
            "local_repo_map": dict(config.general.local_repo_map),
        },
        "source": {
            "mode": config.source.mode,
            "repos": list(config.source.repos),
            "use_notifications": config.source.use_notifications,
            "watch_pr_body": config.source.watch_pr_body,
            "github_token_env": config.source.github_token_env,
            "github_api_base": config.source.github_api_base,
            "webhook_host": config.source.webhook_host,
            "webhook_port": config.source.webhook_port,
            "webhook_path": config.source.webhook_path,
            "webhook_secret_env": config.source.webhook_secret_env,
        },
        "agents": {
            name: {
                "type": a.type,
                "binary": a.binary,
                "model": a.model,
                "effort": a.effort,
                "timeout_seconds": a.timeout_seconds,
                "sandbox": a.sandbox,
                "restricted": a.restricted,
                "tools": list(a.tools),
                "extra_args": list(a.extra_args),
                "env": dict(a.env),
                "command": list(a.command),
                "base_url": a.base_url,
                "api_key_env": a.api_key_env,
                "max_tokens": a.max_tokens,
            }
            for name, a in config.agents.items()
        },
        "users": {
            name: {
                "mentions": list(u.mentions),
                "agent": u.agent,
                "publish_mode": u.publish_mode,
                "repos": list(u.repos),
                "github_token_env": u.github_token_env,
                "post_as_bot": u.post_as_bot,
                "bot_label": u.bot_label,
                "notify_desktop": u.notify_desktop,
                "notify_webhook_url_env": u.notify_webhook_url_env,
                "allow_casual_skip": u.allow_casual_skip,
                "trigger_keywords": list(u.trigger_keywords),
                "allowed_author_associations": list(u.allowed_author_associations),
                "allowed_requesters": list(u.allowed_requesters),
                "allow_pr_author": u.allow_pr_author,
                "allow_self_mention": u.allow_self_mention,
                "review_draft_prs": u.review_draft_prs,
                "workspace_mode": u.workspace_mode,
                "language": u.language,
                "extra_instructions": u.extra_instructions,
                "replace_existing_tool_draft": u.replace_existing_tool_draft,
            }
            for name, u in config.users.items()
        },
    }


def serialize_config_toml(config: AppConfig) -> str:
    """Deterministically serialize an AppConfig back to valid TOML."""
    lines: list[str] = [
        "# pr-mention-agent configuration (managed via CLI or Web Portal)",
        "",
        "[general]",
        f"state_dir = {_toml_val(str(config.general.state_dir))}",
        f"poll_interval_seconds = {_toml_val(config.general.poll_interval_seconds)}",
        f"initial_lookback_minutes = {_toml_val(config.general.initial_lookback_minutes)}",
        f"max_concurrency = {_toml_val(config.general.max_concurrency)}",
        f"default_workspace_mode = {_toml_val(config.general.default_workspace_mode)}",
        f"max_diff_bytes = {_toml_val(config.general.max_diff_bytes)}",
        f"max_files = {_toml_val(config.general.max_files)}",
        f"rule_files = {_toml_val(config.general.rule_files)}",
        "",
    ]
    if config.general.local_repo_map:
        lines.append("[general.local_repo_map]")
        for repo, lpath in sorted(config.general.local_repo_map.items()):
            lines.append(f"{_toml_key(repo)} = {_toml_val(lpath)}")
        lines.append("")

    lines.extend(
        [
            "[source]",
            f"mode = {_toml_val(config.source.mode)}",
            f"repos = {_toml_val(config.source.repos)}",
            f"use_notifications = {_toml_val(config.source.use_notifications)}",
            f"watch_pr_body = {_toml_val(config.source.watch_pr_body)}",
            f"github_token_env = {_toml_val(config.source.github_token_env)}",
            f"github_api_base = {_toml_val(config.source.github_api_base)}",
            f"webhook_host = {_toml_val(config.source.webhook_host)}",
            f"webhook_port = {_toml_val(config.source.webhook_port)}",
            f"webhook_path = {_toml_val(config.source.webhook_path)}",
            f"webhook_secret_env = {_toml_val(config.source.webhook_secret_env)}",
            "",
        ]
    )

    for name, a in config.agents.items():
        lines.append(f"[agents.{_toml_key(name)}]")
        lines.append(f"type = {_toml_val(a.type)}")
        if a.binary:
            lines.append(f"binary = {_toml_val(a.binary)}")
        lines.append(f"model = {_toml_val(a.model)}")
        if a.effort:
            lines.append(f"effort = {_toml_val(a.effort)}")
        lines.append(f"timeout_seconds = {_toml_val(a.timeout_seconds)}")
        lines.append(f"sandbox = {_toml_val(a.sandbox)}")
        if a.type == "claude":
            lines.append(f"restricted = {_toml_val(a.restricted)}")
            lines.append(f"tools = {_toml_val(a.tools)}")
        if a.extra_args:
            lines.append(f"extra_args = {_toml_val(a.extra_args)}")
        if a.command:
            lines.append(f"command = {_toml_val(a.command)}")
        if a.base_url:
            lines.append(f"base_url = {_toml_val(a.base_url)}")
        if a.api_key_env:
            lines.append(f"api_key_env = {_toml_val(a.api_key_env)}")
        if a.type in {"http_openai", "http_anthropic"}:
            lines.append(f"max_tokens = {_toml_val(a.max_tokens)}")
        if a.env:
            lines.append("")
            lines.append(f"[agents.{_toml_key(name)}.env]")
            for ek, ev in sorted(a.env.items()):
                lines.append(f"{_toml_key(ek)} = {_toml_val(ev)}")
        lines.append("")

    for name, u in config.users.items():
        lines.append(f"[users.{_toml_key(name)}]")
        lines.append(f"mentions = {_toml_val(u.mentions)}")
        lines.append(f"agent = {_toml_val(u.agent)}")
        lines.append(f"publish_mode = {_toml_val(u.publish_mode)}")
        if u.repos:
            lines.append(f"repos = {_toml_val(u.repos)}")
        if u.github_token_env:
            lines.append(f"github_token_env = {_toml_val(u.github_token_env)}")
        lines.append(f"post_as_bot = {_toml_val(u.post_as_bot)}")
        if u.bot_label:
            lines.append(f"bot_label = {_toml_val(u.bot_label)}")
        lines.append(f"notify_desktop = {_toml_val(u.notify_desktop)}")
        if u.notify_webhook_url_env:
            lines.append(f"notify_webhook_url_env = {_toml_val(u.notify_webhook_url_env)}")
        lines.append(f"allow_casual_skip = {_toml_val(u.allow_casual_skip)}")
        lines.append(f"trigger_keywords = {_toml_val(u.trigger_keywords)}")
        lines.append(f"allowed_author_associations = {_toml_val(u.allowed_author_associations)}")
        if u.allowed_requesters:
            lines.append(f"allowed_requesters = {_toml_val(u.allowed_requesters)}")
        lines.append(f"allow_pr_author = {_toml_val(u.allow_pr_author)}")
        lines.append(f"allow_self_mention = {_toml_val(u.allow_self_mention)}")
        lines.append(f"review_draft_prs = {_toml_val(u.review_draft_prs)}")
        if u.workspace_mode:
            lines.append(f"workspace_mode = {_toml_val(u.workspace_mode)}")
        lines.append(f"language = {_toml_val(u.language)}")
        lines.append(f"extra_instructions = {_toml_val(u.extra_instructions)}")
        lines.append(f"replace_existing_tool_draft = {_toml_val(u.replace_existing_tool_draft)}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def save_config(config: AppConfig, path: Path | str | None = None) -> Path:
    """Atomically save AppConfig to disk (TOML or JSON depending on suffix) with `.bak` backup."""
    target = Path(path).expanduser() if path is not None else (config.config_path or default_config_path())
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.suffix.lower() == ".json":
        content = json.dumps(config_to_dict(config), indent=2, ensure_ascii=False) + "\n"
    else:
        content = serialize_config_toml(config)
        # Validate round-trip before overwriting!
        tomllib.loads(content)

    if target.exists():
        backup = target.with_suffix(target.suffix + ".bak")
        backup.write_bytes(target.read_bytes())

    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(target)
    config.config_path = target
    return target


def render_personal_config_toml(
    *,
    github_user: str,
    repos: list[str],
    agent_type: str,
    local_repo_map: dict[str, str] | None = None,
    publish_mode: PublishMode = "draft",
) -> str:
    """Generate a ready-to-use personal TOML config file."""
    repos_toml = ", ".join(json.dumps(r) for r in repos)
    local_map_lines = []
    for repo, local_path in (local_repo_map or {}).items():
        local_map_lines.append(f'{json.dumps(repo)} = {json.dumps(local_path)}')
    local_map_block = "\n".join(local_map_lines)

    return f'''# pr-mention-agent configuration
# Run `pr-mention-agent doctor` to verify credentials and agent CLIs.

[general]
state_dir = "~/.local/state/pr-mention-agent"
poll_interval_seconds = 30
initial_lookback_minutes = 5
max_concurrency = 2
default_workspace_mode = "worktree"   # "worktree" (full read-only repo) | "diff-only"
max_diff_bytes = 90000
max_files = 120
rule_files = ["AGENTS.md", ".github/gemini-review.md", "CONTRIBUTING.md", "CLAUDE.md"]

[general.local_repo_map]
{local_map_block}

[source]
mode = "poll"                         # "poll" | "webhook" | "both"
repos = [{repos_toml}]
use_notifications = false             # true = also monitor @mentions across all repos
watch_pr_body = false                 # true = also react to @mentions in newly opened PR descriptions
github_token_env = ""                 # empty = automatically use `gh auth token`
webhook_host = "127.0.0.1"
webhook_port = 8787
webhook_path = "/webhook/github"
webhook_secret_env = "PMA_WEBHOOK_SECRET"

# --- Agents (add as many as you like) ---

[agents.agy_default]
type = "agy"
model = ""                            # empty = CLI default model
effort = "medium"
timeout_seconds = 300
sandbox = true

[agents.claude_readonly]
type = "claude"
model = ""
timeout_seconds = 300
restricted = true
tools = ["Read", "Grep", "Glob"]

[agents.codex_readonly]
type = "codex"
model = ""
timeout_seconds = 300
sandbox = "read-only"

# --- Users (add more [users.<handle>] sections for multi-user routing) ---

[users.{json.dumps(github_user) if not re.match(r"^[A-Za-z0-9_-]+$", github_user) else github_user}]
mentions = [{json.dumps(github_user)}]
agent = {json.dumps({"agy": "agy_default", "claude": "claude_readonly", "codex": "codex_readonly"}.get(agent_type, "agy_default"))}
publish_mode = {json.dumps(publish_mode)}     # "draft" (GitHub Pending Review) | "auto" | "dry-run"
notify_desktop = true
allow_casual_skip = true
trigger_keywords = []                 # e.g. ["review", "看看"] to require explicit trigger word
allowed_author_associations = ["OWNER", "MEMBER", "COLLABORATOR"]
allow_pr_author = true
allow_self_mention = false
review_draft_prs = false
language = "zh-CN"
extra_instructions = ""
'''
