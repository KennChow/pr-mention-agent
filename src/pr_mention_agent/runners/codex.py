"""Codex CLI (`codex exec`) runner adapter."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time

from ..models import ReviewDecision
from .base import BaseRunner, RunInput, RunnerError, parse_decision


class CodexRunner(BaseRunner):
    """Invokes `codex exec --ephemeral --sandbox read-only --output-schema ... -o ... -`."""

    def default_binary(self) -> str:
        return self.config.binary or "codex"

    def run(self, run_input: RunInput) -> ReviewDecision:
        binary = self.default_binary()
        t0 = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="pma-codex-") as tmp:
            tmp_dir = Path(tmp)
            schema_file = tmp_dir / "schema.json"
            output_file = tmp_dir / "last_message.json"
            schema_file.write_text(json.dumps(run_input.schema, ensure_ascii=False), encoding="utf-8")

            sandbox_val = (
                self.config.sandbox
                if isinstance(self.config.sandbox, str) and self.config.sandbox
                else "read-only"
            )
            cmd = [
                binary,
                "exec",
                "--ephemeral",
                "--sandbox",
                sandbox_val,
                "--output-schema",
                str(schema_file),
                "-o",
                str(output_file),
            ]
            if run_input.workspace_dir is None:
                cmd.append("--skip-git-repo-check")
            if self.config.model:
                cmd.extend(["-m", self.config.model])
            cmd.extend(self.config.extra_args)
            cmd.append("-")

            proc = self._run_subprocess(cmd, cwd=run_input.workspace_dir, stdin_text=run_input.prompt)
            duration = time.monotonic() - t0
            if proc.returncode != 0:
                err_detail = (proc.stderr or proc.stdout).strip()[:1000]
                raise RunnerError(f"codex exec exited with code {proc.returncode}: {err_detail}")

            raw_output = output_file.read_text(encoding="utf-8") if output_file.exists() else proc.stdout
            return parse_decision(
                raw_output,
                runner_name=self.config.name,
                model=self.config.model or "codex-default",
                duration_seconds=duration,
            )
