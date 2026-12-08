"""Local stdio MCP server ``remote``: a work order's commands on the project's GPU machine.

The agent stays on this machine; this server is its only way to the remote one, and every
call is ledgered (``remote.call``). The machine is the one of the project's open lease (the
platform starts and stops it; agents never do). Rules:

- Files go up from the workspace (``remote_push``) and come back only from ``results/``
  (``remote_pull``), never into ``results/final/``.
- Long commands are background jobs (``remote_job_start``), which survive dropped
  connections and, exclusive by default, wait their turn for the GPU; poll them with
  ``remote_job``, and resume one the machine's stop interrupted with ``remote_job_resume``.
- In the sealed final evaluation only ``remote_final`` (and polling) is allowed: the
  command must be written in ``eval/final/protocol.md``; the platform uploads every sealed
  file, checks the remote copies against the seal, runs the command once as a batch job,
  checks the sealed files again when it ends and brings back ``results/final/<order>/``
  only. Any difference is recorded (``remote.final``) and reported like a local one.
"""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from tar_lab.core import seal
from tar_lab.core.compute import open_leases
from tar_lab.core.ledger import Ledger

from . import config
from .config import RemoteError
from .transport import Transport

MAX_RUN_MINUTES = 10.0
_PATHS = {"type": "array", "items": {"type": "string"}, "minItems": 1}
TOOLS = [
    types.Tool(name="remote_status", description=(
        "The project's GPU machine: host, GPU, disk, work directory, and its background "
        "jobs. Call it first."), input_schema={"type": "object", "properties": {}}),
    types.Tool(name="remote_push", description=(
        "Upload workspace files or directories (relative paths) to the same paths in the "
        "remote work directory."),
        input_schema={"type": "object", "required": ["paths"], "properties": {"paths": _PATHS}}),
    types.Tool(name="remote_run", description=(
        "Run a short shell command (at most 10 minutes) in the remote work directory and "
        "return its exit code and output. Use remote_job_start for training and evaluation."),
        input_schema={"type": "object", "required": ["command"], "properties": {
            "command": {"type": "string"},
            "timeout_minutes": {"type": "number", "default": 5, "maximum": MAX_RUN_MINUTES}}}),
    types.Tool(name="remote_job_start", description=(
        "Start a long command as a background job in the remote work directory; it keeps "
        "running if the connection drops. Returns a job id. An `exclusive` job (the default) "
        "waits, queued, while another exclusive job uses the GPU; set it false only for "
        "light work beside a run. The job's environment has TARLAB_CHECKPOINT_DIR: save "
        "checkpoints there regularly, and when TARLAB_RESUME is above 0 load the latest "
        "one, so a run the machine's time cap stopped continues with remote_job_resume."),
        input_schema={"type": "object", "required": ["command"],
                      "properties": {"command": {"type": "string"},
                                     "exclusive": {"type": "boolean", "default": True}}}),
    types.Tool(name="remote_job_resume", description=(
        "Start a stopped or failed job again with its command (TARLAB_RESUME counts the "
        "resumes); it continues from its checkpoints if it saves them."),
        input_schema={"type": "object", "required": ["job_id"],
                      "properties": {"job_id": {"type": "string"}}}),
    types.Tool(name="remote_job", description=(
        "A background job's state (queued, running, finished with its exit code, or "
        "stopped), how many times it was resumed, and the end of its log."),
        input_schema={"type": "object", "required": ["job_id"], "properties": {
            "job_id": {"type": "string"},
            "tail_lines": {"type": "integer", "default": 60, "maximum": 400}}}),
    types.Tool(name="remote_job_kill", description="Stop a background job.",
               input_schema={"type": "object", "required": ["job_id"],
                             "properties": {"job_id": {"type": "string"}}}),
    types.Tool(name="remote_pull", description=(
        "Download a remote directory or file under `results/` (not `results/final/`) into "
        "the same place in the workspace. Pull every result you report before finishing: "
        "the machine is stopped when idle and its disk may be wiped."),
        input_schema={"type": "object", "required": ["path"],
                      "properties": {"path": {"type": "string"}}}),
    types.Tool(name="remote_final", description=(
        "Sealed final evaluation only. `action` \"start\": the platform uploads the sealed "
        "files, checks them against the seal and runs `command` (which must appear verbatim "
        "in eval/final/protocol.md) once as a batch job; poll it with remote_job. "
        "\"collect\" (after the job ended): the platform checks the sealed files again and "
        "brings back results/final/<this order>/."),
        input_schema={"type": "object", "required": ["action"], "properties": {
            "action": {"type": "string", "enum": ["start", "collect"]},
            "command": {"type": "string"}, "job_id": {"type": "string"}}}),
]
FINAL_TOOLS = frozenset({"remote_status", "remote_final", "remote_job", "remote_job_kill"})


