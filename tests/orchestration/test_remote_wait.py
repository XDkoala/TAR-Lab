"""Local end-to-end checks. No SSH, paid model calls, or real GPU jobs."""

import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from tar_lab.core.compute import LEASE_ENDED, LEASE_STARTED
from tar_lab.core.ledger import Ledger
from tar_lab.core.workorder import RESULT_SCHEMA, Usage, WorkOrder
from tar_lab.integrations.cli_agents.codex import CodexExecutor
from tar_lab.orchestration.kernel import Kernel
from tar_lab.orchestration.projects import mcp_hook
from tar_lab.remote import config, monitor, server
from tar_lab.remote.config import RemoteError
from tar_lab.remote.server import RemoteServer
from tar_lab.tui.state import ProjectState
from tests.orchestration.test_kernel import make_kernel, order
from tests.test_remote import _result, _wait, host, local


@pytest.fixture
def remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Kernel, WorkOrder, RemoteServer]:
    h = host(tmp_path)
    monkeypatch.setattr(config, "load", lambda: {"hy": h})
    monkeypatch.setattr(monitor, "Transport", local)
    monkeypatch.setattr(server, "Transport", local)
    monkeypatch.setattr(monitor, "POLL_SECONDS", 0.05)
    kernel = make_kernel(tmp_path, CodexExecutor(binary=str(tmp_path / "codex")))
    kernel.mcp_for = mcp_hook(kernel.ledger)
    wo = replace(order(executor="codex", wall_seconds=180), params={"remote": "hy"})
    kernel.ledger.append(LEASE_STARTED, None, {
        "lease": {"provider": "remote", "id": "lease", "meta": {"host": "hy"}},
        "max_hours": 1})
    kernel.submit(wo)
    return kernel, wo, RemoteServer(kernel.ledger, wo.id, kernel.project.workspace, final=False)


def started(ledger: Ledger, wo: WorkOrder, timeout: int = 180) -> None:
    ledger.append("order.started", wo.id, {"attempt": 1, "timeout": timeout})


