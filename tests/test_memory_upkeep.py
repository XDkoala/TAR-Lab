"""Keeping the research memory useful as it grows (requirements §10): counting how entries
are used, marking an entry a project's results overturn, and merging duplicates."""

import json
from pathlib import Path
from typing import Any

import pytest

from tar_lab.core.workorder import Usage, WorkResult
from tar_lab.memory import recall, tidy
from tar_lab.memory.store import Memory
from tar_lab.orchestration import projects
from tests.orchestration.test_lab import FakeModel, approve_topic, decision, make_lab, order


def add(memory: Memory, title: str, kind: str = "failure", scope: str = "private",
        project: str = "old project", **source: Any) -> str:
    return memory.add(kind, title, f"details of {title}", {"title": project},
                      [source] if source else (), scope=scope).id


# ---- usage --------------------------------------------------------------------------------

def test_shown_and_used_entries_are_counted_per_project(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem", user="ann")
    wm = add(mem, "world model horizon failure")
    used = {**decision([order("designer")]), "memory_used": [
        {"id": wm, "how": "kept the horizon at 15"}, {"id": "m99999999", "how": "invented"}]}
    lab, _ = make_lab(tmp_path / "a", FakeModel([used, decision()]),
                      [WorkResult("done", "ok")], memory=mem)
    approve_topic(lab)
    lab.step()
    other = add(mem, "LoRA rank sweep", "config")  # added later: no agent has seen it
    stats = mem.usage()
    assert stats[wm]["used"] == 1 and stats[wm]["used_projects"] == 1
    assert stats[wm]["shown"] >= 2  # at intake and with the designer's order
    assert other not in stats and "m99999999" not in stats  # an invented id counts nowhere
    make_lab(tmp_path / "b", FakeModel([decision()]), memory=mem)
    again = mem.usage()[wm]
    assert again["shown_projects"] == 2 and again["used_projects"] == 1 and again["last"]
    assert mem.usage()[other]["shown"] == 1
    line = json.loads((mem.root / "usage.jsonl").read_text().splitlines()[-1])
    assert line["title"] and line["user"] == "ann"
    rows = projects.memory_stats(mem)
    assert [r["id"] for r in rows] == [wm, other] and rows[1]["used"] == 0
    assert {e.id for e in mem.entries()} == {wm, other}  # the log is not an entry


def test_the_groups_usage_log_does_not_name_projects(tmp_path: Path) -> None:
    ann = Memory(tmp_path / "ann", group=tmp_path / "group", user="ann")
    shared = add(ann, "x", scope="group")
    own = add(ann, "y")
    ann.note_use([shared, own, shared], "used", tmp_path / "secret project",
                 title="secret project", how={shared: "secret plan", own: "mine"})
    [group_line] = (tmp_path / "group" / "usage.jsonl").read_text().splitlines()
    assert "secret" not in group_line and json.loads(group_line)["user"] == "ann"
    assert "secret plan" not in (tmp_path / "ann" / "usage.jsonl").read_text()
    assert json.loads((tmp_path / "ann" / "usage.jsonl").read_text())["how"] == "mine"
    bo = Memory(tmp_path / "bo", group=tmp_path / "group", user="bo")
    assert bo.usage() == {shared: {"shown": 0, "used": 1, "last": bo.usage()[shared]["last"],
                                   "shown_projects": 0, "used_projects": 1}}
    (tmp_path / "group" / "usage.jsonl").write_text("not json\n{}\n")
    assert bo.usage() == {}  # a damaged log is skipped, not an error


def test_a_usage_log_that_cannot_be_written_never_stops_a_project(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mem = Memory(tmp_path / "mem")
    eid = add(mem, "x")
    (mem.root / "usage.jsonl").mkdir()  # opening it for append fails
    mem.note_use([eid], "shown")
    assert any("usage.jsonl: not written" in p for p in mem.problems)


# ---- a project's results overturn an entry ------------------------------------------------

def lesson(overturns: str = "") -> dict[str, Any]:
    return {"kind": "negative_result", "title": "long horizons help with a learned horizon",
            "text": "horizon 50 beat 15 on 5 seeds", "tags": [], "evidence": [],
            "overturns": overturns}


def test_accepting_a_draft_marks_the_entry_it_overturns_stale(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem", user="ann")
    model = FakeModel([{**decision([order("designer")])}, decision()])
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "ok")], memory=mem)
    old = add(mem, "world model horizon failure")  # after intake: attached to the order only
    approve_topic(lab)
    lab.step()
    unseen = add(mem, "LoRA rank sweep", "config")
    charter = lab.charter()
    assert charter is not None
    # The main agent sees what an attached entry is about, so it can say what overturns it.
    assert f"- [{old}] failure: world model horizon failure" in lab.context(charter)
    ids = lab._record_drafts([lesson(f"[{old}]"), lesson(unseen), lesson("m99999999"),
                              lesson()], None)
    drafts = {d["draft_id"]: d for d in lab.memory_drafts()}
    # Only an entry this project's agents were shown can be overturned.
    assert [drafts[i]["overturns"] for i in ids] == [old, "", "", ""]

    new = lab.accept_memory(ids[0])
    retired = mem.get(old)
    assert retired.status == "stale" and retired.overturned_by == new
    assert retired.stale_by == "ann" and "long horizons help" in retired.stale_reason
    assert f"see {new}" in retired.line()
    assert lab._events("memory.accepted")[-1].payload["overturned"] == old
    lab.accept_memory(ids[1])
    assert mem.get(unseen).status == "active"


