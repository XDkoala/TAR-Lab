"""The research memory: what earlier projects learned, across projects (requirements §10).

One JSON file per entry under the memory directory (``$TARLAB_MEMORY_DIR``, else
``$XDG_DATA_HOME/tar-lab/memory``), so entries can be read, backed up, edited and deleted
with ordinary tools; deleting an entry removes its file. Entries are leads, not evidence:
each names the project, ledger events and files it rests on, and one that later results
overturn is marked stale with the reason instead of being removed.

Search is keyword overlap (words, plus character pairs for Chinese and Japanese), which needs
no model and no extra dependency; ``candidates`` widens it to the whole memory while that is
small, so a model can pick across languages and synonyms (``tar_lab.memory.recall``).

Beside the entries, ``profile.md`` is the user's own description of their research
(directions, methods, resources, venues, what they gave up and why), handed to the main agent
whole instead of searched. ``imports/`` holds the user's material brought in with
``tarlab memory import``: a snapshot of what the model read, the files' hashes and the drafts
waiting for the user (``tar_lab.memory.ingest``).

A research group shares a second directory (``$TARLAB_GROUP_MEMORY_DIR``, on a shared server
or a mounted share). Where an entry lives is its scope: the user's own directory is private,
the group's is read by every member. Who may read and write is decided by the file system's
permissions on the two directories, not by this code; the rules here (only the author
deletes or withdraws a shared entry) are conventions among people who can all write there.
Entries are shared one by one, by the user; imports and their snapshots stay private.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import math
import os
import re
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

KINDS = ("literature", "decision", "failure", "negative_result", "baseline", "config",
         "review", "lesson")
SCOPES = ("private", "group")
PROFILE = "profile.md"
IMPORTS = "imports"
# While the memory has at most this many entries, every entry is a candidate for the model
# to pick from, so a query in one language finds entries written in another.
WHOLE_MEMORY = 80
PROFILE_LIMIT = 6000
_WORD = re.compile(r"[a-z0-9][a-z0-9_\-]+")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+")


def default_dir() -> Path:
    if (path := os.environ.get("TARLAB_MEMORY_DIR")):
        return Path(path)
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "tar-lab" / "memory"


def group_dir() -> Path | None:
    """The research group's shared memory, when one is configured."""
    path = os.environ.get("TARLAB_GROUP_MEMORY_DIR")
    return Path(path) if path else None


