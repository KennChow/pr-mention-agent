"""Base runner abstraction and structured JSON decision parser."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any

from ..config import AgentConfig
from ..models import InlineFinding, ReviewDecision


class RunnerError(RuntimeError):
    """Raised when an Agent runner fails to execute or produce a valid decision."""


@dataclass
class RunInput:
    prompt: str
    schema: dict[str, Any]
    workspace_dir: Path | None
    repo: str
    pr_number: int
    target_user: str


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Best-effort extraction of a JSON object from raw stdout / markdown-fenced output."""
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    # 1. Direct parse
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Markdown ```json ... ``` fence
    for match in re.finditer(r"```(?:json)?\s*\n(.*?)\n```", cleaned, flags=re.DOTALL | re.IGNORECASE):
        candidate = match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # 3. Balanced brace scan from the last '{' backwards or first '{' forwards
    decoder = json.JSONDecoder()
    idx = 0
    best: dict[str, Any] | None = None
    while idx < len(cleaned):
        pos = cleaned.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, pos)
            if isinstance(obj, dict):
                if "response_mode" in obj or "structured_output" in obj:
                    return obj
                best = obj
            idx = max(pos + 1, end)
        except json.JSONDecodeError:
            idx = pos + 1
    return best


def _looks_like_decision(obj: dict[str, Any]) -> bool:
    if not isinstance(obj, dict):
        return False
    mode = str(obj.get("response_mode") or "").strip().lower()
    if mode in {"pr_review", "comment_reply", "skip"}:
        return True
    return "summary" in obj and "inline_comments" in obj


def unwrap_envelope(obj: dict[str, Any]) -> dict[str, Any]:
    """Unwrap CLI envelopes such as `agy` (`structured_output`/`response`) or `claude` (`structured_output`/`result`)."""
    if _looks_like_decision(obj):
        return obj
    for key in ("structured_output", "output", "data"):
        inner = obj.get(key)
        if isinstance(inner, dict) and _looks_like_decision(inner):
            return inner
        if isinstance(inner, str):
            parsed = extract_json_object(inner)
            if parsed and _looks_like_decision(parsed):
                return parsed
    for key in ("result", "response", "text", "content", "message"):
        inner = obj.get(key)
        if isinstance(inner, dict) and _looks_like_decision(inner):
            return inner
        if isinstance(inner, str):
            parsed = extract_json_object(inner)
            if parsed:
                unwrapped = unwrap_envelope(parsed)
                if _looks_like_decision(unwrapped):
                    return unwrapped
    return obj


