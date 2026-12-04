"""A conversation with a model over either wire format, so callers need not care which.

- ``chat``: Chat Completions (``/chat/completions``), what most OpenAI-compatible services
  (DeepSeek, Qwen, MaaS, ...) offer. The whole history is sent every turn.
- ``responses``: OpenAI's Responses API (``/responses``), needed by models that cannot
  combine reasoning with tools on Chat Completions (e.g. ``gpt-6.2-sol``). Turns chain with
  ``previous_response_id``, so only new input is sent; reasoning carries over server-side.

Tools are given in a neutral form ``{"name", "description", "parameters"}``.
"""

from __future__ import annotations

from collections.abc import Sequence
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
        fmt = None
        if schema is not None and self.profile.json_mode == "json_schema":
            fmt = {"type": "json_schema",
                   "json_schema": {"name": "answer", "schema": schema, "strict": True}}
        elif schema is not None and self.profile.json_mode == "json_object":
            fmt = {"type": "json_object"}
        message, usage = chat(self.profile, self.messages,
                              tools=[{"type": "function", "function": dict(t)} for t in tools],
                              response_format=fmt, timeout=timeout)
        # Reasoning text some services return (e.g. reasoning_content) is not sent back.
        reply: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
        raw_calls = message.get("tool_calls") or []
        if raw_calls:
            reply["tool_calls"] = raw_calls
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
        if schema is not None and self.profile.json_mode == "json_schema":
            body["text"] = {"format": {"type": "json_schema", "name": "answer",
                                       "schema": schema, "strict": True}}
        elif schema is not None and self.profile.json_mode == "json_object":
            body["text"] = {"format": {"type": "json_object"}}
        if self.profile.max_output_tokens:
            body["max_output_tokens"] = self.profile.max_output_tokens
        data = post(self.profile, "responses", body, timeout=timeout)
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
