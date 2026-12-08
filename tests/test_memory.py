"""The research memory as a working part of research (requirements §10): the user's profile,
importing the user's own material, picking entries across languages, recording which
entries shaped a decision, and the memory evaluation."""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tar_lab.core import disclosure
from tar_lab.core.pricing import project_spend
from tar_lab.core.workorder import Usage, WorkResult
from tar_lab.evals import trust
from tar_lab.memory import ingest, recall, tidy
from tar_lab.memory.store import Memory, profile_brief
from tests.orchestration.test_lab import FakeModel, approve_topic, decision, make_lab, order


def entry(memory: Memory, title: str, tags: list[str], kind: str = "failure") -> str:
    return memory.add(kind, title, f"details of {title}", {"title": "old project"}, (),
                      tags).id


# ---- profile ------------------------------------------------------------------------------

def test_profile_reaches_intake_decisions_and_topic_roles_and_each_version_is_recorded(
        tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    mem.set_profile("- 方向：轻量世界模型，8 GB 显存\n- 放弃：扩散世界模型（太慢）")
    model = FakeModel([decision([order("designer"), order("engineer")]), decision()])
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "ok")] * 2, memory=mem)
    intake = next(p for p in model.prompts if "intake questions" in p)
    assert "轻量世界模型" in intake and "research profile" in intake
    [v1] = lab._events("memory.profile")
    assert len(v1.payload["sha256"]) == 64
    approve_topic(lab)
    lab.step()
    assert "轻量世界模型" in model.prompts[-1]  # the decision's state
    orders = {s.order.role: s.order for s in lab.ledger.orders().values()}
    assert "轻量世界模型" in orders["designer"].params["profile"]
    assert "profile" not in orders["engineer"].params
    lab._profile()
    assert len(lab._events("memory.profile")) == 1  # unchanged: not recorded again
    mem.set_profile("- 方向：世界模型 + 规划")
    lab._profile()
    assert len(lab._events("memory.profile")) == 2
    assert profile_brief("") == ""


# ---- recall -------------------------------------------------------------------------------

def test_model_pick_finds_entries_in_another_language_and_falls_back_to_keywords(
        tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    wm = entry(mem, "长时域想象没有提升样本效率", ["想象步长"])
    entry(mem, "LoRA 配置", ["微调"], "config")
    assert mem.search("imagination horizon for world models", 5) == []  # no shared words

    class Picker:
        def ask(self, prompt: str, schema: dict[str, Any], **_: Any
                ) -> tuple[dict[str, Any], Usage]:
            assert schema is recall.PICK_SCHEMA and wm in prompt
            return {"picks": [{"id": f"[{wm}]", "why": "the same idea failed before"},
                              {"id": wm, "why": "duplicate"}, {"id": "m00000000", "why": "?"}]
                    }, Usage(7, 0, 3)

    got = recall.pick(Picker(), mem, "imagination horizon for world models", 5,
                      cwd=tmp_path, log_dir=tmp_path)
    assert [e.id for e in got.entries] == [wm] and got.why == {wm: "the same idea failed before"}
    assert got.method == "model" and got.usage.total_tokens == 10

    class Broken:
        def ask(self, *_: Any, **__: Any) -> tuple[dict[str, Any], Usage]:
            raise RuntimeError("quota")

    fallback = recall.pick(Broken(), mem, "想象步长", 5, cwd=tmp_path, log_dir=tmp_path)
    assert [e.id for e in fallback.entries] == [wm] and fallback.method == "keywords"
    assert "quota" in fallback.error
    assert recall.pick(Picker(), Memory(tmp_path / "empty"), "x", 5, cwd=tmp_path,
                       log_dir=tmp_path).entries == []


def test_orders_of_a_decision_get_their_picks_in_one_call_and_the_spend_counts(
        tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    wm = entry(mem, "world model horizon failure", ["world model"])
    model = FakeModel([decision([order("designer"), order("writer")]), decision()])
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "ok")] * 2, memory=mem)
    approve_topic(lab)
    lab.step()
    [picked] = lab._events("memory.picked")
    seq = picked.payload["decision_seq"]
    assert set(picked.payload["orders"]) == {f"o{seq}-1-designer", f"o{seq}-2-writer"}
    assert all(wm in st.order.params["memory"] for st in lab.ledger.orders().values())
    events = lab.ledger.events()
    def usd(evs: list[Any]) -> float:
        return project_spend(evs, lab.ledger.orders(), lambda _: "gpt-6.2-sol",
                             "gpt-6.2-sol").usd

    with_pick = usd(events)
    without = usd([e for e in events if not e.kind.startswith("memory.")])
    assert with_pick > without  # picking memory is main-agent spend


