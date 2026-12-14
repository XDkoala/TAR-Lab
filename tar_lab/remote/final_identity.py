"""Server-owned v2-wam-intervention binding and remote identity installer.

Adapted from the project's code/final_identity_handoff.py (688446981784021d93e1da80e568c1ca735d4494).
The target executes this file from stdin with an isolated Python interpreter.
"""
import fcntl
import json
import math
import os
import re
import secrets
import shlex
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

ORDER_ID = re.compile(r"o[0-9]+-[1-9][0-9]*-engineer")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMAND = "bash eval/final/run_remote.sh"
PINS = {
    "code/final_launcher.py": "37758f2c1342e0ac8b58a08202bd868939e86ef8558862e461c72aa6d3281174",
    "eval/final/run_remote.sh": "fd26efde6fb47273bc3608c3bbe4e32adfdef949f016915f523d3852ff550dce",
    "eval/final/frozen.txt": "1a3089d7e09e861a36c695e713a2979ff919619916cf503d28aac553badbfe5c",
}
INPUTS = {
    "manifest_sha256": "eval/final_inputs/manifest.json",
    "quota_sha256": "eval/final_inputs/quota.json",
}
RECORDS = ("final-order-id", "final-lease-id", "final-dispatch.json")
DISPATCH_FIELDS = {"order_id", "lease_id", "workdir", "expires_at", *INPUTS}
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Refused(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def json_line(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=True, allow_nan=False) + "\n"


def deadline(value):
    instant = datetime.fromisoformat(value)
    require(instant.tzinfo is not None, "deadline has no timezone")
    return instant.astimezone(UTC)


def number(value, label):
    require(type(value) in (int, float) and math.isfinite(value) and value > 0,
            f"invalid {label}")
    return value


def exactly_one(events, kind, message):
    matches = [event for event in events if event.kind == kind]
    require(len(matches) == 1, message)
    return matches[0]


@dataclass(frozen=True)
class Binding:
    host: str
    ssh: str
    lease_seq: int
    seal_seq: int
    order_seq: int
    attempt_seq: int
    latest_charter_seq: int
    dispatch: dict


def resolve_binding(events, oid, host, files):
    from tar_lab.core.compute import LEASE_STARTED, open_leases
    from tar_lab.core.workorder import WorkOrder
    from tar_lab.orchestration.remote_lab import FINAL_HOST
    from tar_lab.remote.monitor import window

    now = datetime.now(UTC)
    require(bool(ORDER_ID.fullmatch(oid)), "invalid engineer order ID")
    order_events = [e for e in events if e.order_id == oid]
    created = exactly_one(order_events, "order.created", "formal order not found or ambiguous")
    order = WorkOrder.from_dict(created.payload["order"])
    require(order.id == oid and order.role == "engineer"
            and order.params.get("final_eval") is True, "wrong formal order")
    lid = order.params.get("sealed_lease")
    require(host.name == FINAL_HOST and host.start == "always_on"
            and order.params.get("remote") == host.name, "wrong target machine")
    require(isinstance(lid, str)
            and re.fullmatch(rf"remote-{re.escape(host.name)}-[1-9][0-9]*", lid),
            "order has no valid sealed lease ID")
    require(host.workdir.startswith("/") and str(Path(host.workdir)) == host.workdir
            and ".." not in Path(host.workdir).parts and host.workdir != "/",
            "target workdir must be a canonical absolute path")

    attempts = [e for e in order_events if e.kind == "order.started"]
    require(bool(attempts), "formal order has not started")
    attempt = attempts[-1]
    require(not any(e.kind in {"lab.order_rejected", "order.cancel_requested", "order.cancelled",
                               "order.finished"}
                    or (e.kind == "order.interrupted" and e.seq > attempt.seq)
                    for e in order_events), "formal order has stopped or been cancelled")
    require(not any(e.kind in {"eval.verified", "remote.waiting"}
                    or (e.kind == "remote.final" and e.payload.get("stage") != "refused")
                    for e in order_events),
            "formal order already has a remote launch or verification record")
    lifecycle = [e.kind for e in events if e.kind in {
        "project.charter", "project.resumed", "project.suspended", "project.finished",
    }]
    require(bool(lifecycle) and lifecycle[-1] in {"project.charter", "project.resumed"},
            "project is not active")

    leases = [p for p in open_leases(events) if p["lease"]["provider"] == "remote"]
    require(len(leases) == 1 and leases[0]["lease"]["id"] == lid
            and leases[0].get("sealed_order") == oid, "no exclusive active lease for this order")
    lease = leases[0]["lease"]
    require(lease["status"] == "running", "sealed lease is not running")
    require(lease["meta"]["host"] == host.name and lease["ssh"] == host.ssh,
            "configured machine or SSH alias differs from the lease")
    remote_orders = set()
    for event in events:
        if event.kind == "order.created" and event.payload["order"].get("params", {}).get("remote"):
            remote_orders.add(event.order_id)
        elif event.kind in {"order.finished", "order.cancelled"}:
            remote_orders.discard(event.order_id)
    require(remote_orders == {oid}, "another remote order conflicts with the exclusive lease")
    started = exactly_one([e for e in events if e.kind == LEASE_STARTED
                           and e.payload["lease"]["id"] == lid], LEASE_STARTED,
                          "sealed lease start is ambiguous")
    sealed = exactly_one(order_events, "eval.sealed", "order seal missing or ambiguous")
    require(started.seq < created.seq < attempt.seq and sealed.seq < created.seq
            and started.ts <= created.ts <= attempt.ts <= now and sealed.ts <= created.ts,
            "order, lease, seal and attempt do not agree")
    charter = exactly_one(events, "project.charter", "project charter missing or ambiguous")
    latest = next(e for e in reversed(events)
                  if e.kind in {"project.charter", "project.charter_changed"})
    charter_end = charter.ts + timedelta(hours=number(
        latest.payload["charter"]["deadline_hours"], "charter deadline"))
    lease_end = started.ts + timedelta(hours=number(leases[0]["max_hours"], "lease duration"))
    signed_end = deadline(order.params["sealed_deadline"])
    timeout = number(attempt.payload["timeout"], "attempt timeout")
    require(timeout <= number(order.limits.wall_seconds, "order wall limit"),
            "attempt timeout exceeds the order wall limit")
    require(signed_end <= lease_end, "sealed deadline exceeds the lease cap")
    effective = min(window(events, order).deadline, charter_end, lease_end,
                    signed_end, attempt.ts + timedelta(seconds=timeout))
    require(now < effective, "order, project or sealed lease already expired")

    require(sealed.payload["files"] == files, "seal changed during final start")
    for path, expected in PINS.items():
        require(files.get(path) == expected, f"pinned seal digest differs for {path}")
    digests = {field: files.get(path) for field, path in INPUTS.items()}
    for field, digest in digests.items():
        require(isinstance(digest, str) and bool(SHA256.fullmatch(digest)),
                f"missing or invalid seal digest {field}")
    dispatch = {"order_id": oid, "lease_id": lid, "workdir": host.workdir,
                "expires_at": effective.isoformat(), **digests}
    return Binding(host.name, host.ssh, started.seq, sealed.seq, created.seq, attempt.seq,
                   latest.seq, dispatch)


def record_bytes(dispatch):
    return ((dispatch["order_id"] + "\n").encode("ascii"),
            (dispatch["lease_id"] + "\n").encode("ascii"),
            json_line(dispatch).encode("ascii"))


def is_absent(name, directory):
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


def install_records(root, dispatch):
    """Commit the descriptor last. Roll back only files created by this call."""
    require(set(dispatch) == DISPATCH_FIELDS and all(isinstance(v, str) for v in dispatch.values()),
            "invalid dispatch schema")
    require(bool(ORDER_ID.fullmatch(dispatch["order_id"]))
            and re.fullmatch(r"remote-[A-Za-z0-9_.-]+-[1-9][0-9]*", dispatch["lease_id"])
            and all(SHA256.fullmatch(dispatch[key]) for key in INPUTS), "invalid dispatch values")
    require(root == Path(dispatch["workdir"]) == root.resolve(strict=True),
            "target physical workspace differs from the binding")
    values = record_bytes(dispatch)
    expires = deadline(dispatch["expires_at"])
    require(datetime.now(UTC) < expires, "dispatch expired on target")
    output = root / "results/final" / dispatch["order_id"]
    for path in (output.parent.parent, output.parent, output):
        require(not path.is_symlink(), "redirected final output path")
        if path == output:
            require(not path.exists(), "final order output already exists")
        elif path.exists():
            require(path.is_dir(), "invalid final output directory")

    with open_directory(root) as workspace:
        try:
            os.mkdir(".tarlab", mode=0o700, dir_fd=workspace)
            os.fsync(workspace)
        except FileExistsError:
            pass
        with open_directory(".tarlab", dir_fd=workspace) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            require(all(is_absent(name, directory) for name in RECORDS),
                    "identity records already exist; maintenance review required")
            staged = []
            linked = []
            try:
                for value in values:
                    name = ".final-identity-" + secrets.token_hex(16)
                    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=directory)
                    staged.append(name)
                    with os.fdopen(fd, "wb") as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        stream.write(value)
                        stream.flush()
                        os.fsync(stream.fileno())
                require(datetime.now(UTC) < expires, "dispatch expired during publication")
                for source, destination in zip(staged, RECORDS, strict=True):
                    if destination == RECORDS[-1]:
                        os.fsync(directory)
                    os.link(source, destination, src_dir_fd=directory, dst_dir_fd=directory,
                            follow_symlinks=False)
                    linked.append(destination)
                for name, expected in zip(RECORDS, values, strict=True):
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                    with os.fdopen(fd, "rb") as stream:
                        require(stream.read(len(expected) + 1) == expected,
                                f"identity readback differs for {name}")
                for name in staged:
                    os.unlink(name, dir_fd=directory)
                os.fsync(directory)
            except Exception:
                for name in reversed(linked):
                    os.unlink(name, dir_fd=directory)
                os.fsync(directory)
                raise
            finally:
                for name in staged:
                    if not is_absent(name, directory):
                        os.unlink(name, dir_fd=directory)


