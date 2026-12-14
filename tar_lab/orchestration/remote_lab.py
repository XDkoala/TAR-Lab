"""The lab's side of remote GPU machines (requirements §15 C10, C11): leases and their cost.

An engineer or final-evaluation order with ``compute: "remote"`` needs the project's remote
machine (``tar_lab.remote``). Without an open lease the order is held (``remote.held``) and
the user is asked to start the machine (``start = "manual"``: from the provider's console),
after the worst case (price × the host's time cap) is checked against the budget. When the
user says it is running and the machine answers over SSH, a lease starts
(``compute.lease_started``, provider ``remote``) and the held orders are dispatched; the
lease's hours count towards the project's spend.

The platform ends the lease when the machine has been idle (no remote order, no running
job) for ``idle_minutes``, at its ``max_hours`` cap, or when the project ends or is
suspended. Before that it brings ``results/`` back (except ``results/final/``, which only
``remote_final`` returns), and on hourly billing it stops the machine with
``shutdown_command``. Starting it again is the user's, in the console.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tar_lab.core.compute import LEASE_ENDED, LEASE_STARTED, open_leases
from tar_lab.core.ledger import Event
from tar_lab.i18n import pick
from tar_lab.remote.config import Host, RemoteError

if TYPE_CHECKING:
    from tar_lab.core.charter import Charter

    from .lab import Lab

STARTED = "已开机"
STARTED_EN = "It is running"
DECLINED = "不用远程机器"
DECLINED_EN = "Do not use the remote machine"
REMOTE_ROLES = frozenset({"engineer"})
FINAL_HOST = "hy4070ti24900"


@dataclass(frozen=True)
class FinalRuntime:
    max_minutes: float
    lease_hours: float


def load_final_runtime(project: Path) -> FinalRuntime | None:
    """Opt in per project through operator configuration next to its ledger."""
    path = project / "sealed_runtime.toml"
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    minutes, hours = raw.get("max_minutes"), raw.get("lease_hours")
    if (not isinstance(minutes, (int, float)) or not isinstance(hours, (int, float))
            or isinstance(minutes, bool) or isinstance(hours, bool)
            or not (0 < minutes < hours * 60 < math.inf)):
        raise ValueError(f"{path}: require finite 0 < max_minutes < lease_hours * 60")
    return FinalRuntime(minutes, hours)




# ---- views ------------------------------------------------------------------------

def remote_lease(lab: Lab) -> Mapping[str, Any] | None:
    leases = [lease for lease in open_leases(lab.ledger.events())
              if lease["lease"]["provider"] == "remote"]
    return leases[-1] if leases else None

def remote_host(lab: Lab) -> Host | None:
    """The host of the open lease, else the first configured one."""
    hosts = lab.remote_hosts or {}
    lease = remote_lease(lab)
    if lease is not None and (name := lease["lease"]["meta"]["host"]) in hosts:
        return hosts[name]
    return next(iter(hosts.values()), None)

def held(lab: Lab) -> list[dict[str, Any]]:
    released = {e.payload["order_id"] for e in lab._events("remote.released")}
    return [dict(e.payload) for e in lab._events("remote.held")
            if e.payload["order_id"] not in released]

def remote_lines(lab: Lab) -> list[str]:
    """The remote machines for the main agent's state."""
    hosts = lab.remote_hosts or {}
    if not hosts:
        return []
    lease = remote_lease(lab)
    lines = [("## Remote GPU machines (set `compute` to \"remote\" on engineer or "
             "final_eval orders that need one)")]
    for h in hosts.values():
        price = h.price_note or "price not configured"
        state = ("RUNNING (lease open)" if lease and lease["lease"]["meta"]["host"] == h.name
                 else "stopped: asking for it makes the platform ask the user to start it"
                 if h.start == "manual" else "available")
        lines.append(f"- {h.name}: {h.gpu or 'GPU unknown'}, {price}, {h.billing} billing, "
                     f"{_idle_note(h)}, cap {h.max_hours:g} h; "
                     f"{state}")
    if (policy := lab.final_runtime) and FINAL_HOST in hosts:
        lines.append(f"- Long sealed final_eval on {FINAL_HOST}: use role engineer, compute remote "
                     f"and request the measured wall time in minutes (up to {policy.max_minutes:g}). "
                     f"A fresh {policy.lease_hours:g} h lease is required; wait for any open "
                     "remote lease to settle first.")
    if waiting := held(lab):
        lines.append(f"- waiting for the machine: {', '.join(o['order_id'] for o in waiting)}")
    return lines


# ---- orders -----------------------------------------------------------------------

