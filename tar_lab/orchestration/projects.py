"""Programmatic interface to projects, for front ends other than the terminal.

Every function takes a project directory, works through the ledger and returns plain data
that serializes to JSON, so an HTTP, chat or e-mail front end only needs a thin wrapper.
Nothing here blocks on the user: questions go into the ledger and the call returns; the
answer is a later call. Calls that run the main agent (``advance``, ``run``) block for the
model and belong on a worker thread or process.

Typical flow::

    create(root, "write a world-model paper for a CCF B venue")
    advance(root)                      # the main agent writes the intake questions
    for q in intake(root)["questions"]: answer(root, q["qid"], "...")
    advance(root)                      # ... and drafts the charter
    confirm(root)                      # or reject(root, "feedback") and advance again
    run(root)                          # drive the project (or `tarlab service install`)
    pending(root); answer(root, qid, "..."); say(root, "..."); status(root)
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from tar_lab.agents.main_agent import JsonModel, MainAgent
from tar_lab.core import seal
from tar_lab.core.charter import ENTRIES, Charter, Entry
from tar_lab.core.ledger import Event, Ledger, OrderState
from tar_lab.core.machine import describe
from tar_lab.core.pricing import estimate_usd
from tar_lab.core.workorder import McpServer, WorkOrder
from tar_lab.memory.store import Memory

from . import executors as registry
from .kernel import Kernel, McpHook, Project
from .lab import Lab
from .notify import default_notifier


class NotAProject(ValueError):
    pass


LITERATURE_ROLES = frozenset({"researcher", "designer", "reviewer", "writer"})
_PROXY_ENV = ("HOME", "PATH", "USER", "LANG", "LC_ALL", "http_proxy", "https_proxy",
              "all_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


def mcp_hook(ledger: Ledger) -> McpHook:
    def mcp_for(order: WorkOrder) -> dict[str, McpServer]:
        if order.params.get("remote"):
            env = {k: v for k, v in os.environ.items()
                   if k in _PROXY_ENV or k in ("SSH_AUTH_SOCK", "XDG_CONFIG_HOME")}
            ws = Path(ledger.path).parent / "workspace"
            final = ("--final",) if order.params.get("final_eval") else ()
            return {"remote": McpServer(sys.executable, (
                "-m", "tar_lab.cli", "remote", "serve", "--ledger", str(ledger.path),
                "--order", order.id, "--workspace", str(ws), *final), env)}
        if order.role not in LITERATURE_ROLES:
            return {}
        env = {k: v for k, v in os.environ.items()
               if k in _PROXY_ENV or k.startswith(("TARLAB_UNDERMIND_", "TARLAB_OPENALEX_",
                                                    "TARLAB_S2_"))
               or k == "SEMANTIC_SCHOLAR_API_KEY"}
        scope = ("--ledger", str(ledger.path), "--order", order.id)
        servers = {}
        if any(e.kind == "undermind.workspace" for e in ledger.events()):
            servers["undermind"] = McpServer(
                sys.executable, ("-m", "tar_lab.cli", "undermind", "serve", *scope), env)
        servers["literature"] = McpServer(
            sys.executable, ("-m", "tar_lab.cli", "literature", "serve", *scope), env)
        return servers
    return mcp_for


def kernel(root: Path, on_attention: Callable[[str, OrderState], None] | None = None
           ) -> Kernel:
    project = Project(root)
    if not project.ledger_path.exists():
        raise NotAProject(f"{root} is not a TAR-Lab project; run `tarlab project init` first")
    ledger = Ledger(project.ledger_path)
    return Kernel(project, ledger, registry.build(),
                  on_attention=on_attention or (lambda _kind, _state: None),
                  mcp_for=mcp_hook(ledger), fallbacks=registry.fallbacks())


def open_lab(root: Path, on_attention: Callable[[str, OrderState], None] | None = None) -> Lab:
    k = kernel(root, on_attention)
    main = registry.main_executor(k.executors)
    machine = describe(k.project.root)
    agent = MainAgent(cast(JsonModel, k.executors[main]), k.project.root, machine)
    second = registry.dispatcher_executor(k.executors, main)
    dispatcher = None if second is None else MainAgent(
        cast(JsonModel, k.executors[second]), k.project.root, machine)
    return Lab(k, agent, default_notifier(), tiers=registry.tiers(k.executors),
               check_requirements=True, dispatcher=dispatcher,
               venue_brief=venue_brief, venue_facts=venue_facts, memory=Memory.configured(),
               remote_hosts=_remote_hosts())


def _remote_hosts() -> dict[str, Any]:
    from tar_lab.remote import config

    try:
        return dict(config.load())
    except config.RemoteError as exc:
        print(f"warning: remote machines unavailable: {exc}", file=sys.stderr)
        return {}


def venue_brief(idea: str, now: datetime) -> str:
    from tar_lab.tools import venues

    return venues.intake_brief(idea, now)


def venue_facts(target: str, now: datetime) -> dict[str, Any]:
    from tar_lab.tools import venues

    return venues.facts(target, now)


def init_project(root: Path) -> None:
    project = Project(root)
    project.init()
    Ledger(project.ledger_path).close()


INPUTS = "inputs"


def attach_inputs(root: Path, entry: Entry, inputs: Sequence[str],
                  memory: Memory | None = None) -> list[str]:
    """Copy what a project starts from into ``workspace/inputs/`` and return the
    workspace-relative paths: files and directories are copied, a shelved project's
    directory becomes a summary of its ledger (``shelved_project.md``), anything else (a
    URL, an arXiv id, a DOI) is listed in ``inputs/sources.md``."""
    if entry not in ENTRIES:
        raise ValueError(f"unknown entry {entry!r}; one of {', '.join(ENTRIES)}")
    ws = Project(root).workspace
    out_dir = ws / INPUTS
    out_dir.mkdir(parents=True, exist_ok=True)
    rels, refs = [], []
    for item in inputs:
        path = Path(item).expanduser()
        if entry == "shelved" and (path / "ledger.sqlite").is_file():
            target = out_dir / "shelved_project.md"
            target.write_text(shelved_summary(path, memory), encoding="utf-8")
        elif path.is_dir():
            target = out_dir / path.name
            shutil.copytree(path, target, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__"))
        elif path.is_file():
            target = out_dir / path.name
            shutil.copyfile(path, target)
        else:
            refs.append(item)
            continue
        rels.append(str(target.relative_to(ws)))
    if refs:
        (out_dir / "sources.md").write_text(
            "# Sources this project starts from\n\n" + "".join(f"- {r}\n" for r in refs),
            encoding="utf-8")
        rels.append(f"{INPUTS}/sources.md")
    if entry == "shelved" and not any(r.endswith("shelved_project.md") for r in rels):
        raise ValueError("a shelved-project entry needs the old project's directory")
    return rels


def inherit_parents(root: Path, parents: Sequence[str | Path],
                    memory: Memory | None = None) -> tuple[list[str], list[dict[str, Any]]]:
    """Copy what the parent projects hand down into ``workspace/inputs/parents/`` (see
    ``lineage``); returns the workspace-relative directories and the records for the
    ledger (``Lab.derive``)."""
    from . import lineage

    records = lineage.inherit(root, [Path(p) for p in parents],
                              lambda old: shelved_summary(old, memory, "Parent project"))
    return [r["dir"] for r in records], records


def shelved_summary(old_root: Path, memory: Memory | None = None,
                    heading: str = "Shelved project") -> str:
    """What a shelved project did, from its ledger, plus its research-memory entries."""
    ledger = Ledger(Project(old_root).ledger_path)
    try:
        events = ledger.events()
        orders = ledger.orders()
    finally:
        ledger.close()
    charters = [e for e in events if e.kind in ("project.charter", "project.charter_changed", "project.revision")]
    lines = [f"# {heading}: {old_root}", ""]
    if charters:
        c = Charter.from_dict(charters[-1].payload["charter"])
        lines += ["## Charter", f"- title: {c.title}", f"- goal: {c.goal}",
                  f"- idea: {c.idea}", f"- venue: {c.target_venue}",
                  f"- constraints: {c.constraints}", f"- risks noted: {c.risk_notes}", ""]
    ends = [e for e in events if e.kind in ("project.finished", "project.suspended")]
    if ends:
        last = ends[-1]
        lines += ["## How it ended", (f"- {last.kind} at {last.ts:%Y-%m-%d}: "
                  f"{last.payload.get('summary') or last.payload.get('reason', '')}"), ""]
    lines.append("## Work orders")
    for oid, st in orders.items():
        lines.append(f"- {oid} [{st.order.role}] {st.status}: {st.order.goal[:300]}")
        if st.result:
            lines.append(f"  result: {st.result.summary[:800]}")
    talk = [e for e in events if e.kind in ("user.message", "pi.message")][-10:]
    if talk:
        lines += ["", "## Last messages"]
        lines += [f"- {'user' if e.kind == 'user.message' else 'main agent'}: "
                  f"{e.payload['text'][:400]}" for e in talk]
    if memory is not None:
        mine = [m for m in memory.entries()
                if m.project.get("root") == str(Project(old_root).root)]
        if mine:
            lines += ["", "## Its research-memory entries", *(m.line(1200) for m in mine)]
    return "\n".join(lines) + "\n"


def undermind_workspace(lab: Lab, charter: Charter) -> tuple[str | None, str | None]:
    """Create the project's Undermind workspace: ``(workspace, None)`` or
    ``(None, why not)``. Without one the literature tools still work, Undermind does not."""
    import anyio

    from tar_lab.integrations.undermind import LoginRequiredError
    from tar_lab.integrations.undermind.proxy import create_project_workspace

    try:
        return str(anyio.run(create_project_workspace, lab.ledger,
                             f"TAR-Lab: {charter.title}")), None
    except (LoginRequiredError, RuntimeError) as exc:
        return None, str(exc)


def project_json(lab: Lab) -> dict[str, Any]:
    """Machine-readable project state."""
    charter = lab.charter()
    talk = lab._events("user.message", "pi.message")[-10:]
    return {
        "project": str(lab.kernel.project.root),
        "title": charter.title if charter else None,
        "status": lab.status() or "active",
        "parents": lab.parents(),
        "intake": None if charter else lab.intake().to_dict(),
        "spent_usd": round(lab.spend().usd, 4),
        "budget_usd": charter.budget_usd if charter else None,
        "charter": charter.to_dict() if charter else None,
        "orders": {oid: {"role": s.order.role, "executor": s.order.executor,
                         "status": s.status, "attempts": s.attempts,
                         "summary": s.result.summary if s.result else None}
                   for oid, s in lab.ledger.orders().items()},
        "open_questions": [{"qid": qid, "kind": e.payload.get("kind"),
                            "text": e.payload.get("text"),
                            "options": e.payload.get("options", []),
                            "default": e.payload.get("default")}
                           for qid, e in lab.questions().items()],
        "conversation": [{"ts": e.ts.isoformat(),
                          "from": "user" if e.kind == "user.message" else "main",
                          "text": e.payload["text"]} for e in talk],
    }


def event_json(e: Event) -> dict[str, Any]:
    return {"seq": e.seq, "ts": e.ts.isoformat(), "kind": e.kind, "order": e.order_id,
            "payload": e.payload}


# ---- the interface ------------------------------------------------------------------------

@contextmanager
def _lab(root: Path) -> Iterator[Lab]:
    lab = open_lab(root)
    try:
        yield lab
    finally:
        lab.ledger.close()


def create(root: Path, idea: str, entry: Entry = "idea", inputs: Sequence[str] = (),
           parents: Sequence[str | Path] = ()) -> dict[str, Any]:
    """A new project at ``root`` with ``idea``; the intake waits for ``advance``. ``entry``
    and ``inputs``: where it starts from (a paper, reviews, a novelty search, a shelved
    project; see ``attach_inputs``). ``parents``: earlier projects it continues, whose
    reports, code and small results it inherits (see ``lineage``)."""
    if (Project(root).ledger_path).exists():
        raise ValueError(f"{root} is already a project")
    for parent in parents:  # before anything is created
        if not Project(Path(parent).expanduser()).ledger_path.is_file():
            raise ValueError(f"{parent} is not a project (no ledger.sqlite)")
    init_project(root)
    with _lab(root) as lab:
        rels = attach_inputs(root, entry, inputs, lab.memory) if inputs else []
        dirs, records = inherit_parents(root, parents, lab.memory) if parents else ([], [])
        lab.submit_idea(idea, entry, [*rels, *dirs])
        lab.derive(records)
        return lab.intake().to_dict()


def lineage(paths: Sequence[Path]) -> list[dict[str, Any]]:
    """The projects in ``paths`` (projects, or directories of projects) and the projects
    they descend from, each with its ``parents``."""
    from . import lineage as graph

    return graph.graph(paths)


def intake(root: Path) -> dict[str, Any]:
    with _lab(root) as lab:
        return lab.intake().to_dict()


def advance(root: Path) -> dict[str, Any]:
    """Run the intake's next model step (questions or charter draft) if one is due."""
    with _lab(root) as lab:
        return lab.advance_intake().to_dict()


