"""The programmatic interface and the event-driven intake (requirements §15 C4)."""

import json
from pathlib import Path
from typing import Any

import pytest

from tar_lab.agents.main_agent import MainAgent
from tar_lab.core.ledger import Ledger
from tar_lab.integrations.cli_agents import codex, devin
from tar_lab.orchestration import projects
from tar_lab.orchestration.kernel import Kernel, Project
from tar_lab.orchestration.lab import Lab
from tests.fake_openai import KEY, FakeOpenAI, call, message, secret_free, write_config

from .test_kernel import FakeExecutor
from .test_lab import CHARTER, FakeModel, decision

QUESTIONS = {"questions": [
    {"key": "budget", "text": "Budget?", "options": ["$5", "$10"], "default": "$5"},
    {"key": "venue", "text": "Venue?", "options": ["workshop", "IJCAI 2027"],
     "default": "workshop"}]}


def _lab(tmp_path: Path, model: FakeModel) -> Lab:
    project = Project(tmp_path / "proj")
    project.init()

    class Quiet:
        def notify(self, subject: str, body: str) -> None:
            pass

    return Lab(Kernel(project, Ledger(project.ledger_path), {"fake": FakeExecutor([])}),
               MainAgent(model, project.root), Quiet(),
               {"high": "fake", "medium": "fake", "low": "fake"}, threaded=False)


def test_intake_runs_step_by_step_and_survives_a_restart(tmp_path: Path) -> None:
    model = FakeModel()
    lab = _lab(tmp_path, model)
    assert lab.intake().state == "new"
    lab.submit_idea("write a world model paper")
    assert lab.intake().state == "asking" and lab.step() == "working"  # the loop asks
    view = lab.intake()
    assert view.state == "answering"
    assert [q.qid for q in view.open] == ["intake1-1-budget", "intake1-2-compute_location"]
    assert lab.step() == "intake"  # waits for the user, no model call
    # A new Lab on the same ledger (a restarted process) sees the same state.
    again = Lab(lab.kernel, lab.agent, lab.notifier, lab.tiers, threaded=False)
    again.answer_intake("intake1-1-budget", "")  # empty: the default
    assert again.intake().state == "answering"
    again.answer_intake("intake1-2-compute_location", "Use my remote research cluster")
    assert again.intake().state == "drafting"
    assert again.advance_intake().state == "confirming"
    assert "Use my remote research cluster" in model.prompts[-1]
    with pytest.raises(KeyError):
        again.answer_intake("intake1-1-budget", "$100")
    again.reject_charter("please aim lower")
    assert again.intake().state == "drafting"  # feedback: redraft, no new questions
    again.advance_intake()
    charter = again.confirm_charter()
    assert charter.title == CHARTER["title"] and again.status() is None
    assert again._events("intake.answers")[0].payload["answers"][0]["answer"] == "$30"
    assert len(again._events("intake.questions")) == 1 and len(again._events("intake.draft")) == 2


def test_rejecting_without_feedback_asks_again(tmp_path: Path) -> None:
    lab = _lab(tmp_path, FakeModel())
    assert lab.start("idea", ask=lambda q: "", confirm=lambda c: False) is None
    assert lab.intake().state == "asking"
    charter = lab.start("idea", ask=lambda q: "", confirm=lambda c: True)
    assert charter is not None
    assert [q["qid"] for e in lab._events("intake.questions")
            for q in e.payload["questions"]] == [
                  "intake1-1-budget", "intake1-2-compute_location",
                  "intake2-1-budget", "intake2-2-compute_location"]


