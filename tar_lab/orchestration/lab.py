"""Project loop: runs work orders, wakes the main agent on ledger events, handles the user.

Everything the loop knows comes from the ledger, so a killed loop resumes where it stopped:
unanswered wake-up events trigger a new decision, and the last decision is re-applied
idempotently in case the loop died halfway through applying it.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypeVar, cast

from tar_lab.agents.main_agent import (
    MATERIALS,
    Decision,
    JsonModel,
    MainAgent,
    Question,
    compact,
)
from tar_lab.agents.roles import ROLES
from tar_lab.core import autonomy, preflight, seal
from tar_lab.core.charter import (
    APPROVAL_POINTS,
    AUTONOMY_LEVELS,
    ENTRIES,
    Charter,
    Entry,
    with_required_points,
)
from tar_lab.core.families import family
from tar_lab.core.ledger import Event, Ledger, messages_read_through
from tar_lab.core.pricing import Spend, project_spend
from tar_lab.core.workorder import Limits, Usage, WorkOrder
from tar_lab.evolution import patches
from tar_lab.i18n import pick
from tar_lab.integrations.ai_scientist.task import task_problems
from tar_lab.integrations.cli_agents.process import quota_error
from tar_lab.memory import recall
from tar_lab.memory.store import Memory, profile_brief
from tar_lab.memory.store import brief as memory_brief
from tar_lab.remote.config import Host, RemoteError
from tar_lab.remote.transport import Transport

from . import offline, remote_lab
from .kernel import Kernel
from .notify import ConsoleNotifier, NotificationError, Notifier
from .remote_lab import REMOTE_ROLES

_T = TypeVar("_T")


# Roles whose clean finish is routine enough for the dispatcher; designer, reviewer and
# analyst results need the main agent's judgement.
ROUTINE_ROLES = frozenset({"researcher", "engineer", "writer"})
INTERIM_REVIEW_TIER = "medium"


def _main_only(decision: Decision) -> str:
    """Why a dispatcher decision must go to the main agent instead ("" if it may stand)."""
    if decision.ask_user:
        return "asks the user"
    if decision.finish:
        return "proposes to finish"
    if decision.charter_changes:
        return "changes the charter"
    if decision.cancel_orders:
        return "cancels orders"
    if any(o.get("kind") == "offline" for o in decision.orders):
        return "delegates an offline queue"
    if any(o.get("kind") == "final_eval" for o in decision.orders):
        return "dispatches the final evaluation"
    return ""


def _executor_of(agent: MainAgent) -> str:
    return str(getattr(agent.model, "name", "main-agent"))


def _model_of(agent: MainAgent) -> str:
    return str(getattr(agent.model, "model", ""))


LabStatus = Literal["intake", "working", "busy", "waiting", "error", "finished", "suspended"]
WAKE = frozenset({"project.charter", "project.resumed", "order.finished", "order.cancelled",
                  "offline.finished",
                  "user.reply", "user.message", "order.over_budget", "lab.idle",
                  "maintenance.verified", "maintenance.failed", "maintenance.reloaded",
                  "lab.deadline", "lab.question_held", "lab.budget", "lab.order_rejected",
                  "lab.human_review_answer", "lab.charter_proposal_answer"})
# While orders run, only these (and urgent user messages) wake the main agent at once.
BUSY_WAKE = frozenset({"order.finished", "order.cancelled", "lab.question_held"})
BUSY_POLL_SECONDS = 5.0
REMINDER_HOURS = (1.0, 4.0, 12.0, 24.0)
MAX_ORDER_MINUTES = 90.0
MAX_IDLE_WAKES = 3
MAX_DECISION_ERRORS = 3
LITERATURE_ALERT_HOURS = 6.0
FINISH_YES = "确认结束项目"
FINISH_NO = "不结束，继续工作（请写明方向）"
FINISH_YES_EN = "Finish the project"
FINISH_NO_EN = "Keep working (say what next)"
TOPIC_SUMMARY = "reports/topic_summary.md"
SUMMARY_MAX_CHARS = 4000
DEEP_SEARCH = "launch_deep_search"
BUDGET_WARN_FRACTION = 0.8
BUDGET_NO = "不追加，用现有结果收尾"
BUDGET_NO_EN = "No more budget; wrap up with what we have"
CHARTER_YES = "同意修改"
CHARTER_NO = "不同意，保持原样"
CHARTER_YES_EN = "Agree to the change"
CHARTER_NO_EN = "Disagree; keep the charter"
MAX_PARALLEL_ORDERS = 3
ENGINE_EXECUTOR = "ai-scientist"
ENGINE_RUNS = "engine_runs"
ENGINE_MAX_CYCLES = 20
ENGINE_MINUTES_PER_CYCLE = 10.0
RERUN_YES = "允许重跑（记进账本，论文里披露）"
RERUN_NO = "不允许重跑"
RERUN_YES_EN = "Allow the rerun (logged and disclosed)"
RERUN_NO_EN = "No rerun"
# Roles whose orders may use the GPU run one at a time; the rest run alongside them.
EXCLUSIVE_ROLES = frozenset({"engineer"})
MAX_APPROVAL_HOLDS = 2
HUMAN_DIR = "human"
HUMAN_REVIEW_DIR = "reports/human_review"
HUMAN_REVIEW_MINUTES = 30.0
ADOPT = "采纳审查意见"
ADOPT_EN = "Adopt the review"
OVERRIDE = "不采纳（请写明理由）"
OVERRIDE_EN = "Do not adopt (say why)"
# Offered on approvals of points the user may decide themselves; only this (or ``own=True``)
# makes a reply the user's own content, which a reviewer then checks.
OWN = "我自己给出（写在冒号后面）："
OWN_EN = "My own (write it after the colon):"
MEMORY_RECALL = 5
MEMORY_PER_ORDER = 3
# Roles whose orders get the user's research profile (topic, design, writing and review work).
PROFILE_ROLES = frozenset({"researcher", "designer", "writer", "reviewer"})
_MATERIAL_LABELS = {"evidence": ("证据", "Evidence"), "risks": ("风险", "Risks"),
                    "recommendation": ("推荐", "Recommendation"),
                    "objections": ("AI 的反对意见", "Objections")}
# What the reviewer checks in a decision the user made themselves (requirements §6).
HUMAN_REVIEW_GOALS = {
    "topic": ("Try to refute the novelty of the direction the user chose: find the closest "
              "prior work (deep search when available) and say whether it is taken; estimate "
              "whether compute, data and time within the charter suffice."),
    "experiment_plan": ("Check the user's experiment plan for rigor: data leakage, unfair or "
                        "missing baselines, number of random seeds, statistical power, missing "
                        "ablations, and whether the evaluation protocol is fixed before results "
                        "are seen."),
    "claims": ("Check the user's conclusions and claims against the results files: does any "
               "claim go beyond what the data supports, and does each number match "
               "`results/`?"),
    "paper_final": ("Check the user's final wording of the paper against the results: does any "
                    "statement go beyond the data, does each number match `results/`?"),
}


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class IntakeQuestion:
    qid: str
    question: Question
    answer: str | None


@dataclass(frozen=True)
class IntakeView:
    """``new`` (no idea yet) -> ``asking`` (the main agent writes questions) -> ``answering``
    -> ``drafting`` (it writes the charter) -> ``confirming`` -> ``done``."""

    state: Literal["new", "asking", "answering", "drafting", "confirming", "done"]
    idea: str
    questions: tuple[IntakeQuestion, ...]
    draft: Charter | None
    feedback: tuple[str, ...]
    entry: Entry = "idea"
    inputs: tuple[str, ...] = ()
    memory: str = ""  # what the research memory recalled for this idea

    @property
    def open(self) -> tuple[IntakeQuestion, ...]:
        return tuple(q for q in self.questions if q.answer is None)

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "idea": self.idea,
                "questions": [{"qid": q.qid, **asdict(q.question), "answer": q.answer}
                              for q in self.questions],
                "draft": self.draft.to_dict() if self.draft else None,
                "feedback": list(self.feedback), "entry": self.entry,
                "inputs": list(self.inputs), "memory": self.memory}


@dataclass
class Lab:
    kernel: Kernel
    agent: MainAgent
    notifier: Notifier = field(default_factory=ConsoleNotifier)
    tiers: Mapping[str, str] = field(
        default_factory=lambda: {"high": "codex", "medium": "codex", "low": "codex"})
    clock: Callable[[], datetime] = _now
    # Run work orders on a background thread so messages, timers and cancellations are
    # handled while an order runs. Tests use the synchronous mode.
    threaded: bool = True
    # Ending a project is the user's decision: ``finish`` becomes a confirmation question.
    confirm_finish: bool = True
    max_parallel: int = MAX_PARALLEL_ORDERS
    _offline_checked: datetime | None = field(default=None, init=False)
    # Check each stage's host tools before dispatching it (tar_lab.core.preflight).
    check_requirements: bool = False
    # Optional second main agent on a cheaper model for routine wake-ups (see ``_route``).
    dispatcher: MainAgent | None = None
    # Venue facts from public data (tar_lab.tools.venues): a brief for the intake, and the
    # facts about the charter's target venue. ``None`` (tests) leaves them out.
    venue_brief: Callable[[str, datetime], str] | None = None
    venue_facts: Callable[[str, datetime], dict[str, Any]] | None = None
    # The user's research memory across projects (tar_lab.memory); ``None`` leaves it out.
    memory: Memory | None = None
    # Remote GPU machines (tar_lab.remote, ``remote.toml``); ``None`` or empty: none.
    remote_hosts: Mapping[str, Host] | None = None
    remote_transport: Callable[[Host], Transport] = Transport
    final_runtime: remote_lab.FinalRuntime | None = None
    _workers: dict[str, threading.Thread] = field(default_factory=dict, init=False, repr=False)
    _recovered: bool = field(default=False, init=False, repr=False)
    _remote_contact: datetime | None = field(default=None, init=False, repr=False)
    _findings: list[preflight.Finding] | None = field(default=None, init=False, repr=False)

    @property
    def ledger(self) -> Ledger:
        return self.kernel.ledger

    # ---- ledger views -------------------------------------------------------------------

    def _events(self, *kinds: str) -> list[Event]:
        return [e for e in self.ledger.events() if not kinds or e.kind in kinds]

    def charter(self) -> Charter | None:
        events = self._events("project.charter", "project.charter_changed")
        return Charter.from_dict(events[-1].payload["charter"]) if events else None

    def status(self) -> LabStatus | None:
        """Terminal or blocked states; ``None`` while the project is active."""
        events = self._events("project.charter", "project.finished", "project.suspended",
                              "project.resumed")
        if not events:
            return "intake"
        last = events[-1].kind
        if any(e.kind == "project.finished" for e in events):
            return "finished"
        return "suspended" if last == "project.suspended" else None

    def questions(self) -> dict[str, Event]:
        """Open questions by id."""
        answered = {e.payload["qid"] for e in self._events("user.reply")}
        return {e.payload["qid"]: e for e in self._events("user.question")
                if e.payload["qid"] not in answered}

    # ---- intake and user actions --------------------------------------------------------

    # The intake is event-driven: each model step and each user input is a ledger event, so
    # any front end (terminal, HTTP, chat) can drive it and a restart continues where it
    # stopped. ``start`` runs the whole intake in a terminal on top of the same steps.

    def start(self, idea: str, ask: Callable[[Question], str],
              confirm: Callable[[Charter], bool], *, entry: Entry = "idea",
              inputs: Sequence[str] = ()) -> Charter | None:
        if self.status() != "intake":
            raise RuntimeError("project already has a charter")
        self.submit_idea(idea, entry, inputs)
        while True:
            view = self.intake()
            if view.state in ("asking", "drafting"):
                self.advance_intake()
            elif view.state == "answering":
                for q in view.open:
                    self.answer_intake(q.qid, ask(q.question).strip() or q.question.default)
            elif view.state == "confirming":
                assert view.draft is not None
                if confirm(view.draft):
                    return self.confirm_charter()
                self.reject_charter()
                return None
            else:
                return self.charter()

    def submit_idea(self, idea: str, entry: Entry = "idea", inputs: Sequence[str] = ()) -> None:
        """Start (or restart) the intake with ``idea``; a repeat of the same idea is a no-op.
        ``entry`` is where the project starts (requirements §4); ``inputs`` are
        workspace-relative paths of what it starts from (see ``projects.attach_inputs``)."""
        if entry not in ENTRIES:
            raise ValueError(f"unknown entry {entry!r}; one of {', '.join(ENTRIES)}")
        if self.status() != "intake":
            raise RuntimeError("project already has a charter")
        created = self._events("project.created")
        last = created[-1].payload if created else None
        if last is None or (idea and (last["idea"], last.get("entry", "idea"),
                                      last.get("inputs", [])) != (idea, entry, list(inputs))):
            self.ledger.append("project.created", None,
                               {"idea": idea, "entry": entry, "inputs": list(inputs)})

    def intake(self) -> IntakeView:
        """Where the intake stands, from the events of its current round."""
        if self.charter() is not None:
            return IntakeView("done", "", (), None, ())
        events = self._intake_events()
        if not events:
            return IntakeView("new", "", (), None, ())
        idea = events[0].payload["idea"]
        start = {"entry": events[0].payload.get("entry", "idea"),
                 "inputs": tuple(events[0].payload.get("inputs", ())),
                 "memory": self._recalled()}
        asked = [e for e in events if e.kind == "intake.questions"]
        if not asked:
            return IntakeView("asking", idea, (), None, (), **start)
        replies = {e.payload["qid"]: e.payload["answer"]
                   for e in events if e.kind == "intake.reply"}
        questions = tuple(IntakeQuestion(q["qid"], Question(
            q["key"], q["text"], tuple(q["options"]), q["default"]), replies.get(q["qid"]))
            for q in asked[-1].payload["questions"])
        feedback = tuple(e.payload["feedback"] for e in events
                         if e.kind == "intake.rejected" and e.payload.get("feedback"))
        if any(q.answer is None for q in questions):
            return IntakeView("answering", idea, questions, None, feedback, **start)
        last = next((e for e in reversed(events)
                     if e.kind in ("intake.draft", "intake.rejected")), None)
        if last is None or last.kind == "intake.rejected":
            return IntakeView("drafting", idea, questions, None, feedback, **start)
        return IntakeView("confirming", idea, questions,
                          Charter.from_dict(last.payload["charter"]), feedback, **start)

    def _intake_events(self) -> list[Event]:
        """Events since the intake's last (re)start: the latest idea, or a rejection
        without feedback, which asks the questions again."""
        events = self._events()
        starts = [i for i, e in enumerate(events) if e.kind == "project.created"
                  or (e.kind == "intake.rejected" and not e.payload.get("feedback"))]
        if not starts:
            return []
        begin = starts[-1]
        idea = next(e for e in reversed(events[:begin + 1]) if e.kind == "project.created")
        return [idea, *(e for e in events[begin + 1:] if e.kind.startswith("intake."))]

    def advance_intake(self) -> IntakeView:
        """Run the main agent for the intake's next step, if it needs one (questions or a
        charter draft); returns the new state. Blocks for the model call."""
        view = self.intake()
        pi_dir = self.kernel.project.root / "pi"
        if self.check_requirements and view.state in ("asking", "drafting"):
            self._capabilities()
        if view.state == "asking":
            brief = "\n\n".join(filter(None, (self._venue_brief(view.idea), self._profile(),
                                               self._recall(view.idea))))
            (questions, usage), model = self._call_main(
                lambda a: a.intake_questions(view.idea, pi_dir / "intake-questions", brief,
                                             view.entry))
            round_no = len(self._events("intake.questions")) + 1
            self.ledger.append("intake.questions", None, {
                "questions": [{"qid": f"intake{round_no}-{i + 1}-{q.key}", **asdict(q)}
                              for i, q in enumerate(questions)],
                "usage": asdict(usage), "model": model})
        elif view.state == "drafting":
            answers = [(q.question, q.answer or q.question.default) for q in view.questions]
            if not view.feedback:  # the record of this round's answers, once
                self.ledger.append("intake.answers", None, {
                    "answers": [{**asdict(q), "answer": a} for q, a in answers],
                    "model": self._events("intake.questions")[-1].payload.get("model")})
            notes = [(Question("feedback", "The user's feedback on the previous charter draft",
                               (), ""), text) for text in view.feedback]
            brief = "\n\n".join(filter(None, (
                self._latest_venue_brief() or self._venue_brief(view.idea), self._profile(),
                view.memory)))
            (charter, usage), model = self._call_main(
                lambda a: a.draft_charter(view.idea, [*answers, *notes],
                                          pi_dir / "intake-charter", brief, view.entry))
            self.ledger.append("intake.draft", None, {
                "charter": charter.to_dict(), "usage": asdict(usage), "model": model})
        return self.intake()

    def answer_intake(self, qid: str, answer: str) -> None:
        view = self.intake()
        q = next((q for q in view.open if q.qid == qid), None)
        if view.state != "answering" or q is None:
            raise KeyError(f"no open intake question {qid}")
        self.ledger.append("intake.reply", None,
                           {"qid": qid, "answer": answer.strip() or q.question.default})

    def confirm_charter(self) -> Charter:
        view = self.intake()
        if view.state != "confirming" or view.draft is None:
            raise RuntimeError(f"no charter draft to confirm (intake is {view.state})")
        draft = self._events("intake.draft")[-1]
        self.ledger.append("project.charter", None, {"charter": view.draft.to_dict(),
                                                     "model": draft.payload.get("model")})
        self._record_venue(view.draft)
        return view.draft

    def reject_charter(self, feedback: str = "") -> None:
        """Reject the draft. With ``feedback`` the main agent redrafts it; without, the
        intake starts over with new questions."""
        view = self.intake()
        if view.state != "confirming" or view.draft is None:
            raise RuntimeError(f"no charter draft to reject (intake is {view.state})")
        self.ledger.append("intake.rejected", None, {"charter": view.draft.to_dict(),
                                                     "feedback": feedback.strip()})

    def _recall(self, idea: str) -> str:
        """Search the research memory for the idea once per intake round and record what
        it found, so the user sees it and the drafts can use it."""
        if self.memory is None:
            return ""
        agent = self._picker()
        n = len(self._events("memory.recalled")) + 1
        got = recall.pick(agent.model, self.memory, idea, MEMORY_RECALL,
                          cwd=self.kernel.project.root,
                          log_dir=self.kernel.project.root / "pi" / f"memory-recall-{n:03d}")
        text = memory_brief(got.entries, why=got.why)
        self.ledger.append("memory.recalled", None, {
            "query": idea[:2000], **got.record(), "text": text,
            **self._pick_usage(got.usage, agent)})
        self._memory_problems()
        return text

    def _picker(self) -> MainAgent:
        """Who picks memory entries: the cheaper dispatcher when there is one."""
        if self.dispatcher is not None and _executor_of(self.dispatcher) not in \
                self.kernel.unavailable():
            return self.dispatcher
        return self._main()

    @staticmethod
    def _pick_usage(usage: Usage, agent: MainAgent) -> dict[str, Any]:
        return {"usage": asdict(usage), "model": _model_of(agent)} if usage.total_tokens else {}

    def _profile(self) -> str:
        """The user's research profile as a prompt section. Each version used is recorded
        (text and hash), so the ledger shows what the agents were told."""
        if self.memory is None:
            return ""
        text = self.memory.profile()
        last = self._events("memory.profile")
        if text and (not last or last[-1].payload["text"] != text):
            self.ledger.append("memory.profile", None, {
                "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest(),
                "path": str(self.memory.profile_path)})
        return profile_brief(text)

    def _used_profile(self) -> str:
        last = self._events("memory.profile")
        return profile_brief(last[-1].payload["text"]) if last else ""

    def _pick_for_orders(self, seq: int, orders: Mapping[str, Mapping[str, Any]]) -> None:
        """Pick memory entries for a decision's new orders in one call, once per decision
        (``memory.picked``); ``_work_order`` attaches them."""
        if self.memory is None or not orders or any(
                e.payload["decision_seq"] == seq for e in self._events("memory.picked")):
            return
        agent = self._picker()
        queries = {oid: f"{o['role']}: {o['goal']}\nDeliverables: {', '.join(o['deliverables'])}"
                   for oid, o in orders.items()}
        got, usage = recall.pick_many(agent.model, self.memory, queries, MEMORY_PER_ORDER,
                                      cwd=self.kernel.project.root,
                                      log_dir=self.kernel.project.root / "pi"
                                      / f"memory-pick-{seq}")
        if usage.total_tokens or any(p.entries or p.error for p in got.values()):
            self.ledger.append("memory.picked", None, {
                "decision_seq": seq, "orders": {k: p.record() for k, p in got.items()},
                **self._pick_usage(usage, agent)})

    def _memory_problems(self) -> None:
        """Tell the user once about memory files the last search had to skip or read in part."""
        if self.memory is None or not self.memory.problems:
            return
        told = self._events("memory.problems")
        if told and told[-1].payload["problems"] == self.memory.problems:
            return
        self.ledger.append("memory.problems", None, {"root": str(self.memory.root),
                                                     "problems": list(self.memory.problems)})
        self._notify("Research memory: files to fix", f"{self.memory.root}\n"
                     + "\n".join(f"- {p}" for p in self.memory.problems))

    def _recalled(self) -> str:
        events = self._intake_events()
        if not events and (created := self._events("project.created")):
            events = created[-1:]
        recalled = [e for e in self._events("memory.recalled") if events and e.seq > events[0].seq]
        return str(recalled[-1].payload["text"]) if recalled else ""

    def _latest_venue_brief(self) -> str:
        briefs = [e for e in self._events("venue.brief") if "text" in e.payload]
        return str(briefs[-1].payload["text"]) if briefs else ""

    def _venue_brief(self, idea: str) -> str:
        if self.venue_brief is None:
            return ""
        try:
            text = self.venue_brief(idea, self.clock())
        except Exception as exc:  # noqa: BLE001 - public data is optional for the intake
            self.ledger.append("venue.brief", None, {"error": f"{type(exc).__name__}: {exc}"})
            return ""
        self.ledger.append("venue.brief", None, {"text": text})
        return text

    def _record_venue(self, charter: Charter) -> None:
        """Look the charter's target venue up once per value (again after a change)."""
        if self.venue_facts is None:
            return
        last = self._events("venue.facts")
        if last and last[-1].payload.get("query") == charter.target_venue:
            return
        try:
            facts = self.venue_facts(charter.target_venue, self.clock())
        except Exception as exc:  # noqa: BLE001 - recorded; the agents fall back to the CLI
            facts = {"query": charter.target_venue, "resolved": None, "lines": [],
                     "warnings": [f"venue lookup failed: {type(exc).__name__}: {exc}"]}
        self.ledger.append("venue.facts", None, facts)

    def reply(self, qid: str, answer: str, *, auto: bool = False, own: bool = False) -> None:
        """Answer an open question. A reply is the user's own content (their own topic,
        plan or claims, which a reviewer then checks) only with ``own`` or when it starts
        with the "my own" option; anything else is a choice or a comment. Not adopting a
        review needs a reason."""
        question = self.questions().get(qid)
        if question is None:
            raise KeyError(f"no open question {qid}")
        q, point = question.payload, question.payload.get("point")
        if not auto and (rest := _after(answer, (OWN, OWN_EN))) is not None:
            answer, own = rest, True
        if own and not answer.strip():
            raise ValueError("write your own answer, not just the option")
        if q.get("purpose") == "human_review":
            answer = _review_answer(answer)
        self.ledger.append("user.reply", None, {"qid": qid, "answer": answer, "auto": auto})
        if not auto and own and q.get("kind") == "approval" and point in HUMAN_REVIEW_GOALS:
            self.ledger.append("lab.human_input", None, {
                "point": point, "source": "reply", "qid": qid, "text": answer.strip()})

    def resume(self) -> None:
        if self.status() != "suspended":
            raise RuntimeError("project is not suspended")
        self.ledger.append("project.resumed", None, {})

    def say(self, text: str, *, now: bool = False) -> Event:
        """Message the main agent. ``now`` wakes it even while a work order is running."""
        return self.ledger.append("user.message", None, {"text": text, "now": now})

    def pause(self) -> None:
        """Suspend once the running work order (if any) has finished."""
        self.ledger.append("project.pause_requested", None, {})

    def stop(self) -> list[str]:
        """Cancel running work orders now and suspend; returns the cancelled ids."""
        running = [oid for oid, st in self.ledger.orders().items() if st.status == "running"]
        for oid in running:
            self.kernel.cancel(oid, "stopped by the user")
        self.pause()
        return running

    # ---- the loop -----------------------------------------------------------------------

    def run(self, poll_seconds: float = 30.0,
            sleep: Callable[[float], None] = time.sleep, *,
            through_intake: bool = False) -> LabStatus:
        """Drive the project until it finishes or is suspended. ``through_intake`` also waits
        for the user during the intake (for front ends that answer through the ledger)
        instead of returning ``"intake"``."""
        while True:
            status = self.step()
            if status == "intake" and through_intake:
                sleep(min(poll_seconds, BUSY_POLL_SECONDS))
                continue
            if status in ("finished", "suspended", "intake"):
                self._join_worker()
                return status
            if status in ("waiting", "error"):
                sleep(poll_seconds)
            elif status == "busy":
                sleep(min(poll_seconds, BUSY_POLL_SECONDS))

    def step(self) -> LabStatus:
        """One pass of the loop. A step that ends or suspends the project also ends the
        remote lease, so no caller leaves a billed machine running."""
        status = self._step()
        if status in ("finished", "suspended") and not offline.active(self):
            remote_lab.stop_remote(self, f"the project is {status}")
        return status

    def _step(self) -> LabStatus:
        status = self.status()
        if status == "intake":
            # A front end drives the intake through the ledger; the loop runs its model steps.
            if self.intake().state in ("asking", "drafting"):
                self.advance_intake()
                return "working"
            return "intake"
        if status is not None:
            return status
        charter = self.charter()
        assert charter is not None
        if delegated := offline.active(self):
            if self._offline_checked is None or (
                    self.clock() - self._offline_checked).total_seconds() >= 40:
                try:
                    offline.sync(self, delegated)
                except offline.ERRORS as exc:
                    last = self._events("offline.sync_error")
                    if not last or last[-1].payload.get("error") != str(exc)[:400]:
                        self.ledger.append("offline.sync_error", delegated.order_id,
                                           {"error": str(exc)[:400]})
                self._offline_checked = self.clock()
            if self._urgent_message() and self._executor_available_for_offline_message():
                return self._decide(charter)
            return "busy"
        busy = bool(self._running())
        if not busy and not self._recovered:
            self.kernel.recover()  # only orders left by a previous, dead loop
            self._recovered = True
            self._preflight_report(charter)
        patches.handle_replies(self.ledger)
        # Timers first: a timeout default that confirms finishing is applied in the same step.
        if self._timers(charter) == "suspended":
            return "suspended"
        decisions = self._events("pi.decision")
        if decisions:
            self._apply(decisions[-1], charter)
            if offline.active(self):
                return "busy"  # recovery just delegated the lease, skip ordinary upkeep
            if (status := self.status()) is not None:
                return status
        self._check_deadline(charter)
        self._literature_alerts(charter)
        self._executor_alerts(charter)
        self._budget_replies(self.charter() or charter)
        self._charter_replies(self.charter() or charter)
        self._rerun_replies(charter)
        remote_lab.remote_replies(self, charter)
        remote_lab.remote_upkeep(self)
        self._human_review_replies()
        self._human_reviews(charter)
        self._verify_seals(charter)
        self._digest(charter)
        charter = self.charter() or charter
        self._record_venue(charter)
        exhausted = self._budget(charter)
        agent_down = _executor_of(self._main()) in self.kernel.unavailable()
        if not agent_down and (self._urgent_message() or (busy and self._settled())):
            return self._decide(charter)
        if self._pause_requested():
            return "busy" if busy else self._suspend("Paused by the user.")
        if not self._urgent() and not exhausted:
            startable = self._startable()
            if startable and not self.threaded:
                self.kernel.run_order(startable[0])
                return "working"
            for oid in startable:
                worker = threading.Thread(target=self.kernel.run_order, args=(oid,), daemon=True)
                self._workers[oid] = worker
                worker.start()
            busy = busy or bool(startable)
        if busy:
            return "busy"
        if self._needs_decision():
            return "waiting" if agent_down else self._decide(charter)
        if self.questions():
            return "waiting"
        if self._has_pending() and not exhausted:
            return "waiting"  # held until an executor is available again
        return self._idle()

    # ---- research memory ----------------------------------------------------------------

    def _shown_memory(self) -> set[str]:
        """Ids of the memory entries this project's agents were shown."""
        return {i for e in self._events("memory.recalled", "memory.attached")
                for i in e.payload.get("ids", [])}

    def _record_drafts(self, drafts: list[dict[str, Any]], seq: int | None) -> list[str]:
        start = len([d for e in self._events("memory.drafted") for d in e.payload["drafts"]])
        items = [{"draft_id": f"d{start + i}", **d} for i, d in enumerate(drafts, 1)]
        self.ledger.append("memory.drafted", None, {"decision_seq": seq, "drafts": items})
        return [d["draft_id"] for d in items]

    def draft_memories(self) -> list[str]:
        """Have the main agent draft memory entries now, for a project in any state (one
        that was stopped or failed, too); returns the new draft ids."""
        charter = self.charter()
        if charter is None:
            raise RuntimeError("the project has no charter")
        n = len(self._events("memory.drafted")) + 1
        (drafts, usage), model = self._call_main(lambda a: a.draft_memories(
            self.context(charter), self.kernel.project.root / "pi" / f"memory-{n:03d}"))
        self.ledger.append("pi.memory", None, {"usage": asdict(usage), "model": model,
                                               "count": len(drafts)})
        return self._record_drafts(drafts, None)

    def memory_drafts(self) -> list[dict[str, Any]]:
        """Every draft with its ``state``: pending, accepted (with ``entry_id``) or rejected."""
        decided = {e.payload["draft_id"]: e for e in self._events("memory.accepted",
                                                                  "memory.rejected")}
        out = []
        for e in self._events("memory.drafted"):
            for d in e.payload["drafts"]:
                done = decided.get(d["draft_id"])
                state = ("pending" if done is None else
                         "accepted" if done.kind == "memory.accepted" else "rejected")
                out.append({**d, "state": state,
                            "entry_id": done.payload.get("entry_id") if done else None})
        return out

    def accept_memory(self, draft_id: str, **edits: Any) -> str:
        """Store a draft (optionally edited: kind, title, text, tags) in the research memory;
        the entry names this project and what the draft's evidence points to."""
        if self.memory is None:
            raise RuntimeError("no research memory configured")
        draft = next((d for d in self.memory_drafts() if d["draft_id"] == draft_id), None)
        if draft is None or draft["state"] != "pending":
            raise KeyError(f"no pending memory draft {draft_id}")
        draft = {**draft, **{k: v for k, v in edits.items() if v is not None}}
        charter = self.charter()
        root = self.kernel.project.root
        entry = self.memory.add(
            draft["kind"], draft["title"], draft["text"],
            {"title": charter.title if charter else "", "root": str(root),
             "ledger": str(self.ledger.path)},
            self._sources(draft.get("evidence", [])), draft.get("tags", []))
        self.ledger.append("memory.accepted", None, {"draft_id": draft_id, "entry_id": entry.id})
        return entry.id

    def reject_memory(self, draft_id: str) -> None:
        if not any(d["draft_id"] == draft_id and d["state"] == "pending"
                   for d in self.memory_drafts()):
            raise KeyError(f"no pending memory draft {draft_id}")
        self.ledger.append("memory.rejected", None, {"draft_id": draft_id})

    def _sources(self, evidence: Sequence[str]) -> list[dict[str, Any]]:
        """Evidence as traceable sources: an order id becomes its ledger events, a path the
        file's hash."""
        orders = self.ledger.orders()
        ws = self.kernel.project.workspace
        out: list[dict[str, Any]] = []
        for item in evidence:
            item = str(item).strip()
            if item in orders:
                seqs = [e.seq for e in self.ledger.events(item)
                        if e.kind in ("order.created", "order.finished")]
                st = orders[item]
                out.append({"order": item, "event_seqs": seqs, "status": st.status,
                            "summary": st.result.summary[:300] if st.result else ""})
                continue
            path = (ws / item).resolve()
            if path.is_file() and path.is_relative_to(ws.resolve()):
                out.append({"file": item, "sha256": seal._sha256(path)})
            else:
                out.append({"note": item})
        return out

    # ---- decision digest ------------------------------------------------------------------

    def _digest(self, charter: Charter) -> None:
        """Every ``digest_hours``: progress, spend, problems and what waits for the user, in
        one message; nothing is sent when there is neither news nor a pending decision."""
        if charter.digest_hours <= 0:
            return
        last = self._events("lab.digest")
        since = last[-1] if last else self._events("project.charter")[0]
        if (self.clock() - since.ts).total_seconds() < charter.digest_hours * 3600:
            return
        lines = digest_lines(self, charter, since.seq)
        if not lines:
            return
        text = "\n".join(lines)
        self.ledger.append("lab.digest", None, {"text": text})
        self._notify(pick(charter.chat_language, f"决策简报：{charter.title}",
                          f"Digest: {charter.title}"), text)

    # ---- internals ----------------------------------------------------------------------

    def _notify(self, subject: str, body: str) -> None:
        try:
            self.notifier.notify(subject, body)
        except NotificationError as exc:
            self.ledger.append("notify.failed", None, {"subject": subject, "error": str(exc)})
        else:
            self.ledger.append("notify.sent", None, {"subject": subject})

    def _last_seq(self, kind: str) -> int:
        events = self._events(kind)
        return events[-1].seq if events else 0

    def _join_worker(self) -> None:
        for worker in list(self._workers.values()):
            worker.join()
        self._workers.clear()

    def _running(self) -> dict[str, threading.Thread]:
        self._workers = {oid: w for oid, w in self._workers.items() if w.is_alive()}
        return self._workers

    def _startable(self) -> list[str]:
        """Orders to start now, oldest first: at most ``max_parallel`` running in all, one
        GPU order at a time, none on an executor that is out of quota."""
        orders, unavailable = self.ledger.orders(), self.kernel.unavailable()
        gpu_busy = any(_exclusive(orders[oid].order) for oid in self._workers if oid in orders)
        picked: list[str] = []
        for oid, st in orders.items():
            if len(self._workers) + len(picked) >= self.max_parallel:
                break
            if (st.status not in ("pending", "interrupted") or oid in self._workers
                    or st.order.executor in unavailable):
                continue
            if _exclusive(st.order):
                if gpu_busy:
                    continue
                gpu_busy = True
            picked.append(oid)
        return picked

    def _settled(self) -> bool:
        """An order ended (or a question was held back) since the last decision."""
        since = self._last_seq("pi.decision")
        return any(e.seq > since for e in self._events(*BUSY_WAKE))

    def _agent_executor(self) -> str:
        return _executor_of(self.agent)

    def _main(self) -> MainAgent:
        """The main agent on its own executor or, while that one is out of quota, on its
        fallback (``Kernel.fallbacks``)."""
        name = self._agent_executor()
        if name in self.kernel.unavailable() and (fallback := self.kernel.fallback_for(name)):
            model = self.kernel.executors[fallback]
            if callable(getattr(model, "ask", None)):
                return replace(self.agent, model=cast(JsonModel, model))
        return self.agent

    def _call_main(self, call: Callable[[MainAgent], _T]) -> tuple[_T, str]:
        """Run ``call`` on the main agent; on a quota error switch to the fallback once."""
        agent = self._main()
        try:
            return call(agent), _model_of(agent)
        except (RuntimeError, OSError) as exc:
            if not quota_error(str(exc)):
                raise
            self.kernel.mark_unavailable(_executor_of(agent), str(exc))
            if (other := self._main()) is agent:
                raise
            return call(other), _model_of(other)

    def spend(self) -> Spend:
        models = {name: str(getattr(ex, "model", name)) for name, ex in
                  self.kernel.executors.items()}
        return project_spend(self.ledger.events(), self.ledger.orders(),
                             lambda e: models.get(e, e), str(getattr(self.agent.model, "model", "")),
                             now=self.clock())

    def _budget(self, charter: Charter) -> bool:
        """Warn at 80 % of the budget; at 100 % hold new orders and ask the user whether to
        raise it. Each level fires once per budget value. Returns whether it is used up."""
        spent, budget = self.spend().usd, charter.budget_usd
        lang = charter.chat_language
        fired = {(e.payload["level"], e.payload["budget_usd"]) for e in self._events("lab.budget")}
        for level, fraction in (("warn", BUDGET_WARN_FRACTION), ("exhausted", 1.0)):
            if spent < fraction * budget or (level, budget) in fired or (
                    level == "warn" and budget <= 0):
                continue
            ev = self.ledger.append("lab.budget", None, {
                "level": level, "spent_usd": round(spent, 4), "budget_usd": budget})
            if level == "warn":
                self._notify(f"Budget {spent / budget:.0%} used: {charter.title}",
                             pick(lang, f"已花费约 ${spent:.2f}（按 API 标价估算），预算 ${budget:g}。",
                                  f"About ${spent:.2f} spent (API list-price estimate) of the "
                                  f"${budget:g} budget."))
                continue
            qid = f"q{ev.seq}-budget"
            payload = {"qid": qid, "kind": "approval", "purpose": "budget",
                       "text": pick(lang,
                                    f"已花费约 ${spent:.2f}（按 API 标价估算），用完了预算 "
                                    f"${budget:g}。新工单已暂停，正在跑的工单会跑完。要追加预算吗？"
                                    "可以选一个金额，也可以直接写别的金额。",
                                    f"About ${spent:.2f} spent (API list-price estimate): the "
                                    f"${budget:g} budget is used up. New orders are held; running "
                                    "ones finish. Raise the budget? Pick an amount or write "
                                    "another one."),
                       "options": [pick(lang, "追加到 ", "Raise to ") + f"${math.ceil(budget * 1.5)}",
                                   pick(lang, "追加到 ", "Raise to ") + f"${math.ceil(budget * 2)}",
                                   pick(lang, BUDGET_NO, BUDGET_NO_EN)],
                       "default": pick(lang, BUDGET_NO, BUDGET_NO_EN)}
            self.ledger.append("user.question", None, payload)
            self._notify(f"Budget used up: {charter.title}", question_text(qid, payload))
        return spent >= budget

    def _budget_replies(self, charter: Charter) -> None:
        """A reply naming a higher amount raises the budget; the user's answer is the
        confirmation, so no extra round trip through the main agent is needed."""
        done = {e.payload["qid"] for e in self._events("lab.budget_answer")}
        for e in self._events("user.reply"):
            qid = e.payload["qid"]
            if not qid.endswith("-budget") or qid in done:
                continue
            match = re.search(r"\d+(?:\.\d+)?", e.payload["answer"].replace(",", ""))
            amount = float(match.group()) if match else None
            raised = amount is not None and amount > charter.budget_usd
            self.ledger.append("lab.budget_answer", None,
                               {"qid": qid, "budget_usd": amount if raised else None})
            if raised and amount is not None:
                updated, _ = _change_charter(charter, [{"field": "budget_usd",
                                                        "value": f"{amount:g}"}])
                self.ledger.append("project.charter_changed", None, {
                    "qid": qid, "charter": updated.to_dict(), "by": "user",
                    "changes": [{"field": "budget_usd", "value": f"{amount:g}"}], "rejected": []})
                self._notify(f"Charter changed: {charter.title}",
                             f"budget_usd: {charter.budget_usd:g} -> {amount:g}")
                charter = updated

    def _propose_charter(self, seq: int, charter: Charter,
                         changes: Sequence[Mapping[str, str]]) -> None:
        """Changes that loosen the charter or change its goal wait for the user's yes: the
        platform asks, so the main agent cannot settle them on its own."""
        lang = charter.chat_language
        qid = f"q{seq}-charter"
        lines = "\n".join(f"- {c['field']}: {_shown(getattr(charter, c['field'], ''))} -> "
                          f"{c['value']}" for c in changes)
        payload = {"qid": qid, "kind": "approval", "purpose": "charter",
                   "text": pick(lang,
                                f"主 Agent 提议修改立项书：\n{lines}\n这些改动会放宽约束或改变"
                                "目标，只有你同意才生效。",
                                f"The main agent proposes to change the charter:\n{lines}\n"
                                "These changes loosen its limits or change its goal; they take "
                                "effect only if you agree."),
                   "options": [pick(lang, CHARTER_YES, CHARTER_YES_EN),
                               pick(lang, CHARTER_NO, CHARTER_NO_EN)],
                   "default": pick(lang, CHARTER_NO, CHARTER_NO_EN)}
        self.ledger.append("lab.charter_proposal", None,
                           {"decision_seq": seq, "qid": qid, "changes": list(changes)})
        self.ledger.append("user.question", None, payload)
        self._notify(f"Approval needed: {charter.title}", question_text(qid, payload))

    def _charter_replies(self, charter: Charter) -> None:
        """Apply a proposed charter change once the user (not a timeout default) agreed."""
        done = {e.payload["qid"] for e in self._events("lab.charter_proposal_answer")}
        proposals = {e.payload["qid"]: e for e in self._events("lab.charter_proposal")}
        for e in self._events("user.reply"):
            qid = e.payload["qid"]
            if qid not in proposals or qid in done:
                continue
            agreed = not e.payload.get("auto") and e.payload["answer"].strip().lower() in (
                CHARTER_YES, CHARTER_YES_EN.lower(), "同意", "yes", "agree")
            self.ledger.append("lab.charter_proposal_answer", None,
                               {"qid": qid, "agreed": agreed})
            if not agreed:
                continue
            changes = proposals[qid].payload["changes"]
            updated, rejected = _change_charter(charter, changes)
            self.ledger.append("project.charter_changed", None, {
                "qid": qid, "charter": updated.to_dict(), "by": "user",
                "changes": changes, "rejected": rejected})
            self._notify(f"Charter changed: {charter.title}", "\n".join(
                f"{c['field']}: {_shown(getattr(charter, c['field'], ''))} -> {c['value']}"
                for c in changes))
            charter = updated

    def _executor_alerts(self, charter: Charter) -> None:
        """Tell the user once per executor outage."""
        told = {e.payload["seq"] for e in self._events("lab.executor_notice")}
        for e in self._events("executor.unavailable"):
            if e.seq in told:
                continue
            self.ledger.append("lab.executor_notice", None, {"seq": e.seq})
            name = e.payload["executor"]
            fallback = self.kernel.fallbacks.get(name)
            lang = charter.chat_language
            then = (pick(lang, f"受影响的工单已改由 {fallback} 执行。",
                         f"Affected orders moved to {fallback}.")
                    if fallback in self.kernel.executors else
                    pick(lang, "受影响的工单和主 Agent 先暂停，到时自动重试；也可以配置备用执行者"
                               "（TARLAB_FALLBACK，例如 codex=devin）。",
                         "Affected orders and the main agent wait and retry then; a fallback "
                         "executor can be configured (TARLAB_FALLBACK, e.g. codex=devin)."))
            until = datetime.fromisoformat(e.payload["until"])
            self._notify(pick(lang, f"{name} 额度不足或被限流: {charter.title}",
                              f"{name} out of quota or rate limited: {charter.title}"),
                         f"{name}: {e.payload['error'][:300]}\n\n"
                         + pick(lang, f"{until:%H:%M} UTC 后重试。", f"Retry after {until:%H:%M} UTC. ")
                         + then)

    def _has_pending(self) -> bool:
        return any(st.status in ("pending", "interrupted")
                   for st in self.ledger.orders().values())

    def _messages_read_through(self) -> int:
        decisions = self._events("pi.decision")
        return messages_read_through(decisions[-1]) if decisions else 0

    def _urgent_message(self) -> bool:
        since = self._messages_read_through()
        return any(e.seq > since and e.payload.get("now") for e in self._events("user.message"))

    def _pause_requested(self) -> bool:
        return self._last_seq("project.pause_requested") > max(
            self._last_seq("project.resumed"), self._last_seq("project.suspended"))

    def _needs_decision(self) -> bool:
        since = self._last_seq("pi.decision")
        if self._last_seq("user.message") > self._messages_read_through():
            return True
        quiet = self._rejections_exhausted()
        return any(e.seq > since and not _confirms_finish(e)
                   and not (quiet and e.kind == "lab.order_rejected")
                   for e in self._events(*WAKE))

    def _rejections_exhausted(self) -> bool:
        """After ``MAX_IDLE_WAKES`` decisions with nothing but rejected orders since the last
        progress, a rejection no longer wakes the main agent (it waits for the user, an
        order or a message instead of paying for the same rejected plan again)."""
        progress = max(self._last_seq(k) for k in ("order.finished", "user.reply",
                                                   "user.message", "project.resumed",
                                                   "user.question"))
        return len([e for e in self._events("pi.decision") if e.seq > progress]) \
            >= MAX_IDLE_WAKES

    def _urgent(self) -> bool:
        """A failed order since the last decision preempts the rest of the queue."""
        since = self._last_seq("pi.decision")
        return any(e.seq > since and e.payload["result"]["status"] != "done"
                   for e in self._events("order.finished"))

    def _elapsed_hours(self) -> float:
        start = self._events("project.charter")[0].ts
        return (self.clock() - start).total_seconds() / 3600

    def _check_deadline(self, charter: Charter) -> None:
        if self._elapsed_hours() >= charter.deadline_hours and not self._events("lab.deadline"):
            self.ledger.append("lab.deadline", None, {"deadline_hours": charter.deadline_hours})
            self._notify("Deadline reached",
                                 f"{charter.title}: the main agent must now wrap up.")

    def _literature_alerts(self, charter: Charter) -> None:
        """Tell the user once per kind of Undermind trouble within ``LITERATURE_ALERT_HOURS``."""
        noticed = self._events("lab.literature_notice")
        for e in self._events("undermind.degraded"):
            if any(n.payload["degraded_seq"] == e.seq for n in noticed):
                continue
            recent = any(n.payload["reason"] == e.payload["reason"]
                         and (e.ts - n.ts).total_seconds() < LITERATURE_ALERT_HOURS * 3600
                         for n in noticed)
            notice = self.ledger.append("lab.literature_notice", None, {
                "degraded_seq": e.seq, "reason": e.payload["reason"], "silent": recent})
            noticed.append(notice)
            if not recent:
                lang = charter.chat_language
                label = {"quota": pick(lang, "额度用完", "out of quota"),
                         "rate_limited": pick(lang, "持续限流", "rate limited"),
                         "unavailable": pick(lang, "无法连接", "unreachable")
                         }.get(e.payload["reason"], e.payload["reason"])
                self._notify(
                    f"Undermind {label}: {charter.title}",
                    f"Undermind {label}（{e.payload.get('tool')}）：{e.payload.get('detail', '')}"
                    + pick(lang, "\n\n文献检索已自动改用 OpenAlex、Semantic Scholar 和 arXiv；"
                                 "Agent 会在报告里注明来源。额度恢复或升级后无需操作，平台会自动"
                                 "重新使用 Undermind。",
                           "\n\nLiterature search switched to OpenAlex, Semantic Scholar and "
                           "arXiv; agents name their sources in reports. Nothing to do: Undermind "
                           "is used again once it recovers."))

    def _idle(self) -> LabStatus:
        since = max(self._last_seq("order.finished"), self._last_seq("user.reply"),
                    self._last_seq("project.resumed"))
        idles = [e for e in self._events("lab.idle") if e.seq > since]
        if len(idles) >= MAX_IDLE_WAKES:
            return self._suspend("The main agent stopped dispatching work.")
        self.ledger.append("lab.idle", None, {"count": len(idles) + 1})
        return "working"

    def _suspend(self, reason: str) -> LabStatus:
        self.ledger.append("project.suspended", None, {"reason": reason})
        self._notify("Project suspended", f"{reason}\nResume with `tarlab resume`.")
        return "suspended"

    def _timers(self, charter: Charter) -> LabStatus | None:
        now = self.clock()
        reminders: dict[str, int] = {}
        for e in self._events("user.reminder"):
            reminders[e.payload["qid"]] = reminders.get(e.payload["qid"], 0) + 1
        for qid, ev in self.questions().items():
            hours = (now - ev.ts).total_seconds() / 3600
            if hours >= charter.approval_timeout_hours:
                point = ev.payload.get("point") or ev.payload.get("reviews_point") or ""
                if charter.on_timeout == "suspend" or autonomy.human_decides(charter, point):
                    return self._suspend(f"No answer to {qid} within "
                                         f"{charter.approval_timeout_hours:g} hours.")
                self.reply(qid, ev.payload["default"], auto=True)
                self._notify(f"No answer to {qid}; default taken",
                                     f"{ev.payload['text']}\nDefault: {ev.payload['default']}")
                continue
            sent = reminders.get(qid, 0)
            if sent < len(REMINDER_HOURS) and hours >= REMINDER_HOURS[sent]:
                self.ledger.append("user.reminder", None, {"qid": qid, "number": sent + 1})
                self._notify(f"Reminder: {qid} is waiting for you",
                                     question_text(qid, ev.payload))
        return None

    def _executor_available_for_offline_message(self) -> bool:
        return _executor_of(self._main()) not in self.kernel.unavailable()

    def _decide(self, charter: Charter) -> LabStatus:
        n = len(self._events("pi.decision")) + 1
        log_dir = self.kernel.project.root / "pi" / f"decision-{n:03d}"
        messages = self._events("user.message")
        read_through = messages[-1].seq if messages else 0
        context = self.context(charter, messages=messages)
        route, reason = self._route()
        if route == "dispatcher" and (early := self._dispatch(context, log_dir, reason)):
            decision, usage, agent = early
            return self._record_decision(decision, usage, agent, charter, "dispatcher",
                                         reason, read_through)
        agent = self._main()
        try:
            decision, usage = agent.decide(context, log_dir)
        except (RuntimeError, TypeError, KeyError, ValueError, OSError) as exc:
            if quota_error(str(exc)):
                self.kernel.mark_unavailable(_executor_of(agent), str(exc))
                return "waiting"  # the next step decides on the fallback, if there is one
            since = self._last_seq("pi.decision")
            errors = [e for e in self._events("lab.error") if e.seq > since]
            self.ledger.append("lab.error", None, {"error": str(exc)[:2000]})
            if len(errors) + 1 >= MAX_DECISION_ERRORS:
                if offline.active(self):
                    self.kernel.mark_unavailable(_executor_of(agent), str(exc))
                    return "busy"
                return self._suspend(f"The main agent failed {MAX_DECISION_ERRORS} times: {exc}")
            self._notify("Main agent error (will retry)", str(exc)[:2000])
            return "error"
        return self._record_decision(decision, usage, agent, charter, "main", reason, read_through)

    def _record_decision(self, decision: Decision, usage: Usage, agent: MainAgent,
                         charter: Charter, by: str, reason: str, read_through: int) -> LabStatus:
        if offline.active(self):
            # During a delegation the local PI can answer messages, never queue a
            # competing dispatch that might be replayed after the cloud returns.
            decision = replace(decision, orders=(), ask_user=(), finish=False,
                               charter_changes=(), cancel_orders=())
        ev = self.ledger.append("pi.decision", None,
                                {"decision": decision.to_dict(), "usage": asdict(usage),
                                 "model": _model_of(agent), "agent": by, "route": reason,
                                 "messages_read_through": read_through})
        self._apply(ev, charter)
        return self.status() or "working"

    def _route(self) -> tuple[str, str]:
        """Which main agent takes this wake-up. Only orders of routine roles that finished
        cleanly go to the dispatcher; talking with the user, failures, judgement roles,
        deadlines, budget and anything else stay with the main agent."""
        if self.dispatcher is None:
            return "main", "single main agent"
        since = self._last_seq("pi.decision")
        if since == 0:
            return "main", "first plan"
        if self._last_seq("user.message") > self._messages_read_through():
            return "main", "user.message"
        orders = self.ledger.orders()
        triggers = [e for e in self.ledger.events() if e.seq > since and (
            e.kind in WAKE or e.kind in ("lab.error", "lab.order_rejected"))]
        if not triggers:
            return "main", "re-check"
        for e in triggers:
            if e.kind != "order.finished":
                return "main", e.kind
            state = orders.get(e.order_id or "")
            if e.payload["result"]["status"] != "done":
                return "main", f"order {e.order_id} {e.payload['result']['status']}"
            if state is None or state.order.role not in ROUTINE_ROLES or state.order.params.get(
                    "final_eval") or state.order.executor == ENGINE_EXECUTOR:
                return "main", f"{state.order.role if state else '?'} order finished"
        return "dispatcher", "routine orders finished"

    def _dispatch(self, context: str, log_dir: Path,
                  reason: str) -> tuple[Decision, Usage, MainAgent] | None:
        """Ask the dispatcher; ``None`` hands the step to the main agent (escalation,
        forbidden actions, quota or errors), recording the discarded answer and its usage."""
        assert self.dispatcher is not None
        agent = self.dispatcher
        if _executor_of(agent) in self.kernel.unavailable():
            return None
        try:
            decision, usage = agent.decide(context, log_dir.with_name(log_dir.name + "-d"),
                                           dispatcher=True)
        except (RuntimeError, TypeError, KeyError, ValueError, OSError) as exc:
            if quota_error(str(exc)):
                self.kernel.mark_unavailable(_executor_of(agent), str(exc))
            self.ledger.append("pi.escalated", None, {"reason": f"dispatcher error: {exc}"[:500],
                                                      "model": _model_of(agent)})
            return None
        why = decision.escalate.strip() or _main_only(decision)
        if why:
            self.ledger.append("pi.escalated", None, {
                "reason": why[:500], "route": reason, "decision": decision.to_dict(),
                "usage": asdict(usage), "model": _model_of(agent)})
            return None
        return decision, usage, agent

    def _apply(self, ev: Event, charter: Charter) -> None:
        decision = Decision.from_dict(ev.payload["decision"])
        if offline.active(self) and (decision.orders or decision.finish or decision.charter_changes):
            return
        applied = {e.payload.get("decision_seq") for e in self._events(
            "pi.message", "project.charter_changed", "lab.cancel_applied", "memory.drafted",
            "lab.charter_proposal", "memory.used")}
        if ev.seq not in applied:
            self._apply_once(ev.seq, decision, charter)
            charter = self.charter() or charter
        if decision.finish:
            if self._last_seq("user.message") > messages_read_through(ev):
                return  # let the main agent read the last message before closing the project
            if self._finish_confirmed(ev.seq, decision, charter) \
                    and not self._events("project.finished"):
                self.ledger.append("project.finished", None, {"summary": decision.final_summary})
                self._notify(f"Project finished: {charter.title}",
                                     decision.final_summary)
            return
        handled = (set(self.ledger.orders())
                   | {e.order_id for e in self._events("offline.authorized")}
                   | {e.order_id for e in self._events("lab.order_rejected", "remote.held")}
                   | {e.payload.get("order_id") for e in self._events("user.question")})
        remaining_minutes = (charter.deadline_hours - self._elapsed_hours()) * 60
        self._pick_for_orders(ev.seq, {
            oid: o for i, o in enumerate(decision.orders, 1)
            if (oid := f"o{ev.seq}-{i}-{o['role']}") not in handled
            and o.get("kind", "work") == "work"
            and not self._gate(autonomy.stage_of(o), charter, o)})
        for i, o in enumerate(decision.orders, 1):
            oid = f"o{ev.seq}-{i}-{o['role']}"
            if oid in handled:
                continue
            if remaining_minutes <= 1:
                self._reject(oid, "deadline passed")
                continue
            kind = o.get("kind", "work")
            requested = float(o["minutes"])
            long_final = (self.final_runtime is not None and kind == "final_eval"
                          and o.get("compute") == "remote" and o["role"] in REMOTE_ROLES
                          and requested > MAX_ORDER_MINUTES)
            minutes = max(1.0, min(requested, MAX_ORDER_MINUTES, remaining_minutes))
            if (gate := self._gate(autonomy.stage_of(o), charter, o)):
                self._reject(oid, gate)
            elif kind == "offline":
                try:
                    if (len(decision.orders) != 1 or decision.ask_user or decision.charter_changes
                            or ev.payload.get("agent") != "main"):
                        raise ValueError("offline delegation must be the sole main-agent order")
                    offline.authorize(self, oid, o, ev)
                    self._offline_checked = None
                except offline.ERRORS as exc:
                    if offline.active(self):
                        self.ledger.append("offline.sync_error", oid, {"error": str(exc)[:400]})
                    else:
                        self._reject(oid, f"offline dispatch refused: {exc}")
            elif long_final:
                self._submit_final_eval(oid, o, requested, charter)
            elif o.get("compute") == "remote" and o["role"] in REMOTE_ROLES \
                    and kind in ("work", "final_eval"):
                remote_lab.remote_order(self, oid, o, minutes, kind, charter)
            elif kind == "engine":
                self._submit_engine(oid, o, minutes)
            elif kind == "final_eval":
                self._submit_final_eval(oid, o, minutes, charter)
            elif (missing := self._missing_tools(preflight.stages(o))):
                stage = " and ".join(sorted(preflight.stages(o)))
                self._reject(oid, f"the {stage} stage cannot run on this machine: "
                                  + "; ".join(missing))
            else:
                self.kernel.submit(self._work_order(oid, o, minutes))
        asked = {e.payload["qid"] for e in self._events("user.question", "lab.question_held")}
        for i, q in enumerate(decision.ask_user, 1):
            qid = f"q{ev.seq}-{i}"
            if qid in asked:
                continue
            clean = {k: v for k, v in q.items() if k not in ("purpose", "patch", "approved_answer")}
            clean["qid"] = qid
            payload: dict[str, Any] | None = clean
            if q.get("kind") == "platform_patch":
                if any(e.payload["qid"] == qid for e in self._events("maintenance.failed")):
                    continue
                try:
                    payload = patches.question(self.kernel.project.root, qid, q)
                except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as exc:
                    self.ledger.append("maintenance.failed", None, {"qid": qid, "error": str(exc)})
                    continue
            elif q.get("kind") == "approval" and q.get("point", "none") != "none":
                payload = self._approval_question(clean, charter)
            if payload is None:
                continue
            self.ledger.append("user.question", None, payload)
            subject = "Approval needed" if payload["kind"] == "approval" else "Question"
            self._notify(f"{subject}: {charter.title}", question_text(qid, payload))

    def _gate_lines(self, charter: Charter) -> list[str]:
        lines = [f"Autonomy: {charter.autonomy}"
                 + (f" ({charter.autonomy_reason})" if charter.autonomy_reason else "")
                 + f"; entry: {charter.entry}."]
        for p in charter.approval_points:
            if p in autonomy.GATES:
                gated = ", ".join(sorted(autonomy.GATES[p])) or "nothing (finishing asks anyway)"
                lines.append(f"- {p}: {'settled' if self.approved(p, charter) else 'OPEN'}; "
                             f"gates {gated}")
        if charter.entry in autonomy.SURVEY_ONLY:
            lines.append("- novelty search: experiment, analysis and paper stages are closed")
        return lines

    def _requirements(self) -> list[preflight.Requirement]:
        roles_on: dict[str, frozenset[str]] = {}
        for role, card in ROLES.items():
            name = self.tiers[card.tier]
            roles_on[name] = roles_on.get(name, frozenset()) | {role}
        executors = set(roles_on)
        agents = [self.agent, *([self.dispatcher] if self.dispatcher else [])]
        for agent in map(_executor_of, agents):
            if agent in self.kernel.executors:
                executors.add(agent)
                roles_on[agent] = preflight.ALL_ROLES  # the main agents decide for every stage
        return preflight.requirements(executors, roles_on)

    def _preflight_report(self, charter: Charter) -> None:
        """Once per loop process: record every requirement and tell the user what is
        missing, before any stage needs it."""
        if not self.check_requirements:
            return
        findings = self._capabilities()
        note = preflight.capabilities(findings)
        self.ledger.append("lab.preflight", None, {"findings": [f.line() for f in findings],
                                                   "unavailable": note})
        reviewer = self.tiers.get(ROLES["reviewer"].tier, "")
        if reviewer in self.kernel.executors and (note := self._same_family(reviewer)):
            self.ledger.append("lab.review_family", None, {"note": note})
            self._notify(pick(charter.chat_language, f"审稿人与写作者同一模型家族：{charter.title}",
                              f"Reviewer and writer share a model family: {charter.title}"),
                         note + " Configure TARLAB_TIERS so the reviewer's tier uses another "
                                "family.")
        problems = [f.line() for f in findings if not f.ok]
        if problems:
            self._notify(pick(charter.chat_language, f"运行环境缺少工具：{charter.title}",
                              f"Missing tools: {charter.title}"),
                         "\n".join(problems))

    def _capabilities(self) -> list[preflight.Finding]:
        """Check every requirement once per process and tell the main agents which stages
        this machine cannot run (a restart re-checks, so restored tools reopen them)."""
        if self._findings is None:
            self._findings = preflight.run(self._requirements())
            note = preflight.capabilities(self._findings)
            for agent in filter(None, (self.agent, self.dispatcher)):
                base = agent.machine.split("\n\nStages this machine cannot run now", 1)[0]
                agent.machine = f"{base}\n\n{note}" if note else base
        return self._findings

    def _missing_tools(self, role: str | frozenset[str]) -> list[str]:
        if not self.check_requirements:
            return []
        return [f.line() for f in preflight.blocking(preflight.run(self._requirements(), role))]

    def _reject(self, oid: str, reason: str) -> None:
        self.ledger.append("lab.order_rejected", oid, {"reason": reason})

    def _work_order(self, oid: str, o: Mapping[str, Any], minutes: float, *, role: str = "",
                    params: Mapping[str, Any] | None = None) -> WorkOrder:
        role = role or o["role"]
        executor = self.tiers[self._tier(role, o)]
        if executor in self.kernel.unavailable():
            executor = self.kernel.fallback_for(executor) or executor
        review = o.get("review", "none") if role == "reviewer" else "none"
        extra: dict[str, Any] = {"review": review} if review != "none" else {}
        extra["recorded_model"] = self._model_name(executor)
        if review in ("topic", "final", "human") and (note := self._same_family(executor)):
            extra["independence"] = note
            self.ledger.append("review.same_family", oid, {"note": note})
        if self.memory is not None:
            self._attach_memory(oid, o, extra)
        if role in PROFILE_ROLES and (profile := self._used_profile()):
            extra["profile"] = profile
        return WorkOrder(oid, role, executor, o["goal"], tuple(o["deliverables"]),
                         o["acceptance"], Limits(int(minutes * 60)), inputs=tuple(o["inputs"]),
                         params={**extra, **(params or {})})

    def _attach_memory(self, oid: str, o: Mapping[str, Any], extra: dict[str, Any]) -> None:
        """The entries picked for this order (``memory.picked``), else keyword matches."""
        assert self.memory is not None
        picked = next((e.payload["orders"][oid] for e in reversed(self._events("memory.picked"))
                       if oid in e.payload["orders"]), None)
        if picked is not None:
            entries = []
            for i in picked["ids"]:
                try:
                    entries.append(self.memory.get(i))
                except (KeyError, ValueError):
                    continue  # deleted (or broken) since it was picked
            why = dict(picked.get("why", {}))
        else:
            entries, why = self.memory.search(o["goal"], MEMORY_PER_ORDER), {}
        if entries:
            extra["memory"] = memory_brief(entries, why=why)
            self.ledger.append("memory.attached", oid, {
                "ids": [e.id for e in entries], "method": picked.get("method", "model")
                if picked else "keywords"})
        self._memory_problems()

    def _model_name(self, executor: str) -> str:
        return str(getattr(self.kernel.executors.get(executor), "model", "") or executor)

    def _same_family(self, reviewer_executor: str) -> str:
        """A note when the reviewer's model is of the same family as the writer's."""
        writer = self.tiers.get(ROLES["writer"].tier, "")
        a, b = self._model_name(reviewer_executor), self._model_name(writer)
        if not a or family(a) != family(b):
            return ""
        return (f"The reviewer ({a}) and the writer ({b}) are of the same model family "
                f"({family(a)}), so this review is not independent of the writing. Say so at "
                "the top of the review.")

    def _tier(self, role: str, o: Mapping[str, Any]) -> str:
        """A reviewer tagged "interim" runs one tier lower, unless it reviews the topic
        (before the user approved one) or the final paper."""
        tier = ROLES[role].tier
        if role != "reviewer" or o.get("review") != "interim":
            return tier
        if any(m in d for d in o["deliverables"] for m in ("topic_", "final_review")):
            return tier
        charter = self.charter()
        if charter and "topic" in charter.approval_points and not self._topic_approved():
            return tier
        return INTERIM_REVIEW_TIER

    def _topic_approved(self) -> bool:
        replied = {e.payload["qid"] for e in self._events("user.reply")}
        return any(e.payload.get("point") == "topic" and e.payload.get("qid") in replied
                   for e in self._events("user.question"))

    def _submit_engine(self, oid: str, o: Mapping[str, Any], minutes: float) -> None:
        """An AI-Scientist-v3 investigation on a task directory an engineer prepared."""
        ws = self.kernel.project.workspace
        if ENGINE_EXECUTOR not in self.kernel.executors:
            return self._reject(oid, "the AI-Scientist-v3 engine is not configured")
        rel = str(o.get("task_dir", "")).strip()
        task = (ws / rel).resolve()
        if not rel or not task.is_relative_to(ws.resolve()):
            return self._reject(oid, "an engine order needs `task_dir`, a directory inside the "
                                     "workspace")
        problems = task_problems(task)
        if problems:
            return self._reject(oid, f"engine task `{rel}` is not ready: {'; '.join(problems)}. "
                                     "Dispatch an engineer order to prepare it first.")
        cycles = max(1, min(ENGINE_MAX_CYCLES, int(minutes // ENGINE_MINUTES_PER_CYCLE)))
        self.kernel.submit(WorkOrder(
            oid, "engineer", ENGINE_EXECUTOR, o["goal"], tuple(o["deliverables"]),
            o["acceptance"], Limits(int(minutes * 60)), inputs=tuple(o["inputs"]),
            require_sources=False,
            params={"task_dir": str(task), "results_root": str(ws / ENGINE_RUNS),
                    "cycles": cycles}))

    def _final_evals(self) -> list[str]:
        """Final-evaluation orders that ran, run, or will run."""
        return [oid for oid, st in self.ledger.orders().items()
                if st.order.params.get("final_eval")
                and st.status in ("done", "running", "pending", "interrupted")]

    def _submit_final_eval(self, oid: str, o: Mapping[str, Any], minutes: float,
                           charter: Charter, *, approved: bool = False,
                           params: Mapping[str, Any] | None = None) -> None:
        """Seal ``eval/final/`` and the frozen candidate, then run the protocol once. Another
        final evaluation is looking at the test set again, so only the user can allow it."""
        policy = self.final_runtime if minutes > MAX_ORDER_MINUTES else None
        if minutes > MAX_ORDER_MINUTES:
            if policy is None or minutes > policy.max_minutes:
                return self._reject(oid, "requested minutes exceed the configured sealed limit")
            charter = self.charter() or charter
            if gate := self._gate(autonomy.stage_of(o), charter, o):
                return self._reject(oid, gate)
            deadline = (self._events("project.charter")[0].ts
                        + timedelta(hours=charter.deadline_hours))
            if (deadline - self.clock()).total_seconds() <= minutes * 60:
                return self._reject(oid, "the full sealed order does not fit before the deadline")
        ws = self.kernel.project.workspace
        problems = seal.problems(ws)
        if problems:
            return self._reject(oid, f"the final evaluation cannot be sealed: "
                                     f"{'; '.join(problems)}. Dispatch an engineer order to "
                                     f"write `{seal.FINAL_DIR}/` first.")
        earlier = self._final_evals()
        if earlier and not approved:
            lang = charter.chat_language
            qid = f"{oid}-rerun"
            payload = {"qid": qid, "kind": "approval", "purpose": "final_rerun",
                       "order_id": oid, "order": dict(o), "minutes": minutes,
                       "params": dict(params or {}),
                       "text": pick(lang,
                                    f"主 Agent 想再跑一次封存的最终评估（之前已经跑过："
                                    f"{', '.join(earlier)}）。看过最终结果后再评估，相当于"
                                    "按测试集挑结果，结论会偏乐观。如果允许，这次重跑会记进账本，"
                                    f"论文里要披露。\n\n理由：{o['goal'][:800]}",
                                    "The main agent wants to run the sealed final evaluation "
                                    f"again (already run: {', '.join(earlier)}). Evaluating "
                                    "again after seeing final results amounts to selecting on "
                                    "the test set and biases conclusions upwards. If allowed, "
                                    "the rerun is logged and must be disclosed in the paper."
                                    f"\n\nReason: {o['goal'][:800]}"),
                       "options": [pick(lang, RERUN_YES, RERUN_YES_EN),
                                   pick(lang, RERUN_NO, RERUN_NO_EN)],
                       "default": pick(lang, RERUN_NO, RERUN_NO_EN)}
            self.ledger.append("user.question", None, payload)
            self._notify(f"Approval needed: {charter.title}", question_text(qid, payload))
            return None
        files = seal.fingerprint(ws)
        existing = [e for e in self.ledger.events(oid) if e.kind == "eval.sealed"] if policy else []
        if existing and existing[0].payload["files"] != files:
            return self._reject(oid, "the accepted seal for this order has changed")
        if policy is not None:
            try:
                params = remote_lab.reserve_final(self, oid, minutes, deadline, charter, policy)
            except RemoteError as exc:
                return self._reject(oid, str(exc))
        if not existing:
            self.ledger.append("eval.sealed", oid, {"files": files, "rerun": bool(earlier)})
        self.kernel.submit(self._work_order(oid, o, minutes, role="engineer",
                                            params={"final_eval": True, **(params or {})}))
        return None

    def _rerun_replies(self, charter: Charter) -> None:
        done = {e.payload["qid"] for e in self._events("lab.rerun_answer")}
        asked = {e.payload["qid"]: e.payload for e in self._events("user.question")
                 if e.payload.get("purpose") == "final_rerun"}
        for e in self._events("user.reply"):
            q = asked.get(e.payload["qid"])
            if q is None or q["qid"] in done:
                continue
            approved = e.payload["answer"].strip() in (RERUN_YES, RERUN_YES_EN)
            oid = q["order_id"]
            if approved and q["minutes"] > MAX_ORDER_MINUTES:
                # Replay a long approval until the explicit lease and order are recorded.
                if not any(x.kind in ("order.created", "lab.order_rejected")
                           for x in self.ledger.events(oid)):
                    self._submit_final_eval(oid, q["order"], q["minutes"], charter,
                                            approved=True, params=q.get("params"))
                self.ledger.append("lab.rerun_answer", oid,
                                   {"qid": q["qid"], "approved": True})
                continue
            self.ledger.append("lab.rerun_answer", q["order_id"],
                               {"qid": q["qid"], "approved": approved})
            if approved:
                self._submit_final_eval(q["order_id"], q["order"], q["minutes"], charter,
                                        approved=True, params=q.get("params"))
            else:
                self._reject(q["order_id"], "the user did not allow another final evaluation")

    def _verify_seals(self, charter: Charter) -> None:
        """When a final-evaluation order ends, check that nothing sealed changed and leave
        the record next to its results, where the analyst and writer will find it."""
        ws = self.kernel.project.workspace
        verified = {e.payload["seal_seq"] for e in self._events("eval.verified")}
        orders = self.ledger.orders()
        for n, e in enumerate(self._events("eval.sealed"), 1):
            st = orders.get(e.order_id or "")
            if e.seq in verified or st is None or not st.terminal:
                continue
            kinds = seal.change_kinds(e.payload["files"], ws)
            if st.order.params.get("remote"):
                kinds.update(self._remote_seal_check(e.order_id or ""))
            changed = sorted(f for files in kinds.values() for f in files)
            record = {"order_id": e.order_id, "order_status": st.status,
                      "final_evaluation_number": n, "rerun": e.payload["rerun"],
                      "sealed_at": e.ts.isoformat(), "verified_at": self.clock().isoformat(),
                      "sealed_files": len(e.payload["files"]), "changed": changed, **kinds}
            self.ledger.append("eval.verified", e.order_id, {"seal_seq": e.seq, **record})
            out = ws / seal.RESULTS_DIR / str(e.order_id)
            out.mkdir(parents=True, exist_ok=True)
            (out / "SEAL.json").write_text(json.dumps(
                {**record, "files": e.payload["files"]}, indent=2, ensure_ascii=False),
                encoding="utf-8")
            if changed:
                self._notify(
                    pick(charter.chat_language, f"最终评估的封存被改动: {charter.title}",
                         f"Sealed final evaluation changed: {charter.title}"),
                    pick(charter.chat_language,
                         f"工单 {e.order_id} 运行期间，下列封存文件被改动，结果需要披露：\n",
                         f"These sealed files changed while order {e.order_id} ran; the "
                         "results must say so:\n")
                    + "\n".join(f"{kind}: {f}" for kind, files in kinds.items()
                                for f in files[:50]))

    def _remote_seal_check(self, oid: str) -> dict[str, list[str]]:
        """What the remote side of a final evaluation adds to its seal check: sealed files
        changed on the remote machine, sealed files that came back among the results, and
        an evaluation that never ran through ``remote_final`` (nothing to vouch for it)."""
        runs = [e.payload for e in self._events("remote.final") if e.order_id == oid]
        collected = [p for p in runs if p["stage"] == "collected"]
        if not collected:
            return {"remote_unverified": [("the remote run was not collected through "
                                          "remote_final")]}
        last = collected[-1]
        return {"remote_modified": list(last["changed_remote"]),
                "remote_in_results": list(last["sealed_in_results"])}

    def _finish_confirmed(self, seq: int, decision: Decision, charter: Charter) -> bool:
        """Ask once per finishing decision; only an explicit yes (or a timeout default that
        is yes) ends the project. Any other answer wakes the main agent to continue."""
        if not self.confirm_finish:
            return True
        qid = f"q{seq}-finish"
        if not any(e.payload["qid"] == qid for e in self._events("user.question")):
            drafts = len([d for d in self.memory_drafts() if d["state"] == "pending"])
            memo = pick(charter.chat_language,
                        f"\n\n另有 {drafts} 条科研记忆草稿等你确认："
                        f"`tarlab memory drafts {self.kernel.project.root}`。",
                        f"\n\n{drafts} research-memory drafts wait for your confirmation: "
                        f"`tarlab memory drafts {self.kernel.project.root}`.") if drafts else ""
            payload = {"qid": qid, "kind": "approval", "purpose": "finish",
                       "text": pick(charter.chat_language,
                                    f"主 Agent 提议结束项目。\n\n{decision.final_summary}\n\n"
                                    "要结束吗？不结束的话，请写明希望继续做什么。",
                                    "The main agent proposes to finish the project.\n\n"
                                    f"{decision.final_summary}\n\nFinish? If not, say what "
                                    "to work on next.") + memo,
                       "options": [pick(charter.chat_language, FINISH_YES, FINISH_YES_EN),
                                   pick(charter.chat_language, FINISH_NO, FINISH_NO_EN)],
                       "default": pick(charter.chat_language, FINISH_YES, FINISH_YES_EN)}
            self.ledger.append("user.question", None, payload)
            self._notify(f"Approval needed: finish {charter.title}?", question_text(qid, payload))
            return False
        reply = next((e for e in self._events("user.reply") if e.payload["qid"] == qid), None)
        return reply is not None and _confirms_finish(reply)

    def _approval_question(self, payload: dict[str, Any], charter: Charter
                           ) -> dict[str, Any] | None:
        """Put the decision material in front of an approval, and for the topic the
        plain-language summary; or hold the question back (waking the main agent) while any
        of it, or the topic's novelty deep search, is missing. After ``MAX_APPROVAL_HOLDS``
        holds of the same point it goes out anyway, with the gaps stated."""
        point, lang = payload["point"], charter.chat_language
        problems = [f"The approval lacks `{m}`: every approval states your recommendation "
                    "and the strongest case against it."
                    for m in ("recommendation", "objections") if not str(payload.get(m, "")).strip()]
        summary, searched, unavailable = "", True, None
        if point == "topic":
            path = self.kernel.project.workspace / TOPIC_SUMMARY
            summary = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
            if not summary:
                problems.append(f"`{TOPIC_SUMMARY}` is missing or empty: dispatch a writer "
                                "order for the plain-language topic summary.")
            elif len(summary) > SUMMARY_MAX_CHARS:
                problems.append(f"`{TOPIC_SUMMARY}` has {len(summary)} characters; it must "
                                f"stay under {SUMMARY_MAX_CHARS} (one page).")
            searched = any(e.payload.get("tool") == DEEP_SEARCH and not e.payload.get("is_error")
                           for e in self._events("undermind.call"))
            unavailable = self._deep_search_unavailable(charter)
            if not searched and unavailable is None:
                problems.append("No Undermind deep search has been run: the novelty of the "
                                "recommended topic needs one on its closest prior work "
                                "(researcher or reviewer order).")
        held = [e for e in self._events("lab.question_held") if e.payload.get("point") == point]
        if problems and len(held) < MAX_APPROVAL_HOLDS:
            self.ledger.append("lab.question_held", None,
                               {"qid": payload["qid"], "point": point, "problems": problems})
            return None
        notes = []
        if not searched:
            why = unavailable or pick(lang, "主 Agent 未安排", "the main agent did not run one")
            notes.append(pick(lang, f"注意：新颖性判断没有用深度检索（{why}），只用了普通文献检索，"
                                    "可能漏掉相近工作。",
                              f"Note: the novelty check used no deep search ({why}), only "
                              "ordinary literature search; close prior work may be missed."))
        if problems:
            notes.append(pick(lang, "平台检查未通过，主 Agent 补了两次仍未补齐，问题如下：\n",
                              "Platform checks still fail after two attempts to fix them:\n")
                         + "\n".join(f"- {p}" for p in problems))
        materials = [f"**{pick(lang, *_MATERIAL_LABELS[m])}**: {str(payload[m]).strip()}"
                     for m in MATERIALS if str(payload.get(m, "")).strip()]
        details = (pick(lang, "详细材料：", "Details: ")
                   + f"`{TOPIC_SUMMARY}`, `reports/topic_report.md`") if point == "topic" else ""
        if autonomy.human_decides(charter, point):
            notes.append(pick(lang, "这一项必须由你决定：超时不会自动采用默认答案，项目会暂停等你。",
                              "This one is yours to decide: no default is taken on timeout; "
                              "the project waits for you."))
        parts = [summary[:SUMMARY_MAX_CHARS], *notes, details, "---", payload["text"],
                 *materials]
        options = list(payload.get("options", []))
        if point in HUMAN_REVIEW_GOALS:
            options.append(pick(lang, OWN, OWN_EN))
        return {**payload, "asked": payload["text"], "options": options,
                "text": "\n\n".join(p for p in parts if p)}

    # ---- approval gates and the review of the user's own decisions ----------------------

    def _gate(self, stage: str, charter: Charter, order: Mapping[str, Any] | None = None
              ) -> str:
        """Why an order of ``stage`` may not start now ("" if it may)."""
        if charter.entry in autonomy.SURVEY_ONLY and stage in autonomy.SURVEY_ONLY_STAGES:
            return (f"this is a novelty-search project: the {stage} stage is not part of it "
                    "(survey and report only)")
        waiting = [p for p in autonomy.blocking_points(stage, charter, order)
                   if not self.approved(p, charter)]
        if not waiting:
            return ""
        reviewing = [p for p in waiting if self._human_pending(p)]
        why = (f"; the reviewer is still checking the user's own {', '.join(reviewing)}"
               if reviewing else "")
        return (f"the {stage} stage waits for the user's decision on {', '.join(waiting)}{why}. "
                f"Ask with kind \"approval\" and that `point` (unless already asked); work "
                "that does not depend on it may go on")

    def approved(self, point: str, charter: Charter) -> bool:
        """The user settled ``point``: answered its latest approval question (not by a
        timeout default where only the user may decide) or submitted their own document
        since, and any review of their own input has been answered."""
        if self._human_pending(point):
            return False
        asked = [e for e in self._events("user.question") if e.payload.get("point") == point]
        submitted = [e for e in self._events("lab.human_input")
                     if e.payload["point"] == point and e.payload.get("source") == "submission"]
        if submitted and (not asked or submitted[-1].seq > asked[-1].seq):
            return True
        if not asked:
            return False
        reply = next((e for e in self._events("user.reply")
                      if e.payload["qid"] == asked[-1].payload["qid"]), None)
        return reply is not None and not (
            reply.payload.get("auto") and autonomy.human_decides(charter, point))

    def _human_pending(self, point: str) -> bool:
        answered = {e.payload["qid"] for e in self._events("lab.human_review_answer")}
        return any(e.payload["point"] == point and f"h{e.seq}-reviewer-adopt" not in answered
                   for e in self._events("lab.human_input"))

    def submit_document(self, point: str, path: Path, note: str = "") -> Event:
        """The user hands in their own document for ``point`` (e.g. their experiment plan).
        It is copied to ``workspace/human/``, settles the point, and a reviewer checks it
        before the work it gates may start."""
        if point not in HUMAN_REVIEW_GOALS:
            raise ValueError(f"point must be one of {', '.join(HUMAN_REVIEW_GOALS)}")
        if self.charter() is None:
            raise RuntimeError("the project has no charter yet")
        ws = self.kernel.project.workspace
        n = len(self._events("lab.human_input")) + 1
        rel = f"{HUMAN_DIR}/{point}-{n}{path.suffix or '.md'}"
        (ws / HUMAN_DIR).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, ws / rel)
        return self.ledger.append("lab.human_input", None, {
            "point": point, "source": "submission", "file": rel, "text": note.strip()})

    def _human_reviews(self, charter: Charter) -> None:
        """Have a reviewer check each input the user made themselves; when it is done, ask
        the user whether to adopt the review. Not adopting is the user's right; the reason
        is recorded and goes into the AI-use disclosure."""
        orders, lang = self.ledger.orders(), charter.chat_language
        asked = {e.payload["qid"] for e in self._events("user.question")}
        for e in self._events("lab.human_input"):
            point, oid = e.payload["point"], f"h{e.seq}-reviewer"
            report = f"{HUMAN_REVIEW_DIR}/{point}-{e.seq}.md"
            st = orders.get(oid)
            if st is None:
                given = (f"The user's document: `{e.payload['file']}`."
                         if e.payload.get("file") else "")
                text = e.payload.get("text", "")
                goal = (f"Review a decision the user made themselves ({point}). "
                        f"{HUMAN_REVIEW_GOALS[point]} {given}"
                        + (f"\n\nThe user's words:\n{text[:4000]}" if text else "")
                        + "\n\nThe user decides; you advise. Rank the issues by how much they "
                          "threaten the result, give the evidence for each (papers, files, "
                          "numbers) and the concrete change that would fix it; say plainly "
                          "if nothing serious is wrong.")
                o = {"goal": goal, "deliverables": [report], "review": "human",
                     "acceptance": f"`{report}` lists the issues with evidence and fixes.",
                     "inputs": [e.payload["file"]] if e.payload.get("file") else []}
                self.kernel.submit(self._work_order(oid, o, HUMAN_REVIEW_MINUTES,
                                                    role="reviewer", params={"point": point}))
                continue
            qid = f"{oid}-adopt"
            if not st.terminal or qid in asked:
                continue
            summary = st.result.summary if st.result else ""
            head = (pick(lang, f"AI 审查了你自己给出的{point}，意见在 `{report}`：",
                         f"The AI reviewed your own {point}; the review is in `{report}`:")
                    if st.status == "done" else
                    pick(lang, f"对你给出的{point}的 AI 审查没有完成（{st.status}）：",
                         f"The AI review of your {point} did not finish ({st.status}):"))
            payload = {"qid": qid, "kind": "approval", "purpose": "human_review",
                       "reviews_point": point, "review": report,
                       "text": f"{head}\n\n{summary[:3000]}\n\n" + pick(
                           lang, "采纳就按审查意见修改；不采纳也可以，请写明理由，会记进账本并在 AI "
                                 "使用声明里披露。",
                           "Adopting means the work follows the review; you may also not "
                           "adopt it: say why, it is logged and disclosed in the AI-use "
                           "statement."),
                       "options": [pick(lang, ADOPT, ADOPT_EN), pick(lang, OVERRIDE, OVERRIDE_EN)],
                       "default": pick(lang, ADOPT, ADOPT_EN)}
            self.ledger.append("user.question", None, payload)
            self._notify(f"Review of your decision: {charter.title}", question_text(qid, payload))

    def _human_review_replies(self) -> None:
        done = {e.payload["qid"] for e in self._events("lab.human_review_answer")}
        asked = {e.payload["qid"]: e.payload for e in self._events("user.question")
                 if e.payload.get("purpose") == "human_review"}
        for e in self._events("user.reply"):
            q = asked.get(e.payload["qid"])
            if q is None or q["qid"] in done:
                continue
            answer = e.payload["answer"].strip()
            adopted = answer in (ADOPT, ADOPT_EN)
            self.ledger.append("lab.human_review_answer", None, {
                "qid": q["qid"], "point": q["reviews_point"], "adopted": adopted,
                "auto": bool(e.payload.get("auto")),
                "reason": "" if adopted else answer, "review": q["review"]})
            if not adopted:
                self.ledger.append("user.override", None, {
                    "point": q["reviews_point"], "review": q["review"], "reason": answer,
                    "qid": q["qid"]})

    def _spend_lines(self, charter: Charter) -> list[str]:
        spend = self.spend()
        lines = [f"About ${spend.usd:.2f} of the ${charter.budget_usd:g} budget "
                 f"({spend.usd / charter.budget_usd:.0%}), estimated at API list prices."
                 if charter.budget_usd > 0 else f"About ${spend.usd:.2f}; the budget is $0."]
        if spend.compute_usd:
            lines.append(f"Of which ${spend.compute_usd:.2f} on rented compute.")
        if spend.unpriced:
            lines.append(f"No price known (counted as $0): {', '.join(spend.unpriced)}.")
        if spend.usd >= charter.budget_usd:
            lines.append("Budget used up: new orders are held (running ones finish) until the "
                         "user raises the budget; the platform has asked. Do not dispatch more "
                         "work unless the budget was raised; otherwise wrap up with `finish`.")
        for name, until in self.kernel.unavailable().items():
            lines.append(f"Executor {name} is out of quota until {until:%H:%M} UTC; its orders "
                         "wait, or run on the fallback if one is configured.")
        return lines

    def _deep_search_unavailable(self, charter: Charter) -> str | None:
        if charter.max_deep_searches <= 0:
            return pick(charter.chat_language, "章程的深度检索额度为 0",
                        "the charter allows no deep searches")
        if not self._events("undermind.workspace"):
            return pick(charter.chat_language, "项目没有连接 Undermind",
                        "the project has no Undermind connection")
        if self._events("undermind.degraded"):
            return pick(charter.chat_language, "Undermind 额度不足或无法连接",
                        "Undermind is out of quota or unreachable")
        return None

    def _apply_once(self, seq: int, decision: Decision, charter: Charter) -> None:
        """Side effects that must happen once per decision, marked by ``decision_seq``."""
        if decision.message_to_user.strip():
            self.ledger.append("pi.message", None,
                               {"decision_seq": seq, "text": decision.message_to_user})
            self._notify(f"Message from the main agent: {charter.title}",
                         decision.message_to_user)
        cancelled = [oid for oid in decision.cancel_orders
                     if self.kernel.cancel(oid, f"cancelled by the main agent (decision {seq})")]
        if decision.cancel_orders:
            self.ledger.append("lab.cancel_applied", None,
                               {"decision_seq": seq, "cancelled": cancelled,
                                "requested": list(decision.cancel_orders)})
        if decision.memories:
            self._record_drafts(list(decision.memories), seq)
        if decision.memory_used:
            shown = self._shown_memory()
            self.ledger.append("memory.used", None, {"decision_seq": seq, "uses": [
                {"id": str(u.get("id", "")), "how": str(u.get("how", ""))[:1000],
                 "shown": str(u.get("id", "")) in shown} for u in decision.memory_used]})
        if decision.charter_changes:
            direct, confirm, rejected = _classify_changes(charter, decision.charter_changes)
            if direct or rejected:
                updated, _ = _change_charter(charter, direct)
                self.ledger.append("project.charter_changed", None, {
                    "decision_seq": seq, "charter": updated.to_dict(), "by": "main_agent",
                    "changes": direct, "rejected": rejected})
                if direct:
                    self._notify(f"Charter changed: {charter.title}", "\n".join(
                        f"{c['field']}: {_shown(getattr(charter, c['field']))} -> {c['value']}"
                        for c in direct))
                charter = updated
            if confirm:
                self._propose_charter(seq, charter, confirm)

    def context(self, charter: Charter, *, messages: list[Event] | None = None) -> str:
        elapsed = self._elapsed_hours()
        since = self._last_seq("pi.decision")
        lines = [
            "## Charter", compact(charter.to_dict(), 3000),
            "## Time",
            (f"{elapsed:.2f} of {charter.deadline_hours:g} hours used "
             f"({max(0.0, charter.deadline_hours - elapsed):.2f} left)."),
            "## Autonomy and approval gates",
            *self._gate_lines(charter),
            "## Work orders",
        ]
        for oid, s in self.ledger.orders().items():
            lines.append(f"- {oid} [{s.order.role}/{s.order.executor}] status={s.status} "
                         f"attempts={s.attempts} "
                         f"used={s.used_seconds / 60:.1f}/{s.order.limits.wall_seconds / 60:.0f}"
                         f" min tokens={s.usage.total_tokens}")
            lines.append(f"  goal: {s.order.goal[:400]}")
            if s.result:
                lines.append(f"  result: {s.result.summary[:1200]}")
                if s.result.deliverables:
                    lines.append(f"  deliverables: {', '.join(s.result.deliverables)[:400]}")
                if s.result.error:
                    lines.append(f"  error: {s.result.error[:400]}")
        if not self.ledger.orders():
            lines.append("- (none yet)")
        lines.append("## Questions to the user")
        replies = {e.payload["qid"]: e.payload for e in self._events("user.reply")}
        for e in self._events("user.question"):
            r = replies.get(e.payload["qid"])
            answer = ("(open)" if r is None else
                      f"{r['answer']}{' (default taken: no reply in time)' if r['auto'] else ''}")
            text = e.payload.get("asked", e.payload["text"])
            lines.append(f"- {e.payload['qid']} [{e.payload['kind']}] {text[:300]} -> {answer}")
        for event in self._events("maintenance.verified", "maintenance.failed", "maintenance.reloaded")[-5:]:
            lines.append(f"- {event.kind} {event.payload['qid']}: "
                         f"{event.payload.get('error') or event.payload.get('sha256')}")
        lines.append("## Messages from the user")
        msgs = self._events("user.message") if messages is None else messages
        read_through = self._messages_read_through()
        lines += [f"- [{e.ts:%Y-%m-%d %H:%M} UTC]{' NEW' if e.seq > read_through else ''}"
                  f"{' (urgent)' if e.payload.get('now') else ''} {e.payload['text'][:1500]}"
                  for e in msgs] or ["- (none)"]
        replies_out = self._events("pi.message")
        if replies_out:
            lines.append("## Your earlier messages to the user")
            lines += [f"- {e.payload['text'][:600]}" for e in replies_out[-5:]]
        degraded = self._events("undermind.degraded")
        if degraded:
            last = degraded[-1]
            detail = str(last.payload.get("detail"))[:200]
            lines += ["## Literature tools",
                      (f"Undermind degraded {len(degraded)} time(s); latest at {last.ts:%H:%M} "
                       f"UTC: {last.payload['reason']} ({detail}). Agents fall back to the "
                       "`literature` server (OpenAlex, Semantic Scholar, arXiv).")]
        held = [e for e in self._events("lab.question_held") if e.seq > since]
        if held:
            lines.append("## Questions held back by the platform (fix, then ask again)")
            lines += [f"- {e.payload['qid']}: {p}" for e in held for p in e.payload["problems"]]
        orders = self.ledger.orders().values()
        designs = [s for s in orders if s.order.role == "designer"]
        interim = [s for s in orders if s.order.role == "reviewer"
                   and s.order.params.get("review") == "interim"]
        if designs or interim:
            minutes = sum(s.used_seconds for s in [*designs, *interim]) / 60
            lines += ["## Design rounds",
                      (f"{len(designs)} designer order(s) and {len(interim)} interim review(s) "
                       f"so far, {minutes:.0f} min in all. At most two review-and-revise "
                       "rounds per plan; then freeze it or change direction.")]
        human = self._events("lab.human_input")
        if human:
            answers = {e.payload["qid"]: e.payload for e in self._events("lab.human_review_answer")}
            lines.append("## Human input (the user's own decisions and their review)")
            for e in human:
                a = answers.get(f"h{e.seq}-reviewer-adopt")
                state = ("review running or waiting for the user" if a is None else
                         "review adopted: follow it" if a["adopted"] else
                         f"review NOT adopted by the user: {a['reason'][:300]} (respect it)")
                what = e.payload.get("file") or compact(e.payload.get("text", ""), 400)
                lines.append(f"- {e.payload['point']} ({e.payload['source']}): {what}; "
                             f"review `{HUMAN_REVIEW_DIR}/{e.payload['point']}-{e.seq}.md`; {state}")
        if (profile := self._used_profile()):
            lines += [profile]
        recalled = [e for e in self._events("memory.recalled") if e.payload.get("text")]
        if recalled:
            lines += [recalled[-1].payload["text"]]
        attached = sorted({i for e in self._events("memory.attached") for i in e.payload["ids"]}
                          - set(recalled[-1].payload["ids"] if recalled else ()))
        if attached:
            lines += ["## Research-memory entries attached to work orders",
                      f"{', '.join(attached)} (`tarlab memory show <id>`)."]
        drafts = self.memory_drafts()
        if drafts:
            pending_drafts = sum(1 for d in drafts if d["state"] == "pending")
            lines += ["## Research-memory drafts",
                      f"{len(drafts)} drafted, {pending_drafts} waiting for the user."]
        sealed = self._events("eval.sealed")
        if sealed:
            checks = {e.payload["seal_seq"]: e.payload for e in self._events("eval.verified")}
            lines.append("## Sealed final evaluation")
            for e in sealed:
                c = checks.get(e.seq)
                state = ("running" if c is None else
                         f"ended ({c['order_status']}); sealed files unchanged" if not c["changed"]
                         else f"ended ({c['order_status']}); CHANGED during the run: "
                              f"{', '.join(c['changed'][:10])}")
                lines.append(f"- {e.order_id}: {len(e.payload['files'])} files sealed"
                             f"{' (rerun allowed by the user)' if e.payload['rerun'] else ''}; "
                             f"{state}")
        venue = self._events("venue.facts")
        if venue:
            v = venue[-1].payload
            end = self.clock() + timedelta(hours=max(0.0, charter.deadline_hours - elapsed))
            lines += ["## Target venue (public data; `tarlab venue show <name>` for more)",
                      *v.get("lines", []), *(f"- warning: {w}" for w in v.get("warnings", [])),
                      f"- the project's own deadline is {end:%Y-%m-%d %H:%M} UTC"]
        lines += remote_lab.remote_lines(self)
        if offline.active(self):
            lines.append("Exclusive cloud delegation active. Answer only, no new work. "
                         "A pause stops admission after the current shard. Never power off.")
        for event in self._events("offline.authorized", "offline.started", "offline.received",
                                  "offline.finished", "offline.sync_error")[-12:]:
            data = event.payload
            if event.kind == "offline.authorized":
                data = {"job": data["job"], "shards": [t["id"] for t in data["plan"]["tasks"]]}
            if event.kind == "offline.received":
                data = {"shard": data["shard"], "status": data["record"]["status"]}
            if event.kind == "offline.finished" and data.get("local_replay"):
                lines.append("For this handoff, dispatch a local engineer to run the listed "
                             "accept commands once, compare each generated receipt against "
                             f"results/offline-ledger/{data['job']}/receipts/<shard>.json "
                             "before resuming experiments or pooling. Never install cloud "
                             "receipts as local acceptance. Skip already verified replays.")
            lines.append(f"- #{event.seq} {event.kind} {event.order_id}: {data}")
        reports = self.kernel.project.workspace / "reports"
        files = sorted(p.name for p in reports.iterdir()) if reports.is_dir() else []
        lines += ["## Files", f"workspace: {self.kernel.project.workspace}",
                  f"reports: {', '.join(files) or '(none)'}",
                  "## Spend", *self._spend_lines(charter), "## Why you were woken"]
        wake = [e for e in self.ledger.events() if e.seq > since and e.kind in WAKE
                or e.seq > since and e.kind in ("lab.error", "lab.order_rejected")]
        lines += [f"- {e.kind} {e.order_id or ''} {compact(_brief(e.payload), 300)}"
                  for e in wake] or ["- (re-check)"]
        return "\n".join(lines)


_FLOAT_FIELDS = {"budget_usd", "deadline_hours", "approval_timeout_hours"}


_INT_FIELDS = {"max_deep_searches"}
# Changes the main agent may make on its own: they only tighten the charter.
_NOTE_FIELDS = {"title", "risk_notes", "autonomy_reason"}
_LOWER_IS_TIGHTER = {"budget_usd", "deadline_hours", "max_deep_searches"}


def _parse_change(name: str, value: str) -> Any:
    if name in _FLOAT_FIELDS or name == "digest_hours":
        return float(value)
    if name in _INT_FIELDS:
        return int(value)
    if name == "approval_points":
        points = [p.strip() for p in value.split(",") if p.strip()]
        if not set(points) <= set(APPROVAL_POINTS):
            raise ValueError(value)
        return points
    if name == "on_timeout" and value not in ("default", "suspend"):
        raise ValueError(value)
    if name == "autonomy" and value not in AUTONOMY_LEVELS:
        raise ValueError(value)
    if name == "entry" and value not in ENTRIES:
        raise ValueError(value)
    if name not in Charter.__dataclass_fields__:
        raise ValueError(name)
    return value


def _points_hold(points: Sequence[str], level: str) -> bool:
    return set(with_required_points(tuple(points), cast(Any, level))) == set(points)


def _tightens(charter: Charter, name: str, value: Any) -> bool:
    current = getattr(charter, name)
    if name in _NOTE_FIELDS or value == current:
        return True
    if name in _LOWER_IS_TIGHTER:
        return bool(value <= current)
    if name == "approval_timeout_hours":
        return bool(value >= current)
    if name == "on_timeout":
        return bool(value == "suspend")
    if name == "autonomy":
        return AUTONOMY_LEVELS.index(value) >= AUTONOMY_LEVELS.index(charter.autonomy)
    if name == "approval_points":
        return set(value) >= set(current)
    return False


def _classify_changes(charter: Charter, changes: Sequence[Mapping[str, str]]
                      ) -> tuple[list[dict[str, str]], list[dict[str, str]],
                                 list[dict[str, str]]]:
    """Split proposed charter changes into those that only tighten it (applied at once),
    those that loosen it or change its goal (they need the user's yes) and invalid ones.
    Validation does not depend on the order of the changes: approval points are checked
    against the autonomy level the whole set ends with."""
    parsed: dict[str, tuple[dict[str, str], Any]] = {}
    rejected: list[dict[str, str]] = []
    for change in changes:
        name, value = change["field"], change["value"].strip()
        try:
            parsed[name] = ({"field": name, "value": value}, _parse_change(name, value))
        except ValueError:
            rejected.append({"field": name, "value": value})
    level = parsed["autonomy"][1] if "autonomy" in parsed else charter.autonomy
    if "approval_points" in parsed and not _points_hold(parsed["approval_points"][1], level):
        rejected.append(parsed.pop("approval_points")[0])
    direct = {n for n, (_, v) in parsed.items() if _tightens(charter, n, v)}
    # Points that only hold under a level the user has still to confirm wait with it.
    if "autonomy" in parsed and "autonomy" not in direct and "approval_points" in direct \
            and not _points_hold(parsed["approval_points"][1], charter.autonomy):
        direct.discard("approval_points")
    return ([c for n, (c, _) in parsed.items() if n in direct],
            [c for n, (c, _) in parsed.items() if n not in direct], rejected)


def _change_charter(charter: Charter, changes: Sequence[Mapping[str, str]]
                    ) -> tuple[Charter, list[dict[str, str]]]:
    """Apply every valid change (whoever settled them); returns the invalid ones."""
    direct, confirm, rejected = _classify_changes(charter, changes)
    data = charter.to_dict()
    for c in direct + confirm:
        data[c["field"]] = _parse_change(c["field"], c["value"])
    return Charter.from_dict(data), rejected


def _shown(value: Any) -> str:
    return ", ".join(value) if isinstance(value, tuple | list) else str(value)


def _exclusive(order: WorkOrder) -> bool:
    return order.role in EXCLUSIVE_ROLES or order.executor.startswith("ai-scientist")


def _review_answer(answer: str) -> str:
    """The reply to "adopt the review?" as the adopt option or the reason for not adopting.
    Only a reply starting with one of the two options counts; anything else is rejected, so
    a free-text "ok" is never logged as an override."""
    rest = _after(answer, (OVERRIDE, OVERRIDE_EN))
    if rest is not None:
        if not rest.strip():
            raise ValueError("say why you do not adopt the review")
        return rest
    if _after(answer, (ADOPT, ADOPT_EN, "采纳", "adopt")) is not None:
        return ADOPT
    raise ValueError(f"start the reply with {ADOPT!r} / {ADOPT_EN!r} or with "
                     f"{OVERRIDE!r} / {OVERRIDE_EN!r} followed by the reason")


def _after(answer: str, labels: Sequence[str]) -> str | None:
    """What follows one of ``labels`` (or its text before the colon) at the start of
    ``answer``, or None when the answer does not start with any of them."""
    text = answer.strip()
    for label in labels:
        for head in (label, label.rstrip(":：").split("（")[0].split(" (")[0]):
            if head and text.lower().startswith(head.lower()):
                return text[len(head):].lstrip(" :：,，;；-—")
    return None


def _confirms_finish(e: Event) -> bool:
    return (e.kind == "user.reply" and str(e.payload.get("qid", "")).endswith("-finish")
            and str(e.payload.get("answer", "")).strip() in (FINISH_YES, FINISH_YES_EN))


def _brief(payload: Mapping[str, Any]) -> Any:
    if "result" in payload:
        return {"status": payload["result"]["status"]}
    if "charter" in payload:
        return "charter set"
    return payload


def digest_lines(lab: Lab, charter: Charter, since: int) -> list[str]:
    """The digest since ledger sequence ``since``; empty when there is nothing to report."""
    lang = charter.chat_language
    events = [e for e in lab.ledger.events() if e.seq > since]
    orders = lab.ledger.orders()
    done = [e for e in events if e.kind == "order.finished"]
    problems = [*(f"- {e.order_id}: {e.payload['result']['status']}: "
                  f"{(e.payload['result'].get('error') or e.payload['result']['summary'])[:200]}"
                  for e in done if e.payload["result"]["status"] != "done"),
                *(f"- {e.order_id} {pick(lang, '被平台拒绝', 'rejected')}: "
                  f"{e.payload['reason'][:200]}" for e in events if e.kind == "lab.order_rejected"),
                *(f"- {pick(lang, '封存文件被改动', 'sealed files changed')}: {e.order_id}"
                  for e in events if e.kind == "eval.verified" and e.payload["changed"]),
                *(f"- {e.payload['executor']} {pick(lang, '额度不足', 'out of quota')}"
                  for e in events if e.kind == "executor.unavailable")]
    progress = [f"- {e.order_id} ({orders[e.order_id].order.role if e.order_id in orders else '?'})"
                f": {e.payload['result']['summary'][:200]}"
                for e in done if e.payload["result"]["status"] == "done"]
    pending = lab.questions()
    if not (progress or problems or pending):
        return []
    spend = lab.spend().usd
    lines = [pick(lang, f"花费约 ${spend:.2f}，预算 ${charter.budget_usd:g}；"
                        f"已用 {lab._elapsed_hours():.1f} / {charter.deadline_hours:g} 小时。",
                  f"About ${spend:.2f} of ${charter.budget_usd:g} spent; "
                  f"{lab._elapsed_hours():.1f} of {charter.deadline_hours:g} hours used.")]
    if progress:
        lines += ["", pick(lang, "## 进展", "## Progress"), *progress]
    if problems:
        lines += ["", pick(lang, "## 异常", "## Problems"), *problems]
    if pending:
        lines += ["", pick(lang, "## 等你决定", "## Waiting for you")]
        lines += [question_text(qid, e.payload) for qid, e in pending.items()]
    return lines


def question_text(qid: str, payload: Mapping[str, Any]) -> str:
    options = "".join(f"\n  - {o}" for o in payload.get("options", []))
    return (f"[{qid}] {payload['text']}{options}\nDefault: {payload['default']}\n"
            f"Answer with: tarlab reply <project> {qid} \"<answer>\"")
