"""Projects that continue earlier projects (requirements §4).

A new project may name parent projects. Each parent's summary (from its ledger) and the
small, readable part of its workspace (reports, code, configs, the paper's sources, small
result files) are copied under ``workspace/inputs/parents/<name>/`` with a manifest of every
file's hash, and the new project's ledger records the parents (``project.derived``), so a
group's projects form a graph that can be listed. What is inherited is the parent's, not the
new project's: its numbers are earlier results, and a comparison with them holds only when
the setup is the same.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tar_lab.core.charter import Charter
from tar_lab.core.ledger import Ledger
from tar_lab.memory.ingest import SKIP_DIRS, _secret, _sha256

from .kernel import Project

PARENTS = "inputs/parents"
FILE_LIMIT = 1 << 20  # larger files (data, checkpoints, videos) are named, not copied
TOTAL_LIMIT = 50 << 20
MAX_FILES = 2000
# What a later project needs first, when the total limit cuts the copy short.
_FIRST = ("reports", "paper", "src", "eval", "configs", "scripts", "results")
RULES = """\
This project continues earlier projects of the user. Under `inputs/parents/<name>/`:
`summary.md` says what the parent did and how it ended, `manifest.json` lists the inherited
files with their hashes and what was left out, and the rest is a read-only copy of the
parent's reports, code, configs, paper sources and small result files.
- Reuse by copying what you need into this project's own tree; never edit `inputs/`.
- A parent's numbers are earlier results, not this project's. Use one only as a stated
  earlier result naming its file, and compare it with new numbers only when data, split,
  metric, seeds and code version are the same; otherwise run it again here.
- Say in the plan and the reports what is inherited, what is re-run, and why."""


def _name(root: Path, taken: set[str]) -> str:
    base = "".join(c if c.isalnum() or c in "-_." else "-" for c in root.name) or "parent"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    taken.add(name)
    return name


def _files(ws: Path) -> list[Path]:
    """The workspace's files, the directories a later project needs first in front."""
    found = []
    for path in sorted(ws.rglob("*")):
        rel = path.relative_to(ws).parts
        if path.is_symlink() or not path.is_file() or rel[0] == "inputs" or any(
                part in SKIP_DIRS for part in rel[:-1]):
            continue
        found.append(path)
    order = {d: i for i, d in enumerate(_FIRST)}
    return sorted(found, key=lambda p: (order.get(p.relative_to(ws).parts[0], len(_FIRST)), p))


def literature(parent: Project) -> list[dict[str, Any]]:
    """Bibliographic records returned to the agents, including inherited collections."""
    rows: list[dict[str, Any]] = []
    for path in sorted((parent.workspace / PARENTS).glob("*/literature.jsonl")):
        rows.extend(json.loads(line) for line in path.read_text().splitlines() if line.strip())
    ledger = Ledger(parent.ledger_path)
    try:
        for event in ledger.events():
            if event.kind == "literature.call":
                rows.extend(event.payload.get("papers", []))
    finally:
        ledger.close()
    by_key: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = row.get("doi") or row.get("arxiv_id") or row.get("title")
        if key:
            by_key[str(key).casefold()] = row
    return list(by_key.values())


def inherit(root: Path, parents: Sequence[Path],
            summary: Callable[[Path], str]) -> list[dict[str, Any]]:
    """Copy each parent's summary and readable workspace files into the new project and
    return one record per parent for its ledger. ``summary`` writes a parent's summary."""
    out_dir = Project(root).workspace / PARENTS
    here = Project(root).root
    taken: set[str] = set()
    records = []
    for given in parents:
        parent = Project(Path(given).expanduser())
        if not parent.ledger_path.is_file():
            raise ValueError(f"{given} is not a project (no ledger.sqlite)")
        if parent.root == here:
            raise ValueError("a project cannot be its own parent")
        if here in {Path(a["root"]) for a in ancestors(parent.root)}:
            raise ValueError(f"{given} already descends from this project")
        name = _name(parent.root, taken)
        target = out_dir / name
        if target.exists():
            shutil.rmtree(target)  # a repeated intake inherits afresh
        target.mkdir(parents=True)
        info = describe(parent.root)
        (target / "summary.md").write_text(summary(parent.root), encoding="utf-8")
        library = target / "literature.jsonl"
        papers = literature(parent)
        library.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n"
                                   for row in papers), encoding="utf-8")
        # Bibliographies are small relative to model checkpoints, but often exceed the
        # generic 1 MiB cut-off. Retain whole files, including grandparents' collections.
        bibliography = {}
        for src in sorted(parent.workspace.rglob("*")):
            if not (src.suffix.lower() in (".bib", ".ris") or src.name.endswith(".csl.json")):
                continue
            if not src.is_file() or src.is_symlink() or _secret(src) or any(
                part in SKIP_DIRS for part in src.relative_to(parent.workspace).parts[:-1]
            ):
                continue
            digest = _sha256(src)
            if digest in bibliography:
                continue
            dest = target / "bibliography" / (digest + "".join(src.suffixes[-1:]))
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(src, dest)
            bibliography[digest] = {"file": str(dest.relative_to(target)),
                                     "source": str(src.relative_to(parent.workspace))}
        copied: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        total = 0
        for path in _files(parent.workspace):
            rel = path.relative_to(parent.workspace)
            size = path.stat().st_size
            why = ("may hold credentials" if _secret(path) else
                   f"larger than {FILE_LIMIT >> 20} MB" if size > FILE_LIMIT else
                   "the copy reached its total size limit" if total + size > TOTAL_LIMIT
                   or len(copied) >= MAX_FILES else "")
            if why:
                skipped.append({"path": str(rel), "bytes": size, "why": why})
                continue
            dest = target / "workspace" / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
            copied.append({"path": str(rel), "bytes": size, "sha256": _sha256(path)})
            total += size
        manifest = {"bibliography": bibliography, "literature": {"file": library.name, "papers": len(papers),
                                  "sha256": _sha256(library)}, "parent": str(parent.root), "title": info["title"],
                    "status": info["status"], "last_seq": info["last_seq"],
                    "inherited": datetime.now(UTC).isoformat(timespec="seconds"),
                    "files": copied, "skipped": skipped}
        text = json.dumps(manifest, ensure_ascii=False, indent=1)
        (target / "manifest.json").write_text(text, encoding="utf-8")
        records.append({"root": str(parent.root), "title": info["title"],
                        "status": info["status"], "last_seq": info["last_seq"],
                        "dir": f"{PARENTS}/{name}", "files": len(copied), "bytes": total,
                        "skipped": len(skipped),
                        "manifest_sha256": hashlib.sha256(text.encode()).hexdigest()})
    return records


