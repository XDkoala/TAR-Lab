"""Remote GPU machines (requirements §15 C10, C11): configuration, the SSH transport (run
here through ``bash -c`` against a local directory), the ``remote`` MCP server and its
sealed final evaluation, and the lab's leases: asking the user to start the machine,
dispatching held orders, counting the hours and stopping it when idle."""

import json
import shutil
import subprocess
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tar_lab.core import seal
from tar_lab.core.compute import LEASE_ENDED, LEASE_STARTED
from tar_lab.core.ledger import Ledger
from tar_lab.core.workorder import Limits, WorkOrder, WorkResult
from tar_lab.orchestration import projects, remote_lab
from tar_lab.orchestration.remote_lab import DECLINED, STARTED
from tar_lab.remote import config
from tar_lab.remote.config import Host, RemoteError
from tar_lab.remote.server import RemoteServer, pull_allowed
from tar_lab.remote.transport import Transport
from tests.orchestration.test_lab import Clock, FakeModel, approve_topic, decision, make_lab

CONFIG = """
[exchange_rates]
CNY = 0.14

[hosts.hy4090]
ssh = "hy-4090"
workdir = "/hy-tmp/tarlab"
gpu = "RTX 4090"
provider = "gpushare"
price = { per_hour = 2.0, currency = "CNY" }
idle_minutes = 15
max_hours = 6
"""


def host(tmp_path: Path, **kw: Any) -> Host:
    remote = tmp_path / "remote"
    kw.setdefault("watchdog_minutes", 0.0)  # no process left behind unless a test asks
    return Host("hy", "hy-4090", str(remote), "RTX 4090", "gpushare", kw.pop("usd", 0.3),
                "2 CNY/h", shutdown_command=f"touch {tmp_path}/SHUTDOWN", **kw)


def local(h: Host) -> Transport:
    return Transport(h, prefix=("bash", "-c"))


def test_config_converts_prices_and_names_every_problem(tmp_path: Path) -> None:
    path = tmp_path / "remote.toml"
    path.write_text(CONFIG)
    [h] = config.load(path).values()
    assert h.ssh == "hy-4090" and h.usd_per_hour == pytest.approx(0.28)
    assert h.price_note == "2 CNY/h" and h.marginal_usd_per_hour == pytest.approx(0.28)
    assert h.billing == "hourly" and h.start == "manual" and h.max_hours == 6
    path.write_text('[hosts.a]\nssh = "x"\nworkdir = "/"\n[hosts.b]\nworkdir = "/w"\n'
                    '[hosts.c]\nssh = "x"\nworkdir = "/w"\nprice = { per_hour = 1, '
                    'currency = "EUR" }\n')
    with pytest.raises(RemoteError) as err:
        config.load(path)
    assert "[hosts.a]" in str(err.value) and "[hosts.b]" in str(err.value)
    assert "EUR" in str(err.value)
    assert config.load(tmp_path / "missing.toml") == {}
    prepaid = Host("p", "x", "/w", usd_per_hour=1.0, billing="prepaid")
    assert prepaid.marginal_usd_per_hour == 0.0


def test_transport_runs_jobs_moves_files_and_refuses_what_escapes(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "code").mkdir(parents=True)
    (ws / "code/train.py").write_text("print('ok')")
    t = local(host(tmp_path))
    assert t.push(ws, ["code"]) > 0
    done = t.run("python3 code/train.py && mkdir -p results/o1 results/final/o1 && "
                 "echo 0.7 > results/o1/score.txt && echo x > results/final/o1/f.txt", 60)
    assert done.ok and done.stdout == "ok\n"
    job = t.start_job("sleep 0.5; echo trained; exit 3")
    deadline = time.time() + 10
    while t.job(job)["state"] in ("running", "queued") and time.time() < deadline:
        time.sleep(0.2)
    state = t.job(job)
    assert state["state"] == "finished" and state["exit_code"] == 3
    assert "trained" in str(state["log_tail"]) and job in t.jobs()
    back = tmp_path / "back"
    assert t.pull("results", back, exclude=("results/final",)) == ["results/o1/score.txt"]
    assert not (back / "results/final").exists()
    digest = t.hashes(["code/train.py", "nope.py"])
    assert len(digest["code/train.py"] or "") == 64 and digest["nope.py"] is None
    (tmp_path / "remote/results/evil").symlink_to("/etc/passwd")
    with pytest.raises(RemoteError, match="link"):
        t.pull("results", back)
    for bad in ("/etc", "../x", ""):
        with pytest.raises(RemoteError):
            t.pull(bad, back)
    with pytest.raises(RemoteError):
        t.job("../../etc")
    long = t.start_job("sleep 30")
    t.kill(long)
    time.sleep(0.5)
    assert t.job(long)["state"] == "stopped"


