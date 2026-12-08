"""Pick the memory entries that matter for a piece of work, with a model.

Keyword search misses entries written in another language or with other words ("世界模型"
and "world model"), so the store hands over candidates (the whole memory while it is small)
and a model picks the few that would change how the work is planned or done, saying why.
Without a model, or when it fails, the keyword matches are used and nothing is explained.

A large memory cannot be handed over whole. There the model first writes the work's keywords
in English and Chinese, with synonyms and the names of methods, tasks and datasets, and the
candidates are the keyword matches of the work and of those keywords (one more small call per
decision; if it fails the work's own words are used).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from tar_lab.core.workorder import Usage

from .store import Entry, Memory

_PICK = {"type": "object", "additionalProperties": False, "required": ["id", "why"],
         "properties": {"id": {"type": "string"}, "why": {"type": "string"}}}
PICK_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["picks"],
    "properties": {"picks": {"type": "array", "items": _PICK}}}
# Several queries in one call (the orders of one decision), keyed by the caller.
BATCH_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["queries"],
    "properties": {"queries": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["key", "picks"],
        "properties": {"key": {"type": "string"},
                       "picks": {"type": "array", "items": _PICK}}}}}}


EXPAND_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["queries"],
    "properties": {"queries": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["key", "keywords"],
        "properties": {"key": {"type": "string"},
                       "keywords": {"type": "array", "items": {"type": "string"}}}}}}}


class JsonModel(Protocol):
    def ask(self, prompt: str, schema: dict[str, Any], *, cwd: Path, log_dir: Path,
            timeout: float = 900) -> tuple[dict[str, Any], Usage]: ...


@dataclass
class Picked:
    entries: list[Entry]
    why: dict[str, str] = field(default_factory=dict)
    usage: Usage = field(default_factory=Usage)
    method: str = "model"  # "model" | "keywords" (no model, or it failed)
    error: str = ""

    expanded: str = ""  # the keywords a large memory was also searched with

    def record(self) -> dict[str, Any]:
        return {"ids": [e.id for e in self.entries], "why": self.why, "method": self.method,
                **({"error": self.error} if self.error else {}),
                **({"expanded": self.expanded} if self.expanded else {})}


_RULES = """\
Pick only entries that would change how this work is planned or done: an approach that
failed or gave a negative result, a baseline, config, dataset or script to reuse, a
decision and its reason, a review or pitfall that applies, or the user's own related work.
Entries may be written in another language than the work; judge the meaning, not the
words. Skip entries that are merely on the same broad topic. For each pick, `why` says in
one sentence, in the language of the work, what it changes. Pick none if none applies."""


def _listing(entries: Sequence[Entry]) -> str:
    return "\n".join(e.line(300) for e in entries)


def expand(model: JsonModel | None, memory: Memory, queries: Mapping[str, str], *, cwd: Path,
           log_dir: Path) -> tuple[dict[str, str], Usage]:
    """For a large memory, each piece of work's search keywords in English and Chinese (by
    key); nothing for a small memory, without a model, or when the model fails."""
    if model is None or not queries or not memory.large():
        return {}, Usage()
    work = "\n\n".join(f'<work key="{k}">\n{q[:2000]}\n</work>' for k, q in queries.items())
    prompt = f"""\
A researcher's memory of earlier projects is searched by keywords for these pieces of work.

{work}

For each piece of work (by its key) list up to 25 `keywords` to search with: its methods,
tasks, datasets, environments, models and failure modes, each in BOTH English and Chinese,
with common synonyms and abbreviations. Keywords only, no sentences."""
    try:
        data, usage = model.ask(prompt, EXPAND_SCHEMA, cwd=cwd, log_dir=log_dir / "expand",
                                timeout=300)
        return {str(q["key"]): " ".join(str(w) for w in q["keywords"])[:2000]
                for q in data["queries"] if q.get("key") in queries}, usage
    except (RuntimeError, TypeError, KeyError, ValueError, OSError):
        return {}, Usage()


def pick(model: JsonModel | None, memory: Memory, query: str, limit: int, *, cwd: Path,
         log_dir: Path) -> Picked:
    """At most ``limit`` entries for ``query``."""
    words, spent = expand(model, memory, {"q": query}, cwd=cwd, log_dir=log_dir)
    also = words.get("q", "")
    candidates = memory.candidates(query, also=also)
    if not candidates:
        return Picked([], method="keywords", usage=spent, expanded=also)
    if model is None:
        return Picked(memory.search(query, limit), method="keywords")
    prompt = f"""\
You select entries from a researcher's memory of earlier projects for new work.

<work>
{query[:4000]}
</work>

Memory entries (id in brackets):
{_listing(candidates)}

{_RULES} Pick at most {limit}."""
    try:
        data, usage = model.ask(prompt, PICK_SCHEMA, cwd=cwd, log_dir=log_dir, timeout=300)
        chosen = _chosen(data["picks"], candidates, limit)
    except (RuntimeError, TypeError, KeyError, ValueError, OSError) as exc:
        return Picked(memory.search(query, limit), method="keywords", error=str(exc)[:500],
                      usage=spent)
    return Picked([e for e, _ in chosen], {e.id: w for e, w in chosen}, usage + spent,
                  expanded=also)


def pick_many(model: JsonModel | None, memory: Memory, queries: Mapping[str, str], limit: int,
              *, cwd: Path, log_dir: Path) -> tuple[dict[str, Picked], Usage]:
    """``pick`` for several queries (keyed), in one model call."""
    words, spent = expand(model, memory, queries, cwd=cwd, log_dir=log_dir)
    pool: dict[str, Entry] = {}
    for k, q in queries.items():
        pool.update((e.id, e) for e in memory.candidates(q, also=words.get(k, "")))
    if not pool or not queries:
        return {k: Picked([], method="keywords") for k in queries}, spent
    if model is None:
        return {k: Picked(memory.search(q, limit), method="keywords")
                for k, q in queries.items()}, Usage()
    work = "\n\n".join(f'<work key="{k}">\n{q[:2000]}\n</work>' for k, q in queries.items())
    prompt = f"""\
You select entries from a researcher's memory of earlier projects for new pieces of work.

{work}

Memory entries (id in brackets):
{_listing(list(pool.values()))}

For each piece of work (by its key): {_RULES} Pick at most {limit} per piece."""
    try:
        data, usage = model.ask(prompt, BATCH_SCHEMA, cwd=cwd, log_dir=log_dir, timeout=300)
        answers = {q["key"]: q["picks"] for q in data["queries"]}
        out = {}
        for k in queries:
            chosen = _chosen(answers.get(k, []), list(pool.values()), limit)
            out[k] = Picked([e for e, _ in chosen], {e.id: w for e, w in chosen},
                            expanded=words.get(k, ""))
    except (RuntimeError, TypeError, KeyError, ValueError, OSError) as exc:
        return {k: Picked(memory.search(q, limit), method="keywords", error=str(exc)[:500])
                for k, q in queries.items()}, spent
    return out, usage + spent


def _chosen(picks: Sequence[Mapping[str, Any]], candidates: Sequence[Entry],
            limit: int) -> list[tuple[Entry, str]]:
    """The valid picks in order: known ids, once each, at most ``limit``."""
    by_id = {e.id: e for e in candidates}
    out: list[tuple[Entry, str]] = []
    for p in picks:
        entry = by_id.get(str(p.get("id", "")).strip("[] "))
        if entry is not None and all(entry is not e for e, _ in out):
            out.append((entry, str(p.get("why", "")).strip()))
    return out[:limit]
