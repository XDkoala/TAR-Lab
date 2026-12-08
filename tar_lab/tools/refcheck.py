"""Check cited bibliography entries against scholarly databases (``tarlab refs check``).

Each cited entry is looked up by its DOI (Crossref, which carries the Retraction Watch
data), its arXiv id (arXiv) and its title (DBLP, OpenAlex, Semantic Scholar). An entry is

- ``verified``: a record with the same title (fuzzy) and first author exists; differences
  in year or a retraction notice are reported;
- ``retracted``: the record carries a retraction;
- ``mismatch``: the DOI or arXiv id points to a different paper (also when the title itself
  is a real paper's: a right title with a wrong identifier sends readers to the wrong
  paper), or only a similar title with other authors exists;
- ``not_found``: no database knows it;
- ``unverifiable``: a web page, software or report with a URL that no database indexes
  (open it yourself);
- ``error``: every source failed (network, rate limit), nothing can be said.

Positive results are cached for 30 days in ``~/.cache/tar-lab/refcheck.json`` (public
metadata only), so rebuilding a paper does not query again.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import os
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ..integrations.literature.ratelimit import RateLimiter
from ..integrations.literature.sources import (
    _ATOM,
    ARXIV,
    OPENALEX,
    Getter,
    Literature,
    LiteratureConfig,
    SourceError,
    _arxiv_from,
    _from_arxiv,
    _http_get,
    _strip_doi,
)

CROSSREF = "https://api.crossref.org/works"
DBLP = "https://dblp.org/search/publ/api"
TITLE_MATCH = 0.9
TITLE_SIMILAR = 0.75
CACHE_DAYS = 30
WEB_TYPES = frozenset({"misc", "online", "software", "techreport", "manual", "electronic",
                       "unpublished", "dataset"})
VERIFIED, RETRACTED, MISMATCH, NOT_FOUND, UNVERIFIABLE, ERROR = (
    "verified", "retracted", "mismatch", "not_found", "unverifiable", "error")


@dataclass
class BibEntry:
    key: str
    type: str
    fields: dict[str, str]

    def get(self, name: str) -> str:
        return self.fields.get(name, "")


@dataclass
class Record:
    title: str
    source: str
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    venue: str | None = None
    doi: str | None = None
    url: str | None = None
    retracted: bool = False


@dataclass
class Verdict:
    key: str
    status: str
    detail: str
    record: Record | None = None
    notes: list[str] = field(default_factory=list)


# --- BibTeX ---------------------------------------------------------------------------


def _value(rest: str, i: int) -> tuple[str, int]:
    """One field value starting at ``rest[i]``: ``{...}``, ``"..."``, a number or a macro,
    possibly joined with ``#``."""
    parts = []
    while True:
        while i < len(rest) and rest[i].isspace():
            i += 1
        if i < len(rest) and rest[i] == "{":
            depth, j = 0, i
            for j in range(i, len(rest)):
                depth += {"{": 1, "}": -1}.get(rest[j], 0)
                if depth == 0:
                    break
            parts.append(rest[i + 1:j])
            i = j + 1
        elif i < len(rest) and rest[i] == '"':
            depth, j = 0, i + 1
            while j < len(rest) and not (rest[j] == '"' and depth == 0):
                depth += {"{": 1, "}": -1}.get(rest[j], 0)
                j += 1
            parts.append(rest[i + 1:j])
            i = j + 1
        else:
            m = re.match(r"[^,#}\s]+", rest[i:])
            parts.append(m.group(0) if m else "")
            i += len(m.group(0)) if m else 0
        while i < len(rest) and rest[i].isspace():
            i += 1
        if i < len(rest) and rest[i] == "#":
            i += 1
            continue
        return "".join(parts), i