def confirm(root: Path) -> dict[str, Any]:
    """Accept the drafted charter; the project can then run."""
    with _lab(root) as lab:
        charter = lab.confirm_charter()
        workspace, problem = undermind_workspace(lab, charter)
        return {"charter": charter.to_dict(), "undermind_workspace": workspace,
                "warning": None if problem is None else (
                    f"no Undermind workspace ({problem}); the open literature tools still "
                    "work")}


def reject(root: Path, feedback: str = "") -> dict[str, Any]:
    """Reject the draft: with ``feedback`` it is redrafted, without the intake restarts."""
    with _lab(root) as lab:
        lab.reject_charter(feedback)
        return lab.intake().to_dict()


def pending(root: Path) -> dict[str, Any]:
    """What waits for the user: intake questions or a charter draft, and open questions."""
    with _lab(root) as lab:
        view = lab.intake()
        return {"intake": None if view.state == "done" else view.to_dict(),
                "questions": project_json(lab)["open_questions"]}


def answer(root: Path, qid: str, text: str, *, own: bool = False) -> dict[str, Any]:
    """Answer an intake question or an open question (approvals included). ``own`` marks
    the user's own topic, plan or claims, which a reviewer then checks."""
    with _lab(root) as lab:
        if any(q.qid == qid for q in lab.intake().open):
            lab.answer_intake(qid, text)
            return {"qid": qid, "intake": lab.intake().to_dict()}
        lab.reply(qid, text, own=own)
        return {"qid": qid, "intake": None}


