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

import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from tar_lab.agents.main_agent import JsonModel, MainAgent
from tar_lab.core.charter import Charter
from tar_lab.core.ledger import Event, Ledger, OrderState
from tar_lab.core.machine import describe
from tar_lab.core.workorder import McpServer, WorkOrder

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
               venue_brief=venue_brief, venue_facts=venue_facts)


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


def create(root: Path, idea: str) -> dict[str, Any]:
    """A new project at ``root`` with ``idea``; the intake waits for ``advance``."""
    if (Project(root).ledger_path).exists():
        raise ValueError(f"{root} is already a project")
    init_project(root)
    with _lab(root) as lab:
        lab.submit_idea(idea)
        return lab.intake().to_dict()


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


def answer(root: Path, qid: str, text: str) -> dict[str, Any]:
    """Answer an intake question or an open question (approvals included)."""
    with _lab(root) as lab:
        if any(q.qid == qid for q in lab.intake().open):
            lab.answer_intake(qid, text)
            return {"qid": qid, "intake": lab.intake().to_dict()}
        lab.reply(qid, text)
        return {"qid": qid, "intake": None}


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
