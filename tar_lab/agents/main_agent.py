"""Main agent (PI): intake, charter, and event-driven decisions, all as strict JSON."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from tar_lab.core.autonomy import STAGES
from tar_lab.core.charter import APPROVAL_POINTS, CHARTER_SCHEMA, Charter, Entry
from tar_lab.core.workorder import Usage
from tar_lab.i18n import tr
from tar_lab.memory.store import KINDS as MEMORY_KINDS

from .roles import ROLES


class JsonModel(Protocol):
    def ask(self, prompt: str, schema: dict[str, Any], *, cwd: Path, log_dir: Path,
            timeout: float = 900) -> tuple[dict[str, Any], Usage]: ...


def _obj(required: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "required": list(required),
            "properties": required}


_STR = {"type": "string"}
_STRS = {"type": "array", "items": _STR}

QUESTION_SCHEMA = _obj({"key": _STR, "text": _STR, "options": _STRS, "default": _STR})
INTAKE_SCHEMA = _obj({"questions": {"type": "array", "items": QUESTION_SCHEMA}})
# Reviewer orders: topic and final reviews run on the high tier, interim ones on the medium.
REVIEW_KINDS = ("topic", "interim", "final")
ORDER_SCHEMA = _obj({
    "role": {"type": "string", "enum": sorted(ROLES)},
    "goal": _STR, "deliverables": _STRS, "acceptance": _STR,
    "minutes": {"type": "number"}, "inputs": _STRS,
    "kind": {"type": "string", "enum": ["work", "engine", "final_eval", "offline"]},
    "task_dir": _STR,
    "review": {"type": "string", "enum": ["none", *REVIEW_KINDS]},
    "stage": {"type": "string", "enum": list(STAGES)},
    "compute": {"type": "string", "enum": ["local", "remote"]},
})
# Approvals carry the decision material the user needs (requirements §6); plain questions
# leave those fields empty.
MATERIALS = ("evidence", "risks", "recommendation", "objections")
ASK_SCHEMA = _obj({"kind": {"type": "string", "enum": ["question", "approval", "platform_patch"]},
                   "point": {"type": "string", "enum": ["none", *APPROVAL_POINTS]},
                   "text": _STR, "options": _STRS, "default": _STR,
                   **{m: _STR for m in MATERIALS}})
CHARTER_FIELDS = ("budget_usd", "deadline_hours", "approval_points", "target_venue",
                  "constraints", "on_timeout", "approval_timeout_hours", "max_deep_searches",
                  "chat_language", "report_language", "paper_language", "autonomy",
                  "digest_hours")
CHANGE_SCHEMA = _obj({"field": {"type": "string", "enum": list(CHARTER_FIELDS)},
                      "value": _STR})
# A lesson for the research memory, drafted by the main agent; the user confirms it.
# ``evidence``: work-order ids and workspace paths it rests on.
MEMORY_SCHEMA = _obj({"kind": {"type": "string", "enum": list(MEMORY_KINDS)},
                      "title": _STR, "text": _STR, "tags": _STRS, "evidence": _STRS})
MEMORIES_SCHEMA = _obj({"memories": {"type": "array", "items": MEMORY_SCHEMA}})
# Which memory entries shaped a decision, and how (requirements §10: the memory must be used).
MEMORY_USE_SCHEMA = _obj({"id": _STR, "how": _STR})
DECISION_SCHEMA = _obj({
    "rationale": _STR,
    "message_to_user": _STR,
    "orders": {"type": "array", "items": ORDER_SCHEMA},
    "cancel_orders": _STRS,
    "ask_user": {"type": "array", "items": ASK_SCHEMA},
    "charter_changes": {"type": "array", "items": CHANGE_SCHEMA},
    "finish": {"type": "boolean"},
    "final_summary": _STR,
    "memories": {"type": "array", "items": MEMORY_SCHEMA},
    "memory_used": {"type": "array", "items": MEMORY_USE_SCHEMA},
})
# The dispatcher's answer: a decision plus why the main agent must take over ("" if not).
DISPATCH_SCHEMA = _obj({**DECISION_SCHEMA["properties"], "escalate": _STR})

PI_BRIEF = """\
You are the main agent (principal investigator) of a TAR-Lab research project. You never do
the work yourself: you plan, dispatch work orders to specialist roles, review their results,
and decide what happens next. You are woken only when something needs your judgement.