def _until(cond: Any, seconds: float = 15) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.2)
    return False


def test_watchdog_stops_an_abandoned_machine_but_never_a_running_job(tmp_path: Path) -> None:
    t = local(host(tmp_path))
    flag = tmp_path / "SHUTDOWN"
    t.start_watchdog(3, every_seconds=1)
    job = t.start_job("sleep 6")
    time.sleep(4.5)  # out of touch for longer than the limit, but the job is running
    assert not flag.exists()
    assert _until(flag.exists)  # the job ended and nobody came back
    assert "stopping" in (tmp_path / "remote/.tarlab/watchdog/log").read_text()
    assert t.job(job, 1)["state"] == "finished"  # it was not interrupted


def test_watchdog_leaves_a_machine_the_platform_keeps_contacting(tmp_path: Path) -> None:
    t = local(host(tmp_path))
    t.start_watchdog(3, every_seconds=1)
    for _ in range(6):
        t.contact()
        time.sleep(1)
    assert not (tmp_path / "SHUTDOWN").exists()
    t.start_watchdog(3600, every_seconds=1)  # replaces the first one
    time.sleep(4.5)
    assert not (tmp_path / "SHUTDOWN").exists()
    pid = int((tmp_path / "remote/.tarlab/watchdog/pid").read_text())
    subprocess.run(["kill", "-TERM", "--", f"-{pid}"], check=False)


def test_unreachable_machine_is_an_error(tmp_path: Path) -> None:
    t = Transport(host(tmp_path), prefix=("bash", "-c", "echo 'connection refused' >&2; exit 255",
                                          "x"))
    with pytest.raises(RemoteError, match="connection refused"):
        t.probe()


# ---- the MCP server -----------------------------------------------------------------------

def _server(tmp_path: Path, *, final: bool = False) -> tuple[RemoteServer, Ledger, Path]:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    ledger = Ledger(tmp_path / "ledger.sqlite")
    return RemoteServer(ledger, "o1-engineer", ws, final=final,
                        transport=local(host(tmp_path))), ledger, ws


def _result(r: Any) -> Any:
    text = r.content[0].text
    return text if r.is_error else json.loads(text)


def test_server_tools_are_ledgered_and_keep_to_the_workspace(tmp_path: Path) -> None:
    server, ledger, ws = _server(tmp_path)
    (ws / "train.py").write_text("print(1)")
    assert _result(server.call("remote_push", {"paths": ["train.py"]}))["bytes"] > 0
    assert server.call("remote_push", {"paths": ["../outside"]}).is_error
    out = _result(server.call("remote_run", {"command": "python3 train.py; mkdir -p results/r;"
                                                        " echo 1 > results/r/a.txt"}))
    assert out["exit_code"] == 0 and out["stdout"] == "1\n"
    assert _result(server.call("remote_pull", {"path": "results/r"}))["pulled"] == [
        "results/r/a.txt"]
    assert (ws / "results/r/a.txt").read_text() == "1\n"
    assert server.call("remote_pull", {"path": "results/final/x"}).is_error
    assert server.call("remote_final", {"action": "start"}).is_error  # not a final order
    calls = [e.payload for e in ledger.events() if e.kind == "remote.call"]
    assert [c["tool"] for c in calls] == ["remote_push", "remote_push", "remote_run",
                                          "remote_pull", "remote_pull", "remote_final"]
    assert [c["is_error"] for c in calls] == [False, True, False, False, True, True]
    assert pull_allowed("results/a") and not pull_allowed("results/final/a")
    assert not pull_allowed("code") and not pull_allowed("results/../code")


