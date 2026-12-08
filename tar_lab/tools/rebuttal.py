"""The reply to reviews, checked point by point (requirements §4, the review entry point).

A project that answers reviews keeps two files in its workspace. ``reports/review_points.json``
lists the reviewers' points, written once from the reviews before the work starts::

    [{"id": "R1.2", "reviewer": "R1", "quote": "...", "asks": "experiment"}, ...]

``asks`` is what the point calls for: ``experiment``, ``analysis``, ``clarification``,
``writing``, ``claim`` (a claim to weaken or support) or ``other``. ``reports/review_response.md``
answers each point under its own heading::

    ## R1.2
    Status: addressed
    Changes: paper/sections/experiments.tex
    Evidence: results/supplementary/seeds.json
    We ran five seeds; the gain is 1.9 +- 0.4 points (Table 3).

``Status`` is ``addressed``, ``partly``, ``declined`` or ``clarified``; ``Changes`` names the
paper files changed for it, ``Evidence`` the result files behind it (both workspace paths,
comma separated, optional where nothing applies). ``check`` holds the reply to what it says:
every point answered, a point asking for an experiment backed by result files, every named
file present, a changed paper file different from the submitted version, and the numbers in
an answer found in its evidence. It reads files only; whether an answer convinces is the
reviewer agent's and the user's judgement.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from tar_lab.core import seal

from .paper_check import FAIL, PASS, WARN, Check

POINTS = "reports/review_points.json"
RESPONSE = "reports/review_response.md"
ASKS = ("experiment", "analysis", "clarification", "writing", "claim", "other")
NEEDS_EVIDENCE = frozenset({"experiment", "analysis"})
STATUSES = ("addressed", "partly", "declined", "clarified")
REASON_CHARS = 40  # a declined or partial answer says why in at least this much
_HEAD = re.compile(r"^#{2,3}[ \t]+\[?([A-Za-z]+\d*[.\-]\d+[a-z]?)\]?[ \t]*(.*)$", re.MULTILINE)
_FIELD = re.compile(r"^[ \t]*[-*]?[ \t]*(Status|Changes|Evidence)[ \t]*[:：][ \t]*(.*)$",
                    re.IGNORECASE | re.MULTILINE)
_NUMBER = re.compile(r"(?<![\w.])[-+]?\d+\.\d+%?|(?<![\w.])\d+%")
MAX_EVIDENCE_BYTES = 5 << 20


@dataclass
class Answer:
    point: str
    status: str = ""
    changes: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    text: str = ""


def parse_response(text: str) -> dict[str, Answer]:
    """The answers in ``review_response.md``, by point id (the first of a repeated id)."""
    heads = list(_HEAD.finditer(text))
    out: dict[str, Answer] = {}
    for i, m in enumerate(heads):
        body = text[m.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        answer = Answer(m.group(1))
        for f in _FIELD.finditer(body):
            name, value = f.group(1).lower(), f.group(2).strip()
            if name == "status":
                answer.status = value.lower().strip(" *`.")
            else:
                items = [v.strip(" `*") for v in re.split(r"[,;，；]", value)]
                setattr(answer, name, [v for v in items if v and v.lower() not in ("-", "none")])
        answer.text = _FIELD.sub("", body).strip()
        out.setdefault(answer.point, answer)
    return out


def _points(ws: Path) -> tuple[list[dict[str, str]], str]:
    path = ws / POINTS
    if not path.is_file():
        return [], f"`{POINTS}` is missing: list the reviewers' points first"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return [], f"`{POINTS}` is not valid JSON ({exc})"
    if not isinstance(data, list) or not data or not all(isinstance(p, dict) and str(p.get("id", "")).strip()
                                             for p in data):
        return [], f"`{POINTS}` must be a list of objects, each with an `id`"
    ids = [str(p["id"]).strip() for p in data]
    if len(set(ids)) != len(ids):
        return [], f"duplicate reviewer point ids in {POINTS}"
    return [{k: str(v) for k, v in p.items()} for p in data], ""


def _inside(ws: Path, rel: str) -> Path | None:
    path = (ws / rel).resolve()
    return path if path.is_relative_to(ws.resolve()) else None


def find_submitted(ws: Path) -> Path | None:
    """The submitted paper's LaTeX directory: a parent project's ``paper/``, else the
    shallowest directory under ``inputs/`` with a ``main.tex``."""
    revisions = ws / "inputs" / "revisions"
    ledger = ws.parent / "ledger.sqlite"
    if revisions.is_dir() and ledger.is_file():
        # Only published rounds count, even after a crash between snapshot and ledger writes.
        db = sqlite3.connect(f"{ledger.resolve().as_uri()}?mode=ro", uri=True)
        try:
            row = db.execute("SELECT payload FROM events WHERE kind = 'project.revision' "
                             "ORDER BY seq DESC LIMIT 1").fetchone()
        finally:
            db.close()
        if row:
            paper = _inside(ws, json.loads(row[0])["submitted"])
            if paper is None or not (paper / "main.tex").is_file():
                raise ValueError("the submitted snapshot for the current revision is missing")
            return paper
    elif revisions.is_dir():
        papers = sorted(revisions.glob("*/paper/main.tex"))
        if papers:
            return papers[-1].parent
    parents = sorted((ws / "inputs" / "parents").glob("*/workspace/paper/main.tex"))
    if not parents:
        parents = sorted((ws / "inputs" / "parents").glob("*/paper/main.tex"))
    if parents:
        return parents[0].parent
    found = sorted((ws / "inputs").rglob("main.tex"), key=lambda p: (len(p.parts), p))
    return next((p.parent for p in found if not p.is_relative_to(revisions)), None)


def _evidence_text(paths: Sequence[Path]) -> str:
    parts = []
    for p in paths:
        try:
            if p.is_file() and p.stat().st_size <= MAX_EVIDENCE_BYTES:
                parts.append(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
    return "\n".join(parts)


def _in(number: str, text: str) -> bool:
    """``number`` (as written in an answer) appears in ``text``, also as a fraction for a
    percentage (81.2% in a file holding 0.812) and with trailing zeros dropped."""
    plain = number.rstrip("%").lstrip("+")
    forms = {plain, plain.rstrip("0").rstrip(".") if "." in plain else plain}
    if number.endswith("%"):
        try:
            value = float(plain) / 100
            forms |= {f"{value:.{d}f}".rstrip("0") for d in range(2, 6)}
        except ValueError:
            pass
    return any(re.search(rf"(?<![\d.]){re.escape(f)}(?!\d)", text) for f in forms if f)


def check(ws: Path, submitted: Path | None = None) -> list[Check]:
    """The checks of the reply in workspace ``ws``; ``submitted`` is the submitted paper's
    directory (default: ``find_submitted``)."""
    ws = ws.resolve()
    points, problem = _points(ws)
    if problem:
        return [Check("points", FAIL, problem)]
    response = ws / RESPONSE
    if not response.is_file():
        return [Check("points", PASS, f"{len(points)} points"),
                Check("response", FAIL, f"`{RESPONSE}` is missing")]
    checks_for_round = []
    original = submitted if submitted is not None else find_submitted(ws)
    before: dict[str, str] | None = None
    if original is not None and original.parent.parent == ws / "inputs" / "revisions":
        baseline = original.parent / "results-before.json"
        if baseline.is_file():
            before = json.loads(baseline.read_text(encoding="utf-8"))
            protected = [rel for rel in before if rel.startswith("results/final/")]
            changed_final = [rel for rel in protected
                             if seal._sha256(ws / rel) != before[rel]]
            if changed_final:
                checks_for_round.append(Check("final", FAIL, "submitted final results changed",
                                              changed_final))
        previous = original.parent / response.name
        if previous.is_file() and previous.read_bytes() == response.read_bytes():
            checks_for_round.append(Check("round", FAIL, "reply is unchanged from the previous round"))
    answers = parse_response(response.read_text(encoding="utf-8", errors="replace"))
    submitted = original
    old_hashes = set(before.values()) if before is not None else set()
    ids = [p["id"].strip() for p in points]
    asks = {p["id"].strip(): p.get("asks", "other").strip().lower() for p in points}
    unanswered = [i for i in ids if i not in answers]
    extra = [i for i in answers if i not in asks]
    status, evidence, files, changed, numbers, reasons = [], [], [], [], [], []
    for pid in ids:
        a = answers.get(pid)
        if a is None:
            continue
        if a.status not in STATUSES:
            status.append(f"{pid}: Status `{a.status or '(none)'}`; one of {', '.join(STATUSES)}")
        if a.status in ("declined", "partly") and len(a.text) < REASON_CHARS:
            reasons.append(f"{pid}: {a.status} without a reason")
        if asks.get(pid) in NEEDS_EVIDENCE and a.status in ("addressed", "partly") \
                and not a.evidence:
            evidence.append(f"{pid}: asks for {asks[pid]}, answered {a.status} without Evidence")
        found: list[Path] = []
        for rel in a.evidence:
            path = _inside(ws, rel)
            if path is None or not path.exists():
                files.append(f"{pid}: Evidence `{rel}` not found")
            else:
                found.extend(p for p in ([path] if path.is_file() else sorted(path.rglob("*")))
                             if p.is_file() and p.resolve().is_relative_to(ws))
                if path.is_relative_to(ws / "inputs"):
                    evidence.append(f"{pid}: Evidence `{rel}` is an earlier result under "
                                    "inputs/, not a supplementary one")
        if (before is not None and asks.get(pid) in NEEDS_EVIDENCE
                and a.status in ("addressed", "partly") and a.evidence
                and not any(p.resolve().is_relative_to(ws / "results" / "supplementary")
                            and seal._sha256(p) not in old_hashes for p in found)):
            evidence.append(f"{pid}: supply new results under results/supplementary/")
        for rel in a.changes:
            path = _inside(ws, rel)
            if path is None or not path.is_file():
                files.append(f"{pid}: Changes `{rel}` not found")
            elif submitted is not None and rel.startswith("paper/"):
                old = submitted / rel.removeprefix("paper/")
                if old.is_file() and old.read_bytes() == path.read_bytes():
                    changed.append(f"{pid}: `{rel}` is the same as the submitted version")
        if found:
            known = _evidence_text(found)
            missing = [n for n in dict.fromkeys(_NUMBER.findall(a.text)) if not _in(n, known)]
            if missing:
                numbers.append(f"{pid}: {', '.join(missing[:8])} not in its evidence")
    checks = [Check("points", PASS, f"{len(points)} points"),
              Check("answered", FAIL if unanswered else PASS,
                    f"{len(unanswered)} of {len(ids)} points unanswered" if unanswered
                    else f"all {len(ids)} points answered", unanswered),
              Check("status", FAIL if status else PASS,
                    f"{len(status)} answers without a valid status" if status else "valid", status),
              Check("evidence", FAIL if evidence else PASS,
                    f"{len(evidence)} answers lack supplementary evidence" if evidence
                    else "every experiment or analysis point has its results", evidence),
              Check("files", FAIL if files else PASS,
                    f"{len(files)} named files missing" if files else "all named files exist",
                    files),
              Check("changes", FAIL if changed else PASS,
                    f"{len(changed)} files named as changed are unchanged" if changed else
                    ("checked against " + str(submitted)) if submitted
                    else "no submitted version to compare with", changed),
              Check("numbers", WARN if numbers else PASS,
                    f"{len(numbers)} answers cite numbers their evidence does not hold" if numbers
                    else "numbers found in their evidence", numbers),
              Check("reasons", WARN if reasons else PASS,
                    f"{len(reasons)} declined or partial answers give no reason" if reasons
                    else "declined and partial answers give reasons", reasons)]
    if extra:
        checks.append(Check("unknown", WARN, f"{len(extra)} answers to points not in "
                            f"`{POINTS}`", extra))
    if submitted is not None and not (ws / "paper" / "diff.pdf").is_file():
        checks.append(Check("diff", WARN, "no `paper/diff.pdf`: build it with `tarlab tex diff "
                            f"{submitted} paper`"))
    return checks + checks_for_round


def problems(ws: Path, submitted: Path | None = None) -> list[str]:
    """What fails, one line each (details included), for holding back a finish."""
    out = []
    for c in check(ws, submitted):
        if c.status == FAIL:
            out.append(c.summary + (": " + "; ".join(c.details[:10]) if c.details else ""))
    return out