def test_the_user_can_keep_the_old_entry_and_a_deleted_one_is_no_error(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    old = add(mem, "world model horizon failure")
    lab, _ = make_lab(tmp_path, FakeModel([decision()]), memory=mem)
    a, b = lab._record_drafts([lesson(old), lesson(old)], None)
    lab.accept_memory(a, overturns="")
    assert mem.get(old).status == "active"
    assert lab._events("memory.accepted")[-1].payload["overturned"] == ""
    mem.delete(old)
    lab.accept_memory(b)  # the entry is gone: the lesson is stored all the same
    assert len(mem.entries()) == 2


# ---- merging duplicates -------------------------------------------------------------------

class Tidier:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer, self.prompts, self.model = answer, list[str](), "fake-model"

    def ask(self, prompt: str, schema: dict[str, Any], **_: Any) -> tuple[dict[str, Any], Usage]:
        assert schema is tidy.SCHEMA
        self.prompts.append(prompt)
        return self.answer, Usage(30, 0, 12)


def merge(ids: list[str], **over: Any) -> dict[str, Any]:
    return {"ids": ids, "kind": "failure", "title": "扩散世界模型在 8 GB 上训不动",
            "text": "两次都在 8 GB 显存上 OOM（batch 16 和 8）。", "tags": ["世界模型"],
            "why": "same failure, same cause", **over}


def test_tidy_proposes_merges_and_lists_contradictions_and_changes_nothing(
        tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem", group=tmp_path / "group", user="ann")
    a = add(mem, "扩散世界模型 OOM", project="A", file="results/a.json", sha256="1" * 64)
    b = add(mem, "diffusion world model out of memory", project="B", order="o1")
    c = add(mem, "长时域想象没有帮助")
    d = add(mem, "long horizons helped", "negative_result")
    shared = add(mem, "扩散世界模型显存不够", scope="group")
    stale = add(mem, "old thing")
    mem.retire(stale, "superseded")
    model = Tidier({"merges": [
        merge([f"[{a}]", b, "m00000000"]),
        merge([a, c]),              # a is taken: one entry left, dropped
        merge([c, shared]),         # private and group: not merged, noted
        merge([c, d], kind="gossip")],
        "conflicts": [{"ids": [c, d], "what": "一个说没帮助，一个说有帮助"},
                      {"ids": [c], "what": "alone"}, {"ids": [c, d], "what": ""}]})
    review_id, usage = tidy.review(model, mem, log_dir=tmp_path / "log")
    assert usage.total_tokens == 42 and stale not in model.prompts[0]
    [record] = mem.reviews()
    assert record["id"] == review_id and record["model"] == "fake-model"
    assert record["conflicts"] == [{"ids": [c, d], "what": "一个说没帮助，一个说有帮助"}]
    assert any("some are your own and some the group's" in n for n in record["notes"])
    [draft] = mem.merge_drafts()
    assert draft["merges"] == [a, b] and draft["state"] == "pending"
    assert len(mem.entries()) == 6 and mem.get(a).merged_into == ""  # nothing changed yet

    new = mem.accept_merge(draft["draft_id"], title="扩散世界模型在 8 GB 上 OOM")
    merged = mem.get(new)
    assert merged.title == "扩散世界模型在 8 GB 上 OOM" and merged.author == "ann"
    assert merged.project == {"title": "A; B"} and merged.scope == "private"
    assert [s["merged"] for s in merged.sources[:2]] == [a, b]
    assert {"file": "results/a.json", "sha256": "1" * 64} in merged.sources
    assert {"order": "o1"} in merged.sources
    live = [e.id for e in mem.entries()]
    assert new in live and a not in live and b not in live
    assert {a, b} <= {e.id for e in mem.entries(merged=True)}
    assert mem.get(a).merged_into == new and "MERGED into" in mem.get(a).line()
    assert mem.search("扩散世界模型 OOM", 5)[0].id == new
    assert {a, b} <= {e["id"] for e in mem.export()}
    with pytest.raises(KeyError):
        mem.accept_merge(draft["draft_id"])
    mem.delete(new)  # undo: the originals are back
    assert {a, b} <= {e.id for e in mem.entries()}


def test_a_merge_whose_entries_changed_is_refused_and_can_be_rejected(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem", group=tmp_path / "group", user="ann")
    a, b = add(mem, "x one"), add(mem, "x two")
    tidy.review(Tidier({"merges": [merge([a, b])], "conflicts": []}), mem,
                log_dir=tmp_path / "log")
    [draft] = mem.merge_drafts()
    mem.share(a)
    with pytest.raises(ValueError, match="no longer in the same memory"):
        mem.accept_merge(draft["draft_id"])
    mem.unshare(a)
    mem.retire(b, "wrong")
    with pytest.raises(ValueError, match="changed since"):
        mem.accept_merge(draft["draft_id"])
    mem.reject_merge(draft["draft_id"])
    assert mem.merge_drafts()[0]["state"] == "rejected" and len(mem.entries()) == 2
    with pytest.raises(ValueError, match="fewer than two"):
        tidy.review(Tidier({}), Memory(tmp_path / "one"), log_dir=tmp_path / "log")


def test_group_duplicates_by_different_authors_merge_and_keep_their_holders(
        tmp_path: Path) -> None:
    ann = Memory(tmp_path / "ann", group=tmp_path / "group", user="ann")
    bo = Memory(tmp_path / "bo", group=tmp_path / "group", user="bo")
    a = add(ann, "x one", scope="group", file="a.json", sha256="1" * 64)
    b = add(bo, "x two", scope="group", file="b.json", sha256="2" * 64)
    tidy.review(Tidier({"merges": [merge([a, b])], "conflicts": []}), bo,
                log_dir=tmp_path / "log")
    new = bo.accept_merge(bo.merge_drafts()[0]["draft_id"])
    merged = ann.get(new)
    assert merged.scope == "group" and merged.author == "bo"
    assert [(s["merged"], s["author"]) for s in merged.sources[:2]] == [(a, "ann"), (b, "bo")]
    assert "holder" not in merged.sources[0]
    assert {s["holder"] for s in merged.sources[2:]} == {"ann", "bo"}
    assert [e.id for e in ann.entries()] == [new]
    assert ann.merge_drafts() == []  # the proposals were bo's own


def test_cli_stats_tidy_drafts_and_accept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab import cli

    monkeypatch.setenv("TARLAB_MEMORY_DIR", str(tmp_path / "mem"))
    mem = Memory()
    a, b = add(mem, "x one"), add(mem, "x two")
    mem.note_use([a], "shown", tmp_path)
    model = Tidier({"merges": [merge([a, b])], "conflicts": [{"ids": [a, b], "what": "differ"}]})
    monkeypatch.setattr(projects.registry, "build", lambda: {"main": model})
    monkeypatch.setattr(projects.registry, "main_executor", lambda _: "main")
    assert cli.main(["memory", "stats"]) == 0
    out = capsys.readouterr().out
    assert f"[{a}]" in out and "2 entries; 1 never shown" in out
    assert cli.main(["memory", "tidy"]) == 0
    out = capsys.readouterr().out
    assert "1 merges proposed, 1 contradictions" in out and f"merges: {a}, {b}" in out
    assert f"contradiction between {a}, {b}: differ" in out
    [draft] = mem.merge_drafts()
    assert cli.main(["memory", "drafts"]) == 0
    assert draft["draft_id"] in capsys.readouterr().out
    assert cli.main(["memory", "accept", draft["draft_id"]]) == 0
    assert "Stored as m" in capsys.readouterr().out
    assert cli.main(["memory", "list"]) == 0
    assert a not in capsys.readouterr().out
    assert cli.main(["memory", "list", "--all"]) == 0
    assert a in capsys.readouterr().out
    assert cli.main(["memory", "reject", draft["draft_id"]]) == 1  # no longer pending


# ---- a memory too large to hand over whole -------------------------------------------------

def test_a_large_memory_is_searched_with_the_works_keywords_in_both_languages(
        tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    wanted = mem.add("failure", "长时域想象没有提升样本效率", "想象步长从 15 加到 50 没有用",
                     {"title": "旧课题"}, (), ["想象步长"]).id
    for n in range(85):
        mem.add("lesson", f"note {n} on horizon tuning", f"unrelated detail {n}",
                {"title": "filler"})
    assert mem.large()
    query = "imagination horizon for world models"
    assert wanted not in {e.id for e in mem.candidates(query)}  # no shared words
    assert wanted in {e.id for e in mem.candidates(query, also="想象步长 世界模型")}

    class Model:
        def __init__(self, fail: bool = False) -> None:
            self.fail, self.schemas = fail, list[Any]()

        def ask(self, prompt: str, schema: dict[str, Any], **_: Any
                ) -> tuple[dict[str, Any], Usage]:
            self.schemas.append(schema)
            if schema is recall.EXPAND_SCHEMA:
                if self.fail:
                    raise RuntimeError("quota")
                keys = [line.split('"')[1] for line in prompt.splitlines()
                        if line.startswith("<work key=")]
                return {"queries": [{"key": k, "keywords": ["想象步长", "world model"]}
                                    for k in keys]}, Usage(4, 0, 2)
            listed = wanted in prompt
            if schema is recall.PICK_SCHEMA:
                return {"picks": [{"id": wanted, "why": "same idea"}] if listed else []
                        }, Usage(10, 0, 1)
            keys = [line.split('"')[1] for line in prompt.splitlines()
                    if line.startswith("<work key=")]
            return {"queries": [{"key": k, "picks": [{"id": wanted, "why": "same idea"}]
                                 if listed else []} for k in keys]}, Usage(10, 0, 1)

    model = Model()
    got = recall.pick(model, mem, query, 5, cwd=tmp_path, log_dir=tmp_path)
    assert [e.id for e in got.entries] == [wanted] and got.usage.total_tokens == 17
    assert got.record()["expanded"] == "想象步长 world model"
    assert model.schemas == [recall.EXPAND_SCHEMA, recall.PICK_SCHEMA]
    many, usage = recall.pick_many(model, mem, {"o1": query, "o2": "note 3"}, 5,
                                   cwd=tmp_path, log_dir=tmp_path)
    assert [e.id for e in many["o1"].entries] == [wanted] and usage.total_tokens == 17
    # When the keywords cannot be had, the work's own words are searched, as before.
    plain = recall.pick(Model(fail=True), mem, query, 5, cwd=tmp_path, log_dir=tmp_path)
    assert plain.entries == [] and plain.error == "" and "expanded" not in plain.record()
    # A small memory is handed over whole: no extra call.
    small = Memory(tmp_path / "small")
    eid = small.add("lesson", "想象步长", "x", {"title": "p"}).id
    quiet = Model()
    recall.pick(quiet, small, query, 5, cwd=tmp_path, log_dir=tmp_path)
    assert quiet.schemas == [recall.PICK_SCHEMA] and eid
