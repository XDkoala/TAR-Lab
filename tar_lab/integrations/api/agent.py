"""The API executor's agent loop, run as ``python -m tar_lab.integrations.api.agent DIR``.

It runs in its own process so the kernel treats it like the CLI agents: one process group
to time out or cancel, a pid to find after a crash. ``DIR`` is the attempt directory with
``request.json`` (no secrets) and ``prompt.md``. The loop writes:

- ``last_message.json``: the final report (same schema as the other executors);
- ``tools.jsonl``: every tool call with its permission decision and outcome;
- ``transcript.jsonl``: the conversation; ``usage.json``: cumulative token usage;
- stdout: ``{"type": "usage" | "tool" | "note", ...}`` lines for the executor.

The key is read from the environment or the profile's key file and never written anywhere.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import jsonschema

from tar_lab.core.workorder import RESULT_SCHEMA, Usage
from tar_lab.integrations.cli_agents.devin import extract_report

from .client import ApiError, chat
from .config import ApiConfig, Profile
from .policy import Policy

MAX_TOOL_OUTPUT = 20_000
MAX_NUDGES = 3
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL", re.IGNORECASE)


def _fn(name: str, description: str, properties: dict[str, Any],
        required: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


_S = {"type": "string"}
BUILTIN_TOOLS = [
    _fn("read_file", "Read a text file in the workspace (optionally a line range).",
        {"path": _S, "offset": {"type": "integer", "description": "first line, 1-based"},
         "limit": {"type": "integer", "description": "number of lines"}}, ["path"]),
    _fn("write_file", "Create or overwrite a file in the workspace.",
        {"path": _S, "content": _S}, ["path", "content"]),
    _fn("edit_file", "Replace one exact, unique occurrence of `old` with `new` in a file.",
        {"path": _S, "old": _S, "new": _S}, ["path", "old", "new"]),
    _fn("list_dir", "List a workspace directory.", {"path": _S}, []),
    _fn("run_command", (
        "Run one program in the workspace without a shell (no pipes, redirections or &&; "
        "write intermediate output to files). Only allowed programs run."),
        {"command": _S, "cwd": _S, "timeout_seconds": {"type": "integer"}}, ["command"]),
    _fn("submit_report", "Finish the work order with the final report.",
        RESULT_SCHEMA["properties"], list(RESULT_SCHEMA["required"])),
]

TOOLS_NOTE = """\

