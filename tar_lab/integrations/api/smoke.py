"""``tarlab api smoke``: check one profile against the real service before a project uses it.

Three small calls, each one the platform depends on: a plain reply, a JSON answer validated
against a schema (through the same ``ask`` the main agent uses, so a rejected ``json_mode``
steps down here first), and a two-turn tool call (a model that needs its reasoning sent back
fails on the second turn). Every call must report token usage, or its spend cannot be counted.
Costs a few cents at most; prints no key.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tar_lab.core.workorder import Usage

from .client import ApiError
from .conversation import json_mode, open_conversation
from .executor import ApiExecutor

ADD_TOOL = {"name": "add", "description": "Add two integers and return the sum.",
            "parameters": {"type": "object", "required": ["a", "b"], "additionalProperties": False,
                           "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}}}}
ANSWER_SCHEMA = {"type": "object", "required": ["product", "confidence"],
                 "additionalProperties": False,
                 "properties": {"product": {"type": "integer"},
                                "confidence": {"type": "string", "enum": ["low", "high"]}}}


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    usage: Usage

    def line(self, executor: ApiExecutor) -> str:
        cost = executor.cost(self.usage)
        spend = f"${cost:.4f}" if cost is not None else "unpriced"
        return (f"{'ok' if self.ok else 'FAIL':<6}{self.name}: {self.detail} "
                f"[in {self.usage.input_tokens}, cached {self.usage.cached_input_tokens}, "
                f"out {self.usage.output_tokens}; {spend}]")


def _usage_problem(usage: Usage) -> str:
    return "" if usage.input_tokens and usage.output_tokens else \
        "; the service reported no token usage, so spend cannot be counted"


def _plain(executor: ApiExecutor) -> Check:
    conversation = open_conversation(executor.profile)
    conversation.user("Reply with exactly: ok")
    turn = conversation.send(timeout=120)
    problem = _usage_problem(turn.usage)
    return Check("reply", not problem, f"answered {turn.text.strip()[:40]!r}{problem}",
                 turn.usage)


def _json(executor: ApiExecutor) -> Check:
    with tempfile.TemporaryDirectory() as tmp:
        answer, usage = executor.ask(
            "What is 17 times 3? Say how confident you are.", ANSWER_SCHEMA,
            cwd=Path(tmp), log_dir=Path(tmp) / "log", timeout=180)
        turns = len(list((Path(tmp) / "log").glob("answer-*.txt")))
    mode = json_mode(executor.profile)
    stepped = "" if mode == executor.profile.json_mode else \
        f" (configured {executor.profile.json_mode}, service rejected it)"
    problem = ("" if answer.get("product") == 51 else "; wrong product") + _usage_problem(usage)
    return Check("json", not problem,
                 f"valid answer after {turns} turn(s), json_mode {mode}{stepped}{problem}", usage)


def _tools(executor: ApiExecutor) -> Check:
    conversation = open_conversation(executor.profile)
    conversation.user("Use the add tool to compute 1234 + 5678; do not add them yourself. "
                      "Then state the sum.")
    total, called, text = Usage(), 0, ""
    for step in range(4):
        try:
            turn = conversation.send(tools=[ADD_TOOL], timeout=180)
        except ApiError as exc:
            hint = " (try replay_reasoning = true)" if step and "reasoning" in str(exc).lower() \
                and not executor.profile.replay_reasoning else ""
            return Check("tools", False, f"turn {step + 1} failed: {exc}{hint}", total)
        total = total + turn.usage
        text = turn.text
        if not turn.calls:
            break
        for call in turn.calls:
            called += 1
            try:
                args: Any = json.loads(call.arguments)
                output = str(int(args["a"]) + int(args["b"]))
            except (ValueError, KeyError, TypeError):
                output = "error: arguments must be JSON with integers a and b"
            conversation.tool_result(call, output)
    problem = ("" if called else "; the model never called the tool") + \
        ("" if "6912" in text.replace(",", "") else "; final answer lacks 6912") + \
        _usage_problem(total)
    return Check("tools", not problem, f"{called} tool call(s), answer {text.strip()[:60]!r}"
                 f"{problem}", total)


def run(executor: ApiExecutor) -> list[Check]:
    checks = []
    for check in (_plain, _json, _tools):
        try:
            checks.append(check(executor))
        except Exception as exc:  # noqa: BLE001 - reported, the remaining checks still run
            checks.append(Check(check.__name__.strip("_").replace("plain", "reply"), False,
                                str(exc)[:500], Usage()))
    return checks
