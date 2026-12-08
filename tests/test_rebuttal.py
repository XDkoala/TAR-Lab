"""The reply to reviews, checked point by point (requirements §4, the review entry point)."""

import json
from pathlib import Path

import pytest

from tar_lab.agents.main_agent import MainAgent
from tar_lab.core.ledger import Ledger
from tar_lab.orchestration.kernel import Kernel, Project
from tar_lab.orchestration.lab import Lab
from tar_lab.orchestration.notify import ConsoleNotifier
from tar_lab.tools import rebuttal
from tests.orchestration.test_kernel import FakeExecutor
from tests.orchestration.test_lab import Clock, FakeModel, decision

POINTS = [{"id": "R1.1", "reviewer": "R1", "quote": "only one seed", "asks": "experiment"},
          {"id": "R1.2", "reviewer": "R1", "quote": "unclear notation", "asks": "writing"},
          {"id": "R2.1", "reviewer": "R2", "quote": "compare with X", "asks": "experiment"}]
GOOD = """# Response to the reviewers

## R1.1
Status: addressed
Changes: paper/main.tex
Evidence: results/supp/seeds.json
We ran five seeds; the gain is 1.9 points (81.2% vs 79.3%).

## R1.2
Status: clarified
Changes: paper/main.tex
Notation is now defined in Section 2.

## R2.1
Status: declined
X needs labels our setting does not have, so a comparison would not be meaningful; we
say so in the limitations.
"""


def workspace(tmp_path: Path, response: str = GOOD) -> Path:
    ws = tmp_path / "ws"
    (ws / "reports").mkdir(parents=True)
    (ws / "reports" / "review_points.json").write_text(json.dumps(POINTS))
    (ws / "reports" / "review_response.md").write_text(response)
    (ws / "results" / "supp").mkdir(parents=True)
    (ws / "results" / "supp" / "seeds.json").write_text(
        json.dumps({"ours": 0.812, "base": 0.793, "gain": 1.9}))
    for d, text in ((ws / "inputs" / "submitted", "old"), (ws / "paper", "new")):
        d.mkdir(parents=True)
        (d / "main.tex").write_text(text)
    (ws / "paper" / "diff.pdf").write_bytes(b"%PDF")
    return ws


def by_name(ws: Path) -> dict[str, rebuttal.Check]:
    return {c.name: c for c in rebuttal.check(ws)}