## How to act
You work through tool calls: `read_file`, `write_file`, `edit_file`, `list_dir` and
`run_command` (one program per call, no shell) inside the workspace, plus any MCP tools
listed. Paths are relative to the workspace. When done, call `submit_report` once with the
final report instead of replying with JSON."""


@dataclass
class Loop:
    profile: Profile
    policy: Policy
    attempt_dir: Path
    timeout: float
    mcp: dict[str, tuple[Any, str]] = field(default_factory=dict)  # tool -> (client, name)
    mcp_tools: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    start: float = field(default_factory=time.monotonic)

    def _log(self, name: str, record: dict[str, Any]) -> None:
        with (self.attempt_dir / name).open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _say(self, record: dict[str, Any]) -> None:
        print(json.dumps(record, ensure_ascii=False), flush=True)

    def remaining(self) -> float:
        return self.timeout - (time.monotonic() - self.start)

    async def run(self, prompt: str) -> int:
        messages: list[dict[str, Any]] = [{"role": "user", "content": prompt + TOOLS_NOTE}]
        self._log("transcript.jsonl", messages[0])
        tools = [*BUILTIN_TOOLS, *self.mcp_tools]
        half_noted = late_noted = False
        nudges = 0
        for _step in range(self.profile.max_steps):
            elapsed = time.monotonic() - self.start
            if not half_noted and elapsed >= self.timeout / 2:
                half_noted = True
                messages.append(_note("Half of the wall time is used. Prioritize a working "
                                      "deliverable; drop polishing."))
            if not late_noted and self.remaining() < max(60.0, self.timeout * 0.1):
                late_noted = True
                messages.append(_note("Time is almost up: save your work and call "
                                      "`submit_report` now."))
            try:
                message, usage = await anyio.to_thread.run_sync(
                    lambda: chat(self.profile, messages, tools=tools,
                                 timeout=max(30.0, self.remaining())))
            except ApiError as exc:
                print(str(exc), file=sys.stderr, flush=True)
                return 1
            self.usage = self.usage + usage
            (self.attempt_dir / "usage.json").write_text(json.dumps(asdict(self.usage)))
            self._say({"type": "usage", "usage": asdict(self.usage)})
            reply: dict[str, Any] = {"role": "assistant", "content": message.get("content") or ""}
            calls = message.get("tool_calls") or []
            if calls:
                reply["tool_calls"] = calls
            messages.append(reply)
            self._log("transcript.jsonl", reply)
            if not calls:
                report = extract_report(reply["content"])
                if report is not None and self._finish(report) is None:
                    return 0
                nudges += 1
                if nudges > MAX_NUDGES:
                    print("the model stopped without a report", file=sys.stderr, flush=True)
                    return 1
                messages.append(_note("Continue with tool calls, or call `submit_report` "
                                      "if the work order is finished."))
                continue
            for call in calls:
                output, done = await self._call(call)
                tool_msg = {"role": "tool", "tool_call_id": call.get("id", ""),
                            "content": output}
                messages.append(tool_msg)
                self._log("transcript.jsonl", tool_msg)
                if done:
                    return 0
        print(f"step limit ({self.profile.max_steps}) reached without a report",
              file=sys.stderr, flush=True)
        return 1

    def _finish(self, report: dict[str, Any]) -> str | None:
        try:
            jsonschema.validate(report, RESULT_SCHEMA)
        except jsonschema.ValidationError as exc:
            return f"invalid report: {exc.message}"
        (self.attempt_dir / "last_message.json").write_text(
            json.dumps(report, ensure_ascii=False))
        return None

    async def _call(self, call: dict[str, Any]) -> tuple[str, bool]:
        fn = call.get("function") or {}
        name = str(fn.get("name", ""))
        record: dict[str, Any] = {"ts": time.time(), "tool": name}
        try:
            args = json.loads(fn.get("arguments") or "{}")
            if not isinstance(args, dict):
                raise TypeError("arguments must be a JSON object")
        except (TypeError, ValueError) as exc:
            record.update(decision="error", reason=f"bad arguments: {exc}")
            self._log("tools.jsonl", record)
            return f"Error: bad arguments ({exc})", False
        record["args"] = {k: (v[:500] if isinstance(v, str) else v) for k, v in args.items()}
        done = False
        try:
            if name == "submit_report":
                problem = self._finish(args)
                done = problem is None
                output = problem or "Report accepted."
            elif name in self.mcp:
                client, tool = self.mcp[name]
                output = await _mcp_call(client, tool, args)
            else:
                output = await anyio.to_thread.run_sync(lambda: self._builtin(name, args))
            record["decision"] = "allowed"
        except PermissionError as exc:
            record.update(decision="denied", reason=str(exc))
            output = f"Denied: {exc}"
        except Exception as exc:  # noqa: BLE001 - a failing tool is reported to the model
            record.update(decision="allowed", error=f"{type(exc).__name__}: {exc}"[:500])
            output = f"Error: {type(exc).__name__}: {exc}"
        output = _truncate(output)
        record["output_chars"] = len(output)
        self._log("tools.jsonl", record)
        self._say({"type": "tool", "tool": name, "decision": record["decision"]})
        return output, done

    def _builtin(self, name: str, args: dict[str, Any]) -> str:
        if name == "read_file":
            text = self.policy.path(str(args["path"])).read_text(encoding="utf-8",
                                                                  errors="replace")
            lines = text.splitlines(keepends=True)
            first = max(1, int(args.get("offset") or 1))
            limit = int(args.get("limit") or len(lines))
            return "".join(lines[first - 1:first - 1 + limit]) or "(empty)"
        if name == "write_file":
            path = self.policy.path(str(args["path"]))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(args["content"]), encoding="utf-8")
            return f"Wrote {path.relative_to(self.policy.workspace)}."
        if name == "edit_file":
            path = self.policy.path(str(args["path"]))
            text, old = path.read_text(encoding="utf-8"), str(args["old"])
            count = text.count(old)
            if count != 1:
                return f"Error: `old` occurs {count} times; it must occur exactly once."
            path.write_text(text.replace(old, str(args["new"])), encoding="utf-8")
            return "Edited."
        if name == "list_dir":
            path = self.policy.path(str(args.get("path") or "."))
            entries = sorted(path.iterdir())[:500]
            return "\n".join(e.name + ("/" if e.is_dir() else "") for e in entries
                             if e.name != ".git") or "(empty)"
        if name == "run_command":
            return self._run(str(args["command"]), str(args.get("cwd") or "."),
                             args.get("timeout_seconds"))
        raise PermissionError(f"unknown tool {name!r}")

    def _run(self, line: str, cwd: str, timeout: Any) -> str:
        argv = self.policy.command(line)
        limit = max(1.0, min(float(timeout or 600), self.remaining() - 15))
        env = {k: v for k, v in os.environ.items()
               if not SECRET_NAME.search(k) and k != self.profile.key_env}
        try:
            done = subprocess.run(argv, cwd=self.policy.path(cwd), env=env, timeout=limit,
                                  capture_output=True, text=True, errors="replace",
                                  stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired as exc:
            out = _text(exc.stdout) + _text(exc.stderr)
            return f"Timed out after {limit:.0f} s.\n{out}"
        except FileNotFoundError:
            hint = " (try `python3`)" if argv[0] == "python" else ""
            return f"Error: `{argv[0]}` is not installed{hint}."
        return f"exit code {done.returncode}\n{done.stdout}{done.stderr}"


def _text(data: Any) -> str:
    return data.decode(errors="replace") if isinstance(data, bytes) else (data or "")


def _note(text: str) -> dict[str, Any]:
    return {"role": "user", "content": f"[TAR-Lab] {text}"}


def _truncate(text: str) -> str:
    if len(text) <= MAX_TOOL_OUTPUT:
        return text
    head, tail = MAX_TOOL_OUTPUT // 5, MAX_TOOL_OUTPUT * 4 // 5
    return f"{text[:head]}\n[... {len(text) - head - tail} characters cut ...]\n{text[-tail:]}"


def tool_name(server: str, tool: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", f"{server}__{tool}")[:64]


async def _mcp_call(client: Any, tool: str, args: dict[str, Any]) -> str:
    result = await client.call_tool(tool, args)
    parts = [getattr(c, "text", None) or json.dumps(c.model_dump(mode="json"))
             for c in result.content]
    text = "\n".join(parts) or "(no content)"
    return f"Tool error: {text}" if result.is_error else text


async def _connect(stack: AsyncExitStack, loop: Loop, servers: dict[str, Any]) -> None:
    from mcp import Client, StdioServerParameters

    for server, spec in servers.items():
        params = StdioServerParameters(command=spec["command"], args=list(spec["args"]),
                                       env=dict(spec["env"]) or None)
        try:
            client = await stack.enter_async_context(
                Client(params, read_timeout_seconds=float(spec["tool_timeout_seconds"])))
            cursor: str | None = None
            while True:
                page = await client.list_tools(cursor=cursor)
                for t in page.tools:
                    name = tool_name(server, t.name)
                    loop.mcp[name] = (client, t.name)
                    loop.mcp_tools.append(_fn(name, t.description or "",
                                              dict(t.input_schema.get("properties", {})),
                                              list(t.input_schema.get("required", []))))
                cursor = page.next_cursor
                if not cursor:
                    break
        except Exception as exc:  # noqa: BLE001 - work on without a broken server
            loop._say({"type": "note", "text": f"MCP server {server} unavailable: {exc}"})


async def main_async(attempt_dir: Path) -> int:
    request = json.loads((attempt_dir / "request.json").read_text())
    config = ApiConfig.load(Path(request["config"]))
    profile = config.profiles[request["profile"]]
    policy = Policy.build(Path(request["workspace"]), config.allow, config.deny)
    loop = Loop(profile, policy, attempt_dir, float(request["timeout"]))
    prompt = (attempt_dir / "prompt.md").read_text(encoding="utf-8")
    async with AsyncExitStack() as stack:
        await _connect(stack, loop, request.get("mcp_servers") or {})
        return await loop.run(prompt)


def main() -> int:
    return anyio.run(main_async, Path(sys.argv[1]))


if __name__ == "__main__":
    sys.exit(main())
