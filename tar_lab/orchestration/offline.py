"""PI delegation of a finite sequence of pre-staged development batches.

Only the runner holding the project lock admits work. A durable reservation is
written before SSH launch. Reconnecting runners reconcile it before any scheduling.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tar_lab.core.compute import LEASE_STARTED, open_leases
from tar_lab.core.ledger import Event
from tar_lab.i18n import pick
from tar_lab.remote import offline_worker as worker
from tar_lab.remote.config import RemoteError
from tar_lab.remote.offline_worker import digest, require, safe, verify
from tar_lab.remote.transport import Transport

if TYPE_CHECKING:
    from .lab import Lab

ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
          OverflowError, RemoteError, subprocess.SubprocessError)
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,90}")


def active(lab: Lab) -> Event | None:
    events = lab._events("offline.authorized", "offline.finished")
    return events[-1] if events and events[-1].kind == "offline.authorized" else None


def development(path: str) -> str:
    require(re.fullmatch(r"results/(?:[\w-]+/)*[\w.-]+", path)
            and ".." not in path and path.split("/")[1] not in ("final", "offline-ledger"),
            "expected a development path below results/")
    return path


def select(root: Path, path: str, ids: list[str]) -> dict[str, Any]:
    source = safe(root, development(path))
    raw = source.read_bytes()
    spec = json.loads(raw)
    require(spec["scope"] in ("development", "development_full_entry_rehearsal")
            and spec["schema_version"] == 1, "not a development dispatch plan")
    fixed = spec["fixed_inputs"]
    schedule = safe(root, development(fixed["schedule_path"]))
    pins = {**fixed["workspace_sha256"], fixed["schedule_path"]: fixed["schedule_sha256"]}
    if "frozen_workspace_path" in fixed:
        pins[fixed["frozen_workspace_path"]] = fixed["frozen_workspace_sha256"]
    for name, sha in pins.items():
        require(name.split("/")[0] in ("results", "code", "eval")
                and digest(safe(root, name)) == sha, "local input differs: " + name)
    data = json.loads(schedule.read_bytes())
    require(data["scope"] == spec["scope"], "schedule scope mismatch")
    batch = str(schedule.relative_to(root).with_name("batch.sh"))
    require(batch in pins, "development launcher must be fingerprinted")
    accept = spec.get("archive", {}).get("accept_argv_template")
    require(accept is None or accept == [batch, "accept", "{shard}", "{run_id}"],
            "unsupported local acceptance contract")
    schedule_sha = digest(schedule)
    tasks, previous = [], []
    require(isinstance(ids, list) and 0 < len(ids) <= 64 and len(ids) == len(set(ids)),
            "inputs must list distinct shard ids")
    for row in spec["queue"]:
        name, run = row["shard"], row["first_run_id"]
        require(ID.fullmatch(name) and ID.fullmatch(run), "invalid batch identity")
        output = development(row["first_run_path"])
        receipt = development(row["receipt_path"])
        require(Path(output).name == run and Path(receipt).name == name + ".json"
                and row["run_argv_template"] == [batch, "run", name, "{run_id}",
                                                 "--deadline-epoch", "{deadline_epoch}"],
                "unsupported development batch contract")
        minimum = data["shards"][name]["minimum_remaining_seconds"]
        seconds = data["window_seconds"]
        require(type(seconds) is int and type(minimum) is int and 0 < minimum < seconds <= 5400
                and minimum == row["minimum_remaining_seconds"], "invalid work order limit")
        task = {"id": name, "run": run, "output": output, "receipt": receipt,
                    "minimum": minimum, "seconds": seconds}
        if name in ids:
            require(not safe(root, output).exists() and not safe(root, receipt).exists(),
                    "already attempted: " + name)
            tasks.append(task)
        elif not tasks:
            previous.append({**task, "sha256": verify(root, task, schedule_sha)})
        elif len(tasks) != len(ids):
            raise ValueError("development queue cannot skip intermediate tasks")
    require([t["id"] for t in tasks] == ids, "unknown or unordered task")
    return {"tasks": tasks, "previous": previous, "batch": batch, "pins": pins, "schedule": schedule_sha,
                "local_replay": accept is not None,
                "host": spec["host"], "workspace": spec["remote_workspace"],
                "source_sha256": hashlib.sha256(raw).hexdigest()}


def authorize(lab: Lab, oid: str, order: dict[str, Any], decision: Event) -> None:
    from .remote_lab import held
    charter = lab.charter()
    require(charter and charter.autonomy == "autonomous" and order["role"] == "engineer"
            and order["compute"] == "remote" and order["stage"] == "experiment",
            "requires autonomous remote development")
    assert charter
    require(not lab._gate("experiment", charter) and not lab._pause_requested()
            and not lab.status() and not held(lab) and not active(lab)
            and all(st.terminal for st in lab.ledger.orders().values())
            and not any(q.payload.get("kind") == "approval" for q in lab.questions().values()),
            "wait for approvals and outstanding work to settle")
    events = lab.ledger.events()
    leases = [p for p in open_leases(events) if p["lease"]["provider"] == "remote"]
    require(len(leases) == 1 and not leases[0].get("sealed_order"),
            "one open non-sealed lease required")
    lease = leases[0]["lease"]
    host = (lab.remote_hosts or {})[lease["meta"]["host"]]
    require(host.start == "always_on" and not host.watchdog_minutes and not host.platform_stops
            and host.ssh == lease["ssh"] and lease["status"] == "running",
            "offline requires a persistent host without automatic shutdown")
    start = next(e for e in events if e.kind == LEASE_STARTED and e.payload["lease"] == lease)
    latest = lab._events("project.charter", "project.charter_changed")[-1]
    require(start.seq < decision.seq and latest.seq < decision.seq,
            "lease or charter changed since planning")
    lease_end = start.ts.timestamp() + 3600 * min(host.max_hours, start.payload["max_hours"])
    project_end = lab._events("project.charter")[0].ts.timestamp() + charter.deadline_hours * 3600
    now = lab.clock().timestamp()
    end = math.floor(min(lease_end, project_end))
    spend = lab.spend()
    # Spend already includes the elapsed fraction. Reserve only future rent.
    committed = spend.usd + max(0, lease_end - now) * lease["usd_per_hour"] / 3600
    require(not spend.unpriced and committed <= charter.budget_usd, "lease exceeds budget")
    plan = select(lab.kernel.project.workspace, order["task_dir"], order["inputs"])
    require(all(task["seconds"] <= 60 * float(order["minutes"]) for task in plan["tasks"]),
            "batch window exceeds the requested per-shard time")
    require(plan["host"] == host.name and plan["workspace"] == host.workdir,
            "plan targets a different machine")
    require(end - now >= plan["tasks"][0]["minimum"] + 5, "insufficient lease or project window")
    t = lab.remote_transport(host)
    probe = t.sh("set -e; date +%s; cat /proc/sys/kernel/random/boot_id; "
                 "nvidia-smi --query-gpu=uuid --format=csv,noheader,nounits; "
                 "nvidia-smi --query-compute-apps=pid --format=csv,noheader,nounits", timeout=40)
    fields = probe.stdout.strip().splitlines()
    require(probe.ok and len(fields) == 3 and fields[2].startswith("GPU-")
            and abs(int(fields[0]) - lab.clock().timestamp()) < 30,
            "GPU occupied, identity unavailable or remote clock skew")
    require(not lab._pause_requested() and not lab._urgent_message(), "new user instruction")
    plan.update(lease=lease["id"], boot=fields[1], gpu=fields[2], end=end, decision=decision.seq,
                charter=latest.seq, budget=charter.budget_usd, committed=committed)
    raw = json.dumps(plan, sort_keys=True, allow_nan=False).encode()
    sha = hashlib.sha256(raw).hexdigest()
    job = "j" + secrets.token_hex(4)
    base = "results/offline-ledger/" + job
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        folder = root / base
        folder.mkdir(parents=True)
        (folder / "plan.json").write_bytes(raw)
        shutil.copyfile(worker.__file__, folder / "worker.py")
        names = [base + "/plan.json", base + "/worker.py"]
        t.push(root, names)
        require(t.hashes(names) == {n: digest(root / n) for n in names}, "upload mismatch")
    require(not lab._pause_requested() and not lab._urgent_message()
            and lab.clock().timestamp() + plan["tasks"][0]["minimum"] + 5 <= end,
            "admission changed during upload")
    lab.ledger.append("offline.authorized", oid, {"job": job, "plan": plan, "sha256": sha,
                                                 "host": host.name, "base": base})
    launch(t, base, job, sha)


def launch(t: Transport, base: str, job: str, sha: str) -> None:
    t.start_job(f"python3 -I -B -S {shlex.quote(base)}/worker.py {sha}", job_id=job)


def collect(t: Transport, root: Path, task: dict[str, Any], row: dict[str, Any],
            schedule: str, *, cloud_receipt: str | None = None) -> None:
    # Unpack to fresh staging, then publish only verified non-conflicting files.
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        if row["files"]:
            for name in (task["output"], task["receipt"]):
                if any(x == name or x.startswith(name + "/") for x in row["files"]):
                    t.pull(name, stage)
        files = worker.inventory(stage, task)
        require(files == row["files"], "returned archive differs from cloud inventory")
        if row["status"] == "accepted":
            require(verify(stage, task, schedule) == row["receipt_sha256"], "invalid receipt")
        targets = {}
        for name, sha in files.items():
            # A cloud receipt must never short-circuit a required local replay.
            target = safe(root, cloud_receipt if cloud_receipt and name == task["receipt"] else name)
            if target.exists():
                require(digest(target) == sha, "refusing to replace " + name)
                continue
            targets[name] = target
        for name, target in targets.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
                f.write((stage / name).read_bytes())
            Path(f.name).replace(target)


def needs_replay(root: Path, plan: dict[str, Any]) -> bool:
    if "local_replay" in plan:
        return bool(plan["local_replay"])
    # Recover the original rehearsal contract for already detached jobs.
    schedule = next((name for name, sha in plan["pins"].items() if sha == plan["schedule"]), "")
    path = safe(root, schedule)
    require(digest(path) == plan["schedule"], "local schedule changed during delegation")
    return bool(json.loads(path.read_bytes())["scope"] == "development_full_entry_rehearsal")


def _announce_handoff(lab: Lab, event: Event, row: dict[str, Any]) -> None:
    """The runner owns the lease. Commit the chat notice before attempting SMTP."""
    charter = lab.charter()
    assert charter
    job, shard = event.payload["job"], row["id"]
    plan = event.payload["plan"]
    if (lab._pause_requested() or lab._last_seq("project.charter_changed") > plan["charter"]
            or lab.clock().timestamp() >= min(plan["end"], row["deadline"])):
        return
    title = pick(charter.chat_language, "云端离线交接成功", "Cloud handoff confirmed")
    body = pick(
        charter.chat_language,
        f"{title}。分片 {shard} 已在云端独立运行（作业 {job}）。"
        "现在可以关闭本机 Linux，请保持云 GPU 开机。"
        "剩余分片会在预算和租约允许的范围内自动接续。",
        f"{title}. Shard {shard} is running independently in cloud job {job}. "
        "You can shut down the local Linux machine. Keep the cloud GPU powered on. "
        "Remaining shards will run automatically within the budget and lease limits.")
    lab.ledger.append("pi.message", event.order_id, {"source": "offline.started",
                      "job": job, "shard": shard, "text": body})
    lab._notify(f"{title} · {charter.title}", body)


def sync(lab: Lab, event: Event) -> None:
    d, oid = event.payload, event.order_id
    plan, job, base = d["plan"], d["job"], d["base"]
    host = (lab.remote_hosts or {})[d["host"]]
    require(host.workdir == plan["workspace"] and host.start == "always_on"
            and not host.watchdog_minutes, "offline host policy changed")
    t = lab.remote_transport(host)
    history = lab.ledger.events(oid)
    announced = any(e.kind == "pi.message" and e.payload.get("source") == "offline.started"
                    and e.payload.get("job") == job for e in history)
    leases = open_leases(lab.ledger.events())
    eligible = any(p["lease"]["id"] == plan["lease"] and p["lease"]["ssh"] == host.ssh
                   and not p.get("sealed_order") for p in leases)
    stopping = (lab._pause_requested() or not eligible
                or lab._last_seq("project.charter_changed") > plan["charter"])
    if stopping:
        require(t.sh(f"touch {base}/STOP").ok, "cannot request queue stop")
    if not any(e.kind in ("offline.started", "offline.received") for e in history):
        # Recovery from a crash between reserving the lease and submitting the job.
        probe = t.sh(f"test -d .tarlab/jobs/{job} || echo missing")
        require(probe.ok, "cannot check remote job reservation")
        if probe.stdout.strip() == "missing":
            require(t.sh(f"test ! -e {base}/progress.json").ok, "orphaned cloud progress")
            if stopping or lab.clock().timestamp() + plan["tasks"][0]["minimum"] + 5 > plan["end"]:
                lab.ledger.append("offline.finished", oid, {"job": job, "phase": "not_started"})
                return
            launch(t, base, job, d["sha256"])
    status = t.job(job, 4)
    info = t.sh(f"cat {base}/progress.json", timeout=40)
    if not info.ok and status["state"] == "running":
        return
    if not info.ok:
        raise RemoteError("missing cloud progress; check remote job " + job)
    progress = json.loads(info.stdout)
    require(progress["sha256"] == d["sha256"], "unrelated progress file")
    tasks = plan["tasks"]
    rows = progress["orders"]
    root = lab.kernel.project.workspace
    replay = needs_replay(root, plan)
    require([r["id"] for r in rows] == [r["id"] for r in tasks[:len(rows)]],
            "out-of-order receipts")
    for task, row in zip(tasks, rows):
        shard = task["id"]
        if row["status"] == "running":
            started = any(e.kind == "offline.started" and e.payload["shard"] == shard
                          for e in history)
            # Recover a missing notice after an upgrade or crash only on fresh proof
            # of a live worker. A historical receipt alone cannot authorize shutdown.
            announce = not announced and not stopping
            if (status["state"] == "running" and progress["phase"] == "running"
                    and (not started or announce)):
                require(row is rows[-1], "running shard must be last")
                pid = int(row["pid"])
                require(pid > 1 and t.sh(f"kill -0 {pid}").ok, "worker no longer running")
                if not started:
                    lab.ledger.append("offline.started", oid, {"shard": shard, "job": job,
                                      "pid": pid, "deadline": row["deadline"]})
                if announce:
                    _announce_handoff(lab, event, row)
            continue
        if any(e.kind == "offline.received" and e.payload["shard"] == shard for e in history):
            continue
        if row["status"] == "failed" and "files" not in row and "pid" not in row:
            # Older workers could fail before Popen returned, with no files to publish.
            row["files"] = {}
        evidence = f"{base}/receipts/{shard}.json" if replay else None
        collect(t, root, task, row, plan["schedule"], cloud_receipt=evidence)
        lab.ledger.append("offline.received", oid, {"shard": shard, "job": job,
                          "record": row, "cloud_receipt": evidence})
    if status["state"] != "running":
        require(progress["phase"] in ("failed", "complete", "deferred"),
                "job stopped without terminal receipt")
        accepted = [r["id"] for r in rows if r["status"] == "accepted"]
        # Keep project code execution in the normal engineer executor, never in this runner.
        pending = [[plan["batch"], "accept", task["id"], task["run"]] for task in tasks
                   if replay and task["id"] in accepted]
        lab.ledger.append("offline.finished", oid, {"job": job, "phase": progress["phase"],
                          "detail": progress["detail"], "exit_code": status["exit_code"],
                          "accepted": accepted, "local_replay": pending})