def submit(root: Path, point: str, path: Path, note: str = "") -> dict[str, Any]:
    """Hand in the user's own document for an approval point (e.g. an experiment plan)."""
    with _lab(root) as lab:
        e = lab.submit_document(point, path, note)
        return {"seq": e.seq, "file": e.payload["file"], "point": point}


def memory_drafts(root: Path) -> list[dict[str, Any]]:
    with _lab(root) as lab:
        return lab.memory_drafts()


def draft_memories(root: Path) -> list[dict[str, Any]]:
    """Let the main agent draft memory entries now (blocks for the model)."""
    with _lab(root) as lab:
        ids = set(lab.draft_memories())
        return [d for d in lab.memory_drafts() if d["draft_id"] in ids]


def accept_memory(root: Path, draft_id: str, **edits: Any) -> dict[str, Any]:
    with _lab(root) as lab:
        return {"draft_id": draft_id, "entry_id": lab.accept_memory(draft_id, **edits)}


def reject_memory(root: Path, draft_id: str) -> dict[str, Any]:
    with _lab(root) as lab:
        lab.reject_memory(draft_id)
        return {"draft_id": draft_id, "state": "rejected"}


def import_memory(paths: Sequence[Path], note: str = "", language: str = "Chinese",
                  memory: Memory | None = None) -> dict[str, Any]:
    """Have the main agent draft memory entries from the user's own material (files,
    documents, code repositories); the drafts wait for the user (``accept_import``). Blocks
    for the model."""
    from tar_lab.memory import ingest
    from tar_lab.memory.recall import JsonModel as RecallModel

    memory = memory or Memory.configured()
    executors = registry.build()
    main = registry.main_executor(executors)
    log_dir = memory.root / "imports" / "logs" / datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    import_id, usage = ingest.draft(cast(RecallModel, executors[main]), memory, paths,
                                    note=note, language=language, log_dir=log_dir)
    model = str(getattr(executors[main], "model", main))
    return {"import": import_id, "model": model, "usage": asdict(usage),
            "usd": estimate_usd(model, usage),
            "drafts": [d for d in memory.import_drafts() if d["import"] == import_id]}


