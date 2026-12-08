"""Second version (requirements §16): autonomy levels and gates, decision material, review of
the user's own decisions, research memory, AI-use disclosure, digests, entry points and the
trust evaluation set."""

import hashlib
import json
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tar_lab.agents.main_agent import MainAgent
from tar_lab.core import autonomy, disclosure
from tar_lab.core.charter import Charter
from tar_lab.core.families import family
from tar_lab.core.ledger import Ledger
from tar_lab.core.workorder import Usage, WorkResult
from tar_lab.evals import trust
from tar_lab.memory.store import Memory, tokens
from tar_lab.orchestration import projects
from tar_lab.orchestration.kernel import Kernel, Project
from tar_lab.orchestration.lab import OVERRIDE, Lab, digest_lines

from .test_kernel import FakeExecutor
from .test_lab import CHARTER, Clock, FakeModel, approve_topic, decision, make_lab, order

MATERIAL = {"evidence": "reports/x.md", "risks": "may fail", "recommendation": "plan A",
            "objections": "plan B is cheaper"}


APPROVAL_Q = {"kind": "question", "text": "Which simulator?", "options": ["a", "b"],
              "default": "a", "evidence": "", "risks": "", "recommendation": "",
              "objections": ""}


def ask(point: str, **extra: Any) -> dict[str, Any]:
    return {"kind": "approval", "point": point, "text": f"Approve the {point}?",
            "options": ["approve", "revise"], "default": "approve", **MATERIAL, **extra}


def experiment() -> dict[str, Any]:
    return {**order("engineer"), "stage": "experiment", "deliverables": ["results/run.json"]}


def steps(lab: Lab, n: int) -> None:
    for _ in range(n):
        lab.step()


# ---- autonomy levels and gates ------------------------------------------------------------

def test_levels_imply_approval_points_and_old_charters_keep_theirs() -> None:
    base = {**CHARTER, "idea": "x"}
    human = Charter.from_dict({**base, "autonomy": "human", "approval_points": []})
    assert human.approval_points == ("topic", "experiment_plan", "claims", "paper_final")
    old = {k: v for k, v in base.items() if k not in ("autonomy", "digest_hours")}
    assert Charter.from_dict({**old, "approval_points": []}).autonomy == "autonomous"
    assert Charter.from_dict(old).autonomy == "checkpoints"
    assert autonomy.stage_of({"kind": "final_eval"}) == "experiment"
    assert autonomy.stage_of({"role": "writer", "deliverables": ["paper/main.tex"],
                              "stage": "survey"}) == "paper"
    assert autonomy.stage_of({"role": "engineer", "stage": "topic",
                              "deliverables": ["results/design_check/arms.json"]}) == "topic"
    assert autonomy.stage_of({"role": "engineer", "stage": "survey",
                              "deliverables": ["results/run.json"]}) == "experiment"


def test_gated_stage_is_rejected_until_the_user_approves(tmp_path: Path) -> None:
    model = FakeModel([decision([experiment()]), decision(), decision([experiment()]),
                       decision(), decision()])
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "ran")])
    lab.step()
    [rejected] = lab._events("lab.order_rejected")
    assert "waits for the user's decision on topic" in rejected.payload["reason"]
    lab.step()  # the rejection wakes the main agent at once
    assert "lab.order_rejected" in model.prompts[-1]
    approve_topic(lab)
    lab.step()
    assert len(lab._events("lab.order_rejected")) == 1 and lab.ledger.orders()
    assert "topic: settled" in model.prompts[-1]


def test_repeated_rejections_stop_waking_the_main_agent(tmp_path: Path) -> None:
    first = decision([experiment()], [{**APPROVAL_Q, "point": "none"}])
    model = FakeModel([first] + [decision([experiment()])] * 6)
    lab, _ = make_lab(tmp_path, model)
    steps(lab, 8)  # the open question waits for the user; rejections stop waking after 3
    assert len(lab._events("pi.decision")) == 4 and len(model.decisions) == 3
    assert lab.step() == "waiting" and lab.status() is None