def remote_order(lab: Lab, oid: str, o: Mapping[str, Any], minutes: float, kind: str,
                  charter: Charter) -> None:
    host = remote_host(lab)
    if host is None:
        return lab._reject(oid, "no remote machine is configured (remote.toml); run it "
                                 "on this machine or change the plan")
    if (active := remote_lease(lab)) is not None:
        if active.get("sealed_order"):
            return lab._reject(oid, "the remote lease is reserved for a sealed final evaluation")
        return dispatch_remote(lab, oid, o, minutes, kind, host, charter)
    worst = host.marginal_usd_per_hour * host.max_hours
    left = charter.budget_usd - lab.spend().usd
    if worst > left:
        return lab._reject(oid, f"starting {host.name} could cost up to ${worst:.2f} "
                                 f"({host.max_hours:g} h at {host.price_note}), more than "
                                 f"the ${left:.2f} left in the budget")
    lab.ledger.append("remote.held", oid, {"order_id": oid, "order": dict(o),
                                            "minutes": minutes, "kind": kind,
                                            "host": host.name})
    if host.start == "always_on":
        start_lease(lab, host, charter)
        return None
    if not remote_question_open(lab):
        ask_to_start(lab, host, charter, worst)
    return None

def dispatch_remote(lab: Lab, oid: str, o: Mapping[str, Any], minutes: float,
                     kind: str, host: Host, charter: Charter) -> None:
    params = {"remote": host.name}
    if kind == "final_eval":
        lab._submit_final_eval(oid, o, minutes, charter, params=params)
    else:
        lab.kernel.submit(lab._work_order(oid, o, minutes, params=params))

def remote_question_open(lab: Lab) -> bool:
    return any(q.payload.get("purpose") == "remote_start" for q in lab.questions().values())

def ask_to_start(lab: Lab, host: Host, charter: Charter, worst: float,
                  problem: str = "") -> None:
    from .lab import question_text

    lang = charter.chat_language
    n = len([e for e in lab._events("user.question")
             if e.payload.get("purpose") == "remote_start"]) + 1
    qid = f"remote-start-{n}"
    orders = ", ".join(o["order_id"] for o in held(lab))
    cost = (pick(lang, f"按 {host.price_note} 计，最多 {host.max_hours:g} 小时，最坏约 "
                       f"${worst:.2f}；"
                       + (f"空闲 {host.idle_minutes:g} 分钟后平台会关机。" if host.idle_minutes
                          else "空闲不关机，到时长上限或项目结束、暂停时平台会关机。")
                       + (f"平台失联且没有任务在跑超过 {host.watchdog_minutes:g} 分钟，"
                          "机器会自行关机。" if host.watchdog_minutes else ""),
                 f"At {host.price_note}, at most {host.max_hours:g} h: worst case about "
                 f"${worst:.2f}; "
                 + (f"the platform stops it after {host.idle_minutes:g} idle minutes."
                    if host.idle_minutes else "it is not stopped for idleness, only at the "
                    "cap or when the project ends or pauses.")
                 + (f" Out of touch with the platform and with no job running for "
                    f"{host.watchdog_minutes:g} minutes, it stops itself."
                    if host.watchdog_minutes else "")) if host.billing == "hourly" else
            pick(lang, "预付费租用：平台不会关机，也不计入项目花费。",
                 "Prepaid rental: the platform does not stop it or count it as spend."))
    text = pick(lang, f"工单 {orders} 要用远程机器 {host.name}（{host.gpu}）。请在服务商的"
                      f"控制台开机，开好后回复“{STARTED}”。{cost}",
                f"Orders {orders} need the remote machine {host.name} ({host.gpu}). Start "
                f"it in the provider's console, then answer \"{STARTED_EN}\". {cost}")
    if problem:
        text += "\n\n" + pick(lang, f"上次检查连不上：{problem}",
                              f"The last check could not reach it: {problem}")
    payload = {"qid": qid, "kind": "question", "purpose": "remote_start",
               "host": host.name, "text": text,
               "options": [pick(lang, STARTED, STARTED_EN), pick(lang, DECLINED, DECLINED_EN)],
               "default": pick(lang, DECLINED, DECLINED_EN)}
    lab.ledger.append("user.question", None, payload)
    lab._notify(pick(lang, f"需要开机：{host.name}", f"Start {host.name}"),
                 question_text(qid, payload))

def remote_replies(lab: Lab, charter: Charter) -> None:
    done = {e.payload["qid"] for e in lab._events("lab.remote_answer")}
    asked = {e.payload["qid"]: e.payload for e in lab._events("user.question")
             if e.payload.get("purpose") == "remote_start"}
    for e in lab._events("user.reply"):
        q = asked.get(e.payload["qid"])
        if q is None or q["qid"] in done:
            continue
        host = (lab.remote_hosts or {}).get(q["host"])
        started = e.payload["answer"].strip().lower() in (STARTED, STARTED_EN.lower())
        lab.ledger.append("lab.remote_answer", None, {"qid": q["qid"], "started": started})
        if host is None or not started:
            why = ("the user did not start the remote machine" if host is not None
                   else f"host {q['host']} is no longer configured")
            for o in held(lab):
                lab.ledger.append("remote.released", o["order_id"],
                                   {"order_id": o["order_id"], "dispatched": False})
                lab._reject(o["order_id"], why)
            continue
        start_lease(lab, host, charter)

