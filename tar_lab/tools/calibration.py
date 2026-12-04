"""Review-score calibration against a venue's real reviews (``tarlab review calibrate``).

A reviewer agent's "6/10" means little until it is placed on the venue's own scale. This
module reads the venue's public OpenReview record as compiled by Paper Copilot
(``papercopilot/paperlists``, https://github.com/papercopilot/paperlists: per paper the
title, keywords, abstract, every reviewer's rating and the decision) and reports

- the rating scale actually used and the acceptance rate;
- for each mean-rating band, how many decided papers were accepted;
- the submissions most similar to the paper (TF-IDF over title, keywords and abstract),
  with their ratings and decisions.

With an OpenReview account (``OPENREVIEW_USERNAME`` and ``OPENREVIEW_PASSWORD`` in the
environment or ``literature.env``) the review texts of the most similar papers are added.
OpenReview's API serves guests a challenge page instead of reviews, so without an account
only scores are available. Only public data is fetched; nothing is posted.

The calibration is a reference for the reviewer, not a verdict: similar papers being
accepted does not make this one good.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import statistics
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx2

from .datacache import DataUnavailable, Fetch, fetch, http_get

PAPERLISTS_REPO = "https://github.com/papercopilot/paperlists"
_URLS = ("https://media.githubusercontent.com/media/papercopilot/paperlists/main/{c}/{c}{y}.json",
         "https://raw.githubusercontent.com/papercopilot/paperlists/main/{c}/{c}{y}.json")
OPENREVIEW_API = "https://api2.openreview.net"
MIN_DECIDED = 100
BAND = 0.5
TEXT_LIMIT = 1500
_STOP = frozenset(["the", "and", "for", "with", "that", "this", "from", "are", "our", "we", "which", "their", "these", "using", "use", "based", "can", "not", "but", "has", "have", "via", "its", "into", "than", "more", "also", "such", "been", "both", "other", "new", "show", "shows", "paper", "approach", "method", "methods", "propose", "proposed", "results", "model", "models", "learning", "task", "tasks"])


@dataclass
class Paper:
    id: str
    title: str
    status: str
    outcome: str  # accepted, rejected, withdrawn, desk_rejected, pending
    ratings: list[float]
    keywords: str = ""
    abstract: str = ""
    url: str = ""
    extra: dict[str, float] = field(default_factory=dict)  # soundness, presentation, ...

    @property
    def mean(self) -> float | None:
        return statistics.fmean(self.ratings) if self.ratings else None


def outcome(status: str) -> str:
    s = status.strip().lower()
    if "withdraw" in s:
        return "withdrawn"
    if "desk" in s:
        return "desk_rejected"
    if "reject" in s:
        return "rejected"
    if s in ("", "active", "submitted", "under review", "pending"):
        return "pending"
    return "accepted"  # Poster, Spotlight, Oral, Accept (...), Highlight


def _numbers(value: object) -> list[float]:
    out = []
    for part in str(value or "").split(";"):
        m = re.match(r"\s*(-?\d+(?:\.\d+)?)", part)
        if m:
            out.append(float(m.group(1)))
    return out


def parse(items: Sequence[Mapping[str, Any]]) -> list[Paper]:
    papers = []
    for it in items:
        if it.get("track") not in (None, "", "main"):
            continue
        extra = {k: statistics.fmean(v) for k in ("soundness", "presentation", "contribution",
                                                  "confidence") if (v := _numbers(it.get(k)))}
        papers.append(Paper(
            id=str(it.get("id", "")), title=str(it.get("title", "")).strip(),
            status=str(it.get("status", "")), outcome=outcome(str(it.get("status", ""))),
            ratings=_numbers(it.get("rating")), keywords=str(it.get("keywords", "")),
            abstract=str(it.get("abstract", "")),
            url=str(it.get("openreview") or it.get("site") or ""), extra=extra))
    return papers


def _validate(data: bytes) -> None:
    if not data.lstrip().startswith(b"["):
        raise ValueError("not a paperlists JSON array (Git LFS pointer or error page)")


def load(conf: str, year: int, *, get: Fetch | None = None,
         offline: bool = False) -> tuple[list[Paper], dict[str, Any]]:
    cached = fetch(f"paperlists-{conf}{year}.json", [u.format(c=conf, y=year) for u in _URLS],
                   max_age_days=30, validate=_validate, offline=offline, get=get or http_get)
    items = json.loads(cached.path.read_text(encoding="utf-8"))
    return parse(items), {"name": "papercopilot/paperlists", "repo": PAPERLISTS_REPO,
                          "conference": conf, "year": year, **cached.provenance()}


def usable(papers: Sequence[Paper]) -> bool:
    decided = [p for p in papers if p.ratings and p.outcome in ("accepted", "rejected")]
    return len(decided) >= MIN_DECIDED and any(p.outcome == "accepted" for p in decided)


def latest(conf: str, years: Sequence[int], **kw: Any
           ) -> tuple[list[Paper], dict[str, Any], list[str]]:
    """The first year in ``years`` with enough rated, decided papers."""
    notes = []
    for y in years:
        try:
            papers, source = load(conf, y, **kw)
        except (DataUnavailable, ValueError) as exc:
            notes.append(f"{conf}{y}: {exc}"[:300])
            continue
        if usable(papers):
            return papers, source, notes
        notes.append(f"{conf}{y}: fewer than {MIN_DECIDED} rated papers with a decision")
    raise DataUnavailable("; ".join(notes) or "no year given")


# --- statistics ------------------------------------------------------------------------------


def _band(x: float) -> float:
    return math.floor(x / BAND + 1e-9) * BAND


def summarize(papers: Sequence[Paper]) -> dict[str, Any]:
    rated = [p for p in papers if p.ratings]
    decided = [p for p in rated if p.outcome in ("accepted", "rejected")]
    acc = [p for p in decided if p.outcome == "accepted"]
    rej = [p for p in decided if p.outcome == "rejected"]
    bands: dict[float, list[int]] = {}
    for p in decided:
        b = bands.setdefault(_band(p.mean or 0.0), [0, 0])
        b[0] += 1
        b[1] += p.outcome == "accepted"

    def quantiles(ps: Sequence[Paper]) -> dict[str, float] | None:
        xs = sorted(p.mean for p in ps if p.mean is not None)
        if len(xs) < 5:
            return None
        q = statistics.quantiles(xs, n=10, method="inclusive")
        return {"p10": q[0], "p25": statistics.quantiles(xs, n=4, method="inclusive")[0],
                "median": statistics.median(xs),
                "p75": statistics.quantiles(xs, n=4, method="inclusive")[2], "p90": q[8]}

    table: list[dict[str, Any]] = [{"band": f"[{b:g}, {b + BAND:g})", "low": b, "decided": n, "accepted": a,
              "rate": a / n} for b, (n, a) in sorted(bands.items())]
    threshold = next((r["low"] for r in table if r["decided"] >= 10 and r["rate"] >= 0.5),
                     None)
    warnings = []
    if len(rej) < 0.2 * len(decided):
        warnings.append(f"only {len(rej)} rejected papers are public out of {len(decided)} "
                        "decided ones (rejections are opt-in at this venue): acceptance rates "
                        "per band are biased upwards")
    return {
        "papers": len(papers), "rated": len(rated),
        "outcomes": dict(Counter(p.outcome for p in papers)),
        "scale": sorted({r for p in rated for r in p.ratings}),
        "acceptance_rate": len(acc) / len(decided) if decided else None,
        "accepted_mean_rating": quantiles(acc), "rejected_mean_rating": quantiles(rej),
        "bands": table, "threshold_band": threshold, "warnings": warnings,
    }


def p_accept(summary: Mapping[str, Any], score: float) -> dict[str, Any] | None:
    low = _band(score)
    return next((r for r in summary["bands"] if r["low"] == low), None)


# --- similarity ------------------------------------------------------------------------------


def _tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z][a-z0-9\-]{2,}", text.lower()) if w not in _STOP]


def similar(papers: Sequence[Paper], query: str, k: int = 10) -> list[tuple[Paper, float]]:
    docs = [_tokens(f"{p.title} {p.title} {p.keywords.replace(';', ' ')} "
                    f"{p.keywords.replace(';', ' ')} {p.abstract}") for p in papers]
    df = Counter(t for d in docs for t in set(d))
    n = len(docs)

    def vec(tokens: Sequence[str]) -> dict[str, float]:
        tf = Counter(tokens)
        v = {t: (1 + math.log(c)) * math.log((n + 1) / (df.get(t, 0) + 1)) for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    q = vec(_tokens(query))
    scored = []
    for p, d in zip(papers, docs, strict=True):
        if not p.ratings or not d:
            continue
        v = vec(d)
        scored.append((p, sum(w * v.get(t, 0.0) for t, w in q.items())))
    return sorted(scored, key=lambda ps: -ps[1])[:k]


def paper_query(paper_dir: Path, main: str = "main.tex") -> str:
    """Title and abstract of the paper, from its LaTeX source."""
    from .paper_check import _braced, read_sources

    tex = read_sources(paper_dir) if paper_dir.is_dir() else ""
    title = ""
    if (m := re.search(r"\\title\s*(?:\[[^\]]*\])?\s*(?=\{)", tex)) and \
            (g := _braced(tex, m.end())):
        title = g[0]
    abstract = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", tex, re.DOTALL)
    text = f"{title} {abstract.group(1) if abstract else ''}"
    return re.sub(r"\\[a-zA-Z]+\*?|[{}$~]", " ", text).strip()


# --- OpenReview review texts (needs an account) ---------------------------------------------

Post = Callable[[str, Mapping[str, Any]], Awaitable[tuple[int, Any]]]
Get = Callable[[str, Mapping[str, Any], Mapping[str, str]], Awaitable[tuple[int, Any]]]


async def _post(url: str, body: Mapping[str, Any]) -> tuple[int, Any]:
    from tar_lab.integrations.undermind.http import make_http_client

    async with make_http_client(url, timeout=httpx2.Timeout(30)) as c:
        resp = await c.post(url, json=dict(body))
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


async def _get(url: str, params: Mapping[str, Any], headers: Mapping[str, str]
               ) -> tuple[int, Any]:
    from tar_lab.integrations.undermind.http import make_http_client

    async with make_http_client(url, timeout=httpx2.Timeout(30)) as c:
        resp = await c.get(url, params=dict(params), headers=dict(headers))
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, None


def _value(content: Mapping[str, Any], key: str) -> str:
    v = content.get(key)
    v = v.get("value") if isinstance(v, dict) else v
    return "" if v is None else str(v)


def _kind(note: Mapping[str, Any]) -> str:
    invs = note.get("invitations") or [note.get("invitation", "")]
    return next((i.rsplit("/-/", 1)[-1] for i in invs if "/-/" in str(i)), "")


async def reviews(forums: Sequence[str], username: str, password: str, *,
                  post: Post = _post, get: Get = _get) -> dict[str, Any]:
    """Official reviews, meta-review and decision per forum id; errors are returned."""
    status, data = await post(f"{OPENREVIEW_API}/login", {"id": username, "password": password})
    if status != 200 or not isinstance(data, dict) or not data.get("token"):
        return {"error": f"OpenReview login failed (HTTP {status})"}
    headers = {"Authorization": f"Bearer {data['token']}"}
    out: dict[str, Any] = {}
    for fid in forums:
        status, data = await get(f"{OPENREVIEW_API}/notes", {"forum": fid}, headers)
        if status != 200 or not isinstance(data, dict):
            name = (data or {}).get("name", "") if isinstance(data, dict) else ""
            out[fid] = {"error": f"HTTP {status} {name}".strip()}
            continue
        entry: dict[str, Any] = {"reviews": []}
        for note in data.get("notes", []):
            kind, c = _kind(note), note.get("content") or {}
            if kind == "Official_Review":
                entry["reviews"].append({k: _value(c, k)[:TEXT_LIMIT] for k in (
                    "rating", "confidence", "summary", "strengths", "weaknesses")
                    if _value(c, k)})
            elif kind == "Meta_Review":
                entry["meta_review"] = (_value(c, "metareview") or
                                        _value(c, "summary"))[:TEXT_LIMIT]
            elif kind == "Decision":
                entry["decision"] = _value(c, "decision")
        out[fid] = entry
        await asyncio.sleep(0.5)
    return out


# --- report ----------------------------------------------------------------------------------


@dataclass
class Calibration:
    venue: str
    year: int
    source: dict[str, Any]
    summary: dict[str, Any]
    similar: list[dict[str, Any]]
    score: dict[str, Any] | None = None
    reviews: dict[str, Any] | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def render(self) -> str:
        s = self.summary
        rate = s["acceptance_rate"]
        lines = [f"# Review calibration: {self.venue} {self.year}", "",
                 (f"Source: {self.source['name']} ({self.source['url']}, SHA-256 "
                 f"{self.source['sha256'][:16]}…, fetched {self.source['fetched_at']}), "
                 "compiled from OpenReview. A reference for the reviewer, not a verdict."), "",
                 (f"- {s['papers']} main-track submissions, {s['rated']} with ratings; "
                 f"outcomes: {', '.join(f'{k} {v}' for k, v in sorted(s['outcomes'].items()))}"),
                 f"- rating scale used: {', '.join(f'{x:g}' for x in s['scale'])}",
                 (f"- acceptance rate among decided papers: "
                 f"{'n/a' if rate is None else f'{rate:.1%}'}")]
        for label, key in (("accepted", "accepted_mean_rating"),
                           ("rejected", "rejected_mean_rating")):
            q = s[key]
            if q:
                lines.append(f"- mean rating of {label} papers: median {q['median']:.2f} "
                             f"(middle half {q['p25']:.2f}–{q['p75']:.2f})")
        if s["threshold_band"] is not None:
            lines.append(f"- most papers are accepted from mean rating {s['threshold_band']:g} "
                         "upwards")
        lines += [f"- warning: {w}" for w in s["warnings"]]
        if self.score:
            sc = self.score
            lines.append(f"- a mean rating of {sc['score']:g} falls in band {sc['band']}: "
                         f"{sc['accepted']} of {sc['decided']} accepted ({sc['rate']:.0%})")
        lines += ["", "## Acceptance by mean rating", "", ("| mean rating | decided | accepted |"
                  " rate |"), "|---|---|---|---|"]
        lines += [f"| {r['band']} | {r['decided']} | {r['accepted']} | {r['rate']:.0%} |"
                  for r in s["bands"]]
        lines += ["", "## Most similar submissions", "",
                  "| similarity | title | ratings | mean | decision |", "|---|---|---|---|---|"]
        for p in self.similar:
            lines.append(f"| {p['similarity']:.2f} | [{p['title']}]({p['url']}) | "
                         f"{', '.join(f'{r:g}' for r in p['ratings'])} | {p['mean']:.2f} | "
                         f"{p['status']} |")
        if self.reviews:
            lines += ["", "## Review texts (OpenReview)", ""]
            if "error" in self.reviews:
                lines.append(f"Not available: {self.reviews['error']}")
            for fid, entry in self.reviews.items():
                if not isinstance(entry, dict) or fid == "error":
                    continue
                title = next((p["title"] for p in self.similar if p["id"] == fid), fid)
                lines.append(f"### {title}")
                if "error" in entry:
                    lines.append(f"Not available: {entry['error']}")
                    continue
                if entry.get("decision"):
                    lines.append(f"Decision: {entry['decision']}")
                for i, r in enumerate(entry.get("reviews", []), 1):
                    lines.append(f"- Review {i} (rating {r.get('rating', '?')}): "
                                 f"weaknesses: {r.get('weaknesses', '')[:600]}")
                if entry.get("meta_review"):
                    lines.append(f"- Meta-review: {entry['meta_review'][:800]}")
        lines += [f"- note: {n}" for n in self.notes]
        return "\n".join(lines) + "\n"


def calibrate(conf: str, years: Sequence[int], query: str, *, k: int = 10,
              score: float | None = None, credentials: tuple[str, str] | None = None,
              review_texts: int = 5, get: Fetch | None = None,
              offline: bool = False) -> Calibration:
    kw: dict[str, Any] = {"offline": offline}
    if get:
        kw["get"] = get
    papers, source, notes = latest(conf, years, **kw)
    summary = summarize(papers)
    near: list[dict[str, Any]] = [{"id": p.id, "title": p.title, "url": p.url, "status": p.status,
             "outcome": p.outcome, "ratings": p.ratings, "mean": p.mean, "similarity": sim,
             **{f"mean_{k2}": v for k2, v in p.extra.items()}}
            for p, sim in (similar(papers, query, k) if query.strip() else [])]
    if not query.strip():
        notes.append("no paper text given: similar submissions not computed")
    cal = Calibration(conf, source["year"], source, summary, near, notes=notes)
    if score is not None:
        band = p_accept(summary, score)
        cal.score = {"score": score, **band} if band else None
    if credentials and near:
        cal.reviews = asyncio.run(reviews([p["id"] for p in near[:review_texts]],
                                          *credentials))
    elif near:
        cal.notes.append("review texts need an OpenReview account (OPENREVIEW_USERNAME and "
                         "OPENREVIEW_PASSWORD); OpenReview serves guests a challenge page")
    return cal
