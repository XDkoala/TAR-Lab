"""Cross-feature regressions at the user-facing entry points."""
from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tar_lab.cli import main
from tar_lab.evals import trust
from tar_lab.memory import vectors
from tar_lab.memory.maintenance import exchange
from tar_lab.memory.store import Memory
from tar_lab.orchestration import lineage, projects, repro
from tar_lab.tools import rebuttal

from .orchestration.test_lab import FakeModel, decision, make_lab
from .orchestration.test_repro import project


def test_roster_controls_all_entry_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    roster = tmp_path / "members.toml"
    roster.write_text('public="published"\n[groups]\na="group_a"\nb="group_b"\n'
                      '[members.alice]\ngroup="a"\nprivate="alice"\nrole="student"\n'
                      '[members.pi]\ngroup="a"\nprivate="pi"\nrole="mentor"\n'
                      '[members.bob]\ngroup="b"\nprivate="bob"\nrole="student"\n')
    monkeypatch.setenv("TARLAB_MEMORY_ROSTER", str(roster))
    alice, pi, bob = (Memory.configured(user) for user in ("alice", "pi", "bob"))
    private, group, public = [alice.add("lesson", scope, "review memory", {}, scope=scope,
                                        written_by="research agent").id
                              for scope in ("private", "group", "public")]
    assert {e.id for e in bob.search("review")} == {public}
    assert {e.id for e in pi.search("review")} == {private, group, public}
    assert pi.get(private).written_by == "research agent"
    assert pi.get(private).confirmed_by == "alice"
    assert {e["id"] for e in bob.export()} == {public}
    with pytest.raises(KeyError):
        bob.get(group)
    for operation in (pi.delete, pi.share, lambda i: pi.retire(i, "superseded")):
        with pytest.raises(ValueError, match="read-only"):
            operation(private)
    alice.unshare(public)
    assert not bob.entries()


def test_group_exchange_keeps_unshared_entries_private(tmp_path: Path) -> None:
    a = Memory(tmp_path / "a", group=tmp_path / "a-group", user="a")
    b = Memory(tmp_path / "b", group=tmp_path / "b-group", user="b")
    a.add("lesson", "keep private", "one", {})
    shared = a.add("lesson", "for group", "two", {}, scope="group")
    mailbox = tmp_path / "exchange"
    assert exchange(a, mailbox)["published"] == 1
    exchange(b, mailbox)
    exchange(b, mailbox)
    assert [e.id for e in b.entries()] == [shared.id]
    assert "keep private" not in "".join(p.read_text() for p in mailbox.glob("*.jsonl"))


def test_adoption_and_vector_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mem = Memory(tmp_path / "memory", group=None)
    older, newer = [mem.add("lesson", "needle", "search", {}) for _ in range(2)]
    old = mem.root / f"{older.id}.json"
    date = (datetime.now(UTC) - timedelta(days=750)).isoformat()
    old.write_text(json.dumps({**json.loads(old.read_text()), "created": date}))
    assert mem.search("needle")[0].id == newer.id
    mem.note_use([older.id], "used")
    assert mem.usage(last_adoption=True)[older.id]["last_used"] > date
    monkeypatch.setattr("tar_lab.memory.store.WHOLE_MEMORY", 1)
    monkeypatch.setenv("TARLAB_VECTOR_MODEL", str(tmp_path / "missing"))
    assert mem.candidates("needle") and any("vector" in p for p in mem.problems)
    monkeypatch.setattr(vectors, "nearest", lambda *args: [mem.get(older.id)])
    assert mem.candidates("no lexical match") == [mem.get(older.id)]


