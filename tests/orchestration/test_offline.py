import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tar_lab.core.compute import LEASE_STARTED
from tar_lab.core.pricing import Spend
from tar_lab.orchestration import notify, offline
from tar_lab.orchestration.lab import Lab
from tar_lab.remote.offline_worker import digest
from tar_lab.remote.transport import Transport
from tests.orchestration.test_lab import CHARTER, FakeModel, decision, make_lab, order
from tests.orchestration.test_notify import FakeSMTP
from tests.test_remote import host

BATCH = """#!/bin/bash
set -eu
mkdir -p results/out/"$3"/entry results/receipts
sleep 0.5
printf '%s' "$2" > results/out/"$3"/entry/data
(cd results/out/"$3"/entry && sha256sum data > sha256sums.txt)
idx=$(sha256sum results/out/"$3"/entry/sha256sums.txt | cut -d' ' -f1)
s=$(sha256sum results/input/schedule.json | cut -d' ' -f1)
echo "{\\"status\\":\\"accepted\\",\\"shard\\":\\"$2\\",\\"run_id\\":\\"$3\\",\\"schedule_sha256\\":\\"$s\\",\\"sha256sums_sha256\\":\\"$idx\\"}" > results/receipts/"$2".json
"""


class Local(Transport):
    def sh(self, script: str, **kw: Any) -> Any:
        return super().sh("export PATH=$PWD:$PATH; " + script, **kw)

    def start_job(self, command: str, **kw: Any) -> str:
        return super().start_job("export PATH=$PWD:$PATH; " + command, **kw)


def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
          gated: bool = False, budget: float = 30, batch_script: str = BATCH,
          language: str = "zh") -> tuple[Lab, Local]:
    h = host(tmp_path, start="always_on")
    remote = Path(h.workdir)
    remote.mkdir()
    gpu = remote / "nvidia-smi"
    gpu.write_text('#!/bin/bash\nif [[ "$1" = --query-gpu=uuid ]]; then echo GPU-123; fi\n')
    gpu.chmod(0o755)
    t = Local(h, prefix=("bash", "-c"))
    path = "results/input/plan.json"
    o = {**order("engineer", 90), "compute": "remote", "kind": "offline", "stage": "experiment",
         "inputs": ["s1", "s2"], "task_dir": path, "deliverables": ["results/out"]}
    model = FakeModel([decision([o])], charter={**CHARTER, "autonomy": "autonomous",
                     "approval_points": ["experiment_plan"] if gated else [], "budget_usd": budget,
                     "chat_language": language})
    lab, _ = make_lab(tmp_path, model, remote_hosts={"hy": h}, remote_transport=lambda _: t)
    monkeypatch.setattr(lab, "spend", lambda: Spend(1, ()))
    root = lab.kernel.project.workspace
    (root / path).parent.mkdir(parents=True)
    batch = "results/input/batch.sh"
    (root / batch).write_text(batch_script)
    (root / batch).chmod(0o755)
    schedule = "results/input/schedule.json"
    (root / schedule).write_text(json.dumps({"scope": "development", "window_seconds": 90,
        "shards": {i: {"minimum_remaining_seconds": 30} for i in o["inputs"]}}))
    (root / path).write_text(json.dumps({"scope": "development", "schema_version": 1,
        "host": h.name, "remote_workspace": h.workdir,
        "fixed_inputs": {"schedule_path": schedule, "schedule_sha256": digest(root / schedule),
                         "workspace_sha256": {batch: digest(root / batch)}},
        "queue": [{"shard": i, "minimum_remaining_seconds": 30, "first_run_id": i,
                   "first_run_path": "results/out/" + i, "receipt_path": f"results/receipts/{i}.json",
                   "run_argv_template": [batch, "run", i, "{run_id}", "--deadline-epoch",
                                         "{deadline_epoch}"]} for i in o["inputs"]]}))
    t.push(root, ["results/input"])
    lab.ledger.append(LEASE_STARTED, None, {"lease": {"id": "l", "provider": "remote",
        "meta": {"host": h.name}, "ssh": h.ssh, "status": "running", "usd_per_hour": 0.3},
        "max_hours": 8})
    return lab, t