def current_user() -> str:
    """Who confirms entries here: ``$TARLAB_USER``, else the login name."""
    if (name := os.environ.get("TARLAB_USER", "").strip()):
        return name
    try:
        return getpass.getuser()
    except (KeyError, OSError):
        return ""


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
    origin: str = "project"  # "project" (drafted from a project's ledger) | "user" (import)
    author: str = ""  # who confirmed it; empty in entries older than this field
    scope: str = "private"  # "private" | "group": which directory it was read from
    shared: str = ""  # when it was put in the group's memory
    stale_by: str = ""  # who marked it stale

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
                                                      "status", "stale_reason", "origin", "author",
                                                      "scope", "shared", "stale_by")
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
        by = f" by {self.stale_by}" if self.stale_by and self.scope == "group" else ""
        stale = f" STALE{by} ({self.stale_reason})" if self.status == "stale" else ""
        where = self.project.get("title") or self.project.get("root", "")
        if self.origin == "user":
            where = f"user material: {where}"
        text = self.text if len(self.text) <= width else self.text[:width] + "…"
        tags = f" [{', '.join(self.tags)}]" if self.tags else ""
        if self.scope == "group":  # the user's own entries need no name
            where += ", group" + (f", by {self.author}" if self.author else "")
        return (f"- [{self.id}] {self.kind}, {where}, {self.created[:10]}{stale}: {self.title}."
                f"{tags} {text}")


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
    # The research group's shared directory (None: this user's memory only) and who this is.
    group: Path | None = field(default_factory=group_dir)
    user: str = field(default_factory=current_user)

    def __post_init__(self) -> None:
        if self.group is not None and self.group.resolve() == self.root.resolve():
            self.group = None

    def _dir(self, scope: str) -> Path:
        if scope not in SCOPES:
            raise ValueError(f"unknown scope {scope!r}; one of {', '.join(SCOPES)}")
        if scope == "private":
            return self.root
        if self.group is None:
            raise ValueError("no group memory configured (set TARLAB_GROUP_MEMORY_DIR to the "
                             "group's shared directory)")
        return self.group

    def _dirs(self) -> list[tuple[str, Path]]:
        return [("private", self.root), *([("group", self.group)] if self.group else [])]

    def _path(self, entry_id: str) -> tuple[str, Path]:
        """The scope and file of an entry; KeyError when there is none."""
        if re.fullmatch(r"m[0-9a-f]{8,}", entry_id):
            for scope, where in self._dirs():
                if (path := where / f"{entry_id}.json").is_file():
                    return scope, path
        raise KeyError(f"no memory entry {entry_id}")

    def add(self, kind: str, title: str, text: str, project: dict[str, str],
            sources: Sequence[dict[str, Any]] = (), tags: Iterable[str] = (), *,
            origin: str = "project", scope: str = "private") -> Entry:
        if kind not in KINDS:
            raise ValueError(f"unknown memory kind {kind!r}; one of {', '.join(KINDS)}")
        self._dir(scope)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        entry = Entry(f"m{secrets.token_hex(5)}", kind, title.strip(), text.strip(),
                      dict(project), tuple(sources), tuple(t.strip() for t in tags if t.strip()),
                      now, origin=origin, author=self.user)
        if scope == "group":
            entry = self._for_group(entry, now)
        self._write(entry)
        return entry

    def _for_group(self, entry: Entry, now: str) -> Entry:
        """``entry`` as the group reads it. Its sources point into the author's own files
        (project, import snapshot), which are not copied: each names who holds it."""
        author = entry.author or self.user
        return replace(entry, scope="group", shared=now, author=author, sources=tuple(
            {**s, "holder": s.get("holder") or author} for s in entry.sources))

    def _write(self, entry: Entry, keep: dict[str, Any] | None = None) -> None:
        """Write ``entry`` where its scope says, keeping the fields of ``keep`` (the file as
        read) it does not know."""
        where = self._dir(entry.scope)
        where.mkdir(parents=True, exist_ok=True)
        path = where / f"{entry.id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**(keep or {}), **entry.to_dict()}, ensure_ascii=False,
                                  indent=2),
                       encoding="utf-8")
        tmp.replace(path)

    def _read(self, path: Path, scope: str = "private") -> tuple[Entry, dict[str, Any]]:
        """The entry in ``path`` and its raw JSON; ValueError says what is wrong with it."""
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"unreadable: {exc}") from exc
        entry = Entry.from_dict(raw)
        if entry.id != path.stem:
            raise ValueError(f"`id` {entry.id!r} does not match the file name")
        return replace(entry, scope=scope), raw

    def get(self, entry_id: str) -> Entry:
        scope, path = self._path(entry_id)
        return self._read(path, scope)[0]

    def entries(self, *, stale: bool = True) -> list[Entry]:
        """Every readable entry, the user's own and the group's; files that cannot be read
        are skipped and listed in ``problems``, as are fields this version ignores."""
        self.problems = [f"warning: {w}" for w in self.warnings()]
        found: dict[str, Entry] = {}
        for scope, where in self._dirs():
            if not where.is_dir():
                continue
            for p in sorted(where.glob("m*.json")):
                name = p.name if scope == "private" else f"{where}/{p.name}"
                try:
                    entry, raw = self._read(p, scope)
                except ValueError as exc:
                    self.problems.append(f"{name}: skipped ({exc})")
                    continue
                if extra := sorted(set(raw) - set(Entry.__dataclass_fields__)):
                    self.problems.append(f"{name}: ignored unknown fields {', '.join(extra)}")
                found.setdefault(entry.id, entry)
        return sorted((e for e in found.values() if stale or e.status == "active"),
                      key=lambda e: e.created)

    def retire(self, entry_id: str, reason: str) -> Entry:
        """Mark an entry overturned by later results; it stays, flagged, with the reason and
        who flagged it. Any member may flag a group entry."""
        scope, path = self._path(entry_id)
        current, raw = self._read(path, scope)
        entry = replace(current, status="stale", stale_reason=reason.strip(), stale_by=self.user)
        self._write(entry, keep=raw)
        return entry

    def _mine(self, entry: Entry, what: str) -> None:
        if entry.scope == "group" and entry.author and entry.author != self.user:
            raise ValueError(f"{entry.id} was shared by {entry.author}; only they {what} it "
                             "(you can mark it stale with a reason)")

    def delete(self, entry_id: str) -> None:
        scope, path = self._path(entry_id)
        self._mine(self._read(path, scope)[0], "delete")
        path.unlink()

    def share(self, entry_id: str) -> Entry:
        """Move one of the user's entries into the group's memory."""
        scope, path = self._path(entry_id)
        current, raw = self._read(path, scope)
        if scope == "group":
            raise ValueError(f"{entry_id} is already in the group's memory")
        entry = self._for_group(current, datetime.now(UTC).isoformat(timespec="seconds"))
        self._write(entry, keep=raw)
        path.unlink()
        return entry

    def unshare(self, entry_id: str) -> Entry:
        """Take an entry the user shared back into their own memory."""
        scope, path = self._path(entry_id)
        current, raw = self._read(path, scope)
        if scope != "group":
            raise ValueError(f"{entry_id} is not in the group's memory")
        self._mine(current, "withdraw")
        entry = replace(current, scope="private", shared="")
        self._write(entry, keep=raw)
        path.unlink()
        return entry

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

    def candidates(self, query: str, limit: int = 30) -> list[Entry]:
        """What a model picks from for ``query``: the whole memory while it is small (see
        ``WHOLE_MEMORY``), else the best keyword matches."""
        entries = self.entries()
        if len(entries) <= WHOLE_MEMORY:
            return entries
        return self.search(query, limit)

    def export(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.entries()]

    def warnings(self) -> list[str]:
        """Problems with where the memory lives: inside a Git work tree its entries (the
        user's private research) could be committed and published."""
        out = []
        for _, where in self._dirs():
            here = where.resolve()
            repo = next((d for d in (here, *here.parents) if (d / ".git").exists()), None)
            if repo is not None:
                out.append(f"the memory directory {where} is inside the Git repository {repo}; "
                           "its entries could be committed and published. Move it "
                           "(TARLAB_MEMORY_DIR, TARLAB_GROUP_MEMORY_DIR) or ignore it in that "
                           "repository.")
        return out

    # ---- the user's research profile --------------------------------------------------

    @property
    def profile_path(self) -> Path:
        return self.root / PROFILE

    def profile(self) -> str:
        try:
            return self.profile_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""

    def set_profile(self, text: str, scope: str = "private") -> None:
        path = self._dir(scope) / PROFILE
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text.strip() + "\n", encoding="utf-8")
        tmp.replace(path)

    def group_profile(self) -> str:
        """The group's own description (directions, shared resources, what it gave up)."""
        if self.group is None:
            return ""
        try:
            return (self.group / PROFILE).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return ""

    def profiles(self) -> str:
        """What the agents are told about the user: their profile, then the group's."""
        mine, group = self.profile(), self.group_profile()
        if not group:
            return mine
        return "\n\n".join(filter(None, (
            mine, "# The research group's profile (shared by the group)\n" + group)))

    # ---- imported user material -------------------------------------------------------

    def record_import(self, material: str, files: Sequence[dict[str, Any]], notes: Sequence[str],
                      drafts: Sequence[dict[str, Any]], profile_notes: str, *,
                      title: str, paths: Sequence[str],
                      meta: Mapping[str, Any] | None = None) -> str:
        """Keep what an import read (a snapshot, the files' hashes) with its drafts, which
        wait for the user; returns the import id."""
        import_id = f"i{datetime.now(UTC):%Y%m%d%H%M%S}{secrets.token_hex(2)}"
        where = self.root / IMPORTS / import_id
        where.mkdir(parents=True)
        (where / "snapshot.txt").write_text(material, encoding="utf-8")
        items = [{"draft_id": f"{import_id}-{i}", "state": "pending", "entry_id": None, **d}
                 for i, d in enumerate(drafts, 1)]
        if profile_notes.strip():
            items.append({"draft_id": f"{import_id}-profile", "state": "pending",
                          "entry_id": None, "kind": "profile", "title": "Research profile",
                          "text": profile_notes.strip(), "tags": [], "evidence": []})
        record = {"id": import_id, "title": title, "paths": list(paths),
                  "created": datetime.now(UTC).isoformat(timespec="seconds"),
                  "snapshot_sha256": hashlib.sha256(material.encode()).hexdigest(),
                  "files": list(files), "notes": list(notes), "drafts": items,
                  **dict(meta or {})}
        self._write_import(record)
        return import_id

    def _write_import(self, record: dict[str, Any]) -> None:
        path = self.root / IMPORTS / record["id"] / "import.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def imports(self) -> list[dict[str, Any]]:
        out = []
        for path in sorted((self.root / IMPORTS).glob("i*/import.json")):
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.problems.append(f"{path.parent.name}/import.json: skipped ({exc})")
        return out

    def import_drafts(self) -> list[dict[str, Any]]:
        return [{**d, "import": r["id"], "import_title": r["title"]}
                for r in self.imports() for d in r["drafts"]]

    def _import_draft(self, draft_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        for record in self.imports():
            for d in record["drafts"]:
                if d["draft_id"] == draft_id and d["state"] == "pending":
                    return record, d
        raise KeyError(f"no pending import draft {draft_id}")

    def accept_import(self, draft_id: str, *, scope: str = "private", **edits: Any) -> str:
        """Store an import draft (optionally edited: kind, title, text, tags), in the user's
        memory or the group's (``scope``; the profile draft is always the user's). An entry names
        the files its evidence points to (else all the import read) with their hashes, and
        the snapshot; the profile draft is appended to ``profile.md``. Returns the entry id,
        or "profile"."""
        record, draft = self._import_draft(draft_id)
        self._dir(scope)
        draft.update({k: v for k, v in edits.items() if v is not None})
        if draft["kind"] == "profile":
            dated = f"## From {record['title']} ({record['created'][:10]})"
            self.set_profile("\n\n".join(filter(None, (self.profile(), dated, draft["text"]))))
            entry_id = "profile"
        else:
            named = [f for f in record["files"] if any(
                ev and (ev in (f["path"], f.get("label")) or f["path"].endswith("/" + ev))
                for ev in (str(e).strip() for e in draft.get("evidence", [])))]
            snapshot = {"snapshot": f"{IMPORTS}/{record['id']}/snapshot.txt",
                        "sha256": record["snapshot_sha256"]}
            sources = [*({"file": f["path"], "sha256": f["sha256"]}
                         for f in (named or record["files"])), snapshot]
            entry_id = self.add(draft["kind"], draft["title"], draft["text"],
                                {"title": record["title"], "root": ", ".join(record["paths"]),
                                 "import": record["id"]},
                                sources, draft.get("tags", []), origin="user",
                                scope=scope).id
        draft.update(state="accepted", entry_id=entry_id)
        self._write_import(record)
        return entry_id

    def reject_import(self, draft_id: str) -> None:
        record, draft = self._import_draft(draft_id)
        draft["state"] = "rejected"
        self._write_import(record)


def brief(entries: Sequence[Entry], heading: str = "Research memory",
          why: Mapping[str, str] | None = None) -> str:
    """The entries as a prompt section (with why each is relevant, when known); empty when
    there are none."""
    if not entries:
        return ""
    why = why or {}
    return "\n".join([
        (f"## {heading} (from this user's earlier projects and material and, where marked "
         "`group`, their research group's; leads, not evidence: cite this project's results "
         "and real papers, never the memory)"),
        *(e.line() + (f"\n  relevant because: {why[e.id]}" if why.get(e.id) else "")
          for e in entries)])


def profile_brief(text: str) -> str:
    """The user's research profile as a prompt section; empty when there is none."""
    if not text.strip():
        return ""
    body = text.strip()
    if len(body) > PROFILE_LIMIT:
        body = body[:PROFILE_LIMIT] + "…"
    return ("## The user's research profile (written by the user, and by their research group "
            "where marked: directions, methods, resources and earlier work; build on it, do "
            "not repeat what was given up without saying what is different)\n" + body)