def _sealed(ws: Path, ledger: Ledger) -> None:
    (ws / seal.FINAL_DIR).mkdir(parents=True)
    (ws / seal.PROTOCOL).write_text("Run `python3 eval/final/run.py` once.\n")
    (ws / f"{seal.FINAL_DIR}/run.py").write_text(
        "import os\nos.makedirs('results/final/o1-engineer', exist_ok=True)\n"
        "open('results/final/o1-engineer/score.json', 'w').write('{\"score\": 0.5}')\n")
    (ws / seal.FROZEN).write_text("model.pt\n")
    (ws / "model.pt").write_text("weights")
    ledger.append("eval.sealed", "o1-engineer", {"files": seal.fingerprint(ws), "rerun": False})


def _wait(server: RemoteServer, job: str) -> None:
    deadline = time.time() + 15
    while _result(server.call("remote_job", {"job_id": job}))["state"] in ("running", "queued"):
        assert time.time() < deadline
        time.sleep(0.2)


def test_remote_final_runs_the_protocol_once_against_the_seal(tmp_path: Path) -> None:
    server, ledger, ws = _server(tmp_path, final=True)
    _sealed(ws, ledger)
    assert server.call("remote_run", {"command": "true"}).is_error  # only remote_final
    assert server.call("remote_final", {"action": "start", "command": "rm -rf /"}).is_error
    started = _result(server.call("remote_final", {"action": "start",
                                                   "command": "python3 eval/final/run.py"}))
    assert started["verified_sealed_files"] == 4
    assert server.call("remote_final", {"action": "start",
                                        "command": "python3 eval/final/run.py"}).is_error
    _wait(server, started["job_id"])
    collected = _result(server.call("remote_final", {"action": "collect"}))
    assert collected["exit_code"] == 0 and collected["sealed_files_changed_on_the_remote"] == []
    assert json.loads((ws / "results/final/o1-engineer/score.json").read_text())["score"] == 0.5
    stages = [e.payload["stage"] for e in ledger.events() if e.kind == "remote.final"]
    assert stages == ["started", "collected"]


def test_remote_final_catches_remote_changes_and_smuggled_sealed_files(tmp_path: Path) -> None:
    server, ledger, ws = _server(tmp_path, final=True)
    _sealed(ws, ledger)
    (ws / seal.PROTOCOL).write_text(
        "Run `echo tuned > model.pt; mkdir -p results/final/o1-engineer/eval/final; "
        "cp eval/final/run.py results/final/o1-engineer/eval/final/run.py`.\n")
    ledger.append("eval.sealed", "o1-engineer", {"files": seal.fingerprint(ws), "rerun": False})
    cmd = ("echo tuned > model.pt; mkdir -p results/final/o1-engineer/eval/final; "
           "cp eval/final/run.py results/final/o1-engineer/eval/final/run.py")
    job = _result(server.call("remote_final", {"action": "start", "command": cmd}))["job_id"]
    _wait(server, job)
    collected = _result(server.call("remote_final", {"action": "collect"}))
    assert collected["sealed_files_changed_on_the_remote"] == ["model.pt"]
    [record] = [e.payload for e in ledger.events()
                if e.kind == "remote.final" and e.payload["stage"] == "collected"]
    assert record["changed_remote"] == ["model.pt"]
    assert (ws / "model.pt").read_text() == "weights"  # the local copy is untouched


def test_upload_that_does_not_match_the_seal_is_refused(tmp_path: Path) -> None:
    server, ledger, ws = _server(tmp_path, final=True)
    _sealed(ws, ledger)
    (ws / "model.pt").write_text("changed after sealing")
    r = server.call("remote_final", {"action": "start", "command": "python3 eval/final/run.py"})
    assert r.is_error and "model.pt" in _result(r)
    assert [e.payload["stage"] for e in ledger.events() if e.kind == "remote.final"] == [
        "refused"]


