from pathlib import Path

import pytest

from tar_lab.evolution import patches
from tests.orchestration.test_lab import FakeModel, decision, make_lab


@pytest.mark.parametrize("answer,auto,change", [(patches.YES, False, ""), (patches.NO, False, ""),
                                                (patches.YES, True, ""), (patches.YES, False, "edit"),
                                                (patches.YES, False, "bad import")])
def test_pi_patch_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                           answer: str, auto: bool, change: str) -> None:
    root = tmp_path / "install"
    package = root / "tar_lab"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    source = package / "example.py"
    source.write_text("value = 1\n")
    proposal = {"kind": "platform_patch", "point": "none", "text": "Install tested fix?",
                "evidence": "fix.patch", "options": [], "default": ""}
    model = FakeModel([decision(ask=[proposal]), decision()])
    lab, _ = make_lab(tmp_path, model)
    monkeypatch.setattr(patches, "INSTALL", root)
    path = lab.kernel.project.workspace / "fix.patch"
    replacement = "import missing_test_dependency" if change == "bad import" else "value = 2"
    path.write_text("diff --git a/tar_lab/example.py b/tar_lab/example.py\n"
                    "--- a/tar_lab/example.py\n+++ b/tar_lab/example.py\n"
                    f"@@ -1 +1 @@\n-value = 1\n+{replacement}\n")
    lab.step()
    [qid] = lab.questions()
    q = lab.questions()[qid].payload
    assert q["default"] == patches.NO and q["patch"]["sha256"] in q["text"]
    assert source.read_text() == "value = 1\n"
    path.write_text("workspace file replaced after review")
    if change == "edit":
        source.write_text("local = True\n")
    lab.reply(qid, answer, auto=auto)
    lab.step()
    patches.handle_replies(lab.ledger)
    installed = answer == patches.YES and not auto and not change
    assert len(lab._events("maintenance.verified")) == int(installed)
    assert bool(lab._events("maintenance.failed")) == bool(change)
    expected = "local = True" if change == "edit" else "value = 2" if installed else "value = 1"
    assert source.read_text() == expected + "\n"


def test_plain_reply_cannot_authorize_platform_install(tmp_path: Path) -> None:
    lab, _ = make_lab(tmp_path, FakeModel([]))
    lab.ledger.append("user.question", None, {"qid": "q1", "kind": "question"})
    lab.ledger.append("user.reply", None, {"qid": "q1", "answer": patches.YES, "auto": False})
    with pytest.raises(ValueError, match="one reviewed patch proposal"):
        patches.apply_approved(lab.ledger, "q1", tmp_path)
    assert not lab._events("maintenance.installing")


def test_patch_cannot_target_other_project_files(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "fix.patch").write_text("--- /dev/null\n+++ b/remote.toml\n@@ -0,0 +1 @@\n+data\n")
    with pytest.raises(ValueError, match="Python source path"):
        patches.prepare(tmp_path, "fix.patch", tmp_path)


@pytest.mark.parametrize("wrong_reference", [False, True])
def test_dispatch_reviewed_binding_to_prior_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                   wrong_reference: bool) -> None:
    lab, _ = make_lab(tmp_path, FakeModel([]))
    ledger = lab.ledger
    root = tmp_path / "install"
    root.mkdir()
    monkeypatch.setattr(patches, "INSTALL", root)
    project = lab.kernel.project
    (project.workspace / "legacy.patch").write_text(
        "--- /dev/null\n+++ b/tests/feature.py\n@@ -0,0 +1 @@\n+enabled = True\n")
    receipt = patches.prepare(project.root, "legacy.patch")
    q = ledger.append("user.question", None, {"qid": "legacy", "kind": "approval"})
    answer = ledger.append("user.reply", None, {"qid": "legacy", "answer": "yes", "auto": False})
    ledger.append("maintenance.bound", None, {
        "qid": "legacy", "purpose": "platform_patch", "approved_answer": "yes",
        "question_seq": q.seq, "reply_seq": answer.seq + int(wrong_reference), "patch": receipt})
    patches.handle_replies(ledger)
    patches.handle_replies(ledger)
    assert (root / "tests/feature.py").exists() is not wrong_reference
    assert len(lab._events("maintenance.verified")) == int(not wrong_reference)
    assert len(lab._events("maintenance.failed")) == int(wrong_reference)


def test_reload_receipt_reaches_pi(tmp_path: Path) -> None:
    lab, _ = make_lab(tmp_path, FakeModel([]))
    charter = lab.charter()
    assert charter is not None
    lab.ledger.append("maintenance.reloaded", None, {"qid": "q1", "sha256": "abc123"})
    assert "maintenance.reloaded q1: abc123" in lab.context(charter)