def parse_entries(text: str) -> list[BibEntry]:
    from .paper_check import _braced

    entries = []
    for m in re.finditer(r"@(\w+)\s*([{(])", text):
        kind = m.group(1).lower()
        if kind in ("string", "comment", "preamble"):
            continue
        group = _braced(text, m.end() - 1)
        if group is None:
            continue
        key, _, rest = group[0].partition(",")
        fields: dict[str, str] = {}
        i = 0
        while (fm := re.compile(r"\s*([\w-]+)\s*=").match(rest, i)) is not None:
            value, i = _value(rest, fm.end())
            fields[fm.group(1).lower()] = " ".join(value.split())
            while i < len(rest) and rest[i] in ", \t\r\n":
                i += 1
        entries.append(BibEntry(key.strip(), kind, fields))
    return entries


_ACCENTS = re.compile(r"\\[`'^\"~=.uvHtcdbkr]\s*\{?\s*(\\?[a-zA-Z])\s*\}?")


def plain(tex: str) -> str:
    """LaTeX field text as plain Unicode-free ASCII-ish words."""
    text = _ACCENTS.sub(lambda m: m.group(1).lstrip("\\"), tex)
    text = re.sub(r"\\(?:emph|textit|textbf|textsc|mathrm|mathcal|text)\s*", "", text)
    text = re.sub(r"\\[a-zA-Z]+", " ", text).replace("\\&", "&").replace("~", " ")
    text = unicodedata.normalize("NFKD", text.replace("{", "").replace("}", ""))
    return " ".join("".join(c for c in text if not unicodedata.combining(c)).split())


