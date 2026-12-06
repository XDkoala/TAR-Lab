"""Venue facts from public data, not from model memory (``tarlab venue``).

Two sources, merged:

- ``ccfddl/ccf-deadlines`` (MIT; https://github.com/ccfddl/ccf-deadlines), the community
  list of conference deadlines with CCF, CORE and THCPL ranks, read from the aggregated
  ``allconf.yml`` its site publishes and cached for a day;
- ``tar_lab/templates/venues/index.toml``, our summary of the official templates we vendor (page
  limit, anonymity, template folder) and the CCF 7th edition (2026) rank as recorded in each
  ``SOURCE.md``. It also covers journals, which ccfddl does not.

Where the two disagree on the CCF rank, the local entry (checked against the CCF list)
wins and the disagreement is reported. Deadlines are converted to UTC; "AoE" is UTC-12.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from functools import cache
from pathlib import Path
from typing import Any, TypeVar

from .datacache import Cached, DataUnavailable, Fetch, fetch, http_get

INDEX = Path(__file__).resolve().parents[1] / "templates" / "venues" / "index.toml"
TEMPLATES = INDEX.parent
CCFDDL_URLS = ("https://ccfddl.com/conference/allconf.yml",
               "https://ccfddl.github.io/conference/allconf.yml")
CCFDDL_REPO = "https://github.com/ccfddl/ccf-deadlines"
SUBS = {"AI": "人工智能", "CG": "图形学与多媒体", "CT": "计算理论", "DB": "数据库/数据挖掘",
        "DS": "体系结构/并行与分布计算/存储", "HI": "人机交互与普适计算", "MX": "交叉/综合/新兴",
        "NW": "计算机网络", "SC": "网络与信息安全", "SE": "软件工程/系统软件/程序设计语言"}
ALIASES = {"neurips": ("NIPS",), "acm-mm": ("ACM Multimedia", "ACMMM")}
_WORKSHOP = re.compile(r"workshop|研讨会|ws\b", re.IGNORECASE)
T = TypeVar("T")
_AT_LEAST = {"A": {"A"}, "B": {"A", "B"}, "C": {"A", "B", "C"}}
_CCF_LEVEL = re.compile(r"CCF[\s-]*([ABC])\b|CCF\s*([ABC])\s*类", re.IGNORECASE)


@dataclass
class Round:
    year: int
    deadline: str | None  # ISO, UTC; None = TBD
    abstract_deadline: str | None = None
    timezone: str = ""
    comment: str = ""
    date: str = ""
    place: str = ""
    link: str = ""


@dataclass
class Venue:
    name: str
    kind: str = "conference"
    description: str = ""
    sub: str = ""
    ccf: str = "unknown"  # A, B, C, none, n/a, unknown
    core: str = ""
    thcpl: str = ""
    dblp: str = ""
    template: str = ""
    pages: int | None = None
    pages_include_refs: bool | None = None
    note: str = ""
    double_blind: bool | None = None
    paperlists: str = ""
    aliases: tuple[str, ...] = ()
    rounds: list[Round] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def next_rounds(self, now: datetime) -> list[Round]:
        """Rounds whose paper deadline is still ahead, or TBD in a year not yet past."""
        out = []
        for r in self.rounds:
            if r.deadline is None:
                if r.year >= now.year:
                    out.append(r)
            elif datetime.fromisoformat(r.deadline) > now:
                out.append(r)
        return out


@dataclass
class Catalog:
    venues: list[Venue]
    sources: list[dict[str, Any]]
    warnings: list[str]

    def find(self, text: str) -> Venue | None:
        return resolve(text, self)[0]


# --- parsing -------------------------------------------------------------------------------


def _tz(name: str) -> timezone:
    name = (name or "UTC").strip()
    if name.upper() in ("AOE", "ANYWHERE ON EARTH"):
        return timezone(timedelta(hours=-12))
    m = re.fullmatch(r"(?:UTC|GMT)\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", name, re.IGNORECASE)
    if m:
        delta = timedelta(hours=int(m.group(2)), minutes=int(m.group(3) or 0))
        return timezone(delta if m.group(1) == "+" else -delta)
    return UTC  # "UTC" or unknown: ccfddl uses UTC±N and AoE only


def parse_deadline(value: object, tz: str) -> str | None:
    """``'2026-09-25 23:59:59'`` in ``tz`` as an ISO UTC string; ``None`` for TBD."""
    text = str(value or "").strip()
    try:
        local = datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return local.replace(tzinfo=_tz(tz)).astimezone(UTC).isoformat()


def _rank(value: object) -> str:
    text = str(value or "").strip().upper()
    return {"N": "none", "": "unknown"}.get(text, text)


def _from_ccfddl(item: dict[str, Any]) -> Venue:
    rank = item.get("rank") or {}
    v = Venue(name=str(item["title"]), description=str(item.get("description", "")),
              sub=str(item.get("sub", "")), ccf=_rank(rank.get("ccf")),
              core=str(rank.get("core", "")), thcpl=str(rank.get("thcpl", "")),
              dblp=str(item.get("dblp", "")))
    for conf in item.get("confs") or []:
        tz = str(conf.get("timezone", "UTC"))
        for t in conf.get("timeline") or [{}]:
            v.rounds.append(Round(
                year=int(conf.get("year", 0)), deadline=parse_deadline(t.get("deadline"), tz),
                abstract_deadline=parse_deadline(t.get("abstract_deadline"), tz),
                timezone=tz, comment=str(t.get("comment", "")),
                date=str(conf.get("date", "")), place=str(conf.get("place", "")),
                link=str(conf.get("link", ""))))
    return v


@cache
def local_index(path: Path = INDEX) -> tuple[dict[str, Any], ...]:
    return tuple(tomllib.loads(path.read_text(encoding="utf-8")).get("venue", []))


def local_venue(name: str) -> dict[str, Any] | None:
    """The index entry for ``name`` (key, name or alias), without network."""
    return _best_match(name, [(e, _names_local(e)) for e in local_index()])


def _names_local(e: dict[str, Any]) -> list[str]:
    return [e["name"], e["key"], e.get("ccfddl", ""), *e.get("aliases", []),
            *ALIASES.get(e["key"], ())]


def _best_match(text: str, candidates: list[tuple[T, list[str]]]) -> T | None:
    best: tuple[int, T] | None = None
    for item, names in candidates:
        for n in names:
            if not n:
                continue
            pat = r"(?<![A-Za-z0-9])" + re.escape(n).replace(r"\ ", r"[\s-]*") + \
                r"(?![A-Za-z0-9])"
            if re.search(pat, text, re.IGNORECASE) and (best is None or len(n) > best[0]):
                best = (len(n), item)
    return best[1] if best else None


def _merge(v: Venue, e: dict[str, Any]) -> None:
    local = _rank(e.get("ccf"))
    if v.ccf not in ("unknown", local) and local not in ("N/A",):
        v.warnings.append(f"CCF rank: ccfddl says {v.ccf}, the CCF 7th edition list as "
                          f"recorded in tar_lab/templates/venues says {local}; using {local}")
    v.ccf = local if local != "N/A" else v.ccf
    v.kind = e.get("kind", v.kind)
    v.template = e.get("template", "")
    v.pages = e.get("pages")
    v.pages_include_refs = e.get("pages_include_refs")
    v.note = e.get("note", "")
    v.double_blind = e.get("double_blind")
    v.paperlists = e.get("paperlists", "")
    v.aliases = tuple(a for a in _names_local(e) if a and a != v.name)


def catalog(*, offline: bool = False, get: Fetch | None = None) -> Catalog:
    """ccfddl plus the local index. Without ccfddl (offline, no cache) only the local
    entries are returned, without deadlines, and that is said in ``warnings``."""
    import yaml

    sources: list[dict[str, Any]] = [{"name": "tar_lab/templates/venues/index.toml",
                                      "path": str(INDEX)}]
    warnings: list[str] = []
    venues: list[Venue] = []
    try:
        cached: Cached = fetch("ccfddl-allconf.yml", CCFDDL_URLS, max_age_days=1,
                               offline=offline, validate=_validate_yaml, get=get or http_get)
        items = yaml.safe_load(cached.path.read_text(encoding="utf-8")) or []
        venues = [_from_ccfddl(i) for i in items if isinstance(i, dict) and i.get("title")]
        sources.append({"name": "ccfddl/ccf-deadlines", "repo": CCFDDL_REPO,
                        **cached.provenance()})
        if cached.stale:
            warnings.append(f"ccfddl could not be refreshed ({cached.error}); using the copy "
                            f"from {cached.provenance()['fetched_at']}")
    except DataUnavailable as exc:
        warnings.append(f"no deadline data: {exc}")
    by_name = {v.name.lower(): v for v in venues}
    for e in local_index():
        v = by_name.get(str(e.get("ccfddl", "")).lower())
        if v is None:
            v = Venue(name=e["name"])
            venues.append(v)
        _merge(v, e)
    return Catalog(venues, sources, warnings)


def _validate_yaml(data: bytes) -> None:
    if not data.lstrip().startswith(b"- "):
        raise ValueError("not the ccfddl YAML list")


def resolve(text: str, cat: Catalog) -> tuple[Venue | None, bool]:
    """The venue named in ``text`` (longest name match) and whether it is a workshop."""
    hit = _best_match(text, [(v, [v.name, *v.aliases]) for v in cat.venues])
    return hit, is_workshop(text)


def is_workshop(text: str) -> bool:
    return bool(_WORKSHOP.search(text))


def ccf_level(text: str) -> str | None:
    m = _CCF_LEVEL.search(text)
    return (m.group(1) or m.group(2)).upper() if m else None


def upcoming(cat: Catalog, now: datetime, *, ccf: set[str] | None = None,
             subs: set[str] | None = None, days: float = 365) -> list[tuple[Venue, Round]]:
    out = []
    horizon = now + timedelta(days=days)
    for v in cat.venues:
        if (ccf and v.ccf not in ccf) or (subs and v.sub not in subs):
            continue
        for r in v.next_rounds(now):
            if r.deadline is None or datetime.fromisoformat(r.deadline) <= horizon:
                out.append((v, r))
    return sorted(out, key=lambda vr: (vr[1].deadline or "9999", vr[0].name))


# --- rendering -----------------------------------------------------------------------------


def _day(iso: str | None) -> str:
    return "TBD" if iso is None else f"{datetime.fromisoformat(iso):%Y-%m-%d %H:%M} UTC"


def round_line(v: Venue, r: Round, now: datetime | None = None) -> str:
    left = ""
    if now and r.deadline:
        left = f" (in {(datetime.fromisoformat(r.deadline) - now).days} days)"
    extra = "; ".join(x for x in (
        f"abstract {_day(r.abstract_deadline)}" if r.abstract_deadline else "",
        r.date, r.comment[:120]) if x)
    return (f"{v.name} {r.year} [CCF {v.ccf}, {v.sub or v.kind}]: paper deadline "
            f"{_day(r.deadline)}{left}" + (f"; {extra}" if extra else ""))


def template_line(v: Venue) -> str:
    if not v.template:
        return "no official template vendored; download it from the venue's own site"
    pages = "" if v.pages is None else (
        f"; main paper {v.pages} pages "
        f"{'including' if v.pages_include_refs else 'plus'} references")
    blind = "" if v.double_blind is None else (
        "; double-blind" if v.double_blind else "; not anonymous")
    note = f" ({v.note})" if v.note else ""
    return f"template {TEMPLATES / v.template}{pages}{note}{blind}"


def describe(v: Venue, now: datetime) -> list[str]:
    ranks = ", ".join(x for x in (f"CCF {v.ccf}", f"CORE {v.core}" if v.core else "",
                                  f"THCPL {v.thcpl}" if v.thcpl else "") if x)
    what = f"{v.kind}, {v.description}" if v.description else v.kind
    area = f"; CCF area {v.sub} {SUBS.get(v.sub, '')}" if v.sub else ""
    lines = [f"{v.name} ({what}): {ranks}{area}", f"- {template_line(v)}"]
    nxt = v.next_rounds(now)
    lines += [f"- next: {round_line(v, r, now)}" for r in nxt[:3]] or (
        ["- no upcoming deadline in ccfddl (journal: rolling submission)"] if v.kind == "journal"
        else ["- no upcoming deadline in ccfddl yet; check the venue's site"])
    past = [r for r in v.rounds if r not in nxt and r.deadline]
    if past:
        lines.append(f"- last past round: {round_line(v, past[-1])}")
    lines += [f"- warning: {w}" for w in v.warnings]
    return lines


def facts(target: str, now: datetime, cat: Catalog | None = None) -> dict[str, Any]:
    """What the platform knows about the charter's ``target_venue``, for the ledger."""
    cat = cat or catalog()
    v, workshop = resolve(target, cat)
    level = ccf_level(target)
    out: dict[str, Any] = {"query": target, "resolved": v.name if v else None,
                           "workshop": workshop, "ccf_level": level,
                           "sources": cat.sources, "warnings": list(cat.warnings)}
    if v:
        out["venue"] = asdict(v)
        out["lines"] = describe(v, now)
        year = re.search(r"\b(20\d\d)\b", target)
        for r in v.rounds:
            if year and r.year == int(year.group(1)) and r.deadline and \
                    datetime.fromisoformat(r.deadline) <= now:
                out["warnings"].append(f"the {v.name} {r.year} paper deadline passed on "
                                       f"{_day(r.deadline)}")
        if workshop:
            out["warnings"].append(
                f"a workshop of {v.name}: CCF ranks apply to the main conference only; "
                "workshop deadlines, page limits and templates are set by each workshop")
    elif level:
        ranks = _AT_LEAST[level]
        out["lines"] = [(f"The charter asks for a CCF {level} venue without naming one. "
                        f"Upcoming CCF {'/'.join(sorted(ranks))} deadlines (AI area):"),
                        *(f"- {round_line(x, r, now)}" for x, r in
                          upcoming(cat, now, ccf=ranks, subs={"AI"}, days=365)[:20])]
    else:
        out["lines"] = [("No known venue or CCF level in the target venue; name one with "
                        "`tarlab venue show <name>`.")]
    return out


def intake_brief(idea: str, now: datetime, cat: Catalog | None = None) -> str:
    """Real deadlines for the intake questions: venues named in the request, else upcoming
    CCF-ranked AI-area conferences (the request's CCF level and above)."""
    cat = cat or catalog()
    named, _ = resolve(idea, cat)
    level = ccf_level(idea)
    lines = [(f"Venue facts (from ccfddl/ccf-deadlines and tar_lab/templates/venues; today is "
             f"{now:%Y-%m-%d} UTC). Use these, never remembered dates:")]
    if named:
        lines += describe(named, now)
    ranks = _AT_LEAST.get(level or "", {"A", "B"})
    rows = upcoming(cat, now, ccf=ranks, subs={"AI"}, days=365)
    if rows:
        lines.append(f"Upcoming CCF {'/'.join(sorted(ranks))} AI-area conference deadlines "
                     "(other areas: `tarlab venue list --sub <area>`):")
        lines += [f"- {round_line(v, r, now)}"
                  + (f"; {template_line(v)}" if v.template else "") for v, r in rows[:25]]
    lines += [f"- warning: {w}" for w in cat.warnings]
    return "\n".join(lines)