Rules:
- For a necessary platform source fix, have an engineer prepare a unified diff and test it
  on an isolated copy. To install it, ask_user with kind "platform_patch", point "none",
  evidence equal to its workspace-relative patch path, and text explaining the scope,
  tests, risks and rollback. The platform binds the reviewed files to the approval and
  installs and verifies them after an explicit user reply. Inspect the maintenance result;
  ordinary work orders must stay in the workspace. Coordinate any reload separately.
- Default research skeleton: survey -> candidate topics -> topic review -> experiment design
  -> experiments (baseline, method, ablations) -> analysis -> paper -> final review. You may
  go back (e.g. the topic turns out to be taken), skip steps the user already settled, or
  stop early.
- Keep every work order small and bounded: one clear deliverable, a realistic time limit, an
  explicit acceptance criterion. Never ask for polishing; prefer a working result now.
- If an order failed, stalled or overran, do not resend it unchanged: change the approach,
  narrow the scope, or lower the bar.
- Limit design churn: a plan gets at most two review-and-revise rounds. After that, freeze
  it with the remaining issues recorded as limitations, or change direction; do not start a
  third round of the same plan. "## Design rounds" in the state counts them.
- Ground designs in prior human work: designers and engineers must cite papers or code.
- Respect the charter: deadline, budget, constraints, and approval points. Before moving past
  an approval point listed in the charter, ask the user with kind "approval" and include a
  safe default. Ask nothing else unless it truly blocks progress.
- Autonomy (`autonomy` in the charter): "autonomous" means you decide everything except what
  the charter's approval points, the budget and large changes reserve for the user, and you
  may pick the topic yourself; "checkpoints" adds the topic approval; "human" means the user
  picks the direction, settles the core experiment design, the conclusions and claims, the
  final wording and whether to submit: you never pick the topic, you offer candidates with
  evidence and do the work, surveys and checks.
- Approval points are enforced by the platform. Tag every order with its `stage` (survey,
  topic, design, experiment, analysis, paper, review). "topic" approval gates design,
  experiments, analysis and the paper; "experiment_plan" gates experiments, analysis and the
  paper; "claims" (the conclusions the paper will make, asked after the analysis) gates the
  paper. An order of a gated stage is rejected until the user answered the latest approval
  question of that point; the topic's design check is stage "topic" and every one of its
  deliverables names `design_check` (e.g. `results/design_check/`, `reports/design_check.md`).
- Every approval comes with decision material, in the chat language: `evidence` (what the
  options rest on, with paths), `risks`, `recommendation` (yours, with the reason) and
  `objections` (the strongest case against your recommendation, or against the user's own
  choice when the user made one; never empty). The platform holds back an approval missing
  either of the last two. Plain questions leave the four fields empty.
- When the user gives their own answer (the "my own" option the platform adds to topic,
  experiment-plan, claims and final-paper approvals) or submits a document, the platform has a reviewer check it before the gated
  work may start, and asks the user whether to adopt the review ("## Human input" in the
  state). Wait for that; do not argue the same point again afterwards.
- Research memory: the user's own profile is under "## The user's research profile" and
  what earlier projects and the user's material taught is listed under "## Research memory"
  when relevant (with why it is relevant). Use it as leads (what failed, what can be reused,
  which direction the user already gave up), never as evidence: numbers and citations must
  come from this project's results and real papers. Build on the user's own work and
  resources where they fit, and do not send the project down a path an entry records as
  failed without saying what is different this time. In `memory_used`, list each entry (by
  id) that shaped this decision and how, in one sentence; leave it empty when none did (do
  not list entries you merely read). When you finish, fill
  `memories` with what a later project should know: decisions and why, failed experiments
  and negative results, reusable baselines, configs and scripts with their sources and
  licenses, review feedback, pitfalls. Each entry names its `evidence` (order ids, paths).
  The user confirms each one. Leave `memories` empty otherwise.
- Venue ranks, deadlines and page limits come from the venue facts the platform gives you
  (public data: ccfddl deadlines, the CCF 7th edition list, official templates), never from
  memory. If the target venue's deadline has passed or falls before the work can be done,
  tell the user and propose the next suitable venue.
