"""The reproducibility package (``tarlab repro``): what is packed, verifying it, and running
the protocol's command again to compare the final numbers."""

import json
from pathlib import Path

import pytest

from tar_lab.core.workorder import WorkResult
from tar_lab.orchestration import repro

from .test_lab import FakeModel, decision, make_lab, order

EVAL = '''import json, pathlib, sys
w = float(pathlib.Path("src/weights.txt").read_text())
out = pathlib.Path("results/final/o1"); out.mkdir(parents=True, exist_ok=True)
(out / "metrics.json").write_text(json.dumps({"acc": w * 0.5, "per_seed": [w, w + 1], "ok": True}))
(out / "notes.txt").write_text("done")
'''


def project(tmp_path: Path) -> Path:
    lab, _ = make_lab(tmp_path, FakeModel([decision([order()]), decision()]),
                      [WorkResult("done", "evaluated")])
    lab.step()
    lab.step()
    ws = lab.kernel.project.workspace
    for rel, text in (("eval/final/protocol.md", "Run once:\n\n    python3 eval/final/eval.py\n"),
                      ("eval/final/eval.py", EVAL), ("eval/final/frozen.txt", "src/weights.txt\n"),
                      ("src/weights.txt", "1.5"), ("requirements.txt", "numpy==2.0\n"),
                      ("results/final/o1/metrics.json",
                       json.dumps({"acc": 0.75, "per_seed": [1.5, 2.5], "ok": True})),
                      ("results/final/o1/notes.txt", "done"), ("paper/main.tex", "x"),
                      (".env", "KEY=sk-secret"), ("data/big.bin", "x" * (3 << 20)),
                      ("inputs/parents/old/summary.md", "s"),
                      ("inputs/parents/old/workspace/src/a.py", "old code")):
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text)
    seq = lab.ledger.append("eval.sealed", "o1", {"files": {"src/weights.txt": "h"},
                                                  "rerun": False}).seq
    lab.ledger.append("eval.verified", "o1", {"seal_seq": seq, "changed": [], "rerun": False,
                                              "order_status": "done"})
    lab.ledger.close()
    return lab.kernel.project.root


def test_pack_copies_the_workspace_with_hashes_and_names_what_it_leaves_out(
        tmp_path: Path) -> None:
    root = project(tmp_path)
    out = tmp_path / "pack"
    manifest = repro.pack(root, out, max_file_mb=1)
    paths = {f["path"] for f in manifest["files"]}
    assert {"eval/final/protocol.md", "eval/final/eval.py", "src/weights.txt",
            "results/final/o1/metrics.json", "paper/main.tex", "requirements.txt",
            "inputs/parents/old/summary.md"} <= paths
    assert ".env" not in paths and "inputs/parents/old/workspace/src/a.py" not in paths
    left = {f["path"]: f for f in manifest["left_out"]}
    assert left[".env"]["why"] == "may hold credentials" and "sha256" not in left[".env"]
    assert left["data/big.bin"]["why"] == "larger than 1 MB" and len(left["data/big.bin"]["sha256"]) == 64
    assert manifest["project"] == "Tiny world model" and manifest["environment_files"] == [
        "requirements.txt"]
    [run] = manifest["sealed_final_evaluations"]
    assert run["order"] == "o1" and run["changed_during_the_run"] == [] and run["ended"] == "done"
    assert manifest["final_results"] == ["results/final/o1/metrics.json",
                                         "results/final/o1/notes.txt"]
    assert not (out / "ledger.sqlite").exists()  # the ledger holds conversations
    readme = (out / "REPRODUCE.md").read_text()
    assert "python3 eval/final/eval.py" in readme and "sealed files unchanged" in readme
    assert "data/big.bin" in readme and "cannot show" in readme
    with pytest.raises(ValueError, match="not empty"):
        repro.pack(root, out)
    with pytest.raises(ValueError, match="outside the project"):
        repro.pack(root, root / "workspace" / "pack")
    with pytest.raises(ValueError, match="not a project"):
        repro.pack(tmp_path / "nowhere", tmp_path / "p2")