def test_remote_orders_get_the_remote_server_only(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.sqlite")
    hook = projects.mcp_hook(ledger)
    order = WorkOrder("o1", "engineer", "fake", "g", (), "a", Limits(60),
                      params={"remote": "hy", "final_eval": True})
    servers = hook(order)
    assert list(servers) == ["remote"] and "--final" in servers["remote"].args
    assert "SSH_AUTH_SOCK" not in servers["remote"].env or servers["remote"].env.get(
        "SSH_AUTH_SOCK")
    assert hook(WorkOrder("o2", "engineer", "fake", "g", (), "a", Limits(60))) == {}


# ---- the lab's leases ---------------------------------------------------------------------

def remote_order(**kw: Any) -> dict[str, Any]:
    return {"role": "engineer", "goal": "train on the 4090", "deliverables": ["results/run"],
            "acceptance": "runs", "minutes": 30, "inputs": [], "stage": "experiment",
            "compute": "remote", **kw}


def _lab(tmp_path: Path, model: FakeModel, results: list[WorkResult], clock: Clock,
         **kw: Any) -> Any:
    h = host(tmp_path, **kw)
    lab, sent = make_lab(tmp_path, model, results, clock=clock,
                         remote_hosts={"hy": h}, remote_transport=local)
    approve_topic(lab)
    return lab, sent, h


def test_remote_order_waits_for_the_user_then_runs_and_the_machine_is_stopped_when_idle(
        tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision([remote_order()]), decision(), decision(), decision()])
    lab, sent, _h = _lab(tmp_path, model, [WorkResult("done", "trained")], clock)
    lab.step()
    assert lab.ledger.orders() == {}  # held until the machine runs
    [q] = [q for q in lab.questions().values() if q.payload.get("purpose") == "remote_start"]
    assert "控制台开机" in q.payload["text"] and "$2.40" in q.payload["text"]  # 8 h cap
    assert any("开机" in s for s in sent)
    lab.reply(q.payload["qid"], STARTED)
    lab.step()
    [started] = lab._events(LEASE_STARTED)
    assert started.payload["lease"]["meta"]["host"] == "hy"
    [st] = lab.ledger.orders().values()
    assert st.order.params["remote"] == "hy"
    assert "RUNNING" in lab.context(lab.charter())
    clock.offset = timedelta(minutes=10)
    assert lab.spend().compute_usd == pytest.approx(0.05, abs=0.01)
    (tmp_path / "remote/results/run").mkdir(parents=True)
    (tmp_path / "remote/results/run/metrics.json").write_text("{}")
    lab.step()
    lab.step()
    assert not lab._events(LEASE_ENDED)  # idle for under 20 minutes after the order ended
    clock.offset = timedelta(minutes=40)
    lab.step()
    [ended] = lab._events(LEASE_ENDED)
    assert ended.payload["reason"].startswith("idle") and ended.payload["stop"] == "stopped"
    assert ended.payload["usd"] == pytest.approx(0.2, abs=0.02)
    assert (tmp_path / "SHUTDOWN").exists()
    assert (lab.kernel.project.workspace / "results/run/metrics.json").exists()


def test_idle_minutes_zero_keeps_the_machine_until_the_cap(tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision([remote_order()]), decision(), decision(), decision(),
                       decision()])
    lab, _sent, _h = _lab(tmp_path, model, [WorkResult("done", "trained")], clock,
                          idle_minutes=0.0, max_hours=2.0)
    lab.step()
    [q] = [q for q in lab.questions().values() if q.payload.get("purpose") == "remote_start"]
    assert "空闲不关机" in q.payload["text"]
    lab.reply(q.payload["qid"], STARTED)
    lab.step()
    lab.step()
    clock.offset = timedelta(minutes=90)
    lab.step()
    assert not lab._events(LEASE_ENDED)  # idle 90 min, still under the 2 h cap
    clock.offset = timedelta(hours=2, minutes=1)
    lab.step()
    [ended] = lab._events(LEASE_ENDED)
    assert "cap" in ended.payload["reason"] and (tmp_path / "SHUTDOWN").exists()


def test_the_step_that_finishes_the_project_stops_the_machine(tmp_path: Path) -> None:
    model = FakeModel([decision([remote_order()]), decision(finish=True)])
    lab, _sent, _h = _lab(tmp_path, model, [WorkResult("done", "trained")], Clock(),
                          idle_minutes=0.0)
    lab.step()
    [q] = [q for q in lab.questions().values() if q.payload.get("purpose") == "remote_start"]
    lab.reply(q.payload["qid"], STARTED)
    status = lab.step()
    while status != "finished":
        status = lab.step()
    [ended] = lab._events(LEASE_ENDED)  # ended by step() itself, not only by run()
    assert "finished" in ended.payload["reason"] and (tmp_path / "SHUTDOWN").exists()