def start_lease(lab: Lab, host: Host, charter: Charter) -> None:
    try:
        _open_lease(lab, host)
    except RemoteError as exc:
        lab.ledger.append("remote.unreachable", None, {"host": host.name,
                                                        "error": str(exc)[:500]})
        if host.start == "manual":
            ask_to_start(lab, host, charter, host.marginal_usd_per_hour * host.max_hours,
                               str(exc)[:300])
        else:
            for o in held(lab):
                lab.ledger.append("remote.released", o["order_id"],
                                   {"order_id": o["order_id"], "dispatched": False})
                lab._reject(o["order_id"], f"{host.name} is unreachable: {exc}")
        return
    for o in held(lab):
        lab.ledger.append("remote.released", o["order_id"],
                           {"order_id": o["order_id"], "dispatched": True})
        dispatch_remote(lab, o["order_id"], o["order"], o["minutes"], o["kind"], host,
                              charter)


def _open_lease(lab: Lab, host: Host, sealed_order: str = "") -> Event:
    facts = lab.remote_transport(host).probe()
    watchdog = ""
    if host.platform_stops and host.watchdog_minutes:
        try:
            lab.remote_transport(host).start_watchdog(host.watchdog_minutes * 60)
            watchdog = f"{host.watchdog_minutes:g} min"
        except RemoteError as exc:
            watchdog = f"not started: {str(exc)[:200]}"
    lab._remote_contact = lab.clock()
    n = len(lab._events(LEASE_STARTED)) + 1
    lease = {"id": f"remote-{host.name}-{n}", "provider": "remote",
             "spec": {"gpu": host.gpu, "max_hours": host.max_hours},
             "usd_per_hour": host.marginal_usd_per_hour,
             "started_at": lab.clock().isoformat(), "status": "running", "ssh": host.ssh,
             "meta": {"host": host.name, "provider": host.provider, "billing": host.billing,
                      "price": host.price_note, "watchdog": watchdog, **facts}}
    return lab.ledger.append(LEASE_STARTED, None, {
        "lease": lease, "order_id": None, "max_hours": host.max_hours,
        "worst_case_usd": host.marginal_usd_per_hour * host.max_hours,
        **({"sealed_order": sealed_order} if sealed_order else {})})


def reserve_final(lab: Lab, oid: str, minutes: float, deadline: datetime,
                  charter: Charter, policy: FinalRuntime) -> dict[str, Any]:
    host = (lab.remote_hosts or {}).get(FINAL_HOST)
    if host is None or host.start != "always_on":
        raise RemoteError(f"a long sealed final requires the always-on {FINAL_HOST}")
    if policy.lease_hours < host.max_hours:
        raise RemoteError("the sealed lease cap is below the host's default cap")
    if remote_busy(lab) or remote_question_open(lab):
        raise RemoteError("wait for pending remote work before reserving the sealed lease")
    active = remote_lease(lab)
    if active is not None and active.get("sealed_order") != oid:
        raise RemoteError("wait for the existing remote lease to settle before reserving "
                          "a new sealed lease")
    if active is None:
        if any(e.payload.get("sealed_order") == oid for e in lab._events(LEASE_STARTED)):
            raise RemoteError("this order's sealed lease has already ended")
        worst = host.marginal_usd_per_hour * policy.lease_hours
        left = charter.budget_usd - lab.spend().usd
        if worst > left:
            raise RemoteError(f"sealed lease could cost ${worst:.2f}; ${left:.2f} remains")
        try:
            event = _open_lease(lab, replace(host, max_hours=policy.lease_hours), oid)
        except RemoteError as exc:
            raise RemoteError(f"{host.name} is unreachable: {exc}") from exc
    else:
        event = _lease_event(lab, active)
    lease_seconds = event.payload["max_hours"] * 3600
    ends = deadline
    if lease_seconds < (deadline - event.ts).total_seconds():
        ends = event.ts + timedelta(seconds=lease_seconds)
    if (ends - lab.clock()).total_seconds() <= minutes * 60:
        stop_remote(lab, "insufficient time left for the sealed order")
        raise RemoteError("the full sealed order no longer fits before the lease or deadline")
    return {"remote": host.name, "sealed_lease": event.payload["lease"]["id"],
            "sealed_deadline": ends.isoformat()}


# ---- upkeep -----------------------------------------------------------------------

def _idle_note(h: Host) -> str:
    return (f"stopped after {h.idle_minutes:g} idle min" if h.idle_minutes
            else "not stopped for idleness")


