"""Pick the memory entries that matter for a piece of work, with a model.

Keyword search misses entries written in another language or with other words ("世界模型"
and "world model"), so the store hands over candidates (the whole memory while it is small)
and a model picks the few that would change how the work is planned or done, saying why.
Without a model, or when it fails, the keyword matches are used and nothing is explained.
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

    def record(self) -> dict[str, Any]:
        return {"ids": [e.id for e in self.entries], "why": self.why, "method": self.method,
                **({"error": self.error} if self.error else {})}


_RULES = """\
Pick only entries that would change how this work is planned or done: an approach that
failed or gave a negative result, a baseline, config, dataset or script to reuse, a
decision and its reason, a review or pitfall that applies, or the user's own related work.
Entries may be written in another language than the work; judge the meaning, not the
words. Skip entries that are merely on the same broad topic. For each pick, `why` says in
one sentence, in the language of the work, what it changes. Pick none if none applies."""


def _listing(entries: Sequence[Entry]) -> str:
    return "\n".join(e.line(300) for e in entries)


def pick(model: JsonModel | None, memory: Memory, query: str, limit: int, *, cwd: Path,
         log_dir: Path) -> Picked:
    """At most ``limit`` entries for ``query``."""
    candidates = memory.candidates(query)
    if not candidates:
        return Picked([], method="keywords")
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
        return Picked(memory.search(query, limit), method="keywords", error=str(exc)[:500])
    return Picked([e for e, _ in chosen], {e.id: w for e, w in chosen}, usage)


def pick_many(model: JsonModel | None, memory: Memory, queries: Mapping[str, str], limit: int,
              *, cwd: Path, log_dir: Path) -> tuple[dict[str, Picked], Usage]:
    """``pick`` for several queries (keyed), in one model call."""
    pool: dict[str, Entry] = {}
    for q in queries.values():
        pool.update((e.id, e) for e in memory.candidates(q))
    if not pool or not queries:
        return {k: Picked([], method="keywords") for k in queries}, Usage()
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
            out[k] = Picked([e for e, _ in chosen], {e.id: w for e, w in chosen})
    except (RuntimeError, TypeError, KeyError, ValueError, OSError) as exc:
        return {k: Picked(memory.search(q, limit), method="keywords", error=str(exc)[:500])
                for k, q in queries.items()}, Usage()
    return out, usage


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
