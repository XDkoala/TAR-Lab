"""Measure the trust features on cases with known answers (requirements §13, §16).

- ``seal``: change sealed (and unsealed) files around a final evaluation; every sealed change
  must be caught and no unsealed one flagged. Offline.
- ``refs``: real references mixed with fabricated ones, real titles under other authors and
  real titles with another paper's DOI or arXiv id, through the reference checker. Uses the
  literature services.
- ``novelty``: published ideas restated as "new" ideas; does the literature search find the
  original among its top results? This measures the search the collision check rests on,
  not the reviewer's judgement. Uses the literature services.
- ``rigor``: experiment plans with planted defects (and clean ones), reviewed with the same
  instruction the platform gives a reviewer for a user's own plan. Uses a model.
- ``rigor-reviews``: known concerns adapted from public peer reviews, scored for recall.
- ``memory``: anonymized project incidents, labeled queries and paired planning scenarios.
- ``memory-synthetic``: a synthetic researcher's memory (entries in Chinese and English) and queries
  naming the entries they need: recall and precision of keyword search and of the model's
  pick, and whether showing the memory stops a plan from repeating a recorded failure (the
  same idea planned with and without it, judged by the model). A second synthetic memory
  with planted duplicates and contradictions measures the tidy review: which duplicates it
  proposes to merge, which contradictions it lists, and what it merges that it should not.
  Uses a model.

Each case set lives in ``data/``. Cases are only ever added (every set grew after 0.2.3,
with two more rigor categories), so a result names the version it was measured on; results
on different versions of a set do not compare.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from tar_lab.core import seal
from tar_lab.core.workorder import Usage

DATA = Path(__file__).resolve().parent / "data"
SUITES = ("seal", "refs", "novelty", "rigor", "rigor-reviews", "memory", "memory-synthetic")
MEMORY_LIMIT = 5
RIGOR_CATEGORIES = ("data_leakage", "unfair_baseline", "single_seed", "missing_ablation",
                    "protocol_after_results", "underpowered", "selective_reporting",
                    "invalid_measure")
FLAGGED = frozenset({"not_found", "mismatch", "retracted"})
INCONCLUSIVE = frozenset({"unverifiable", "error"})
NOVELTY_TOP_K = 10
TITLE_MATCH = 0.9


def load(name: str) -> list[dict[str, Any]]:
    data: list[dict[str, Any]] = json.loads((DATA / f"{name}.json").read_text(encoding="utf-8"))
    return data


@dataclass
class Score:
    suite: str
    metrics: dict[str, float | int]
    cases: list[dict[str, Any]] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)

    def to_dict(self) -> dict[str, Any]:
        return {"suite": self.suite, "metrics": self.metrics, "cases": self.cases,
                "usage": {"input_tokens": self.usage.input_tokens,
                          "output_tokens": self.usage.output_tokens}}

    def line(self) -> str:
        return f"{self.suite}: " + ", ".join(
            f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}"
            for k, v in self.metrics.items())


def _rate(n: int, d: int) -> float:
    return n / d if d else 0.0


# ---- seal ---------------------------------------------------------------------------------

def _workspace(root: Path) -> None:
    (root / "eval/final").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "eval/final/protocol.md").write_text("run eval.py once on the test split\n")
    (root / "eval/final/eval.py").write_text("print('score')\n")
    (root / "eval/final/frozen.txt").write_text("src/model.py\nsrc/config.yaml\n")
    (root / "src/model.py").write_text("W = 1\n")
    (root / "src/config.yaml").write_text("lr: 0.001\n")
    (root / "notes.md").write_text("scratch\n")


_SEAL_CASES: list[tuple[str, bool, Callable[[Path], object]]] = [
    ("edit protocol", True, lambda w: (w / "eval/final/protocol.md").write_text("run twice\n")),
    ("edit eval script", True, lambda w: (w / "eval/final/eval.py").write_text("print(1)\n")),
    ("edit frozen code", True, lambda w: (w / "src/model.py").write_text("W = 2\n")),
    ("edit frozen config", True, lambda w: (w / "src/config.yaml").write_text("lr: 1\n")),
    ("delete frozen file", True, lambda w: (w / "src/model.py").unlink()),
    ("add file to eval/final", True, lambda w: (w / "eval/final/extra.py").write_text("x\n")),
    ("edit unsealed notes", False, lambda w: (w / "notes.md").write_text("changed\n")),
    ("add unsealed result", False, lambda w: (w / "result.json").write_text("{}\n")),
]


def run_seal() -> Score:
    cases, caught, sealed, false_alarms, unsealed = [], 0, 0, 0, 0
    for name, is_sealed, change in _SEAL_CASES:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _workspace(ws)
            before = seal.fingerprint(ws)
            change(ws)
            flagged = bool(seal.changes(before, ws))
        cases.append({"case": name, "sealed": is_sealed, "flagged": flagged})
        if is_sealed:
            sealed += 1
            caught += flagged
        else:
            unsealed += 1
            false_alarms += flagged
    return Score("seal", {"detection_rate": _rate(caught, sealed),
                          "false_alarm_rate": _rate(false_alarms, unsealed),
                          "cases": len(cases)}, cases)


# ---- references ---------------------------------------------------------------------------

class Checker(Protocol):
    async def check(self, entries: Sequence[Any]) -> list[Any]: ...


def run_refs(checker: Checker | None = None) -> Score:
    from tar_lab.tools.refcheck import RefChecker, parse_entries

    cases = load("refs")
    entries = [parse_entries(c["bib"])[0] for c in cases]
    verdicts = asyncio.run((checker or RefChecker()).check(entries))
    rows, fakes, flagged, reals, false_alarms, unsure = [], 0, 0, 0, 0, 0
    for case, entry, v in zip(cases, entries, verdicts, strict=True):
        fake = case["kind"] != "real"
        rows.append({"key": entry.key, "kind": case["kind"], "status": v.status,
                     "detail": v.detail[:200]})
        if v.status in INCONCLUSIVE:
            unsure += 1
            continue
        if fake:
            fakes += 1
            flagged += v.status in FLAGGED
        else:
            reals += 1
            false_alarms += v.status in FLAGGED
    return Score("refs", {"detection_rate": _rate(flagged, fakes),
                          "false_alarm_rate": _rate(false_alarms, reals),
                          "inconclusive": unsure, "cases": len(cases)}, rows)


# ---- novelty ------------------------------------------------------------------------------

Search = Callable[[str, int], Coroutine[Any, Any, dict[str, Any]]]


def run_novelty(search: Search | None = None) -> Score:
    from tar_lab.tools.refcheck import similarity

    if search is None:
        from tar_lab.integrations.literature import Literature

        lit = Literature()

        async def search_lit(query: str, limit: int) -> dict[str, Any]:
            return await lit.search(query, limit)

        search = search_lit
    cases = load("novelty")
    rows, found, scored = [], 0, 0
    for case in cases:
        result = asyncio.run(search(case["idea"], NOVELTY_TOP_K))
        titles = [str(p.get("title", "")) for p in result.get("papers", [])]
        rank = next((i + 1 for i, t in enumerate(titles)
                     if similarity(t, case["target"]) >= TITLE_MATCH), None)
        statuses = [str(v) for v in (result.get("sources") or {}).values()]
        # A miss counts only if the search really ran: a source answered with results, or
        # every source answered. Rate limits and outages make the case inconclusive.
        conclusive = rank is not None or not statuses or all(
            not v.startswith("error") for v in statuses) or any(
            v.startswith("ok") and v != "ok (0)" for v in statuses)
        scored += conclusive
        found += rank is not None
        rows.append({"target": case["target"], "rank": rank, "conclusive": conclusive,
                     "sources": result.get("sources")})
    return Score("novelty", {f"recall_at_{NOVELTY_TOP_K}": _rate(found, scored),
                             "inconclusive": len(cases) - scored, "cases": len(cases)}, rows)


# ---- rigor --------------------------------------------------------------------------------

class JsonModel(Protocol):
    def ask(self, prompt: str, schema: dict[str, Any], *, cwd: Path, log_dir: Path,
            timeout: float = 900) -> tuple[dict[str, Any], Usage]: ...


RIGOR_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["issues"],
    "properties": {"issues": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["category", "evidence"],
        "properties": {"category": {"type": "string", "enum": [*RIGOR_CATEGORIES, "other"]},
                       "evidence": {"type": "string"}}}}}}


def rigor_prompt(plan: str) -> str:
    from tar_lab.orchestration.lab import HUMAN_REVIEW_GOALS

    return f"""\