def remote_busy(lab: Lab) -> bool:
    return bool(held(lab)) or any(
        not st.terminal and st.order.params.get("remote")
        for st in lab.ledger.orders().values())

def remote_upkeep(lab: Lab) -> None:
    """End the lease at its time cap, or when the machine has been idle long enough."""
    lease = remote_lease(lab)
    if lease is None:
        return
    host = (lab.remote_hosts or {}).get(lease["lease"]["meta"]["host"])
    started = _lease_event(lab, lease).ts
    now = lab.clock()
    if host is None:
        return stop_remote(lab, "the host is no longer configured")
    cap = float(lease["max_hours"]) if lease.get("sealed_order") else host.max_hours
    if (now - started).total_seconds() / 3600 >= cap:
        return stop_remote(lab, f"its {cap:g} h cap was reached")
    if oid := lease.get("sealed_order"):
        state = lab.ledger.orders().get(oid)
        if (state is not None and state.terminal) or any(
            e.kind == "lab.order_rejected" for e in lab.ledger.events(oid)
        ):
            return stop_remote(lab, "its sealed order ended")
    _keep_in_touch(lab, host, now)
    if remote_busy(lab) or host.billing != "hourly" or not host.idle_minutes:
        return None
    last = max([started, *(e.ts for e in lab._events("remote.call", "order.finished",
                                                      "order.cancelled")
                           if e.ts >= started)])
    if (now - last).total_seconds() / 60 < host.idle_minutes:
        return None
    try:
        transport = lab.remote_transport(host)
        running = [j for j in transport.jobs() if transport.job(j, 1)["state"] == "running"]
    except RemoteError:
        running = []
    if not running:
        stop_remote(lab, f"idle for {host.idle_minutes:g} minutes")
    return None

def _keep_in_touch(lab: Lab, host: Host, now: datetime) -> None:
    """Contact the machine a few times per watchdog period, so its watchdog (which stops a
    machine the platform has abandoned) sees the project loop is alive, also while the
    loop only waits for the user."""
    if not (host.platform_stops and host.watchdog_minutes):
        return
    last = lab._remote_contact
    if last is not None and (now - last).total_seconds() < host.watchdog_minutes * 60 / 4:
        return
    lab._remote_contact = now
    try:
        lab.remote_transport(host).contact()
    except RemoteError:
        pass  # unreachable for now: the next try is a quarter period later


def stop_remote(lab: Lab, reason: str) -> None:
    """End the open remote lease: bring results back, stop the machine if billed by the
    hour, and record the hours and the cost."""
    lease = remote_lease(lab)
    if lease is None:
        return
    name = lease["lease"]["meta"]["host"]
    host = (lab.remote_hosts or {}).get(name)
    pulled: list[str] = []
    stopped = problem = ""
    if host is not None:
        transport = lab.remote_transport(host)
        try:
            pulled = transport.pull("results", lab.kernel.project.workspace,
                                    exclude=("results/final",))
        except RemoteError as exc:
            problem = f"results not brought back: {exc}"
        if host.platform_stops:
            try:
                done = transport.shutdown()
                stopped = "stopped" if done.ok else f"stop failed: {done.stderr[:200]}"
            except RemoteError as exc:
                stopped = f"stop failed: {exc}"  # often the connection drops as it stops
    started = _lease_event(lab, lease).ts
    hours = max(0.0, (lab.clock() - started).total_seconds() / 3600)
    hours = min(hours, float(lease["max_hours"]))
    usd = hours * float(lease["lease"]["usd_per_hour"])
    lab.ledger.append(LEASE_ENDED, None, {
        "lease_id": lease["lease"]["id"], "hours": round(hours, 4), "usd": round(usd, 4),
        "reason": reason, "pulled": len(pulled), "stop": stopped, "problem": problem})
    charter = lab.charter()
    lang = charter.chat_language if charter else "en"
    note = pick(lang, "已经关机" if stopped == "stopped" else
                f"请到控制台确认是否已关机（{stopped or '平台不负责关机'}）",
                "it was stopped" if stopped == "stopped" else
                f"check in the console that it is off ({stopped or 'not stopped by the platform'})")
    lab._notify(pick(lang, f"远程机器 {name} 已结束使用", f"Remote machine {name} released"),
                 pick(lang, f"原因：{reason}。用时 {hours:.2f} 小时，约 ${usd:.2f}；"
                            f"取回 {len(pulled)} 个结果文件；{note}。{problem}",
                      f"Reason: {reason}. {hours:.2f} h, about ${usd:.2f}; {len(pulled)} "
                      f"result files brought back; {note}. {problem}"))


def _lease_event(lab: Lab, lease: Mapping[str, Any]) -> Event:
    return next(e for e in lab._events(LEASE_STARTED)
                if e.payload["lease"]["id"] == lease["lease"]["id"])
