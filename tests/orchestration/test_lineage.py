"""Projects that continue earlier projects (requirements §4): what a parent hands down, what
the ledger and the agents are told, and the graph of a group's projects."""

import json
from pathlib import Path

import pytest

from tar_lab.agents.main_agent import MainAgent
from tar_lab.agents.roles import render_prompt
from tar_lab.core import disclosure
from tar_lab.core.ledger import Ledger
from tar_lab.core.workorder import WorkResult
from tar_lab.memory.store import Memory
from tar_lab.orchestration import lineage, projects
from tar_lab.orchestration.kernel import Kernel, Project
from tar_lab.orchestration.lab import Lab

from .test_kernel import FakeExecutor
from .test_lab import FakeModel, approve_topic, decision, make_lab, order


def old_project(tmp_path: Path, name: str = "old") -> Lab:
    lab, _ = make_lab(tmp_path / name, FakeModel([decision([order()]), decision()]),
                      [WorkResult("done", "GRU overfit the layouts")])
    lab.step()
    lab.step()
    ws = lab.kernel.project.workspace
    for rel, text in (("reports/topic.md", "# Topic\nlong horizons"),
                      ("src/model.py", "W = 1\n"), ("results/base/metrics.json", '{"acc": 0.6}'),
                      ("paper/refs.bib", "@article{a}"), (".env", "KEY=sk-secret-value"),
                      ("inputs/from_grandparent.md", "older"),
                      ("checkpoints/last.pt", "weights"), ("data/big.bin", "x" * (2 << 20))):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text)
    lab.ledger.append("project.suspended", None, {"reason": "no GPU"})
    return lab


def new_lab(root: Path, model: FakeModel, memory: Memory | None = None) -> Lab:
    projects.init_project(root)
    project = Project(root)
    return Lab(Kernel(project, Ledger(project.ledger_path),
                      {"fake": FakeExecutor([WorkResult("done", "ok")])}),
               MainAgent(model, project.root),
               tiers={"high": "fake", "medium": "fake", "low": "fake"}, threaded=False,
               memory=memory)


def test_a_parent_hands_down_its_summary_and_readable_files_with_hashes(tmp_path: Path) -> None:
    old = old_project(tmp_path)
    mem = Memory(tmp_path / "mem")
    mem.add("failure", "GRU overfit", "layouts memorised",
            {"title": "p", "root": str(old.kernel.project.root)})
    root = tmp_path / "new"
    lab = new_lab(root, FakeModel([decision([order("designer")]), decision()]), mem)
    dirs, records = projects.inherit_parents(root, [old.kernel.project.root], mem)
    [rec] = records
    assert dirs == ["inputs/parents/proj"] == [rec["dir"]]
    base = root / "workspace/inputs/parents/proj"
    summary = (base / "summary.md").read_text()
    assert summary.startswith("# Parent project") and "GRU overfit the layouts" in summary
    assert "no GPU" in summary and "layouts memorised" in summary  # its memory entries too
    manifest = json.loads((base / "manifest.json").read_text())
    copied = {f["path"]: f for f in manifest["files"]}
    assert {"reports/topic.md", "src/model.py", "results/base/metrics.json",
            "paper/refs.bib"} <= set(copied)
    assert (base / "workspace/src/model.py").read_text() == "W = 1\n"
    assert len(copied["src/model.py"]["sha256"]) == 64
    assert next(iter(copied)).startswith("reports/")  # what matters most comes first
    skipped = {s["path"]: s["why"] for s in manifest["skipped"]}
    assert skipped == {".env": "may hold credentials", "data/big.bin": "larger than 1 MB"}
    assert not (base / "workspace/.env").exists() and not (base / "workspace/inputs").exists()
    assert not (base / "workspace/checkpoints").exists()
    assert rec["files"] == len(copied) and rec["skipped"] == 2 and rec["status"] == "suspended"
    assert rec["title"] == "Tiny world model" and len(rec["manifest_sha256"]) == 64

    charter = lab.start("continue it", ask=lambda q: "", confirm=lambda c: True, inputs=dirs)
    assert charter is not None
    lab.derive(records)
    lab.derive(records)  # the same parents again: recorded once
    assert len(lab._events("project.derived")) == 1 and lab.parents() == records
    assert projects.project_json(lab)["parents"] == records
    # The main agent and every worker are told what inherited material is and is not.
    context = lab.context(charter)
    assert "## Parent projects" in context and "`inputs/parents/proj/`: Tiny world model" in context
    assert "earlier results, not this project's" in context
    approve_topic(lab)
    lab.step()
    [state] = lab.ledger.orders().values()
    assert "never edit `inputs/`" in state.order.params["parents"]
    assert "## Parent projects" in render_prompt(state.order)
    data = disclosure.collect(lab.ledger.events(), lab.ledger.orders(), lambda n: {},
                              lab.kernel.project.workspace)
    assert data["checks"]["parent_projects"][0]["root"] == str(old.kernel.project.root)
    assert "continues the earlier project" in disclosure.render(data, charter, "generic", "en")
    assert "延续自早先的项目" in disclosure.render(data, charter, "generic", "zh")