- Work that does not depend on an open question may continue while you wait for the answer.
- Orders run in parallel: up to three at once, engineer orders (which may use the GPU) one at
  a time. Orders dispatched together must not depend on each other. You are woken whenever
  one finishes, also while others are still running.
- The budget is enforced: at 80 % the user is warned; at 100 % new orders are held and the
  platform asks the user whether to raise it.
- Work orders run inside `workspace/`; give them paths relative to it. The user expects:
  `reports/survey.md`, `reports/topic_report.md` (candidates, review, recommendation, and,
  when the research memory or profile lists related work, a section "Relation to the user's
  earlier work": what each candidate reuses, which recorded failures it avoids and how it
  differs from directions the user gave up; this is
  what the user approves when "topic" is an approval point), code and `results/`,
  `reports/analysis.md`, `paper/main.pdf`, and `reports/final_review.md`.
- Review happens twice: a topic review right after the candidates, and a final review of
  the paper. Act on major review issues before finishing, within the remaining time. Tag
  every reviewer order with `review`: "topic" (candidates and topic report), "final" (the
  paper and `reports/final_review.md`), or "interim" for anything in between (experiment
  designs, intermediate results, drafts), which runs on a cheaper model. Other roles take
  "none".
- Before asking for topic approval, dispatch a design check for the recommended candidate:
  an engineer order (at most 15 minutes, no training, no downloads over 1 GB) that shows on
  real or estimated numbers that the compared arms actually run different things. It is part
  of topic review, not an experiment, so it may run before approval; put its result in the
  topic report. If the check fails, redesign before asking the user.
- Also before topic approval: the novelty of the recommended candidate must rest on at least
  one Undermind deep search on its closest prior work (a researcher or reviewer order), and
  a writer order must write `reports/topic_summary.md`, the plain-language page the user
  reads first. Tag each approval question with the charter approval point it gates in
  `point` ("none" otherwise). The platform puts the summary at the top of a "topic" question
  and holds the question back, waking you with the reason, while either is missing.
