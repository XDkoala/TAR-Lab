"""A conversation with a model over either wire format, so callers need not care which.

- ``chat``: Chat Completions (``/chat/completions``), what most OpenAI-compatible services
  (DeepSeek, Qwen, MaaS, ...) offer. The whole history is sent every turn.
- ``responses``: OpenAI's Responses API (``/responses``), needed by models that cannot
  combine reasoning with tools on Chat Completions (e.g. ``gpt-6.2-sol``). Turns chain with
  ``previous_response_id``, so only new input is sent; reasoning carries over server-side.

Tools are given in a neutral form ``{"name", "description", "parameters"}``.

A service that rejects the profile's ``json_mode`` (HTTP 400 naming the response format) is
retried one step down, ``json_schema`` -> ``json_object`` -> ``none``, and the step is kept
for the rest of the process. The schema is still enforced by the caller's validation.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from tar_lab.core.workorder import Usage

from .client import ApiError, chat, post, usage_of
from .config import Profile


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON text, as the model wrote it


@dataclass(frozen=True)
class Turn:
    text: str
    calls: tuple[ToolCall, ...]
    usage: Usage


class Conversation(Protocol):
    def user(self, text: str) -> None: ...

    def tool_result(self, call: ToolCall, output: str) -> None: ...

    def send(self, *, tools: Sequence[dict[str, Any]] = (),
             schema: dict[str, Any] | None = None, timeout: float | None = None) -> Turn:
        """One model turn. ``schema``: the answer must be JSON (strict when the profile's
        ``json_mode`` is ``json_schema``)."""
        ...


JSON_STEPS = {"json_schema": "json_object", "json_object": "none"}
_effective_mode: dict[str, str] = {}


def json_mode(profile: Profile) -> str:
    """The JSON mode in use for ``profile`` (lower than configured after a step down)."""
    return _effective_mode.get(profile.executor, profile.json_mode)


def _with_json_fallback(profile: Profile, schema: dict[str, Any] | None,
                        request: Callable[[str], Any]) -> Any:
    while True:
        mode = json_mode(profile)
        try:
            return request(mode)
        except ApiError as exc:
            text = str(exc).lower()
            lower = JSON_STEPS.get(mode)
            if schema is None or lower is None or "http 400" not in text or not any(
                    w in text for w in ("response_format", "json", "schema", "text.format")):
                raise
            print(f"{profile.executor}: service rejected json_mode={mode}; using {lower}",
                  file=sys.stderr)
            _effective_mode[profile.executor] = lower


def open_conversation(profile: Profile) -> Conversation:
    return ResponsesConversation(profile) if profile.wire == "responses" else \
        ChatConversation(profile)


@dataclass
class ChatConversation:
    profile: Profile
    messages: list[dict[str, Any]] = field(default_factory=list)

    def user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    def tool_result(self, call: ToolCall, output: str) -> None:
        self.messages.append({"role": "tool", "tool_call_id": call.id, "content": output})

    def send(self, *, tools: Sequence[dict[str, Any]] = (),
             schema: dict[str, Any] | None = None, timeout: float | None = None) -> Turn:
        def request(mode: str) -> tuple[dict[str, Any], Usage]:
            fmt = None
            if schema is not None and mode == "json_schema":
                fmt = {"type": "json_schema", "json_schema": {
                    "name": "answer", "schema": schema, "strict": self.profile.json_strict}}
            elif schema is not None and mode == "json_object":
                fmt = {"type": "json_object"}
            return chat(self.profile, self.messages,
                        tools=[{"type": "function", "function": dict(t)} for t in tools],
                        response_format=fmt, timeout=timeout)

        message, usage = _with_json_fallback(self.profile, schema, request)
        reply: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
        raw_calls = message.get("tool_calls") or []
        if raw_calls:
            reply["tool_calls"] = raw_calls
        # Reasoning text (reasoning_content) is only sent back when the profile asks for it.
        if self.profile.replay_reasoning and message.get("reasoning_content"):
            reply["reasoning_content"] = message["reasoning_content"]
        self.messages.append(reply)
        calls = tuple(ToolCall(str(c.get("id", "")), str((c.get("function") or {}).get("name", "")),
                               str((c.get("function") or {}).get("arguments") or "{}"))
                      for c in raw_calls)
        return Turn(reply["content"], calls, usage)


@dataclass
class ResponsesConversation:
    profile: Profile
    pending: list[dict[str, Any]] = field(default_factory=list)
    previous: str | None = None

    def user(self, text: str) -> None:
        self.pending.append({"role": "user", "content": text})

    def tool_result(self, call: ToolCall, output: str) -> None:
        self.pending.append({"type": "function_call_output", "call_id": call.id,
                             "output": output})

    def send(self, *, tools: Sequence[dict[str, Any]] = (),
             schema: dict[str, Any] | None = None, timeout: float | None = None) -> Turn:
        body: dict[str, Any] = {"model": self.profile.model, "input": self.pending,
                                **self.profile.extra_body}
        if self.previous:
            body["previous_response_id"] = self.previous
        if tools:
            # Not strict: optional parameters and MCP schemas do not meet strict mode's rules.
            body["tools"] = [{"type": "function", **t, "strict": False} for t in tools]
        if self.profile.max_output_tokens:
            body["max_output_tokens"] = self.profile.max_output_tokens

        def request(mode: str) -> dict[str, Any]:
            body.pop("text", None)
            if schema is not None and mode == "json_schema":
                body["text"] = {"format": {"type": "json_schema", "name": "answer",
                                           "schema": schema, "strict": self.profile.json_strict}}
            elif schema is not None and mode == "json_object":
                body["text"] = {"format": {"type": "json_object"}}
            return post(self.profile, "responses", body, timeout=timeout)

        data = _with_json_fallback(self.profile, schema, request)
        if data.get("status") == "failed" or data.get("error"):
            raise ApiError(f"{self.profile.executor}: response failed: "
                           f"{str(data.get('error'))[:500]}")
        texts, calls = [], []
        for item in data.get("output") or []:
            if item.get("type") == "message":
                texts += [c.get("text", "") for c in item.get("content") or []
                          if c.get("type") == "output_text"]
            elif item.get("type") == "function_call":
                calls.append(ToolCall(str(item.get("call_id", "")), str(item.get("name", "")),
                                      str(item.get("arguments") or "{}")))
        if data.get("status") == "incomplete" and not texts and not calls:
            reason = (data.get("incomplete_details") or {}).get("reason", "unknown")
            raise ApiError(f"{self.profile.executor}: response incomplete ({reason})")
        self.previous = str(data.get("id") or "") or None
        self.pending = []
        return Turn("".join(texts), tuple(calls), usage_of(data.get("usage") or {}))
