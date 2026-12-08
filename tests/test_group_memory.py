"""A research group's shared memory (requirements §10): each member's own entries beside the
group's, sharing entry by entry, who may delete, the group's profile, and the briefing for a
newcomer."""

import json
from pathlib import Path
from typing import Any

import pytest

from tar_lab.core.workorder import Usage, WorkResult
from tar_lab.memory import onboard, recall
from tar_lab.memory.store import Memory
from tests.orchestration.test_lab import FakeModel, decision, make_lab


def member(tmp_path: Path, name: str) -> Memory:
    return Memory(tmp_path / name, group=tmp_path / "group", user=name)


def add(memory: Memory, title: str, kind: str = "failure", scope: str = "private") -> str:
    return memory.add(kind, title, f"details of {title}", {"title": "old project"},
                      [{"file": "results/a.json", "sha256": "0" * 64}], scope=scope).id


def test_private_entries_stay_with_their_author_and_shared_ones_reach_the_group(
        tmp_path: Path) -> None:
    ann, bo = member(tmp_path, "ann"), member(tmp_path, "bo")
    own = add(ann, "扩散世界模型在 8 GB 上训不动")
    assert [e.id for e in ann.entries()] == [own] and bo.entries() == []
    with pytest.raises(KeyError):
        bo.get(own)

    shared = ann.share(own)
    assert shared.scope == "group" and shared.author == "ann" and shared.shared
    assert shared.sources[0]["holder"] == "ann"  # the files stay with ann
    assert not (tmp_path / "ann" / f"{own}.json").exists()
    assert (tmp_path / "group" / f"{own}.json").is_file()
    assert [e.id for e in ann.entries()] == [own] == [e.id for e in bo.entries()]
    assert bo.search("扩散世界模型", 5)[0].id == own
    assert "group, by ann" in bo.get(own).line()
    with pytest.raises(ValueError, match="already"):
        ann.share(own)

    direct = add(bo, "MiniGrid 基线配置", "config", scope="group")
    assert {e.id: e.author for e in ann.entries()} == {own: "ann", direct: "bo"}


def test_only_the_author_deletes_or_withdraws_but_anyone_marks_stale(tmp_path: Path) -> None:
    ann, bo = member(tmp_path, "ann"), member(tmp_path, "bo")
    eid = add(ann, "long horizon imagination did not help", scope="group")
    with pytest.raises(ValueError, match="shared by ann"):
        bo.delete(eid)
    with pytest.raises(ValueError, match="shared by ann"):
        bo.unshare(eid)
    stale = bo.retire(eid, "works with a learned horizon (bo, 2027)")
    assert stale.status == "stale" and stale.stale_by == "bo" and stale.scope == "group"
    assert "STALE by bo" in ann.get(eid).line()

    back = ann.unshare(eid)
    assert back.scope == "private" and bo.entries() == []
    assert ann.get(eid).status == "stale"
    ann.share(eid)
    ann.delete(eid)
    assert ann.entries() == [] == bo.entries()