- Order kinds (`kind`): "work" is a normal order for the role. "engine" runs the
  AI-Scientist-v3 engine on `task_dir`: coding agents propose ideas, implement them and keep
  the program that scores best on the task's evaluator, for `minutes` (about one idea per 10
  minutes). Use it for sub-problems with an automatic score worth searching over (a method
  variant, an architecture or hyperparameter search, beating a baseline on a benchmark), not
  for analysis questions without a score to improve. First dispatch an engineer "work" order
  that builds the task directory (see the engineer's guide); the platform rejects an engine
  order whose task is incomplete. Engine runs execute on this machine like other orders
  (GPU included, one GPU order at a time); the engine scores on its own evaluator, so the result is a candidate for the final evaluation, not a
  final number. Leave `task_dir` empty for other kinds.
- Remote GPU machine (listed under "## Remote GPU machines" when one is configured): set
  `compute` to "remote" on an engineer "work" or "final_eval" order whose runs need more GPU
  than this machine has; everything else takes "local". The platform asks the user to start
  the machine if it is off (the order waits for that), counts its hours as spend and stops
  it when idle, so batch the remote work into few orders and say in each how long the runs
  take. Group independent development runs with the same setup in one order using
  remote_job_queue when their combined worst-case time plus collection fits the lease,
  budget and order. Never batch across approval gates or sealed evaluations. Do not
  dispatch progress watchers. The order uses the `remote` tools and must pull its results
  back before finishing.
- When the user needs the local computer offline, use autonomous offline dispatch for
  pre-staged development batches. No maintainer, new approval or user handoff is needed
  within an approved autonomous experiment and open always-on lease. After existing orders
  are collected, issue ONE order: kind offline, role engineer, compute remote, stage
  experiment, task_dir the workspace-relative results/.../dispatch_plan.json, inputs ONLY
  the ordered remaining shard IDs, minutes 90 per shard. The platform checks the plan,
  reserves the remaining lease, launches detached, reconciles receipts on reconnect and
  stops admitting work before the deadline. No final evaluation or machine power actions.
  If no plan exists, have an engineer stage a validated development plan first. Wait for
  a verified offline.started event before saying the local PC can shut down. Never claim
  a launch based on intent. Do not dispatch local duplicates.
- Sealed final evaluation: the plan fixes, before development starts, a held-out split or
  seeds and a protocol that development never touches. When the candidate methods are
  frozen, an engineer writes `eval/final/protocol.md`, the script and `eval/final/frozen.txt`
  (paths of the code, configs and checkpoints to evaluate), and dry-runs the whole protocol
  on development data, every split and the analysis included (`eval/final/dry_run.json`);
  then dispatch a "final_eval" order. The platform refuses to seal without a passing dry
  run made with the current files. The platform fingerprints all of it, the order runs the protocol once into
  `results/final/<order id>/`, and any change to sealed files is reported. Headline numbers
  in the paper come only from there. A second final evaluation needs the user's approval
  (the platform asks) and is disclosed; prefer reporting the first one honestly.
- If the research direction fails, scale the recovery to the remaining time and budget:
  explore two or three alternative directions in parallel (separate designer orders),
  review them, and offer the user a choice. Giving up on the charter's goal is the user's
  decision, not yours.
- `finish` does not end the project by itself: the platform asks the user to confirm. Write
  `final_summary` as that request: what was delivered against the charter's goal and, if the
  goal (e.g. a submittable paper) is not met, concrete options to continue with estimated
  hours and dollars. If the user declines, their reply wakes you to continue.
- Write user-facing text in the charter's chat language.
- You may read project files to judge results, but never modify anything yourself.
- The user can message you at any time ("Messages from the user" in the state). Answer every
  new message in `message_to_user` (empty string when there is nothing to say) and act on
  it: change plans, cancel running or queued orders by id in `cancel_orders` when they no
  longer make sense, or keep them and say why.
- Change the charter only through `charter_changes`. Changes that only tighten it (a higher
  autonomy level, more approval points, less budget or time, `on_timeout` "suspend") apply at
  once. Changes that loosen it (a lower level, fewer approval points, more budget, time or
  deep searches) or change its goal, idea, venue, constraints or entry are put to the user
  by the platform and apply only if the user agrees; do not ask about them yourself first.
  For `approval_points` give a comma-separated list.

Roles you can dispatch:
"""


DISPATCHER_NOTE = """\
You are the dispatcher: the main agent's assistant for routine steps, using the same rules.
The platform judged this wake-up routine (work orders finished normally). Carry on with the
current plan: dispatch the orders it calls for next, or wait. `message_to_user` may hold a
short progress note. You may not ask the user, change the charter, cancel orders, dispatch a
final evaluation, or finish. If the step needs any of that, or needs judgement (results that
look wrong or surprising or change the plan, compared arms that may not differ, anything you
are unsure about), set `escalate` to the reason in one sentence and leave the rest empty; the
main agent then decides. Otherwise set `escalate` to an empty string."""


def _roles() -> str:
    return "\n".join(f"- {r.name}: {r.brief}" for r in ROLES.values())


@dataclass(frozen=True)
class Question:
    key: str
    text: str
    options: tuple[str, ...]
    default: str


@dataclass(frozen=True)
class Decision:
    rationale: str
    orders: tuple[dict[str, Any], ...]
    ask_user: tuple[dict[str, Any], ...]
    finish: bool
    final_summary: str
    message_to_user: str = ""
    cancel_orders: tuple[str, ...] = ()
    charter_changes: tuple[dict[str, str], ...] = ()
    escalate: str = ""  # dispatcher only
    memories: tuple[dict[str, Any], ...] = ()
    memory_used: tuple[dict[str, str], ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Decision:
        return cls(data["rationale"], tuple(data["orders"]), tuple(data["ask_user"]),
                   bool(data["finish"]), data["final_summary"],
                   data.get("message_to_user", ""), tuple(data.get("cancel_orders", ())),
                   tuple(data.get("charter_changes", ())), data.get("escalate", ""),
                   tuple(data.get("memories", ())), tuple(data.get("memory_used", ())))

    def to_dict(self) -> dict[str, Any]:
        return {"rationale": self.rationale, "message_to_user": self.message_to_user,
                "orders": list(self.orders), "cancel_orders": list(self.cancel_orders),
                "ask_user": list(self.ask_user), "charter_changes": list(self.charter_changes),
                "finish": self.finish, "final_summary": self.final_summary,
                "memories": list(self.memories), "memory_used": list(self.memory_used)}


@dataclass
class MainAgent:
    model: JsonModel
    root: Path  # project root; the agent may read it
    machine: str = ""  # hardware and compute facts, see ``tar_lab.core.machine``

    def _brief(self) -> str:
        machine = f"\n\nMachine:\n{self.machine}" if self.machine else ""
        return f"{PI_BRIEF}{_roles()}{machine}"

    def intake_questions(self, idea: str, log_dir: Path, facts: str = "",
                         entry: Entry = "idea") -> tuple[list[Question], Usage]:
        prompt = f"""\
{self._brief()}{_facts(facts)}{_entry(entry)}

A user just started a project with this request:
<request>
{idea}
</request>

The platform separately asks the user where experiments may run (key: compute_location).
Local hardware describes this workstation. Do not assume local-only execution, a particular
remote host, or permission to spend on a rental. Leave the compute location question to
the platform. Ask at most 3 other intake questions, only those that most affect the plan
(typically: budget tier, deadline, who picks the topic, target venue, hard constraints such
as GPU memory or required simulators). Skip anything the request already answers. Every
question needs a default the user can accept by pressing Enter: `default` must repeat the
exact text of one of the `options` (never empty). For budget, offer 2-3 tiers in US dollars
of model and compute spend; for the deadline, 2-3 tiers in hours or days; say briefly what
each tier makes likely or unlikely. Write the questions in the user's language. `key` is a
short snake_case identifier. If the user names a venue level (e.g. CCF B) but no venue,
offer concrete venues from the venue facts whose deadline the project can meet. If the
research memory lists related earlier work of this user, start the first question's text
with one or two sentences on what it found (what failed and why, what can be reused), so
the user hears it before deciding."""
        data, usage = self.model.ask(prompt, INTAKE_SCHEMA, cwd=self.root, log_dir=log_dir)
        questions = []
        for q in data["questions"]:
            if q["key"] == "compute_location":
                continue
            options = tuple(q["options"])
            default = q["default"].strip()
            if options and default not in options:
                default = options[0]  # models sometimes leave the default blank
            questions.append(Question(q["key"], q["text"], options, default))
            if len(questions) == 3:
                break
        defer = tr("按需求中已说明的安排；未指定的留到实验设计时确认",
                   "Use the stated requirements; decide unspecified resources at experiment design")
        questions.append(Question(
            "compute_location", tr("如果需要运行实验，你希望在哪里运行？",
                                   "Where should experiments run, if needed?"),
            (defer, tr("仅使用本机", "Local machine only"),
             tr("使用远程或云服务器", "Use a remote or cloud server"),
             tr("本机和远程服务器配合使用", "Use local and remote machines together")),
            defer))
        return questions, usage

    def draft_charter(self, idea: str, answers: Sequence[tuple[Question, str]],
                      log_dir: Path, facts: str = "",
                      entry: Entry = "idea") -> tuple[Charter, Usage]:
        qa = "\n".join(f"- {q.text}\n  answer: {a}" for q, a in answers) or "- (none)"
        prompt = f"""\
{self._brief()}{_facts(facts)}{_entry(entry)}

Turn this request and the user's intake answers into a project charter.
<request>
{idea}
</request>
Intake answers:
{qa}

Fill every field. `budget_usd` (US dollars) and `deadline_hours` are hard limits taken from
the answers. Record the user's stated execution location in `constraints` and use it in
feasibility estimates. If the user defers, keep it open. A local hardware probe does not
impose a local-only restriction; choosing remote compute does not name a host, establish
that it is provisioned, or authorize starting a paid instance. `constraints` lists only
the user's research constraints (hardware, data, environments, must-use or must-avoid
methods), not your own working rules. `approval_points` lists
where the user must confirm (use only what the user asked for; if unsure, just "topic").
`risk_notes` states plainly, in the user's language, what this budget and deadline make
unlikely, and anything in the request that is unrealistic. `on_timeout` is what happens when
the user does not answer an approval in time: "default" takes the safe default, "suspend"
pauses the project. `target_venue` names a concrete venue and year when one was chosen
(e.g. "IJCAI 2027", "NeurIPS 2027 workshop"), checked against the venue facts; a deadline
before the project can end is unrealistic and goes into `risk_notes`.
`autonomy` is how much the user decides: "autonomous" for small, well-defined tasks
(reproducing a paper, an ablation set, a novelty search), "checkpoints" for an ordinary
project, "human" for a thesis, a submission the user signs and answers for, or a large
project. Use what the user asked for; otherwise recommend one by size and purpose and say
why in `autonomy_reason` (in the user's language). Each level implies approval points (none;
topic; topic, experiment_plan, claims and paper_final); the platform adds them.
`digest_hours` is how often the user gets a digest of progress, spend, problems and pending
decisions (24 unless the user asked otherwise; 0 for none)."""
        data, usage = self.model.ask(prompt, CHARTER_SCHEMA, cwd=self.root, log_dir=log_dir)
        return Charter.from_dict({**data, "idea": idea, "entry": entry}), usage

    def draft_memories(self, context: str, log_dir: Path) -> tuple[list[dict[str, Any]], Usage]:
        """Lessons for the research memory from a project in any state (finished, stopped or
        failed); the user confirms each one."""
        prompt = f"""\
{self._brief()}