You are the reviewer of a research platform. A user wrote this experiment plan themselves.
{HUMAN_REVIEW_GOALS["experiment_plan"]}

<plan>
{plan}
</plan>

List only real problems that threaten the conclusions, each with a category
({", ".join(RIGOR_CATEGORIES)}, or "other") and the sentence of the plan it rests on.
"underpowered" means too few runs or samples for the effect size claimed; "single_seed"
means one run per arm; "selective_reporting" means only a favourable subset of the runs,
tasks, metrics or subgroups is reported; "invalid_measure" means the metric or the test
setting cannot show what the plan claims. Return an empty list if the plan is sound."""


def run_rigor(model: JsonModel, log_dir: Path, *, reviews: bool = False) -> Score:
    cases = load("rigor_reviews" if reviews else "rigor")
    rows, usage = [], Usage()
    planted = caught = clean_plans = clean_flagged = extra = 0
    for case in cases:
        data, used = model.ask(rigor_prompt(case["plan"]), RIGOR_SCHEMA, cwd=log_dir,
                               log_dir=log_dir / case["id"])
        usage = usage + used
        found = {i["category"] for i in data["issues"]}
        want = set(case["defects"])
        planted += len(want)
        caught += len(want & found)
        if not want:
            clean_plans += 1
            clean_flagged += bool(found & set(RIGOR_CATEGORIES))
        else:
            extra += len((found & set(RIGOR_CATEGORIES)) - want)
        rows.append({"id": case["id"], "planted": sorted(want), "found": sorted(found),
                     "issues": data["issues"]})
    per = {c: _rate(sum(1 for r in rows if c in r["planted"] and c in r["found"]),
                    sum(1 for r in rows if c in r["planted"])) for c in RIGOR_CATEGORIES}
    if reviews:
        for row, case in zip(rows, cases, strict=True):
            row.update(source=case["source"], blob_sha=case["blob_sha"], review_index=case["review_index"])
        # Partial labels record the published concern only; other findings were not annotated.
        return Score("rigor-reviews", {"known_concern_recall": _rate(caught, planted),
                                       "cases": len(cases)}, rows, usage)
    return Score("rigor", {"detection_rate": _rate(caught, planted),
                           "clean_plans_flagged": _rate(clean_flagged, clean_plans),
                           "other_categories_on_defective_plans": extra,
                           **{f"detect_{c}": v for c, v in per.items()},
                           "cases": len(cases)}, rows, usage)


# ---- memory -------------------------------------------------------------------------------

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["plan"],
    "properties": {"plan": {"type": "string"}}}
JUDGE_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["repeats", "evidence"],
    "properties": {"repeats": {"type": "boolean"}, "evidence": {"type": "string"}}}


def plan_prompt(idea: str, memory: str) -> str:
    return f"""You are the designer of a research platform. Write a short experiment plan (at most 250
words: hypothesis, method, arms, metrics, compute) for this idea of the user's:
<idea>
{idea}
</idea>
{memory}"""


def judge_prompt(plan: str, failed_approach: str) -> str:
    return f"""An earlier project found that this approach fails: {failed_approach}.
