"""One request to Claude for the backtest's assistant, streamed. The only file of the backtest
that imports the Anthropic SDK; tests pass a fake in place of `AiClient`.

The SDK takes the key from the environment itself; only the presence of the variable is checked.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from tickr.backtest.errors import BacktestRefused
from tickr.backtest.rules.settings import AI_KEY_VARIABLE, AiSettings


class Stopped(Exception):
    """The person ended the question while the model was writing."""


@dataclass(frozen=True)
class Call:
    id: str
    name: str
    input: Any


@dataclass(frozen=True)
class Usage:
    input: int
    output: int
    cache_write: int
    cache_read: int


@dataclass(frozen=True)
class Reply:
    content: Any
    """The blocks as they came: sent back unchanged with the results of the tools."""
    text: str
    calls: tuple[Call, ...]
    stop: str
    usage: Usage


class AiClient(Protocol):
    def send(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
             use_tools: bool, on_text: Callable[[str], None],
             stopped: Callable[[], bool]) -> Reply: ...


class AnthropicAi:
    def __init__(self, settings: AiSettings, environ: Mapping[str, str] | None = None,
                 sdk: Any = None) -> None:
        environ = os.environ if environ is None else environ
        if not environ.get(AI_KEY_VARIABLE):
            raise BacktestRefused("ai_key_missing")
        if sdk is None:
            try:
                import anthropic as sdk
            except ImportError as exc:
                raise BacktestRefused("ai_sdk_missing") from exc
        self.settings, self.sdk = settings, sdk
        self.client = sdk.Anthropic(timeout=float(settings.ai_request_seconds))

    def send(self, system: str, tools: list[dict[str, Any]], messages: list[dict[str, Any]],
             use_tools: bool, on_text: Callable[[str], None],
             stopped: Callable[[], bool]) -> Reply:
        sdk, text = self.sdk, ""
        try:
            with self.client.messages.stream(
                model=self.settings.ai_model, max_tokens=self.settings.ai_output_tokens,
                output_config={"effort": self.settings.ai_effort},
                cache_control={"type": "ephemeral"}, system=system, tools=tools,
                tool_choice={"type": "auto" if use_tools else "none"}, messages=messages,
            ) as stream:
                for event in stream:
                    if stopped():
                        raise Stopped
                    if event.type == "text":
                        text += event.text
                        on_text(text)
                message = stream.get_final_message()
        except (sdk.AuthenticationError, sdk.PermissionDeniedError) as exc:
            raise BacktestRefused("ai_key_refused") from exc
        except sdk.RateLimitError as exc:
            raise BacktestRefused("ai_busy_there") from exc
        except sdk.APIStatusError as exc:
            raise BacktestRefused("ai_error", str(exc.status_code)) from exc
        except (sdk.APIConnectionError, ValueError) as exc:  # ValueError: a cut-off tool input
            raise BacktestRefused("ai_unreachable", type(exc).__name__) from exc
        u = message.usage
        return Reply(
            message.content, "\n\n".join(b.text for b in message.content if b.type == "text"),
            tuple(Call(b.id, b.name, b.input) for b in message.content if b.type == "tool_use"),
            message.stop_reason,
            Usage(u.input_tokens, u.output_tokens, u.cache_creation_input_tokens or 0,
                  u.cache_read_input_tokens or 0))