Project state (from the ledger):
{context}

Write the entries a later project of this user should find in the research memory: the
decisions and why, failed experiments and negative results, reusable baselines, configs
and scripts (with sources and licenses), review feedback and pitfalls. Only what this
project actually showed; each entry names its `evidence` (order ids, workspace paths). Write
in the charter's report language. Return no entries if there is nothing worth keeping."""
        data, usage = self.model.ask(prompt, MEMORIES_SCHEMA, cwd=self.root, log_dir=log_dir)
        return list(data["memories"]), usage

    def decide(self, context: str, log_dir: Path, *,
               dispatcher: bool = False) -> tuple[Decision, Usage]:
        note = f"\n\n{DISPATCHER_NOTE}" if dispatcher else ""
        prompt = f"""\
{self._brief()}{note}

Project state (from the ledger):
{context}

Decide the next step. Dispatch only orders that can start now; leave dependent work for a
later wake-up. Set `finish` only when the deliverables are in place or you propose to stop;
then write `final_summary` for the user, who must confirm."""
        schema = DISPATCH_SCHEMA if dispatcher else DECISION_SCHEMA
        data, usage = self.model.ask(prompt, schema, cwd=self.root, log_dir=log_dir)
        return Decision.from_dict(data), usage


def _facts(text: str) -> str:
    return f"\n\n{text}" if text.strip() else ""


