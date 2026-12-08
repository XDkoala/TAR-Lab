"""Find duplicates and contradictions in the research memory, with a model.

As projects and people add entries, the same failure or baseline gets recorded more than
once and later results contradict earlier ones. A model reads the active entries and
proposes merges (one new entry replacing several that record the same thing) and lists
contradictions. Nothing changes until the user accepts a merge; contradictions are never
settled by the model, only shown, because which side holds is a research judgement.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from tar_lab.core.workorder import Usage

from .recall import JsonModel
from .store import KINDS, Memory

_STRS = {"type": "array", "items": {"type": "string"}}
_MERGE = {"type": "object", "additionalProperties": False,
          "required": ["ids", "kind", "title", "text", "tags", "why"],
          "properties": {"ids": _STRS, "kind": {"type": "string", "enum": list(KINDS)},
                         "title": {"type": "string"}, "text": {"type": "string"},
                         "tags": _STRS, "why": {"type": "string"}}}
_CONFLICT = {"type": "object", "additionalProperties": False, "required": ["ids", "what"],
             "properties": {"ids": _STRS, "what": {"type": "string"}}}
SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["merges", "conflicts"],
    "properties": {"merges": {"type": "array", "items": _MERGE},
                   "conflicts": {"type": "array", "items": _CONFLICT}}}
# What one call reads; the newest entries beyond it are left for the next run and reported.
BUDGET = 150_000


def _prompt(listing: str, language: str) -> str:
    return f"""\
You tidy the research memory of a researcher and their group: entries written at different
times, by different people, from projects and imported material.

Entries (id in brackets, then kind, where it came from, date, title, tags and text):
{listing}

`merges`: groups of entries that record the same thing: the same finding, the same failure
with the same cause, the same baseline, config or lesson. Entries on the same topic with
different findings, settings or conclusions are not duplicates; leave them apart. For each
group write the one entry that replaces them: `kind`, `title` and `text` in {language}, `tags`
(the union, English and Chinese). The text must keep every specific of the originals (numbers,
settings, paths, reasons); where they differ in a detail, state both and which entry said
which. Add nothing the originals do not say. `why`: one sentence on why they are the same.
An entry belongs to at most one group; a group has at least two entries.

`conflicts`: groups of entries that contradict each other under comparable conditions (one
says an approach worked, another that it failed; different numbers for the same setup). Do
not settle them: `what` says in one or two sentences, in {language}, what differs.

Return empty lists when there is nothing to merge or flag."""


def review(model: JsonModel, memory: Memory, *, language: str = "Chinese",
           log_dir: Path) -> tuple[str, Usage]:
    """Have ``model`` review the active entries and record its proposals for the user;
    returns the review id and the model's usage."""
    entries = memory.entries(stale=False)
    if len(entries) < 2:
        raise ValueError("fewer than two active entries; nothing to tidy")
    lines, size, notes = [], 0, list[str]()
    for n, e in enumerate(entries):
        line = e.line(1200)
        if size + len(line) > BUDGET:
            notes.append(f"{len(entries) - n} newer entries were not read (too many for one "
                         "review)")
            entries = entries[:n]
            break
        lines.append(line)
        size += len(line)
    by_id = {e.id: e for e in entries}
    log_dir.mkdir(parents=True, exist_ok=True)
    data, usage = model.ask(_prompt("\n".join(lines), language), SCHEMA, cwd=log_dir,
                            log_dir=log_dir, timeout=900)

    def known(ids: Any) -> list[str]:
        return [i for i in dict.fromkeys(str(x).strip("[] ") for x in ids or []) if i in by_id]

    taken: set[str] = set()
    merges = []
    for m in data.get("merges") or []:
        ids = [i for i in known(m.get("ids")) if i not in taken]
        title, text = str(m.get("title", "")).strip(), str(m.get("text", "")).strip()
        if len(ids) < 2 or m.get("kind") not in KINDS or not title or not text:
            continue
        if len({by_id[i].scope for i in ids}) > 1:
            notes.append(f"{', '.join(ids)} look like duplicates, but some are your own and "
                         "some the group's; share or withdraw one to merge them")
            continue
        taken.update(ids)
        merges.append({"kind": m["kind"], "title": title, "text": text,
                       "tags": [str(t) for t in m.get("tags") or []], "merges": ids,
                       "why": str(m.get("why", "")).strip()})
    conflicts = [{"ids": ids, "what": str(c.get("what", "")).strip()}
                 for c in data.get("conflicts") or []
                 if len(ids := known(c.get("ids"))) >= 2 and str(c.get("what", "")).strip()]
    review_id = memory.record_tidy(merges, conflicts, notes, {
        "model": str(getattr(model, "model", "")), "usage": asdict(usage),
        "entries_read": len(entries)})
    return review_id, usage