def parse_decision(
    raw_text: str,
    *,
    runner_name: str,
    model: str = "",
    duration_seconds: float = 0.0,
) -> ReviewDecision:
    """Parse raw Agent output (envelope or direct JSON) into a validated ReviewDecision."""
    obj = extract_json_object(raw_text)
    if obj is None:
        # Fallback: if a custom CLI returned plain markdown instead of JSON, treat it as a review summary.
        stripped = (raw_text or "").strip()
        if not stripped:
            raise RunnerError(f"Runner '{runner_name}' returned empty output")
        return ReviewDecision(
            response_mode="pr_review",
            summary=stripped,
            raw_output=raw_text,
            runner_name=runner_name,
            model=model,
            duration_seconds=duration_seconds,
            metadata={"parsed_as": "plain_markdown_fallback"},
        )

    # Surface explicit CLI envelope errors cleanly instead of reporting empty response_mode.
    env_status = str(obj.get("status") or "").strip().upper()
    if env_status in {"ERROR", "FAILED", "FAILURE", "CANCELLED", "TIMEOUT"} or obj.get("is_error") is True:
        err_msg = str(obj.get("error") or obj.get("message") or obj.get("result") or env_status).strip()
        raise RunnerError(f"Runner '{runner_name}' failed ({env_status or 'error'}): {err_msg[:400]}")

    payload = unwrap_envelope(obj)
    mode = str(payload.get("response_mode") or "").strip().lower()
    if mode not in {"pr_review", "comment_reply", "skip"}:
        denied = obj.get("denied_actions")
        if isinstance(denied, list) and denied:
            names = [
                str(d.get("display_name") or d.get("action") or d) if isinstance(d, dict) else str(d)
                for d in denied
            ]
            raise RunnerError(
                f"Runner '{runner_name}' aborted due to denied non-interactive action(s): {', '.join(names)}"
            )
        # Check if either payload or top-level envelope contains plain Markdown review text.
        fallback_text = ""
        for source in (payload, obj):
            for k in ("summary", "result", "response", "text", "content"):
                val = source.get(k)
                if isinstance(val, str) and val.strip():
                    fallback_text = val.strip()
                    break
            if fallback_text:
                break
        if not fallback_text:
            keys_preview = sorted(str(k) for k in obj.keys())
            snippet = " ".join((raw_text or "").splitlines())[:280]
            raise RunnerError(
                f"Runner '{runner_name}' returned invalid response_mode '{mode}' "
                f"(envelope keys={keys_preview}, raw='{snippet}')"
            )
        return ReviewDecision(
            response_mode="pr_review",
            summary=fallback_text,
            raw_output=raw_text,
            runner_name=runner_name,
            model=model,
            duration_seconds=duration_seconds,
            metadata={"parsed_as": "envelope_text_fallback"},
        )

    summary = str(payload.get("summary") or "").strip()
    skip_reason = str(payload.get("skip_reason") or "").strip()
    findings: list[InlineFinding] = []
    raw_inline = payload.get("inline_comments")
    if isinstance(raw_inline, list):
        for item in raw_inline:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            body = str(item.get("body") or "").strip()
            try:
                line = int(item.get("line") or 0)
            except (TypeError, ValueError):
                line = 0
            if not path or not body or line < 1:
                continue
            try:
                start_val = int(item.get("start_line") or 0)
            except (TypeError, ValueError):
                start_val = 0
            side_raw = str(item.get("side") or "RIGHT").upper()
            side = "LEFT" if side_raw == "LEFT" else "RIGHT"
            severity = str(item.get("severity") or "medium").lower()
            if severity not in {"critical", "high", "medium", "low"}:
                severity = "medium"
            findings.append(
                InlineFinding(
                    path=path,
                    line=line,
                    start_line=start_val if start_val >= 1 else None,
                    side=side,  # type: ignore[arg-type]
                    severity=severity,
                    dimension=str(item.get("dimension") or "").strip(),
                    body=body,
                )
            )

    if mode != "skip" and not summary and not findings:
        raise RunnerError(f"Runner '{runner_name}' returned mode='{mode}' with empty summary and no findings")

    meta: dict[str, Any] = {}
    if isinstance(obj, dict):
        for k in ("conversation_id", "session_id", "usage", "total_cost_usd"):
            if k in obj:
                meta[k] = obj[k]

    return ReviewDecision(
        response_mode=mode,  # type: ignore[arg-type]
        summary=summary,
        skip_reason=skip_reason,
        inline_comments=findings,
        raw_output=raw_text,
        runner_name=runner_name,
        model=model,
        duration_seconds=duration_seconds,
        metadata=meta,
    )


class BaseRunner(ABC):
    """Abstract interface for all Agent CLI / HTTP / custom runners."""

    def __init__(self, config: AgentConfig) -> None:
        self.config = config

    def build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(self.config.env)
        return env

    def _run_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Path | None,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=self.config.timeout_seconds,
                env=self.build_env(),
                check=False,
            )
        except FileNotFoundError as exc:
            raise RunnerError(f"Agent binary not found: {cmd[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RunnerError(
                f"Agent '{self.config.name}' timed out after {self.config.timeout_seconds}s"
            ) from exc

    def check_available(self) -> tuple[bool, str]:
        binary = self.default_binary()
        if not binary:
            return True, "ok"
        resolved = shutil.which(binary)
        if resolved:
            return True, resolved
        return False, f"binary '{binary}' not found in PATH"

    def default_binary(self) -> str:
        return self.config.binary

    @abstractmethod
    def run(self, run_input: RunInput) -> ReviewDecision:
        """Execute the Agent and return a parsed ReviewDecision."""
