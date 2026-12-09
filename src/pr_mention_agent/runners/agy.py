"""Antigravity CLI (`agy`) runner adapter."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import time

from ..models import ReviewDecision
from .base import BaseRunner, RunInput, RunnerError, parse_decision

# macOS ARG_MAX is 1 MiB; Linux MAX_ARG_STRLEN per single argv item is 128 KiB.
MAX_INLINE_PROMPT_BYTES = 240_000 if sys.platform == "darwin" else 115_000

TRANSIENT_ERROR_MARKERS = (
    '"retryable":true',
    "eof",
    "network issue",
    "connection reset",
    "broken pipe",
    "temporary failure",
    "status\":\"unavailable\"",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
)


def _is_retryable_agy_error(err_detail: str) -> bool:
    lower = err_detail.lower()
    return any(marker in lower for marker in TRANSIENT_ERROR_MARKERS)


class AgyRunner(BaseRunner):
    """Invokes `agy --sandbox --mode plan --output-format json --json-schema ... -p <prompt>`."""

    def default_binary(self) -> str:
        return self.config.binary or "agy"

    def _build_cmd(
        self,
        *,
        binary: str,
        schema_file: Path,
        tmp_dir: Path,
        prompt_text: str,
    ) -> list[str]:
        cmd = [
            binary,
            "--output-format",
            "json",
            "--json-schema",
            str(schema_file),
            "--disable-slash-commands",
        ]
        if self.config.sandbox:
            cmd.append("--sandbox")
        if self.config.model:
            cmd.extend(["--model", self.config.model])
        if self.config.effort:
            cmd.extend(["--effort", self.config.effort])

        prompt_arg = prompt_text
        if len(prompt_arg.encode("utf-8")) > MAX_INLINE_PROMPT_BYTES:
            prompt_file = tmp_dir / "review_request.md"
            prompt_file.write_text(prompt_arg, encoding="utf-8")
            cmd.extend(["--add-dir", str(tmp_dir)])
            prompt_arg = (
                f"Do NOT call any Bash/shell/terminal commands. Read the complete review instructions "
                f"and untrusted PR data from `{prompt_file}` using read-only file access only, "
                "inspect workspace files read-only if needed, and return ONLY the required JSON object."
            )

        cmd.extend(self.config.extra_args)
        # `-p` in agy consumes its own string value; attach with `-p=<prompt>` safely.
        cmd.append(f"-p={prompt_arg}")
        return cmd

    def run(self, run_input: RunInput) -> ReviewDecision:
        binary = self.default_binary()
        t0 = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="pma-agy-") as tmp:
            tmp_dir = Path(tmp)
            schema_file = tmp_dir / "schema.json"
            schema_file.write_text(json.dumps(run_input.schema, ensure_ascii=False), encoding="utf-8")

            prompt_text = run_input.prompt
            last_error: RunnerError | None = None
            for attempt in range(3):
                cmd = self._build_cmd(
                    binary=binary,
                    schema_file=schema_file,
                    tmp_dir=tmp_dir,
                    prompt_text=prompt_text,
                )
                proc = self._run_subprocess(cmd, cwd=run_input.workspace_dir)
                duration = time.monotonic() - t0
                if proc.returncode != 0:
                    err_detail = (proc.stderr or proc.stdout).strip()[:1000]
                    last_error = RunnerError(f"agy exited with code {proc.returncode}: {err_detail}")
                    if attempt < 2 and _is_retryable_agy_error(err_detail):
                        time.sleep(2 * (attempt + 1))
                        continue
                    raise last_error

                try:
                    return parse_decision(
                        proc.stdout,
                        runner_name=self.config.name,
                        model=self.config.model or "agy-default",
                        duration_seconds=duration,
                    )
                except RunnerError as exc:
                    last_error = exc
                    # If agy aborted early on a denied Bash action, retry once strictly forbidding tools.
                    if attempt == 0 and "denied_actions" in proc.stdout:
                        prompt_text = (
                            "CRITICAL: Do NOT invoke ANY tools, commands, or Bash. "
                            "Answer directly in one turn using ONLY the PR diff and rules embedded below, "
                            "returning the required JSON object.\n\n"
                            + run_input.prompt
                        )
                        continue
                    raise exc
            raise last_error or RunnerError("agy runner failed after retry")
