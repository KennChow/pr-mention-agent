"""Claude Code CLI (`claude`) runner adapter."""

from __future__ import annotations

import json
import time

from ..models import ReviewDecision
from .base import BaseRunner, RunInput, RunnerError, parse_decision


class ClaudeRunner(BaseRunner):
    """Invokes `claude -p --output-format json --json-schema ... --restricted --tools Read,Grep,Glob`."""

    def default_binary(self) -> str:
        return self.config.binary or "claude"

    def run(self, run_input: RunInput) -> ReviewDecision:
        binary = self.default_binary()
        t0 = time.monotonic()

        cmd = [
            binary,
            "-p",
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(run_input.schema, ensure_ascii=False),
            "--no-session-persistence",
        ]
        if self.config.restricted:
            cmd.append("--restricted")
        if self.config.tools:
            cmd.extend(["--tools", ",".join(self.config.tools)])
        else:
            cmd.extend(["--tools", ""])
        if self.config.model:
            cmd.extend(["--model", self.config.model])
        cmd.extend(self.config.extra_args)

        proc = self._run_subprocess(cmd, cwd=run_input.workspace_dir, stdin_text=run_input.prompt)
        duration = time.monotonic() - t0
        if proc.returncode != 0:
            err_detail = (proc.stderr or proc.stdout).strip()[:1000]
            raise RunnerError(f"claude exited with code {proc.returncode}: {err_detail}")

        return parse_decision(
            proc.stdout,
            runner_name=self.config.name,
            model=self.config.model or "claude-default",
            duration_seconds=duration,
        )