def test_lease_starts_the_watchdog_and_the_loop_keeps_in_touch(tmp_path: Path) -> None:
    clock = Clock()
    calls: list[str] = []

    class Spy(Transport):
        def start_watchdog(self, quiet_seconds: float, every_seconds: float = 60) -> None:
            calls.append(f"watchdog {quiet_seconds:g}")

        def contact(self) -> None:
            calls.append("contact")

    h = host(tmp_path, idle_minutes=0.0, watchdog_minutes=40.0)
    model = FakeModel([decision([remote_order()]), decision(), decision(), decision()])
    lab, _sent = make_lab(tmp_path, model, [WorkResult("done", "trained")], clock=clock,
                          remote_hosts={"hy": h},
                          remote_transport=lambda x: Spy(x, prefix=("bash", "-c")))
    approve_topic(lab)
    lab.step()
    [q] = [q for q in lab.questions().values() if q.payload.get("purpose") == "remote_start"]
    assert "失联" in q.payload["text"] and "40 分钟" in q.payload["text"]
    lab.reply(q.payload["qid"], STARTED)
    lab.step()
    [started] = lab._events(LEASE_STARTED)
    assert started.payload["lease"]["meta"]["watchdog"] == "40 min"
    assert calls == ["watchdog 2400"]
    lab.step()
    assert "contact" not in calls  # under a quarter of the period since the lease began
    clock.offset = timedelta(minutes=11)
    lab.step()
    lab.step()
    assert calls.count("contact") == 1
    clock.offset = timedelta(minutes=22)
    lab.step()
    assert calls.count("contact") == 2


def test_prepaid_machines_get_no_watchdog(tmp_path: Path) -> None:
    calls: list[str] = []

    class Spy(Transport):
        def start_watchdog(self, quiet_seconds: float, every_seconds: float = 60) -> None:
            calls.append("watchdog")

    h = host(tmp_path, billing="prepaid")
    lab, _sent = make_lab(tmp_path, FakeModel([decision([remote_order()]), decision()]),
                          [WorkResult("done", "trained")], clock=Clock(),
                          remote_hosts={"hy": h},
                          remote_transport=lambda x: Spy(x, prefix=("bash", "-c")))
    approve_topic(lab)
    lab.step()
    [q] = [q for q in lab.questions().values() if q.payload.get("purpose") == "remote_start"]
    lab.reply(q.payload["qid"], STARTED)
    lab.step()
    assert lab._events(LEASE_STARTED) and calls == []


def test_negative_idle_minutes_is_a_config_error(tmp_path: Path) -> None:
    path = tmp_path / "remote.toml"
    path.write_text(CONFIG.replace("idle_minutes = 15", "idle_minutes = -1"))
    with pytest.raises(RemoteError, match="idle_minutes"):
        config.load(path)
    path.write_text(CONFIG + "watchdog_minutes = -5\n")
    with pytest.raises(RemoteError, match="watchdog_minutes"):
        config.load(path)


def test_declining_or_a_budget_too_small_rejects_the_order(tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision([remote_order()]), decision(), decision()])
    lab, _, _ = _lab(tmp_path, model, [], clock)
    lab.step()
    [q] = lab.questions().values()
    lab.reply(q.payload["qid"], DECLINED)
    lab.step()
    [rejected] = lab._events("lab.order_rejected")
    assert "did not start" in rejected.payload["reason"]
    assert not lab._events(LEASE_STARTED)
    lab2, _, _ = _lab(tmp_path / "b", FakeModel([decision([remote_order()]), decision()]), [],
                      Clock(), usd=100.0)
    lab2.step()
    [r] = lab2._events("lab.order_rejected")
    assert "more than" in r.payload["reason"] and not lab2.questions()