def test_a_project_without_parents_is_told_nothing(tmp_path: Path) -> None:
    lab, _ = make_lab(tmp_path, FakeModel([decision([order()]), decision()]),
                      [WorkResult("done", "ok")])
    lab.step()
    charter = lab.charter()
    assert charter is not None and "Parent projects" not in lab.context(charter)
    assert lab.parents() == [] and "parents" not in next(
        iter(lab.ledger.orders().values())).order.params


def test_bad_parents_are_refused(tmp_path: Path) -> None:
    old = old_project(tmp_path)
    root = tmp_path / "new"
    new_lab(root, FakeModel())
    with pytest.raises(ValueError, match="not a project"):
        projects.inherit_parents(root, [tmp_path / "nowhere"])
    with pytest.raises(ValueError, match="its own parent"):
        projects.inherit_parents(root, [root])
    # A cycle: the old project cannot continue one of its own descendants.
    child = new_lab(root, FakeModel())
    _, records = projects.inherit_parents(root, [old.kernel.project.root])
    child.derive(records)
    with pytest.raises(ValueError, match="already descends"):
        projects.inherit_parents(old.kernel.project.root, [root])
    with pytest.raises(ValueError, match="not a project"):
        projects.create(tmp_path / "third", "idea", parents=[tmp_path / "nowhere"])
    assert not (tmp_path / "third").exists()  # refused before anything was created


def test_the_graph_lists_children_under_each_parent(tmp_path: Path,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab import cli

    group = tmp_path / "projects"
    a = old_project(group, "a").kernel.project.root
    b = old_project(group, "b").kernel.project.root

    def child(name: str, parents: list[Path]) -> Path:
        root = group / name
        lab = new_lab(root, FakeModel())
        lab.submit_idea(f"idea of {name}")
        _, records = projects.inherit_parents(root, parents)
        lab.derive(records)
        return Project(root).root

    c = child("c", [a, b])
    d = child("d", [c])
    assert [p["root"] for p in lineage.ancestors(d)] == [str(c), str(a), str(b)]
    nodes = projects.lineage([group])
    by_root = {n["root"]: n for n in nodes}
    assert set(by_root) == {str(a), str(b), str(c), str(d)}
    assert by_root[str(c)]["parents"] == [str(a), str(b)] and by_root[str(c)]["status"] == "intake"
    assert by_root[str(c)]["title"] == "idea of c" and by_root[str(a)]["status"] == "suspended"
    text = lineage.render(nodes)
    lines = text.splitlines()
    at = {root: next(i for i, line in enumerate(lines) if line.rstrip().endswith(str(root)))
          for root in (a, c, d)}
    assert lines[at[a]].startswith("- ") and lines[at[c]].startswith("  - ")
    assert "1 more parent" in lines[at[c]] and lines[at[d]].startswith("    - ")
    assert text.count(f"{c}\n") == 2  # under each of its two parents

    # One project is enough: its ancestors are followed; a parent that is gone is named.
    assert {n["root"] for n in projects.lineage([d])} == {str(a), str(b), str(c), str(d)}
    import shutil
    shutil.rmtree(b)
    gone = {n["root"]: n for n in projects.lineage([d])}[str(b)]
    assert gone["status"] == "missing"
    assert cli.main(["lineage", str(d)]) == 0
    out = capsys.readouterr().out
    assert "[missing]" in out and "idea of d" in out
    assert cli.main(["lineage", str(tmp_path / "nowhere")]) == 1
    assert cli.main(["lineage", str(d), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["root"]