def test_a_complete_reply_passes(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    checks = by_name(ws)
    assert {c.status for c in checks.values()} == {"PASS"}, checks
    assert "inputs/submitted" in checks["changes"].summary
    answers = rebuttal.parse_response(GOOD)
    assert answers["R1.1"].evidence == ["results/supp/seeds.json"]
    assert answers["R2.1"].status == "declined" and answers["R2.1"].changes == []
    assert rebuttal.problems(ws) == []


def test_gaps_in_the_reply_are_found(tmp_path: Path) -> None:
    bad = GOOD.replace("Evidence: results/supp/seeds.json\n", "") \
        .replace("Status: clarified", "Status: maybe") \
        .replace("## R2.1", "## R3.1").replace("81.2%", "84.0%")
    ws = workspace(tmp_path, bad)
    (ws / "paper" / "main.tex").write_text("old")  # the revision changed nothing
    checks = by_name(ws)
    assert checks["answered"].details == ["R2.1"]
    assert checks["status"].details == [
        "R1.2: Status `maybe`; one of addressed, partly, declined, clarified"]
    assert checks["evidence"].details == [
        "R1.1: asks for experiment, answered addressed without Evidence"]
    assert len(checks["changes"].details) == 2
    assert checks["unknown"].details == ["R3.1"]
    assert len(rebuttal.problems(ws)) == 4


def test_evidence_must_exist_be_new_and_hold_the_numbers(tmp_path: Path) -> None:
    ws = workspace(tmp_path, GOOD.replace("81.2%", "84.0%")
                   .replace("Evidence: results/supp/seeds.json",
                            "Evidence: results/supp/seeds.json, results/gone.json, inputs/old.json")
                   .replace("so a comparison", "x").replace("labels our setting does not "
                                                            "have, ", "")
                   .replace("would not be meaningful; we\nsay so in the limitations.", ""))
    (ws / "inputs" / "old.json").write_text("{}")
    (ws / "paper" / "diff.pdf").unlink()
    checks = by_name(ws)
    assert checks["files"].details == ["R1.1: Evidence `results/gone.json` not found"]
    assert "earlier result under inputs/" in checks["evidence"].details[0]
    assert checks["numbers"].status == "WARN" and "84.0%" in checks["numbers"].details[0]
    assert "79.3%" not in checks["numbers"].details[0]  # 0.793 in the file
    assert checks["reasons"].details == ["R2.1: declined without a reason"]
    assert checks["diff"].status == "WARN"


def test_missing_files_fail_first(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    assert [c.status for c in rebuttal.check(ws)] == ["FAIL"]
    (ws / "reports").mkdir()
    (ws / "reports" / "review_points.json").write_text('{"id": 1}')
    assert "must be a list" in rebuttal.check(ws)[0].summary
    (ws / "reports" / "review_points.json").write_text(json.dumps(POINTS))
    assert rebuttal.check(ws)[-1].summary == "`reports/review_response.md` is missing"


def test_a_parent_projects_paper_is_the_submitted_version(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    (ws / "inputs" / "parents" / "first" / "paper").mkdir(parents=True)
    (ws / "inputs" / "parents" / "first" / "paper" / "main.tex").write_text("new")
    assert rebuttal.find_submitted(ws) == ws / "inputs" / "parents" / "first" / "paper"
    assert len(by_name(ws)["changes"].details) == 2


def test_finishing_a_review_project_waits_for_a_passing_reply(tmp_path: Path) -> None:
    project = Project(tmp_path / "proj")
    project.init()
    model = FakeModel([decision(finish=True)] * 4)
    lab = Lab(Kernel(project, Ledger(project.ledger_path), {"fake": FakeExecutor([])}),
              MainAgent(model, project.root), ConsoleNotifier(),
              {"high": "fake", "medium": "fake", "low": "fake"}, Clock())
    charter = lab.start("answer the reviews", ask=lambda q: "", confirm=lambda c: True,
                        entry="review")
    assert charter is not None and charter.entry == "review"
    assert lab.step() == "working"
    held = lab._events("lab.question_held")
    assert held[-1].payload["point"] == "review_response"
    assert "review_points.json" in held[-1].payload["problems"][0]
    assert "fails its check" in lab.context(charter)
    lab.step()
    lab.step()  # after two holds the finish question goes out, saying what still fails
    assert len(lab._events("lab.question_held")) == 2
    asked = lab._events("user.question")[-1].payload
    assert asked["purpose"] == "finish" and "review_points.json" in asked["text"]


def test_a_passing_reply_lets_it_finish_at_once(tmp_path: Path,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab import cli

    project = Project(tmp_path / "proj")
    project.init()
    ws = workspace(tmp_path)
    for item in ("reports", "results", "inputs", "paper"):
        (ws / item).rename(project.workspace / item)
    lab = Lab(Kernel(project, Ledger(project.ledger_path), {"fake": FakeExecutor([])}),
              MainAgent(FakeModel([decision(finish=True)]), project.root), ConsoleNotifier(),
              {"high": "fake", "medium": "fake", "low": "fake"}, Clock(), confirm_finish=False)
    lab.start("answer the reviews", ask=lambda q: "", confirm=lambda c: True, entry="review")
    assert cli.main(["rebuttal", "check", str(project.root)]) == 0
    assert "all 3 points answered" in capsys.readouterr().out
    assert lab.step() == "finished"
    (project.workspace / "reports" / "review_response.md").write_text("## R1.1\n")
    assert cli.main(["rebuttal", "check", str(project.workspace)]) == 1