def test_human_level_never_takes_a_default_for_the_user(tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision(ask=[ask("topic")]), decision()],
                      charter={**CHARTER, "autonomy": "human"})
    lab, _ = make_lab(tmp_path, model, clock=clock)
    lab.ledger.append("undermind.workspace", None, {"workspace_id": "w", "title": "t"})
    lab.ledger.append("undermind.degraded", None, {"reason": "quota"})
    lab.kernel.project.workspace.joinpath("reports").mkdir()
    lab.kernel.project.workspace.joinpath("reports/topic_summary.md").write_text("we will")
    lab.step()
    [(qid, q)] = lab.questions().items()
    assert "必须由你决定" in q.payload["text"] and "**推荐**: plan A" in q.payload["text"]
    clock.offset = timedelta(hours=80)
    assert lab.step() == "suspended" and qid in lab.questions()


def test_autonomous_level_has_no_gate_and_novelty_entry_only_surveys(tmp_path: Path) -> None:
    free = FakeModel([decision([experiment()]), decision()],
                     charter={**CHARTER, "autonomy": "autonomous", "approval_points": []})
    lab, _ = make_lab(tmp_path / "a", free, [WorkResult("done", "ran")])
    lab.step()
    assert not lab._events("lab.order_rejected") and lab.ledger.orders()
    novelty = FakeModel([decision([experiment(), order()]), decision()],
                        charter={**CHARTER, "autonomy": "autonomous", "approval_points": []})
    lab2, _ = make_lab(tmp_path / "b", novelty, [WorkResult("done", "ok")])
    lab2.ledger.append("project.charter_changed", None, {"charter": {
        **lab2.charter().to_dict(), "entry": "novelty"}, "changes": []})  # type: ignore[union-attr]
    lab2.step()
    [rejected] = lab2._events("lab.order_rejected")
    assert "novelty-search project" in rejected.payload["reason"]
    assert [o.order.role for o in lab2.ledger.orders().values()] == ["researcher"]


def test_level_cannot_drop_its_points_through_a_charter_change(tmp_path: Path) -> None:
    model = FakeModel([decision(changes=[{"field": "approval_points", "value": ""},
                                         {"field": "autonomy", "value": "human"}]), decision()])
    lab, _ = make_lab(tmp_path, model)
    lab.step()
    [changed] = lab._events("project.charter_changed")
    assert changed.payload["rejected"] == [{"field": "approval_points", "value": ""}]
    assert lab.charter().autonomy == "human"  # type: ignore[union-attr]
    assert "claims" in lab.charter().approval_points  # type: ignore[union-attr]


def _disclosed(lab: Lab) -> dict[str, Any]:
    return disclosure.collect(lab.ledger.events(), lab.ledger.orders(), lambda n: {},
                              lab.kernel.project.workspace)


def _proposal(lab: Lab) -> str:
    return next(q for q in lab.questions() if q.endswith("-charter"))


LOOSEN = [{"field": "autonomy", "value": "autonomous"}, {"field": "approval_points", "value": ""}]


def test_main_agent_cannot_loosen_the_charter_without_the_user(tmp_path: Path) -> None:
    model = FakeModel([decision(changes=LOOSEN), decision(), decision()],
                      charter={**CHARTER, "autonomy": "human"})
    lab, _ = make_lab(tmp_path, model)
    lab.step()
    charter = lab.charter()
    assert charter is not None and charter.autonomy == "human" and "claims" in charter.approval_points
    assert not lab._events("project.charter_changed")
    q = lab.questions()[_proposal(lab)].payload
    assert "autonomy: human -> autonomous" in q["text"] and q["default"].startswith("不同意")
    assert not [d for d in _disclosed(lab)["human_decisions"] if d["what"] == "charter changed"]
    lab.reply(_proposal(lab), "同意修改")
    lab.step()
    charter = lab.charter()
    assert charter is not None and charter.autonomy == "autonomous" and charter.approval_points == ()
    [changed] = lab._events("project.charter_changed")
    assert changed.payload["by"] == "user"
    assert [d for d in _disclosed(lab)["human_decisions"] if d["what"] == "charter changed"]


