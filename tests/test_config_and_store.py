"""Tests for config loading/validation and SQLite state store."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from pr_mention_agent.config import (
    ConfigError,
    load_config,
    parse_config_dict,
    render_personal_config_toml,
)
from pr_mention_agent.daemon import render_launchd_plist, render_systemd_unit
from pr_mention_agent.store import StateStore


def test_personal_config_template_round_trip(tmp_path: Path) -> None:
    toml_text = render_personal_config_toml(
        github_user="alice",
        repos=["org/demo-repo"],
        agent_type="agy",
        local_repo_map={"org/demo-repo": str(tmp_path)},
        publish_mode="draft",
    )
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(toml_text, encoding="utf-8")

    cfg = load_config(cfg_file)
    assert cfg.source.repos == ["org/demo-repo"]
    assert "alice" in cfg.users
    assert cfg.users["alice"].agent == "agy_default"
    assert cfg.users["alice"].publish_mode == "draft"
    assert cfg.general.local_repo_map["org/demo-repo"] == str(tmp_path)


def test_json_config_loading_and_validation(tmp_path: Path) -> None:
    raw = {
        "source": {"mode": "webhook", "repos": ["org/repo"]},
        "agents": {"a1": {"type": "claude"}},
        "users": {"alice": {"mentions": ["@alice", "alice-dev"], "agent": "a1", "publish_mode": "auto"}},
    }
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(json.dumps(raw), encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.users["alice"].mentions == ["alice", "alice-dev"]
    assert cfg.users["alice"].publish_mode == "auto"


def test_config_rejects_unknown_agent_or_bad_repo() -> None:
    with pytest.raises(ConfigError, match="not defined"):
        parse_config_dict(
            {
                "agents": {"a1": {"type": "agy"}},
                "users": {"u1": {"mentions": ["u1"], "agent": "missing"}},
            }
        )
    with pytest.raises(ConfigError, match="Invalid repo"):
        parse_config_dict(
            {
                "source": {"repos": ["not-a-valid-repo"]},
                "agents": {"a1": {"type": "agy"}},
                "users": {"u1": {"mentions": ["u1"], "agent": "a1"}},
            }
        )
    with pytest.raises(ConfigError, match="command is required"):
        parse_config_dict(
            {
                "agents": {"c1": {"type": "custom"}},
                "users": {"u1": {"mentions": ["u1"], "agent": "c1"}},
            }
        )


def test_store_dedupe_cursors_and_pr_cache(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    assert store.get_cursor("k1") is None
    store.set_cursor("k1", "2026-12-09T00:00:00Z")
    assert store.get_cursor("k1") == "2026-12-09T00:00:00Z"

    assert store.get_is_pr("org/repo", 10) is None
    store.set_is_pr("org/repo", 10, True)
    store.set_is_pr("org/repo", 11, False)
    assert store.get_is_pr("org/repo", 10) is True
    assert store.get_is_pr("org/repo", 11) is False

    claimed1 = store.try_claim(
        dedupe_key="org/repo#10:issue_comment:100:alice",
        repo="org/repo",
        pr_number=10,
        event_type="issue_comment",
        source_id="100",
        target_user="alice",
        requester="dev",
        agent_name="agy_default",
        publish_mode="draft",
    )
    claimed2 = store.try_claim(
        dedupe_key="org/repo#10:issue_comment:100:alice",
        repo="org/repo",
        pr_number=10,
        event_type="issue_comment",
        source_id="100",
        target_user="alice",
        requester="dev",
        agent_name="agy_default",
        publish_mode="draft",
    )
    assert claimed1 is True
    assert claimed2 is False

    store.update_run(
        "org/repo#10:issue_comment:100:alice",
        status="drafted",
        head_sha="abcdef123456",
        response_mode="pr_review",
        html_url="https://github.com/org/repo/pull/10",
    )
    runs = store.list_runs(limit=5, target_user="ALICE")
    assert len(runs) == 1
    assert runs[0]["status"] == "drafted"
    assert store.summary_counts() == {"drafted": 1}


def test_daemon_templates_filter_ephemeral_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", "/var/folders/xx/T/ephemeral:/tmp/junk:/usr/bin")
    plist = render_launchd_plist(config_path=tmp_path / "config.toml", state_dir=tmp_path / "state")
    unit = render_systemd_unit(config_path=tmp_path / "config.toml", state_dir=tmp_path / "state")
    assert "/var/folders/xx/T/ephemeral" not in plist
    assert "/tmp/junk" not in plist
    assert "/opt/homebrew/bin" in plist
    assert "/var/folders/xx/T/ephemeral" not in unit
    assert "ExecStart=" in unit
