"""Gemini CLI (`gemini`) runner adapter."""

from __future__ import annotations

import time

from ..models import ReviewDecision
from .base import BaseRunner, RunInput, RunnerError, parse_decision


class GeminiRunner(BaseRunner):
    """Invokes `gemini --output-format json` with prompt piped over stdin."""

    def default_binary(self) -> str:
        return self.config.binary or "gemini"

    def run(self, run_input: RunInput) -> ReviewDecision:
        binary = self.default_binary()
        t0 = time.monotonic()

        cmd = [binary, "--output-format", "json"]
        if self.config.sandbox:
            cmd.append("--sandbox")
        if self.config.model:
            cmd.extend(["-m", self.config.model])
        cmd.extend(self.config.extra_args)

        proc = self._run_subprocess(cmd, cwd=run_input.workspace_dir, stdin_text=run_input.prompt)
        duration = time.monotonic() - t0
        if proc.returncode != 0:
            err_detail = (proc.stderr or proc.stdout).strip()[:1000]
            raise RunnerError(f"gemini exited with code {proc.returncode}: {err_detail}")

        return parse_decision(
            proc.stdout,
            runner_name=self.config.name,
            model=self.config.model or "gemini-default",
            duration_seconds=duration,
        )
