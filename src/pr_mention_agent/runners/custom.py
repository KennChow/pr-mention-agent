"""Generic custom shell command runner for any external Agent CLI (OpenCode, Aider, scripts, etc.)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import time

from ..models import ReviewDecision
from .base import BaseRunner, RunInput, RunnerError, parse_decision


class CustomRunner(BaseRunner):
    """Runs `config.command` with template placeholders and prompt piped to stdin.

    Supported placeholders in `command` arguments:
      {prompt_file}  - path to UTF-8 prompt file
      {schema_file}  - path to JSON schema file
      {output_file}  - path where command may optionally write its final output
      {workspace}    - path to read-only PR worktree (or empty string in diff-only mode)
      {repo}         - owner/repo
      {pr_number}    - PR number
      {user}         - target reviewer profile name
    """

    def default_binary(self) -> str:
        return self.config.command[0] if self.config.command else ""

    def check_available(self) -> tuple[bool, str]:
        if not self.config.command:
            return False, "command list is empty"
        exe = self.config.command[0]
        if Path(exe).exists():
            return True, exe
        resolved = shutil.which(exe)
        if resolved:
            return True, resolved
        return False, f"executable '{exe}' not found"

    def run(self, run_input: RunInput) -> ReviewDecision:
        if not self.config.command:
            raise RunnerError(f"agents.{self.config.name}.command is empty")
        t0 = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="pma-custom-") as tmp:
            tmp_dir = Path(tmp)
            prompt_file = tmp_dir / "prompt.md"
            schema_file = tmp_dir / "schema.json"
            output_file = tmp_dir / "output.json"
            prompt_file.write_text(run_input.prompt, encoding="utf-8")
            schema_file.write_text(json.dumps(run_input.schema, ensure_ascii=False), encoding="utf-8")

            mapping = {
                "prompt_file": str(prompt_file),
                "schema_file": str(schema_file),
                "output_file": str(output_file),
                "workspace": str(run_input.workspace_dir) if run_input.workspace_dir else "",
                "repo": run_input.repo,
                "pr_number": str(run_input.pr_number),
                "user": run_input.target_user,
            }
            cmd = [arg.format_map(mapping) for arg in self.config.command]
            cmd.extend(self.config.extra_args)

            proc = self._run_subprocess(cmd, cwd=run_input.workspace_dir, stdin_text=run_input.prompt)
            duration = time.monotonic() - t0
            if proc.returncode != 0:
                err_detail = (proc.stderr or proc.stdout).strip()[:1000]
                raise RunnerError(f"custom runner '{self.config.name}' failed (exit {proc.returncode}): {err_detail}")

            raw_output = (
                output_file.read_text(encoding="utf-8")
                if output_file.exists() and output_file.stat().st_size > 0
                else proc.stdout
            )
            return parse_decision(
                raw_output,
                runner_name=self.config.name,
                model=self.config.model or "custom",
                duration_seconds=duration,
            )
