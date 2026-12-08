"""How the platform's paper review compares with a venue's human reviewers
(``tarlab eval review``).

Papers with public reviews (OpenReview scores and decisions as compiled by Paper Copilot,
see :mod:`tar_lab.tools.calibration`) are sampled, half accepted and half rejected. The model
reviews each paper's text with the instruction the platform's reviewer follows and gives a
score on the venue's scale and a decision; the result is the rank correlation with the mean
human rating, the average difference, and how often the decision agrees.

The paper texts are the user's to supply (``<OpenReview id>.pdf``, ``.txt`` or ``.md`` in a
directory; ``sample`` lists what to fetch). The public PDF of an accepted paper is its
camera-ready version: it names the authors, says where it was published and was revised
after the reviews, while a rejected paper's is the anonymous submission. ``anonymise``
removes the title block, the venue's status line and the acknowledgements, but the revised
text remains, so agreement measured this way flatters the reviewer. Treat the numbers as an
upper bound, on a small sample.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tar_lab.core.workorder import Usage
from tar_lab.tools.calibration import Paper

from .trust import JsonModel, Score, _rate

TEXT_LIMIT = 60_000
SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["rating", "decision", "weaknesses"],
    "properties": {"rating": {"type": "number"},
                   "decision": {"type": "string", "enum": ["accept", "reject"]},
                   "weaknesses": {"type": "array", "items": {"type": "string"}}}}
_STATUS = re.compile(r"^\s*(published as|under review as|accepted (at|to|by)|to appear in|"
                     r"camera[- ]ready|proceedings of|workshop track|\d+(st|nd|rd|th) "
                     r"(international )?conference)\b.*$", re.IGNORECASE | re.MULTILINE)
_ACK = re.compile(r"^\s*(\d+\.?\s*)?(acknowledge?ments?|author contributions?|funding)\s*$"
                  r".*?(?=^\s*(\d+\.?\s*)?(references|bibliography|appendix)\b|\Z)",
                  re.IGNORECASE | re.MULTILINE | re.DOTALL)


def sample(papers: Sequence[Paper], n: int, seed: int = 0) -> list[Paper]:
    """``n`` rated, decided papers, half accepted and half rejected, the same for the same
    seed whatever the order of ``papers``."""
    def order(p: Paper) -> str:
        return hashlib.sha256(f"{seed}:{p.id}".encode()).hexdigest()

    out: list[Paper] = []
    for outcome, k in (("accepted", n - n // 2), ("rejected", n // 2)):
        pool = sorted((p for p in papers if p.outcome == outcome and p.ratings and p.id),
                      key=order)
        out += pool[:k]
    return sorted(out, key=order)


def anonymise(text: str) -> str:
    """The paper's text from its abstract on, without the venue's status lines and the
    acknowledgements, cut to what one review reads."""
    start = re.search(r"^\s*abstract\b", text, re.IGNORECASE | re.MULTILINE)
    body = text[start.start():] if start else text
    body = _ACK.sub("", _STATUS.sub("", body))
    return body.lstrip()[:TEXT_LIMIT]


def paper_text(paper_id: str, papers_dir: Path) -> str | None:
    """The text of ``<id>.txt``, ``.md`` or ``.pdf`` (through ``pdftotext``) in
    ``papers_dir``; None when there is none or it cannot be read."""
    for suffix in (".txt", ".md"):
        path = papers_dir / f"{paper_id}{suffix}"
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            if text.strip():
                return text
    pdf = papers_dir / f"{paper_id}.pdf"
    if pdf.is_file() and shutil.which("pdftotext"):
        run = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True,
                             text=True, timeout=120, check=False)
        return run.stdout if run.returncode == 0 and run.stdout.strip() else None
    return None


def prompt(text: str, venue: str, scale: Sequence[float], threshold: float | None) -> str:
    bar = (f" Papers with a mean rating of about {threshold:g} or more were mostly accepted."
           if threshold is not None else "")
    return f"""\
You review a submission to {venue} as one of its reviewers. Review it as the platform's
reviewer does: summary, strengths, weaknesses, major and minor issues, then an overall score.
Check whether the claims follow from the evidence: data leakage, unfair baselines, too few
seeds, missing ablations, selective reporting, measures that cannot show what is claimed.

Give `rating` on the venue's own scale, whose values in use are {", ".join(f"{s:g}" for s in scale)}.{bar}
Give `decision` (accept or reject) as you would recommend it, and the main `weaknesses`
(at most five, one sentence each). Judge only the text below; you do not know its authors
or what was decided.

<paper>
{text}
</paper>"""


def _ranks(xs: Sequence[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    ranks = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Rank correlation (ties share the mean rank); None for fewer than three pairs or when
    one side does not vary."""
    if len(xs) < 3 or len(xs) != len(ys):
        return None
    a, b = _ranks(xs), _ranks(ys)
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True))
    va, vb = sum((x - ma) ** 2 for x in a), sum((y - mb) ** 2 for y in b)
    return cov / (va * vb) ** 0.5 if va and vb else None


def run_review(model: JsonModel, papers: Sequence[Paper], papers_dir: Path, *, venue: str,
               scale: Sequence[float], threshold: float | None, log_dir: Path) -> Score:
    rows: list[dict[str, Any]] = []
    usage = Usage()
    for p in papers:
        text = paper_text(p.id, papers_dir)
        if text is None:
            rows.append({"id": p.id, "title": p.title, "skipped": "no readable text in "
                         f"{papers_dir} (expected {p.id}.pdf, .txt or .md)"})
            continue
        blind_text = anonymise(text)
        data, used = model.ask(prompt(blind_text, venue, scale, threshold), SCHEMA,
                               cwd=log_dir, log_dir=log_dir / re.sub(r"\W", "_", p.id))
        usage = usage + used
        rows.append({"id": p.id, "title": p.title, "outcome": p.outcome,
                     "input_sha256": hashlib.sha256(blind_text.encode()).hexdigest(),
                     "human_mean": p.mean, "human_ratings": p.ratings,
                     "rating": float(data["rating"]), "decision": data["decision"],
                     "weaknesses": list(data["weaknesses"])[:5]})
    done = [r for r in rows if "rating" in r]
    acc = [r for r in done if r["outcome"] == "accepted"]
    rej = [r for r in done if r["outcome"] == "rejected"]
    rho = spearman([r["rating"] for r in done], [r["human_mean"] for r in done])
    metrics: dict[str, float | int] = {
        "reviewed": len(done), "skipped": len(rows) - len(done),
        "decision_agreement": _rate(sum(1 for r in done if (r["decision"] == "accept")
                                        == (r["outcome"] == "accepted")), len(done)),
        "rejected_papers_accepted": _rate(sum(1 for r in rej if r["decision"] == "accept"),
                                          len(rej)),
        "accepted_papers_rejected": _rate(sum(1 for r in acc if r["decision"] == "reject"),
                                          len(acc)),
        "mean_rating_minus_human": (sum(r["rating"] - r["human_mean"] for r in done)
                                    / len(done)) if done else 0.0}
    if rho is not None:
        metrics["spearman_with_human_mean"] = rho
    if acc and rej:
        metrics["mean_rating_accepted_minus_rejected"] = (
            sum(r["rating"] for r in acc) / len(acc) - sum(r["rating"] for r in rej) / len(rej))
    return Score("review", metrics, rows, usage)
