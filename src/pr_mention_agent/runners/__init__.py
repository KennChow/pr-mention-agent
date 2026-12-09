"""Multi-agent runner factory and registry."""

from __future__ import annotations

from ..config import AgentConfig
from .agy import AgyRunner
from .base import BaseRunner, RunInput, RunnerError
from .claude import ClaudeRunner
from .codex import CodexRunner
from .custom import CustomRunner
from .gemini import GeminiRunner
from .http_api import HttpApiRunner

RUNNER_CLASSES: dict[str, type[BaseRunner]] = {
    "agy": AgyRunner,
    "claude": ClaudeRunner,
    "codex": CodexRunner,
    "gemini": GeminiRunner,
    "http_openai": HttpApiRunner,
    "http_anthropic": HttpApiRunner,
    "custom": CustomRunner,
}


def create_runner(config: AgentConfig) -> BaseRunner:
    cls = RUNNER_CLASSES.get(config.type)
    if cls is None:
        raise RunnerError(f"Unsupported agent type: {config.type}")
    return cls(config)


__all__ = [
    "BaseRunner",
    "RunInput",
    "RunnerError",
    "create_runner",
    "RUNNER_CLASSES",
]