def test_without_a_group_everything_is_as_before(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem", user="ann")
    assert mem.group is None
    eid = add(mem, "x")
    assert mem.get(eid).scope == "private" and mem.get(eid).author == "ann"
    with pytest.raises(ValueError, match="TARLAB_GROUP_MEMORY_DIR"):
        mem.share(eid)
    with pytest.raises(ValueError, match="TARLAB_GROUP_MEMORY_DIR"):
        add(mem, "y", scope="group")
    assert [e.id for e in mem.entries()] == [eid]
    # A group directory that is the user's own directory is no group.
    assert Memory(tmp_path / "mem", group=tmp_path / "mem").group is None
    # Entries written before authors existed still read, and anyone may delete them.
    old = tmp_path / "group" / "m0123456789.json"
    old.parent.mkdir()
    old.write_text(json.dumps({"id": "m0123456789", "kind": "lesson", "title": "t",
                               "text": "x", "project": {}}))
    bo = member(tmp_path, "bo")
    assert bo.get("m0123456789").scope == "group" and bo.problems == []
    bo.delete("m0123456789")


def test_group_profile_reaches_the_agents_after_the_users_own(tmp_path: Path) -> None:
    ann = member(tmp_path, "ann")
    assert ann.profiles() == ""
    ann.set_profile("- 我的方向：世界模型")
    assert ann.profiles() == "- 我的方向：世界模型"  # no group profile: unchanged
    ann.set_profile("- 组里的资源：两台 4090", "group")
    bo = member(tmp_path, "bo")
    assert bo.profile() == "" and bo.group_profile() == "- 组里的资源：两台 4090"
    assert ann.profiles().index("我的方向") < ann.profiles().index("research group's profile")
    model = FakeModel([decision()])
    lab, _ = make_lab(tmp_path / "p", model, [WorkResult("done", "ok")], memory=ann)
    intake = next(p for p in model.prompts if "intake questions" in p)
    assert "我的方向" in intake and "两台 4090" in intake
    assert "两台 4090" in lab._events("memory.profile")[-1].payload["text"]


def test_drafts_can_be_stored_for_the_group(tmp_path: Path) -> None:
    ann = member(tmp_path, "ann")
    import_id = ann.record_import("text", [{"path": "/x/n.md", "label": "n.md", "sha256": "1" * 64}],
                                  [], [{"kind": "lesson", "title": "t", "text": "x", "tags": [],
                                        "evidence": []}], "notes for me", title="notes",
                                  paths=["/x"])
    eid = ann.accept_import(f"{import_id}-1", scope="group")
    got = member(tmp_path, "bo").get(eid)
    assert got.scope == "group" and got.author == "ann" and got.origin == "user"
    assert all(s["holder"] == "ann" for s in got.sources)
    assert not (tmp_path / "group" / "imports").exists()  # the snapshot stays private
    assert ann.accept_import(f"{import_id}-profile", scope="group") == "profile"
    assert "notes for me" in ann.profile() and ann.group_profile() == ""

    model = FakeModel([decision()])
    lab, _ = make_lab(tmp_path / "p", model, [WorkResult("done", "ok")], memory=ann)
    [draft] = lab._record_drafts([{"kind": "failure", "title": "f", "text": "why",
                                   "tags": [], "evidence": []}], None)
    shared = lab.accept_memory(draft, scope="group")
    assert member(tmp_path, "bo").get(shared).author == "ann"
    accepted = lab._events("memory.accepted")[-1].payload
    assert accepted["scope"] == "group" and accepted["author"] == "ann"


class Writer:
    """Picks every entry it is shown, then writes the briefing ``sections`` say."""

    def __init__(self, sections: dict[str, Any] | None) -> None:
        self.sections, self.prompts = sections, list[str]()

    def ask(self, prompt: str, schema: dict[str, Any], **_: Any) -> tuple[dict[str, Any], Usage]:
        self.prompts.append(prompt)
        if schema is recall.PICK_SCHEMA:
            ids = [line[3:line.index("]")] for line in prompt.splitlines()
                   if line.startswith("- [m")]
            return {"picks": [{"id": i, "why": "on this direction"} for i in ids]}, Usage(5, 0, 1)
        assert schema is onboard.SCHEMA
        if self.sections is None:
            raise RuntimeError("quota")
        return {**{s: [] for s in onboard.SECTIONS}, **self.sections}, Usage(20, 0, 9)


def test_briefing_keeps_only_statements_that_name_given_entries(tmp_path: Path) -> None:
    ann, bo = member(tmp_path, "ann"), member(tmp_path, "bo")
    failed = add(ann, "扩散世界模型在 8 GB 上训不动", scope="group")
    base = add(ann, "MiniGrid 基线配置", "config", scope="group")
    mine = add(ann, "ann 自己的草稿想法")  # private: bo's briefing must not see it
    ann.retire(base, "换了新版本环境")
    model = Writer({
        "abandoned": [{"text": "扩散世界模型显存不够，已放弃。", "ids": [f"[{failed}]"]},
                      {"text": "Transformer 世界模型也不行。", "ids": []},
                      {"text": "别人说过不行。", "ids": ["m00000000"]}],
        "reusable": [{"text": "MiniGrid 配置可以复用，但已过时。", "ids": [base, base]}]})
    pack = onboard.write(model, bo, "轻量世界模型", log_dir=tmp_path / "log")
    assert mine not in "".join(model.prompts)
    assert "relevant because: on this direction" in model.prompts[-1]
    assert f"- 扩散世界模型显存不够，已放弃。 [{failed}]" in pack.text
    assert f"[{base}]" in pack.text and "Transformer" not in pack.text
    assert "别人说过" not in pack.text and pack.dropped == 2
    assert "## 放弃过的方向和原因" in pack.text and "## 做过什么" not in pack.text
    assert "作者: ann" in pack.text and "已过时: 换了新版本环境" in pack.text
    assert {e.id for e in pack.entries} == {failed, base} and pack.usage.total_tokens == 35

    english = onboard.write(model, bo, "world models", language="English",
                            log_dir=tmp_path / "log")
    assert "## What was given up, and why" in english.text and "author: ann" in english.text


def test_briefing_lists_the_entries_when_the_model_fails_and_says_so_when_empty(
        tmp_path: Path) -> None:
    bo = member(tmp_path, "bo")
    empty = onboard.write(Writer({}), bo, "世界模型", log_dir=tmp_path / "log")
    assert "没有和这个方向相关的条目" in empty.text and empty.entries == []
    eid = add(bo, "世界模型的想象步长", scope="group")
    failed = onboard.write(Writer(None), bo, "世界模型", log_dir=tmp_path / "log")
    assert "quota" in failed.error and eid in failed.text and "按原样列出" in failed.text
    offline = onboard.write(None, bo, "世界模型 想象步长", log_dir=tmp_path / "log")
    assert eid in offline.text and offline.error == "no model"
    nothing = onboard.write(Writer({"worked_on": [{"text": "编的", "ids": []}]}), bo, "世界模型",
                            log_dir=tmp_path / "log")
    assert nothing.entries == [] and nothing.dropped == 1 and "没有" in nothing.text


def test_cli_share_unshare_group_profile_and_accept_share(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab.cli import main

    monkeypatch.setenv("TARLAB_MEMORY_DIR", str(tmp_path / "ann"))
    monkeypatch.setenv("TARLAB_GROUP_MEMORY_DIR", str(tmp_path / "group"))
    monkeypatch.setenv("TARLAB_USER", "ann")
    ann = Memory()
    assert ann.group == tmp_path / "group" and ann.user == "ann"
    eid = add(ann, "x")
    assert main(["memory", "share", eid]) == 0
    assert "group, by ann" in capsys.readouterr().out
    monkeypatch.setenv("TARLAB_USER", "bo")
    assert main(["memory", "unshare", eid]) == 1
    assert main(["memory", "delete", eid]) == 1
    assert "shared by ann" in capsys.readouterr().err
    monkeypatch.setenv("TARLAB_USER", "ann")
    assert main(["memory", "unshare", eid]) == 0
    profile = tmp_path / "g.md"
    profile.write_text("- 组里的方向：具身智能")
    assert main(["memory", "profile", "--group", "--set", str(profile)]) == 0
    capsys.readouterr()
    assert main(["memory", "profile", "--group"]) == 0
    assert "具身智能" in capsys.readouterr().out
    import_id = ann.record_import("text", [], [], [{"kind": "lesson", "title": "t", "text": "x",
                                                    "tags": [], "evidence": []}], "",
                                  title="notes", paths=["/x"])
    assert main(["memory", "accept", f"{import_id}-1", "--share"]) == 0
    assert str(tmp_path / "group") in capsys.readouterr().out
    monkeypatch.delenv("TARLAB_GROUP_MEMORY_DIR")
    assert main(["memory", "share", eid]) == 1
    assert "TARLAB_GROUP_MEMORY_DIR" in capsys.readouterr().err


def test_absorbing_another_memory_keeps_ids_and_adds_nothing_twice(tmp_path: Path) -> None:
    ann, bo = Memory(tmp_path / "ann", user="ann"), Memory(tmp_path / "bo", user="bo")
    a1, a2 = add(ann, "扩散世界模型在 8 GB 上训不动"), add(ann, "MiniGrid 基线配置", "config")
    ann.retire(a2, "换了新版本环境")
    ann.set_profile("- ann 的画像")
    b1 = add(bo, "bo 自己的条目")
    got = bo.absorb(tmp_path / "ann")
    assert sorted(got["added"]) == sorted([a1, a2]) and got["same"] == got["differs"] == []
    taken = bo.get(a2)
    assert taken.author == "ann" and taken.status == "stale" and taken.scope == "private"
    assert taken.created == ann.get(a2).created and bo.profile() == ""  # entries only
    second = bo.absorb(tmp_path / "ann")
    assert sorted(second["same"]) == sorted([a1, a2]) and second["added"] == []
    # The same id with other content: ours is kept and the difference reported.
    ann.retire(a1, "后来在 24 GB 上跑通了")
    again = bo.absorb(tmp_path / "ann")
    assert again["differs"] == [a1] and bo.get(a1).status == "active"
    assert {e.id for e in bo.entries()} == {a1, a2, b1}

    export = tmp_path / "ann.jsonl"
    export.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in ann.export())
                      + "not json\n" + json.dumps({"id": "x", "kind": "lesson", "title": "t",
                                                    "text": "x"}) + "\n")
    cy = Memory(tmp_path / "cy", group=tmp_path / "group", user="cy")
    got = cy.absorb(export, "group")
    assert len(got["added"]) == 2 and len(got["skipped"]) == 2
    shared = Memory(tmp_path / "dee", group=tmp_path / "group", user="dee").get(a1)
    assert shared.scope == "group" and shared.author == "ann"  # the author stays
    with pytest.raises(ValueError, match="is this memory"):
        cy.absorb(tmp_path / "group")
    with pytest.raises(ValueError, match="not a memory directory"):
        cy.absorb(tmp_path / "nowhere")
