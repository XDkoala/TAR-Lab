"""Park a remote Codex turn without completing the order or spending an attempt."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, replace

from tar_lab.core.ledger import Ledger
from tar_lab.core.workorder import Attempt, EventSink, Executor, Usage, WorkResult
from tar_lab.remote.config import RemoteError
from tar_lab.remote.monitor import watch


def run_remote(ledger: Ledger, executor: Executor, attempt: Attempt, emit: EventSink) -> WorkResult:
    start = time.monotonic()
    until = start + attempt.timeout_seconds
    order = attempt.order
    session = attempt.resume_session
    usage = Usage()
    turn = 0
    # Recover a parked job before starting any CLI. If a wake was already recorded,
    # preserve that receipt even for a fresh session after a failed resume.
    history = ledger.events(order.id)
    previous = next((e for e in reversed(history)
                     if e.kind in ("remote.waiting", "remote.woke")), None)
    pending = previous.payload["job_id"] if previous and previous.kind == "remote.waiting" else ""
    wake = previous.payload if previous and previous.kind == "remote.woke" else {}
    if session:
        usage = ledger.orders()[order.id].usage_by_session.get(session, Usage())

    def finish(result: WorkResult) -> WorkResult:
        return replace(result, wall_seconds=round(time.monotonic() - start, 1))

    def stop(reason: str) -> WorkResult:
        return finish(WorkResult("needs_help", reason, usage=usage, session_id=session))

    while True:
        if pending:
            try:
                outcome = watch(ledger, order, pending, until)
            except (RemoteError, OSError, ValueError) as exc:
                outcome = {"reason": "monitor_error", "detail": str(exc)[:300]}
            wake = {"job_id": pending, **outcome}
            emit("remote.woke", wake)
            if outcome["reason"] in ("monitor_error", "cancelled"):
                return stop(f"Remote job {pending}: {outcome}")
        if any(e.kind == "order.cancel_requested" for e in ledger.events(order.id)):
            return stop("Order cancelled.")
        left = until - time.monotonic()
        if left <= 0:
            return finish(WorkResult("limit_exceeded", "Order wall time elapsed.",
                                     usage=usage, session_id=session))
        context = ""
        if wake:
            context = ("Platform job receipt: " + json.dumps(wake) +
                       "\nInspect the job if needed. Collect and verify outputs. If time is "
                       "short, prioritize recovery and report partial results. Do not hand "
                       "off this job again or automatically rerun it.")
        folder = attempt.attempt_dir
        if turn:
            folder = folder / f"resume-{turn}"
            emit("remote.resuming", {"turn": turn, "job_id": wake["job_id"]})
        result = executor.run(replace(attempt, attempt_dir=folder, timeout_seconds=left,
                                      resume_session=session, remote_wakeup=context), emit)
        # A CLI failure may have produced no turn.completed. Never erase booked usage.
        if session and result.session_id == session and result.usage.total_tokens < usage.total_tokens:
            result = replace(result, usage=executor.session_usage(session) or usage)
        if result.status != "wait_remote":
            return finish(result)
        session, usage = result.session_id, result.usage
        pending = result.summary.strip()
        if not session or not pending or pending == wake.get("job_id"):
            return stop("Missing session, missing job id or repeated handoff.")
        emit("order.usage", {"session_id": session, "usage": asdict(usage)})
        emit("remote.waiting", {"job_id": pending, "session_id": session})
        turn += 1