def norm_title(title: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", plain(title).lower()))


def similarity(a: str, b: str) -> float:
    x, y = norm_title(a), norm_title(b)
    return difflib.SequenceMatcher(None, x, y).ratio() if x and y else 0.0


def surname(name: str) -> str:
    name = plain(name).strip()
    last = name.split(",", 1)[0] if "," in name else (name.split() or [""])[-1]
    return re.sub(r"[^a-z]", "", last.lower())


def bib_authors(entry: BibEntry) -> list[str]:
    raw = entry.get("author") or entry.get("editor")
    names = [n for n in re.split(r"\s+and\s+", raw) if n.strip()]
    return [s for s in (surname(n) for n in names) if s and s != "others"]


def entry_year(entry: BibEntry) -> int | None:
    m = re.search(r"\d{4}", entry.get("year") or entry.get("date"))
    return int(m.group(0)) if m else None


def entry_doi(entry: BibEntry) -> str | None:
    for text in (entry.get("doi"), entry.get("url")):
        m = re.search(r"(10\.\d{4,9}/[^\s{}]+)", text)
        if m and not m.group(1).lower().startswith("10.48550/arxiv."):
            return m.group(1).rstrip(".")
    return None


def entry_arxiv(entry: BibEntry) -> str | None:
    for name in ("eprint", "arxiv", "journal", "url", "doi", "note", "howpublished"):
        text = entry.get(name)
        if (name == "eprint" or "arxiv" in text.lower()) and (found := _arxiv_from(text)):
            return found
    return None


# --- judging --------------------------------------------------------------------------


def judge(entry: BibEntry, records: Sequence[Record], doi: str | None = None,
          arxiv: str | None = None) -> Verdict:
    title = entry.get("title")
    authors = bib_authors(entry)
    if not title:
        return Verdict(entry.key, NOT_FOUND, "the entry has no title to check")
    scored = sorted(((similarity(title, r.title), r) for r in records),
                    key=lambda p: -p[0])
    direct = [r for r in records if (doi and r.doi and r.doi.lower() == doi.lower())
              or (arxiv and r.source == "arxiv")]
    matches = [rec for sim, rec in scored if sim >= TITLE_MATCH
               and (not authors or not rec.authors
                    or authors[0] in [surname(a) for a in rec.authors])]
    if matches:
        rec = next((r for r in matches if r.retracted), None) or \
            next((r for r in matches if r.source != "arxiv"), matches[0])
        notes = []
        year = entry_year(entry)
        if year and rec.year and abs(year - rec.year) > 1:
            notes.append(f"year {year} in the bib, {rec.year} in {rec.source}")
        if rec.retracted:
            return Verdict(entry.key, RETRACTED, f"{rec.source} records a retraction of "
                           f"this paper ({rec.doi or rec.url or rec.title})", rec, notes)
        # The title is a real paper's; the entry's own identifier must lead to it too. A
        # record under the identifier counts as the same paper when its title matches, or
        # is close and has the first author (a preprint renamed on publication).
        for label, under in ((f"DOI {doi}", [r for r in direct if doi and r.doi
                                             and r.doi.lower() == doi.lower()]),
                             (f"arXiv {arxiv}", [r for r in direct if r.source == "arxiv"])):
            if under and not any(
                    (sim := similarity(title, r.title)) >= TITLE_MATCH
                    or (sim >= TITLE_SIMILAR and authors
                        and authors[0] in [surname(a) for a in r.authors]) for r in under):
                other = under[0]
                return Verdict(entry.key, MISMATCH, f"this paper exists ({rec.source}), but "
                               f"the entry's {label} is \"{other.title}\" "
                               f"({', '.join(other.authors[:3])}, {other.year}); correct the "
                               "identifier", other, notes)
        return Verdict(entry.key, VERIFIED, f"{rec.source}: {rec.title} ({rec.year})",
                       rec, notes)
    for rec in direct:
        return Verdict(entry.key, MISMATCH, f"{'DOI ' + doi if doi else 'arXiv ' + str(arxiv)}"
                       f" is \"{rec.title}\" ({', '.join(rec.authors[:3])}, {rec.year}), not "
                       "this entry's title", rec)
    if scored and scored[0][0] >= TITLE_MATCH:
        rec = scored[0][1]
        return Verdict(entry.key, MISMATCH, f"\"{rec.title}\" exists ({rec.source}) but its "
                       f"authors are {', '.join(rec.authors[:4])}, not {authors[0]}", rec)
    if scored and scored[0][0] >= TITLE_SIMILAR:
        rec = scored[0][1]
        return Verdict(entry.key, MISMATCH, f"no exact title match; closest is \"{rec.title}\""
                       f" ({', '.join(rec.authors[:3])}, {rec.year}, {rec.source})", rec)
    if entry.type in WEB_TYPES and entry.get("url") and not (doi or arxiv):
        return Verdict(entry.key, UNVERIFIABLE, f"not indexed; open {entry.get('url')} and "
                       "confirm it says what the paper cites it for")
    return Verdict(entry.key, NOT_FOUND, "no database knows this title; add its DOI or "
                   "arXiv id if it exists, otherwise remove the citation")


# --- lookups --------------------------------------------------------------------------


def _crossref(m: Mapping[str, Any]) -> Record:
    issued = ((m.get("issued") or {}).get("date-parts") or [[None]])[0][0]
    retracted = any(u.get("type") == "retraction" for u in m.get("updated-by") or []) or \
        str((m.get("title") or [""])[0]).upper().startswith("RETRACTED")
    title = re.sub(r"^RETRACTED(?: ARTICLE)?\s*:\s*", "", " ".join(m.get("title") or []),
                   flags=re.IGNORECASE)
    return Record(title=title, source="crossref",
                  authors=[a.get("family") or a.get("name", "") for a in m.get("author") or []],
                  year=issued, venue=" ".join(m.get("container-title") or []) or None,
                  doi=m.get("DOI"), url=m.get("URL"), retracted=retracted)


def _openalex(w: Mapping[str, Any]) -> Record:
    loc = w.get("primary_location") or {}
    return Record(title=w.get("display_name") or "", source="openalex",
                  authors=[a["author"]["display_name"] for a in w.get("authorships") or []
                           if a.get("author")],
                  year=w.get("publication_year"),
                  venue=(loc.get("source") or {}).get("display_name"),
                  doi=_strip_doi(w.get("doi")), url=loc.get("landing_page_url"),
                  retracted=bool(w.get("is_retracted")))


def _dblp(hit: Mapping[str, Any]) -> Record:
    info = hit.get("info") or {}
    people = (info.get("authors") or {}).get("author") or []
    people = [people] if isinstance(people, dict) else people
    year = str(info.get("year", ""))
    return Record(title=str(info.get("title", "")).rstrip("."), source="dblp",
                  authors=[re.sub(r"\s+\d{4}$", "", p.get("text", "")) for p in people],
                  year=int(year) if year.isdigit() else None, venue=info.get("venue"),
                  doi=info.get("doi"), url=info.get("ee"))


class RefChecker:
    def __init__(self, get: Getter = _http_get, *, config: LiteratureConfig | None = None,
                 cache: Path | None = None, limiters: Mapping[str, RateLimiter] | None = None,
                 backoff_seconds: float = 2.0) -> None:
        if limiters is None and get is _http_get:
            limiters = {"dblp": RateLimiter("dblp", 1.0),
                        "crossref": RateLimiter("crossref", 0.2)}
        self.lit = Literature(get, retries=1, backoff_seconds=backoff_seconds, config=config,
                              limiters=limiters)
        if limiters is not None:
            self.lit.limiters.update(limiters)
        self.cache_path = cache if cache is not None else Path(
            os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "tar-lab" / \
            "refcheck.json"
        self.errors: dict[str, str] = {}
        self.attempts = 0
        self.failures: dict[str, int] = {}  # per source over the whole run

    def _headers(self) -> dict[str, str]:
        mailto = self.lit.openalex_mailto
        return {"User-Agent": "TAR-Lab reference check"
                + (f" (mailto:{mailto})" if mailto else "")}

    async def _try(self, name: str, coro: Any) -> list[Record]:
        """Run one lookup; a source that failed twice in this run is not asked again."""
        if self.failures.get(name, 0) >= 2:
            coro.close()
            self.errors[name] = "skipped after repeated failures"
            return []
        self.attempts += 1
        try:
            out: list[Record] = await coro
            return out
        except (SourceError, ET.ParseError, ValueError, KeyError, TypeError) as exc:
            self.failures[name] = self.failures.get(name, 0) + 1
            self.errors[name] = str(exc)[:200]
            return []

    async def _by_doi(self, doi: str) -> list[Record]:
        try:
            data = await self.lit._json(f"{CROSSREF}/{doi}", {}, self._headers(), "crossref")
        except SourceError as exc:
            if str(exc).startswith("HTTP 404"):
                return []
            raise
        return [_crossref(data["message"])]

    async def _by_arxiv(self, arxiv: str) -> list[Record]:
        resp = await self.lit._fetch(ARXIV, {"id_list": arxiv, "max_results": 1},
                                     source="arxiv")
        out = []
        for e in ET.fromstring(resp.text).findall("a:entry", _ATOM):
            p = _from_arxiv(e)
            if p.title and p.title.lower() != "error":
                out.append(Record(title=p.title, source="arxiv", authors=p.authors,
                                  year=p.year, venue="arXiv", doi=p.doi, url=p.url))
        return out

    async def _openalex_arxiv(self, arxiv: str) -> list[Record]:
        """arXiv papers through their DataCite DOI in OpenAlex: faster and less rate-limited
        than the arXiv API, which is asked only when OpenAlex has nothing."""
        try:
            data = await self.lit._json(f"{OPENALEX}/works/doi:10.48550/arXiv.{arxiv}",
                                        self.lit._oa_params(
                                            select="display_name,publication_year,"
                                                   "authorships,primary_location,doi,"
                                                   "is_retracted"))
        except SourceError as exc:
            if str(exc).startswith("HTTP 404"):
                return []
            raise
        return [_openalex(data)]

    async def _openalex_title(self, title: str) -> list[Record]:
        params = self.lit._oa_params(
            filter=f"title.search:{norm_title(title)}", **{"per-page": 5},
            select="display_name,publication_year,authorships,primary_location,doi,"
                   "is_retracted")
        data = await self.lit._json(f"{OPENALEX}/works", params)
        return [_openalex(w) for w in data.get("results") or []]

    async def _dblp_title(self, title: str) -> list[Record]:
        data = await self.lit._json(DBLP, {"q": norm_title(title), "format": "json", "h": 5},
                                    self._headers(), "dblp")
        return [_dblp(h) for h in ((data.get("result") or {}).get("hits") or {}).get("hit")
                or []]

    async def _s2_title(self, title: str) -> list[Record]:
        return [Record(title=p.title, source="semantic_scholar", authors=p.authors,
                       year=p.year, venue=p.venue, doi=p.doi, url=p.url)
                for p in await self.lit.s2_search(norm_title(title), 5, None, None)]

    async def check_entry(self, entry: BibEntry) -> Verdict:
        self.errors, self.attempts = {}, 0
        doi, arxiv = entry_doi(entry), entry_arxiv(entry)
        records: list[Record] = []
        if doi:
            records += await self._try("crossref", self._by_doi(doi))
        if arxiv:
            found = [replace(r, source="arxiv") for r in
                     await self._try("openalex", self._openalex_arxiv(arxiv))]
            # OpenAlex may file the id under the published version, whose title can differ.
            if not any(similarity(entry.get("title"), r.title) >= TITLE_MATCH for r in found):
                found += await self._try("arxiv", self._by_arxiv(arxiv))
            records += found
        verdict = judge(entry, records, doi, arxiv)
        title = entry.get("title")
        # Retractions are recorded on the published version (Crossref, OpenAlex), so an
        # arXiv match is looked up in OpenAlex too.
        for name, lookup in (("openalex", self._openalex_title),
                             ("semantic_scholar", self._s2_title), ("dblp", self._dblp_title)):
            settled = verdict.status == RETRACTED or (
                verdict.status == VERIFIED and verdict.record is not None
                and (verdict.record.source == "crossref" or name != "openalex"))
            if settled or not title:
                break
            records += await self._try(name, lookup(title))
            verdict = judge(entry, records, doi, arxiv)
        if not records and self.attempts and len(self.errors) == self.attempts:
            return Verdict(entry.key, ERROR, "every source failed: " + "; ".join(
                f"{k}: {v}" for k, v in self.errors.items()))
        if verdict.status == NOT_FOUND and "openalex" in self.errors:
            return Verdict(entry.key, ERROR, "not found, but OpenAlex (the broadest index) "
                           f"failed: {self.errors['openalex']}")
        if verdict.status in (NOT_FOUND, UNVERIFIABLE, MISMATCH) and self.errors:
            verdict.notes.append("sources that failed: " + ", ".join(self.errors))
        return verdict

    def _cache_key(self, entry: BibEntry) -> str:
        parts = [entry.type] + [entry.get(n) for n in ("title", "author", "year", "doi",
                                                       "eprint", "url")]
        return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()

    def _load_cache(self) -> dict[str, Any]:
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    async def check(self, entries: Sequence[BibEntry]) -> list[Verdict]:
        cache = self._load_cache()
        now = time.time()
        out = []
        for entry in entries:
            key = self._cache_key(entry)
            hit = cache.get(key)
            if hit and now - hit.get("at", 0) < CACHE_DAYS * 86400:
                v = hit["verdict"]
                rec = Record(**v["record"]) if v.get("record") else None
                out.append(Verdict(entry.key, v["status"], v["detail"], rec, v["notes"]))
                continue
            verdict = await self.check_entry(entry)
            out.append(verdict)
            if verdict.status in (VERIFIED, RETRACTED, MISMATCH):
                cache[key] = {"at": now, "verdict": asdict(verdict)}
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(cache), encoding="utf-8")
        return out


def cited_entries(paper_dir: Path, tex: str) -> list[BibEntry]:
    from .paper_check import bib_files, cite_keys

    keys = set(cite_keys(tex))
    entries: dict[str, BibEntry] = {}
    for f in bib_files(paper_dir, tex):
        for e in parse_entries(f.read_text(encoding="utf-8", errors="replace")):
            entries.setdefault(e.key, e)
    return [e for k, e in entries.items() if k in keys]


def verify(paper_dir: Path, tex: str, checker: RefChecker | None = None) -> list[Verdict]:
    return asyncio.run((checker or RefChecker()).check(cited_entries(paper_dir, tex)))