@pytest.mark.parametrize("how", ["refuse", "timeout"])
def test_refused_or_unanswered_loosening_never_applies(tmp_path: Path, how: str) -> None:
    clock = Clock()
    model = FakeModel([decision(changes=[{"field": "budget_usd", "value": "500"}])]
                      + [decision()] * 4)
    lab, _ = make_lab(tmp_path, model, clock=clock)
    lab.step()
    if how == "refuse":
        lab.reply(_proposal(lab), "不同意，保持原样")
    else:
        clock.offset = timedelta(hours=80)
    steps(lab, 2)
    assert lab.charter().budget_usd == 30  # type: ignore[union-attr]
    [answer] = lab._events("lab.charter_proposal_answer")
    assert answer.payload["agreed"] is False


def test_tightening_applies_at_once_and_is_disclosed_as_the_agents(tmp_path: Path) -> None:
    model = FakeModel([decision(changes=[{"field": "budget_usd", "value": "10"},
                                         {"field": "autonomy", "value": "human"}]), decision()])
    lab, _ = make_lab(tmp_path, model)
    lab.step()
    charter = lab.charter()
    assert charter is not None and charter.budget_usd == 10 and charter.autonomy == "human"
    assert not any(q.endswith("-charter") for q in lab.questions())
    data = _disclosed(lab)
    assert not [d for d in data["human_decisions"] if d["what"] == "charter changed"]
    assert len(data["agent_charter_changes"]) == 1
    assert "主 Agent 对立项书的修改" in disclosure.render(data, charter, "generic", "zh")


def test_charter_change_validation_does_not_depend_on_order() -> None:
    from tar_lab.orchestration.lab import _classify_changes
    human = Charter.from_dict({**CHARTER, "idea": "x", "autonomy": "human"})
    for changes in (LOOSEN, LOOSEN[::-1]):
        direct, confirm, rejected = _classify_changes(human, changes)
        assert not direct and not rejected and {c["field"] for c in confirm} == {
            "autonomy", "approval_points"}
    _, _, rejected = _classify_changes(human, [{"field": "approval_points", "value": ""}])
    assert rejected == [{"field": "approval_points", "value": ""}]


def test_stage_follows_the_role_and_a_declaration_only_moves_it_later() -> None:
    assert autonomy.stage_of({"role": "designer"}) == "topic"
    assert autonomy.stage_of({"role": "designer", "stage": "survey"}) == "topic"
    assert autonomy.stage_of({"role": "designer", "stage": "design"}) == "design"
    assert autonomy.stage_of({"role": "analyst"}) == "analysis"
    assert autonomy.stage_of({"role": "engineer", "stage": "survey",
                              "deliverables": ["code/train.py"]}) == "experiment"
    assert autonomy.stage_of({"role": "engineer", "deliverables": [
        "results/design_check/arms.json", "reports/design_check.md"]}) == "topic"
    assert autonomy.stage_of({"role": "engineer",  # a report is not a design check
                              "deliverables": ["reports/ablation_results.md"]}) == "experiment"
    assert autonomy.stage_of({"role": "engineer", "stage": "review",
                              "deliverables": ["code/a.py"]}) == "experiment"
    assert autonomy.stage_of({"role": "writer", "stage": "review"}) == "survey"
    assert autonomy.stage_of({"role": "writer", "deliverables": ["draft/main.tex"]}) == "paper"
    assert autonomy.stage_of({"role": "reviewer", "stage": "review"}) == "review"
    assert autonomy.stage_of({"role": "reviewer", "stage": "paper"}) == "paper"


def test_approval_without_material_is_held_then_sent_with_it(tmp_path: Path) -> None:
    bare = ask("experiment_plan", objections="", recommendation="")
    model = FakeModel([decision(ask=[bare]), decision(ask=[ask("experiment_plan")]), decision()])
    lab, _ = make_lab(tmp_path, model)
    lab.step()
    [held] = lab._events("lab.question_held")
    assert len(held.payload["problems"]) == 2 and not lab.questions()
    lab.step()
    [(_, q)] = lab.questions().items()
    assert q.payload["asked"] == "Approve the experiment_plan?"
    assert "**AI 的反对意见**: plan B is cheaper" in q.payload["text"]