# ---- the main agent says which entries it used ---------------------------------------------

def test_memory_used_is_recorded_and_disclosed(tmp_path: Path) -> None:
    mem = Memory(tmp_path / "mem")
    wm = entry(mem, "world model horizon failure", ["world model"])
    used = {**decision(), "memory_used": [
        {"id": wm, "how": "kept the horizon at 15 because 50 did not help"},
        {"id": "m99999999", "how": "invented"}]}
    model = FakeModel([used, decision()])
    lab, _ = make_lab(tmp_path, model, memory=mem)
    lab.step()
    lab.step()
    [e] = lab._events("memory.used")
    assert [(u["id"], u["shown"]) for u in e.payload["uses"]] == [(wm, True),
                                                                  ("m99999999", False)]
    data = disclosure.collect(lab.ledger.events(), lab.ledger.orders(), lambda n: {},
                              lab.kernel.project.workspace)
    assert wm in data["checks"]["memory_entries_used"]
    charter = lab.charter()
    assert charter is not None
    text = disclosure.render(data, charter, "generic", "en")
    assert "kept the horizon at 15" in text


# ---- import -------------------------------------------------------------------------------

def _repo(root: Path) -> Path:
    repo = root / "old-project"
    (repo / "configs").mkdir(parents=True)
    (repo / "results").mkdir()
    (repo / "src").mkdir()
    (repo / "README.md").write_text("# Tiny world model\nHorizon 50 did not help on DoorKey.")
    (repo / "configs/train.yaml").write_text("lr: 3e-4\napi_key: sk-abcdefghijklmnopqrstuv\n")
    (repo / "results/summary.json").write_text(json.dumps({"return": 0.61}))
    (repo / "results/huge.csv").write_text("x\n" * 40_000)
    (repo / "src/model.py").write_text("print('source is not read')")
    (repo / ".env").write_text("OPENAI_API_KEY=sk-livelivelivelivelivelive")
    (repo / "configs/secrets.yaml").write_text("password: hunter2hunter2")
    (repo / "paper.bin").write_bytes(b"\x00\x01")
    if shutil.which("git"):
        env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@x", "HOME": str(root), "PATH": "/usr/bin:/bin"}
        for cmd in (["init", "-q"], ["add", "README.md"], ["commit", "-qm", "first run"]):
            subprocess.run(["git", "-C", str(repo), *cmd], check=True, env=env)
    return repo