def test_verify_finds_changed_missing_and_extra_files(tmp_path: Path) -> None:
    out = tmp_path / "pack"
    repro.pack(project(tmp_path), out)
    assert repro.verify(out)["ok"]
    (out / "workspace/src/weights.txt").write_text("9")
    (out / "workspace/paper/main.tex").unlink()
    (out / "workspace/extra.py").write_text("x")
    found = repro.verify(out)
    assert not found["ok"] and found["changed"] == ["src/weights.txt"]
    assert found["missing"] == ["paper/main.tex"] and found["extra"] == ["extra.py"]
    with pytest.raises(ValueError, match="does not match"):
        repro.rerun(out, tmp_path / "work", "python3 eval/final/eval.py")
    with pytest.raises(ValueError, match="not a reproducibility package"):
        repro.verify(tmp_path / "nowhere")


def test_rerun_runs_only_the_protocols_command_and_compares_the_numbers(tmp_path: Path) -> None:
    out = tmp_path / "pack"
    repro.pack(project(tmp_path), out)
    with pytest.raises(ValueError, match="not in the packaged protocol"):
        repro.rerun(out, tmp_path / "w0", "rm -rf /")
    same = repro.rerun(out, tmp_path / "w1", "python3  eval/final/eval.py")
    assert same["returncode"] == 0 and same["match"] and same["numbers_compared"] == 3
    assert same["differences"] == [] and same["sealed_files_changed_by_the_rerun"] == []
    assert (out / "workspace/results/final/o1/metrics.json").is_file()  # the package is untouched
    with pytest.raises(ValueError, match="not empty"):
        repro.rerun(out, tmp_path / "w1", "python3 eval/final/eval.py")

    # Packaged numbers that the code does not give are reported, number by number.
    other = tmp_path / "pack2"
    root2 = project(tmp_path / "second")
    (root2 / "workspace/results/final/o1/metrics.json").write_text(
        json.dumps({"acc": 0.9, "per_seed": [1.5, 2.5], "ok": True}))
    (root2 / "workspace/results/final/o1/extra.json").write_text("{}")
    repro.pack(root2, other)
    off = repro.rerun(other, tmp_path / "w2", "python3 eval/final/eval.py")
    assert not off["match"] and off["missing_in_rerun"] == ["o1/extra.json"]
    assert off["differences"] == [{"file": "o1/metrics.json", "key": "acc", "original": 0.9,
                                   "rerun": 0.75}]
    failing = repro.rerun(other, tmp_path / "w3", "python3 eval/final/eval.py", rtol=0.5)
    assert failing["differences"] == []  # within a loose tolerance


def test_compare_handles_text_files_nan_and_empty_results(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    assert not repro.compare(a, b)["match"]  # nothing to compare is not a match
    (a / "m.json").write_text('{"x": NaN, "s": "text", "n": [1, {"y": 2}]}')
    (b / "m.json").write_text('{"x": NaN, "s": "other", "n": [1, {"y": 2.0000000001}]}')
    (a / "log.txt").write_text("one")
    (b / "log.txt").write_text("two")
    (b / "new.json").write_text("{}")
    got = repro.compare(a, b)
    assert got["numbers_compared"] == 3 and got["differences"] == []
    assert got["files_that_differ_but_are_not_json"] == ["log.txt"] and not got["match"]
    assert got["new_in_rerun"] == ["new.json"]


def test_cli_pack_verify_rerun(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab import cli

    root, out = project(tmp_path), tmp_path / "pack"
    assert cli.main(["repro", "pack", str(root), str(out)]) == 0
    assert "Packed" in capsys.readouterr().out
    assert cli.main(["repro", "verify", str(out)]) == 0
    assert cli.main(["repro", "rerun", str(out), str(tmp_path / "w"), "--command",
                     "python3 eval/final/eval.py"]) == 0
    assert "The final numbers are reproduced." in capsys.readouterr().out
    assert cli.main(["repro", "rerun", str(out), str(tmp_path / "w9"), "--command", "ls"]) == 1
    (out / "workspace/src/weights.txt").write_text("2")
    assert cli.main(["repro", "verify", str(out)]) == 1
    assert "changed: src/weights.txt" in capsys.readouterr().out