def test_unreachable_machine_asks_again_and_the_time_cap_stops_it(tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision([remote_order()]), decision(), decision(), decision()])
    calls = {"n": 0}

    def flaky(h: Host) -> Transport:
        calls["n"] += 1
        if calls["n"] == 1:
            return Transport(h, prefix=("bash", "-c", "echo 'no route' >&2; exit 255", "x"))
        return local(h)

    h = host(tmp_path, max_hours=2)
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "trained")], clock=clock,
                      remote_hosts={"hy": h}, remote_transport=flaky)
    approve_topic(lab)
    lab.step()
    lab.reply("remote-start-1", STARTED)
    lab.step()
    assert "no route" in lab.questions()["remote-start-2"].payload["text"]
    lab.reply("remote-start-2", STARTED)
    lab.step()
    assert lab._events(LEASE_STARTED)
    clock.offset = timedelta(hours=3)
    lab.step()
    [ended] = lab._events(LEASE_ENDED)
    assert "cap" in ended.payload["reason"] and ended.payload["hours"] == 2


def test_remote_final_eval_without_collect_is_reported_unverified(tmp_path: Path) -> None:
    clock = Clock()
    model = FakeModel([decision(), decision(), decision()])
    lab, _, _h = _lab(tmp_path, model, [WorkResult("done", "evaluated")], clock)
    ws = lab.kernel.project.workspace
    _sealed(ws, Ledger(tmp_path / "unused.sqlite"))
    lab.ledger.append("eval.sealed", "o9-engineer", {"files": seal.fingerprint(ws),
                                                     "rerun": False})
    lab.kernel.submit(WorkOrder("o9-engineer", "engineer", "fake", "final", (), "a",
                                Limits(60), params={"final_eval": True, "remote": "hy"}))
    lab.kernel.run_order("o9-engineer")
    lab._verify_seals(lab.charter())
    [v] = lab._events("eval.verified")
    assert v.payload["remote_unverified"] and v.payload["changed"]


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs ssh")
def test_default_transport_uses_ssh_in_batch_mode(tmp_path: Path) -> None:
    t = Transport(host(tmp_path))
    assert t.prefix[0] == "ssh" and "BatchMode=yes" in t.prefix and t.prefix[-1] == "hy-4090"
    assert subprocess.run(["ssh", "-V"], capture_output=True, check=False).returncode == 0


def test_with_several_machines_the_cheapest_that_fits_the_budget_is_used(tmp_path: Path) -> None:
    def two(name: str, budget_left_for: tuple[float, float]) -> Any:
        dear = Host("big", "big", str(tmp_path / name / "r1"), "A100", usd_per_hour=budget_left_for[0],
                    price_note="dear", shutdown_command="true")
        cheap = Host("small", "small", str(tmp_path / name / "r2"), "RTX 4090",
                     usd_per_hour=budget_left_for[1], price_note="cheap",
                     shutdown_command="true")
        lab, _ = make_lab(tmp_path / name, FakeModel([decision([remote_order()]),
                                                     decision([remote_order()]), decision()]),
                          [], clock=Clock(), remote_hosts={"big": dear, "small": cheap},
                          remote_transport=local)
        approve_topic(lab)
        return lab

    # Both fit: the lower hourly price wins, regardless of configuration order.
    lab = two("a", (0.5, 0.1))
    lab.step()
    [q] = lab.questions().values()
    assert q.payload["host"] == "small"
    # A second remote order while the question is open waits for the same machine.
    lab.step()
    assert {h["host"] for h in remote_lab.held(lab)} == {"small"} and len(lab.questions()) == 1
    # The first does not fit the budget ($30): the next one that does is asked for.
    lab = two("b", (100.0, 0.1))
    lab.step()
    [q] = lab.questions().values()
    assert q.payload["host"] == "small" and not lab._events("lab.order_rejected")
    # None fits: refused with the smallest worst case and a word on the others.
    lab = two("c", (100.0, 50.0))
    lab.step()
    [r] = lab._events("lab.order_rejected")
    assert "starting small" in r.payload["reason"] and "other 1 configured" in r.payload["reason"]


# ---- queueing, resuming, Slurm, choosing the machine --------------------------------------

def _settled(t: Transport, job: str) -> dict[str, Any]:
    assert _until(lambda: t.job(job, 0)["state"] not in ("running", "queued"))
    return t.job(job)


@pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock (util-linux)")
def test_exclusive_jobs_wait_their_turn_and_light_ones_do_not(tmp_path: Path) -> None:
    t = local(host(tmp_path))
    first = t.start_job("sleep 2; date +%s.%N > a.txt")
    assert _until(lambda: t.job(first, 0)["state"] == "running")
    second = t.start_job("date +%s.%N > b.txt")
    light = t.start_job("echo light > c.txt", exclusive=False)
    assert _until(lambda: t.job(light, 0)["state"] == "finished")
    assert t.job(second, 0)["state"] == "queued"
    assert {j["job"] for j in t.unfinished()} == {first, second}
    assert _settled(t, second)["exit_code"] == 0
    remote = tmp_path / "remote"
    assert float((remote / "b.txt").read_text()) >= float((remote / "a.txt").read_text())


def test_a_stopped_job_resumes_from_its_checkpoint(tmp_path: Path) -> None:
    t = local(host(tmp_path))
    job = t.start_job('if [ "$TARLAB_RESUME" = 0 ]; then echo 7 > "$TARLAB_CHECKPOINT_DIR/step";'
                      ' exit 1; fi; cat "$TARLAB_CHECKPOINT_DIR/step" > out.txt; '
                      'echo "$TARLAB_JOB_ID" >> out.txt')
    assert _settled(t, job)["exit_code"] == 1
    assert t.resume(job) == 1
    state = _settled(t, job)
    assert state["exit_code"] == 0 and state["resumes"] == 1 and "resumed (1)" in state["log_tail"]
    assert (tmp_path / "remote/out.txt").read_text() == f"7\n{job}\n"
    with pytest.raises(RemoteError, match="finished successfully"):
        t.resume(job)
    running = t.start_job("sleep 5")
    with pytest.raises(RemoteError, match="is (running|queued)"):
        t.resume(running)
    t.kill(running)
    server, _ledger, _ = _server(tmp_path)
    assert server.call("remote_job_resume", {"job_id": job}).is_error
    (tmp_path / "f").mkdir()
    final, _, _ = _server(tmp_path / "f", final=True)
    assert "not allowed" in _result(final.call("remote_job_resume", {"job_id": job}))


SBATCH = """#!/bin/bash
out=""; for a in "$@"; do case "$a" in --output=*) out="${a#--output=}";; esac; done
script="${@: -1}"; echo "$*" >> "$FAKE_SLURM/sbatch.log"
setsid bash "$script" >> "$out" 2>&1 < /dev/null &
echo $!
"""
SQUEUE = """#!/bin/bash
while [ $# -gt 0 ]; do [ "$1" = -j ] && id=$2; shift; done
kill -0 "$id" 2>/dev/null && echo RUNNING; true
"""
SCANCEL = """#!/bin/bash
kill -TERM -- -"$1" 2>/dev/null; kill -TERM "$1" 2>/dev/null; true
"""


def test_concurrent_resume_launches_one_attempt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    transport = local(host(tmp_path))
    job = transport.start_job('echo "$TARLAB_RESUME" >> attempts; test "$TARLAB_RESUME" = 1')
    assert _settled(transport, job)["exit_code"] == 1
    barrier = Barrier(2)
    query = transport.job

    def observe(job_id: str, tail: int = 0) -> dict[str, object]:
        result = query(job_id, tail)
        barrier.wait(timeout=10)
        return result

    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
        patch.setattr(transport, "job", observe)
        attempts = [pool.submit(transport.resume, job) for _ in range(2)]
        errors = [future.exception() for future in attempts]
    assert sum(isinstance(exc, RemoteError) for exc in errors) == 1
    assert sum(exc is None for exc in errors) == 1
    assert _settled(transport, job)["resumes"] == 1
    assert (tmp_path / "remote" / "attempts").read_text().splitlines() == ["0", "1"]


def _slurm(tmp_path: Path) -> tuple[Host, Any]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in (("sbatch", SBATCH), ("squeue", SQUEUE), ("scancel", SCANCEL)):
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
    h = Host("hpc", "hpc", str(tmp_path / "remote"), start="always_on", billing="prepaid",
             scheduler="slurm", slurm_options=("--gres=gpu:1", "--time=01:00:00"))
    env = f"PATH={bin_dir}:/usr/bin:/bin"

    def transport(host: Host) -> Transport:
        return Transport(host, prefix=("env", env, f"FAKE_SLURM={tmp_path}", "bash", "-c"))
    return h, transport


