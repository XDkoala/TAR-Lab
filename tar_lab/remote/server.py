"""Local stdio MCP server ``remote``: a work order's commands on the project's GPU machine.

The agent stays on this machine; this server is its only way to the remote one, and every
call is ledgered (``remote.call``). The machine is the one of the project's open lease (the
platform starts and stops it; agents never do). Rules:

- Files go up from the workspace (``remote_push``) and come back only from ``results/``
  (``remote_pull``), never into ``results/final/``.
- Long commands are background jobs (``remote_job_start``), which survive dropped
  connections; Codex can hand off monitoring to the kernel.
- In the sealed final evaluation only ``remote_final`` (and polling) is allowed: the
  command must be written in ``eval/final/protocol.md``; the platform uploads every sealed
  file, checks the remote copies against the seal, runs the command once as a batch job,
  checks the sealed files again when it ends and brings back ``results/final/<order>/``
  only. Any difference is recorded (``remote.final``) and reported like a local one.
"""

from __future__ import annotations

import json
import shlex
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

from . import config, final_identity
from .config import RemoteError
from .monitor import window
from .transport import SSH_OPTIONS, Transport

MAX_RUN_MINUTES = 10.0
# Installed-platform policy. This path comes from the server's ledger, never MCP arguments.
IDENTITY_PROJECT = Path(
    "/home/xd/Desktop/Trusted-Autonomous-Research-Lab/projects/v2-wam-intervention"
)
IDENTITY_EVENT = "remote.final.identity"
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
        "running if the connection drops. Returns a job id."),
        input_schema={"type": "object", "required": ["command"],
                      "properties": {"command": {"type": "string"}}}),
    types.Tool(name="remote_job_queue", description=(
        "Run 2-32 independent development commands sequentially as ONE background job. "
        "Each starts in the work directory. Stop on first failure. Supply the combined "
        "worst-case runtime in seconds. The platform reserves time to collect results. "
        "Use only for runs already authorized together in this order."),
        input_schema={"type": "object", "required": ["commands", "max_seconds"],
                      "properties": {
                          "commands": {"type": "array", "items": {"type": "string"},
                                       "minItems": 2, "maxItems": 32},
                          "max_seconds": {"type": "integer", "minimum": 1}}}),
    types.Tool(name="remote_job", description=(
        "A background job's state (running, finished with its exit code, or stopped) and "
        "the end of its log."),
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
        "in eval/final/protocol.md) once as a batch job. "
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


def lease_host(ledger: Ledger, hosts: Mapping[str, config.Host],
               lease_id: str = "") -> config.Host:
    """The host of the project's open lease, or RemoteError."""
    leases = [lease for lease in open_leases(ledger.events())
              if lease["lease"]["provider"] == "remote"
              and (not lease_id or lease["lease"]["id"] == lease_id)]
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
        self._lease_id = ""

    def _identity_project(self) -> bool:
        return self.final and self.ledger.path.parent.resolve() == IDENTITY_PROJECT

    def transport(self) -> Transport:
        if self._transport is None:
            lease_id = ""
            if self.final:
                order = self.ledger.orders().get(self.order_id)
                if order is not None:
                    lease_id = order.order.params.get("sealed_lease", "")
            if not lease_id:
                active = [p for p in open_leases(self.ledger.events())
                          if p["lease"]["provider"] == "remote"]
                if not active:
                    raise RemoteError("no remote machine is running for this project")
                lease_id = active[-1]["lease"]["id"]
            host = lease_host(self.ledger, config.load(), lease_id)
            if self._identity_project():
                self._transport = Transport(
                    host, ("ssh", *SSH_OPTIONS, "-o", "StrictHostKeyChecking=yes", "--", host.ssh)
                )
            else:
                self._transport = Transport(host)
            self._lease_id = lease_id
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
            if "job_id" in record and self._lease_id:
                record["lease_id"] = self._lease_id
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
            record["job_id"] = job = t.start_job(str(args["command"]))
            return {"job_id": job}
        if name == "remote_job_queue":
            commands, seconds = args["commands"], args["max_seconds"]
            if (not isinstance(commands, list) or not 2 <= len(commands) <= 32
                    or not all(isinstance(c, str) and c.strip() for c in commands)
                    or type(seconds) is not int or seconds < 1):
                raise RemoteError("expected 2-32 commands and a positive integer max_seconds")
            state = self.ledger.orders()[self.order_id]
            if state.status != "running" or state.order.params.get("final_eval"):
                raise RemoteError("queue requires an active development order")
            events = self.ledger.events()
            limit = window(events, state.order)
            if (limit.lease_id != self._lease_id or t.host.name != state.order.params["remote"]
                    or any(e.kind == "order.cancel_requested" and e.order_id == self.order_id
                           for e in events)):
                raise RemoteError("queue not authorized under the active lease")
            if seconds + 65 > limit.available():  # up to 60s for SSH, 5s kill grace
                raise RemoteError("queue exceeds the order, lease or project time left")
            script = "\n".join(
                f"echo '[TAR-Lab] {i}/{len(commands)}'\nbash -c {shlex.quote(c)} || exit $?"
                for i, c in enumerate(commands, 1))
            record["job_id"] = job = t.start_job(script, limit_seconds=seconds)
            return {"job_id": job, "count": len(commands)}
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
            if not self._identity_project():
                return self._start_final(t, args, record, files, present, identity=False)
            record["identity_activation"] = True
            if (self.ledger.path.resolve() != IDENTITY_PROJECT / "ledger.sqlite"
                    or self.workspace.resolve() != IDENTITY_PROJECT / "workspace"
                    or self.workspace.is_symlink()):
                raise RemoteError("server ledger and workspace do not match the identity project")
            with final_identity.lock_start(IDENTITY_PROJECT):
                return self._start_final(t, args, record, files, present, identity=True)
        started = [e for e in self.ledger.events() if e.kind == "remote.final"
                   and e.order_id == self.order_id and e.payload["stage"] == "started"]
        if not started:
            raise RemoteError("start the final evaluation first")
        job = started[-1].payload["job_id"]
        state = t.job(job, 20)
        if state["state"] == "running":
            raise RemoteError("the final evaluation job is still running")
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

    def _final_binding(self, t: Transport, files: dict[str, str | None], *,
                       first_check: bool = False) -> final_identity.Binding:
        events = self.ledger.events()
        if first_check and any(
            e.order_id == self.order_id and (
                e.kind == IDENTITY_EVENT
                or (e.kind == "remote.call" and e.payload.get("tool") == "remote_final"
                    and e.payload.get("arguments", {}).get("action") == "start"
                    and not e.payload.get("identity_activation"))
            ) for e in events
        ):
            raise RemoteError("a final identity publication or earlier start was already attempted")
        if config.load().get(t.host.name) != t.host:
            raise RemoteError("the authorized host configuration changed")
        try:
            binding = final_identity.resolve_binding(events, self.order_id, t.host, files)
        except (AttributeError, OverflowError) as exc:
            raise RemoteError(f"invalid final identity binding: {exc}") from exc
        if self._lease_id and self._lease_id != binding.dispatch["lease_id"]:
            raise RemoteError("the server transport belongs to a different lease")
        return binding

    def _start_final(self, t: Transport, args: dict[str, Any], record: dict[str, Any],
                     files: dict[str, str | None], present: list[str], *, identity: bool) -> Any:
        command = str(args.get("command", "")).strip()
        protocol = (self.workspace / seal.PROTOCOL).read_text(encoding="utf-8")
        if not command or command not in protocol:
            raise RemoteError(f"the command must appear verbatim in {seal.PROTOCOL}")
        if any(e.kind == "remote.final" and e.order_id == self.order_id
               and e.payload["stage"] == "started" for e in self.ledger.events()):
            raise RemoteError("the final evaluation already ran once on the remote machine")
        binding = None
        if identity:
            if command != final_identity.COMMAND:
                raise RemoteError("this project requires the fixed final launcher command")
            binding = self._final_binding(t, files, first_check=True)
        t.push(self.workspace, present)
        remote = t.hashes(present)
        mismatch = sorted(f for f in present if remote.get(f) != files[f])
        if mismatch:
            self.ledger.append("remote.final", self.order_id, {
                "stage": "refused", "mismatch": mismatch})
            raise RemoteError("the uploaded sealed files do not match the seal: "
                              + ", ".join(mismatch[:20]))

        audit: dict[str, Any] = {}
        if binding is not None:
            if self._final_binding(t, files) != binding:
                raise RemoteError("authorization changed during sealed upload")
            publishing = self.ledger.append(IDENTITY_EVENT, self.order_id, {
                "stage": "publishing", "host": binding.host, "lease_id": binding.dispatch["lease_id"],
                "lease_seq": binding.lease_seq, "seal_seq": binding.seal_seq,
                "order_seq": binding.order_seq, "attempt_seq": binding.attempt_seq,
                "charter_seq": binding.latest_charter_seq,
                "expires_at": binding.dispatch["expires_at"],
            })
            try:
                final_identity.publish(binding, t)
                published = self.ledger.append(IDENTITY_EVENT, self.order_id, {
                    "stage": "published", "publication_seq": publishing.seq})
                if self._final_binding(t, files) != binding:
                    raise RemoteError("authorization changed during identity publication")
            except (RemoteError, KeyError, ValueError, TypeError, OSError) as exc:
                self.ledger.append(IDENTITY_EVENT, self.order_id, {
                    "stage": "blocked", "publication_seq": publishing.seq,
                    "error": str(exc)[:1000]})
                raise
            audit["identity_seq"] = published.seq
            # Also bind the existing remote.call receipt used by the kernel monitor.
            self._lease_id = binding.dispatch["lease_id"]
        job = t.start_job(command)
        self.ledger.append("remote.final", self.order_id, {
            "stage": "started", "job_id": job, "command": command,
            "host": t.host.name, "verified_before": len(present), **audit})
        record["job_id"] = job
        return {"job_id": job, "verified_sealed_files": len(present)}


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