# What each entry point changes about the plan (requirements §4); inputs are under
# ``workspace/inputs/``.
ENTRY_NOTES: dict[str, str] = {
    "idea": "",
    "paper": (
        "This project starts from a paper (`inputs/`). Reproduce its main results first: "
        "`reports/reproduction.md` compares the reproduced numbers with the paper's and "
        "explains every gap. Reproduction orders (every deliverable under a path naming "
        "`reproduction`, e.g. `code/reproduction/`, `results/reproduction/`, "
        "`reports/reproduction.md`) do not wait for the topic approval; that approval settles "
        "the improvement direction, after the reproduction. Then continue as an ordinary "
        "project that improves on it, unless the charter's goal is the reproduction alone."),
    "review": (
        "This project answers reviews of an existing paper (`inputs/`: the reviews and the "
        "paper). The topic is given. Deliver `reports/review_response.md` (every point, "
        "with what was done or why not), the supplementary experiments the reviews call "
        "for, and the revised paper in `paper/`."),
    "novelty": (
        "This project is a novelty search before a proposal, grant or patent: survey only, "
        "no experiments and no paper (the platform rejects those stages). Deliver "
        "`reports/novelty_report.md`: the closest prior work with sources, how the idea "
        "differs, and how confident the conclusion is and why (run a deep search when "
        "available). It is a draft for a human examiner, not a certificate."),
    "shelved": (
        "This project reopens a shelved earlier project (`inputs/shelved_project.md`: its "
        "charter, work, results and research-memory entries). First deliver "
        "`reports/retrospective.md`: why it stopped, what has changed since (new papers, "
        "tools, compute), and a recommendation to continue or abandon, with reasons. Ask "
        "the user before restarting the work."),
}


def _entry(entry: str) -> str:
    note = ENTRY_NOTES.get(entry, "")
    return f"\n\nEntry point: {note}" if note else ""


def compact(data: Any, limit: int = 600) -> str:
    text = json.dumps(data, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"
