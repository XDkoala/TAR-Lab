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

Keeping it useful as it grows: ``usage.jsonl`` in each directory counts how often an entry
was shown to a project's agents and how often a decision said it used one; an entry a later
entry overturns is marked stale with that entry's id; duplicates are merged into a new entry
that names them, and stay on disk, hidden while the merged entry exists
(``tar_lab.memory.tidy``; the drafts wait under ``reviews/``).
"""

from __future__ import annotations

import getpass
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

KINDS = ("literature", "decision", "failure", "negative_result", "baseline", "config",
         "review", "lesson")
SCOPES = ("private", "group", "public")
PROFILE = "profile.md"
IMPORTS = "imports"
REVIEWS = "reviews"
USAGE = "usage.jsonl"
EVIDENCE = "evidence"  # in the group's directory: files kept for entries whose holder left
_RECORD = {IMPORTS: "import.json", REVIEWS: "review.json"}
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
    scope: str = "private"  # "private" | "group" | "public": which directory it was read from
    shared: str = ""  # when it was put in the group's memory
    stale_by: str = ""  # who marked it stale
    overturned_by: str = ""  # the entry whose results made it stale, when there is one
    merged_into: str = ""  # the entry that replaced it; hidden while that entry exists

    confirmed_by: str = ""
    written_by: str = ""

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
                                                      "scope", "shared", "stale_by", "confirmed_by", "written_by",
                                                      "overturned_by", "merged_into")
                 if n in known and not isinstance(known[n], str)]
        wrong += [f"`{n}` must be {what}" for n, kinds, what in (
            ("project", dict, "an object"), ("sources", list | tuple, "a list"),
            ("tags", list | tuple, "a list")) if n in known and not isinstance(known[n], kinds)]
        if missing := [n for n in ("id", "kind", "title", "text") if n not in known]:
            wrong.insert(0, "not a JSON object" if not isinstance(data, dict)
                         else f"missing {', '.join(missing)}")
        if wrong:
            raise ValueError("; ".join(wrong))
        return cls(**{"project": {}, "confirmed_by": known.get("author", ""), **known, "sources": tuple(known.get("sources", ())),
                      "tags": tuple(known.get("tags", ()))})

    def line(self, width: int = 400) -> str:
        by = f" by {self.stale_by}" if self.stale_by and self.scope == "group" else ""
        see = f"; see {self.overturned_by}" if self.overturned_by else ""
        stale = f" STALE{by} ({self.stale_reason}{see})" if self.status == "stale" else ""
        if self.merged_into:
            stale += f" MERGED into {self.merged_into}"
        where = self.project.get("title") or self.project.get("root", "")
        if self.origin == "user":
            where = f"user material: {where}"
        text = self.text if len(self.text) <= width else self.text[:width] + "…"
        tags = f" [{', '.join(self.tags)}]" if self.tags else ""
        if self.scope != "private":
            where += f", {self.scope}" + (f", by {self.author}" if self.author else "")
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

    public: Path | None = None
    peer_dirs: tuple[Path, ...] = ()

    @classmethod
    def configured(cls, user: str | None = None) -> Memory:
        """Build the view for a trusted caller. The CLI uses the OS account with a roster."""
        roster = os.environ.get("TARLAB_MEMORY_ROSTER")
        if not roster:
            if user is not None and user != current_user():
                raise ValueError("a membership roster is required to select another identity")
            public = os.environ.get("TARLAB_PUBLIC_MEMORY_DIR")
            return cls(user=user or current_user(), public=Path(public) if public else None)
        import pwd

        name = user or pwd.getpwuid(os.getuid()).pw_name
        source = Path(roster).expanduser().resolve()
        with source.open("rb") as f:
            config = tomllib.load(f)
        members = config["members"]
        if name not in members:
            raise ValueError(f"no memory membership configured for {name!r}")
        member = members[name]
        role = member.get("role", "student")
        if role not in ("mentor", "student", "guest"):
            raise ValueError(f"unknown memory role {role!r}")
        def directory(value: str) -> Path:
            return (source.parent / Path(value).expanduser()).resolve()
        directories = [directory(row["private"]) for row in members.values()]
        directories.extend(directory(value) for value in config.get("groups", {}).values())
        if config.get("public"):
            directories.append(directory(config["public"]))
        if any(a.is_relative_to(b) or b.is_relative_to(a) for i, a in enumerate(directories)
               for b in directories[i + 1:]):
            raise ValueError("private, group and public directories must be separate")
        group = member.get("group") if role != "guest" else None
        peers = tuple(directory(other["private"]) for key, other in members.items()
                      if role == "mentor" and group and key != name and other.get("group") == group)
        return cls(directory(member["private"]), user=name,
                   group=directory(config["groups"][group]) if group else None,
                   public=directory(config["public"]) if config.get("public") else None,
                   peer_dirs=peers)

    def __post_init__(self) -> None:
        if self.group is not None and self.group.resolve() == self.root.resolve():
            self.group = None
        dirs = [p.resolve() for _, p in self._dirs()]
        if len(dirs) != len(set(dirs)):
            raise ValueError("memory directories for different owners or scopes must be distinct")

    def directory(self, scope: str) -> Path:
        if scope not in SCOPES:
            raise ValueError(f"unknown scope {scope!r}; one of {', '.join(SCOPES)}")
        if scope == "private":
            return self.root
        if scope == "public":
            if self.public is None:
                raise ValueError("no public memory directory configured")
            return self.public
        if self.group is None:
            raise ValueError("no group memory configured (set TARLAB_GROUP_MEMORY_DIR to the "
                             "group's shared directory)")
        return self.group

    def _dirs(self) -> list[tuple[str, Path]]:
        dirs = [("private", self.root)]
        if self.group:
            dirs.append(("group", self.group))
        if self.public:
            dirs.append(("public", self.public))
        dirs.extend(("private", p) for p in self.peer_dirs)
        return dirs

    def _path(self, entry_id: str) -> tuple[str, Path]:
        """The scope and file of an entry; KeyError when there is none."""
        if re.fullmatch(r"m[0-9a-f]{8,}", entry_id):
            for scope, where in self._dirs():
                if (path := where / f"{entry_id}.json").is_file():
                    return scope, path
        raise KeyError(f"no memory entry {entry_id}")

    def add(self, kind: str, title: str, text: str, project: dict[str, str],
            sources: Sequence[dict[str, Any]] = (), tags: Iterable[str] = (), *,
            origin: str = "project", scope: str = "private", written_by: str | None = None) -> Entry:
        if kind not in KINDS:
            raise ValueError(f"unknown memory kind {kind!r}; one of {', '.join(KINDS)}")
        self.directory(scope)
        now = datetime.now(UTC).isoformat(timespec="seconds")
        entry = Entry(f"m{secrets.token_hex(5)}", kind, title.strip(), text.strip(),
                      dict(project), tuple(sources), tuple(t.strip() for t in tags if t.strip()),
                      now, origin=origin, author=self.user, confirmed_by=self.user,
                      written_by=self.user if written_by is None else written_by)
        if scope != "private":
            entry = replace(self._for_group(entry, now), scope=scope)
        self._write(entry)
        return entry

    def _for_group(self, entry: Entry, now: str) -> Entry:
        """``entry`` as the group reads it. Its sources point into the author's own files
        (project, import snapshot), which are not copied: each names who holds it."""
        author = entry.author or self.user
        return replace(entry, scope="group", shared=now, author=author, sources=tuple(
            s if "merged" in s else {**s, "holder": s.get("holder") or author}
            for s in entry.sources))

    def _write(self, entry: Entry, keep: dict[str, Any] | None = None) -> None:
        """Write ``entry`` where its scope says, keeping the fields of ``keep`` (the file as
        read) it does not know."""
        where = self.directory(entry.scope)
        where.mkdir(mode=0o700 if entry.scope == "private" else 0o777, parents=True, exist_ok=True)
        path = where / f"{entry.id}.json"
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=where,
                                         delete=False) as f:
            tmp = Path(f.name)
            try:
                json.dump({**(keep or {}), **entry.to_dict()}, f, ensure_ascii=False, indent=2)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        # Follow the directory's sharing policy just as an ordinary newly created file does.
        if path.exists() and not path.is_symlink():
            tmp.chmod(path.stat().st_mode & 0o666)
        elif entry.scope != "private":
            tmp.chmod(where.stat().st_mode & 0o666)
        elif os.environ.get("TARLAB_MEMORY_ROSTER") and where.stat().st_mode & 0o2000:
            # A setgid private directory can grant read access to a designated mentor group.
            tmp.chmod(0o600 | (where.stat().st_mode & 0o040))
        tmp.replace(path)

    def _read(self, path: Path, scope: str = "private") -> tuple[Entry, dict[str, Any]]:
        """The entry in ``path`` and its raw JSON; ValueError says what is wrong with it."""
        if path.is_symlink():
            raise ValueError("memory entry must be a regular file in its configured directory")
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

    def entries(self, *, stale: bool = True, merged: bool = False) -> list[Entry]:
        """Every readable entry, the user's own and the group's; files that cannot be read
        are skipped and listed in ``problems``, as are fields this version ignores. Entries
        merged into another that still exists are left out unless ``merged``."""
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
        return sorted((e for e in found.values() if (stale or e.status == "active")
                       and (merged or e.merged_into not in found)), key=lambda e: e.created)

    def _editable(self, entry_id: str) -> tuple[str, Path]:
        scope, path = self._path(entry_id)
        if scope == "private" and path.parent != self.root:
            raise ValueError("another member's private entry is read-only")
        return scope, path

    def retire(self, entry_id: str, reason: str, by_entry: str = "") -> Entry:
        """Mark an entry overturned by later results; it stays, flagged, with the reason, who
        flagged it and the entry that records the new result (``by_entry``), if any. Any
        member may flag a group entry."""
        scope, path = self._editable(entry_id)
        current, raw = self._read(path, scope)
        if scope == "public":
            self._mine(current, "retire")
        entry = replace(current, status="stale", stale_reason=reason.strip(), stale_by=self.user,
                        overturned_by=by_entry)
        self._write(entry, keep=raw)
        return entry

    def _mine(self, entry: Entry, what: str) -> None:
        if entry.scope != "private" and entry.author and entry.author != self.user:
            raise ValueError(f"{entry.id} was shared by {entry.author}; only they {what} it "
                             "(you can mark it stale with a reason)")

    def delete(self, entry_id: str) -> None:
        scope, path = self._editable(entry_id)
        self._mine(self._read(path, scope)[0], "delete")
        path.unlink()

    def share(self, entry_id: str, target: str = "group") -> Entry:
        """Move one of the user's entries into the group's memory."""
        scope, path = self._editable(entry_id)
        current, raw = self._read(path, scope)
        if target not in ("group", "public"):
            raise ValueError("share target must be group or public")
        if scope == target:
            raise ValueError(f"{entry_id} is already in the {target}'s memory")
        self._mine(current, "share")
        entry = replace(self._for_group(current, datetime.now(UTC).isoformat(timespec="seconds")),
                        scope=target)
        self._write(entry, keep=raw)
        path.unlink()
        return entry

    def unshare(self, entry_id: str) -> Entry:
        """Take an entry the user shared back into their own memory."""
        scope, path = self._editable(entry_id)
        current, raw = self._read(path, scope)
        if scope == "private":
            raise ValueError(f"{entry_id} is not shared")
        self._mine(current, "withdraw")
        entry = replace(current, scope="private", shared="")
        self._write(entry, keep=raw)
        path.unlink()
        return entry

    def held(self, entry: Entry) -> list[int]:
        """Indexes of the sources of a group entry that only its author can reach (project
        files, import snapshots), which nobody can check once the author is gone."""
        return [i for i, s in enumerate(entry.sources)
                if ("file" in s or "snapshot" in s) and not s.get("archived")
                and s.get("holder", entry.author) not in ("", "group")]

    def archive(self, entry_id: str, locate: Callable[[Entry, dict[str, Any]], Path | None]
                ) -> list[str]:
        """Copy the files a group entry rests on into the group's directory (``evidence/``),
        so the group keeps them when their holder leaves; ``locate`` finds a source's file.
        A file whose hash differs from the one recorded is not copied (it changed since the
        entry was written). Returns one line per source handled."""
        scope, path = self._path(entry_id)
        entry, raw = self._read(path, scope)
        if scope == "private":
            raise ValueError(f"{entry_id} is not shared")
        self._mine(entry, "archive the evidence of")
        sources, notes = [dict(s) for s in entry.sources], []
        for i in self.held(entry):
            s, name = sources[i], str(sources[i].get("file") or sources[i].get("snapshot"))
            found = locate(entry, s)
            if found is None or not found.is_file():
                notes.append(f"{name}: not found")
                continue
            data = found.read_bytes()
            if s.get("sha256") and hashlib.sha256(data).hexdigest() != s["sha256"]:
                notes.append(f"{name}: changed since the entry was written, not copied")
                continue
            rel = f"{EVIDENCE}/{entry.id}/{i:02d}-{Path(name).name}"
            dest = self.directory("group") / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            s.update(archived=rel, held_by=s.get("holder", entry.author), holder="group")
            notes.append(f"{name}: copied to {rel}")
        if any("archived" in s for s in sources):
            self._write(replace(entry, sources=tuple(sources)), keep=raw)
        return notes

    @staticmethod
    def _age_weight(entry: Entry, history: Mapping[str, dict[str, Any]], now: datetime) -> float:
        since = history.get(entry.id, {}).get("last_used") or entry.created
        try:
            days = (now - datetime.fromisoformat(since)).days
        except (ValueError, TypeError):
            return 1.0
        return max(0.5, 1 / (1 + max(0, days - 180) / 365))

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
        history = self.usage(last_adoption=True)
        today = datetime.now(UTC)
        for e, title, body in docs:
            score = sum(math.log(1 + len(docs) / df[t]) * (2 if t in title else 1)
                        for t in q if t in title or t in body)
            if score > 0:
                score *= self._age_weight(e, history, today)
                scored.append((score * (0.5 if e.status == "stale" else 1.0), e))
        scored.sort(key=lambda pair: -pair[0])
        return [e for _, e in scored[:limit]]

    def large(self) -> bool:
        """Too many entries to hand a model all of them (see ``WHOLE_MEMORY``)."""
        return len(self.entries()) > WHOLE_MEMORY

    def candidates(self, query: str, limit: int = 30, also: str = "") -> list[Entry]:
        """What a model picks from for ``query``: the whole memory while it is small (see
        ``WHOLE_MEMORY``), else the best keyword matches of the query and of ``also`` (the
        query's keywords in other words and languages), taken in turn."""
        entries = self.entries()
        if len(entries) <= WHOLE_MEMORY:
            history, now = self.usage(last_adoption=True), datetime.now(UTC)
            return sorted(entries, key=lambda e: -self._age_weight(e, history, now))
        ranked = [self.search(q, limit) for q in (query, also) if q.strip()]
        if model_dir := os.environ.get("TARLAB_VECTOR_MODEL"):
            from .vectors import nearest
            try:
                ranked.append(nearest(Path(model_dir), entries, query, limit))
            except (ImportError, OSError, RuntimeError, ValueError) as exc:
                self.problems.append(f"vector search unavailable, using keywords: {exc}")
        out: dict[str, Entry] = {}
        for i in range(limit):
            for hits in ranked:
                if i < len(hits):
                    out.setdefault(hits[i].id, hits[i])
        return list(out.values())[:limit]

    def export(self) -> list[dict[str, Any]]:
        return [e.to_dict() for e in self.entries(merged=True)]

    def absorb(self, source: Path, scope: str = "private") -> dict[str, list[str]]:
        """Bring the entries of another memory (its directory, or a JSON-lines export) into
        this one, as they are: same ids, authors and dates, so absorbing twice adds nothing.
        An id already here is left alone and reported under ``differs`` when its content is
        not the same. Profiles, imports and usage logs are not taken. Returns the ids
        ``added``, ``same``, ``differs`` and the lines or files ``skipped``."""
        where = self.directory(scope)
        source = source.expanduser()
        raws: list[tuple[str, Any]] = []
        out: dict[str, list[str]] = {"added": [], "same": [], "differs": [], "skipped": []}
        if source.is_dir():
            if source.resolve() in {d.resolve() for _, d in self._dirs()}:
                raise ValueError(f"{source} is this memory")
            for path in sorted(source.glob("m*.json")):
                try:
                    raws.append((path.name, json.loads(path.read_text(encoding="utf-8"))))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                    out["skipped"].append(f"{path.name}: {exc}")
        elif source.is_file():
            for n, line in enumerate(source.read_text(encoding="utf-8").splitlines(), 1):
                if line.strip():
                    try:
                        raws.append((f"line {n}", json.loads(line)))
                    except json.JSONDecodeError as exc:
                        out["skipped"].append(f"line {n}: {exc}")
        else:
            raise ValueError(f"{source}: not a memory directory or an export file")
        mine = {e.id: e for e in self.entries(merged=True)}
        content = ("kind", "title", "text", "tags", "status", "stale_reason", "origin",
                   "author", "written_by", "confirmed_by", "project", "overturned_by")
        for label, raw in raws:
            try:
                entry = Entry.from_dict(raw)
                if not re.fullmatch(r"m[0-9a-f]{8,}", entry.id) or entry.kind not in KINDS:
                    raise ValueError("not a memory entry")
            except ValueError as exc:
                out["skipped"].append(f"{label}: {exc}")
                continue
            if (have := mine.get(entry.id)) is not None:
                same = all(getattr(have, f) == getattr(entry, f) for f in content)
                out["same" if same else "differs"].append(entry.id)
                continue
            # Its sources point into the other memory's owner's files.
            placed = replace(entry, scope=scope, merged_into="")
            if scope != "private":
                placed = replace(self._for_group(placed, datetime.now(UTC).isoformat(timespec="seconds")), scope=scope)
            where.mkdir(parents=True, exist_ok=True)
            self._write(placed)
            mine[entry.id] = placed
            out["added"].append(entry.id)
        return out

    # ---- how the entries are used -----------------------------------------------------

    def note_use(self, ids: Iterable[str], what: str, project: Path | None = None, *,
                 title: str = "", how: Mapping[str, str] | None = None) -> None:
        """Count entries ``shown`` to a project's agents or ``used`` by a decision, in the
        usage log of the directory each entry lives in. The group's log names the user and a
        hash of the project, not the project's title or how the entry was used. A log that
        cannot be written is a problem to report, never an error."""
        now = datetime.now(UTC).isoformat(timespec="seconds")
        key = hashlib.sha256(str(project).encode()).hexdigest()[:12] if project else ""
        lines: dict[str, list[str]] = {}
        for i in dict.fromkeys(ids):
            try:
                scope, path = self._path(i)
                if path.parent in self.peer_dirs:
                    continue
            except KeyError:
                continue
            record = {"id": i, "what": what, "when": now, "project": key, "user": self.user}
            if scope == "private":
                record.update(title=title, how=(how or {}).get(i, ""))
            lines.setdefault(scope, []).append(json.dumps(record, ensure_ascii=False) + "\n")
        for scope, records in lines.items():
            try:
                with (self.directory(scope) / USAGE).open("a", encoding="utf-8") as log:
                    log.write("".join(records))
            except OSError as exc:
                self.problems.append(f"{USAGE}: not written ({exc})")

    def usage(self, *, last_adoption: bool = False) -> dict[str, dict[str, Any]]:
        """Per entry id: times ``shown`` and ``used``, in how many projects each
        (``shown_projects``, ``used_projects``), and when last (``last``)."""
        seen: dict[str, dict[str, Any]] = {}
        for _, where in self._dirs():
            try:
                lines = (where / USAGE).read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                continue
            for line in lines:
                try:
                    r = json.loads(line)
                    i, what = str(r["id"]), str(r["what"])
                except (ValueError, KeyError, TypeError):
                    continue
                if what not in ("shown", "used"):
                    continue
                s = seen.setdefault(i, {"shown": 0, "used": 0, "last": "",
                                        "_shown": set(), "_used": set()})
                s[what] += 1
                s[f"_{what}"].add(r.get("project", ""))
                if what == "used":
                    s["last_used"] = max(s.get("last_used", ""), str(r.get("when", "")))
                s["last"] = max(s["last"], str(r.get("when", "")))
        return {i: {"shown": s["shown"], "used": s["used"], "last": s["last"],
                    "shown_projects": len(s["_shown"]), "used_projects": len(s["_used"]),
                    **({"last_used": s["last_used"]} if last_adoption and "last_used" in s else {})}
                for i, s in seen.items()}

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
        path = self.directory(scope) / PROFILE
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
        self._save(IMPORTS, record)
        return import_id

    def _save(self, kind: str, record: dict[str, Any]) -> None:
        path = self.root / kind / record["id"] / _RECORD[kind]
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def _records(self, kind: str) -> list[dict[str, Any]]:
        out = []
        for path in sorted((self.root / kind).glob(f"*/{_RECORD[kind]}")):
            try:
                out.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self.problems.append(f"{path.parent.name}/{path.name}: skipped ({exc})")
        return out

    def _pending(self, kind: str, draft_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        for record in self._records(kind):
            for d in record["drafts"]:
                if d["draft_id"] == draft_id and d["state"] == "pending":
                    return record, d
        raise KeyError(f"no pending {'import' if kind == IMPORTS else 'merge'} draft {draft_id}")

    def imports(self) -> list[dict[str, Any]]:
        return self._records(IMPORTS)

    def import_drafts(self) -> list[dict[str, Any]]:
        return [{**d, "import": r["id"], "import_title": r["title"]}
                for r in self.imports() for d in r["drafts"]]

    def accept_import(self, draft_id: str, *, scope: str = "private", **edits: Any) -> str:
        """Store an import draft (optionally edited: kind, title, text, tags), in the user's
        memory or the group's (``scope``; the profile draft is always the user's). An entry names
        the files its evidence points to (else all the import read) with their hashes, and
        the snapshot; the profile draft is appended to ``profile.md``. Returns the entry id,
        or "profile"."""
        record, draft = self._pending(IMPORTS, draft_id)
        self.directory(scope)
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
                                scope=scope, written_by=record.get("model", "import")).id
        draft.update(state="accepted", entry_id=entry_id)
        self._save(IMPORTS, record)
        return entry_id

    def reject_import(self, draft_id: str) -> None:
        record, draft = self._pending(IMPORTS, draft_id)
        draft["state"] = "rejected"
        self._save(IMPORTS, record)

    # ---- merging duplicates -----------------------------------------------------------

    def record_tidy(self, merges: Sequence[dict[str, Any]], conflicts: Sequence[dict[str, Any]],
                    notes: Sequence[str] = (), meta: Mapping[str, Any] | None = None) -> str:
        """Keep a review of the memory: the proposed merges (drafts, which wait for the
        user) and the contradictions it found (for the user to settle); returns its id."""
        review_id = f"t{datetime.now(UTC):%Y%m%d%H%M%S}{secrets.token_hex(2)}"
        self._save(REVIEWS, {
            "id": review_id, "created": datetime.now(UTC).isoformat(timespec="seconds"),
            "drafts": [{"draft_id": f"{review_id}-{i}", "state": "pending", "entry_id": None,
                        **m} for i, m in enumerate(merges, 1)],
            "conflicts": list(conflicts), "notes": list(notes), **dict(meta or {})})
        return review_id

    def reviews(self) -> list[dict[str, Any]]:
        return self._records(REVIEWS)

    def merge_drafts(self) -> list[dict[str, Any]]:
        return [{**d, "review": r["id"]} for r in self.reviews() for d in r["drafts"]]

    def accept_merge(self, draft_id: str, **edits: Any) -> str:
        """Store a merge draft (optionally edited: kind, title, text, tags) as a new entry in
        the scope of the entries it replaces. The new entry carries their sources and names
        them; they stay on disk marked ``merged_into`` and are hidden while the new entry
        exists (deleting it brings them back). Returns the new entry's id."""
        record, draft = self._pending(REVIEWS, draft_id)
        draft.update({k: v for k, v in edits.items() if v is not None})
        live = {e.id: e for e in self.entries(stale=False)}
        if gone := [i for i in draft["merges"] if i not in live]:
            raise ValueError(f"{', '.join(gone)} changed since this merge was proposed "
                             "(deleted, marked stale or merged); reject the draft and tidy "
                             "again")
        olds = [live[i] for i in draft["merges"]]
        for e in olds:
            self._editable(e.id)
            if e.scope == "public":
                self._mine(e, "merge")
        if len({e.scope for e in olds}) > 1:
            raise ValueError("the entries are no longer in the same memory (one was shared "
                             "or withdrawn); reject the draft and tidy again")
        same_project = len({json.dumps(e.project, sort_keys=True) for e in olds}) == 1
        titles = dict.fromkeys(e.project.get("title") or e.project.get("root", "") for e in olds)
        sources: list[dict[str, Any]] = [
            {"merged": e.id, "title": e.title, "author": e.author, "created": e.created}
            for e in olds]
        sources += _unique(s for e in olds for s in e.sources)
        new = self.add(draft["kind"], draft["title"], draft["text"],
                       dict(olds[0].project) if same_project
                       else {"title": "; ".join(filter(None, titles))},
                       sources, draft.get("tags", []), scope=olds[0].scope,
                       written_by=record.get("model", ""),
                       origin=olds[0].origin if len({e.origin for e in olds}) == 1 else "project")
        for e in olds:
            _, path = self._path(e.id)
            current, raw = self._read(path, e.scope)
            self._write(replace(current, merged_into=new.id), keep=raw)
        draft.update(state="accepted", entry_id=new.id)
        self._save(REVIEWS, record)
        return new.id

    def reject_merge(self, draft_id: str) -> None:
        record, draft = self._pending(REVIEWS, draft_id)
        draft["state"] = "rejected"
        self._save(REVIEWS, record)


def _unique(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items:
        if item not in out:
            out.append(item)
    return out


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