def wait_job(t: Local) -> None:
    end = time.time() + 8
    while t.job(t.jobs()[0])["state"] == "running":
        assert time.time() < end
        time.sleep(0.05)


def test_offline_reconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, t = setup(tmp_path, monkeypatch)
    lab.step()
    assert offline.active(lab), lab._events("lab.order_rejected")
    # No step calls while the driver runs, as when the local PC is off.
    wait_job(t)
    assert t.job(t.jobs()[0])["exit_code"] == 0, t.job(t.jobs()[0])
    lab.step()
    assert not offline.active(lab)
    assert not lab._events("pi.message")  # no shutdown advice for a completed job
    assert [e.payload["shard"] for e in lab._events("offline.received")] == ["s1", "s2"]
    assert (lab.kernel.project.workspace / "results/out/s2/entry/data").read_text() == "s2"
    lab._apply(lab._events("pi.decision")[-1], lab.charter())  # type: ignore[arg-type]
    assert len(t.jobs()) == 1
    assert not (tmp_path / "SHUTDOWN").exists()


def wait_for_shard(path: Path, shard: str) -> dict[str, Any]:
    end = time.monotonic() + 5
    while time.monotonic() < end:
        if path.exists():
            data = json.loads(path.read_bytes())
            if data["phase"] == "running" and data["orders"][-1]["id"] == shard:
                return dict(data["orders"][-1])
        time.sleep(0.02)
    raise AssertionError(f"did not start {shard}")


@pytest.mark.parametrize("case", ["new", "upgrade", "mail_failure", "pause", "dead_pid"])
def test_verified_handoff_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    # Hold each local shard until the test has polled it, without relying on SSH or real mail.
    script = BATCH.replace("sleep 0.5", """
for i in {1..200}; do
    if test -f "release-$2"; then break; fi
    sleep 0.05
done
""")
    lab, t = setup(tmp_path, monkeypatch, batch_script=script,
                   language="en" if case == "upgrade" else "zh")
    lab.step()
    event = offline.active(lab)
    assert event and not lab._events("pi.message")
    root = Path(t.workdir)
    progress = root / event.payload["base"] / "progress.json"
    job = event.payload["job"]
    monkeypatch.setattr(FakeSMTP, "sent", [])
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP)
    password = "bad" if case == "mail_failure" else "code"
    settings = notify.SmtpSettings("smtp.invalid", 465, "me@example.org", password, "me@example.org")
    lab.notifier = notify.FanoutNotifier([notify.EmailNotifier(settings)])
    try:
        row = wait_for_shard(progress, "s1")
        if case in ("upgrade", "dead_pid"):
            lab.ledger.append("offline.started", event.order_id, {"job": job, "shard": "s1",
                              "pid": row["pid"], "deadline": row["deadline"]})
        if case == "pause":
            lab.pause()
        if case == "dead_pid":
            data = json.loads(progress.read_bytes())
            data["orders"][-1]["pid"] = 0
            progress.write_text(json.dumps(data))
        lab.step()
        if case in ("pause", "dead_pid"):
            assert not lab._events("pi.message") and not FakeSMTP.sent
            return
        assert len(lab._events("offline.started")) == 1
        message, = lab._events("pi.message")
        assert message.payload["source"] == "offline.started"
        text = message.payload["text"]
        assert job in text and "s1" in text and "GPU" in text
        assert ("shut down" if case == "upgrade" else "可以关闭本机") in text
        replace(lab).step()  # reload while s1 is still running
        (root / "release-s1").touch()
        wait_for_shard(progress, "s2")
        replace(lab).step()
        assert len(lab._events("offline.started")) == 2
        assert len(lab._events("pi.message")) == len(lab._events("pi.decision")) == 1
        if case == "mail_failure":
            assert not FakeSMTP.sent and len(lab._events("notify.failed")) == 1
            assert not lab._events("offline.sync_error")
        else:
            mail, = FakeSMTP.sent
            assert mail.get_content().strip() == text
            assert len(lab._events("notify.sent")) == 1
    finally:
        for shard in ("s1", "s2"):
            (root / f"release-{shard}").touch()
        wait_job(t)