def test_slurm_jobs_are_submitted_polled_and_cancelled(tmp_path: Path) -> None:
    h, transport = _slurm(tmp_path)
    t = transport(h)
    job = t.start_job("echo trained > done.txt")
    assert _settled(t, job)["exit_code"] == 0
    assert (tmp_path / "remote/done.txt").read_text() == "trained\n"
    log = (tmp_path / "sbatch.log").read_text()
    assert f"--job-name=tarlab-{job}" in log and "--gres=gpu:1 --time=01:00:00" in log
    long = t.start_job("sleep 30")
    assert _until(lambda: t.job(long, 0)["state"] == "running")
    t.kill(long)
    assert _until(lambda: t.job(long, 0)["state"] == "stopped")
    assert t.resume(long) == 1
    t.kill(long)


def test_slurm_config_needs_an_always_on_login_node(tmp_path: Path) -> None:
    path = tmp_path / "remote.toml"
    path.write_text('[hosts.c]\nssh = "hpc"\nworkdir = "/w"\nscheduler = "slurm"\n')
    with pytest.raises(RemoteError, match="always_on"):
        config.load(path)
    path.write_text('[hosts.c]\nssh = "hpc"\nworkdir = "/w"\nscheduler = "slurm"\n'
                    'start = "always_on"\nslurm_options = ["--gres=gpu:1"]\n')
    [c] = config.load(path).values()
    assert c.scheduler == "slurm" and c.slurm_options == ("--gres=gpu:1",)
    assert not c.platform_stops


def test_releasing_a_slurm_lease_cancels_and_reports_its_unfinished_jobs(tmp_path: Path) -> None:
    h, transport = _slurm(tmp_path)
    model = FakeModel([decision([remote_order()]), decision(), decision(), decision()])
    clock = Clock()
    lab, _ = make_lab(tmp_path, model, [WorkResult("done", "started a run")], clock=clock,
                      remote_hosts={"hpc": h}, remote_transport=transport)
    approve_topic(lab)
    lab.step()  # always on: the lease starts at once
    job = transport(h).start_job("sleep 60")
    assert _until(lambda: transport(h).job(job, 0)["state"] == "running")
    clock.offset = timedelta(hours=9)  # past the 8 h cap
    lab.step()
    [ended] = lab._events(LEASE_ENDED)
    assert [j["job"] for j in ended.payload["interrupted"]] == [job]
    assert _until(lambda: transport(h).job(job, 0)["state"] == "stopped")  # scancel'd
    charter = lab.charter()
    assert charter is not None and f"{job}: sleep 60" in lab.context(charter)
    assert "remote_job_resume" in lab.context(charter)
    lab.ledger.append("remote.call", "o9", {"tool": "remote_job_resume", "job_id": job,
                                            "is_error": False})
    assert remote_lab.interrupted(lab) is None


def test_an_order_can_name_its_machine(tmp_path: Path) -> None:
    big = Host("big", "big", str(tmp_path / "r1"), "A100", usd_per_hour=0.5,
               price_note="dear", shutdown_command="true")
    small = Host("small", "small", str(tmp_path / "r2"), "RTX 4090", usd_per_hour=0.1,
                 price_note="cheap", shutdown_command="true")
    model = FakeModel([decision([remote_order(host="small"), remote_order(host="nope")]),
                       decision([remote_order(host="big")]), decision()])
    lab, _ = make_lab(tmp_path, model, [], clock=Clock(),
                      remote_hosts={"big": big, "small": small}, remote_transport=local)
    approve_topic(lab)
    lab.step()
    [q] = lab.questions().values()
    assert q.payload["host"] == "small"  # not the first configured one
    [r] = lab._events("lab.order_rejected")
    assert "no remote machine 'nope'" in r.payload["reason"] and "big, small" in r.payload["reason"]
    lab.step()  # big while small is being started: one machine at a time
    reasons = [e.payload["reason"] for e in lab._events("lab.order_rejected")]
    assert "small is being started" in reasons[-1]
    charter = lab.charter()
    assert charter is not None and "`host` names one" in lab.context(charter)