def onboard(direction: str, language: str = "Chinese", memory: Memory | None = None, *,
            limit: int = 30) -> dict[str, Any]:
    """A briefing on ``direction`` for someone new to it, written by the main agent's model
    from the memory (the user's and the group's). Blocks for the model."""
    from tar_lab.memory import onboard as onboarding
    from tar_lab.memory.recall import JsonModel as RecallModel

    memory = memory or Memory.configured()
    executors = registry.build()
    main = registry.main_executor(executors)
    with tempfile.TemporaryDirectory() as tmp:
        pack = onboarding.write(cast(RecallModel, executors[main]), memory, direction,
                                language=language, limit=limit, log_dir=Path(tmp))
    model = str(getattr(executors[main], "model", main))
    return {"text": pack.text, "entries": [e.id for e in pack.entries],
            "dropped": pack.dropped, "error": pack.error, "model": model,
            "usage": asdict(pack.usage), "usd": estimate_usd(model, pack.usage)}


def handoff(paths: Sequence[Path], memory: Memory | None = None, *,
            draft: bool = False) -> dict[str, Any]:
    """What the user should settle before leaving the group (``tar_lab.orchestration.handoff``).
    With ``draft``, the main agent drafts memory entries for every project that has open items
    and no drafts waiting (blocks for the model); the drafts wait for the user."""
    from . import handoff as handover

    memory = memory or Memory.configured()
    report = handover.check(paths, memory)
    if draft:
        for p in report["projects"]:
            if handover.open_items(p) and not p["pending_drafts"] and p["status"] != "intake":
                try:
                    p["new_drafts"] = [d["draft_id"] for d in draft_memories(Path(p["root"]))]
                except RuntimeError as exc:
                    p["draft_error"] = str(exc)[:300]
    return report