@pytest.fixture
def api_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeOpenAI:
    """No Codex, no Devin, one API profile behind a fake service; no network lookups."""
    fake = FakeOpenAI([])
    monkeypatch.setenv("TARLAB_MODELS_CONFIG",
                       str(write_config(tmp_path / "models.toml", fake.url)))
    monkeypatch.setenv("FAKE_API_KEY", KEY)
    for name in ("TARLAB_CODEX_BIN", "TARLAB_DEVIN_BIN", "TARLAB_TIERS", "TARLAB_MAIN",
                 "TARLAB_DISPATCHER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(codex, "BUNDLED_CODEX", tmp_path / "missing")
    monkeypatch.setattr(devin, "BUNDLED_DEVIN", tmp_path / "missing")
    monkeypatch.setattr(codex, "find_codex", _missing)
    monkeypatch.setattr(devin, "find_devin", _missing)
    monkeypatch.setattr(projects, "venue_brief", lambda idea, now: "")
    monkeypatch.setattr(projects, "venue_facts", lambda target, now: {"query": target})
    monkeypatch.setattr(projects, "undermind_workspace", lambda lab, c: (None, "offline"))
    return fake


def _missing() -> str:
    raise FileNotFoundError("not installed")


def _content(data: dict[str, Any]) -> dict[str, Any]:
    return message(json.dumps(data))


SURVEY_ORDER = {"role": "researcher", "goal": "Survey world models.",
                "deliverables": ["reports/survey.md"], "acceptance": "survey exists",
                "minutes": 10, "inputs": [], "kind": "work", "task_dir": "", "review": "none",
                "stage": "survey", "compute": "local"}


def test_p0_acceptance_api_model_from_idea_to_first_order(tmp_path: Path,
                                                         api_only: FakeOpenAI) -> None:
    root = tmp_path / "proj"
    report = {"status": "done", "summary": "Survey written.",
              "deliverables": ["reports/survey.md"], "sources": ["arXiv:2301.04104"]}
    api_only.replies = [
        _content(QUESTIONS),
        _content(CHARTER),
        _content(decision([SURVEY_ORDER], message="开始调研")),
        message(tool_calls=[call("write_file", {"path": "reports/survey.md",
                                                "content": "# Survey\n"})]),
        message(tool_calls=[call("submit_report", report, "c2")]),
        _content(decision(message="调研完成")),
    ]
    with api_only.running():
        assert projects.create(root, "帮我完成一篇世界模型的论文")["state"] == "asking"
        view = projects.advance(root)
        assert view["state"] == "answering" and len(view["questions"]) == 3
        question_prompt = api_only.requests[0]["body"]["messages"][0]["content"]
        assert "Local workstation inventory" in question_prompt
        assert "no cloud or rented GPUs" not in question_prompt
        pending = projects.pending(root)
        assert pending["intake"]["state"] == "answering" and pending["questions"] == []
        projects.answer(root, "intake1-1-budget", "$10")
        projects.answer(root, "intake1-2-venue", "")
        compute = view["questions"][2]
        assert compute["key"] == "compute_location" and len(compute["options"]) == 4
        projects.answer(root, compute["qid"], "Use the lab server")
        assert projects.advance(root)["state"] == "confirming"
        assert projects.confirm(root)["charter"]["title"] == CHARTER["title"]
        lab = projects.open_lab(root)
        lab.threaded = False
        assert lab.tiers == {"high": "api", "medium": "api", "low": "api"}
        assert lab.dispatcher is None
        assert lab.step() == "working"   # the main agent dispatches the survey
        assert lab.step() == "working"   # the API executor runs it
        lab.step()                       # the main agent reviews the result
        state = next(iter(lab.ledger.orders().values()))
        assert state.order.executor == "api" and state.status == "done"
        assert (root / "workspace" / "reports" / "survey.md").read_text() == "# Survey\n"
        spend = lab.spend()
        lab.ledger.close()
    assert not api_only.replies  # every scripted reply was used
    status = projects.status(root)
    assert [m["text"] for m in status["conversation"]] == ["开始调研", "调研完成"]
    models = {e["payload"].get("model") for e in projects.events(root)
              if e["kind"] in ("intake.questions", "intake.draft", "pi.decision")}
    assert models == {"fake-model"}
    assert spend.usd > 0 and spend.unpriced == ()
    assert secret_free(root) == []
    json.dumps(status)  # everything the interface returns is JSON


def test_state_stays_in_the_given_directories(tmp_path: Path, api_only: FakeOpenAI,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """§15 C7: with the XDG directories pointed at persistent storage, nothing lands in $HOME."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(tmp_path / "persistent" / var.lower()))
    test_p0_acceptance_api_model_from_idea_to_first_order(tmp_path, api_only)
    assert list(home.rglob("*")) == []


def test_interface_routes_answers_and_rejects_bad_calls(tmp_path: Path,
                                                        api_only: FakeOpenAI) -> None:
    root = tmp_path / "proj"
    api_only.replies = [_content(QUESTIONS), _content(CHARTER), _content(CHARTER)]
    with api_only.running():
        projects.create(root, "idea")
        with pytest.raises(ValueError):
            projects.create(root, "again")
        with pytest.raises(RuntimeError):
            projects.confirm(root)
        projects.advance(root)
        with pytest.raises(KeyError):
            projects.answer(root, "nope", "x")
        for q in projects.intake(root)["questions"]:
            projects.answer(root, q["qid"], "")
        projects.advance(root)
        assert projects.reject(root, "smaller budget")["state"] == "drafting"
        assert projects.advance(root)["feedback"] == ["smaller budget"]
        drafts = [r["body"]["messages"][0]["content"] for r in api_only.requests[1:]]
    assert "smaller budget" in drafts[-1] and "smaller budget" not in drafts[0]
    with pytest.raises(projects.NotAProject):
        projects.status(tmp_path / "nothing")