def test_cli_parks_then_resumes_once(remote: tuple[Kernel, WorkOrder, RemoteServer],
                                     tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kernel, wo, srv = remote
    # A local CLI double emits real JSONL and a structured handoff, then exits.
    # Simulate the MCP launch while the first process is still alive.
    script = tmp_path / "codex"
    script.write_text(f"""#!{sys.executable}
import sys, json, pathlib, time
args = sys.argv
prompt = sys.stdin.read()
schema = json.load(open(args[args.index("--output-schema")+1]))
assert "wait_remote" in schema["properties"]["status"]["enum"]
assert "Do not sleep" in prompt
print(json.dumps(dict(type="thread.started", thread_id="s1")), flush=True)
if "resume" in args:
    assert "s1" in args and '"reason": "finished"' in prompt
    status, summary, total = "done", "verified", 140
else:
    path = pathlib.Path({str(tmp_path / "receipt")!r})
    while not path.exists():
        time.sleep(0.01)
    status, summary, total = "wait_remote", path.read_text(), 100
json.dump(dict(status=status,summary=summary,deliverables=[],sources=[]),
          open(args[args.index("-o")+1],"w"))
print(json.dumps(dict(type="turn.completed", usage=dict(input_tokens=total))))
""")
    script.chmod(0o755)
    append = kernel.ledger.append
    inspected = []

    def record(kind: str, oid: str, payload: Any) -> Any:
        event = append(kind, oid, payload)
        if kind == "order.session" and not (tmp_path / "receipt").exists():
            job = _result(srv.call("remote_job_start", {"command": "sleep 0.4"}))["job_id"]
            (tmp_path / "receipt").write_text(job)
        if kind == "remote.waiting":
            st = kernel.ledger.orders()[wo.id]
            inspected.append((st.pgid, st.usage, st.waiting_job))
            view = ProjectState(kernel.project.root, {}, "codex")
            assert view.order_view(wo.id, st).waiting_job == payload["job_id"]
            view.close()
        return event

    monkeypatch.setattr(kernel.ledger, "append", record)
    kernel.run_next()
    st = kernel.ledger.orders()[wo.id]
    assert inspected == [(None, Usage(100), (tmp_path / "receipt").read_text())]
    assert st.status == "done" and st.attempts == 1 and st.usage == Usage(140)
    assert not st.waiting_job and st.remote_turn == 1
    assert st.result and st.result.wall_seconds >= 0.3
    events = kernel.ledger.events(wo.id)
    assert len([e for e in events if e.kind == "order.process"]) == 2
    [wake] = [e.payload for e in events if e.kind == "remote.woke"]
    assert wake["checks"] > 1 and wake["exit_code"] == 0
    assert "wait_remote" not in RESULT_SCHEMA["properties"]["status"]["enum"]


def test_queue_stops_at_failure(remote: tuple[Kernel, WorkOrder, RemoteServer]) -> None:
    kernel, wo, srv = remote
    started(kernel.ledger, wo)
    args = {"commands": ["echo first > x", "cat x; exit 7", "touch forbidden"], "max_seconds": 20}
    job = _result(srv.call("remote_job_queue", args))["job_id"]
    result = monitor.watch(kernel.ledger, wo, job, time.monotonic() + 120)
    assert result["reason"] == "finished" and result["exit_code"] == 7
    assert "first" in str(srv.transport().job(job)["log_tail"])
    assert not (Path(srv.transport().workdir) / "forbidden").exists()
    assert srv.call("remote_job_queue", {**args, "max_seconds": 180}).is_error
    assert srv.call("remote_job_queue", {**args, "commands": ["echo ok"]}).is_error
    srv.final = True
    assert srv.call("remote_job_queue", args).is_error


def test_queue_enforces_timeout(remote: tuple[Kernel, WorkOrder, RemoteServer]) -> None:
    kernel, wo, srv = remote
    started(kernel.ledger, wo)
    job = _result(srv.call("remote_job_queue", {"commands": ["sleep 10", "touch unexpected"],
                                               "max_seconds": 1}))["job_id"]
    _wait(srv, job)
    assert srv.transport().job(job)["state"] == "stopped"
    assert not (Path(srv.transport().workdir) / "unexpected").exists()


def test_watch_guards(remote: tuple[Kernel, WorkOrder, RemoteServer]) -> None:
    kernel, wo, srv = remote
    ledger = kernel.ledger
    started(ledger, wo)
    job = _result(srv.call("remote_job_start", {"command": "true"}))["job_id"]
    until = time.monotonic() + 120
    assert monitor.watch(ledger, wo, job, time.monotonic() + 5)["reason"] == "time_limit_near"
    with pytest.raises(RemoteError, match="not launched"):
        monitor.watch(ledger, wo, "j00000000", until)
    ledger.append(LEASE_ENDED, None, {"lease_id": "lease"})
    with pytest.raises(RemoteError, match="active lease"):
        monitor.watch(ledger, wo, job, until)


def test_watch_cancel_and_disconnect(remote: tuple[Kernel, WorkOrder, RemoteServer],
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    kernel, wo, srv = remote
    ledger = kernel.ledger
    started(ledger, wo)
    job = _result(srv.call("remote_job_start", {"command": "sleep 30"}))["job_id"]
    until = time.monotonic() + 120

    def offline(*args: Any, **kw: Any) -> Any:
        raise RemoteError("disconnected")

    with monkeypatch.context() as patch:
        patch.setattr(type(srv.transport()), "job", offline)
        assert monitor.watch(ledger, wo, job, until) == {"reason": "status_unavailable", "checks": 3}
    kernel.cancel(wo.id, "cancel")
    assert monitor.watch(ledger, wo, job, until)["reason"] == "cancelled"
    _wait(srv, job)
    assert srv.transport().job(job)["state"] == "stopped"


def test_restart_recovers_parked_job_once(remote: tuple[Kernel, WorkOrder, RemoteServer],
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    from tar_lab.core.workorder import Attempt, EventSink, WorkResult

    kernel, wo, srv = remote
    ledger = kernel.ledger
    started(ledger, wo)
    ledger.append("order.session", wo.id, {"session_id": "interrupted"})
    ledger.append("order.usage", wo.id, {"session_id": "interrupted", "usage": {"input_tokens": 50}})
    job = _result(srv.call("remote_job_start", {"command": "echo data > recovered"}))["job_id"]
    ledger.append("remote.waiting", wo.id, {"job_id": job, "session_id": "interrupted"})

    def resume(a: Attempt, emit: EventSink) -> WorkResult:
        assert a.resume_session == "interrupted"
        assert job in (a.remote_wakeup or "") and "finished" in (a.remote_wakeup or "")
        return WorkResult("done", "verified", session_id="interrupted", usage=Usage(75))

    monkeypatch.setattr(kernel.executors["codex"], "run", resume)
    kernel.run_pending()
    st = ledger.orders()[wo.id]
    assert st.status == "done" and st.usage == Usage(75)
    assert len(srv.transport().jobs()) == 1
    assert len([e for e in ledger.events() if e.kind == "remote.woke"]) == 1


def test_transient_loss_is_retried_locally(remote: tuple[Kernel, WorkOrder, RemoteServer],
                                            monkeypatch: pytest.MonkeyPatch) -> None:
    kernel, wo, srv = remote
    started(kernel.ledger, wo)
    job = _result(srv.call("remote_job_start", {"command": "true"}))["job_id"]
    _wait(srv, job)
    actual = type(srv.transport()).job
    attempts = []

    def flaky(*args: Any, **kw: Any) -> dict[str, object]:
        attempts.append(1)
        if len(attempts) == 1:
            raise RemoteError("SSH disconnected")
        return actual(*args, **kw)

    monkeypatch.setattr(type(srv.transport()), "job", flaky)
    assert monitor.watch(kernel.ledger, wo, job, time.monotonic() + 120) == {
        "reason": "finished", "checks": 2, "exit_code": 0}


def test_project_deadline_limits_queue_and_watch(
        remote: tuple[Kernel, WorkOrder, RemoteServer]) -> None:
    kernel, wo, srv = remote
    started(kernel.ledger, wo)
    kernel.ledger.append("project.charter", None, {"charter": {"deadline_hours": 0.001}})
    job = _result(srv.call("remote_job_start", {"command": "true"}))["job_id"]
    assert monitor.watch(kernel.ledger, wo, job, time.monotonic() + 120)["reason"] == "time_limit_near"
    assert srv.call("remote_job_queue", {"commands": ["true", "true"], "max_seconds": 5}).is_error