def tidy_memory(language: str = "Chinese", memory: Memory | None = None) -> dict[str, Any]:
    """Have the main agent's model look for duplicates and contradictions in the memory; the
    merges it proposes wait for the user (``accept_merge``). Blocks for the model."""
    from tar_lab.memory import tidy
    from tar_lab.memory.recall import JsonModel as RecallModel

    memory = memory or Memory.configured()
    executors = registry.build()
    main = registry.main_executor(executors)
    with tempfile.TemporaryDirectory() as tmp:
        review_id, usage = tidy.review(cast(RecallModel, executors[main]), memory,
                                       language=language, log_dir=Path(tmp))
    model = str(getattr(executors[main], "model", main))
    record = next(r for r in memory.reviews() if r["id"] == review_id)
    return {"review": review_id, "model": model, "usage": asdict(usage),
            "usd": estimate_usd(model, usage), "conflicts": record["conflicts"],
            "notes": record["notes"],
            "drafts": [d for d in memory.merge_drafts() if d["review"] == review_id]}


def memory_stats(memory: Memory | None = None) -> list[dict[str, Any]]:
    """Every entry with how often it was shown to agents and used by decisions, most used
    first."""
    memory = memory or Memory.configured()
    usage = memory.usage()
    none = {"shown": 0, "used": 0, "last": "", "shown_projects": 0, "used_projects": 0}
    rows = [{"id": e.id, "kind": e.kind, "title": e.title, "scope": e.scope,
             "author": e.author, "status": e.status, "created": e.created,
             **usage.get(e.id, none)} for e in memory.entries()]
    return sorted(rows, key=lambda r: (-r["used"], -r["shown"], r["created"]))


