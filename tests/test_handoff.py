"""Handing over before leaving a group (requirements §10): what a member's projects learned
that the group's memory lacks, and the evidence of group entries only they hold."""

import hashlib
from pathlib import Path

import pytest

from tar_lab.core.workorder import WorkResult
from tar_lab.memory.store import Memory
from tar_lab.orchestration import handoff, projects
from tests.orchestration.test_lab import FakeModel, approve_topic, decision, make_lab, order


def lesson(title: str) -> dict[str, object]:
    return {"kind": "failure", "title": title, "text": "t", "tags": [], "evidence": [],
            "overturns": ""}


def test_open_items_of_a_project_are_listed(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "ann", group=tmp_path / "group", user="ann")
    model = FakeModel([decision([order("engineer")]), decision()])
    lab, _ = make_lab(tmp_path, model, [WorkResult("failed", "out of memory")], memory=mem)
    approve_topic(lab)
    lab.step()
    lab.step()
    orders = lab.ledger.orders()
    [failed] = [i for i, st in orders.items() if st.status == "failed"]
    root = lab.kernel.project.root

    report = handoff.check([root], mem)
    [p] = report["projects"]
    assert p["never_drafted"] and handoff.open_items(p)
    assert [o["order"] for o in p["failed_unrecorded"]] == [failed]
    assert p["failed_unrecorded"][0]["summary"] == "out of memory"

    a, b = lab._record_drafts([lesson("oom at batch 64"), lesson("other")], None)
    lab.ledger.append("user.override", None, {"point": "experiment_plan", "review": "r",
                                              "reason": "kept one seed", "qid": "q1"})
    p = handoff.check([tmp_path], mem)["projects"][0]  # a directory of projects works too
    assert not p["never_drafted"]
    assert [d["draft_id"] for d in p["pending_drafts"]] == [a, b]
    assert [d["what"] for d in p["decisions_since_drafting"]] == ["kept one seed"]

    lab.accept_memory(a)
    lab.reject_memory(b)
    mem_entry = mem.entries()[0]
    assert mem_entry.project["root"] == str(root)
    p = handoff.check([root], mem)["projects"][0]
    assert p["pending_drafts"] == [] and p["entries"] == 1
    assert p["failed_unrecorded"]  # the stored entry did not name the failed order
    eid = mem.add("failure", "oom", "t", {"root": str(root)},
                  [{"order": failed, "event_seqs": [], "status": "failed"}]).id
    lab._record_drafts([lesson("x")], None)  # a drafting after the decision
    lab.reject_memory(lab.memory_drafts()[-1]["draft_id"])
    p = handoff.check([root], mem)["projects"][0]
    assert p["failed_unrecorded"] == [] and p["decisions_since_drafting"] == []
    assert len(p["decisions_unrecorded"]) == 1 and handoff.open_items(p)
    seq = p["decisions_unrecorded"][0]["seq"]
    [d] = lab._record_drafts([{**lesson("why the plan stayed"), "evidence": [f"event:{seq}"]}], None)
    recorded = lab.accept_memory(d)
    assert not handoff.open_items(handoff.check([root], mem)["projects"][0])
    assert handoff.check([root], Memory(tmp_path / "someone", user="someone"))["projects"] == []
    assert {e["id"] for e in handoff.check([], mem)["private"]} == {mem_entry.id, eid, recorded}


def test_draft_asks_only_projects_with_open_items_and_no_waiting_drafts(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mem = Memory(tmp_path / "ann", user="ann")
    lab, _ = make_lab(tmp_path / "a", FakeModel([decision()]), memory=mem)
    lab.ledger.close()
    asked: list[Path] = []

    def fake(root: Path) -> list[dict[str, str]]:
        asked.append(root)
        return [{"draft_id": "d1"}]
    monkeypatch.setattr(projects, "draft_memories", fake)
    report = projects.handoff([tmp_path / "a"], mem, draft=True)
    assert asked == [Path(report["projects"][0]["root"])]
    assert report["projects"][0]["new_drafts"] == ["d1"]
    assert report["private"] == []  # without a group nothing is "only yours"


def test_archive_copies_the_evidence_only_the_author_holds(tmp_path: Path) -> None:
    ann = Memory(tmp_path / "ann", group=tmp_path / "group", user="ann")
    root = tmp_path / "proj"
    (root / "workspace" / "reports").mkdir(parents=True)
    report = root / "workspace" / "reports" / "r.md"
    report.write_text("result 0.81")
    digest = hashlib.sha256(b"result 0.81").hexdigest()
    (root / "workspace" / "old.md").write_text("now different")
    eid = ann.add("baseline", "b", "t", {"root": str(root)},
                  [{"file": "reports/r.md", "sha256": digest},
                   {"file": "old.md", "sha256": "0" * 64}, {"file": "gone.md", "sha256": "1"},
                   {"note": "talk with bo"}], scope="group").id
    held = handoff.check([], ann)["held"]
    assert held == [{"id": eid, "title": "b", "sources": ["reports/r.md", "old.md", "gone.md"]}]
    bo = Memory(tmp_path / "bo", group=tmp_path / "group", user="bo")
    with pytest.raises(ValueError, match="only they"):
        handoff.archive(bo, [eid])
    assert handoff.check([], bo)["held"] == []  # only the author's entries are theirs to hand over

    notes = handoff.archive(ann)[eid]
    assert notes[0].startswith("reports/r.md: copied to evidence/")
    assert "changed since" in notes[1] and "not found" in notes[2]
    src = ann.get(eid).sources[0]
    assert src["holder"] == "group" and src["held_by"] == "ann"
    assert (tmp_path / "group" / src["archived"]).read_text() == "result 0.81"
    assert [s["file"] for s in (ann.get(eid).sources[i] for i in ann.held(ann.get(eid)))] == \
        ["old.md", "gone.md"]
    assert ann.get(eid).sources[3] == {"note": "talk with bo", "holder": "ann"}


def test_cli_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                     capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab import cli

    monkeypatch.setenv("TARLAB_MEMORY_DIR", str(tmp_path / "mem"))
    monkeypatch.setenv("TARLAB_GROUP_MEMORY_DIR", str(tmp_path / "group"))
    monkeypatch.setenv("TARLAB_USER", "ann")
    mine = Memory().add("lesson", "only mine", "t", {}).id
    lab, _ = make_lab(tmp_path / "p", FakeModel([decision()]))
    lab.ledger.close()
    assert cli.main(["memory", "handoff", str(tmp_path / "p")]) == 0
    out = capsys.readouterr().out
    assert "Handoff for ann" in out and "never drafted from" in out
    assert f"[{mine}] lesson: only mine" in out
    assert cli.main(["memory", "handoff", "--archive", "--json"]) == 0
    assert '"archived": {}' in capsys.readouterr().out