def test_in_place_review_round_wakes_after_finish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, _ = make_lab(tmp_path, FakeModel([decision()]), [])
    root = lab.kernel.project.root
    paper = lab.kernel.project.workspace / "paper"
    paper.mkdir(exist_ok=True)
    (paper / "main.tex").write_text("submitted")
    lab.ledger.append("pi.decision", None, {"decision": decision(finish=True)})
    lab.ledger.append("project.finished", None, {"summary": "first submission"})
    old = lab.charter()
    assert old
    letter = tmp_path / "letter.txt"
    letter.write_text("Check the long-horizon baseline.")
    monkeypatch.setattr(projects, "_lab", lambda root: nullcontext(lab))
    ws = lab.kernel.project.workspace
    old_result = ws / "results" / "final" / "metrics.json"
    old_result.parent.mkdir(exist_ok=True, parents=True)
    old_result.write_text('{"accuracy": 0.61}')
    result = projects.revise(root, letter, 12)
    assert projects.revise(root, letter, 12) == result
    assert lab.status() is None and lab.charter().budget_usd == old.budget_usd  # type: ignore[union-attr]
    archived = rebuttal.find_submitted(lab.kernel.project.workspace)
    assert archived and (archived / "main.tex").read_text() == "submitted"
    with pytest.raises(ValueError, match="only a finished project"):
        projects.revise(root, letter, 12, extra_budget=100)
    (ws / "reports").mkdir(exist_ok=True)
    (ws / rebuttal.POINTS).write_text('[{"id":"R1.1","asks":"experiment"}]')
    supplement = ws / "results" / "supplementary" / "extra.json"
    supplement.parent.mkdir(exist_ok=True)
    supplement.write_bytes(old_result.read_bytes())
    (ws / rebuttal.RESPONSE).write_text("## R1.1\nStatus: addressed\n"
                                      "Evidence: results/supplementary/extra.json\n")
    assert any("supply new results" in reason for reason in rebuttal.problems(ws))
    supplement.write_text('{"accuracy": 0.67, "seeds": [1, 2, 3]}')
    assert not rebuttal.problems(ws)
    old_result.write_text("overwritten")
    assert any("submitted final results changed" in reason for reason in rebuttal.problems(ws))
    assert lineage.describe(root)["status"] == "active"
    assert lab.step() == "working"
    assert lab.status() is None and len(lab._events("project.finished")) == 1
    assert len(lab._events("pi.decision")) == 2


def test_portable_rerun_from_locked_recipe(tmp_path: Path) -> None:
    root = project(tmp_path / "project")
    ws = root / "workspace"
    path = ws / "src/weights.txt"
    # The frozen dataset can be restored separately from an otherwise portable package.
    path.write_text("1.5" + " " * (2 << 20))
    data = {"command": "python3 eval/final/eval.py", "environment_lock": "requirements.txt",
            "datasets": [{"source": "fixture recorded weight", "path": "src/weights.txt",
                          "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}]}
    (ws / repro.RECIPE).write_text(json.dumps(data))
    out = tmp_path / "package"
    repro.pack(root, out, portable=True, max_file_mb=1)
    with pytest.raises(ValueError, match="restore dataset"):
        repro.rerun(out, tmp_path / "missing-data")
    assert repro.rerun(out, tmp_path / "replay", data_dir=ws)["match"]
    path.write_text("corrupted")
    with pytest.raises(ValueError, match="dataset"):
        repro.pack(root, tmp_path / "bad", portable=True)


def test_lineage_carries_complete_bibliography_and_recorded_papers(tmp_path: Path) -> None:
    root = project(tmp_path / "project")
    from tar_lab.core.ledger import Ledger
    with_history = Ledger(root / "ledger.sqlite")
    with_history.append("literature.call", None, {"papers": [{"title": "Earlier work", "doi": "example"}]})
    with_history.close()
    (root / "workspace" / "library.bib").write_text("% heading\n" * 150000)
    child = tmp_path / "child"
    projects.init_project(child)
    rows = lineage.inherit(child, [root], lambda root: "parent")
    snapshot = child / "workspace" / rows[0]["dir"]
    assert json.loads((snapshot / "literature.jsonl").read_text())["title"] == "Earlier work"
    manifest = json.loads((snapshot / "manifest.json").read_text())
    [large] = manifest["bibliography"].values()
    assert (snapshot / large["file"]).stat().st_size > (1 << 20)
    assert main(["lineage", str(root), "--svg", str(tmp_path / "lineage.svg")]) == 0
    assert "<svg" in (tmp_path / "lineage.svg").read_text()


def test_real_corpora_have_traceable_labels() -> None:
    cases = trust.load("rigor_reviews")
    assert len({case["id"] for case in cases}) == len(cases) >= 24
    assert all(len(case["blob_sha"]) == 40 and set(case["defects"]) <= set(trust.RIGOR_CATEGORIES)
               for case in cases)
    data = json.loads((trust.DATA / "memory_field.json").read_text())
    keys = {item["key"] for item in data["entries"]}
    assert all(item["source"].startswith("docs/") for item in data["entries"])
    assert all(set(q["relevant"]) <= keys for q in data["queries"])


def test_finish_publishes_and_records_a_reproduction_package(tmp_path: Path) -> None:
    lab, _ = make_lab(tmp_path, FakeModel([decision(finish=True)]))
    ws = lab.kernel.project.workspace
    for path in ("eval/final/protocol.md", "results/final/metrics.json"):
        (ws / path).parent.mkdir(parents=True, exist_ok=True)
        (ws / path).write_text("42")
    assert lab.step() == "finished"
    [finished] = lab._events("project.finished")
    output = lab.kernel.project.root / finished.payload["reproduction_package"]
    assert repro.verify(output)["ok"]
    assert lab.step() == "finished"
    assert list(output.parent.iterdir()) == [output]
