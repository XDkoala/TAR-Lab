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
    def from_dict(cls, data: Any) -> Entry:
        """An entry from its JSON; fields this version does not know are ignored. Raises
        ValueError when a required field is missing or has the wrong type."""
        known = ({k: v for k, v in data.items() if k in cls.__dataclass_fields__}
                 if isinstance(data, dict) else {})
        wrong = [f"`{n}` must be a string" for n in ("id", "kind", "title", "text", "created",
                                                      "status", "stale_reason")
                 if n in known and not isinstance(known[n], str)]
        wrong += [f"`{n}` must be {what}" for n, kinds, what in (
            ("project", dict, "an object"), ("sources", list | tuple, "a list"),
            ("tags", list | tuple, "a list")) if n in known and not isinstance(known[n], kinds)]
        if missing := [n for n in ("id", "kind", "title", "text") if n not in known]:
            wrong.insert(0, "not a JSON object" if not isinstance(data, dict)
                         else f"missing {', '.join(missing)}")
        if wrong:
            raise ValueError("; ".join(wrong))
        return cls(**{"project": {}, **known, "sources": tuple(known.get("sources", ())),
                      "tags": tuple(known.get("tags", ()))})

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
    # Files the last read skipped or read only in part (hand edits that went wrong): one line
    # each, for the user to fix. A broken file never stops the rest of the memory.
    problems: list[str] = field(default_factory=list)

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

    def _write(self, entry: Entry, keep: dict[str, Any] | None = None) -> None:
        """Write ``entry``, keeping the fields of ``keep`` (the file as read) it does not know."""
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(entry.id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**(keep or {}), **entry.to_dict()}, ensure_ascii=False,
                                  indent=2),
                       encoding="utf-8")
        tmp.replace(path)

    def _read(self, path: Path) -> tuple[Entry, dict[str, Any]]:
        """The entry in ``path`` and its raw JSON; ValueError says what is wrong with it."""
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"unreadable: {exc}") from exc
        entry = Entry.from_dict(raw)
        if entry.id != path.stem:
            raise ValueError(f"`id` {entry.id!r} does not match the file name")
        return entry, raw

    def get(self, entry_id: str) -> Entry:
        path = self._path(entry_id)
        if not path.is_file():
            raise KeyError(f"no memory entry {entry_id}")
        return self._read(path)[0]

    def entries(self, *, stale: bool = True) -> list[Entry]:
        """Every readable entry; files that cannot be read are skipped and listed in
        ``problems``, as are fields this version ignores."""
        self.problems = []
        if not self.root.is_dir():
            return []
        found = []
        for p in sorted(self.root.glob("m*.json")):
            try:
                entry, raw = self._read(p)
            except ValueError as exc:
                self.problems.append(f"{p.name}: skipped ({exc})")
                continue
            if extra := sorted(set(raw) - set(Entry.__dataclass_fields__)):
                self.problems.append(f"{p.name}: ignored unknown fields {', '.join(extra)}")
            found.append(entry)
        return sorted((e for e in found if stale or e.status == "active"),
                      key=lambda e: e.created)

    def retire(self, entry_id: str, reason: str) -> Entry:
        """Mark an entry overturned by later results; it stays, flagged, with the reason."""
        path = self._path(entry_id)
        if not path.is_file():
            raise KeyError(f"no memory entry {entry_id}")
        current, raw = self._read(path)
        entry = replace(current, status="stale", stale_reason=reason.strip())
        self._write(entry, keep=raw)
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