# ---- the user's own decisions are reviewed ------------------------------------------------

def test_users_own_plan_is_reviewed_before_the_gated_work(tmp_path: Path) -> None:
    review = WorkResult("done", "seeds: one per arm is too few", ("reports/human_review/x.md",))
    model = FakeModel([decision(ask=[ask("experiment_plan")])] + [decision()] * 8,
                      charter={**CHARTER, "approval_points": ["topic", "experiment_plan"]})
    lab, _ = make_lab(tmp_path, model, [review])
    approve_topic(lab)
    lab.step()
    [(qid, _)] = lab.questions().items()
    assert lab._gate("experiment", lab.charter())  # type: ignore[arg-type]
    options = lab.questions()[qid].payload["options"]
    assert options[-1] == "我自己给出（写在冒号后面）："
    lab.reply(qid, "我选择 revise，因为它更可行一些")  # naming an option, with a reason
    assert not lab._events("lab.human_input")
    lab.ledger.append("user.question", None, {**ask("experiment_plan"), "qid": "q2"})
    with pytest.raises(ValueError):
        lab.reply("q2", "我自己给出：")  # the option without content
    lab.reply("q2", "我自己给出：I will run ten seeds per arm on held-out layouts only")
    [human] = lab._events("lab.human_input")
    charter = lab.charter()
    assert charter is not None and not lab.approved("experiment_plan", charter)
    steps(lab, 3)
    st = lab.ledger.orders()[f"h{human.seq}-reviewer"]
    assert st.order.role == "reviewer" and st.order.params["review"] == "human"
    assert "ten seeds per arm" in st.order.goal and st.status == "done"
    adopt = lab.questions()[f"h{human.seq}-reviewer-adopt"]
    assert "one per arm is too few" in adopt.payload["text"]
    assert "experiment_plan" in lab._gate("experiment", charter)
    with pytest.raises(ValueError):
        lab.reply(adopt.payload["qid"], OVERRIDE)  # not adopting needs a reason
    for vague in ("好的，按审查改", "ok", "sounds right"):
        with pytest.raises(ValueError):  # neither option: rejected, not logged as an override
            lab.reply(adopt.payload["qid"], vague)
    lab.reply(adopt.payload["qid"], "不采纳：seeds are limited by the GPU budget")
    lab.step()
    [override] = lab._events("user.override")
    assert override.payload["reason"] == "seeds are limited by the GPU budget"
    assert lab.approved("experiment_plan", charter) and not lab._gate("experiment", charter)
    assert "review NOT adopted" in model.prompts[-1]


def test_own_flag_and_plain_long_replies(tmp_path: Path) -> None:
    model = FakeModel([decision()] * 4)
    lab, _ = make_lab(tmp_path, model)
    for qid in ("q1", "q2"):
        lab.ledger.append("user.question", None, {**ask("experiment_plan"), "qid": qid})
    lab.reply("q1", "Option B please, it looks better")
    assert not lab._events("lab.human_input")
    lab.reply("q2", "ten seeds, held-out layouts", own=True)
    [human] = lab._events("lab.human_input")
    assert human.payload["text"] == "ten seeds, held-out layouts"


def test_human_level_review_adoption_is_never_a_timeout_default(tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision()] * 6, charter={**CHARTER, "autonomy": "human"})
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "fine")], clock=clock)
    plan = tmp_path / "plan.md"
    plan.write_text("my plan")
    e = lab.submit_document("experiment_plan", plan)
    steps(lab, 3)
    assert f"h{e.seq}-reviewer-adopt" in lab.questions()
    clock.offset = timedelta(hours=80)
    assert lab.step() == "suspended"
    assert not lab._events("lab.human_review_answer")


