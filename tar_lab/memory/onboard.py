"""A briefing for someone starting on a direction, written from the research memory.

A newcomer to a group (or the user returning to a direction) gets what the memory holds on
it: what was worked on, what was given up and why, what can be reused, the pitfalls, what to
read and where to start. A model picks the entries and writes the statements; the program
keeps only statements that name entries the model was given, so nothing in the briefing
lacks a source, and lists each entry with its author (whom to ask). The briefing is a lead,
like the memory itself. When the model fails, the entries are listed as they are.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tar_lab.core.workorder import Usage

from . import recall
from .store import Entry, Memory, profile_brief

SECTIONS = ("worked_on", "abandoned", "reusable", "pitfalls", "reading", "first_steps")
_ITEM = {"type": "object", "additionalProperties": False, "required": ["text", "ids"],
         "properties": {"text": {"type": "string"},
                        "ids": {"type": "array", "items": {"type": "string"}}}}
SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": list(SECTIONS),
    "properties": {s: {"type": "array", "items": _ITEM} for s in SECTIONS}}
_HEADINGS = {
    "zh": {"title": "入门简报", "worked_on": "做过什么", "abandoned": "放弃过的方向和原因",
           "reusable": "可以直接复用的", "pitfalls": "踩过的坑", "reading": "建议先读",
           "first_steps": "建议从哪里开始", "sources": "依据的记忆条目",
           "note": ("本简报由模型根据科研记忆写成，每句话后面方括号里是它依据的条目。记忆只是线索，"
                    "不是证据：用之前请核对条目的来源，有疑问就问条目的作者。"),
           "none": "科研记忆里没有和这个方向相关的条目。",
           "failed": "模型没有写成简报，下面按原样列出相关条目。",
           "stale": "已过时", "author": "作者", "confirmed": "确认人", "group": "课题组", "private": "个人", "public": "公开"},
    "en": {"title": "Briefing", "worked_on": "What was worked on",
           "abandoned": "What was given up, and why", "reusable": "What can be reused",
           "pitfalls": "Pitfalls", "reading": "Read first", "first_steps": "Where to start",
           "sources": "The memory entries behind this",
           "note": ("Written by a model from the research memory; the brackets after each "
                    "statement name the entries it rests on. The memory is a lead, not "
                    "evidence: check an entry's sources before relying on it, and ask its "
                    "author when in doubt."),
           "none": "The research memory holds nothing on this direction.",
           "failed": "The model did not write the briefing; the entries are listed as they are.",
           "stale": "stale", "author": "author", "confirmed": "confirmed by", "group": "group", "private": "private", "public": "public"}}


@dataclass
class Pack:
    text: str
    entries: list[Entry] = field(default_factory=list)  # those the briefing names
    dropped: int = 0  # statements left out because they named no entry the model was given
    usage: Usage = field(default_factory=Usage)
    error: str = ""


def _prompt(direction: str, entries: Sequence[Entry], why: Mapping[str, str], profile: str,
            language: str) -> str:
    listing = "\n".join(e.line(1500) + (f"\n  relevant because: {why[e.id]}" if why.get(e.id)
                                        else "") for e in entries)
    return f"""\
You brief a researcher who is starting on a direction, from the research memory of the
people they join. They have not seen these projects.

<direction>
{direction[:4000]}
</direction>

{profile_brief(profile)}

Memory entries (id in brackets; `STALE` entries were overturned, say so if you use one):
{listing}

Select one complete sentence, title, or complete entry text per statement, copied verbatim
from its cited entry. Keep its language, qualifications and negations. Headings will be
rendered in {language}. Each item supplies the source entry's `ids`:
- `worked_on`: what was done on this direction, and what came of it.
- `abandoned`: approaches that failed or were given up, with the reason.
- `reusable`: baselines, configs, data, scripts and protocols to reuse, with where they are.
- `pitfalls`: mistakes to avoid and review feedback that applies.
- `reading`: papers and notes to read first, only ones an entry names.
- `first_steps`: what to do first, given all of the above.
State only what the entries say. A statement without an entry is discarded, so leave a
section empty rather than fill it from general knowledge. Do not invent ids."""


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[。！？])|(?<=[.!?])\s+", text) if s.strip()]


def _statements(entry: Entry) -> set[str]:
    return {entry.title.strip(), entry.text.strip(), *_sentences(entry.text)}


def _table(entries: Sequence[Entry], h: Mapping[str, str]) -> list[str]:
    out = []
    for e in entries:
        who = f"{h['author']}: {e.written_by}" if e.written_by else ""
        confirmer = f"{h['confirmed']}: {e.confirmed_by}" if e.confirmed_by else ""
        stale = f"{h['stale']}: {e.stale_reason}" if e.status == "stale" else ""
        where = e.project.get("title") or e.project.get("root", "")
        facts = ", ".join(filter(None, (e.kind, h[e.scope], who, confirmer, where, e.created[:10], stale)))
        out.append(f"- [{e.id}] {e.title} ({facts})")
    return out


def write(model: recall.JsonModel | None, memory: Memory, direction: str, *,
          language: str = "Chinese", limit: int = 30, log_dir: Path) -> Pack:
    """The briefing on ``direction`` as Markdown, from at most ``limit`` entries."""
    h = _HEADINGS["zh" if language.lower() in ("chinese", "zh", "中文") else "en"]
    head = [f"# {h['title']}: {direction.strip()[:200]}", "", h["note"], ""]
    log_dir.mkdir(parents=True, exist_ok=True)
    picked = recall.pick(model, memory, direction, limit, cwd=log_dir, log_dir=log_dir)
    if not picked.entries:
        return Pack("\n".join([*head, h["none"], ""]), usage=picked.usage, error=picked.error)
    by_id = {e.id: e for e in picked.entries}
    usage, error, data = picked.usage, picked.error, None
    if model is not None and not error:
        try:
            data, more = model.ask(
                _prompt(direction, picked.entries, picked.why, memory.profiles(), language),
                SCHEMA, cwd=log_dir, log_dir=log_dir, timeout=600)
            usage = usage + more
        except (RuntimeError, TypeError, KeyError, ValueError, OSError) as exc:
            error = str(exc)[:500]
    if not isinstance(data, dict):
        lines = [*head, h["failed"], "", f"## {h['sources']}", *_table(picked.entries, h), "",
                 *(f"- {s} [{e.id}]" for e in picked.entries for s in _sentences(e.text)), ""]
        return Pack("\n".join(lines), picked.entries, 0, usage, error or "no model")
    lines, used, dropped = list(head), dict[str, Entry](), 0
    for section in SECTIONS:
        items: list[str] = []
        for item in data.get(section) or []:
            ids = [i for i in dict.fromkeys(str(x).strip("[] ") for x in item.get("ids", []))
                   if i in by_id]
            text = str(item.get("text", "")).strip()
            if not ids or not text or any(text not in _statements(by_id[i]) for i in ids):
                dropped += 1
                continue
            used.update((i, by_id[i]) for i in ids)
            items.extend(f"- {s} [{', '.join(ids)}]" for s in _sentences(text))
        if items:
            lines += [f"## {h[section]}", *items, ""]
    named = [e for e in picked.entries if e.id in used]
    if not named:
        lines += [h["none"], ""]
    else:
        lines += [f"## {h['sources']}", *_table(named, h), ""]
    return Pack("\n".join(lines), named, dropped, usage, error)