@contextmanager
def open_directory(path, *, dir_fd=None):
    fd = os.open(path, DIR_FLAGS, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def lock_start(project):
    """Serialize start requests across server processes without a lock file."""
    with open_directory(project) as directory:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Refused("another final start is in progress") from exc
        yield


def publish(binding, transport):
    require((transport.host.name, transport.host.ssh, transport.workdir)
            == (binding.host, binding.ssh, binding.dispatch["workdir"]),
            "transport does not match the authorized target")
    root = shlex.quote(transport.workdir)
    payload = shlex.quote(json_line(binding.dispatch).rstrip("\n"))
    command = f"cd -P -- {root} && .venv/bin/python -I -B - --install {payload}"
    remaining = (deadline(binding.dispatch["expires_at"]) - datetime.now(UTC)).total_seconds()
    require(remaining > 0, "binding expired before publication")
    result = transport.sh(command, cwd=False, timeout=min(30, remaining),
                          stdin=Path(__file__).read_bytes())
    require(result.ok and result.stdout.strip() == "identity published",
            "target publication unconfirmed: " + result.stderr.strip()[:500])


if __name__ == "__main__":
    try:
        require(len(sys.argv) == 3 and sys.argv[1] == "--install", "expected installer payload")
        install_records(Path.cwd(), json.loads(sys.argv[2]))
        print("identity published")
    except (ValueError, TypeError, OSError, OverflowError) as exc:
        print(f"final identity: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