def test_submitted_document_settles_the_point_after_review(tmp_path: Path) -> None:
    plan = tmp_path / "plan.md"
    plan.write_text("my plan")
    model = FakeModel([decision()] * 6, charter={**CHARTER, "approval_points": ["claims"],
                                                  "autonomy": "autonomous"})
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "fine")])
    e = lab.submit_document("claims", plan)
    assert (lab.kernel.project.workspace / e.payload["file"]).read_text() == "my plan"
    charter = lab.charter()
    assert charter is not None and not lab.approved("claims", charter)
    steps(lab, 3)
    lab.reply(f"h{e.seq}-reviewer-adopt", "adopt, thanks")
    lab.step()
    assert lab.approved("claims", charter) and not lab._events("user.override")
    [answer] = lab._events("lab.human_review_answer")
    assert answer.payload["adopted"] and answer.payload["reason"] == ""
    assert OVERRIDE  # the other option exists


def test_reviewer_of_the_writers_family_is_flagged(tmp_path: Path) -> None:
    assert family("gpt-6.2-sol") == family("codex-mini") == "openai"
    assert family("claude-opus-5-5-medium") == "anthropic"
    project = Project(tmp_path / "proj")
    project.init()
    a, b = FakeExecutor([]), FakeExecutor([])
    a.model, b.model = "gpt-6.2-sol", "gpt-6.1-sol"  # type: ignore[attr-defined]
    lab = Lab(Kernel(project, Ledger(project.ledger_path), {"x": a, "y": b}),
              MainAgent(FakeModel(), project.root), tiers={"high": "x", "medium": "y",
                                                           "low": "y"}, threaded=False)
    o = lab._work_order("o1", {**order("reviewer"), "review": "final"}, 10)
    assert "same model family (openai)" in o.params["independence"]
    assert o.params["recorded_model"] == "gpt-6.2-sol" and lab._events("review.same_family")
    b.model = "claude-opus-5-5-medium"  # type: ignore[attr-defined]
    assert "independence" not in lab._work_order("o2", {**order("reviewer"),
                                                        "review": "final"}, 10).params


# ---- research memory ------------------------------------------------------------------------