def merge_drafts(memory: Memory | None = None) -> list[dict[str, Any]]:
    return (memory or Memory.configured()).merge_drafts()


def accept_merge(draft_id: str, memory: Memory | None = None, **edits: Any) -> dict[str, Any]:
    return {"draft_id": draft_id,
            "entry_id": (memory or Memory.configured()).accept_merge(draft_id, **edits)}


def reject_merge(draft_id: str, memory: Memory | None = None) -> dict[str, Any]:
    (memory or Memory.configured()).reject_merge(draft_id)
    return {"draft_id": draft_id, "state": "rejected"}


def import_drafts(memory: Memory | None = None) -> list[dict[str, Any]]:
    return (memory or Memory.configured()).import_drafts()


def accept_import(draft_id: str, memory: Memory | None = None, **edits: Any) -> dict[str, Any]:
    return {"draft_id": draft_id,
            "entry_id": (memory or Memory.configured()).accept_import(draft_id, **edits)}


def reject_import(draft_id: str, memory: Memory | None = None) -> dict[str, Any]:
    (memory or Memory.configured()).reject_import(draft_id)
    return {"draft_id": draft_id, "state": "rejected"}


def describe_executor(lab: Lab, name: str) -> dict[str, str]:
    """What the configuration says about an executor, for the disclosure."""
    ex = lab.kernel.executors.get(name)
    profile = getattr(ex, "profile", None)
    params = []
    if (effort := getattr(ex, "reasoning_effort", None)):
        params.append(f"reasoning_effort={effort}")
    if profile is not None:
        params += [f"wire={profile.wire}", f"json_mode={profile.json_mode}"]
    return {"url": str(getattr(profile, "base_url", "") or ""), "params": ", ".join(params)}


