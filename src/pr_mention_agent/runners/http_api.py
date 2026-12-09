"""Zero-dependency HTTP LLM runners (OpenAI-compatible & Anthropic Messages API)."""

from __future__ import annotations

import json
import os
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..models import ReviewDecision
from .base import BaseRunner, RunInput, RunnerError, parse_decision


class HttpApiRunner(BaseRunner):
    """Supports `http_openai` (OpenAI/DeepSeek/vLLM/Ollama) and `http_anthropic`."""

    def default_binary(self) -> str:
        return ""

    def check_available(self) -> tuple[bool, str]:
        if not self.config.model:
            return False, f"agents.{self.config.name}.model is required"
        if self.config.api_key_env and not os.environ.get(self.config.api_key_env, "").strip():
            return False, f"env var '{self.config.api_key_env}' is not set"
        return True, self.config.base_url or ("https://api.anthropic.com" if self.config.type == "http_anthropic" else "https://api.openai.com/v1")

    def run(self, run_input: RunInput) -> ReviewDecision:
        if not self.config.model:
            raise RunnerError(f"agents.{self.config.name}.model is required")
        api_key = os.environ.get(self.config.api_key_env, "").strip() if self.config.api_key_env else ""
        if self.config.api_key_env and not api_key:
            raise RunnerError(f"API key env '{self.config.api_key_env}' is empty")

        schema_instruction = (
            "\n\nReturn ONLY one valid JSON object conforming strictly to this JSON Schema:\n"
            + json.dumps(run_input.schema, ensure_ascii=False)
        )
        full_prompt = run_input.prompt + schema_instruction

        t0 = time.monotonic()
        if self.config.type == "http_anthropic":
            raw_content = self._call_anthropic(full_prompt, api_key)
        else:
            raw_content = self._call_openai(full_prompt, api_key)
        duration = time.monotonic() - t0

        return parse_decision(
            raw_content,
            runner_name=self.config.name,
            model=self.config.model,
            duration_seconds=duration,
        )

    def _call_openai(self, prompt: str, api_key: str) -> str:
        base = (self.config.base_url or "https://api.openai.com/v1").rstrip("/")
        url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": [
                {"role": "system", "content": "You are a strict, factual code review assistant. Respond with valid JSON only."},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "max_tokens": self.config.max_tokens,
        }
        data = self._post_json(url, headers, body)
        choices = data.get("choices") or []
        if not choices:
            raise RunnerError(f"OpenAI-compatible endpoint returned no choices: {data}")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if not isinstance(content, str):
            raise RunnerError(f"Unexpected message content from endpoint: {msg}")
        return content

    def _call_anthropic(self, prompt: str, api_key: str) -> str:
        base = (self.config.base_url or "https://api.anthropic.com").rstrip("/")
        url = base if base.endswith("/v1/messages") else f"{base}/v1/messages"
        headers = {
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        body: dict[str, Any] = {
            "model": self.config.model,
            "max_tokens": self.config.max_tokens,
            "system": "You are a strict, factual code review assistant. Respond with valid JSON only.",
            "messages": [{"role": "user", "content": prompt}],
        }
        data = self._post_json(url, headers, body)
        blocks = data.get("content") or []
        texts = [str(b.get("text", "")) for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        if not texts:
            raise RunnerError(f"Anthropic endpoint returned no text content: {data}")
        return "\n".join(texts)

    def _post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any]) -> dict[str, Any]:
        req = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(req, timeout=self.config.timeout_seconds) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")[:800]
            raise RunnerError(f"HTTP {err.code} from {url}: {detail}") from err
        except URLError as err:
            raise RunnerError(f"Network error calling {url}: {err.reason}") from err