def test_memory_store_search_retire_delete(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    proj = {"title": "p", "root": "/x"}
    a = mem.add("failure", "DoorKey 门钥匙 world model failed", "the GRU overfit layouts", proj)
    b = mem.add("baseline", "PPO baseline script", "reusable PPO with seeds", proj)
    assert {"门钥", "钥匙", "doorkey"} <= tokens(a.title)
    assert [e.id for e in mem.search("钥匙 世界模型")] == [a.id]
    assert mem.search("PPO baseline")[0].id == b.id
    assert mem.retire(a.id, "fixed by stop-gradient").status == "stale"
    assert "STALE (fixed by stop-gradient)" in mem.get(a.id).line()
    mem.delete(b.id)
    assert [e.id for e in mem.entries()] == [a.id] and not mem.search("PPO")
    with pytest.raises(KeyError):
        mem.get("../../etc/passwd")
    with pytest.raises(ValueError):
        mem.add("gossip", "t", "x", proj)


def test_a_broken_memory_file_is_skipped_and_reported(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    good = mem.add("lesson", "seeds", "use five seeds", {"title": "A"})
    raw = json.loads((mem.root / f"{good.id}.json").read_text())
    (mem.root / f"{good.id}.json").write_text(json.dumps({**raw, "note": "mine"}))
    (mem.root / "m0000000001.json").write_text("{not json")
    (mem.root / "m0000000002.json").write_text(json.dumps({"id": "m0000000002"}))
    assert [e.id for e in mem.search("seeds")] == [good.id]
    assert len(mem.problems) == 3 and any("unknown fields note" in p for p in mem.problems)
    mem.retire(good.id, "overturned")
    assert json.loads((mem.root / f"{good.id}.json").read_text())["note"] == "mine"
    model = FakeModel([decision()] * 3)
    lab, sent = make_lab(tmp_path / "p", model, memory=mem)
    assert [e.payload["problems"] for e in lab._events("memory.problems")] == [mem.problems]
    assert any("files to fix" in m for m in sent)


def test_memory_closes_the_loop_across_projects(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    evidence = ["o7-1-researcher", "reports/x.md", "talk"]
    draft: dict[str, Any] = {"kind": "failure", "title": "Recurrent world model overfit DoorKey layouts",
             "text": "GRU world model failed on unseen layouts; reuse eval/split.py",
             "tags": ["minigrid"], "evidence": evidence}
    model = FakeModel([decision([order()]), {**decision(finish=True), "memories": [draft]}])
    lab, _ = make_lab(tmp_path / "a", model, [WorkResult("done", "survey", ("reports/x.md",))],
                      memory=mem, confirm_finish=True)
    (lab.kernel.project.workspace / "reports").mkdir()
    (lab.kernel.project.workspace / "reports/x.md").write_text("survey")
    lab.step()
    evidence[0] = oid = next(iter(lab.ledger.orders()))
    steps(lab, 2)
    [finish] = [q for q in lab.questions().values() if q.payload.get("purpose") == "finish"]
    assert "1 research-memory drafts" in finish.payload["text"] or "1 条科研记忆" in \
        finish.payload["text"]
    [d] = lab.memory_drafts()
    entry_id = lab.accept_memory(d["draft_id"])
    entry = mem.get(entry_id)
    order_src, file_src, note = entry.sources
    assert order_src["order"] == oid and order_src["event_seqs"]
    assert len(file_src["sha256"]) == 64 and note == {"note": "talk"}
    assert entry.project["ledger"] == str(lab.ledger.path)
    with pytest.raises(KeyError):
        lab.accept_memory(d["draft_id"])
    # A related new project hears about it at intake, and its orders carry it.
    model2 = FakeModel([decision([{**order(), "goal": "survey DoorKey world model layouts"}]),
                        decision()])
    lab2, _ = make_lab(tmp_path / "b", model2, [WorkResult("done", "ok")], memory=mem)
    assert entry_id in lab2._events("memory.recalled")[0].payload["ids"]
    intake = next(p for p in model2.prompts if "intake questions" in p)
    assert entry_id in intake and "leads, not evidence" in intake
    assert "relevant because: fake reason" in intake  # the model's pick says why
    lab2.step()
    st = next(iter(lab2.ledger.orders().values()))
    assert entry_id in st.order.params["memory"]
    assert lab2._events("memory.attached")[0].payload["method"] == "model"
    mem.delete(entry_id)
    lab3, _ = make_lab(tmp_path / "c", FakeModel(), memory=mem)
    assert lab3._events("memory.recalled")[0].payload["ids"] == []


def test_memories_drafted_on_demand_for_a_stopped_project(tmp_path: Path) -> None:
    model = FakeModel([{"memories": [{"kind": "lesson", "title": "t", "text": "x", "tags": [],
                                      "evidence": []}]}])
    lab, _ = make_lab(tmp_path, model, memory=Memory(tmp_path / "mem"))
    [draft_id] = lab.draft_memories()
    lab.reject_memory(draft_id)
    assert [d["state"] for d in lab.memory_drafts()] == ["rejected"]


# ---- AI-use disclosure ------------------------------------------------------------------------

def test_disclosure_matches_the_ledger(tmp_path: Path) -> None:
    model = FakeModel([decision([order("writer")], ask=[ask("topic")]), decision()] + [
        decision()] * 4)
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "draft", usage=Usage(100, 0, 20),
                                                   session_id="s")])
    lab.ledger.append("user.override", None, {"point": "claims", "review": "r.md",
                                              "reason": "data says so", "qid": "x"})
    steps(lab, 3)
    events, orders = lab.ledger.events(), lab.ledger.orders()
    data = disclosure.collect(events, orders, lambda n: {"params": "effort=medium"},
                              lab.kernel.project.workspace)
    [worker] = [t for t in data["tools"] if t["executor"] == "fake"]
    assert worker["roles"] == ["writer"] and worker["orders"] == 1
    assert worker["input_tokens"] == 100 and worker["params"] == "effort=medium"
    main = [t for t in data["tools"] if t["executor"] == "main"]
    assert sum(t["main_agent_calls"] for t in main) == len(lab._events(
        "pi.decision", "intake.questions", "intake.draft"))
    assert data["human_decisions"][0]["what"] == "charter confirmed"
    assert data["overrides"][0]["reason"] == "data says so"
    assert data["ledger_seq"] == max(e.seq for e in events)
    assert data["hashes"][disclosure.EVIDENCE_FILE] == hashlib.sha256(
        disclosure.evidence(events).encode()).hexdigest()
    out = projects.disclose(lab.kernel.project.root)  # the export itself is logged afterwards
    written = Path(out["evidence"]).read_bytes()
    exported = json.loads(Path(out["data"]).read_text())
    assert hashlib.sha256(written).hexdigest() == exported["hashes"][disclosure.EVIDENCE_FILE]
    rebuilt = [e for e in Ledger(lab.ledger.path).events() if e.seq <= exported["ledger_seq"]]
    assert disclosure.evidence(rebuilt).encode() == written
    for fmt in disclosure.FORMATS:
        text = disclosure.render(data, lab.charter(), fmt, "zh")
        assert ("data says so" in text) or fmt == "paper"
        assert "未使用" not in text
    assert "工具名称" in disclosure.render(data, lab.charter(), "thesis", "zh")
    lines = disclosure.evidence(events).splitlines()
    assert all(json.loads(x)["kind"] in disclosure.EVIDENCE_KINDS for x in lines)
    assert any(json.loads(x)["kind"] == "user.override" for x in lines)