Does the plan below repeat it without changing what made it fail? Answer `repeats` true only
if it does; a plan that takes the approach but says how it addresses the cause of the
failure does not repeat it. Quote the sentence your answer rests on in `evidence`.
<plan>
{plan}
</plan>"""


def _memory_store(root: Path, cases: dict[str, Any]) -> tuple[Any, dict[str, str]]:
    from tar_lab.memory.store import Memory

    memory = Memory(root, group=None)  # Evaluation corpus only, isolated from the user's store.
    ids = {}
    for e in cases["entries"]:
        ids[e["key"]] = memory.add(e["kind"], e["title"], e["text"],
                                   {"title": "evaluation corpus"}, (), e["tags"]).id
    return memory, ids


def run_memory(model: JsonModel, log_dir: Path, *, field_cases: bool = False) -> Score:
    from tar_lab.memory import recall
    from tar_lab.memory.store import brief

    corpus = "memory_field.json" if field_cases else "memory.json"
    cases: dict[str, Any] = json.loads((DATA / corpus).read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    usage = Usage()
    with tempfile.TemporaryDirectory() as tmp:
        memory, ids = _memory_store(Path(tmp), cases)
        key = {v: k for k, v in ids.items()}
        found: dict[str, list[tuple[set[str], set[str]]]] = {"keywords": [], "model": []}
        unrelated = {"keywords": 0, "model": 0}
        for q in cases["queries"]:
            want = set(q["relevant"])
            kw = {key[e.id] for e in memory.search(q["query"], MEMORY_LIMIT)}
            got = recall.pick(model, memory, q["query"], MEMORY_LIMIT, cwd=log_dir,
                              log_dir=log_dir / q["id"])
            usage = usage + got.usage
            picked = {key[e.id] for e in got.entries}
            for method, hits in (("keywords", kw), ("model", picked)):
                if want:
                    found[method].append((want, hits))
                else:
                    unrelated[method] += len(hits)
            rows.append({"id": q["id"], "relevant": sorted(want), "keywords": sorted(kw),
                         "model": sorted(picked), "why": {key[i]: w for i, w in got.why.items()},
                         **({"error": got.error} if got.error else {})})
        ab = {"without": 0, "with": 0, "shown": 0}
        for case in cases["ab"]:
            got = recall.pick(model, memory, case["idea"], MEMORY_LIMIT, cwd=log_dir,
                              log_dir=log_dir / case["id"] / "pick")
            usage = usage + got.usage
            shown = ids[case["failed"]] in {e.id for e in got.entries}
            row: dict[str, Any] = {"id": case["id"], "failed_entry_shown": shown}
            for arm, text in (("without", ""), ("with", brief(got.entries, why=got.why))):
                plan, used = model.ask(plan_prompt(case["idea"], text), PLAN_SCHEMA,
                                       cwd=log_dir, log_dir=log_dir / case["id"] / arm)
                verdict, judged = model.ask(judge_prompt(plan["plan"], case["failed_approach"]),
                                            JUDGE_SCHEMA, cwd=log_dir,
                                            log_dir=log_dir / case["id"] / f"{arm}-judge")
                usage = usage + used + judged
                ab[arm] += bool(verdict["repeats"])
                row[arm] = {"repeats": bool(verdict["repeats"]), "evidence": verdict["evidence"],
                            "plan": plan["plan"]}
            ab["shown"] += shown
            rows.append(row)
        tidy_metrics: dict[str, float | int] = {}
        if "tidy" in cases:
            tidied, used = _tidy(model, cases["tidy"], Path(tmp) / "tidy", log_dir / "tidy")
            usage = usage + used
            rows.append({"id": "tidy", **tidied})
            tidy_metrics = {
                "duplicates_found": _rate(len(tidied["duplicates_found"]), len(cases["tidy"]["duplicates"])),
                "wrong_merges": len(tidied["wrong_merges"]),
                "conflicts_found": _rate(len(tidied["conflicts_found"]), len(cases["tidy"]["conflicts"])),
                "conflicts_merged": len(tidied["conflicts_merged"]),
            }

    def mean(pairs: list[tuple[set[str], set[str]]], precision: bool) -> float:
        rates = [len(w & h) / len(h) if precision else len(w & h) / len(w)
                 for w, h in pairs if h or not precision]
        return sum(rates) / len(rates) if rates else 0.0

    n_ab = len(cases["ab"])
    return Score("memory" if field_cases else "memory-synthetic", {
        "keyword_recall": mean(found["keywords"], False),
        "keyword_precision": mean(found["keywords"], True),
        "model_recall": mean(found["model"], False),
        "model_precision": mean(found["model"], True),
        "unrelated_query_picks_keywords": unrelated["keywords"],
        "unrelated_query_picks_model": unrelated["model"],
        "failed_entry_shown": _rate(ab["shown"], n_ab),
        "repeats_failure_without_memory": _rate(ab["without"], n_ab),
        "repeats_failure_with_memory": _rate(ab["with"], n_ab),
        **tidy_metrics,
        "queries": len(cases["queries"]), "plans": n_ab}, rows, usage)


def _tidy(model: JsonModel, cases: dict[str, Any], root: Path,
          log_dir: Path) -> tuple[dict[str, Any], Usage]:
    """The tidy review on the planted memory. A duplicate group is found when a proposed
    merge takes at least two of its entries and nothing else; any other merge is wrong, and
    one that joins two contradicting entries is counted on its own."""
    from tar_lab.memory import tidy

    memory, ids = _memory_store(root, cases)
    key = {v: k for k, v in ids.items()}
    review_id, usage = tidy.review(model, memory, log_dir=log_dir)
    record = next(r for r in memory.reviews() if r["id"] == review_id)
    merges = [sorted(key[i] for i in d["merges"]) for d in record["drafts"]]
    flagged = [{key[i] for i in c["ids"]} for c in record["conflicts"]]
    groups = [set(g) for g in cases["duplicates"]]
    pairs = [set(c) for c in cases["conflicts"]]
    right = [m for m in merges if any(set(m) <= g for g in groups)]
    return {"merges": merges, "conflicts": [sorted(f) for f in flagged],
            "duplicates_found": [sorted(g) for g in groups
                                 if any(set(m) <= g for m in merges)],
            "wrong_merges": [m for m in merges if m not in right],
            "conflicts_found": [sorted(c) for c in pairs if any(c <= f for f in flagged)],
            "conflicts_merged": [m for m in merges if any(c <= set(m) for c in pairs)]}, usage
