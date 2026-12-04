"""Executor and main-agent model for an OpenAI-compatible API profile."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from tar_lab.agents.roles import render_prompt
from tar_lab.core.workorder import Attempt, EventSink, Usage, WorkResult
from tar_lab.integrations.cli_agents.codex import _read_report
from tar_lab.integrations.cli_agents.devin import _json_answer
from tar_lab.integrations.cli_agents.process import run_supervised, tail

from .client import chat
from .config import ApiConfig, Profile


@dataclass
class ApiExecutor:
    profile: Profile
    config_path: Path | None = None
    name: str = ""
    supports_resume: bool = False  # an interrupted order is redone from the workspace
    model: str = field(init=False)

    def __post_init__(self) -> None:
        self.name = self.name or self.profile.executor
        self.model = self.profile.model

    def unavailable(self) -> str | None:
        return self.profile.problem()

    def cost(self, usage: Usage) -> float | None:
        if self.profile.price is None:
            return None
        return self.profile.cost(usage.input_tokens, usage.cached_input_tokens,
                                 usage.output_tokens)

    def run(self, attempt: Attempt, emit: EventSink) -> WorkResult:
        d = attempt.attempt_dir.resolve()
        d.mkdir(parents=True, exist_ok=True)
        (d / "last_message.json").unlink(missing_ok=True)
        (d / "prompt.md").write_text(render_prompt(
            attempt.order, mcp_servers=list(attempt.mcp_servers)), encoding="utf-8")
        (d / "request.json").write_text(json.dumps({
            "profile": self.profile.name,
            "config": str(self.config_path or ApiConfig.load().path),
            "workspace": str(attempt.workspace.resolve()),
            "timeout": attempt.timeout_seconds,
            "mcp_servers": {n: asdict(s) for n, s in attempt.mcp_servers.items()},
        }, indent=2))
        # The attempt directory identifies the session, so usage of a killed attempt can
        # still be booked from its usage.json (``session_usage``).
        emit("order.session", {"session_id": str(d)})
        state = {"usage": Usage()}

        def on_line(line: str) -> None:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            if isinstance(event, dict) and event.get("type") == "usage":
                state["usage"] = Usage(**event["usage"])

        outcome = run_supervised(
            [sys.executable, "-m", "tar_lab.integrations.api.agent", str(d)],
            cwd=attempt.workspace, stdin_path=None, stdout_path=d / "events.jsonl",
            stderr_path=d / "stderr.log", timeout=attempt.timeout_seconds, emit=emit,
            on_line=on_line)
        usage = state["usage"]
        common: dict[str, Any] = {"usage": usage, "session_id": str(d),
                                  "wall_seconds": round(outcome.wall_seconds, 1),
                                  "cost_usd": self.cost(usage)}
        if outcome.timed_out:
            return WorkResult("limit_exceeded", "Stopped at the wall-time limit.", **common)
        report = _read_report(d / "last_message.json")
        if report is None:
            error = tail(d / "stderr.log") or f"exit code {outcome.returncode}"
            return WorkResult("crashed", f"No final report from {self.name}.", error=error,
                              **common)
        return WorkResult(report["status"], report["summary"],
                          tuple(map(str, report["deliverables"])),
                          tuple(map(str, report["sources"])), **common)

    def session_usage(self, session_id: str) -> Usage | None:
        try:
            return Usage(**json.loads((Path(session_id) / "usage.json").read_text()))
        except (OSError, ValueError, TypeError):
            return None

    def ask(self, prompt: str, schema: dict[str, Any], *, cwd: Path, log_dir: Path,
            timeout: float = 900) -> tuple[dict[str, Any], Usage]:
        """One answer as JSON valid against ``schema``; an invalid one gets a single
        correction turn in the same conversation. ``cwd`` is unused: the model has no
        tools here, everything it needs is in the prompt."""
        del cwd
        log_dir.mkdir(parents=True, exist_ok=True)
        text = (f"{prompt}\n\nAnswer with exactly one JSON object that validates against this "
                f"JSON Schema, and nothing else:\n```json\n{json.dumps(schema)}\n```\n")
        formats: dict[str, dict[str, Any]] = {
            "json_schema": {"type": "json_schema",
                            "json_schema": {"name": "answer", "schema": schema,
                                            "strict": True}},
            "json_object": {"type": "json_object"},
        }
        fmt = formats.get(self.profile.json_mode)
        messages: list[dict[str, Any]] = [{"role": "user", "content": text}]
        total, problem = Usage(), ""
        for turn in (1, 2):
            (log_dir / f"prompt-{turn}.md").write_text(messages[-1]["content"],
                                                       encoding="utf-8")
            message, usage = chat(self.profile, messages, response_format=fmt,
                                  timeout=timeout)
            total = total + usage
            content = message.get("content") or ""
            (log_dir / f"answer-{turn}.txt").write_text(content, encoding="utf-8")
            (log_dir / "usage.json").write_text(json.dumps(asdict(total)))
            answer, problem = _json_answer(content, schema)
            if answer is not None:
                return answer, total
            messages += [{"role": "assistant", "content": content},
                         {"role": "user", "content": (
                             f"Your answer was not valid: {problem}\nReply again with only "
                             "the JSON object, valid against the schema given before.")}]
        raise RuntimeError(f"{self.name} gave no valid JSON answer: {problem}")

    def probe(self) -> str | None:
        """One minimal request; None when the service answers."""
        try:
            chat(self.profile, [{"role": "user", "content": "Reply with: ok"}], timeout=60)
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            return str(exc)
        return None


def executors(config: ApiConfig | None = None) -> dict[str, ApiExecutor]:
    """``api:<profile>`` for every profile, plus ``api`` for the default one."""
    config = config or ApiConfig.load()
    found: dict[str, ApiExecutor] = {
        p.executor: ApiExecutor(p, config.path) for p in config.profiles.values()}
    if config.default:
        found["api"] = found[config.profiles[config.default].executor]
    return found
