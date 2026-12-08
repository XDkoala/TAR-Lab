"""Handing over before leaving a group: what has not reached the group's memory (§10).

A member who leaves takes their own memory and their projects' files with them. Before they
go, ``check`` lists for their projects what was learned but never written back (memory drafts
still waiting, failed orders and the user's own decisions no entry records, projects never
drafted from) and, in the memory, their entries the group cannot see and the group's entries
whose evidence only they hold. Nothing is written back without them: the drafts wait for the
user as always, sharing is one entry at a time, and ``archive`` copies the evidence of their
group entries into the group's directory.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from tar_lab.core.ledger import Ledger
from tar_lab.memory.store import IMPORTS, Entry, Memory

from . import lineage
from .kernel import Project

FAILED = ("failed", "needs_help", "limit_exceeded", "crashed")
# The user's own decisions: overriding a review, changing the charter.
DECISIONS = ("user.override", "project.charter_changed")


def _project(root: Path, entries: Sequence[Entry], user: str) -> dict[str, Any] | None:
    info = lineage.describe(root)
    if info["owner"] and info["owner"] != user:
        return None
    ledger = Ledger(Project(root).ledger_path)
    try:
        events, orders = ledger.events(), ledger.orders()
    finally:
        ledger.close()
    here = [e for e in entries if e.project.get("root") == info["root"]]
    cited = {str(s["order"]) for e in here for s in e.sources if "order" in s}
    decided = {str(e.payload.get("draft_id")) for e in events
               if e.kind in ("memory.accepted", "memory.rejected")}
    drafted = [e for e in events if e.kind == "memory.drafted"]
    pending = [{"draft_id": d["draft_id"], "kind": d.get("kind", ""), "title": d.get("title", "")}
               for e in drafted for d in e.payload.get("drafts", [])
               if d.get("draft_id") not in decided]
    failed = [{"order": oid, "role": st.order.role, "status": st.status,
               "goal": st.order.goal[:200],
               "summary": st.result.summary[:300] if st.result else ""}
              for oid, st in orders.items() if st.status in FAILED and oid not in cited]
    recorded = {seq for entry in here for source in entry.sources
                for seq in source.get("event_seqs", [])}
    since = drafted[-1].seq if drafted else 0
    decisions: list[dict[str, Any]] = [{"seq": e.seq, "kind": e.kind, "ts": e.ts.isoformat(timespec="seconds"),
                  "what": str(e.payload.get("reason") or e.payload.get("summary")
                              or e.payload.get("changes") or e.payload.get("point") or "")[:300]}
                 for e in events if e.kind in DECISIONS and e.seq not in recorded
                 and e.payload.get("by") != "main_agent"]
    return {**info, "entries": len(here), "never_drafted": not drafted and not here,
            "pending_drafts": pending, "failed_unrecorded": failed,
            "decisions_unrecorded": decisions,
            "decisions_since_drafting": [d for d in decisions if d["seq"] > since]}


def open_items(project: dict[str, Any]) -> bool:
    return bool(project["pending_drafts"] or project["failed_unrecorded"]
                or project["decisions_unrecorded"]
                or (project["never_drafted"] and project["status"] != "intake"))


def check(paths: Sequence[Path], memory: Memory) -> dict[str, Any]:
    """What ``memory.user`` should settle before leaving, for the projects in ``paths``
    (projects, or directories of projects; empty for the memory only)."""
    entries = memory.entries()
    roots = lineage.find(paths) if paths else []
    found = [p for root in roots if (p := _project(root, entries, memory.user))]
    mine = [e for e in entries if e.scope == "group" and e.author == memory.user]
    return {
        "user": memory.user, "group": str(memory.group) if memory.group else "",
        "projects": found,
        "private": [{"id": e.id, "kind": e.kind, "title": e.title, "status": e.status}
                    for e in entries if memory.group and e.scope == "private"
                    and (memory.root / f"{e.id}.json").is_file()],
        "held": [{"id": e.id, "title": e.title,
                  "sources": [str(e.sources[i].get("file") or e.sources[i].get("snapshot"))
                              for i in memory.held(e)]}
                 for e in mine if memory.held(e)]}


def locate(memory: Memory) -> Callable[[Entry, dict[str, Any]], Path | None]:
    """Where a source of one of the user's entries is on this machine."""
    def find(entry: Entry, source: dict[str, Any]) -> Path | None:
        if "snapshot" in source:
            path = (memory.root / str(source["snapshot"])).resolve()
            return path if path.is_relative_to((memory.root / IMPORTS).resolve()) else None
        root = entry.project.get("root")
        if not root:
            return None
        ws = Project(Path(root)).workspace.resolve()
        path = (ws / str(source["file"])).resolve()
        return path if path.is_relative_to(ws) else None
    return find


def archive(memory: Memory, ids: Sequence[str] = ()) -> dict[str, list[str]]:
    """Copy the evidence of the user's group entries (``ids``, or every one that needs it)
    into the group's directory; per entry, what happened to each source."""
    if memory.group is None:
        raise ValueError("no group memory configured (TARLAB_GROUP_MEMORY_DIR)")
    targets = list(ids) or [e.id for e in memory.entries()
                            if e.scope == "group" and e.author == memory.user and memory.held(e)]
    return {i: memory.archive(i, locate(memory)) for i in targets}