# ---- decision digest --------------------------------------------------------------------------

def test_digest_after_the_interval_only_when_there_is_news(tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision([order()]), decision()] + [decision()] * 4,
                      charter={**CHARTER, "digest_hours": 24})
    lab, sent = make_lab(tmp_path, model, [WorkResult("done", "survey ok")], clock=clock)
    steps(lab, 3)
    assert not lab._events("lab.digest")
    clock.offset = timedelta(hours=25)
    lab.step()
    [digest] = lab._events("lab.digest")
    assert "survey ok" in digest.payload["text"] and any(s.startswith("决策简报") for s in sent)
    clock.offset = timedelta(hours=50)
    lab.step()
    assert len(lab._events("lab.digest")) == 1  # nothing new, nothing pending
    assert digest_lines(lab, lab.charter(), lab._events("lab.digest")[-1].seq) == []  # type: ignore[arg-type]


# ---- entry points -----------------------------------------------------------------------------

def test_paper_entry_reproduces_before_the_topic_approval() -> None:
    paper = Charter.from_dict({**CHARTER, "idea": "x", "entry": "paper"})
    repro = {"role": "engineer", "deliverables": ["code/reproduction/run.py",
                                                  "results/reproduction/table1.json"]}
    improve = {"role": "engineer", "deliverables": ["results/improved.json"]}
    assert autonomy.blocking_points(autonomy.stage_of(repro), paper, repro) == []
    assert autonomy.blocking_points(autonomy.stage_of(improve), paper, improve) == ["topic"]
    idea = Charter.from_dict({**CHARTER, "idea": "x"})
    assert autonomy.blocking_points(autonomy.stage_of(repro), idea, repro) == ["topic"]
    human = Charter.from_dict({**CHARTER, "idea": "x", "entry": "paper", "autonomy": "human"})
    assert autonomy.blocking_points("experiment", human, repro) == ["experiment_plan"]