@pytest.mark.parametrize("case", ["gate", "budget", "tamper", "lease"])
def test_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    lab, t = setup(tmp_path, monkeypatch, gated=case == "gate", budget=2 if case == "budget" else 30)
    if case == "tamper":
        (lab.kernel.project.workspace / "results/input/batch.sh").write_text("exit 1")
    if case == "lease":
        lab.ledger.append("compute.lease_ended", None, {"lease_id": "l"})
    lab.step()
    assert lab._events("lab.order_rejected")
    assert not offline.active(lab) and not t.jobs()


def test_lost_launch_response_and_pause(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, t = setup(tmp_path, monkeypatch)
    original = t.start_job

    def disconnected(command: str, **kwargs: Any) -> str:
        original(command, **kwargs)
        raise OSError("SSH dropped during submission")

    monkeypatch.setattr(t, "start_job", disconnected)
    lab.step()
    assert offline.active(lab)
    assert lab._events("offline.sync_error")
    lab.pause()
    lab.step()
    wait_job(t)
    lab._offline_checked = None
    lab.step()
    assert not offline.active(lab)
    assert len(t.jobs()) == 1
    assert not (Path(t.workdir) / "results/out/s2").exists()
    assert not (tmp_path / "SHUTDOWN").exists()


def test_reject_conflicting_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, t = setup(tmp_path, monkeypatch)
    lab.step()
    wait_job(t)
    (Path(t.workdir) / "results/out/s1/entry/data").write_text("bad")
    lab.step()
    assert lab._events("offline.sync_error")
    assert not lab._events("offline.received")
    assert offline.active(lab)
    assert not (lab.kernel.project.workspace / "results/out/s1").exists()
    assert len(t.jobs()) == 1


def test_launch_failure_settles_without_starting_next_shard(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, t = setup(tmp_path, monkeypatch)
    (Path(t.workdir) / "results/input/batch.sh").chmod(0o600)
    lab.step()
    wait_job(t)
    lab.step()
    assert not offline.active(lab)
    assert lab._events("offline.finished")[-1].payload["phase"] == "failed"
    assert [e.payload["shard"] for e in lab._events("offline.received")] == ["s1"]
    assert not (Path(t.workdir) / "results/out/s2").exists()


def test_crash_before_submission_resumes_same_job(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, t = setup(tmp_path, monkeypatch)

    def disconnected(command: str, **kwargs: Any) -> str:
        raise OSError("lost connection before command")

    with monkeypatch.context() as patch:
        patch.setattr(t, "start_job", disconnected)
        lab.step()
    assert not t.jobs()
    reservation = offline.active(lab)
    assert reservation
    lab.step()
    wait_job(t)
    lab._offline_checked = None
    lab.step()
    assert not offline.active(lab)
    assert t.jobs() == [reservation.payload["job"]]
    assert len(lab._events("offline.received")) == 2


def test_window_cannot_exceed_main_agent_limit(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, t = setup(tmp_path, monkeypatch)
    raw = {**order("engineer", 1), "compute": "remote", "stage": "experiment",
           "kind": "offline", "task_dir": "results/input/plan.json", "inputs": ["s1"]}
    ev = lab.ledger.append("pi.decision", None, {"agent": "main", "decision": decision([raw])})
    with pytest.raises(ValueError, match="per-shard time"):
        offline.authorize(lab, "o1-1-engineer", raw, ev)
    assert not t.jobs()


def test_cloud_receipt_cannot_skip_local_replay(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lab, t = setup(tmp_path, monkeypatch)
    root = lab.kernel.project.workspace
    source = root / "results/input/plan.json"
    spec = json.loads(source.read_text())
    spec["archive"] = {"accept_argv_template": [
        "results/input/batch.sh", "accept", "{shard}", "{run_id}"]}
    source.write_text(json.dumps(spec))
    lab.step()
    wait_job(t)
    lab.step()
    event = lab._events("offline.finished")[-1]
    assert event.payload["local_replay"] == [
        ["results/input/batch.sh", "accept", name, name] for name in ("s1", "s2")]
    for item in lab._events("offline.received"):
        assert (root / item.payload["cloud_receipt"]).is_file()
        assert not (root / f"results/receipts/{item.payload['shard']}.json").exists()
