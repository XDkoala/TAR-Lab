"""The research memory: what earlier projects learned, across projects (requirements §10).

One JSON file per entry under the memory directory (``$TARLAB_MEMORY_DIR``, else
``$XDG_DATA_HOME/tar-lab/memory``), so entries can be read, backed up, edited and deleted
with ordinary tools; deleting an entry removes its file. Entries are leads, not evidence:
each names the project, ledger events and files it rests on, and one that later results
overturn is marked stale with the reason instead of being removed.

Search is keyword overlap (words, plus character pairs for Chinese and Japanese), which needs
no model and no extra dependency.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

KINDS = ("literature", "decision", "failure", "negative_result", "baseline", "config",
         "review", "lesson")
_WORD = re.compile(r"[a-z0-9][a-z0-9_\-]+")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+")


def default_dir() -> Path:
    if (path := os.environ.get("TARLAB_MEMORY_DIR")):
        return Path(path)
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "tar-lab" / "memory"


@dataclass(frozen=True)
class Entry:
    id: str
    kind: str
    title: str
    text: str
    project: dict[str, str]  # title, root, ledger
    sources: tuple[dict[str, Any], ...] = ()  # order ids with ledger seqs, files with hashes
    tags: tuple[str, ...] = ()
    created: str = ""
    status: str = "active"  # "active" | "stale"
    stale_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["sources"], data["tags"] = list(self.sources), list(self.tags)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Entry:
        return cls(**{**data, "sources": tuple(data.get("sources", ())),
                      "tags": tuple(data.get("tags", ()))})

    def line(self, width: int = 400) -> str:
        stale = f" STALE ({self.stale_reason})" if self.status == "stale" else ""
        where = self.project.get("title") or self.project.get("root", "")
        text = self.text if len(self.text) <= width else self.text[:width] + "…"
        return f"- [{self.id}] {self.kind}, {where}, {self.created[:10]}{stale}: {self.title}. {text}"


def tokens(text: str) -> set[str]:
    low = text.lower()
    out = set(_WORD.findall(low))
    for run in _CJK.findall(low):
        out.update(run[i:i + 2] for i in range(max(1, len(run) - 1)))
    return out


@dataclass
class Memory:
    root: Path = field(default_factory=default_dir)

    def _path(self, entry_id: str) -> Path:
        if not re.fullmatch(r"m[0-9a-f]{8,}", entry_id):
            raise KeyError(f"no memory entry {entry_id}")
        return self.root / f"{entry_id}.json"

    def add(self, kind: str, title: str, text: str, project: dict[str, str],
            sources: Sequence[dict[str, Any]] = (), tags: Iterable[str] = ()) -> Entry:
        if kind not in KINDS:
            raise ValueError(f"unknown memory kind {kind!r}; one of {', '.join(KINDS)}")
        entry = Entry(f"m{secrets.token_hex(5)}", kind, title.strip(), text.strip(),
                      dict(project), tuple(sources), tuple(tags),
                      datetime.now(UTC).isoformat(timespec="seconds"))
        self._write(entry)
        return entry

    def _write(self, entry: Entry) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(entry.id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entry.to_dict(), ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(path)

    def get(self, entry_id: str) -> Entry:
        path = self._path(entry_id)
        if not path.is_file():
            raise KeyError(f"no memory entry {entry_id}")
        return Entry.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def entries(self, *, stale: bool = True) -> list[Entry]:
        if not self.root.is_dir():
            return []
        found = [Entry.from_dict(json.loads(p.read_text(encoding="utf-8")))
                 for p in sorted(self.root.glob("m*.json"))]
        return sorted((e for e in found if stale or e.status == "active"),
                      key=lambda e: e.created)

    def retire(self, entry_id: str, reason: str) -> Entry:
        """Mark an entry overturned by later results; it stays, flagged, with the reason."""
        entry = replace(self.get(entry_id), status="stale", stale_reason=reason.strip())
        self._write(entry)
        return entry

    def delete(self, entry_id: str) -> None:
        path = self._path(entry_id)
        if not path.is_file():
            raise KeyError(f"no memory entry {entry_id}")
        path.unlink()

    def search(self, query: str, limit: int = 5, *, stale: bool = True) -> list[Entry]:
        """Entries sharing the most informative words with ``query``; rarer words count
        more, title words double."""
        entries = self.entries(stale=stale)
        q = tokens(query)
        if not q or not entries:
            return []
        docs = [(e, tokens(e.title), tokens(" ".join((e.text, *e.tags,
                                                       e.project.get("title", "")))))
                for e in entries]
        df = {t: sum(1 for _, title, body in docs if t in title or t in body) for t in q}
        scored = []
        for e, title, body in docs:
            score = sum(math.log(1 + len(docs) / df[t]) * (2 if t in title else 1)
                        for t in q if t in title or t in body)
            if score > 0:
                scored.append((score * (0.5 if e.status == "stale" else 1.0), e))
        scored.sort(key=lambda pair: -pair[0])
        return [e for _, e in scored[:limit]]

    def export(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.entries()]


def brief(entries: Sequence[Entry], heading: str = "Research memory") -> str:
    """The entries as a prompt section; empty when there are none."""
    if not entries:
        return ""
    return "\n".join([
        (f"## {heading} (from this user's earlier projects; leads, not evidence: cite this "
         "project's results and real papers, never the memory)"),
        *(e.line() for e in entries)])