def _text(data: Any, is_error: bool = False) -> types.CallToolResult:
    body = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return types.CallToolResult(content=[types.TextContent(type="text", text=body)],
                                is_error=is_error)


def pull_allowed(path: str) -> bool:
    parts = PurePosixPath(path.strip()).parts
    return (len(parts) >= 1 and parts[0] == "results" and parts[:2] != ("results", "final")
            and ".." not in parts and not PurePosixPath(path).is_absolute())


def lease_host(ledger: Ledger, hosts: Mapping[str, config.Host]) -> config.Host:
    """The host of the project's open lease, or RemoteError."""
    leases = [lease for lease in open_leases(ledger.events())
              if lease["lease"]["provider"] == "remote"]
    if not leases:
        raise RemoteError("no remote machine is running for this project; the platform "
                          "starts one for orders with compute \"remote\"")
    name = leases[-1]["lease"]["meta"]["host"]
    if name not in hosts:
        raise RemoteError(f"host {name!r} is no longer in {config.config_path()}")
    return hosts[name]


class RemoteServer:
    def __init__(self, ledger: Ledger, order_id: str, workspace: Path, *, final: bool,
                 transport: Transport | None = None) -> None:
        self.ledger, self.order_id, self.workspace, self.final = (ledger, order_id, workspace,
                                                                  final)
        self._transport = transport

    def transport(self) -> Transport:
        if self._transport is None:
            self._transport = Transport(lease_host(self.ledger, config.load()))
        return self._transport

    def call(self, name: str, args: dict[str, Any]) -> types.CallToolResult:
        started = time.monotonic()
        record: dict[str, Any] = {"tool": name, "arguments": {
            k: (v[:2000] if isinstance(v, str) else v) for k, v in args.items()}}
        try:
            if self.final and name not in FINAL_TOOLS:
                raise RemoteError(f"{name} is not allowed in the sealed final evaluation; "
                                  "use remote_final")
            data = self._call(name, args, record)
            record["is_error"] = False
            return _text(data)
        except (RemoteError, KeyError, ValueError, TypeError, OSError) as exc:
            record["is_error"], record["error"] = True, str(exc)[:1000]
            return _text(f"{name} failed: {exc}", True)
        finally:
            record["duration_s"] = round(time.monotonic() - started, 3)
            self.ledger.append("remote.call", self.order_id, record)

    def _call(self, name: str, args: dict[str, Any], record: dict[str, Any]) -> Any:
        t = self.transport()
        if name == "remote_status":
            return {"host": t.host.name, "workdir": t.workdir, **t.probe(), "jobs": t.jobs()}
        if name == "remote_push":
            paths = [str(p) for p in args["paths"]]
            ws = self.workspace.resolve()
            for p in paths:
                if not (ws / p).resolve().is_relative_to(ws) or not (ws / p).exists():
                    raise RemoteError(f"{p} is not in the workspace")
            record["bytes"] = t.push(self.workspace, paths)
            return {"pushed": paths, "bytes": record["bytes"]}
        if name == "remote_run":
            minutes = min(float(args.get("timeout_minutes", 5)), MAX_RUN_MINUTES)
            done = t.run(str(args["command"]), minutes * 60)
            record["exit_code"] = done.code
            return {"exit_code": done.code, "stdout": done.stdout[-20000:],
                    "stderr": done.stderr[-10000:]}
        if name == "remote_job_start":
            record["job_id"] = job = t.start_job(str(args["command"]),
                                                 exclusive=bool(args.get("exclusive", True)))
            return {"job_id": job}
        if name == "remote_job_resume":
            record["job_id"] = job = str(args["job_id"])
            return {"job_id": job, "resumes": t.resume(job)}
        if name == "remote_job":
            return t.job(str(args["job_id"]), min(int(args.get("tail_lines", 60)), 400))
        if name == "remote_job_kill":
            t.kill(str(args["job_id"]))
            return {"killed": args["job_id"]}
        if name == "remote_pull":
            path = str(args["path"])
            if not pull_allowed(path):
                raise RemoteError("only paths under results/ (not results/final/) come back")
            record["files"] = files = t.pull(path, self.workspace)
            return {"pulled": files}
        if name == "remote_final":
            if not self.final:
                raise RemoteError("remote_final is only for the sealed final evaluation order")
            return self._final(t, args, record)
        raise RemoteError(f"unknown tool {name!r}")

    def _seal(self) -> dict[str, str | None]:
        sealed = [e for e in self.ledger.events()
                  if e.kind == "eval.sealed" and e.order_id == self.order_id]
        if not sealed:
            raise RemoteError("this order has no seal")
        files: dict[str, str | None] = sealed[-1].payload["files"]
        return files

    def _final(self, t: Transport, args: dict[str, Any], record: dict[str, Any]) -> Any:
        files = self._seal()
        present = sorted(f for f, h in files.items() if h is not None)
        if args["action"] == "start":
            command = str(args.get("command", "")).strip()
            protocol = (self.workspace / seal.PROTOCOL).read_text(encoding="utf-8")
            if not command or command not in protocol:
                raise RemoteError(f"the command must appear verbatim in {seal.PROTOCOL}")
            if any(e.kind == "remote.final" and e.order_id == self.order_id
                   and e.payload["stage"] == "started" for e in self.ledger.events()):
                raise RemoteError("the final evaluation already ran once on the remote machine")
            t.push(self.workspace, present)
            remote = t.hashes(present)
            mismatch = sorted(f for f in present if remote.get(f) != files[f])
            if mismatch:
                self.ledger.append("remote.final", self.order_id, {
                    "stage": "refused", "mismatch": mismatch})
                raise RemoteError("the uploaded sealed files do not match the seal: "
                                  + ", ".join(mismatch[:20]))
            job = t.start_job(command)
            self.ledger.append("remote.final", self.order_id, {
                "stage": "started", "job_id": job, "command": command,
                "host": t.host.name, "verified_before": len(present)})
            record["job_id"] = job
            return {"job_id": job, "verified_sealed_files": len(present)}
        started = [e for e in self.ledger.events() if e.kind == "remote.final"
                   and e.order_id == self.order_id and e.payload["stage"] == "started"]
        if not started:
            raise RemoteError("start the final evaluation first")
        job = started[-1].payload["job_id"]
        state = t.job(job, 20)
        if state["state"] != "finished":
            raise RemoteError(f"cannot collect the final evaluation: job {job} is {state['state']}")
        after = t.hashes(present)
        changed = sorted(f for f in present if after.get(f) != files[f])
        out = f"{seal.RESULTS_DIR}/{self.order_id}"
        pulled = t.pull(out, self.workspace)
        smuggled = sorted(set(pulled) & set(files))
        self.ledger.append("remote.final", self.order_id, {
            "stage": "collected", "job_id": job, "exit_code": state["exit_code"],
            "changed_remote": changed, "pulled": pulled, "sealed_in_results": smuggled})
        return {"exit_code": state["exit_code"], "pulled": pulled,
                "sealed_files_changed_on_the_remote": changed}


async def serve(ledger_path: Path, order_id: str, workspace: Path, final: bool) -> None:
    ledger = Ledger(ledger_path)
    impl = RemoteServer(ledger, order_id, workspace, final=final)

    async def on_list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
        tools = [t for t in TOOLS if not final or t.name in FINAL_TOOLS]
        return types.ListToolsResult(tools=tools if final else
                                     [t for t in tools if t.name != "remote_final"])

    async def on_call_tool(_ctx: Any, params: types.CallToolRequestParams
                           ) -> types.CallToolResult:
        return await anyio.to_thread.run_sync(impl.call, params.name,
                                              dict(params.arguments or {}))

    server: Server[Any] = Server(
        "tar-lab-remote", on_list_tools=on_list_tools, on_call_tool=on_call_tool,
        instructions=("The project's GPU machine over SSH. Push code, run short commands, "
                      "start long ones as jobs, pull results/ back before finishing."))
    try:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        ledger.close()


def run_stdio(ledger_path: Path, order_id: str, workspace: Path, final: bool) -> None:
    anyio.run(serve, ledger_path, order_id, workspace, final)