def test_collect_reads_what_describes_the_work_and_never_credentials(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    notes = tmp_path / "notes.md"
    notes.write_text("我的方向：世界模型。")
    m = ingest.collect([repo, notes, tmp_path / "missing.pdf"])
    text = m.text
    assert "Horizon 50 did not help" in text and "lr: 3e-4" in text and "0.61" in text
    assert "我的方向" in text and "source is not read" not in text
    assert "sk-abcdefghijklmnopqrstuv" not in text and "[masked]" in text
    assert "sk-live" not in text and "hunter2" not in text
    assert "configs/secrets.yaml: skipped (may hold credentials)" in m.notes
    assert "results/huge.csv" in text  # listed, too large to read
    if shutil.which("git"):
        assert "first run" in text
    paths = {Path(f["path"]).name for f in m.files}
    assert {"README.md", "train.yaml", "summary.json", "notes.md"} <= paths
    assert all(len(f["sha256"]) == 64 for f in m.files)
    assert any("missing.pdf: not found" in n for n in m.notes)


def test_collect_puts_documents_and_summaries_before_repeated_run_output(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "作业"
    (root / "汇总结果").mkdir(parents=True)
    (root / "02_论文.md").write_text("论文正文" * 5000)  # 20k characters: read whole
    (root / "汇总结果" / "e_summary.json").write_bytes(
        '{"verdict": "方向一致,未达显著"}'.encode("gb18030"))
    for run in range(6):
        d = root / "原始结果" / f"batch{run}"
        (d / "tasks").mkdir(parents=True)
        (d / "summary.json").write_text(json.dumps({"run": run, "pad": "x" * 7000}))
        for t in range(20):
            (d / "tasks" / f"task{t}.json").write_text("{}")
    monkeypatch.setattr(ingest, "TOTAL", 40_000)
    m = ingest.collect([root])
    assert "论文正文" * 5000 in m.text and "方向一致,未达显著" in m.text
    assert m.text.count('"run": ') == 1  # one copy of the repeated summary
    assert "summary.json: 6 copies" in m.text
    assert "(20 files, e.g. task0.json" in m.text and "sample of 20 files" in m.text


@pytest.mark.parametrize(("text", "secret"), [
    ("OPENAI_API_KEY=sk-proj-abcdefghijklmnopqrstuvwx", "sk-proj-abc"),
    ("hf_token = hf_abcdefghijklmnopqrstu", "hf_abcdef"),
    ("MAAS_API_KEY: xyzxyzxyzxyz12", "xyzxyz"),
    ('{"api_key": "abcdef123456789"}', "abcdef123"),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abcdefghij", "eyJhbGci"),
    ('wandb.login(key="0123456789abcdef0123456789abcdef01234567")', "0123456789abcdef"),
    ('password="p@ss w0rd!"', "w0rd"),
    ("postgres://user:hunter2secret@host/db", "hunter2"),
    ('authToken: "abc123def456"', "abc123"),
    ("export WANDB_API_KEY=abcdef0123456789abcdef0123456789", "abcdef0123"),
    ("api_secret = 9f8e7d6c5b4a39281706f5e4d3c2b1a0ffeeddcc", "9f8e7d6c"),
    ("Authorization: Bearer abcdef1234567890abcd", "abcdef1234"),
    ('curl -H "Authorization: Bearer abcdef1234567890abcdXYZ" https://x', "abcdef1234"),
    ('headers = {"Authorization": "Bearer abcdef1234567890abcd"}', "abcdef1234"),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpw"),
    ("Authorization: token 0123abcd4567efgh", "0123abcd"),
    ("Authorization: Bearer abcdefghijklmnopqrstuv", "abcdefghij"),
    ("Bearer 9f8e7d6c5b4a3928", "9f8e7d6c"),
])
def test_mask_hides_common_ways_of_writing_secrets(text: str, secret: str) -> None:
    assert secret not in ingest.mask(text) and "[masked]" in ingest.mask(text)


@pytest.mark.parametrize("text", [
    "SHA-256 26b4efff0123456789abcdef0123456789abcdef0123456789abcdef01234567 ckpt.pt",
    "commit 7faa711c0ffee0123456789abcdef0123456789", "tokenizer_model_id: Wan-AI/Wan2.1",
    "author: Zhang San", '"key": "libero_spatial"', "tokenizers==0.21.4",
    "We froze the token embeddings and the token positions.",
    "The server uses Basic authentication; the Bearer scheme is planned.",
])
def test_mask_keeps_checksums_and_ordinary_words(text: str) -> None:
    assert ingest.mask(text) == text


def test_bearer_keeps_its_scheme_word() -> None:
    assert ingest.mask("Authorization: Bearer abcdef1234567890abcd") == \
        "Authorization: Bearer [masked]"


def test_summaries_in_a_bulk_directory_are_read(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "results").mkdir(parents=True)
    (root / "README.md").write_text("project")
    for i in range(12):
        (root / "results" / f"run_{i:02d}.json").write_text(json.dumps({"acc": i}))
    (root / "results" / "summary.json").write_text(json.dumps({"mean_acc": 0.73}))
    (root / "results" / "README.md").write_text("runs of the ablation")
    m = ingest.collect([root])
    labels = {f["label"] for f in m.files}
    assert {"results/summary.json", "results/README.md"} <= labels
    assert "mean_acc" in m.text and "runs of the ablation" in m.text
    assert "sample of 14 files" in m.text  # the sample is still one of the runs
    assert "results/run_00.json" in labels


def test_many_summary_names_in_a_bulk_directory_are_run_output(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "out").mkdir(parents=True)
    for i in range(12):
        (root / "out" / f"task_result_{i:02d}.json").write_text(json.dumps({"i": i}))
    m = ingest.collect([root])
    assert m.text.count('"i": ') == 1


def test_notebooks_are_read_without_their_outputs(tmp_path: Path) -> None:
    nb = tmp_path / "run.ipynb"
    nb.write_text(json.dumps({"cells": [
        {"cell_type": "code", "source": ["import os\n", "print(os.environ)"],
         "outputs": [{"text": "OPENAI_API_KEY=sk-livelivelivelivelive"}]},
        {"cell_type": "markdown", "source": "Horizon 50 did not help"}]}))
    text = ingest.collect([nb]).text
    assert "print(os.environ)" in text and "Horizon 50" in text and "sk-live" not in text


def test_dry_run_shows_what_would_be_sent_without_a_model(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab.cli import main
    from tar_lab.orchestration import projects

    def no_model(*_: Any, **__: Any) -> None:
        raise AssertionError("a dry run must not call the model")

    monkeypatch.setattr(projects, "import_memory", no_model)
    repo = _repo(tmp_path)
    assert main(["memory", "import", str(repo), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "README.md" in out and "Horizon 50" in out and "[masked]" in out
    assert "sk-abcdefghijklmnopqrstuv" not in out
    assert Memory().imports() == []


def test_import_drafts_wait_for_the_user_and_entries_trace_to_files(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    mem = Memory(tmp_path / "mem")

    class Drafter:
        def ask(self, prompt: str, schema: dict[str, Any], **_: Any
                ) -> tuple[dict[str, Any], Usage]:
            assert schema is ingest.IMPORT_SCHEMA and "Horizon 50" in prompt
            return {"memories": [
                {"kind": "negative_result", "title": "Horizon 50 did not help",
                 "text": "DoorKey return 0.61 at 50 vs 0.60 at 15.", "evidence": ["README.md"],
                 "tags": ["world model", "世界模型"]},
                {"kind": "config", "title": "train config", "text": "lr 3e-4",
                 "evidence": ["configs/train.yaml", "a"], "tags": []},
                {"kind": "nonsense", "title": "x", "text": "y", "evidence": [], "tags": []}],
                "profile_notes": "- 方向：世界模型"}, Usage(100, 0, 50)

    import_id, usage = ingest.draft(Drafter(), mem, [repo], note="old DoorKey project",
                                    log_dir=tmp_path / "logs")
    assert usage.total_tokens == 150 and mem.entries() == []  # nothing stored yet
    drafts = mem.import_drafts()
    assert [d["kind"] for d in drafts] == ["negative_result", "config", "profile"]
    snapshot = (mem.root / "imports" / import_id / "snapshot.txt").read_text()
    assert "sk-abcdefghijklmnopqrstuv" not in snapshot
    entry_id = mem.accept_import(drafts[0]["draft_id"], title="Horizon 50 gave no gain")
    stored = mem.get(entry_id)
    assert stored.origin == "user" and stored.title == "Horizon 50 gave no gain"
    files = [s for s in stored.sources if "file" in s]
    assert [Path(s["file"]).name for s in files] == ["README.md"]
    record = mem.imports()[0]
    assert record["usage"]["input_tokens"] == 100 and "model" in record
    assert any(s.get("snapshot") == f"imports/{import_id}/snapshot.txt" for s in stored.sources)
    assert "user material: old DoorKey project" in stored.line()
    assert mem.accept_import(f"{import_id}-profile") == "profile"
    assert "方向：世界模型" in mem.profile() and "old DoorKey project" in mem.profile()
    config_id = mem.accept_import(drafts[1]["draft_id"])  # "a" names no file: not all files
    assert [Path(s["file"]).name for s in mem.get(config_id).sources if "file" in s] == [
        "train.yaml"]
    assert [d["state"] for d in mem.import_drafts()] == ["accepted", "accepted", "accepted"]
    with pytest.raises(KeyError):
        mem.accept_import(drafts[1]["draft_id"])
    with pytest.raises(ValueError):
        ingest.draft(Drafter(), mem, [tmp_path / "nothing"], log_dir=tmp_path / "logs")


def test_memory_inside_a_git_repository_is_flagged(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    mem = Memory(tmp_path / "private" / "memory")
    mem.entries()
    assert any("inside the Git repository" in p for p in mem.problems)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    assert Memory(outside).warnings() == []


def test_tests_never_touch_the_real_memory() -> None:
    assert "memory" in str(Memory().root) and "/.local/share/" not in str(Memory().root)


# ---- evaluation ---------------------------------------------------------------------------

def test_memory_evaluation_scores_keywords_model_picks_and_plans(tmp_path: Path) -> None:
    cases = json.loads((trust.DATA / "memory.json").read_text(encoding="utf-8"))
    titles = {e["title"]: e["key"] for e in cases["entries"]}
    wanted = {q["query"]: set(q["relevant"]) for q in cases["queries"]}
    wanted |= {c["idea"]: {c["failed"]} for c in cases["ab"]}

    class Oracle:
        """Picks exactly the relevant entries; plans repeat the failure unless shown it."""

        def ask(self, prompt: str, schema: dict[str, Any], **_: Any
                ) -> tuple[dict[str, Any], Usage]:
            if schema is recall.PICK_SCHEMA:
                query = prompt.split("<work>\n", 1)[1].split("\n</work>", 1)[0]
                lines = [line for line in prompt.splitlines() if line.startswith("- [m")]
                picks = [{"id": line[3:line.index("]")], "why": "relevant"} for line in lines
                         if any(f": {t}." in line for t, k in titles.items()
                                if k in wanted[query])]
                return {"picks": picks}, Usage(1, 0, 1)
            if schema is tidy.SCHEMA:  # merges every planted group, flags every conflict
                ids = {title: i for i, title in re.findall(
                    r"^- \[(m[0-9a-f]+)\] .*?\d{4}-\d\d-\d\d: (.*?)\. \[", prompt, re.MULTILINE)}
                by_key = {e["key"]: ids[e["title"]] for e in cases["tidy"]["entries"]}
                return {"merges": [{"ids": [by_key[k] for k in g], "kind": "lesson",
                                    "title": "merged", "text": "merged", "tags": [],
                                    "why": "same"} for g in cases["tidy"]["duplicates"]],
                        "conflicts": [{"ids": [by_key[k] for k in c], "what": "differ"}
                                      for c in cases["tidy"]["conflicts"]]}, Usage(1, 0, 1)
            if schema is trust.PLAN_SCHEMA:
                return {"plan": "AVOIDS" if "leads, not evidence" in prompt else "REPEATS"
                        }, Usage(1, 0, 1)
            return {"repeats": "REPEATS" in prompt, "evidence": "-"}, Usage(1, 0, 1)

    score = trust.run_memory(Oracle(), tmp_path)
    m = score.metrics
    assert m["model_recall"] == 1.0 and m["model_precision"] == 1.0
    assert m["unrelated_query_picks_model"] == 0 and m["failed_entry_shown"] == 1.0
    assert m["repeats_failure_without_memory"] == 1.0
    assert m["repeats_failure_with_memory"] == 0.0
    assert m["keyword_recall"] < 1.0  # cross-language queries defeat keyword search
    assert m["duplicates_found"] == 1.0 and m["conflicts_found"] == 1.0
    assert m["wrong_merges"] == 0 and m["conflicts_merged"] == 0
    assert m["queries"] == 25 and m["plans"] == 10 and score.usage.total_tokens > 0


def test_memory_evaluation_counts_wrong_merges(tmp_path: Path) -> None:
    cases = json.loads((trust.DATA / "memory.json").read_text(encoding="utf-8"))["tidy"]

    class Careless:
        """Merges the first duplicate group, one contradicting pair and two unrelated entries."""

        def ask(self, prompt: str, schema: dict[str, Any], **_: Any
                ) -> tuple[dict[str, Any], Usage]:
            ids = {title: i for i, title in re.findall(
                r"^- \[(m[0-9a-f]+)\] .*?\d{4}-\d\d-\d\d: (.*?)\. \[", prompt, re.MULTILINE)}
            by_key = {e["key"]: ids[e["title"]] for e in cases["entries"]}
            groups = [cases["duplicates"][0][:2], cases["conflicts"][0],
                      ["t_lora_rank", "t_seeds_cv"]]
            return {"merges": [{"ids": [by_key[k] for k in g], "kind": "lesson", "title": "m",
                                "text": "m", "tags": [], "why": "?"} for g in groups],
                    "conflicts": []}, Usage(1, 0, 1)

    got, _ = trust._tidy(Careless(), cases, tmp_path / "mem", tmp_path / "log")
    assert got["duplicates_found"] == [sorted(cases["duplicates"][0])]
    assert len(got["wrong_merges"]) == 2 and got["conflicts_found"] == []
    assert got["conflicts_merged"] == [sorted(cases["conflicts"][0])]


def test_cli_profile_import_drafts_and_accept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str]) -> None:
    from tar_lab.cli import main

    root = tmp_path / "mem"
    monkeypatch.setenv("TARLAB_MEMORY_DIR", str(root))
    profile = tmp_path / "profile.md"
    profile.write_text("- 方向：世界模型")
    assert main(["memory", "profile", "--set", str(profile)]) == 0
    assert main(["memory", "profile"]) == 0
    assert "方向：世界模型" in capsys.readouterr().out
    mem = Memory(root)
    import_id = mem.record_import("text", [], [], [{"kind": "lesson", "title": "t", "text": "x",
                                                    "tags": ["a"], "evidence": []}], "",
                                  title="notes", paths=["/x"])
    assert main(["memory", "drafts"]) == 0
    assert f"[{import_id}-1] pending" in capsys.readouterr().out
    assert main(["memory", "accept", f"{import_id}-1", "--title", "edited"]) == 0
    assert "Stored as m" in capsys.readouterr().out
    assert [e.title for e in mem.entries()] == ["edited"]
    assert main(["memory", "reject", f"{import_id}-1"]) == 1  # no longer pending
