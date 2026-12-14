"""Bound a remote handoff to its originating order, lease and project deadline."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tar_lab.core.compute import LEASE_STARTED, open_leases
from tar_lab.core.ledger import Event, Ledger
from tar_lab.core.workorder import WorkOrder

from . import config
from .config import RemoteError
from .transport import Transport

POLL_SECONDS = 30
MAX_ERRORS = 3


@dataclass(frozen=True)
class Window:
    lease_id: str
    deadline: datetime
    reserve: float

    def available(self) -> float:
        return (self.deadline - datetime.now(UTC)).total_seconds() - self.reserve


def window(events: list[Event], order: WorkOrder) -> Window:
    leases = [p for p in open_leases(events) if p["lease"]["provider"] == "remote"
              and p["lease"]["meta"]["host"] == order.params["remote"]
              and p.get("sealed_order", order.id) == order.id
              and p["lease"]["id"] == order.params.get("sealed_lease", p["lease"]["id"])]
    if len(leases) != 1:
        raise RemoteError("no unique active lease for this order")
    lease = leases[0]
    lid = lease["lease"]["id"]
    start = next(e for e in reversed(events) if e.kind == LEASE_STARTED
                 and e.payload["lease"]["id"] == lid)
    attempt = next((e for e in reversed(events)
                    if e.kind == "order.started" and e.order_id == order.id), None)
    if not attempt or attempt.seq < start.seq:
        raise RemoteError("the order did not start under this lease")
    end = min(start.ts + timedelta(hours=lease["max_hours"]),
              attempt.ts + timedelta(seconds=attempt.payload["timeout"]))
    charters = [e for e in events if e.kind in ("project.charter", "project.charter_changed")]
    if charters:
        hours = charters[-1].payload["charter"]["deadline_hours"]
        end = min(end, charters[0].ts + timedelta(hours=hours))
    if order.params.get("sealed_deadline"):
        end = min(end, datetime.fromisoformat(order.params["sealed_deadline"]))
    # Leave time for result transfer and verification, including the seal check.
    return Window(lid, end, min(600.0, order.limits.wall_seconds * 0.1))


def _origin(events: list[Event], order: WorkOrder, job: str) -> str:
    tools = ({"remote_final"} if order.params.get("final_eval")
             else {"remote_job_start", "remote_job_queue"})
    for e in reversed(events):
        p = e.payload
        if (e.order_id == order.id and e.kind == "remote.call" and p.get("job_id") == job
                and p["tool"] in tools and not p.get("is_error") and p.get("lease_id")):
            return str(p["lease_id"])
    raise RemoteError("job was not launched by this order")


def watch(ledger: Ledger, order: WorkOrder, job: str, until: float) -> dict[str, Any]:
    """Poll in the kernel, never in a model turn. Only return trusted state, no log text."""
    events = ledger.events()
    lid = _origin(events, order, job)
    host = config.load().get(order.params["remote"])
    if host is None:
        raise RemoteError("remote host no longer configured")
    transport = Transport(host)
    checks = failures = 0
    last_beat = time.monotonic()
    while True:
        limit = window(events, order)
        if limit.lease_id != lid:
            raise RemoteError("job lease changed")
        if any(e.kind == "order.cancel_requested" and e.order_id == order.id for e in events):
            try:
                transport.kill(job)
            except RemoteError:
                return {"reason": "cancelled", "stop": "unconfirmed"}
            return {"reason": "cancelled", "stop": "requested"}
        left = min(limit.available(), until - time.monotonic() - limit.reserve)
        if left <= 1:
            return {"reason": "time_limit_near", "checks": checks}
        checks += 1
        try:
            info = transport.job(job, 0, timeout=min(30, left))
            failures = 0
            if info["state"] != "running":
                return {"reason": info["state"], "exit_code": info["exit_code"], "checks": checks}
        except RemoteError:
            failures += 1
            if failures >= MAX_ERRORS:
                return {"reason": "status_unavailable", "checks": checks}
        if time.monotonic() - last_beat >= 60:
            ledger.append("order.heartbeat", order.id, {"job_id": job, "checks": checks,
                          "elapsed": round(order.limits.wall_seconds - until + time.monotonic(), 1)})
            last_beat = time.monotonic()
        wake = min(time.monotonic() + POLL_SECONDS, until - limit.reserve,
                   time.monotonic() + limit.available())
        while (delay := wake - time.monotonic()) > 0:
            time.sleep(min(2, delay))
            if any(e.kind == "order.cancel_requested" for e in ledger.events(order.id)):
                break
        events = ledger.events()
