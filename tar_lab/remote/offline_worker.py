"""Standalone development batch driver. Only the standard library is sent to the GPU host."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


def require(ok: object, message: str) -> None:
    if not ok:
        raise ValueError(message)


def digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def safe(root: Path, name: str) -> Path:
    path = root / name
    require(not Path(name).is_absolute() and ".." not in Path(name).parts
            and path.resolve() == path and path != root, f"unsafe path: {name}")
    return path


def verify(root: Path, task: dict[str, Any], schedule: str) -> str:
    receipt = safe(root, task["receipt"])
    data = json.loads(receipt.read_bytes())
    require(data["status"] == "accepted" and data["shard"] == task["id"]
            and data["run_id"] == task["run"] and data["schedule_sha256"] == schedule,
            "receipt does not match dispatch")
    index = safe(root, task["output"] + "/entry/sha256sums.txt")
    require(digest(index) == data["sha256sums_sha256"], "result index changed")
    rows = index.read_text().splitlines()
    require(rows, "empty result index")
    for row in rows:
        sha, name = row.split("  ", 1)
        require(digest(safe(index.parent, name)) == sha, f"result mismatch: {name}")
    return digest(receipt)


def inventory(root: Path, task: dict[str, Any]) -> dict[str, str]:
    folder = safe(root, task["output"])
    paths = [*folder.rglob("*"), safe(root, task["receipt"])]
    return {str(p.relative_to(root)): digest(safe(root, str(p.relative_to(root))))
            for p in paths if p.is_file()}


def publish(path: Path, body: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as out:
        json.dump(body, out, allow_nan=False)
        out.flush()
        os.fsync(out.fileno())
    tmp.replace(path)


def gpu() -> str:
    def query(kind: str, field: str) -> list[str]:
        return subprocess.check_output(["nvidia-smi", f"--query-{kind}={field}",
                                        "--format=csv,noheader,nounits"], text=True,
                                       timeout=10).splitlines()
    ids = query("gpu", "uuid")
    require(len(ids) == 1 and ids[0].startswith("GPU-") and not query("compute-apps", "pid"),
            "expected a single idle GPU")
    return ids[0]


def execute(root: Path, state: Path, plan: dict[str, Any], sha: str) -> None:
    records: list[dict[str, Any]] = []
    progress = state / "progress.json"

    def note(phase: str, detail: str = "") -> None:
        publish(progress, {"sha256": sha, "phase": phase, "orders": records,
                           "detail": detail, "updated": time.time()})

    # The caller owns a single lease-wide lock. Fail closed on an ambiguous restart.
    require(not progress.exists(), "existing delegation must be reconciled")
    note("checking")
    try:
        require(str(root) == plan["workspace"] and
                Path("/proc/sys/kernel/random/boot_id").read_text().strip() == plan["boot"],
                "workspace or boot changed")
        for prev in plan["previous"]:
            require(verify(root, prev, plan["schedule"]) == prev["sha256"],
                    "predecessor differs from local archive")
        batch = str(safe(root, plan["batch"]))
        for task in plan["tasks"]:
            if (state / "STOP").exists() or plan["end"] - time.time() < task["minimum"] + 5:
                note("deferred", task["id"])
                return
            for name, expected in plan["pins"].items():
                require(digest(safe(root, name)) == expected, "input changed: " + name)
            require(gpu() == plan["gpu"], "GPU changed")
            require(not safe(root, task["output"]).exists()
                    and not safe(root, task["receipt"]).exists(), "previous attempt exists")
            for path in safe(root, task["output"]).parent.glob("*/dispatch.json"):
                if json.loads(path.read_bytes()).get("shard") == task["id"]:
                    raise ValueError("another run of this shard already exists")
            start = time.time()
            deadline = min(plan["end"], math.floor(start) + task["seconds"])
            if deadline - start < task["minimum"] or (state / "STOP").exists():
                note("deferred", task["id"])
                return
            row = {"id": task["id"], "started": start, "deadline": deadline, "status": "running"}
            records.append(row)
            # Persist admission before creating a process. No retries with a new run id.
            note("launching")
            cmd = [batch, "run", task["id"], task["run"], "--deadline-epoch", str(deadline)]
            with (state / (task["id"] + ".log")).open("xb") as log:
                proc = subprocess.Popen(cmd, cwd=root, stdout=log, stderr=subprocess.STDOUT,
                                        start_new_session=True)
                row["pid"] = proc.pid
                note("running")
                try:
                    code = proc.wait(timeout=max(0, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    code = proc.wait()
            row.update(exit_code=code, finished=time.time(), files=inventory(root, task))
            require(code == 0, f"batch failed with exit {code}")
            row["receipt_sha256"] = verify(root, task, plan["schedule"])
            row["status"] = "accepted"
            note("accepted")
        note("complete")
    except Exception as exc:
        if records and records[-1]["status"] == "running":
            failed = records[-1]
            failed.update(status="failed", finished=time.time())
            if "pid" not in failed:
                failed["files"] = {}
        note("failed", str(exc)[:500])
        raise


if __name__ == "__main__":
    os.umask(0o077)
    folder = Path(__file__).resolve().parent
    manifest = folder / "plan.json"
    require(digest(manifest) == sys.argv[1], "invalid plan digest")
    with Path(".tarlab/offline.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        execute(Path.cwd(), folder, json.loads(manifest.read_bytes()), sys.argv[1])