def describe(root: Path) -> dict[str, Any]:
    """A project's title, state and parents, read from its ledger."""
    project = Project(root)
    ledger = Ledger(project.ledger_path)
    try:
        events = ledger.events()
    finally:
        ledger.close()
    charters = [e for e in events if e.kind in ("project.charter", "project.charter_changed", "project.revision")]
    created = [e for e in events if e.kind == "project.created"]
    title = (Charter.from_dict(charters[-1].payload["charter"]).title if charters
             else str(created[-1].payload.get("idea", ""))[:80] if created else "")
    round_start = max((e.seq for e in events if e.kind == "project.revision"), default=0)
    state = [e.kind for e in events if e.seq > round_start
             and e.kind in ("project.finished", "project.suspended", "project.resumed")]
    status = ("intake" if not charters else "finished" if "project.finished" in state else
              "suspended" if state and state[-1] == "project.suspended" else "active")
    derived = [e for e in events if e.kind == "project.derived"]
    return {"root": str(project.root), "title": title, "status": status,
            "owner": created[0].payload.get("owner", "") if created else "",
            "created": events[0].ts.isoformat(timespec="seconds") if events else "",
            "last_seq": events[-1].seq if events else 0,
            "parents": [p["root"] for p in derived[-1].payload["parents"]] if derived else []}


def ancestors(root: Path) -> list[dict[str, Any]]:
    """Every project ``root`` descends from, nearest first; a parent whose directory is gone
    is listed with ``missing``."""
    out: list[dict[str, Any]] = []
    seen = {str(Project(root).root)}
    queue = list(describe(root)["parents"]) if Project(root).ledger_path.is_file() else []
    while queue:
        path = queue.pop(0)
        if path in seen:
            continue
        seen.add(path)
        if Project(Path(path)).ledger_path.is_file():
            info = describe(Path(path))
            out.append(info)
            queue += info["parents"]
        else:
            out.append({"root": path, "title": "", "status": "missing", "created": "",
                        "last_seq": 0, "parents": [], "missing": True})
    return out


def find(paths: Sequence[Path]) -> list[Path]:
    """The projects in ``paths``: each a project, or a directory of projects."""
    roots: list[Path] = []
    for given in paths:
        path = Path(given).expanduser().resolve()
        if Project(path).ledger_path.is_file():
            roots.append(path)
        elif path.is_dir():
            roots += [p for p in sorted(path.iterdir()) if Project(p).ledger_path.is_file()]
        else:
            raise ValueError(f"{given}: not a project or a directory of projects")
    return list(dict.fromkeys(roots))


def graph(paths: Sequence[Path]) -> list[dict[str, Any]]:
    """The projects in ``paths`` (each a project, or a directory of projects) with their
    parents, oldest first; parents outside ``paths`` are followed too."""
    nodes: dict[str, dict[str, Any]] = {}
    for root in find(paths):
        for info in (describe(root), *ancestors(root)):
            nodes.setdefault(info["root"], info)
    return sorted(nodes.values(), key=lambda n: (n["created"] or "9", n["root"]))


def render(nodes: Sequence[dict[str, Any]]) -> str:
    """The graph as an indented text forest: a project under each of its parents."""
    children: dict[str, list[dict[str, Any]]] = {}
    for n in nodes:
        for parent in n["parents"]:
            children.setdefault(parent, []).append(n)
    lines: list[str] = []

    def show(node: dict[str, Any], depth: int, trail: frozenset[str]) -> None:
        more = len(node["parents"]) - 1
        note = f", {more} more parent{'s' if more > 1 else ''}" if depth and more > 0 else ""
        label = node["title"] or "(no title)"
        lines.append(f"{'  ' * depth}- {label} [{node['status']}{note}] {node['root']}")
        for child in children.get(node["root"], []):
            if child["root"] not in trail:
                show(child, depth + 1, trail | {child["root"]})

    for n in nodes:
        if not n["parents"]:
            show(n, 0, frozenset({n["root"]}))
    return "\n".join(lines) or "No projects."


def svg(nodes: Sequence[dict[str, Any]]) -> bytes:
    """Render a multi-parent project graph, including missing ancestors."""
    if not shutil.which("dot"):
        raise ValueError("install Graphviz to render a lineage SVG")
    names = {node["root"]: f"n{i}" for i, node in enumerate(nodes)}
    lines = ["digraph projects {", "rankdir=LR;", "node [shape=box];"]
    for node in nodes:
        label = json.dumps(node["title"] or node["root"], ensure_ascii=False)
        lines.append(f'{names[node["root"]]} [label={label}];')
        for parent in node["parents"]:
            lines.append(f'{names[parent]} -> {names[node["root"]]};')
    run = subprocess.run(["dot", "-Tsvg"], input="\n".join([*lines, "}"]).encode(),
                         capture_output=True, check=True)
    return run.stdout