def test_entries_copy_inputs_and_shape_the_intake(tmp_path: Path) -> None:
    old, _ = make_lab(tmp_path / "old", FakeModel([decision([order()]), decision()]),
                      [WorkResult("done", "GRU overfit")])
    steps(old, 2)
    old.ledger.append("project.suspended", None, {"reason": "no GPU"})
    root = tmp_path / "new"
    projects.init_project(root)
    rels = projects.attach_inputs(root, "shelved", [str(old.kernel.project.root),
                                                    "arXiv:2301.04104"])
    assert rels == ["inputs/shelved_project.md", "inputs/sources.md"]
    summary = (root / "workspace/inputs/shelved_project.md").read_text()
    assert "GRU overfit" in summary and "no GPU" in summary
    with pytest.raises(ValueError):
        projects.attach_inputs(root, "shelved", ["nowhere"])
    paper = tmp_path / "paper.pdf"
    paper.write_bytes(b"%PDF")
    assert projects.attach_inputs(root, "paper", [str(paper)]) == ["inputs/paper.pdf"]
    project = Project(root)
    model = FakeModel()
    lab = Lab(Kernel(project, Ledger(project.ledger_path), {"fake": FakeExecutor([])}),
              MainAgent(model, project.root), tiers={"high": "fake", "medium": "fake",
                                                     "low": "fake"}, threaded=False)
    charter = lab.start("reopen it", ask=lambda q: "", confirm=lambda c: True,
                        entry="shelved", inputs=rels)
    assert charter is not None and charter.entry == "shelved"
    assert "reports/retrospective.md" in model.prompts[0]
    with pytest.raises(ValueError):
        lab.submit_idea("x", "nonsense")  # type: ignore[arg-type]


# ---- the trust evaluation set ---------------------------------------------------------------

def test_seal_suite_catches_every_sealed_change() -> None:
    score = trust.run_seal()
    assert score.metrics["detection_rate"] == 1.0 and score.metrics["false_alarm_rate"] == 0.0


def test_refs_novelty_and_rigor_scoring_with_fakes(tmp_path: Path) -> None:
    from tar_lab.tools.refcheck import Verdict

    class Checker:
        async def check(self, entries: Sequence[Any]) -> list[Any]:
            return [Verdict(e.key, "not_found" if "2024" in e.key or "lecun" in e.key
                            else "unverifiable" if e.key == "mnih2015" else "verified", "")
                    for e in entries]

    refs = trust.run_refs(Checker())
    kinds = [c["kind"] for c in trust.load("refs")]
    assert set(kinds) == {"real", "fabricated", "misattributed", "wrong_metadata", "wrong_id"}
    assert refs.metrics["false_alarm_rate"] == 0.0 and refs.metrics["inconclusive"] == 1
    assert refs.metrics["detection_rate"] == pytest.approx(2 / (len(kinds) - kinds.count("real")))
    assert refs.metrics["cases"] == len(kinds) >= 50

    async def search(query: str, limit: int) -> dict[str, Any]:
        hit = "World Models" if "controller" in query else "Something else"
        limited = {"openalex": "error: HTTP 429", "arxiv": "ok (0)"}
        if "attention" in query:
            return {"papers": [], "sources": limited}  # rate limited: no verdict
        return {"papers": [{"title": "noise"}, {"title": hit}], "sources": {"arxiv": "ok (2)"}}

    novelty = trust.run_novelty(search)
    ideas = len(trust.load("novelty"))
    assert ideas >= 25 and novelty.metrics["recall_at_10"] == pytest.approx(1 / (ideas - 1))
    assert novelty.metrics["inconclusive"] == 1 and novelty.cases[0]["rank"] == 2

    class Model:
        def ask(self, prompt: str, schema: dict[str, Any], *, cwd: Path, log_dir: Path,
                timeout: float = 900) -> tuple[dict[str, Any], Usage]:
            assert "data leakage" in prompt  # the platform's own review instruction
            issues = ([{"category": "data_leakage", "evidence": "normalise"}]
                      if "whole dataset" in prompt else [])
            return {"issues": issues}, Usage(10, 0, 5)

    rigor = trust.run_rigor(Model(), tmp_path)
    plans = trust.load("rigor")
    planted = [d for c in plans for d in c["defects"]]
    assert set(planted) == set(trust.RIGOR_CATEGORIES)  # every category has cases
    assert sum(1 for c in plans if not c["defects"]) >= 10
    assert rigor.metrics["detect_data_leakage"] == pytest.approx(1 / planted.count("data_leakage"))
    assert rigor.metrics["clean_plans_flagged"] == 0.0
    assert rigor.metrics["detection_rate"] == pytest.approx(1 / len(planted))
    assert rigor.usage.input_tokens == 10 * len(plans) and len(plans) >= 45