def disclose(root: Path, fmt: str = "generic", lang: str | None = None,
             out_dir: Path | None = None) -> dict[str, str]:
    """Write the AI-use statement and its evidence (default ``workspace/reports/``)."""
    from tar_lab.core import disclosure

    with _lab(root) as lab:
        charter = lab.charter()
        language = lang or (charter.report_language if charter else "en")
        events = lab.ledger.events()
        data = disclosure.collect(events, lab.ledger.orders(),
                                  lambda n: describe_executor(lab, n),
                                  lab.kernel.project.workspace)
        out = out_dir or lab.kernel.project.workspace / "reports"
        out.mkdir(parents=True, exist_ok=True)
        suffix = "" if fmt == "generic" else f"_{fmt}"
        statement = out / f"ai_disclosure{suffix}.md"
        statement.write_text(disclosure.render(data, charter, fmt, language), encoding="utf-8")
        (out / "ai_disclosure.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / disclosure.EVIDENCE_FILE).write_bytes(disclosure.evidence(events).encode())
        lab.ledger.append("disclosure.exported", None, {"format": fmt, "file": str(statement)})
        return {"statement": str(statement), "data": str(out / "ai_disclosure.json"),
                "evidence": str(out / disclosure.EVIDENCE_FILE)}


def say(root: Path, text: str, *, now: bool = False) -> dict[str, Any]:
    with _lab(root) as lab:
        return {"seq": lab.say(text, now=now).seq}


def status(root: Path) -> dict[str, Any]:
    with _lab(root) as lab:
        return project_json(lab)


def events(root: Path, since: int = 0, limit: int = 200) -> list[dict[str, Any]]:
    """Ledger events after sequence number ``since`` (at most ``limit``, oldest first)."""
    with _lab(root) as lab:
        return [event_json(e) for e in lab.ledger.events() if e.seq > since][:limit]


def pause(root: Path) -> dict[str, Any]:
    with _lab(root) as lab:
        lab.pause()
        return {"status": "pause_requested"}


def stop(root: Path) -> dict[str, Any]:
    with _lab(root) as lab:
        return {"cancelled": lab.stop()}


def revise(root: Path, reviews: Path, hours: float, extra_budget: float = 0) -> dict[str, Any]:
    """Open a review round in the finished project, preserving its ledger and sealed run."""
    from .service import runner_lock

    if not math.isfinite(hours) or hours <= 0 or not math.isfinite(extra_budget) or extra_budget < 0:
        raise ValueError("hours must be positive and extra budget non-negative")
    text = reviews.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError("empty review letter")
    digest = hashlib.sha256(text.encode()).hexdigest()
    with runner_lock(root.resolve()) as acquired, _lab(root) as lab:
        if not acquired:
            raise ValueError("a project runner is active")
        charter = lab.charter()
        rounds = [e for e in lab.ledger.events() if e.kind == "project.revision"]
        if lab.status() != "finished" or charter is None:
            if (rounds and rounds[-1].payload["sha256"] == digest
                    and rounds[-1].payload["charter"]["deadline_hours"] == hours
                    and rounds[-1].payload.get("extra_budget", 0) == extra_budget):
                return dict(rounds[-1].payload)
            raise ValueError("only a finished project can start a review round")
        unfinished = [oid for oid, state in lab.ledger.orders().items() if not state.terminal]
        if unfinished:
            raise ValueError("settle outstanding orders before revising: " + ", ".join(unfinished))
        ws = lab.kernel.project.workspace
        if not (ws / "paper" / "main.tex").is_file():
            raise ValueError("the submitted paper is missing paper/main.tex")
        base = ws / "inputs" / "revisions"
        base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            dest = Path(tmp) / "round"
            dest.mkdir()
            shutil.copytree(ws / "paper", dest / "paper", symlinks=True)
            if any(p.is_symlink() for p in (dest / "paper").rglob("*")):
                raise ValueError("submitted paper contains symlinks; materialize the files first")
            results = [p.relative_to(ws).as_posix() for p in (ws / "results").rglob("*")
                       if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(ws.resolve())]
            before = seal.fingerprint(ws, sorted(results))
            if None in before.values():
                raise ValueError("could not fingerprint all submitted results")
            (dest / "results-before.json").write_text(json.dumps(before), encoding="utf-8")
            (dest / "reviews.md").write_text(text, encoding="utf-8")
            for name in ("review_points.json", "review_response.md"):
                old = ws / "reports" / name
                if old.is_file():
                    shutil.copyfile(old, dest / name)
            # Unique even after interruption between publishing files and appending the event.
            target = base / f"{len(rounds)+1:04d}-{Path(tmp).name}"
            dest.rename(target)
        rel = target.relative_to(ws).as_posix()
        updated = replace(charter, entry="review", deadline_hours=hours,
                          budget_usd=charter.budget_usd + extra_budget)
        payload = {"round": len(rounds)+1, "inputs": rel, "sha256": digest, "extra_budget": extra_budget,
                   "charter": updated.to_dict(), "submitted": f"{rel}/paper"}
        return lab.ledger.append("project.revision", None, payload).payload


def resume(root: Path) -> dict[str, Any]:
    with _lab(root) as lab:
        lab.resume()
        return {"status": "resumed"}


def run(root: Path, poll_seconds: float = 30.0) -> str:
    """Drive the project, intake included, until it finishes or is suspended. Only one
    runner per project: returns ``"already_running"`` if another one holds the lock."""
    from . import service

    with service.runner_lock(root.resolve()) as acquired:
        if not acquired:
            return "already_running"
        with _lab(root) as lab:
            return lab.run(poll_seconds=poll_seconds, through_intake=True)
