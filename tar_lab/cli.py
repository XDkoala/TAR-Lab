"""``tarlab`` command line."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import anyio

from .agents.main_agent import Question
from .core.charter import Charter
from .core.ledger import OrderState
from .core.workorder import Limits, WorkOrder
from .integrations.ai_scientist import load_run
from .integrations.undermind import (
    FileTokenStorage,
    LoginRequiredError,
    ToolPolicy,
    UndermindClient,
    UndermindSettings,
)
from .integrations.undermind.proxy import create_project_workspace, run_stdio
from .orchestration import executors as registry
from .orchestration import projects, service
from .orchestration.kernel import Kernel
from .orchestration.lab import Lab, question_text
from .orchestration.notify import NotificationError, default_notifier
from .tools.tex import build as build_tex


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


async def _undermind_login(settings: UndermindSettings, open_browser: bool) -> int:
    async with UndermindClient(settings, interactive=True, open_browser=open_browser) as client:
        tools = await client.tools()
    print(f"Logged in to Undermind; {len(tools)} tools available. "
          f"Credentials: {settings.credentials_path}")
    return 0


async def _undermind_tools(settings: UndermindSettings, policy: ToolPolicy, as_json: bool) -> int:
    async with UndermindClient(settings, policy=policy) as client:
        infos = await client.tools()
    if as_json:
        _print_json([
            {"name": i.tool.name, "allowed": i.decision.allowed, "reason": i.decision.reason,
             "annotations": i.tool.annotations.model_dump(exclude_none=True)
             if i.tool.annotations else None,
             "description": i.tool.description}
            for i in infos
        ])
        return 0
    for i in sorted(infos, key=lambda i: (not i.decision.allowed, i.tool.name)):
        mark = "allow" if i.decision.allowed else "deny "
        print(f"{mark}  {i.tool.name:32} {i.decision.reason}")
    return 0


async def _undermind_call(settings: UndermindSettings, policy: ToolPolicy, name: str,
                          arguments: dict[str, Any]) -> int:
    async with UndermindClient(settings, policy=policy) as client:
        result = await client.call(name, arguments)
    _print_json(result.model_dump(mode="json", exclude_none=True))
    return 1 if result.is_error else 0


def _undermind_status(settings: UndermindSettings) -> int:
    storage = FileTokenStorage(settings.credentials_path)
    tokens = anyio.run(storage.get_tokens)
    expires_at = storage.expires_at()
    _print_json({
        "server_url": settings.server_url,
        "client_id": settings.client_id,
        "credentials_path": str(settings.credentials_path),
        "logged_in": tokens is not None,
        "has_refresh_token": bool(tokens and tokens.refresh_token),
        "access_token_expires_at": datetime.fromtimestamp(expires_at).isoformat()
        if expires_at else None,
    })
    return 0


def _engine_compare(run_dirs: Sequence[Path]) -> int:
    rows = []
    for run_dir in run_dirs:
        summary = load_run(run_dir)
        best = summary.best_program or {}
        rows.append({"run_dir": str(run_dir), "status": summary.status,
                     "combined_score": best.get("combined_score"), "correct": best.get("correct"),
                     "cost_usd": summary.estimated_cost_usd,
                     "wall_minutes": round(summary.wall_seconds / 60, 1)
                     if summary.wall_seconds is not None else None})
    _print_json(rows)
    return 0


def _engine_summary(run_dir: Path) -> int:
    summary = load_run(run_dir)
    data = asdict(summary)
    data["completed"] = summary.completed
    _print_json(data)
    return 0 if summary.completed else 1


# Kept as module names: tests and older scripts import them from here.
_executors = registry.build
_fallbacks = registry.fallbacks
_tiers = registry.tiers
_main_executor = registry.main_executor
_dispatcher_executor = registry.dispatcher_executor


def _print_attention(kind: str, state: OrderState) -> None:
    print(f"[attention] {state.order.id}: {kind} (status={state.status})", file=sys.stderr)


def _kernel(root: Path) -> Kernel:
    try:
        return projects.kernel(root, _print_attention)
    except projects.NotAProject as exc:
        raise SystemExit(str(exc)) from exc


def _lab(root: Path) -> Lab:
    try:
        return projects.open_lab(root, _print_attention)
    except projects.NotAProject as exc:
        raise SystemExit(str(exc)) from exc


_mcp_hook = projects.mcp_hook
_init_project = projects.init_project
project_json = projects.project_json


def _ask(q: Question) -> str:
    print(f"\n{q.text}")
    for option in q.options:
        print(f"  - {option}")
    return input(f"[默认 / default: {q.default}] > ")


def _show_charter(charter: Charter) -> None:
    print(f"\n== {charter.title}\n{charter.goal}\n"
          f"venue: {charter.target_venue} | budget: ${charter.budget_usd:g} | "
          f"deadline: {charter.deadline_hours:g} h | approvals: "
          f"{', '.join(charter.approval_points) or '-'} | on timeout: {charter.on_timeout}\n"
          f"constraints: {charter.constraints}\nrisks: {charter.risk_notes}")


def _undermind_workspace(lab: Lab, charter: Charter) -> None:
    workspace, problem = projects.undermind_workspace(lab, charter)
    if workspace:
        print(f"Undermind workspace: {workspace}")
    else:
        print(f"Warning: no Undermind workspace ({problem}); literature tools are disabled. "
              "Run `tarlab undermind login`, then `tarlab undermind workspace` for this "
              "project.", file=sys.stderr)


def _tui(project: Path | None, lang: str | None = None) -> int:
    from .tui.launch import main as tui_main

    executors = _executors()
    models = {name: str(getattr(ex, "model", name)) for name, ex in executors.items()}
    main_model = models[_main_executor(executors)]
    return tui_main(project, lab_for=_lab, models=models, main_model=main_model,
                    init=_init_project, after_charter=_undermind_workspace, lang=lang)


EXIT_NO_RUNNER, EXIT_TIMEOUT = 2, 124


def _print_mode(argv: Sequence[str]) -> int:
    """``tarlab -p MESSAGE [PROJECT]``: send one message, wait for the main agent's answer,
    print it (``--json`` for the reply plus project state) and exit. For scripts."""
    from .tui.system import runner_pids

    parser = argparse.ArgumentParser(prog="tarlab -p", description=_print_mode.__doc__)
    parser.add_argument("-p", "--print", dest="message", required=True,
                        help="message for the main agent")
    parser.add_argument("project", type=Path, nargs="?", default=Path.cwd())
    parser.add_argument("--json", action="store_true", help="print JSON")
    parser.add_argument("--now", action="store_true",
                        help="wake the main agent even while work orders run")
    parser.add_argument("--wait", type=float, default=900.0,
                        help="seconds to wait for the answer (default 900; 0 = do not wait)")
    parser.add_argument("--lang", help="ignored; accepted for symmetry with the interface")
    args = parser.parse_args(argv)
    lab = _lab(args.project)
    sent = lab.say(args.message, now=args.now)
    reply: str | None = None
    decision_seq: int | None = None
    running = bool(runner_pids(lab.kernel.project.root))
    deadline = time.monotonic() + args.wait
    while running and args.wait > 0 and time.monotonic() < deadline:
        later = [e for e in lab._events("pi.decision") if e.seq > sent.seq]
        if later:
            decision_seq = later[0].seq
            reply = later[0].payload["decision"].get("message_to_user", "")
            break
        time.sleep(2.0)
    code = 0 if decision_seq is not None else (
        EXIT_NO_RUNNER if not running else EXIT_TIMEOUT if args.wait > 0 else 0)
    note = {EXIT_NO_RUNNER: "no runner is driving this project; the message is queued "
                            "(start one with `tarlab run` or `tarlab service install`)",
            EXIT_TIMEOUT: f"no answer within {args.wait:g} s; the message stays queued"}.get(code)
    if args.json:
        _print_json({"sent_seq": sent.seq, "decision_seq": decision_seq, "reply": reply,
                     "note": note, **project_json(lab)})
    else:
        print(reply if reply is not None else note or "Sent.",
              file=sys.stdout if reply is not None or code == 0 else sys.stderr)
    return code


def _lab_command(args: argparse.Namespace) -> int:
    if args.group == "new":
        _init_project(args.project)
        lab = _lab(args.project)

        def confirm(charter: Charter) -> bool:
            _show_charter(charter)
            return args.defaults or input("\n确认立项？/ Start? [Y/n] ").strip().lower() in (
                "", "y", "yes", "是")

        inputs = projects.attach_inputs(args.project, args.entry, args.input, lab.memory) \
            if args.input else []
        if args.parent:
            dirs, records = projects.inherit_parents(args.project, args.parent, lab.memory)
            inputs = [*inputs, *dirs]
            lab.derive(records)
            for r in records:
                print(f"Inherited {r['files']} files from {r['title'] or r['root']} "
                      f"({r['skipped']} left out; see {r['dir']}/manifest.json).")
        told: list[str] = []

        def ask(q: Question) -> str:
            if not told and (recalled := lab.intake().memory):
                print(f"\n{recalled}")
            told.append(q.key)
            return "" if args.defaults else _ask(q)

        charter = lab.start(args.idea, ask=ask, confirm=confirm, entry=args.entry,
                            inputs=inputs)
        if charter is None:
            print("Not started; run `tarlab new` again to redo the intake.")
            return 1
        _undermind_workspace(lab, charter)
        print(f"\nProject ready. Run: tarlab run {args.project}")
        return 0
    lab = _lab(args.project)
    if args.group == "run":
        with service.runner_lock(lab.kernel.project.root) as acquired:
            if not acquired:
                print("Another runner already drives this project.", file=sys.stderr)
                return service.EXIT_ALREADY_RUNNING
            status = lab.run(poll_seconds=args.poll)
        print(f"Project {status}.")
        return {"finished": service.EXIT_FINISHED,
                "suspended": service.EXIT_SUSPENDED}.get(status, 1)
    if args.group == "submit":
        e = lab.submit_document(args.point, args.file, args.note)
        print(f"Recorded as {e.payload['file']}; a reviewer will check it before the work it "
              "gates starts.")
        return 0
    if args.group == "reply":
        try:
            lab.reply(args.qid, args.answer, own=args.own)
        except ValueError as exc:
            print(f"Not recorded: {exc}.", file=sys.stderr)
            return 2
        print(f"Answer recorded for {args.qid}.")
        return 0
    if args.group == "resume":
        lab.resume()
        if service.installed(args.project):
            result = service.control(args.project, "start")
            print("Resumed; the service is running again." if result.returncode == 0 else
                  f"Resumed, but the service did not start: {result.stderr.strip()}")
            return result.returncode
        print(f"Resumed. Run: tarlab run {args.project}")
        return 0
    if args.group == "say":
        lab.say(args.message, now=args.now)
        print("Sent to the main agent " + ("now (it will be woken)." if args.now else
                                           "(read after the current work order)."))
        return 0
    if args.group == "pause":
        lab.pause()
        print("The project will pause after the current work order.")
        return 0
    if args.group == "stop":
        cancelled = lab.stop()
        print(f"Stopped {', '.join(cancelled) or 'nothing running'}; the project will pause.")
        return 0
    if args.group == "inbox":
        open_questions = lab.questions()
        for qid, ev in open_questions.items():
            print(question_text(qid, ev.payload) + "\n")
        if not open_questions:
            print("No open questions.")
        return 0
    if getattr(args, "json", False):
        _print_json(project_json(lab))
        return 0
    charter = lab.charter()
    if charter:
        _show_charter(charter)
    print(f"\nstatus: {lab.status() or 'active'}")
    for oid, s in lab.ledger.orders().items():
        print(f"  {oid:28} {s.status:15} {s.result.summary[:90] if s.result else ''}")
    for qid in lab.questions():
        print(f"  open question: {qid}")
    talk = lab._events("user.message", "pi.message")[-6:]
    if talk:
        print("\nconversation:")
    for e in talk:
        who = "you" if e.kind == "user.message" else "main agent"
        print(f"  [{e.ts:%m-%d %H:%M}] {who}: {e.payload['text'][:300]}")
    return 0


def _service_command(args: argparse.Namespace) -> int:
    root = args.project.resolve()
    if not (root / "ledger.sqlite").exists():
        raise SystemExit(f"{root} is not a TAR-Lab project")
    if args.command == "install":
        print("\n".join(service.install(root)))
        if not service.lingering():
            print("Note: the service stops when you log out. To keep it running, run "
                  f"`loginctl enable-linger {os.environ.get('USER', '$USER')}` once.")
        return 0
    if args.command == "uninstall":
        print("Removed." if service.uninstall(root) else "Not installed.")
        return 0
    if not service.installed(root):
        raise SystemExit(f"Not installed; run `tarlab service install {args.project}`")
    result = service.control(root, args.command)
    print((result.stdout or result.stderr).strip() or "ok")
    return 0 if args.command == "status" else result.returncode


def _order_command(args: argparse.Namespace) -> int:
    kernel = _kernel(args.project)
    if args.command == "add":
        params = {}
        for item in args.param:
            key, sep, value = item.partition("=")
            if not sep:
                raise SystemExit(f"--param expects KEY=JSON, got {item!r}")
            try:
                params[key] = json.loads(value)
            except json.JSONDecodeError:
                params[key] = value
        kernel.submit(WorkOrder(
            args.id, args.role, args.executor, args.goal, tuple(args.deliverable),
            args.acceptance, Limits(int(args.minutes * 60), args.max_tokens), params=params))
        return 0
    if args.command == "run":
        kernel.run_pending()
    states = kernel.ledger.orders()
    if args.command == "events":
        _print_json([{"seq": e.seq, "ts": e.ts, "kind": e.kind, "order": e.order_id,
                      "payload": e.payload} for e in kernel.ledger.events(args.order)])
        return 0
    _print_json({oid: {"status": s.status, "attempts": s.attempts,
                       "used_seconds": round(s.used_seconds, 1), "session_id": s.session_id,
                       "usage": asdict(s.usage),
                       "cost_usd": s.result.cost_usd if s.result else None,
                       "summary": s.result.summary if s.result else None}
                 for oid, s in states.items()})
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tarlab", description="TAR-Lab research platform")
    groups = parser.add_subparsers(dest="group", required=True)
    ui = groups.add_parser("ui", help="interactive session (default when no command is given)")
    ui.add_argument("project", type=Path, nargs="?")
    ui.add_argument("--lang", choices=["zh", "en"],
                    help="interface language (default: TARLAB_LANG, else the project's chat "
                         "language)")
    parser.epilog = ("Non-interactive: tarlab -p MESSAGE [PROJECT] [--json] [--now] [--wait S]"
                     " sends a message and prints the main agent's answer.")

    um = groups.add_parser("undermind", help="Undermind MCP connection").add_subparsers(
        dest="command", required=True)
    login = um.add_parser("login", help="authorize in the browser and store credentials")
    login.add_argument("--no-browser", action="store_true", help="print the URL only")
    um.add_parser("status", help="show stored credential state (no network)")
    um.add_parser("logout", help="delete stored credentials")
    for name, help_text in (("tools", "list tools and policy decisions"),
                            ("call", "call one tool")):
        sub = um.add_parser(name, help=help_text)
        sub.add_argument("--allow-write", action="store_true",
                         help="also allow tools annotated destructiveHint=false")
        if name == "tools":
            sub.add_argument("--json", action="store_true")
        else:
            sub.add_argument("tool")
            sub.add_argument("--args", default="{}", help="JSON object of tool arguments")

    serve = um.add_parser("serve", help="stdio MCP proxy scoped to one project (for agents)")
    serve.add_argument("--ledger", type=Path, required=True)
    serve.add_argument("--order", default=os.environ.get("TARLAB_ORDER_ID"))
    um.add_parser("workspace", help="create the project's Undermind workspace").add_argument(
        "project", type=Path)

    rem = groups.add_parser("remote", help="remote GPU machines (remote.toml)"
                            ).add_subparsers(dest="command", required=True)
    rem_check = rem.add_parser("check", help="list the configured machines; with a name, "
                                             "check that it answers over SSH (GPU, disk)")
    rem_check.add_argument("host", nargs="?")
    rem_serve = rem.add_parser("serve", help="stdio MCP server for one work order (agents)")
    rem_serve.add_argument("--ledger", type=Path, required=True)
    rem_serve.add_argument("--order", required=True)
    rem_serve.add_argument("--workspace", type=Path, required=True)
    rem_serve.add_argument("--final", action="store_true")
    lit = groups.add_parser("literature", help="open literature sources (Undermind fallback)"
                            ).add_subparsers(dest="command", required=True)
    lit_serve = lit.add_parser("serve", help="stdio MCP server for agents")
    lit_serve.add_argument("--ledger", type=Path)
    lit_serve.add_argument("--order", default=os.environ.get("TARLAB_ORDER_ID"))
    lit_search = lit.add_parser("search", help="search OpenAlex, Semantic Scholar and arXiv")
    lit_search.add_argument("query")
    lit_search.add_argument("--limit", type=int, default=10)
    lit_search.add_argument("--year-from", type=int)
    lit_status = lit.add_parser("status", help="is literature search configured? (no secrets)")
    lit_status.add_argument("--online", action="store_true",
                            help="make one minimal request per source")
    lit_status.add_argument("--json", action="store_true")

    doctor = groups.add_parser("doctor", help="check the host tools every stage needs (git, "
                               "agent CLIs, API models, TeX Live, poppler, figures, ...)")
    doctor.add_argument("--online", action="store_true",
                        help="also send one minimal request to each API model")
    api = groups.add_parser("api", help="API model profiles (models.toml)").add_subparsers(
        dest="command", required=True)
    api_smoke = api.add_parser("smoke", help="check a profile against the real service: reply, "
                               "JSON answer, two-turn tool call, usage (costs cents)")
    api_smoke.add_argument("--profile", help="profile name (default: the default profile)")
    dv = groups.add_parser("devin", help="Devin CLI (high-tier executor)").add_subparsers(
        dest="command", required=True)
    dv_usage = dv.add_parser("usage", help="plan quota left (reads the interactive /usage "
                             "panel; no model call)")
    dv_usage.add_argument("--json", action="store_true", help="print JSON")

    engine = groups.add_parser("engine", help="AI-Scientist-v3 engine").add_subparsers(
        dest="command", required=True)
    summary = engine.add_parser("summary", help="summarize a run directory")
    summary.add_argument("run_dir", type=Path)
    compare = engine.add_parser("compare", help="final score, cost and time of several runs")
    compare.add_argument("run_dirs", type=Path, nargs="+")

    new = groups.add_parser("new", help="start a research project from one sentence")
    new.add_argument("project", type=Path)
    new.add_argument("idea")
    new.add_argument("--defaults", action="store_true", help="accept every default answer")
    new.add_argument("--from", dest="entry", default="idea",
                     choices=["idea", "paper", "review", "novelty", "shelved"],
                     help="where the project starts: an idea, a paper to reproduce and improve, "
                          "reviews to answer, a novelty search, or a shelved project")
    new.add_argument("--input", action="append", default=[],
                     help="what it starts from: a file, a directory, a URL or arXiv id, or "
                          "the shelved project's directory (repeatable)")
    new.add_argument("--parent", action="append", default=[], type=Path,
                     help="an earlier project this one continues: its reports, code and "
                          "small results are inherited read-only (repeatable)")
    revise = groups.add_parser("revise", help="open a review round in a finished project")
    revise.add_argument("project", type=Path)
    revise.add_argument("reviews", type=Path, help="review letter (UTF-8 text)")
    revise.add_argument("--hours", type=float, required=True, help="time for this round")
    revise.add_argument("--extra-budget", type=float, default=0, help="additional USD")
    rep = groups.add_parser("repro", help="a reproducibility package: the workspace with "
                                          "hashes, the sealed evaluation's record, and a "
                                          "rerun that compares the final numbers"
                            ).add_subparsers(dest="command", required=True)
    rep_pack = rep.add_parser("pack", help="write the package for a project")
    rep_pack.add_argument("--portable", action="store_true", help="require reproducibility recipe, lock and data provenance")
    rep_pack.add_argument("project", type=Path)
    rep_pack.add_argument("out", type=Path, help="a new directory outside the project")
    rep_pack.add_argument("--max-file-mb", type=float, default=100,
                          help="larger files are named with their hashes, not copied")
    rep.add_parser("verify", help="compare a package's files with its manifest"
                   ).add_argument("pack", type=Path)
    rep_rerun = rep.add_parser("rerun", help="run a command from the packaged protocol in a "
                                             "copy and compare results/final")
    rep_rerun.add_argument("pack", type=Path)
    rep_rerun.add_argument("workdir", type=Path, help="a new directory to run in")
    rep_rerun.add_argument("--data-dir", type=Path, help="directory of separately restored datasets")
    rep_rerun.add_argument("--command",
                           help="the command, copied from eval/final/protocol.md")
    rep_rerun.add_argument("--rtol", type=float, default=1e-6)
    rep_rerun.add_argument("--timeout", type=float, help="seconds")
    reb = groups.add_parser("rebuttal", help="the reply to reviews, point by point"
                            ).add_subparsers(dest="command", required=True)
    reb_check = reb.add_parser("check", help="check reports/review_response.md against "
                                             "reports/review_points.json and the files it names")
    reb_check.add_argument("workspace", type=Path, nargs="?", default=Path("."),
                           help="a project's workspace, or the project (default: here)")
    reb_check.add_argument("--submitted", type=Path,
                           help="the submitted paper's LaTeX directory (default: found under "
                                "inputs/)")
    reb_check.add_argument("--json", action="store_true")
    lin = groups.add_parser("lineage", help="which projects continue which: the projects in "
                                            "the given directories and their ancestors")
    lin.add_argument("paths", type=Path, nargs="+",
                     help="projects, or directories that hold projects")
    formats = lin.add_mutually_exclusive_group()
    formats.add_argument("--json", action="store_true")
    formats.add_argument("--svg", type=Path, metavar="FILE", help="render the graph with Graphviz")
    sub = groups.add_parser("submit", help="hand in your own document for an approval point "
                                           "(a reviewer checks it before the gated work)")
    sub.add_argument("project", type=Path)
    sub.add_argument("point", choices=["topic", "experiment_plan", "claims", "paper_final"])
    sub.add_argument("file", type=Path)
    sub.add_argument("--note", default="")
    mem = groups.add_parser("memory", help="research memory across projects"
                            ).add_subparsers(dest="command", required=True)
    mem_list = mem.add_parser("list", help="every entry")
    mem_list.add_argument("--json", action="store_true")
    mem_list.add_argument("--all", action="store_true",
                          help="also entries merged into another one")
    mem_stats = mem.add_parser("stats", help="how often each entry was shown to agents and "
                                             "used by decisions")
    mem_stats.add_argument("--json", action="store_true")
    mem.add_parser("tidy", help="let the main agent's model look for duplicates (merges wait "
                                "for you) and contradictions (listed for you to settle)"
                   ).add_argument("--lang", default="Chinese")
    mem.add_parser("search", help="entries matching a query (keywords)").add_argument("query")
    mem_recall = mem.add_parser("recall", help="the entries the main agent's model picks for "
                                               "a piece of work, with why (as at intake)")
    mem_recall.add_argument("query")
    mem_recall.add_argument("--limit", type=int, default=5)
    mem_import = mem.add_parser("import", help="draft entries from your own material: files, "
                                               "documents (PDF), code repositories")
    mem_import.add_argument("paths", type=Path, nargs="+")
    mem_import.add_argument("--note", default="", help="what this material is (its title)")
    mem_import.add_argument("--lang", default="Chinese", help="language of the entries")
    mem_import.add_argument("--dry-run", action="store_true",
                            help="print what would be sent to the model (files read, files left "
                                 "out, the masked text) and stop; no model call")
    mem_profile = mem.add_parser("profile", help="show your research profile, or replace it")
    mem_profile.add_argument("--set", type=Path, metavar="FILE",
                             help="replace it with FILE's text ('-' reads stdin)")
    mem_profile.add_argument("--group", action="store_true", dest="for_group",
                             help="the research group's profile instead of your own")
    share = mem.add_parser("share", help="move one of your entries into the group's memory "
                                 "(TARLAB_GROUP_MEMORY_DIR)")
    share.add_argument("id")
    share.add_argument("--public", action="store_true", help="place in the public directory")
    mem.add_parser("unshare", help="take an entry you shared back into your own memory"
                   ).add_argument("id")
    mem_onboard = mem.add_parser("onboard", help="a briefing for someone starting on a "
                                                 "direction, written from the memory; every "
                                                 "statement names its entries")
    mem_onboard.add_argument("direction")
    mem_onboard.add_argument("--lang", default="Chinese")
    mem_onboard.add_argument("--limit", type=int, default=30, help="entries to draw on")
    mem_onboard.add_argument("--out", type=Path, help="write the briefing to this file")
    mem_handoff = mem.add_parser("handoff", help="before leaving the group: what your projects "
                                                 "learned that the group's memory lacks, and "
                                                 "the group entries whose evidence you hold")
    mem_handoff.add_argument("paths", type=Path, nargs="*",
                             help="your projects, or directories that hold them")
    mem_handoff.add_argument("--draft", action="store_true",
                             help="let the main agent draft entries for projects with open "
                                  "items (the drafts wait for you)")
    mem_handoff.add_argument("--archive", action="store_true",
                             help="copy the evidence of your group entries into the group's "
                                  "directory")
    mem_handoff.add_argument("--json", action="store_true")
    mem.add_parser("show", help="one entry with its sources").add_argument("id")
    mem_retire = mem.add_parser("retire", help="mark an entry overturned by later results")
    mem_retire.add_argument("id")
    mem_retire.add_argument("--reason", required=True)
    mem.add_parser("delete", help="delete an entry").add_argument("id")
    mem.add_parser("export", help="all entries as JSON lines").add_argument(
        "file", type=Path, nargs="?")
    maintain = mem.add_parser("maintain", help="exchange shared entries and optionally review duplicates")
    maintain.add_argument("--exchange", type=Path, help="directory for offline group exchange")
    maintain.add_argument("--tidy", action="store_true", help="draft merges and report conflicts")
    maintain.add_argument("--lang", default="Chinese")
    mem_absorb = mem.add_parser("absorb", help="bring in the entries of another memory: its "
                                               "directory, or a file written by `export`")
    mem_absorb.add_argument("source", type=Path)
    mem_absorb.add_argument("--share", action="store_true",
                            help="into the group's memory instead of your own")
    mem.add_parser("drafts", help="drafts waiting for you: a project's, or (without a "
                                  "project) those of your imports and merges").add_argument(
        "project", type=Path, nargs="?")
    mem.add_parser("draft", help="let the main agent draft entries now (any project state)"
                   ).add_argument("project", type=Path)
    for name, help_text in (("accept", ("store a draft in the memory: PROJECT DRAFT_ID, or "
                                        "an import's or merge's DRAFT_ID alone")),
                            ("reject", "discard a draft (same arguments)")):
        cmd = mem.add_parser(name, help=help_text)
        cmd.add_argument("target", help="the project, or an import or merge draft id")
        cmd.add_argument("draft_id", nargs="?")
        if name == "accept":
            cmd.add_argument("--title")
            cmd.add_argument("--text")
            visibility = cmd.add_mutually_exclusive_group()
            visibility.add_argument("--public", action="store_true", help="confirm into the public directory")
            visibility.add_argument("--share", action="store_true",
                             help="store it in the group's memory instead of your own")
            cmd.add_argument("--keep-old", action="store_true",
                             help="store a project's draft without marking the entry it "
                                  "overturns stale")
    disc = groups.add_parser("disclose", help="write the AI-use statement and its evidence "
                                              "from the ledger")
    disc.add_argument("project", type=Path)
    disc.add_argument("--format", default="generic", choices=["generic", "paper", "thesis"])
    disc.add_argument("--lang", choices=["zh", "en"])
    disc.add_argument("--out", type=Path, help="directory (default workspace/reports)")
    ev = groups.add_parser("eval", help="evaluation sets").add_subparsers(
        dest="command", required=True)
    ev_trust = ev.add_parser("trust", help="measure the trust features on known cases: seal "
                                           "(offline), refs and novelty (literature services), "
                                           "rigor and memory (main-agent model)")
    ev_trust.add_argument("--only", action="append",
                          choices=["seal", "refs", "novelty", "rigor", "rigor-reviews", "memory", "memory-synthetic"])
    ev_trust.add_argument("--out", type=Path, help="write the full results as JSON")
    ev_review = ev.add_parser("review", help="compare the model's paper reviews with a "
                                             "venue's human reviewers (public OpenReview "
                                             "scores); you supply the papers' texts")
    ev_review.add_argument("--venue", required=True, help="as in `tarlab venue list`, e.g. ICLR")
    ev_review.add_argument("--year", type=int, action="append",
                           help="years to try, first usable wins (default: the last three)")
    ev_review.add_argument("--n", type=int, default=20, help="papers, half accepted")
    ev_review.add_argument("--seed", type=int, default=0)
    ev_review.add_argument("--papers", type=Path,
                           help="directory with <OpenReview id>.pdf/.txt/.md; without it the "
                                "sampled papers are listed for you to fetch")
    ev_review.add_argument("--out", type=Path, help="write the full results as JSON")
    ev_review.add_argument("--offline", action="store_true", help="cached venue data only")
    run = groups.add_parser("run", help="run a project until it finishes or is suspended")
    run.add_argument("project", type=Path)
    run.add_argument("--poll", type=float, default=30.0, help="seconds between checks")
    say = groups.add_parser("say", help="message the main agent")
    say.add_argument("project", type=Path)
    say.add_argument("message")
    say.add_argument("--now", action="store_true",
                     help="wake the main agent even while a work order is running")
    status = groups.add_parser("status", help="show project state")
    status.add_argument("project", type=Path)
    status.add_argument("--json", action="store_true", help="print JSON")
    for name, help_text in (("inbox", "list questions waiting for you"),
                            ("resume", "resume a suspended project"),
                            ("pause", "pause after the current work order"),
                            ("stop", "stop the running work order now and pause")):
        groups.add_parser(name, help=help_text).add_argument("project", type=Path)
    final = groups.add_parser(
        "final", help="sealed final evaluation: readiness check and dry-run stamp"
    ).add_subparsers(dest="command", required=True)
    for name, help_text in (
            ("check", "say what still blocks sealing eval/final/ (exit 1 if anything)"),
            ("stamp", ("record the current eval/final/ hashes in eval/final/dry_run.json, "
                      "then check"))):
        final.add_parser(name, help=help_text).add_argument(
            "workspace", type=Path, nargs="?", default=Path("."))
    tex = groups.add_parser(
        "tex", help="LaTeX builds (local TeX Live latexmk/pdflatex; Tectonic as fallback)"
    ).add_subparsers(dest="command", required=True)
    tex_build = tex.add_parser("build", help="compile a paper directory to PDF")
    tex_build.add_argument("paper_dir", type=Path)
    tex_build.add_argument("--main", default="main.tex")
    tex_diff = tex.add_parser("diff", help="a marked-up comparison of two versions of a paper "
                                           "(latexdiff), compiled in the new version's "
                                           "directory as diff.pdf")
    tex_diff.add_argument("old_dir", type=Path)
    tex_diff.add_argument("new_dir", type=Path)
    tex_diff.add_argument("--main", default="main.tex")
    tex_check = tex.add_parser(
        "check", help="pre-submission check: clean-copy build, log, fonts, pages, "
        "bibliography, optional anonymity; exit 1 on any FAIL")
    tex_check.add_argument("paper_dir", type=Path)
    tex_check.add_argument("--main", default="main.tex")
    tex_check.add_argument("--page-limit", type=int, default=None,
                           help="maximum pages including references")
    tex_check.add_argument("--min-citations", type=int, default=None,
                           help="warn below this many cited works (default 15 for 6+ pages, "
                           "else 8)")
    tex_check.add_argument("--venue", default=None,
                           help="take the page limit and anonymity from the venue's entry in "
                           "tar_lab/templates/venues/index.toml (e.g. ICLR, IJCAI)")
    tex_check.add_argument("--anonymous", action="store_true",
                           help="flag author names, emails, GitHub links, acknowledgements")
    tex_check.add_argument("--workspace", type=Path, default=None,
                           help="workspace with figures/spec.toml (default: the paper's "
                           "parent directory)")
    tex_check.add_argument("--arxiv", action="store_true",
                           help="build with arXiv's TeX Live and check the upload package")
    tex_check.add_argument("--no-verify-refs", action="store_true",
                           help="skip looking cited entries up in Crossref, arXiv, OpenAlex, "
                           "Semantic Scholar and DBLP (offline)")
    tex_check.add_argument("--json", action="store_true", help="print JSON")
    bl = groups.add_parser(
        "baselines", help="where each baseline comes from (eval/final/baselines.toml)"
    ).add_subparsers(dest="command", required=True)
    bl_check = bl.add_parser("check", help="validate the manifest; --online also checks "
                             "GitHub repositories, commits, licences and PyPI releases")
    bl_check.add_argument("--workspace", type=Path, default=Path("."))
    bl_check.add_argument("--online", action="store_true")
    refs = groups.add_parser(
        "refs", help="bibliography checks against scholarly databases"
    ).add_subparsers(dest="command", required=True)
    refs_check = refs.add_parser("check", help="look every cited entry up (Crossref with "
                                 "retractions, arXiv, OpenAlex, Semantic Scholar, DBLP); "
                                 "exit 1 on a retracted, mismatched or unknown entry")
    refs_check.add_argument("paper_dir", type=Path)
    refs_check.add_argument("--main", default="main.tex")
    refs_check.add_argument("--json", action="store_true", help="print JSON")
    tex_arxiv = tex.add_parser("arxiv", help="write the arXiv upload package (.tar.gz) after "
                               "the --arxiv check")
    tex_arxiv.add_argument("paper_dir", type=Path)
    tex_arxiv.add_argument("--main", default="main.tex")
    tex_arxiv.add_argument("-o", "--out", type=Path, default=None,
                           help="default: <paper>/../reports/arxiv.tar.gz")
    tex_render = tex.add_parser("render", help="render the built PDF's pages to PNG for "
                                "visual review")
    tex_render.add_argument("paper_dir", type=Path)
    tex_render.add_argument("--main", default="main.tex")
    tex_render.add_argument("--out", type=Path, default=None,
                            help="output directory (default: <paper>/../reports/paper_pages)")
    tex_render.add_argument("--dpi", type=int, default=110)
    figs = groups.add_parser(
        "figures", help="paper figures and tables generated from data (figures/spec.toml)"
    ).add_subparsers(dest="command", required=True)
    figs.add_parser("setup", help="create the pinned figures environment "
                    "(matplotlib, numpy, pandas, scipy, statsmodels) with uv")
    figs_build = figs.add_parser("build", help="run every figure/table script, copy the "
                                 "results into <paper>/generated/, record provenance")
    figs_build.add_argument("--workspace", type=Path, default=Path("."))
    figs_build.add_argument("--paper", type=Path, default=None,
                            help="paper directory (default: <workspace>/paper if present)")
    figs_build.add_argument("--only", action="append", default=None, metavar="ID",
                            help="build only this artifact (repeatable)")
    stats = groups.add_parser(
        "stats", help="statistics over results with scipy/statsmodels (analysis/stats.toml)"
    ).add_subparsers(dest="command", required=True)
    stats_run = stats.add_parser("run", help="compute every declared comparison and write "
                                 "results/stats/<id>.json")
    stats_run.add_argument("--workspace", type=Path, default=Path("."))
    stats_run.add_argument("--spec", type=Path, default=None,
                           help="comparison spec (default: analysis/stats.toml)")
    stats_run.add_argument("--only", action="append", default=None, metavar="ID")
    ven = groups.add_parser(
        "venue", help="venue ranks, deadlines, page limits and templates from public data "
        "(ccfddl/ccf-deadlines, tar_lab/templates/venues)"
    ).add_subparsers(dest="command", required=True)
    ven_list = ven.add_parser("list", help="upcoming deadlines")
    ven_list.add_argument("--ccf", default="A,B", help="ranks, comma-separated (default A,B)")
    ven_list.add_argument("--sub", default="AI", help="CCF area: " + "AI, CG, CT, DB, DS, HI, MX, NW, SC, SE" + ", or all (default AI)")
    ven_list.add_argument("--days", type=float, default=365)
    ven_show = ven.add_parser("show", help="everything known about one venue")
    ven_show.add_argument("name", nargs="+")
    for vp in (ven_list, ven_show):
        vp.add_argument("--offline", action="store_true", help="use the cached data only")
        vp.add_argument("--json", action="store_true", help="print JSON")
    rev = groups.add_parser(
        "review", help="review aids from public review data").add_subparsers(
        dest="command", required=True)
    cal = rev.add_parser("calibrate", help="place a score on the venue's real rating scale "
                         "(OpenReview scores via papercopilot/paperlists) and list the most "
                         "similar submissions with their ratings and decisions")
    cal.add_argument("paper_dir", type=Path, nargs="?", default=Path("paper"))
    cal.add_argument("--venue", required=True, help="e.g. ICLR, NeurIPS, \"ICLR 2027 workshop\"")
    cal.add_argument("--year", type=int, default=None,
                     help="data year (default: the newest year with decisions)")
    cal.add_argument("--text", default=None, help="title and abstract, instead of the paper")
    cal.add_argument("--score", type=float, default=None,
                     help="a mean rating to place on the scale")
    cal.add_argument("-k", type=int, default=10, help="similar submissions to list")
    cal.add_argument("--no-review-texts", action="store_true",
                     help="skip OpenReview review texts even with an account")
    cal.add_argument("-o", "--out", type=Path, default=None,
                     help="write <out>.md and <out>.json (default: reports/calibration)")
    cal.add_argument("--offline", action="store_true")
    comp = groups.add_parser(
        "compute", help="rented compute (cloud GPUs): provider, policy and quotes"
    ).add_subparsers(dest="command", required=True)
    comp.add_parser("status", help="configured provider and spending policy (compute.toml)")
    comp_quote = comp.add_parser("quote", help="price a GPU at the configured provider and "
                                 "say whether the policy would allow it")
    comp_quote.add_argument("gpu")
    comp_quote.add_argument("--hours", type=float, default=1.0)
    comp_quote.add_argument("--count", type=int, default=1)
    comp_quote.add_argument("--budget-left", type=float, default=0.0,
                            help="project budget left, US dollars")
    svc = groups.add_parser("service", help="keep a project running as a systemd user service"
                            ).add_subparsers(dest="command", required=True)
    for name, help_text in (("install", "install, enable and start the service"),
                            ("uninstall", "stop and remove the service"),
                            ("start", "start the service"), ("stop", "stop the service"),
                            ("status", "show the service state")):
        svc.add_parser(name, help=help_text).add_argument("project", type=Path)
    groups.add_parser("notify-test", help="send a test notification (console and email)")
    reply = groups.add_parser("reply", help="answer a question or approval")
    reply.add_argument("project", type=Path)
    reply.add_argument("qid")
    reply.add_argument("answer")
    reply.add_argument("--own", action="store_true",
                       help="the answer is your own topic, plan or claims (a reviewer checks it)")

    project = groups.add_parser("project", help="research projects").add_subparsers(
        dest="command", required=True)
    project.add_parser("init", help="create a project directory").add_argument(
        "project", type=Path)

    order = groups.add_parser("order", help="work orders").add_subparsers(
        dest="command", required=True)
    add = order.add_parser("add", help="submit a work order")
    add.add_argument("project", type=Path)
    add.add_argument("--id", required=True)
    add.add_argument("--goal", required=True)
    add.add_argument("--role", default="engineer")
    add.add_argument("--executor", default="codex")
    add.add_argument("--deliverable", action="append", default=[])
    add.add_argument("--acceptance", default="The deliverables exist and work.")
    add.add_argument("--minutes", type=float, default=10)
    add.add_argument("--max-tokens", type=int)
    add.add_argument("--param", action="append", default=[],
                     help="executor setting KEY=JSON (plain strings need no quotes)")
    for name, help_text in (("run", "run pending orders, resuming interrupted ones"),
                            ("status", "show order states")):
        order.add_parser(name, help=help_text).add_argument("project", type=Path)
    events = order.add_parser("events", help="dump ledger events")
    events.add_argument("project", type=Path)
    events.add_argument("--order")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    commands = next(a for a in parser._actions
                    if isinstance(a, argparse._SubParsersAction)).choices
    if any(a in ("-p", "--print") or a.startswith("--print=") for a in argv):
        return _print_mode(argv)
    if not argv or (argv[0] not in commands and argv[0] not in ("-h", "--help")):
        argv = ["ui", *argv]
    args = parser.parse_args(argv)
    if args.group == "ui":
        return _tui(args.project, args.lang)
    # The SDK logs a traceback for every failed OAuth flow; the CLI reports the error itself.
    logging.getLogger("mcp.client.auth").setLevel(logging.CRITICAL)
    if args.group == "engine":
        if args.command == "compare":
            return _engine_compare(args.run_dirs)
        return _engine_summary(args.run_dir)
    if args.group == "memory":
        return _memory_command(args)
    if args.group == "disclose":
        paths = projects.disclose(args.project, args.format, args.lang, args.out)
        print("\n".join(f"{k}: {v}" for k, v in paths.items()))
        return 0
    if args.group == "eval":
        return _eval_command(args)
    if args.group == "project":
        _init_project(args.project)
        print(f"Project ready: {args.project}")
        return 0
    if args.group == "order":
        return _order_command(args)
    if args.group == "literature":
        if args.command == "status":
            from .integrations.literature.status import run as literature_status

            text, code = literature_status(args.online, args.json)
            print(text)
            return code
        from .integrations.literature import Literature
        from .integrations.literature.server import run_stdio as literature_stdio

        if args.command == "serve":
            literature_stdio(args.ledger, args.order)
            return 0
        _print_json(anyio.run(Literature().search, args.query, args.limit, args.year_from))
        return 0
    if args.group == "remote":
        return _remote_command(args)
    if args.group == "api":
        from .integrations.api import ApiConfig
        from .integrations.api import executors as api_executors
        from .integrations.api.smoke import run as smoke

        config = ApiConfig.load()
        name = f"api:{args.profile}" if args.profile else "api"
        executor = api_executors(config).get(name)
        if executor is None:
            print(f"No profile {args.profile or '(default)'} in {config.path}", file=sys.stderr)
            return 1
        if (problem := executor.unavailable()):
            print(problem, file=sys.stderr)
            return 1
        print(f"{executor.name}: {executor.model} at {executor.profile.base_url} "
              f"(wire {executor.profile.wire})")
        checks = smoke(executor)
        print("\n".join(c.line(executor) for c in checks))
        return 0 if all(c.ok for c in checks) else 1
    if args.group == "doctor":
        from .core import preflight
        from .orchestration.lab import ROLES

        executors = _executors()
        tiers = _tiers(executors)
        main_agent = _main_executor(executors)
        dispatcher = _dispatcher_executor(executors, main_agent)
        roles_on: dict[str, frozenset[str]] = {}
        for role, card in ROLES.items():
            roles_on[tiers[card.tier]] = roles_on.get(tiers[card.tier], frozenset()) | {role}
        for agent in filter(None, (main_agent, dispatcher)):
            roles_on[agent] = preflight.ALL_ROLES  # the main agents decide for every stage
        findings = preflight.run(preflight.requirements(roles_on, roles_on, online=args.online))
        print(f"Main agent: {main_agent}; dispatcher: {dispatcher or 'none'}")
        print(f"Tiers: {', '.join(f'{t}={n}' for t, n in tiers.items())}")
        print("\n".join(f.line() for f in findings))
        return 1 if preflight.blocking(findings) else 0
    if args.group == "devin":
        from .integrations.cli_agents.devin import read_quota

        quota = read_quota()
        if args.json:
            _print_json(quota)
        elif not quota:
            print("Could not read the quota (is `devin auth status` logged in?)",
                  file=sys.stderr)
        for period, q in quota.items():
            if not args.json:
                print(f"{period}: {q['used_percent']:g}% used, "
                      f"{100 - q['used_percent']:g}% left"
                      + (f", resets in {q['resets_in']}" if q["resets_in"] else ""))
        return 0 if quota else 1
    if args.group == "final":
        from .core import seal

        if args.command == "stamp":
            if not (args.workspace / seal.DRY_RUN).is_file():
                print(f"{seal.DRY_RUN} is missing; write it first (see the engineer guide).",
                      file=sys.stderr)
                return 1
            seal.stamp_dry_run(args.workspace)
        problems = seal.problems(args.workspace)
        print("\n".join(f"- {p}" for p in problems) if problems else "Ready to seal.")
        return 1 if problems else 0
    if args.group == "tex":
        if args.command == "diff":
            from .tools import tex as tex_tools

            made = tex_tools.diff(args.old_dir, args.new_dir, args.main)
            if made.pdf is None:
                print(f"No comparison built (exit {made.returncode}); see {made.log}",
                      file=sys.stderr)
                return 1
            print(f"Comparison: {made.pdf}")
            return 0
        if args.command == "check":
            from .tools.paper_check import check_paper

            report = check_paper(args.paper_dir, args.main, args.page_limit, args.anonymous,
                                 workspace=args.workspace, arxiv=args.arxiv,
                                 min_citations=args.min_citations,
                                 verify_refs=not args.no_verify_refs, venue=args.venue)
            if args.json:
                _print_json(report.to_dict())
            else:
                print(report.render())
            return 0 if report.ok else 1
        if args.command == "arxiv":
            from .tools.paper_check import check_paper

            out = args.out or args.paper_dir.resolve().parent / "reports" / "arxiv.tar.gz"
            out.unlink(missing_ok=True)
            report = check_paper(args.paper_dir, args.main, arxiv=True, arxiv_out=out)
            print(report.render())
            if report.ok and out.is_file():
                print(f"arXiv package: {out}")
                return 0
            out.unlink(missing_ok=True)
            print("No package written: fix the FAILs above.", file=sys.stderr)
            return 1
        if args.command == "render":
            from .tools.paper_check import render_pages

            pdf = args.paper_dir / f"{Path(args.main).stem}.pdf"
            if not pdf.is_file():
                print(f"{pdf} not found: run `tarlab tex build` first", file=sys.stderr)
                return 1
            out = args.out or args.paper_dir.resolve().parent / "reports" / "paper_pages"
            pages = render_pages(pdf, out, args.dpi)
            print(f"{len(pages)} page(s) rendered to {out}")
            return 0
        result = build_tex(args.paper_dir, args.main)
        print(f"PDF: {result.pdf} (engine: {result.engine})" if result.pdf
              else f"Build failed; see {result.log}")
        return 0 if result.pdf else 1
    if args.group == "figures":
        from .figures import build as figures

        if args.command == "setup":
            return figures.setup()
        paper = args.paper or args.workspace / "paper"
        built = figures.build(args.workspace, paper if paper.is_dir() else None, args.only)
        print(built.render())
        return 0 if built.ok else 1
    if args.group == "baselines":
        from .core import baselines

        local, remote = baselines.check(args.workspace, args.online)
        for line in local:
            print(f"FAIL  {line}")
        for line in remote:
            print(f"WARN  {line}")
        if not local:
            print("Baseline manifest OK" + ("" if args.online else
                                            " (add --online to check repositories)"))
        return 1 if local else 0
    if args.group == "refs":
        from .tools import refcheck
        from .tools.paper_check import read_sources, reference_check

        if not (args.paper_dir / args.main).is_file():
            print(f"{args.main} not found in {args.paper_dir}", file=sys.stderr)
            return 2
        verdicts = refcheck.verify(args.paper_dir, read_sources(args.paper_dir))
        check = reference_check(verdicts)
        if args.json:
            _print_json({"status": check.status, "summary": check.summary,
                         "entries": [asdict(v) for v in verdicts]})
        else:
            print(f"{check.status}  {check.summary}")
            print("\n".join(f"  {d}" for d in check.details))
        return 1 if check.status == "FAIL" else 0
    if args.group == "venue":
        return _venue_command(args)
    if args.group == "review":
        return _calibrate_command(args)
    if args.group == "compute":
        return _compute_command(args)
    if args.group == "stats":
        from .figures.build import run_stats

        return run_stats(args.workspace, args.spec, args.only)
    if args.group == "service":
        return _service_command(args)
    if args.group == "notify-test":
        try:
            default_notifier().notify("Test notification", "TAR-Lab can reach you here.")
        except NotificationError as exc:
            print(f"Notification failed: {exc}\nAn SSL/EOF error usually means a proxy (e.g. "
                  "Clash in global/TUN mode) is routing SMTP through a node that blocks mail "
                  "ports; send the SMTP host directly.", file=sys.stderr)
            return 1
        print("Sent.")
        return 0
    if args.group == "revise":
        try:
            _print_json(projects.revise(args.project, args.reviews, args.hours, args.extra_budget))
        except (OSError, ValueError) as exc:
            print(exc, file=sys.stderr)
            return 1
        return 0
    if args.group == "repro":
        from .orchestration import repro

        try:
            if args.command == "pack":
                packed = repro.pack(args.project, args.out, max_file_mb=args.max_file_mb, portable=args.portable)
                print(f"Packed {len(packed['files'])} files into {args.out} "
                      f"({len(packed['left_out'])} left out, listed in REPRODUCE.md).")
                if not packed["sealed_final_evaluations"]:
                    print("note: the ledger records no sealed final evaluation.")
                return 0
            if args.command == "verify":
                verified = repro.verify(args.pack)
                for kind in ("missing", "changed", "extra"):
                    for path in verified[kind]:
                        print(f"{kind}: {path}")
                print(f"{verified['files']} files listed; "
                      + ("all match." if verified["ok"] else "the package does NOT match."))
                return 0 if verified["ok"] else 1
            redone = repro.rerun(args.pack, args.workdir, args.command, rtol=args.rtol,
                                 timeout=args.timeout, data_dir=args.data_dir)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        for d in redone["differences"][:50]:
            print(f"differs: {d['file']} {d['key']}: {d['original']} -> {d['rerun']}")
        for key in ("files_that_differ_but_are_not_json", "missing_in_rerun", "new_in_rerun",
                    "sealed_files_changed_by_the_rerun"):
            for path in redone[key]:
                print(f"{key.replace('_', ' ')}: {path}")
        print(f"exit {redone['returncode']}, {redone['numbers_compared']} numbers compared, "
              f"{len(redone['differences'])} differ; log {redone['log']}")
        print("The final numbers are reproduced." if redone["match"] and not redone["returncode"]
              else "NOT reproduced.")
        return 0 if redone["match"] and not redone["returncode"] else 1
    if args.group == "rebuttal":
        from dataclasses import asdict as _asdict

        from .tools import rebuttal

        ws = args.workspace / "workspace" if (args.workspace / "ledger.sqlite").is_file() \
            else args.workspace
        found = rebuttal.check(ws, args.submitted)
        if args.json:
            _print_json([_asdict(c) for c in found])
        else:
            for c in found:
                print(f"{c.status:4}  {c.name:9} {c.summary}")
                for d in c.details[:20]:
                    print(f"        {d}")
        return 1 if any(c.status == "FAIL" for c in found) else 0
    if args.group == "lineage":
        from .orchestration import lineage

        try:
            nodes = projects.lineage(args.paths)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 1
        if args.svg:
            args.svg.write_bytes(lineage.svg(nodes))
        elif args.json:
            _print_json(nodes)
        else:
            print(lineage.render(nodes))
        return 0
    if args.group in ("new", "run", "status", "inbox", "reply", "resume", "say", "pause", "submit",
                      "stop"):
        return _lab_command(args)
    if args.command == "serve":
        run_stdio(args.ledger, args.order)
        return 0
    if args.command == "workspace":
        lab = _lab(args.project)
        charter = lab.charter()
        if charter is None:
            raise SystemExit("project has no charter yet")
        print(anyio.run(create_project_workspace, lab.ledger, f"TAR-Lab: {charter.title}"))
        return 0
    settings = UndermindSettings.from_env()
    policy = ToolPolicy(mode="read_write" if getattr(args, "allow_write", False) else "read_only")
    try:
        if args.command == "login":
            return anyio.run(_undermind_login, settings, not args.no_browser)
        if args.command == "status":
            return _undermind_status(settings)
        if args.command == "logout":
            removed = FileTokenStorage(settings.credentials_path).clear()
            print("Credentials deleted." if removed else "No stored credentials.")
            return 0
        if args.command == "tools":
            return anyio.run(_undermind_tools, settings, policy, args.json)
        arguments = json.loads(args.args)
        if not isinstance(arguments, dict):
            raise SystemExit("--args must be a JSON object")
        return anyio.run(_undermind_call, settings, policy, args.tool, arguments)
    except LoginRequiredError as exc:
        print(exc, file=sys.stderr)
        return 2


def _memory_command(args: argparse.Namespace) -> int:
    from .memory.store import Memory

    memory = Memory.configured()
    try:
        if args.command == "list":
            entries = memory.entries(merged=args.all)
            if args.json:
                _print_json([e.to_dict() for e in entries])
            else:
                print("\n".join(e.line(200) for e in entries) or f"No entries in {memory.root}.")
        elif args.command == "search":
            print("\n".join(e.line() for e in memory.search(args.query, 10)) or "No match.")
        elif args.command == "show":
            _print_json(memory.get(args.id).to_dict())
        elif args.command == "retire":
            print(memory.retire(args.id, args.reason).line())
        elif args.command == "delete":
            memory.delete(args.id)
            print(f"Deleted {args.id}.")
        elif args.command == "stats":
            rows = projects.memory_stats(memory)
            if args.json:
                _print_json(rows)
            else:
                print("used  shown  projects  last used or shown  entry")
                for r in rows:
                    print(f"{r['used']:4}  {r['shown']:5}  {r['shown_projects']:8}  "
                          f"{r['last'][:10] or '-':18}  [{r['id']}] {r['kind']}"
                          f"{' (stale)' if r['status'] == 'stale' else ''}: {r['title'][:80]}")
                never = sum(1 for r in rows if not r["shown"])
                print(f"{len(rows)} entries; {never} never shown to a project, "
                      f"{sum(1 for r in rows if r['shown'] and not r['used'])} shown but never "
                      "named by a decision. Counting started with this version.")
        elif args.command == "tidy":
            out = projects.tidy_memory(args.lang, memory)
            cost = f"${out['usd']:.2f}" if out["usd"] is not None else "unpriced"
            print(f"Review {out['review']} ({out['model']}, {cost}): {len(out['drafts'])} "
                  f"merges proposed, {len(out['conflicts'])} contradictions.")
            _print_drafts(out["drafts"])
            for c in out["conflicts"]:
                print(f"contradiction between {', '.join(c['ids'])}: {c['what']}")
            for note in out["notes"]:
                print(f"note: {note}")
            if out["drafts"]:
                print("Merge or leave each: `tarlab memory accept <draft id>` / `reject`; the "
                      "merged entries stay on disk (`tarlab memory list --all`).")
            if out["conflicts"]:
                print("Contradictions are yours to settle: `tarlab memory retire <id> --reason "
                      "...` marks the one that no longer holds.")
        elif args.command == "maintain":
            from .memory.maintenance import exchange
            if not args.exchange and not args.tidy:
                raise ValueError("select --exchange or --tidy")
            report = exchange(memory, args.exchange) if args.exchange else {}
            pending_merge = any(d["state"] == "pending" for d in memory.merge_drafts())
            if args.tidy and not pending_merge and len(memory.entries(stale=False)) >= 2:
                report["review"] = projects.tidy_memory(args.lang, memory)
            _print_json(report)
        elif args.command == "absorb":
            absorbed = memory.absorb(args.source, "group" if args.share else "private")
            print(f"{len(absorbed['added'])} entries added, {len(absorbed['same'])} already here, "
                  f"{len(absorbed['differs'])} here with other content, {len(absorbed['skipped'])} "
                  "skipped.")
            for i in absorbed["differs"]:
                print(f"differs (yours kept): {i}")
            for line in absorbed["skipped"]:
                print(f"skipped: {line}")
            if absorbed["added"]:
                print("`tarlab memory tidy` looks for duplicates and contradictions among "
                      "the entries.")
        elif args.command == "share":
            print(memory.share(args.id, "public" if args.public else "group").line())
        elif args.command == "unshare":
            print(f"Back in your own memory ({memory.root}):\n{memory.unshare(args.id).line()}")
        elif args.command == "onboard":
            out = projects.onboard(args.direction, args.lang, memory, limit=args.limit)
            if args.out:
                args.out.write_text(out["text"], encoding="utf-8")
                print(f"Wrote {args.out}.")
            else:
                print(out["text"])
            cost = f"${out['usd']:.2f}" if out["usd"] is not None else "unpriced"
            print(f"{len(out['entries'])} entries used, {out['dropped']} statements dropped for "
                  f"missing source support ({out['model']}, {cost}).", file=sys.stderr)
            if out["error"]:
                print(f"warning: the model failed, entries listed as they are ({out['error']})",
                      file=sys.stderr)
        elif args.command == "handoff":
            _handoff(args, memory)
        elif args.command == "export":
            text = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in memory.export())
            if args.file:
                args.file.write_text(text, encoding="utf-8")
                print(f"Wrote {len(memory.export())} entries to {args.file}.")
            else:
                print(text, end="")
        elif args.command == "recall":
            from .memory import recall

            executors = _executors()
            model = cast(recall.JsonModel, executors[_main_executor(executors)])
            with tempfile.TemporaryDirectory() as tmp:
                got = recall.pick(model, memory, args.query, args.limit, cwd=Path(tmp),
                                  log_dir=Path(tmp))
            for e in got.entries:
                print(e.line(300) + (f"\n  why: {got.why[e.id]}" if got.why.get(e.id) else ""))
            if not got.entries:
                print("Nothing relevant.")
            if got.error:
                print(f"warning: the model failed, keyword matches shown ({got.error})",
                      file=sys.stderr)
        elif args.command == "import" and args.dry_run:
            from .memory import ingest

            material = ingest.collect(args.paths)
            print(f"Would send {material.size} characters from {len(material.files)} files to "
                  "the main agent's model:")
            print("\n".join(f"  {f['label']} ({f['bytes']} bytes)" for f in material.files))
            if material.notes:
                print("Left out or cut:\n" + "\n".join(f"  {n}" for n in material.notes))
            print("\n--- the text as sent (secrets masked) ---\n" + material.text)
        elif args.command == "import":
            out = projects.import_memory(args.paths, args.note, args.lang, memory)
            cost = f"${out['usd']:.2f}" if out["usd"] is not None else "unpriced"
            print(f"Import {out['import']} ({out['model']}, {cost}): {len(out['drafts'])} "
                  "drafts.")
            _print_drafts(out["drafts"])
            print("Store or discard each: `tarlab memory accept <draft id>` / `reject`; "
                  "`--title`/`--text` edit it first.")
        elif args.command == "profile":
            if args.set:
                text = (sys.stdin.read() if str(args.set) == "-"
                        else args.set.read_text(encoding="utf-8"))
                memory.set_profile(text, "group" if args.for_group else "private")
                print("Profile written to "
                      f"{(memory.group or memory.root) / 'profile.md' if args.for_group else memory.profile_path}.")
            elif args.for_group:
                print(memory.group_profile() or "No group profile yet.")
            else:
                print(memory.profile() or f"No profile yet ({memory.profile_path}).")
        elif args.command == "drafts":
            if args.project is None:
                _print_drafts([*memory.import_drafts(), *memory.merge_drafts()])
            else:
                _print_drafts(projects.memory_drafts(args.project))
        elif args.command == "draft":
            drafts = projects.draft_memories(args.project)
            print(f"{len(drafts)} drafts; review them with `tarlab memory drafts "
                  f"{args.project}`.")
        elif args.command == "accept":
            scope = "public" if args.public else "group" if args.share else "private"
            if args.draft_id is None and args.target.startswith("t"):
                entry_id = memory.accept_merge(args.target, title=args.title, text=args.text)
                scope = memory.get(entry_id).scope
            elif args.draft_id is None:
                entry_id = memory.accept_import(args.target, scope=scope, title=args.title,
                                                text=args.text)
            else:
                entry_id = projects.accept_memory(
                    Path(args.target), args.draft_id, scope=scope, title=args.title,
                    text=args.text, overturns="" if args.keep_old else None)["entry_id"]
            print(f"Added to {memory.profile_path}." if entry_id == "profile"
                  else f"Stored as {entry_id} in {memory.directory(scope)}.")
        else:
            if args.draft_id is None and args.target.startswith("t"):
                memory.reject_merge(args.target)
            elif args.draft_id is None:
                memory.reject_import(args.target)
            else:
                projects.reject_memory(Path(args.target), args.draft_id)
            print(f"Discarded {args.draft_id or args.target}.")
    except (KeyError, ValueError) as exc:
        print(str(exc).strip("'\""), file=sys.stderr)
        return 1
    finally:
        for problem in dict.fromkeys(memory.problems):
            print(problem if problem.startswith("warning: ")
                  else f"warning: {memory.root}/{problem}", file=sys.stderr)
    return 0


def _handoff(args: argparse.Namespace, memory: Any) -> None:
    from .orchestration import handoff

    report = projects.handoff(args.paths, memory, draft=args.draft)
    if args.archive:
        report["archived"] = handoff.archive(memory)
        report["held"] = handoff.check([], memory)["held"]
    if args.json:
        _print_json(report)
        return
    print(f"Handoff for {report['user'] or '(no user name)'}"
          + (f"; group memory {report['group']}" if report["group"] else
             "; no group memory configured (TARLAB_GROUP_MEMORY_DIR)") + ".")
    for p in report["projects"]:
        label = f"{p['title'] or '(no title)'} [{p['status']}] {p['root']}"
        if not handoff.open_items(p):
            print(f"\n- {label}: nothing open ({p['entries']} entries).")
            continue
        print(f"\n- {label}: {p['entries']} entries")
        if p["never_drafted"]:
            print("  never drafted from: `tarlab memory draft <project>` (or --draft)")
        for d in p["pending_drafts"]:
            print(f"  draft waiting: [{d['draft_id']}] {d['kind']}: {d['title']}")
        for o in p["failed_unrecorded"]:
            print(f"  {o['status']} order no entry records: {o['order']} ({o['role']}) "
                  f"{o['summary'] or o['goal']}")
        for d in p["decisions_unrecorded"]:
            print(f"  decision without a memory entry: event:{d['seq']} {d['kind']} {d['what']}")
        for d in p.get("new_drafts", []):
            print(f"  new draft: {d}")
        if p.get("draft_error"):
            print(f"  drafting failed: {p['draft_error']}")
    if report["private"]:
        print(f"\n{len(report['private'])} personal entries outside the shared library; "
              "share the ones the group should keep with `tarlab memory share <id>`:")
        for e in report["private"]:
            print(f"  [{e['id']}] {e['kind']}{' (stale)' if e['status'] == 'stale' else ''}: "
                  f"{e['title'][:100]}")
    for i, notes in report.get("archived", {}).items():
        for note in notes:
            print(f"archived [{i}] {note}")
    if report["held"]:
        print(f"\n{len(report['held'])} group entries rest on files only you hold; "
              "`tarlab memory handoff --archive` copies them into the group's directory:")
        for e in report["held"]:
            print(f"  [{e['id']}] {e['title'][:80]}: {', '.join(e['sources'])}")


def _print_drafts(drafts: Sequence[Mapping[str, Any]]) -> None:
    for d in drafts:
        tags = f"\n  tags: {', '.join(d.get('tags', []))}" if d.get("tags") else ""
        if d.get("merges"):
            rests = f"merges: {', '.join(d['merges'])} ({d.get('why', '')})"
        else:
            rests = f"evidence: {', '.join(d.get('evidence', [])) or '-'}"
        if d.get("overturns"):
            rests += f"\n  overturns: {d['overturns']} (marked stale when you accept)"
        print(f"[{d['draft_id']}] {d['state']:8} {d['kind']}: {d['title']}\n  "
              f"{d['text'][:600]}{tags}\n  {rests}")
    if not drafts:
        print("No drafts.")


def _remote_command(args: argparse.Namespace) -> int:
    from .remote import config
    from .remote.transport import Transport

    if args.command == "serve":
        from .remote.server import run_stdio as remote_stdio

        remote_stdio(args.ledger, args.order, args.workspace, args.final)
        return 0
    try:
        hosts = config.load()
    except config.RemoteError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not hosts:
        print(f"No machines configured; see `{config.config_path()}` "
              "(format in tar_lab/remote/config.py).")
        return 0
    if args.host is None:
        for h in hosts.values():
            print(f"{h.name}: ssh {h.ssh}, {h.workdir}, {h.gpu or '?'}, "
                  f"{h.price_note or 'no price'} ({h.billing}, start {h.start})")
        return 0
    host = hosts.get(args.host)
    if host is None:
        print(f"No machine {args.host!r} in {config.config_path()}", file=sys.stderr)
        return 1
    try:
        facts = Transport(host).probe()
    except config.RemoteError as exc:
        print(f"{host.name}: {exc}", file=sys.stderr)
        return 1
    print(f"{host.name}: reachable; GPU {facts['gpu']}; disk {facts['disk']}")
    return 0


def _eval_review(args: argparse.Namespace) -> int:
    from .evals import review
    from .tools import calibration, venues
    from .tools.datacache import DataUnavailable

    entry = venues.catalog(offline=args.offline).find(args.venue)
    if entry is None or not entry.paperlists:
        print(f"No public review scores are known for {args.venue!r}.", file=sys.stderr)
        return 1
    now = datetime.now(UTC).year
    try:
        papers, source, _ = calibration.latest(
            entry.paperlists, args.year or [now, now - 1, now - 2], offline=args.offline)
    except DataUnavailable as exc:
        print(f"No usable review data: {exc}", file=sys.stderr)
        return 1
    if args.n < 2:
        print("request at least two papers for the balanced sample", file=sys.stderr)
        return 1
    chosen = review.sample(papers, args.n, args.seed)
    if len(chosen) != args.n:
        print("the venue has too few eligible papers for this sample", file=sys.stderr)
        return 1
    label = f"{entry.name} {source['year']}"
    if args.papers is None:
        print(f"{len(chosen)} papers sampled from {label} (seed {args.seed}). Put each one's "
              "text in a directory as <id>.pdf, .txt or .md and pass it with --papers:")
        for p in chosen:
            print(f"{p.id}\t{p.outcome}\thttps://openreview.net/pdf?id={p.id}\t{p.title[:80]}")
        return 0
    missing = [p.id for p in chosen if not review.paper_text(p.id, args.papers)]
    if not chosen or missing:
        print(f"Review inputs incomplete: {len(missing)} missing or unreadable: "
              + ", ".join(missing), file=sys.stderr)
        return 1
    held_out = {p.id for p in chosen}
    calibration_set = [p for p in papers if p.id not in held_out]
    if not calibration_set:
        print("no independent papers left for score calibration", file=sys.stderr)
        return 1
    summary = calibration.summarize(calibration_set)
    executors = _executors()
    model = cast(review.JsonModel, executors[_main_executor(executors)])
    with tempfile.TemporaryDirectory() as tmp:
        score = review.run_review(model, chosen, args.papers, venue=label,
                                  scale=summary["scale"], threshold=summary["threshold_band"],
                                  log_dir=Path(tmp))
    print(score.line())
    for row in score.cases:
        if "skipped" in row:
            print(f"skipped {row['id']}: {row['skipped']}", file=sys.stderr)
    print("Accepted papers' public PDFs are camera-ready versions, revised after the reviews; "
          "read these numbers as an upper bound on a small sample.")
    if args.out:
        args.out.write_text(json.dumps({**score.to_dict(), "source": source, "seed": args.seed,
                                        "model": getattr(model, "model", ""), "sample_size": len(chosen),
                                        "calibration_size": len(calibration_set)},
                                       ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


def _eval_command(args: argparse.Namespace) -> int:
    from .evals import trust

    if args.command == "review":
        return _eval_review(args)
    suites = args.only or list(trust.SUITES)
    scores = []
    for suite in suites:
        if suite == "seal":
            score = trust.run_seal()
        elif suite == "refs":
            score = trust.run_refs()
        elif suite == "novelty":
            score = trust.run_novelty()
        else:
            executors = _executors()
            model = cast(trust.JsonModel, executors[_main_executor(executors)])
            with tempfile.TemporaryDirectory() as tmp:
                if suite.startswith("rigor"):
                    score = trust.run_rigor(model, Path(tmp), reviews=suite == "rigor-reviews")
                else:
                    score = trust.run_memory(model, Path(tmp), field_cases=suite == "memory")
        print(score.line())
        scores.append(score.to_dict())
    if args.out:
        args.out.write_text(json.dumps(scores, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


def _venue_command(args: argparse.Namespace) -> int:
    from .tools import venues

    now = datetime.now(UTC)
    cat = venues.catalog(offline=args.offline)
    for w in cat.warnings:
        print(f"warning: {w}", file=sys.stderr)
    if args.command == "list":
        ranks = {r.strip().upper() for r in args.ccf.split(",") if r.strip()}
        subs = None if args.sub.lower() == "all" else {args.sub.upper()}
        rows = venues.upcoming(cat, now, ccf=ranks, subs=subs, days=args.days)
        if args.json:
            _print_json({"sources": cat.sources, "rounds": [
                {"venue": v.name, "ccf": v.ccf, "sub": v.sub, **asdict(r)} for v, r in rows]})
        else:
            print("\n".join(venues.round_line(v, r, now) for v, r in rows)
                  or "No upcoming deadlines match.")
        return 0
    query = " ".join(args.name)
    facts = venues.facts(query, now, cat)
    if args.json:
        _print_json(facts)
    else:
        print("\n".join(facts["lines"]))
        print("\n".join(f"warning: {w}" for w in facts["warnings"]))
    return 0 if facts["resolved"] or facts.get("ccf_level") else 1


def _calibrate_command(args: argparse.Namespace) -> int:
    from .integrations.literature.sources import LiteratureConfig
    from .tools import calibration, venues
    from .tools.datacache import DataUnavailable

    entry = venues.local_venue(args.venue)
    if not entry or not entry.get("paperlists"):
        print(f"No OpenReview score data known for {args.venue!r}; known: "
              + ", ".join(e["name"] for e in venues.local_index() if e.get("paperlists")),
              file=sys.stderr)
        return 2
    this_year = datetime.now(UTC).year
    years = [args.year] if args.year else list(range(this_year, this_year - 4, -1))
    query = args.text if args.text is not None else calibration.paper_query(args.paper_dir)
    config = LiteratureConfig.load()
    user, pw = config.get("OPENREVIEW_USERNAME"), config.get("OPENREVIEW_PASSWORD")
    creds = (user, pw) if user and pw and not args.no_review_texts else None
    try:
        cal = calibration.calibrate(entry["paperlists"], years, query, k=args.k,
                                    score=args.score, credentials=creds, offline=args.offline)
    except DataUnavailable as exc:
        print(f"No usable score data: {exc}", file=sys.stderr)
        return 1
    if venues.is_workshop(args.venue):
        cal.notes.append("the target is a workshop: these are main-conference scores; "
                         "workshops accept below this bar")
    out = args.out or Path("reports") / "calibration"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".md").write_text(cal.render(), encoding="utf-8")
    out.with_suffix(".json").write_text(json.dumps(cal.to_dict(), ensure_ascii=False,
                                                   indent=1), encoding="utf-8")
    print(cal.render())
    print(f"Written: {out.with_suffix('.md')} and {out.with_suffix('.json')}")
    return 0


def _compute_command(args: argparse.Namespace) -> int:
    from .core import compute

    try:
        policy = compute.Policy.load()
    except (compute.ComputeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 2
    if args.command == "status":
        print(f"config: {compute.config_path()}"
              f"{'' if compute.config_path().is_file() else ' (absent: defaults)'}")
        print("\n".join(f"{k}: {v}" for k, v in asdict(policy).items()))
        print(f"adapters: {', '.join(sorted(compute.PROVIDERS))}")
        return 0
    try:
        prov = compute.provider(policy)
        spec = compute.GpuSpec(args.gpu, args.count, max_hours=args.hours)
        quotes = prov.quote(spec)
    except compute.ComputeError as exc:
        print(exc, file=sys.stderr)
        return 1
    for q in quotes:
        auth = compute.authorize(spec, q, policy, budget_left_usd=args.budget_left,
                                 compute_spent_usd=0.0)
        verdict = ("allowed" if auth.allowed else "refused") + (
            ", needs the user's approval" if auth.needs_approval and auth.allowed else "")
        print(f"{q.provider} {q.gpu} ${q.usd_per_hour:.2f}/h, worst case "
              f"${auth.worst_case_usd:.2f} for {auth.hours:g} h: {verdict}")
        print("".join(f"  - {r}\n" for r in auth.reasons), end="")
    return 0 if quotes else 1


if __name__ == "__main__":
    raise SystemExit(main())
